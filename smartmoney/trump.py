"""Descriptive 13F comparisons on the same published, verified panel as Watch."""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from statistics import median

from .confluence_cache import cache_health, database_stamp
from .exposure import filing_values, read_pairs, summarize
from .exposure_prices import reference as price_reference
from .trump_profiles import PROFILES
from .trump_identity import REVIEWED
from .watch_api import _reading
from .watch_metrics import ACCESSION, INDEX_SYMBOL, quarters
from .watch_store import PAGE_BYTES, PAGE_LIMIT, encode, expand_row

MOVES = ("entries", "adds", "trims", "exits", "holds")
PAGE_SIZE = 12


def _snapshot(db, meta):
    periods = meta["periods"]
    funds = set(meta["funds"])
    selected = funds.intersection(PROFILES)
    compact = meta.get("compact") if not meta["pages"] else None
    pages = compact["pages"] if compact else meta["pages"]
    if (sorted(funds) != meta["funds"] or periods != quarters(periods[0])
            or hashlib.sha256(encode(meta["funds"]).encode()).hexdigest()[:16] != meta["cohort"]
            or not all(re.fullmatch(r"[0-9]{10}", cik) for cik in funds)
            or not 1 <= len(pages) <= PAGE_LIMIT):
        raise ValueError("Invalid panel")

    rows = {}
    names = {}
    for digest in pages:
        page = db.execute("SELECT payload FROM pages WHERE digest=?", (digest,)).fetchone()
        if (not page or len(page[0]) > PAGE_BYTES
                or hashlib.sha256(page[0].encode()).hexdigest() != digest):
            raise ValueError("Invalid panel page")
        for ticker, data in json.loads(page[0]).items():
            if compact:
                data = expand_row(data, compact["sources"])
            if (ticker in rows or not INDEX_SYMBOL.fullmatch(ticker) or data["quarter"] != periods[0]
                    or type(data["splitsChecked"]) is not bool):
                raise ValueError("Inconsistent panel security")
            seen = set()
            moves = []
            for manager in data["managers"]:
                cik, move, accession = manager["cik"], manager["move"], manager["accession"]
                if (cik not in funds or cik in seen or move not in MOVES
                        or not ACCESSION.fullmatch(accession)):
                    raise ValueError("Inconsistent panel manager")
                seen.add(cik)
                names[cik] = manager.get("name") or cik
                moves.append((cik, move, accession))
            if not moves or any(sum(m == k for _, m, _ in moves) != data[k] for k in MOVES):
                raise ValueError("Inconsistent movement totals")
            rows[ticker] = (moves, data["splitsChecked"])
    if not rows or len(rows) != sum(meta["segments"]["all"]):
        raise ValueError("Incomplete panel")
    return {"input_sha256": meta["input_sha256"], "periods": periods[:2], "observed": meta["observed"], "selected": sorted(selected),
            "others": sorted(funds - selected), "rows": rows, "names": names, "weights": read_pairs(db, meta, rows)}


def read_panel(directory, market_path, cached, *, require_groups=True):
    # Revalidate age, journal and current input digest even on cache hits.
    def project(db, meta):
        version = stamp, encode(meta)
        panel = cached("trump", lambda: _snapshot(db, meta), version=version, immutable_snapshot=True)
        return {**panel, "revision": version}

    try:
        stamp = database_stamp(Path(directory) / "watch-v1.db")
        panel = _reading(Path(directory), market_path, None, project=project)
        if panel and require_groups and not (panel["selected"] and panel["others"]):
            return None
        if panel:
            prices, excluded, price_revision = price_reference(directory, panel["periods"][0], cached)
            version = panel["revision"], price_revision
            pairs = cached("trump_weights", lambda: {t: v for t, v in panel["weights"].items() if t not in excluded},
                           version=version, immutable_snapshot=True) if excluded else panel["weights"]
            return {**panel, "weights": pairs, "prices": prices, "revision": version}
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, IndexError, AttributeError, RecursionError):
        return None


def _counts(moves, size):
    counts = dict.fromkeys(MOVES, 0)
    for _, move, _ in moves:
        counts[move] += 1
    counts["net"] = counts["entries"] + counts["adds"] - counts["trims"] - counts["exits"]
    counts["net_pct"] = round(100 * counts["net"] / size, 2)
    return counts


def _gaps(diffs, denominator):
    """Keep integer net differences until the last conversion to percentage points."""
    absolute = [abs(d) for d in diffs]
    size = len(diffs)
    return {"symbols": size,
            "absolute": {"mean_pp": 100 * sum(absolute) / (size * denominator),
                         "median_pp": 100 * median(absolute) / denominator},
            "signed": {"mean_pp": 100 * sum(diffs) / (size * denominator),
                       "median_pp": 100 * median(diffs) / denominator}}


def build_comparison(panel, base, reference):
    """Compute each security once for the current panel and benchmark."""
    from .api import _sec_issuer_symbol

    selected = set(panel["selected"])
    n = len(selected)
    m = len(panel["others"]) + (n if base == "global" else 0)
    ranked = []
    opposed = same = 0
    weighted = divergences = 0
    pairs = panel.get("weights", {})
    diffs = []
    by_sector = defaultdict(list)
    index = reference["index"] if reference else {}
    historical = REVIEWED.get(tuple(panel["periods"]), {})
    for ticker, (moves, checked) in panel["rows"].items():
        left = _counts((row for row in moves if row[0] in selected), n)
        right = _counts((row for row in moves if base == "global" or row[0] not in selected), m)
        diff = left["net"] * m - right["net"] * n
        opposite = left["net"] * right["net"] < 0
        opposed += opposite
        same += left["net"] * right["net"] > 0
        # Summary describes the entire comparison, independent of detail filters.
        diffs.append(diff)
        record = {}
        if reference:
            record = index.get(_sec_issuer_symbol(ticker, index), {"sector": "unknown"})
            if ticker in historical and record.get("issuer_cik") not in (None, historical[ticker].cik):
                # Never borrow the sector or anomaly score of a later ticker owner.
                record = {"sector": "unknown"}
            by_sector[record["sector"]].append(diff)
        lines = pairs.get(ticker)
        gap = None
        divergent = None
        if lines:
            divergent = False
            close = panel.get("prices", {}).get(ticker)
            for group, subset in ((left, [v for c, v in lines.items() if c in selected]),
                                  (right, [v for c, v in lines.items() if base == "global" or c not in selected])):
                group["exposure"] = summarize(subset, group["net"], close)
                divergent |= bool(group["exposure"] and group["exposure"]["divergent"])
            if left["exposure"] and right["exposure"]:
                gap = round(left["exposure"]["mean_change_bp"] - right["exposure"]["mean_change_bp"], 6)
            weighted += 1
            divergences += divergent
        ranked.append((-abs(diff), ticker, diff, {
            "ticker": ticker, "selection": left, "benchmark": right,
            "weight_gap_bp": gap, "divergent": divergent,
            "gap_pp": round(100 * diff / (n * m), 2), "opposite": opposite,
            "splits_checked": checked or ticker in panel.get("prices", {}), **record,
        }))
    ranked.sort()
    by_weight = sorted((entry for entry in ranked if entry[3]["weight_gap_bp"] is not None),
                       key=lambda entry: (-abs(entry[3]["weight_gap_bp"]), entry[1]))
    summary = {**_gaps(diffs, n * m), "opposite": opposed, "same": same,
               "weighted_symbols": weighted, "divergent_symbols": divergences if weighted else None,
               "neutral": len(diffs) - opposed - same, "scope": "all_symbols"}
    sectors = None
    if reference:
        sectors = {"observed": reference["observed"], "classification": "SIC",
                   "classified": sum(len(v) for k, v in by_sector.items() if k not in ("funds", "unknown")),
                   "funds": len(by_sector.get("funds", ())), "unknown": len(by_sector.get("unknown", ())),
                   "groups": {key: _gaps(values, n * m) for key, values in by_sector.items()}}
    header = {"schema": "13flow/trump/v1", "periods": panel["periods"], "observed": panel["observed"],
            "summary": summary, "sectors": sectors,
            "base": base, "selection_size": n, "benchmark_size": m,
            "selection_ciks": panel["selected"], "other_ciks": panel["others"],
            "symbols": len(panel["rows"]), "opposite_count": opposed}
    return header, ranked, by_weight


def compare(panel, base="others", view="all", query="", page=1, *, reference=None, sector="", prepared=None,
            filings_for=None):
    """Keep rankings unchanged; only materialize filings for the requested ticker or the full API."""
    header, ranked, by_weight = prepared if prepared is not None else build_comparison(panel, base, reference)
    if view == "weight":
        ranked = by_weight
    if view not in ("all", "weight") or query or sector:
        ranked = [entry for entry in ranked if (
            (not sector or entry[3].get("sector") == sector) and query in entry[1]
            and (view != "opposite" or entry[3]["opposite"])
            and (view != "higher" or entry[2] > 0) and (view != "lower" or entry[2] < 0)
            and (view != "divergent" or entry[3]["divergent"])
        )]
    pages = max(1, (len(ranked) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    result = []
    pairs = panel.get("weights", {})
    for _, ticker, _, row in ranked[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]:
        item = dict(row)
        if filings_for is None or filings_for == ticker:
            filings = [{"cik": cik, "move": move, "accession": acc}
                       for cik, move, acc in panel["rows"][ticker][0]]
            if ticker in pairs:
                for filing in filings:
                    filing.update(filing_values(pairs[ticker][filing["cik"]]))
            item["filings"] = filings
        result.append(item)
    return {**header, "sector": sector, "view": view, "matched": len(ranked),
            "page": page, "pages": pages, "rows": result}


def sector_chart(data, measure):
    """Order SIC divisions by amplitude and keep non-sector groups separate."""
    groups = data["sectors"]["groups"]
    keys = sorted((k for k in groups if k not in ("funds", "unknown")),
                  key=lambda k: (-abs(groups[k][measure]["mean_pp"]), k))
    maximum = max(abs(value) for group in groups.values() for value in group[measure].values())
    step = 2 if measure == "absolute" else 1
    scale = max(step, math.ceil(maximum / step) * step)
    return {"divisions": keys, "other": [k for k in ("funds", "unknown") if k in groups],
            "scale": scale}


def _issuer_rows(panel, snapshot):
    """Project the verified ranking once, retaining only public issuer fields."""
    selected = set(panel["selected"])
    holdings = {}
    for ticker, (moves, _) in panel["rows"].items():
        holders = [c for c, move, _ in moves if c in selected and move != "exits"]
        if holders:
            holdings[ticker] = holders
    rows = []
    if len(snapshot.details) != len(snapshot.rows):
        raise ValueError("Duplicate issuer")
    for ticker, raw in snapshot.details.items():
        if not INDEX_SYMBOL.fullmatch(ticker):
            raise ValueError("Invalid issuer")
        if ticker not in holdings:
            continue
        signal = json.loads(raw)
        insider = signal["insider"]
        buy, sell = insider["buy_value_usd"], insider["sell_value_usd"]
        if (not all(type(v) in (float, int) and math.isfinite(v) and v >= 0 for v in (buy, sell))
                or type(insider["n_buyers"]) is not int or insider["n_buyers"] < 0
                or insider["window_days"] != 90 or not isinstance(signal["issuer_name"], str)):
            raise ValueError("Invalid issuer data")
        rows.append({"ticker": ticker, "issuer": signal["issuer_name"], "holders": holdings[ticker],
                     "buy_usd": buy, "sell_usd": sell, "buyers": insider["n_buyers"]})
    return holdings, rows


def issuer_activity(panel, snapshot_for, market_path, cached, fund="", kind="", query="", page=1):
    """Filter the existing verified 90-day feed to current positions, excluding exits."""
    try:
        snapshot = snapshot_for(90)
        scope = snapshot.receipt["metadata"]["universe_coverage"]
        if (scope["report_date"] != panel["periods"][0] or scope["input_sha256"] != panel["input_sha256"]
                or not cache_health(market_path, 90, receipt=snapshot.receipt)["edgar_refresh_verified"]):
            return None
        holdings, rows = cached("trump_issuers", lambda: _issuer_rows(panel, snapshot),
                                version=(panel["revision"], snapshot.stamp), immutable_snapshot=True)
        held = len(holdings)
        if fund:
            held = sum(fund in holders for holders in holdings.values())
            rows = [r for r in rows if fund in r["holders"]]
        key = "sell_usd" if kind == "S" else "buy_usd"
        ranked = sorted((r for r in rows if query in r["ticker"] and (not kind or r[key] > 0)),
                        key=lambda r: (-r[key], r["ticker"]))
        pages = max(1, (len(ranked) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, pages)
        return {"schema": "13flow/trump/issuers/v1", "observed": snapshot.receipt["generated_at"],
                "report_date": scope["report_date"], "window_days": 90, "selection_ciks": panel["selected"],
                "held": held, "covered": len(rows), "matched": len(ranked),
                "with_purchases": sum(r["buy_usd"] > 0 for r in rows),
                "with_sales": sum(r["sell_usd"] > 0 for r in rows),
                "page": page, "pages": pages, "rows": ranked[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]}
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
        return None
