"""Optional, dated Massive reference. No requests from the web app or Watch refresh."""
from __future__ import annotations

import hashlib
import math
import os
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .confluence_cache import read_cache, snapshot_stamp
from .confluence_checkpoint import atomic_json
from .watch_metrics import SYMBOL, quarters
from .watch_store import encode

FILE = "exposure-prices.json"


def _valid(price):
    return type(price) in (float, int) and math.isfinite(price) and price > 0


def _validate(document, period):
    data = document["data"]
    if (hashlib.sha256(encode(data).encode()).hexdigest() != document["sha256"]
            or data["period"] != period or data["adjusted"] is not False):
        raise ValueError("Invalid reference")
    day = date.fromisoformat(data["date"])
    if not 0 <= (date.fromisoformat(period) - day).days <= 6:
        raise ValueError("Invalid reference day")
    closes, excluded = data["closes"], data["excluded"]
    if (not closes or not isinstance(excluded, list)
            or any(not SYMBOL.fullmatch(t) or not _valid(p) for t, p in closes.items())
            or any(not SYMBOL.fullmatch(t) or t in closes for t in excluded)):
        raise ValueError("Invalid price or symbol")
    return {t: (data["date"], p) for t, p in closes.items()}, set(excluded)


def reference(directory, period, cached):
    path = Path(directory) / FILE
    try:
        stamp = snapshot_stamp(path)
        prices, excluded = cached("exposure-prices", lambda: _validate(read_cache(path, stamp=stamp), period),
                                  version=(period, stamp), immutable_snapshot=True)
        return prices, excluded, stamp
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        return {}, set(), None


def collect(directory, period):
    """Use one unadjusted US close and one complete split list for the entire panel."""
    from .watch_reference import _get
    previous = quarters(period)[1]
    key = os.environ["MASSIVE_API_KEY"]
    end = date.fromisoformat(period)
    if end >= datetime.now(timezone.utc).date():
        raise ValueError("Quarter has not closed")
    for offset in range(7):
        day = end - timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        page = _get(f"/v2/aggs/grouped/locale/us/market/stocks/{day}", {"adjusted": "false"}, key,
                    max_bytes=8_000_000)
        if (not page or page.get("adjusted") is not False or page.get("next_url")
                or page.get("resultsCount") != len(page.get("results", []))):
            raise ValueError("Incomplete Massive closes")
        if page["resultsCount"]:
            break
        time.sleep(13)
    else:
        raise ValueError("Missing quarter close")
    closes = {}
    for item in page["results"]:
        symbol = item["T"]
        if not SYMBOL.fullmatch(symbol):
            continue
        stamp = datetime.fromtimestamp(item["t"] / 1000, tz=ZoneInfo("America/New_York"))
        if stamp.date() != day or not _valid(item["c"]) or symbol in closes:
            raise ValueError("Invalid Massive close")
        closes[symbol] = item["c"]
    time.sleep(13)
    splits = _get("/stocks/v1/splits", {"execution_date.gte": (date.fromisoformat(previous) + timedelta(days=1)).isoformat(),
                                       "execution_date.lte": period, "limit": 5000}, key)
    if not splits or splits.get("next_url") or not isinstance(splits.get("results"), list):
        raise ValueError("Incomplete Massive splits")
    excluded = set()
    for event in splits["results"]:
        if not previous < date.fromisoformat(event["execution_date"]).isoformat() <= period:
            raise ValueError("Invalid Massive split date")
        if SYMBOL.fullmatch(event["ticker"]):
            excluded.add(event["ticker"])
            closes.pop(event["ticker"], None)
    data = {"period": period, "date": day.isoformat(), "adjusted": False, "closes": closes,
            "excluded": sorted(excluded), "retrieved": datetime.now(timezone.utc).isoformat()}
    doc = {"data": data, "sha256": hashlib.sha256(encode(data).encode()).hexdigest()}
    _validate(doc, period)
    atomic_json(Path(directory) / FILE, doc)
    return {"period": period, "date": data["date"], "symbols": len(closes), "excluded": len(excluded)}
