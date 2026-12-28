"""
Read-only JSON endpoint for the Confluence feature. Drop-in blueprint matching the
existing api.py conventions (read-only, JSON, no mutation).

Wire-in (one line in your create_app):

    from .api_signals import make_signals_blueprint
    app.register_blueprint(make_signals_blueprint(provider))

`provider` is anything implementing `confluence(window_days) -> list[ConfluenceSignal]`.
A reference `StoreConfluenceProvider` is sketched below: it reads institutional
accumulation from your existing store and pulls Form 4s via forms4.Form4Client.

For explicit demo/preview mode, `SampleConfluenceProvider` returns the same shape the
dashboard expects. Production should use a live provider or a precomputed cache file; it
must not silently fall back to sample data.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple, Protocol

from flask import Blueprint, Response, current_app, jsonify, request

from .cockpit import ranking_response
from .crosssignal import (
    ConfluenceSignal, InsiderActivity, InsiderBuyer, InstitutionalSignal,
    aggregate_insider_activity, build_confluence,
)


class ConfluenceProvider(Protocol):
    def confluence(self, window_days: int) -> list[ConfluenceSignal]:
        ...


class ConfluenceUnavailable(RuntimeError):
    """Raised when no live/cache Confluence data can be served."""


class UnconfiguredConfluenceProvider:
    def confluence_metadata(self) -> dict:
        return {
            "provider": "unconfigured",
            "demo_mode": False,
            "sample_data": False,
        }

    def confluence(self, window_days: int) -> list[ConfluenceSignal]:
        raise ConfluenceUnavailable(
            "Confluence live data is not configured and no precomputed cache is available. "
            "Enable SMARTMONEY_CONFLUENCE_LIVE=1 with SEC_UA, publish confluence-<window>.json "
            "with run.py --confluence, or set SMARTMONEY_CONFLUENCE_DEMO=1 only for explicit demos."
        )


def default_methodology_metadata() -> dict:
    return {
        "score_interpretation": (
            "Ordinal exploratory ranking from 0 to 100; not a probability, not a calibrated "
            "historical frequency, and not an expected return estimate."
        ),
        "calibration_status": "not_calibrated_on_live_history",
        "validation_status": "hypothesis_not_live_validated",
        "backtest_status": (
            "Backtest harness available; no published point-in-time live-history "
            "out-of-sample result is attached to this score version."
        ),
        "weight_policy": (
            "Default weights are heuristic judgement parameters. Optimized weights must be "
            "reported separately with their train/validation/test split, feature version, "
            "and out-of-sample evidence."
        ),
        "effective_universe": {
            "institutional": (
                "The latest revision per tracked manager and report date is used; "
                "explicit amendments are composed and incomplete chains are excluded from signals."
            ),
            "insider": (
                "Production Confluence scans Form 4 only for tickers with meaningful "
                "tracked-fund accumulation. "
                "This is an SEC-rate-limit control, not a complete insider-universe crawl."
            ),
        },
        "filing_scope_boundary": {
            "form_13f": (
                "Form 13F exposes delayed long US reportable securities. It does not expose "
                "shorts, most international holdings, bonds, full derivatives exposure, "
                "intra-quarter trading, or positions temporarily omitted through confidential "
                "treatment."
            ),
            "form_4": (
                "Confluence uses normalized Table I Form 4 transactions and treats open-market "
                "P/S activity as the usable rail. Table II derivative rows, 10b5-1 plan flags, "
                "multi-owner attribution nuances and weighted-average price footnotes are not "
                "fully modeled in the live score yet."
            ),
        },
        "validation_protocol": {
            "train": "2014-01-01 through 2022-12-31",
            "validation": "2023-01-01 through 2024-12-31",
            "test": "2025-01-01 through 2026-12-31",
            "forward_horizons_days": [20, 60, 120],
            "required_controls": [
                "point-in-time feature availability",
                "tradable universe and liquidity rules",
                "adjusted prices including delistings where available",
                "transaction costs, execution lag, and rebalance frequency",
                "sector, size, and beta neutralization",
                "confidence intervals, permutation tests, and walk-forward stability",
                "baselines: insider-only, fund-count-only, confluence-without-score, equal-weight",
            ],
        },
        "quantitative_evidence_boundary": (
            "Current production score is a transparent hypothesis and ranking heuristic. "
            "It must not be described as validated until a frozen version passes the "
            "published out-of-sample protocol."
        ),
        "known_limitations": [
            "Feature half-lives, seniority multipliers, dollar caps, saturation curves, and "
            "agreement bonus are judgement parameters until sensitivity tables and live "
            "historical validation are published.",
            "The agreement bonus can overlap with information already present in the "
            "institutional and insider pillars.",
            "Fund-count and dollar variables depend on the tracked-fund universe size.",
            "The effective Form 4 universe is partial in production: insider filings are "
            "looked up only for tickers that pass the institutional accumulation scan "
            "threshold, so insider-only, distribution, and divergent categories are not "
            "exhaustive.",
            "Form 4 parsing currently focuses on Table I transaction rows; derivative Table II "
            "activity, 10b5-1 plan flags, multi-owner attribution and price footnotes remain "
            "methodology limits until explicitly modeled.",
            "The score currently excludes valuation, liquidity, market cap, sector, market "
            "regime, and base-rate returns.",
            "Quadrants describe direction; the numeric score describes heuristic intensity, "
            "so quadrant and rank can diverge.",
        ],
    }


def confluence_payload(signals, window: int, min_score: float = 0.0,
                       metadata: dict | None = None) -> dict:
    """Assemble the endpoint's JSON (KPIs + per-signal dicts) from a list of signals.
    Shared by the live endpoint and the precompute CLI so a cached file is identical in
    shape to a live response."""
    payload = [s.to_dict() for s in signals if s.score >= min_score]
    conviction = [s for s in signals if s.quadrant == "conviction"]
    kpis = {
        "n_signals": len(payload),
        "n_conviction": len(conviction),
        "n_csuite_clusters": sum(
            1 for s in signals
            if s.insider.n_c_suite_buyers and s.insider.is_cluster
        ),
        "top_ticker": signals[0].ticker if signals else None,
        "top_score": round(signals[0].score, 1) if signals else None,
        "insider_buy_usd": round(sum(s.insider.buy_value_usd for s in signals), 2),
        "window_days": window,
    }
    meta = default_methodology_metadata()
    if metadata:
        meta.update(metadata)
    result = {"metadata": meta, "kpis": kpis, "signals": payload}
    if meta.get("generated_at"):
        result["generated_at"] = meta["generated_at"]
    return result


def confluence_cache_metadata(payload: dict, *, now: datetime | None = None) -> dict:
    """Keep the producer's calculation time; a cache read is not an EDGAR refresh."""
    now = now or datetime.now(timezone.utc)
    generated = payload.get("generated_at")
    age = None
    try:
        parsed = datetime.fromisoformat(str(generated).replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            elapsed = (now - parsed).total_seconds()
            if elapsed >= 0:
                age = int(elapsed)
    except (TypeError, ValueError):
        pass
    status = "unknown" if age is None else "stale" if age > 26 * 3600 else "fresh"
    recorded = payload.get("metadata")
    recorded = recorded if isinstance(recorded, dict) else {}
    receipt = recorded.get("edgar_refresh") or {}
    source_age = None
    if "oldest_source_checked_at" in receipt:
        try:
            checked = datetime.fromisoformat(receipt["oldest_source_checked_at"])
            if checked.tzinfo is not None and 0 <= (now - checked).total_seconds():
                source_age = int((now - checked).total_seconds())
        except (ValueError, TypeError):
            pass
        if source_age is None or age is None or source_age < age:
            status = "unknown"
        elif source_age > 26 * 3600:
            status = "stale"
    return {
        "served_from_cache": True,
        "cache_status": status,
        "cache_age_seconds": age,
        "source_age_seconds": source_age,
        "cache_stale_after": "PT26H",
        "edgar_refresh_verified": status == "fresh" and recorded.get("edgar_refresh_verified") is True,
    }


def public_confluence_metadata(recorded: dict) -> dict:
    """Keep the original research receipts, not the producer's settings or old prose."""
    meta = default_methodology_metadata()
    for key in ("provider", "generated_at", "demo_mode", "sample_data", "edgar_refresh_verified"):
        if key in recorded:
            meta[key] = recorded[key]
    fields = {
        "edgar_refresh": ("started_at", "completed_at", "issuers_requested", "issuers_checked",
                          "issuer_failures", "issuers_reused", "filings_downloaded", "filings_cached",
                          "non_issuer_filings", "oldest_source_checked_at", "as_of_date"),
        "universe_coverage": ("report_date", "input_sha256", "movement_revision", "candidate_tickers", "eligible_tickers",
                              "excluded_tickers", "ticker_aliases", "exclusion_boundary"),
        "cache_institutional_enrichment": ("report_date", "signals_enriched"),
        "institutional_enrichment": ("total_value_usd", "avg_weight_pct", "conviction_funds", "quarters_ago"),
    }
    for section, keys in fields.items():
        values = recorded.get(section)
        if isinstance(values, dict):
            meta[section] = {k: values[k] for k in keys if k in values}
    if "cache_institutional_enrichment" in meta:
        meta["cache_institutional_enrichment"]["source"] = "reported_13f_holdings"
    policy = recorded.get("collection_policy")
    threshold = policy.get("scan_min_funds") if isinstance(policy, dict) else None
    if meta.get("demo_mode") or meta.get("sample_data"):
        meta["effective_universe"] = "Explicit demo dataset; not production data."
    elif type(threshold) is int and threshold > 0:
        meta["collection_policy"] = {"scan_min_funds": threshold}
        meta["effective_universe"] = (
            f"Form 4 coverage requires at least {threshold} tracked fund(s) opening or adding "
            "in the latest 13F quarter and an SEC issuer match. Up to 60 recent Form 4/4A "
            "filings are checked per issuer. Filings for another issuer where the company "
            "is only a reporting owner are excluded. Insider-only and distribution signals "
            "are not exhaustive. See the oldest source check for freshness."
        )
    return meta


def _public_confluence(payload: dict, health: dict | None = None) -> dict:
    out = {k: payload[k] for k in ("generated_at", "signals", "kpis") if k in payload}
    out["metadata"] = public_confluence_metadata(payload.get("metadata") or {})
    if health:
        out["metadata"].update(health)
    return out


def _dashboard_summary(payload: dict) -> dict:
    """Keep the entire ranking without transmitting per-company evidence."""
    meta = payload["metadata"]
    return {
        "schema": "13flow/confluence-summary/v1",
        "generated_at": payload["generated_at"],
        "kpis": payload["kpis"],
        "metadata": {
            **{key: meta[key] for key in ("score_interpretation", "effective_universe", "served_from_cache",
                                          "cache_status", "edgar_refresh_verified", "demo_mode", "sample_data")
               if key in meta},
            "universe_coverage": {"report_date": meta.get("universe_coverage", {}).get("report_date")},
        },
        "index": [
            [s["ticker"], s["issuer_name"], s["quadrant"], s["quadrant_label"], s["score"], s["x"], s["y"],
             s["institutional"]["funds_accumulating"], s["insider"]["n_buyers"], s["insider"]["buy_value_usd"]]
            for s in payload["signals"]
        ],
    }


def confluence_preview(summary: dict) -> dict:
    """First twelve ranked signals, with KPIs for the entire snapshot."""
    return {**summary, "schema": "13flow/confluence-preview/v1", "index": summary["index"][:12]}


class _Snapshot(NamedTuple):
    stamp: tuple
    receipt: dict
    summaries: dict
    previews: dict
    details: dict
    page_details: dict
    rows: tuple
    kpis: dict
    metadata: dict
    legacy_metadata: dict | None


def make_signals_blueprint(provider: ConfluenceProvider, cache_dir=None, cache_enricher=None,
                           *, db_path=None) -> Blueprint:
    bp = Blueprint("signals", __name__)

    @lru_cache(maxsize=3)
    def cockpit_snapshot(path, stamp, window):
        from .confluence_cache import read_cache, snapshot_receipt

        payload = read_cache(path, stamp=stamp)
        receipt = snapshot_receipt(payload, window)
        public = _public_confluence(payload)
        # Cache bytes, not three expanded trees of portfolio data per worker.
        # The receipt is rechecked on every request, independently of this cache.
        summaries, previews = {}, {}
        try:
            summary = _dashboard_summary(public)
        except (KeyError, TypeError):
            # Older receipts can support a detail without the ranking's fields.
            pass
        else:
            for state in ("fresh", "stale"):
                summary["metadata"].update(served_from_cache=True, cache_status=state,
                                           edgar_refresh_verified=state == "fresh")
                summaries[state] = jsonify(summary).get_data()
                previews[state] = jsonify(confluence_preview(summary)).get_data()
        details, page_details, rows = {}, {}, []
        for signal in payload["signals"]:
            encoded = current_app.json.dumps(signal, separators=(",", ":")).encode()
            details.setdefault(signal["ticker"], encoded)
            if window == 90:
                # HTML lookups ignore case; preserve the first match and the API's exact keys.
                page_details.setdefault(signal["ticker"].upper(), encoded)
            rows.append((signal.get("score"), encoded))
        legacy_metadata = None if payload["metadata"].get("institutional_enrichment") else payload["metadata"]
        return _Snapshot(stamp, receipt, summaries, previews, details, page_details, tuple(rows), public["kpis"],
                         public["metadata"], legacy_metadata)

    def published_snapshot(window):
        from .confluence_cache import snapshot_stamp
        path = Path(cache_dir) / f"confluence-{window}.json"
        return cockpit_snapshot(path, snapshot_stamp(path), window)

    @bp.record_once
    def register_snapshot(state):
        state.app.extensions["confluence_snapshot"] = published_snapshot
        state.app.extensions["confluence_receipt"] = lambda window: published_snapshot(window).receipt

    def full_response(snapshot, health, min_score):
        # Keep the ordered rows, including repeated tickers, separate from the
        # detail lookup. No cache entry per user-provided score threshold.
        rows = [raw for score, raw in snapshot.rows if not min_score or score >= min_score]
        header = {"generated_at": snapshot.receipt["generated_at"],
                  "kpis": {**snapshot.kpis, "n_signals": len(rows)},
                  "metadata": {**snapshot.metadata, **health}}
        if cache_enricher and snapshot.legacy_metadata is not None:
            # Legacy enrichment mutates the selected rows. Give it a private copy.
            payload = {**header, "metadata": dict(snapshot.legacy_metadata),
                       "signals": [json.loads(row) for row in rows]}
            return jsonify(_public_confluence(cache_enricher(payload), health))
        # Join only JSON values already encoded by the application. The ages
        # and attestation belong to this request, not the cached ranking.
        prefix = current_app.json.dumps(header, separators=(",", ":")).encode()
        body = b"".join((prefix[:-1], b',"signals":[', b",".join(rows), b"]}\n"))
        return Response(body, mimetype="application/json")

    def from_cockpit(snapshot, view, window, ticker, revision, health, min_score):
        if not view:
            return full_response(snapshot, health, min_score)
        if view == "preview":
            return ranking_response(snapshot.previews[health["cache_status"]])
        if view == "summary":
            raw = snapshot.summaries[health["cache_status"]]
            if min_score:
                summary = json.loads(raw)
                summary["index"] = [s for s in summary["index"] if s[4] >= min_score]
                summary["kpis"]["n_signals"] = len(summary["index"])
                raw = jsonify(summary).get_data()
            return ranking_response(raw)
        if revision != snapshot.receipt["generated_at"]:
            return jsonify({"error": "confluence_snapshot_changed"}), 409
        detail = snapshot.details.get(ticker)
        if detail is None:
            return jsonify({"error": "confluence_signal_not_found"}), 404
        signal = json.loads(detail)
        if cache_enricher and snapshot.legacy_metadata is not None:
            signal = cache_enricher({"generated_at": revision, "kpis": {},
                                      "metadata": dict(snapshot.legacy_metadata), "signals": [signal]})["signals"][0]
        return jsonify({"generated_at": revision, "window_days": window, "signal": signal})

    @bp.get("/api/signals/confluence")
    def confluence():
        try:
            window = max(7, min(365, int(request.args.get("window", 90))))
        except (TypeError, ValueError):
            window = 90
        try:
            min_score = max(0.0, min(100.0, float(request.args.get("min_score", 0))))
        except (TypeError, ValueError):
            min_score = 0.0
        view = request.args.get("view")
        ticker = request.args.get("ticker", "")
        revision = request.args.get("revision", "")
        if view not in {None, "preview", "summary", "detail"} or len(request.args.getlist("view")) > 1 or (
            view == "preview" and (min_score or ticker or revision)
        ) or (
            view == "detail" and (not 0 < len(ticker) <= 64 or not 0 < len(revision) <= 64 or min_score)
        ):
            return jsonify({"error": "invalid_confluence_view"}), 400

        # Fast path: serve a precomputed cache file if present (`run.py --confluence` writes it).
        # Keep published snapshot reads off EDGAR.
        if cache_dir:
            from .confluence_cache import cache_health
            try:
                snapshot = published_snapshot(window)
                health = cache_health(db_path, window, receipt=snapshot.receipt)
                if health["cache_status"] in {"fresh", "stale"}:
                    return from_cockpit(snapshot, view, window, ticker, revision, health, min_score)
            except FileNotFoundError:
                health = None
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                health = {"cache_status": "unverified", "edgar_refresh_verified": False}
            if health is not None:
                # Never turn invalidation into a visitor-triggered SEC crawl.
                return jsonify({
                    "error": "confluence_unavailable",
                    "message": "Confluence needs a verified refresh for the current 13F universe.",
                    "metadata": {**health, "served_from_cache": False},
                    "parameters": {"window_days": window, "min_score": min_score},
                }), 503

        if view in {"preview", "detail"}:
            # These views belong to a published snapshot. Do not fetch EDGAR on demand.
            return jsonify({"error": "confluence_unavailable"}), 503
        try:
            signals = provider.confluence(window)
        except ConfluenceUnavailable:
            metadata = getattr(provider, "confluence_metadata", lambda: {})()
            return jsonify({
                "error": "confluence_unavailable",
                "message": "Confluence data is unavailable for the requested window.",
                "metadata": public_confluence_metadata(metadata),
                "parameters": {"window_days": window, "min_score": min_score},
            }), 503
        metadata = getattr(provider, "confluence_metadata", lambda: {})()
        return jsonify(_public_confluence(confluence_payload(signals, window, min_score, metadata=metadata)))

    return bp


# ---------------------------------------------------------------------------
# Reference provider against the real store (sketch — wire to your store API)
# ---------------------------------------------------------------------------
class StoreConfluenceProvider:
    """
    Joins your existing 13F store with live Form 4s.

    `store` is expected to expose the institutional side per ticker. The exact method
    names depend on your store.py; adapt `_institutional()` to your schema. The two
    obvious sources you already persist:
      - consensus 'adds/opens' per ticker last quarter  -> funds_accumulating
      - consensus 'trims/exits' per ticker last quarter  -> funds_trimming
    """

    def __init__(self, store, form4_client):
        self._store = store
        self._f4 = form4_client

    def _institutional(self) -> dict[str, InstitutionalSignal]:
        # EXAMPLE adapter — replace bodies with your store's real queries.
        rows = self._store.consensus_accumulation()  # -> [{ticker, adds, trims, value, funds}]
        out: dict[str, InstitutionalSignal] = {}
        for r in rows:
            out[r["ticker"].upper()] = InstitutionalSignal(
                ticker=r["ticker"].upper(),
                funds_accumulating=int(r.get("adds", 0)),
                funds_trimming=int(r.get("trims", 0)),
                total_value_usd=float(r.get("value", 0.0)),
                fund_labels=tuple(r.get("funds", ())),
            )
        return out

    def _insider(self, tickers, window_days: int) -> dict[str, InsiderActivity]:
        out: dict[str, InsiderActivity] = {}
        for ticker, issuer_cik in tickers:  # store maps ticker -> issuer CIK
            forms = self._f4.insider_filings(issuer_cik, window_days=window_days)
            forms = [f for f in forms if f.issuer_ticker == ticker or not f.issuer_ticker]
            out[ticker.upper()] = aggregate_insider_activity(
                ticker, forms, window_days=window_days)
        return out

    def confluence(self, window_days: int) -> list[ConfluenceSignal]:
        inst = self._institutional()
        ticker_ciks = self._store.ticker_cik_map(list(inst))  # ticker -> issuer CIK
        ins = self._insider(ticker_ciks.items(), window_days)
        return build_confluence(inst, ins)


# ---------------------------------------------------------------------------
# Sample provider — zero network, zero DB. Lets the dashboard render live-shaped data.
# ---------------------------------------------------------------------------
class SampleConfluenceProvider:
    def confluence_metadata(self) -> dict:
        return {
            "provider": "sample_confluence",
            "demo_mode": True,
            "sample_data": True,
            "effective_universe": "Explicit demo dataset; not production data.",
        }

    def confluence(self, window_days: int) -> list[ConfluenceSignal]:
        from .sample_confluence import sample_signals
        return sample_signals(window_days)
