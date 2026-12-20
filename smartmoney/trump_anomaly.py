"""Descriptive outliers for the Trump cockpit. All inputs are existing local observations."""
from __future__ import annotations

import hashlib
import math
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, localcontext
from pathlib import Path
from statistics import median

from .confluence_cache import read_cache, snapshot_stamp
from .confluence_checkpoint import atomic_json
from .trump_profiles import PROFILES
from .watch_metrics import _change, _suspect_split, quarters
from .watch_store import encode

FILE = "trump-history-v1.json"
MIN_PEERS = 20
WEEKS = 26
SIGN = {"entries": 1, "adds": 1, "holds": 0, "trims": -1, "exits": -1}


def history(panel, meta, rows, facts):
    """Fixed membership over five consecutive validated filings. No bridging gaps."""
    periods = meta["periods"]
    fixed = {c for c in meta["funds"] if all(q in panel[c] for q in periods)}
    selected = fixed.intersection(PROFILES)
    n, m = len(selected), len(fixed) - len(selected)
    if min(n, m) < 5:
        return None
    # calculate() has already rejected ambiguous symbols and invalid positions.
    ids = {pos[0]: cusip for filings in panel.values() for f in filings.values()
           for cusip, pos in f["positions"].items() if pos[0] in rows}
    involved = defaultdict(list)
    wanted = set(ids.values())
    for cik in fixed:
        held = {cusip for q in periods for cusip in panel[cik][q]["positions"] if cusip in wanted}
        for cusip in held:
            involved[cusip].append(cik)
    series = {}
    for ticker, cusip in ids.items():
        splits = facts.get(ticker, {}).get("splits")
        if splits:
            continue
        paths = [(c in selected, [panel[c][q]["positions"].get(cusip) for q in periods]) for c in involved[cusip]]
        gaps = []
        weight = None
        for i in range(4):
            net = 0
            weights = [[], []]
            for left, path in paths:
                new, old = path[i], path[i + 1]
                if not (old or new):
                    continue
                if splits is None and _suspect_split(old, new):
                    break
                net += SIGN[_change(old, new)] * (m if left else -n)
                weights[left].append(((new[3] if new else 0) - (old[3] if old else 0)) * 10000)
            else:
                if all(weights):
                    gaps.append(net)
                    if i == 0:
                        weight = round(median(weights[1]) - median(weights[0]), 6)
                    continue
            break
        if len(gaps) == 4 and weight is not None:
            series[ticker] = [gaps, weight]
    return {"selected": sorted(selected), "others": sorted(fixed - selected), "series": series}


def publish(directory, meta, values):
    # Executed only after a successful panel commit. The reader binds the two generations.
    body = {**values, "observed": meta["observed"], "input_sha256": meta["input_sha256"],
            "periods": meta["periods"]}
    atomic_json(Path(directory) / FILE, {"data": body, "sha256": hashlib.sha256(encode(body).encode()).hexdigest()})


def _percentile(values, value):
    """Midrank among peers only. An absent deviation earns no points."""
    if not value:
        return 0
    return (bisect_left(values, value) + bisect_right(values, value)) * 50 / len(values)


def score(doc, panel, ranked, limit):
    body = doc["data"]
    if (hashlib.sha256(encode(body).encode()).hexdigest() != doc["sha256"]
            or body["observed"] != panel["observed"] or body["input_sha256"] != panel["input_sha256"]
            or body["periods"] != quarters(panel["periods"][0])):
        raise ValueError("Mismatched history")
    for group in ("selected", "others"):
        ciks = body[group]
        if len(ciks) < 5 or ciks != sorted(set(ciks)) or not set(ciks) <= set(panel[group]):
            raise ValueError("Invalid history cohort")
    n, m = len(body["selected"]), len(body["others"])
    denominator = n * m
    groups = defaultdict(dict)
    candidates = {}
    for _, ticker, _, item in ranked:
        if ticker not in body["series"] or not item.get("sic") or ticker not in panel["weights"]:
            continue
        gaps, weight = body["series"][ticker]
        if (len(gaps) != 4 or any(type(x) is not int or abs(x) > 2 * denominator for x in gaps)
                or type(weight) not in (int, float) or not math.isfinite(weight) or abs(weight) > 20000):
            raise ValueError("Invalid historical movement")
        delta = gaps[0] - median(gaps[1:])
        values = abs(delta), abs(gaps[0]), abs(weight)
        # One observation per peer issuer, even for multiple share classes.
        for key in (item["sic"][:2], item["sector"]):
            groups[key].setdefault(item["issuer_cik"], values)
        candidates[ticker] = values
    scores = {}
    for _, ticker, _, item in ranked[:limit]:
        if ticker not in candidates:
            continue
        for key in (item["sic"][:2], item["sector"]):
            peers = [v for cik, v in groups[key].items() if cik != item["issuer_cik"]]
            if len(peers) >= MIN_PEERS:
                break
        else:
            continue
        gaps, weight = body["series"][ticker]
        ranks = [_percentile(sorted(column), value) for column, value in zip(zip(*peers), candidates[ticker])]
        parts = [round(rank * scale / 100, 1) for rank, scale in zip(ranks, (50, 30, 20))]
        holders = set(panel["weights"][ticker])
        scores[ticker] = {"score": round(sum(parts), 1), "parts": parts, "peers": len(peers), "scope": key,
                          "gaps": [round(100 * g / denominator, 2) for g in gaps], "weight_bp": weight,
                          "median_gap_pp": round(100 * median(gaps[1:]) / denominator, 2),
                          "holders": [len(holders.intersection(body[group])) for group in ("selected", "others")],
                          "selected": n, "others": m, "periods": body["periods"],
                          "checked": panel["rows"][ticker][1]}
    return scores


def read(directory, cached, panel, prepared, limit, version):
    path = Path(directory) / FILE
    try:
        stamp = snapshot_stamp(path)
        key = stamp, version
        return cached("trump_anomalies", lambda: score(read_cache(path, stamp=stamp), panel, prepared[1], limit),
                      version=key, immutable_snapshot=True)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, IndexError, RecursionError, ArithmeticError):
        return {}


def _week_amounts(awards, purchase):
    # Older large ledgers have counts by day but only amounts by month.
    # Never spread a month's obligations over its signing days.
    if "ledger" in awards:
        return None, None
    with localcontext() as context:
        context.prec = 100
        amounts = [Decimal(0)] * (WEEKS + 1)
        for row in awards["events"]:
            offset = (date.fromisoformat(row["date"]) - purchase).days
            if -WEEKS * 7 < offset <= 7:
                amounts[WEEKS + (offset - 1) // 7] += Decimal(row["amount_usd"])
        return format(amounts[-1], "f"), format(median(amounts[:-1]), "f")


def sequence(issuer, periods, today, since, freshness):
    """For each distinct purchase date compare the next seven days to 26 prior weeks."""
    awards, buys = issuer.get("contracts"), issuer.get("purchases")
    if not awards or not buys or buys["review"]:
        return None
    through = min(awards["through"], buys["through"])
    cutoff = date.fromisoformat(through)
    if (date.fromisoformat(today) - cutoff).days > freshness:
        return None
    # Only observations in the 13F quarter or the next 90 days. Never order
    # a manager's trades within the quarter or count the officer's own day.
    start = date.fromisoformat(periods[1]) + timedelta(days=1)
    end = date.fromisoformat(periods[0]) + timedelta(days=90)
    dates = {date.fromisoformat(b["date"]) for b in buys["events"]}
    known = max([since] + [e["since"] for e in awards.get("exhibit", {}).get("entities", [])])
    baseline = date.fromisoformat(known) + timedelta(days=7 * WEEKS - 1)
    dates = [d for d in dates if max(start, baseline) <= d <= min(end, cutoff - timedelta(days=7))]
    if not dates:
        return None
    days = defaultdict(int)
    if "ledger" in awards:
        days.update(awards["ledger"]["days"])
    else:
        for event in awards["events"]:
            days[event["date"]] += 1
    # Bounded by the report interval, independent of the number of filings.
    first = min(dates) - timedelta(days=7 * WEEKS - 1)
    totals = [0]
    for i in range((max(dates) - first).days + 8):
        totals.append(totals[-1] + days[(first + timedelta(days=i)).isoformat()])
    matches = []
    for d in dates:
        i = (d - first).days + 1
        following = totals[i + 7] - totals[i]
        if following:
            prior = [totals[j] - totals[j - 7] for j in range(i, i - WEEKS * 7, -7)]
            matches.append((sum(x < following for x in prior), following, d, median(prior)))
    if not matches:
        return None
    lower, count, d, typical = max(matches)
    amount, typical_amount = _week_amounts(awards, d)
    return {"purchase": d.isoformat(), "until": (d + timedelta(days=7)).isoformat(), "count": count,
            "prior_median": typical, "lower": lower, "weeks": WEEKS, "tested": len(dates), "through": through,
            "amount_usd": amount, "prior_median_usd": typical_amount}
