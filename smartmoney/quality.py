"""
Data-quality checks over the stored 13F time series.

These checks are deliberately read-only. They surface suspicious data points for
operator or user review instead of rewriting SEC-derived facts automatically.
"""

from __future__ import annotations

import math
from typing import Any

from .portfolio import adjacent_quarters
from .registry import ARCHIVES, VERIFIED_CIKS

PARTIAL_SIGNAL_QUARTER_MIN_FUNDS = 5
PARTIAL_SIGNAL_QUARTER_MIN_SHARE = 0.10
_UNIT_SCALE_LOW = 800.0
_UNIT_SCALE_HIGH = 1200.0
_MAX_NEIGHBOR_RATIO = 5.0
STATUS_RANK = {
    "trusted": 0,
    "degraded": 1,
    "stale": 2,
    "quarantined": 3,
}


def _active_clause(active_ciks: set[str] | None, prefix: str = "") -> tuple[str, tuple[str, ...]]:
    if active_ciks is None:
        return "", ()
    if not active_ciks:
        return " AND 0", ()
    column = f"{prefix}cik" if prefix else "cik"
    placeholders = ",".join("?" for _ in active_ciks)
    return f" AND {column} IN ({placeholders})", tuple(sorted(active_ciks))


def _latest_rows_by_fund(store, active_ciks: set[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    active_sql, active_args = _active_clause(active_ciks, "f.")
    rows = store.conn.execute(
        f"""
        SELECT f.cik, fn.label, f.accession, f.report_date, f.filing_date,
               f.form, f.total_value, f.n_positions, f.composition_status, f.amendment_type,
               u.direction, u.divergent, u.comparable,
               (EXISTS (SELECT 1 FROM holdings h WHERE h.accession=lf.accession
                        AND h.cusip NOT IN ('','000000000') AND h.value_usd>0 AND h.shares>0)
                OR EXISTS (SELECT 1 FROM filing_components c JOIN holdings h ON h.accession=c.source_accession
                           WHERE c.accession=lf.accession AND h.cusip NOT IN ('','000000000')
                           AND h.value_usd>0 AND h.shares>0)) AS has_holdings
        FROM latest_filings lf
        JOIN portfolio_filings f ON f.accession = lf.accession
        JOIN funds fn ON fn.cik = f.cik
        LEFT JOIN filing_unit_flags u ON u.accession=lf.accession
        WHERE 1=1 {active_sql}
        ORDER BY fn.label, f.report_date
        """,
        active_args,
    ).fetchall()
    by_fund: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        r = dict(row)
        by_fund.setdefault(r["cik"], []).append(r)
    return by_fund


def _filing_payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "report_date": row["report_date"],
        "filing_date": row["filing_date"],
        "accession": row["accession"],
        "form": row["form"],
        "total_value": row["total_value"],
        "n_positions": row["n_positions"],
        "composition_status": row.get("composition_status", "complete"),
        "amendment_type": row.get("amendment_type"),
    }


def _fund_rows(store, active_ciks: set[str] | None = None) -> list[dict[str, Any]]:
    active_sql, active_args = _active_clause(active_ciks)
    rows = store.conn.execute(
        f"SELECT cik, label, manager FROM funds WHERE 1=1 {active_sql} ORDER BY label, cik",
        active_args,
    ).fetchall()
    return [dict(r) for r in rows]


def _current_rows_by_fund(by_fund) -> dict[str, dict[str, Any]]:
    return {cik: seq[-1] for cik, seq in by_fund.items() if seq}


def signal_quarter(store, active_ciks: set[str] | None = None) -> str | None:
    """Latest report date with enough current filings to be usable for public signals."""
    return _signal_quarter(_current_rows_by_fund(_latest_rows_by_fund(store, active_ciks)))


def _signal_quarter(current) -> str | None:
    if not current:
        return None
    counts: dict[str, int] = {}
    for row in current.values():
        date = row.get("report_date")
        if date:
            counts[date] = counts.get(date, 0) + 1
    if not counts:
        return None
    min_count = min(
        PARTIAL_SIGNAL_QUARTER_MIN_FUNDS,
        max(1, math.ceil(len(current) * PARTIAL_SIGNAL_QUARTER_MIN_SHARE)),
    )
    for date in sorted(counts, reverse=True):
        if counts[date] >= min_count:
            return date
    return sorted(counts)[-1]


def _severity(ratio: float) -> str:
    if ratio >= 1000:
        return "critical"
    if ratio >= 250:
        return "high"
    return "review"


def _downgrade(status: str, candidate: str) -> str:
    return candidate if STATUS_RANK[candidate] > STATUS_RANK[status] else status


def _add_reason(decision: dict[str, Any], code: str, detail: dict[str, Any] | None = None) -> None:
    reason = {"code": code}
    if detail:
        reason.update(detail)
    decision["reasons"].append(reason)


def _temporal_scope(event_quarter: str | None, current_quarter: str | None) -> str:
    if not event_quarter or not current_quarter:
        return "unknown"
    if event_quarter == current_quarter:
        return "current_quarter"
    if event_quarter < current_quarter:
        return "historical"
    return "outside_current_quarter"


def _annotate_temporal_scope(
    current_quarter: str | None,
    warnings: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> None:
    """Mark findings by whether they can affect the current signal quarter."""
    for warning in warnings:
        event_quarter = (warning.get("to") or {}).get("report_date")
        scope = _temporal_scope(event_quarter, current_quarter)
        warning["event_quarter"] = event_quarter
        warning["current_quarter"] = current_quarter
        warning["temporal_scope"] = scope
        warning["affects_current_quarter"] = scope == "current_quarter"

    for candidate in candidates:
        anomaly_quarter = (candidate.get("current") or {}).get("report_date")
        next_quarter = (candidate.get("next") or {}).get("report_date")
        # A bad previous-quarter baseline also contaminates the current
        # quarter-over-quarter move, even when the latest filing itself is sound.
        impact_quarter = next_quarter or anomaly_quarter
        scope = _temporal_scope(impact_quarter, current_quarter)
        candidate["anomaly_quarter"] = anomaly_quarter
        candidate["impact_quarter"] = impact_quarter
        candidate["current_quarter"] = current_quarter
        candidate["temporal_scope"] = scope
        candidate["affects_current_quarter"] = scope == "current_quarter"


def aum_jump_warnings(
    store,
    threshold: float = 100.0,
    active_ciks: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Adjacent-quarter AUM discontinuities above ``threshold``.

    A warning is not a correction candidate by itself. It can be a partial
    historical series, a confidential treatment artifact, a real mandate change,
    or a unit issue that needs corroboration.
    """
    return _aum_jump_warnings(_latest_rows_by_fund(store, active_ciks), threshold)


def _issue(row):
    if row["composition_status"] in {"unreconciled_table", "omitted_holdings", "overlapping_amendment"}:
        return row["composition_status"]
    if row["composition_status"] != "complete":
        return "incomplete_amendment_chain"
    if not row["has_holdings"] or not row["n_positions"] or not (
        row["total_value"] and math.isfinite(row["total_value"]) and row["total_value"] > 0
    ):
        return "no_usable_holdings"
    if row["direction"]:
        return "unit_mismatch"
    return None


def _comparable(previous, current):
    return (not _issue(previous) and not _issue(current)
            and adjacent_quarters(previous["report_date"], current["report_date"]))


def _aum_jump_warnings(by_fund, threshold: float) -> list[dict[str, Any]]:
    threshold = max(float(threshold), 1.0)
    warnings: list[dict[str, Any]] = []
    for cik, seq in by_fund.items():
        if len(seq) < 2:
            continue
        for prev, curr in zip(seq, seq[1:]):
            if not _comparable(prev, curr):
                continue
            pv = prev["total_value"] or 0
            cv = curr["total_value"] or 0
            if pv <= 0 or cv <= 0:
                continue
            ratio = max(cv / pv, pv / cv)
            if ratio < threshold:
                continue
            warnings.append({
                "type": "aum_jump",
                "severity": _severity(ratio),
                "fund": {"cik": cik, "label": curr["label"]},
                "direction": "up" if cv > pv else "down",
                "ratio": ratio,
                "from": _filing_payload(prev),
                "to": _filing_payload(curr),
                "status": "review_required",
            })
    warnings.sort(key=lambda w: w["ratio"], reverse=True)
    return warnings


def stale_fund_warnings(store, active_ciks: set[str] | None = None) -> list[dict[str, Any]]:
    """Funds whose latest selected filing lags the dataset's latest 13F quarter."""
    current = _current_rows_by_fund(_latest_rows_by_fund(store, active_ciks))
    return _stale_fund_warnings(store, current, _fund_rows(store, active_ciks), _signal_quarter(current))


def _stale_fund_warnings(store, current, funds, current_quarter: str | None) -> list[dict[str, Any]]:
    dates = [
        r["report_date"] for r in store.conn.execute(
            "SELECT DISTINCT report_date FROM latest_filings ORDER BY report_date"
        ).fetchall()
    ]
    if not dates:
        return []
    latest_date = current_quarter or dates[-1]
    date_rank = {d: i for i, d in enumerate(dates)}
    warnings: list[dict[str, Any]] = []
    for fund in funds:
        row = current.get(fund["cik"])
        if row is None:
            warnings.append({
                "type": "stale_fund",
                "severity": "high",
                "fund": {
                    "cik": fund["cik"],
                    "label": fund["label"],
                    "manager": fund.get("manager"),
                },
                "latest_dataset_quarter": latest_date,
                "latest_fund_quarter": None,
                "quarters_behind": len(dates),
                "filing": None,
                "status": "review_required",
            })
            continue
        if date_rank.get(row["report_date"], -1) >= date_rank.get(latest_date, -1):
            continue
        warnings.append({
            "type": "stale_fund",
            "severity": "high",
            "fund": {
                "cik": fund["cik"],
                "label": fund["label"],
                "manager": fund.get("manager"),
            },
            "latest_dataset_quarter": latest_date,
            "latest_fund_quarter": row["report_date"],
            "quarters_behind": date_rank[latest_date] - date_rank.get(row["report_date"], -1),
            "filing": _filing_payload(row),
            "status": "review_required",
        })
    return warnings


def duplicate_label_warnings(store, active_ciks: set[str] | None = None) -> list[dict[str, Any]]:
    """Labels that map to several CIKs on the public surface."""
    current = _current_rows_by_fund(_latest_rows_by_fund(store, active_ciks))
    return _duplicate_label_warnings(current, _fund_rows(store, active_ciks))


def _duplicate_label_warnings(current, funds) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for fund in funds:
        key = " ".join(str(fund["label"] or "").lower().split())
        if not key:
            continue
        groups.setdefault(key, []).append(fund)

    warnings: list[dict[str, Any]] = []
    for key, funds in groups.items():
        if len(funds) < 2:
            continue
        latest_quarters = [
            current[f["cik"]]["report_date"] for f in funds if f["cik"] in current
        ]
        warnings.append({
            "type": "duplicate_label",
            "severity": "high",
            "label": funds[0]["label"],
            "normalized_label": key,
            "funds": [
                {
                    "cik": f["cik"],
                    "label": f["label"],
                    "manager": f.get("manager"),
                    "filing": (
                        _filing_payload(current[f["cik"]])
                        if f["cik"] in current else None
                    ),
                }
                for f in funds
            ],
            "latest_quarters": sorted(set(latest_quarters)),
            "status": "review_required",
        })
    warnings.sort(key=lambda w: (w["label"], w["normalized_label"]))
    return warnings


def unit_scale_candidates(
    store,
    low: float = _UNIT_SCALE_LOW,
    high: float = _UNIT_SCALE_HIGH,
    max_neighbor_ratio: float = _MAX_NEIGHBOR_RATIO,
    active_ciks: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Strict +/-1000 unit candidates with comparable neighbors.

    This is intentionally narrow. It flags a point only when both neighboring
    quarters exist, the neighbors are broadly comparable, and the middle point is
    about 1000x away from their geometric mean.
    """
    return _unit_scale_candidates(_latest_rows_by_fund(store, active_ciks), low, high, max_neighbor_ratio)


def _unit_scale_candidates(by_fund, low: float, high: float, max_neighbor_ratio: float) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for cik, seq in by_fund.items():
        if len(seq) < 3:
            continue
        for i in range(1, len(seq) - 1):
            prev, curr, nxt = seq[i - 1], seq[i], seq[i + 1]
            if not _comparable(prev, curr) or not _comparable(curr, nxt):
                continue
            pv = prev["total_value"] or 0
            cv = curr["total_value"] or 0
            nv = nxt["total_value"] or 0
            if pv <= 0 or cv <= 0 or nv <= 0:
                continue
            neighbor_ratio = max(pv / nv, nv / pv)
            if neighbor_ratio > max_neighbor_ratio:
                continue
            baseline = math.sqrt(pv * nv)
            ratio = cv / baseline
            if 1 / high <= ratio <= 1 / low:
                action = "MULTIPLY_1000"
            elif low <= ratio <= high:
                action = "DIVIDE_1000"
            else:
                continue
            candidates.append({
                "type": "unit_scale_candidate",
                "action": action,
                "fund": {"cik": cik, "label": curr["label"]},
                "ratio_to_neighbor_geomean": ratio,
                "neighbor_ratio": neighbor_ratio,
                "previous": _filing_payload(prev),
                "current": _filing_payload(curr),
                "next": _filing_payload(nxt),
                "status": "operator_review_required",
            })
    candidates.sort(key=lambda c: abs(math.log(c["ratio_to_neighbor_geomean"])), reverse=True)
    return candidates


class _QualityReview:
    """Share one read of the composed filing history across all checks in a report."""

    def __init__(self, store, active_ciks: set[str] | None, threshold: float):
        self.by_fund = _latest_rows_by_fund(store, active_ciks)
        self.current = _current_rows_by_fund(self.by_fund)
        self.funds = _fund_rows(store, active_ciks)
        self.current_quarter = _signal_quarter(self.current)
        self.issues = []
        self.comparable_ciks = set()
        for cik, sequence in self.by_fund.items():
            for index, row in enumerate(sequence):
                quarter = row["report_date"]
                previous = sequence[index - 1] if index else None
                gap = previous and not adjacent_quarters(previous["report_date"], quarter)
                if cik in VERIFIED_CIKS and not previous and quarter == self.current_quarter:
                    gap = True
                if quarter == self.current_quarter and previous and _comparable(previous, row):
                    self.comparable_ciks.add(cik)
                issue = _issue(row)
                if not issue and not gap:
                    continue
                baseline = (issue and index + 1 < len(sequence)
                            and sequence[index + 1]["report_date"] == self.current_quarter
                            and adjacent_quarters(quarter, self.current_quarter))
                scope = "current_quarter" if baseline else _temporal_scope(quarter, self.current_quarter)
                finding = {
                    "type": issue or "missing_comparison_quarter", "severity": "high",
                    "fund": {"cik": cik, "label": row["label"]},
                    "filing": _filing_payload(row),
                    "event_quarter": quarter, "temporal_scope": scope,
                    "affects_current_quarter": scope == "current_quarter",
                }
                if row["direction"]:
                    finding.update({key: row[key] for key in ("direction", "divergent", "comparable")})
                if gap and previous:
                    finding["previous_available"] = previous["report_date"]
                self.issues.append(finding)
        self.issues.sort(key=lambda i: (i["affects_current_quarter"], i["event_quarter"]), reverse=True)
        self.threshold = threshold
        self.warnings = _aum_jump_warnings(self.by_fund, threshold)
        self.stale = _stale_fund_warnings(store, self.current, self.funds, self.current_quarter)
        self.duplicates = _duplicate_label_warnings(self.current, self.funds)
        self.candidates = _unit_scale_candidates(
            self.by_fund, _UNIT_SCALE_LOW, _UNIT_SCALE_HIGH, _MAX_NEIGHBOR_RATIO,
        )
        _annotate_temporal_scope(self.current_quarter, self.warnings, self.candidates)


def watch_quality(store, active_ciks):
    """Check every affected quarter, independently of public result limits."""
    review = _QualityReview(store, active_ciks, 100.0)
    gate = _quality_gate(review, policy_threshold=100.0)
    bad = {(x["fund"]["cik"], x["event_quarter"]) for x in review.warnings}
    bad.update((x["fund"]["cik"], x["anomaly_quarter"]) for x in review.candidates)
    bad.update((x["fund"]["cik"], x["event_quarter"]) for x in review.issues)
    return gate, bad


def data_quality_report(
    store,
    aum_jump_threshold: float = 100.0,
    limit: int = 100,
    active_ciks: set[str] | None = None,
    *,
    include_gate: bool = False,
) -> dict[str, Any]:
    review = _QualityReview(store, active_ciks, aum_jump_threshold)
    return quality_view(_report_inputs(review, include_gate), aum_jump_threshold, limit)


def public_quality_inputs(store, active_ciks):
    """Keep all jumps from the minimum public threshold, before display limits."""
    return _report_inputs(_QualityReview(store, active_ciks, 2.0), True)


def _report_inputs(review, include_gate):
    # Eligibility uses every finding, before the public sort and display limit.
    gate = _quality_gate(review, policy_threshold=100.0) if include_gate else None
    by_fund, current_quarter = review.by_fund, review.current_quarter
    warnings, candidates = review.warnings, review.candidates
    stale, duplicates = review.stale, review.duplicates
    amendment_warnings = [i for i in review.issues if i["type"] == "incomplete_amendment_chain"]
    portfolio_warnings = [i for i in review.issues if i["type"] != "incomplete_amendment_chain"]
    current_candidates = [c for c in candidates if c["affects_current_quarter"]]
    historical_candidates = [c for c in candidates if c["temporal_scope"] == "historical"]
    outside_candidates = [
        c for c in candidates if c["temporal_scope"] not in {"current_quarter", "historical"}
    ]
    warnings.sort(
        key=lambda w: (not w["affects_current_quarter"], -float(w.get("ratio") or 0)),
    )
    candidates.sort(
        key=lambda c: (
            not c["affects_current_quarter"],
            -abs(math.log(float(c.get("ratio_to_neighbor_geomean") or 1))),
        ),
    )
    current_review_items = (
        len(stale) + len(duplicates) + len(current_candidates)
        + sum(w["affects_current_quarter"] for w in review.issues)
    )
    historical_review_items = len(historical_candidates) + sum(
        w["temporal_scope"] == "historical" for w in review.issues)
    review_items = len(stale) + len(duplicates) + len(candidates) + len(review.issues)
    return {
        **({"quality_gate": gate} if include_gate else {}),
        "summary": {
            "current_quarter": current_quarter,
            "funds_scanned": len(by_fund),
            "series_points": sum(len(seq) for seq in by_fund.values()),
            "stale_funds": len(stale),
            "duplicate_labels": len(duplicates),
            "unit_scale_candidates": len(candidates),
            "amendment_warnings": len(amendment_warnings),
            "portfolio_warnings": len(portfolio_warnings),
            "current_unit_scale_candidates": len(current_candidates),
            "historical_unit_scale_candidates": len(historical_candidates),
            "current_review_items": current_review_items,
            "historical_review_items": historical_review_items,
            "outside_current_quarter_review_items": (
                len(outside_candidates)
                + sum(w["temporal_scope"] not in {"current_quarter", "historical"}
                      for w in review.issues)
            ),
            "review_items": review_items,
        },
        "warnings": warnings,
        "freshness_warnings": stale[:500],
        "duplicate_label_warnings": duplicates[:500],
        "unit_scale_candidates": candidates[:500],
        "amendment_warnings": amendment_warnings[:500],
        "portfolio_warnings": portfolio_warnings[:500],
        "notes": [
            "Warnings are read-only data-quality signals, not automatic corrections.",
            "Historical findings remain visible for audit but do not by themselves fail the current-quarter signal gate.",
            "The automated quality gate excludes non-trusted funds from product signals.",
            "Human review is not required for routine publication; only DB repairs need operator action.",
        ],
    }


def compact_quality_summary(summary, gate):
    """Public first paint: counts only, without any individual decision."""
    return {
        "summary": {key: summary[key] for key in (
            "current_quarter", "current_review_items", "historical_review_items",
            "current_status", "status",
        )},
        "quality_gate": {"summary": {key: gate[key] for key in (
            "active_funds", "signal_eligible_funds", "comparable_funds",
        )}},
    }


def quality_view(inputs, threshold, limit, *, summary_only=False):
    """Apply display filters to an independent view, never to the signal gate."""
    limit = max(1, min(int(limit), 500))
    warnings = [w for w in inputs["warnings"] if w["ratio"] >= threshold]
    current = sum(w["affects_current_quarter"] for w in warnings)
    historical = sum(w["temporal_scope"] == "historical" for w in warnings)
    summary = dict(inputs["summary"])
    summary["review_items"] += len(warnings)
    summary["current_review_items"] += current
    summary["historical_review_items"] += historical
    summary["outside_current_quarter_review_items"] += len(warnings) - current - historical
    summary.update(aum_jump_warnings=len(warnings), current_aum_jump_warnings=current,
                   historical_aum_jump_warnings=historical,
                   status="review" if summary["review_items"] else "ok",
                   current_status="review" if summary["current_review_items"] else "ok")
    if summary_only:
        return compact_quality_summary(summary, inputs["quality_gate"]["summary"])
    report = {**inputs, "summary": summary, "warnings": warnings[:limit],
              "parameters": {"aum_jump_threshold": float(threshold), "limit": limit}}
    for field in ("freshness_warnings", "duplicate_label_warnings", "unit_scale_candidates",
                  "amendment_warnings", "portfolio_warnings"):
        report[field] = inputs[field][:limit]
    return report


def quality_gate_report(
    store,
    active_ciks: set[str] | None = None,
    aum_jump_threshold: float = 100.0,
) -> dict[str, Any]:
    """Automatic commercial gate for signal eligibility.

    This is intentionally deterministic and conservative. The gate does not edit
    SEC-derived rows; it decides which funds are eligible for paid/product
    signals without requiring routine human validation.
    """
    return _quality_gate(_QualityReview(store, active_ciks, aum_jump_threshold))


def _quality_gate(review: _QualityReview, *, policy_threshold: float | None = None) -> dict[str, Any]:
    by_fund, current_quarter = review.by_fund, review.current_quarter
    warnings, candidates = review.warnings, review.candidates
    # Display filters must never change published signal eligibility.
    if policy_threshold is not None and policy_threshold != review.threshold:
        warnings = _aum_jump_warnings(by_fund, policy_threshold)
        _annotate_temporal_scope(current_quarter, warnings, [])
    stale, duplicates = review.stale, review.duplicates

    decisions: dict[str, dict[str, Any]] = {}
    for fund in review.funds:
        cik = fund["cik"]
        row = review.current.get(cik)
        decisions[cik] = {
            "cik": cik,
            "label": fund["label"],
            "manager": fund.get("manager"),
            "status": "trusted",
            "signal_eligible": True,
            "latest_filing": _filing_payload(row) if row else None,
            "series_points": len(by_fund.get(cik, [])),
            "reasons": [],
        }
        if row is None:
            decisions[cik]["status"] = "quarantined"
            _add_reason(decisions[cik], "missing_latest_filing")
            continue
        if cik in ARCHIVES and current_quarter and current_quarter >= ARCHIVES[cik]["since"]:
            decisions[cik]["status"] = "quarantined"
            _add_reason(decisions[cik], ARCHIVES[cik]["reason"])

    for issue in review.issues:
        if not issue["affects_current_quarter"]:
            continue
        decision = decisions[issue["fund"]["cik"]]
        decision["status"] = "quarantined"
        detail = {k: issue["filing"][k] for k in ("accession", "report_date", "composition_status")}
        detail.update({k: issue[k] for k in ("direction", "divergent", "comparable", "previous_available")
                       if k in issue})
        _add_reason(decision, issue["type"], detail)

    for warning in stale:
        fund = warning.get("fund") or {}
        cik = fund.get("cik")
        if cik in decisions:
            decisions[cik]["status"] = _downgrade(decisions[cik]["status"], "stale")
            _add_reason(decisions[cik], "stale_fund", {
                "latest_dataset_quarter": warning.get("latest_dataset_quarter"),
                "latest_fund_quarter": warning.get("latest_fund_quarter"),
                "quarters_behind": warning.get("quarters_behind"),
            })

    for warning in warnings:
        fund = warning.get("fund") or {}
        cik = fund.get("cik")
        if cik not in decisions or not warning.get("affects_current_quarter"):
            continue
        severity = warning.get("severity")
        status = "quarantined" if severity == "critical" else "degraded"
        decisions[cik]["status"] = _downgrade(decisions[cik]["status"], status)
        _add_reason(decisions[cik], "current_aum_jump", {
            "severity": severity,
            "ratio": warning.get("ratio"),
            "direction": warning.get("direction"),
            "current_quarter": current_quarter,
        })

    for candidate in candidates:
        fund = candidate.get("fund") or {}
        cik = fund.get("cik")
        if cik in decisions and candidate.get("affects_current_quarter"):
            decisions[cik]["status"] = _downgrade(decisions[cik]["status"], "quarantined")
            _add_reason(decisions[cik], "unit_scale_candidate", {
                "action": candidate.get("action"),
                "ratio_to_neighbor_geomean": candidate.get("ratio_to_neighbor_geomean"),
                "anomaly_quarter": candidate.get("anomaly_quarter"),
                "current_quarter": current_quarter,
            })

    for warning in duplicates:
        for fund in warning.get("funds", []):
            cik = fund.get("cik")
            if cik in decisions:
                decisions[cik]["status"] = _downgrade(decisions[cik]["status"], "quarantined")
                _add_reason(decisions[cik], "duplicate_label", {
                    "label": warning.get("label"),
                    "normalized_label": warning.get("normalized_label"),
                })

    for decision in decisions.values():
        if decision["status"] != "trusted":
            decision["signal_eligible"] = False
        decision["moves_eligible"] = decision["signal_eligible"] and decision["cik"] in review.comparable_ciks
        if not decision["reasons"]:
            _add_reason(decision, "passed_automated_quality_gate")

    ordered = sorted(decisions.values(), key=lambda d: (STATUS_RANK[d["status"]], d["label"], d["cik"]))
    summary = {
        "status": "ok" if all(d["status"] == "trusted" for d in ordered) else "gated",
        "active_funds": len(ordered),
        "trusted_funds": len([d for d in ordered if d["status"] == "trusted"]),
        "degraded_funds": len([d for d in ordered if d["status"] == "degraded"]),
        "stale_funds": len([d for d in ordered if d["status"] == "stale"]),
        "quarantined_funds": len([d for d in ordered if d["status"] == "quarantined"]),
        "signal_eligible_funds": len([d for d in ordered if d["signal_eligible"]]),
        "comparable_funds": sum(d["moves_eligible"] for d in ordered),
    }
    return {
        "summary": summary,
        "current_quarter": current_quarter,
        "trusted_ciks": [d["cik"] for d in ordered if d["signal_eligible"]],
        "comparable_ciks": [d["cik"] for d in ordered if d["moves_eligible"]],
        "excluded_ciks": [d["cik"] for d in ordered if not d["signal_eligible"]],
        "funds": ordered,
        "policy": {
            "mode": "automated_fail_closed",
            "human_review_required_for_routine_publication": False,
            "signal_rule": "Only trusted funds are eligible for scores, consensus and watchlist signals.",
            "movement_rule": "Changes require two usable consecutive quarter ends for the same CIK.",
            "historical_rule": "Historical findings remain auditable but do not exclude a fund unless they affect the current quarter-over-quarter signal window.",
            "statuses": {
                "trusted": "eligible for product signals",
                "degraded": "visible for audit, excluded from product signals",
                "stale": "visible for audit/history, excluded from current signals",
                "quarantined": "retained in DB, excluded from product signals",
            },
        },
    }


def trusted_signal_ciks(store, active_ciks: set[str] | None = None) -> set[str]:
    return set(quality_gate_report(store, active_ciks=active_ciks)["trusted_ciks"])
