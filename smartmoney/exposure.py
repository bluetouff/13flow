"""Quarterly changes on exactly the filers and securities in the verified panel."""
from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from statistics import median

from .watch_metrics import ACCESSION, _change
from .watch_store import PAGE_BYTES, encode


def read_pairs(db, meta, rows):
    """Old caches and bad auxiliary data must not disable the existing views."""
    try:
        record = db.execute("SELECT digest,payload FROM weight_pairs WHERE id=1 AND length(payload)<=32000000").fetchone()
        if not record or hashlib.sha256((encode(meta) + record[1]).encode()).hexdigest() != record[0]:
            return {}
        pairs = json.loads(record[1])
        if "chunks" in pairs:
            index = pairs["chunks"]
            if index.keys() != rows.keys():
                return {}
            pairs = {}
            for ticker, chunk in db.execute(
                    "SELECT ticker,payload FROM weight_chunks WHERE length(payload)<=?", (PAGE_BYTES,)):
                if hashlib.sha256(chunk.encode()).hexdigest() != index[ticker]:
                    return {}
                pairs[ticker] = json.loads(chunk)
        if pairs.keys() != rows.keys():
            return {}
        for ticker, (moves, _) in rows.items():
            lines = pairs[ticker]
            if lines.keys() != {cik for cik, _, _ in moves}:
                return {}
            for cik, move, _ in moves:
                before, after, prev, curr, accession = lines[cik]
                if (not ACCESSION.fullmatch(accession)
                        or not all(type(v) in (float, int) and math.isfinite(v) and v >= 0
                                   for v in (before, after, prev, curr))
                        or max(before, after) > 1 or not (prev or curr)
                        or (before and not prev) or (after and not curr)
                        or _change([None, prev] if prev else None, [None, curr] if curr else None) != move):
                    return {}
        return pairs
    except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        return {}


def summarize(lines, net, close=None):
    """Equal weight per filer with the security at either end. Absences are zero."""
    if not lines:
        return None
    n = len(lines)
    previous, current, old_shares, new_shares, _ = zip(*lines)
    changes = [(after - before) * 10000 for before, after in zip(previous, current)]
    change = round(math.fsum(changes) / n, 6)
    shares = math.fsum(new_shares) - math.fsum(old_shares)
    return {
        "filers": n, "net": net,
        "previous_mean_pct": round(math.fsum(previous) * 100 / n, 8),
        "current_mean_pct": round(math.fsum(current) * 100 / n, 8),
        "mean_change_bp": change, "median_change_bp": round(median(changes), 6),
        "divergent": net * change < 0,
        "previous_shares": math.fsum(old_shares), "current_shares": math.fsum(new_shares),
        "share_change": shares,
        "constant_price_usd": round(shares * close[1], 2) if close else None,
        "price_date": close[0] if close else None,
    }


def filing_values(line):
    before, after, prev, curr, accession = line
    return {"previous_pct": before * 100, "current_pct": after * 100,
            "change_bp": round((after - before) * 10000, 6), "share_change": curr - prev,
            "previous_accession": accession}


def security(panel, ticker):
    lines = panel["weights"].get(ticker)
    if not lines:
        return None
    moves, checked = panel["rows"][ticker]
    adding = sum(move in ("entries", "adds") for _, move, _ in moves)
    reducing = sum(move in ("exits", "trims") for _, move, _ in moves)
    close = panel["prices"].get(ticker)
    totals = summarize(lines.values(), adding - reducing, close)
    filings = []
    for cik, move, accession in moves:
        filings.append({"cik": cik, "label": panel["names"][cik], "move": move,
                        "accession": accession, **filing_values(lines[cik])})
    filings.sort(key=lambda f: (-abs(f["change_bp"]), f["cik"]))
    return {"schema": "13flow/exposure/v1", "ticker": ticker, "periods": panel["periods"],
            "observed": panel["observed"], "splits_checked": checked or bool(close),
            "adding": adding, "reducing": reducing, **totals, "filings": filings}
