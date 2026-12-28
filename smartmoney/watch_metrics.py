"""Comparable 13F cohorts. No network, prices or inferred trades."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from datetime import date, timedelta
from statistics import median

from .stock_splits import split_between

SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9.-]{0,11}")
# Slash-delimited share classes are valid data keys, never URL path segments.
INDEX_SYMBOL = re.compile(r"(?:[A-Z0-9][A-Z0-9.-]{0,11}|[A-Z]{1,6}/[A-Z]{1,2})")
ACCESSION = re.compile(r"\d{10}-\d{2}-\d{6}", re.ASCII)


def quarters(latest):
    end = date.fromisoformat(latest)
    dates = []
    for _ in range(5):
        if end.month % 3 or (end + timedelta(days=1)).day != 1:
            raise ValueError("Invalid 13F period")
        dates.append(end.isoformat())
        end = end.replace(month=end.month - 2, day=1) - timedelta(days=1)
    return dates


def portfolio(rows):
    # Rank all reported long lines, even those without a resolved ticker.
    rows = sorted(rows, key=lambda p: (-p["value_usd"], p["cusip"]))
    result = {}
    for i, p in enumerate(rows):
        value, shares, weight = p["value_usd"], p["shares"], p["weight"]
        ticker = (p["ticker"] or "").strip().upper()
        if not (math.isfinite(value) and value >= 0 and math.isfinite(shares)
                and shares > 0 and 0 <= weight <= 1):
            # Keep its identity so an unusable observation cannot create
            # an apparent entry or exit in another fund or quarter.
            result[p["cusip"]] = [ticker, None]
            continue
        result[p["cusip"]] = [ticker, shares, value, weight, i < 10]
    return result


def _concentration(positions):
    if not positions:
        return None
    values = sorted((p[2] for p in positions), reverse=True)
    total = sum(values)
    return {"holders": len(values), "medianPct": round(median(p[3] for p in positions) * 100, 4),
            "topTen": sum(p[4] for p in positions),
            "topThreePct": round(100 * sum(values[:3]) / total, 4) if total else None}


def _change(before, after):
    if not before:
        return "entries"
    if not after:
        return "exits"
    delta = (after[1] - before[1]) / before[1]
    return "adds" if delta > .005 else "trims" if delta < -.005 else "holds"


def _suspect_split(previous, current):
    # A mechanical share multiplier paired with an inverse change in unit value
    # is ambiguous without a dated corporate-action record. Never infer a ratio.
    if not previous or not current or not previous[2] or not current[2]:
        return False
    ratio = current[1] / previous[1]
    scale = current[2] / previous[2]
    return (ratio >= 1.45 or ratio <= .69) and .8 <= scale <= 1.2


def _summarize(panel, cusip, periods, splits, weights, involved, trend_funds):
    # Use the same managers at both ends. Never bridge a missing quarter.
    paths = {}
    for cik in involved:
        filings = panel[cik]
        path = []
        for quarter in periods:
            if quarter not in filings:
                break
            path.append(filings[quarter]["positions"].get(cusip))
        if len(path) >= 2:
            paths[cik] = path

    def blocked(i):
        if split_between(cusip, periods[i+1], periods[i]):
            return True
        if splits is not None:
            return any(periods[i+1] < day <= periods[i] for day in splits)
        return any(len(path) > i+1 and _suspect_split(path[i+1], path[i]) for path in paths.values())

    stops = [blocked(i) for i in range(4)]
    if stops[0]:
        return None
    series = []
    for i in range(4):
        # A fixed panel across all four observations is required for a trend.
        fixed = [p[i] for p in paths.values() if len(p) >= 4 and p[i]]
        series.append(_concentration(fixed))
    counts = Counter()
    managers = []
    for cik, path in paths.items():
        now, prev = path[:2]
        if not (now or prev):
            continue
        move = _change(prev, now)
        counts[move] += 1
        streak = 0
        for i in range(len(path)-1):
            if stops[i] or _change(path[i+1], path[i]) != "adds":
                break
            streak += 1
        tenure = 0
        for pos in path:
            if not pos:
                break
            tenure += 1
        filing = panel[cik][periods[0]]
        if weights is not None:
            # Private companion data only. Never change Watch pages or revision history.
            weights[cik] = [prev[3] if prev else 0, now[3] if now else 0,
                            prev[1] if prev else 0, now[1] if now else 0,
                            panel[cik][periods[1]]["accession"]]
        managers.append({"cik": cik, "name": filing["name"], "move": move,
                         "shares": now[1] if now else 0, "streak": streak, "held": tenure,
                         "filed": filing["filed"], "accession": filing["accession"],
                         "amended": filing["amended"]})
    if not managers:
        return None
    return {**{k: counts[k] for k in ("entries", "exits", "adds", "trims", "holds")},
            "managers": managers, "concentration": _concentration([p[0] for p in paths.values() if p[0]]),
            "trend": series, "trendFunds": trend_funds,
            "streakCoverage": [None if any(stops[:n]) else sum(len(p) > n and bool(p[0]) for p in paths.values())
                               for n in (2, 3, 4)]}


def calculate(panel, periods, reference=None, *, weights=None):
    """Match one security to one symbol. Unresolved old symbols never create entries."""
    symbols, identifiers = defaultdict(set), defaultdict(set)
    invalid = set()
    # Include historical holders and exits. A missing quarter still breaks the path.
    # The trend denominator counts all continuous filers, not just holders.
    trend_funds = sum(all(q in fs for q in periods[:4]) for fs in panel.values())
    involved = defaultdict(list)
    for cik, filings in panel.items():
        seen = set()
        for filing in filings.values():
            for cusip, position in filing["positions"].items():
                if cusip not in seen:
                    involved[cusip].append(cik)
                    seen.add(cusip)
                symbol = position[0]
                if position[1] is None:
                    invalid.add(cusip)
                if symbol:
                    identifiers[symbol].add(cusip)
                    symbols[cusip].add(symbol)
    rows = {}
    segments = defaultdict(lambda: [0, 0, 0])
    for ticker, ids in sorted(identifiers.items()):
        if not INDEX_SYMBOL.fullmatch(ticker) or len(ids) != 1:
            continue
        cusip, = ids
        if cusip in invalid or len(symbols[cusip]) != 1:
            continue
        ref = (reference or {}).get(ticker, {})
        detail = {} if weights is not None else None
        row = _summarize(panel, cusip, periods, ref.get("splits"), detail, involved[cusip], trend_funds)
        if not row:
            continue
        row["splitsChecked"] = "splits" in ref
        if weights is not None:
            weights[ticker] = detail
        rows[ticker] = row
        net = row["entries"] + row["adds"] - row["trims"] - row["exits"]
        keys = ["all"]
        if ticker not in {"AAPL", "MSFT", "AMZN", "GOOG", "GOOGL", "META", "NVDA", "TSLA"}:
            keys.append("exSeven")
        if ref.get("sector"):
            keys.append("sector/" + ref["sector"])
        if ref.get("cap"):
            keys.append("size/" + ("large" if ref["cap"] >= 10e9 else "mid" if ref["cap"] >= 2e9 else "small"))
        for key in keys:
            segments[key][0 if net > 0 else 1 if net < 0 else 2] += 1
    return rows, dict(segments)


def officers(forms, anchor, checked_at, issuer):
    """Positive evidence only. Both dates must fall after the observed signal."""
    start = date.fromisoformat(anchor[:10])
    last = min(start + timedelta(days=30), date.fromisoformat(checked_at[:10]))
    owners = {}
    amended = {owner for form in forms if form.issuer_cik == issuer and form.amended
               for owner in form.reporting_owner_ciks}
    for form in sorted(forms, key=lambda f: (f.filing_date, f.accession)):
        if (form.issuer_cik != issuer or not form.original_single_owner or not form.is_officer
                or len(form.reporting_owner_ciks) != 1 or form.reporting_owner_ciks[0] != form.owner_cik.zfill(10)
                or not re.fullmatch(r"[0-9]{10}", form.reporting_owner_ciks[0])
                or not int(form.reporting_owner_ciks[0]) or form.reporting_owner_ciks[0] in amended
                or not ACCESSION.fullmatch(form.accession)):
            continue
        try:
            filed = date.fromisoformat(form.filing_date)
        except (ValueError, TypeError):
            continue
        if not start < filed <= last:
            continue
        for txn in form.open_market_buys:
            if not txn.explicit_acquisition or not math.isfinite(txn.shares) or txn.shares <= 0:
                continue
            try:
                trade = date.fromisoformat(txn.txn_date)
            except ValueError:
                continue
            if start < trade <= filed:
                owners.setdefault(form.reporting_owner_ciks[0], {
                    "trade": trade.isoformat(), "filed": form.filing_date,
                    "accession": form.accession, "cik": issuer})
    return {"count": len(owners), "proof": list(owners.values())[:2], "checkedAt": checked_at,
            "anchor": anchor, "capped": len(forms) >= 60}
