"""Optional quarter-dated Massive reference imports, independent of SEC ingest."""
import fcntl
import json
import math
import os
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

import requests

from .watch_metrics import INDEX_SYMBOL, SYMBOL


def load_reference(path, periods):
    if path.stat().st_size > 16_000_000:
        raise ValueError("Reference export too large")
    doc = json.loads(path.read_bytes())
    if doc["asOf"] != periods[0] or doc["from"] != periods[-1]:
        return {}
    return _validate(doc, periods)


def _validate(doc, periods):
    result = {}
    for symbol, data in doc["symbols"].items():
        if not INDEX_SYMBOL.fullmatch(symbol):
            raise ValueError("Invalid reference symbol")
        ref = {}
        # Ticker Overview results may lack industry, market cap or both.
        if detail := data.get("overview"):
            if detail["ticker"] != symbol:
                raise ValueError("Reference symbol mismatch")
            sector, cap = detail.get("sic_description"), detail.get("market_cap")
            if isinstance(sector, str) and sector.isprintable() and sector.strip() and len(sector) <= 120:
                ref["sector"] = sector.strip()
            if (detail.get("currency_name", "").lower() == "usd" and type(cap) in (float, int)
                    and math.isfinite(cap) and cap > 0):
                ref["cap"] = cap
        if "splits" in data:
            # Only a complete response for the full lookback can clear a split flag.
            page = data["splits"]
            if page.get("status") != "OK" or page.get("next_url") or not isinstance(page.get("results"), list):
                raise ValueError("Incomplete Massive splits")
            dates = []
            for item in page["results"]:
                day = date.fromisoformat(item["execution_date"]).isoformat()
                if item["ticker"] != symbol or not periods[-1] < day <= periods[0]:
                    raise ValueError("Invalid split scope")
                dates.append(day)
            ref["splits"] = dates
        result[symbol] = ref
    return result


def _get(path, params, key, *, max_bytes=2_000_000):
    # Fixed origin only. Never follow provider pagination or log error bodies.
    with requests.get("https://api.massive.com" + path, params=params,
                      headers={"Authorization": "Bearer " + key}, timeout=15,
                      allow_redirects=False, stream=True) as response:
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise ValueError(f"Massive HTTP {response.status_code}")
        body = bytearray()
        for chunk in response.iter_content(64_000):
            body.extend(chunk)
            if len(body) > max_bytes:
                raise ValueError("Massive response exceeds size limit")
        payload = json.loads(body)
        if payload.get("status") != "OK":
            raise ValueError("Incomplete Massive response")
        return payload


def check_expansion(path, periods, missing, universe):
    """Resolve newly ambiguous comparisons on a private candidate only."""
    from .confluence_checkpoint import atomic_json
    from .validation_prices import provider_symbol

    if path.is_symlink():
        raise ValueError("Invalid reference location")
    saved = load_reference(path, periods) if path.exists() else {}
    pending = {t for t in missing if "splits" not in saved.get(t, {})}
    if not pending:
        return
    aliases = {provider_symbol(t, "massive"): t for t in pending}
    if (len(aliases) != len(pending) or not all(INDEX_SYMBOL.fullmatch(t) for t in pending)
            or any(provider_symbol(t, "massive") in aliases for t in universe - pending)):
        raise ValueError("Ambiguous Watch symbol mapping")
    key = os.environ.get("MASSIVE_API_KEY")
    if not key:
        raise ValueError("Massive reference required for ambiguous Watch comparisons")
    # One complete dated market-wide list, never a request per symbol.
    page = _get("/stocks/v1/splits", {
        "execution_date.gte": (date.fromisoformat(periods[-1]) + timedelta(days=1)).isoformat(),
        "execution_date.lte": periods[0], "limit": 5000,
    }, key)
    if (not page or page.get("status") != "OK" or page.get("next_url")
            or not isinstance(page.get("results"), list) or not 0 < len(page["results"]) < 5000):
        raise ValueError("Incomplete Massive split history")
    events = {t: [] for t in pending}
    for event in page["results"]:
        day = date.fromisoformat(event["execution_date"]).isoformat()
        ticker = event["ticker"]
        if (not periods[-1] < day <= periods[0] or not isinstance(ticker, str)
                or not ticker or ticker != ticker.strip() or not ticker.isprintable()):
            raise ValueError("Invalid Massive corporate action")
        symbol = aliases.get(provider_symbol(ticker, "massive"))
        if symbol:
            events[symbol].append({"ticker": symbol, "execution_date": day})
    doc = {"asOf": periods[0], "from": periods[-1], "symbols": {}}
    if saved:
        doc = json.loads(path.read_bytes())
    checked = datetime.now(timezone.utc).isoformat()
    for symbol, results in events.items():
        data = doc["symbols"].setdefault(symbol, {})
        data.update(splits={"status": "OK", "results": results}, splitsCheckedAt=checked)
    _validate(doc, periods)
    if len(json.dumps(doc)) > 16_000_000:
        raise ValueError("Reference export too large")
    atomic_json(path, doc)
    print(f"Watch: {len(pending)} split histories checked.", flush=True)


def collect(directory, limit):
    """Explicit, resumable import from the public 13F universe only."""
    from .confluence_checkpoint import atomic_json
    from .watch_store import state
    key = os.environ.get("MASSIVE_API_KEY")
    if not key:
        raise ValueError("MASSIVE_API_KEY is required for the optional import")
    if not 1 <= limit <= 100:
        raise ValueError("Choose between 1 and 100 symbols")
    db_path = directory / "watch-v1.db"
    path = directory / "watch-reference.json"
    if db_path.is_symlink() or path.is_symlink():
        raise ValueError("Invalid reference location")
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        periods = state(db)["periods"]
        symbols = sorted({p[0] for raw, in db.execute("SELECT payload FROM portfolios")
                          for p in json.loads(raw).values() if SYMBOL.fullmatch(p[0])})
    fd = os.open(directory / "watch-reference.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        doc = {"asOf": periods[0], "from": periods[-1], "symbols": {}}
        if path.exists() and path.stat().st_size > 16_000_000:
            raise ValueError("Reference export too large")
        if path.exists():
            saved = json.loads(path.read_bytes())
            if saved["asOf"] == periods[0] and saved["from"] == periods[-1]:
                _validate(saved, periods)
                doc = saved
        pending = [s for s in symbols if "checkedAt" not in doc["symbols"].get(s, {})]
        for i, ticker in enumerate(pending[:limit], 1):
            if i > 1:
                time.sleep(13)
            overview = _get("/v3/reference/tickers/" + ticker, {"date": periods[0]}, key)
            record = {**doc["symbols"].get(ticker, {}), "checkedAt": datetime.now(timezone.utc).isoformat()}
            if overview is not None:
                details = overview["results"]
                record["overview"] = {k: details[k] for k in ("ticker", "market_cap", "currency_name", "sic_description")
                                      if k in details and details[k] is not None}
                if details.get("ticker") != ticker:
                    raise ValueError("Massive ticker mismatch")
                time.sleep(13)
                splits = _get("/stocks/v1/splits", {"ticker": ticker, "limit": 1000}, key)
                if splits is not None and not splits.get("next_url") and isinstance(splits.get("results"), list):
                    events = []
                    for event in splits["results"]:
                        day = date.fromisoformat(event["execution_date"]).isoformat()
                        if event["ticker"] != ticker:
                            raise ValueError("Massive split mismatch")
                        if periods[-1] < day <= periods[0]:
                            events.append({"ticker": ticker, "execution_date": day})
                    record["splits"] = {"status": "OK", "results": events}
            _validate({"symbols": {ticker: record}}, periods)
            doc["symbols"][ticker] = record
            if len(json.dumps(doc)) > 16_000_000:
                raise ValueError("Reference export too large")
            atomic_json(path, doc)
            print(f"Massive {i}/{min(limit, len(pending))} · {ticker}", flush=True)
        return {"processed": min(limit, len(pending)), "remaining": max(0, len(pending) - limit)}
