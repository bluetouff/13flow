"""One-time historical import, then local-only updates from Watch's validated TFF cache."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .confluence_checkpoint import atomic_json
from .trump_cftc import (ERRORS, FILE, GROUPS, MARKETS, MAX_AGE, MAX_BYTES, NY, check_point,
                         instant, load, read_cache, require, seal, series, snapshot_stamp, validate)

WATCH_SCHEMA = "l0g-watch/cftc-positioning/v1"
WATCH_MAX_REPORTS = 128  # Watch CFTC_MAX_REPORTS, per market over 400 days.
LIMIT = 1401
FIELDS = ("cftc_contract_market_code,report_date_as_yyyy_mm_dd,open_interest_all,"
          "asset_mgr_positions_long,asset_mgr_positions_short,asset_mgr_positions_spread,"
          "lev_money_positions_long,lev_money_positions_short,lev_money_positions_spread,:created_at,:updated_at")


def _stamp(now):
    return now.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _number(raw):
    require(isinstance(raw, str) and re.fullmatch(r"[0-9]{1,15}", raw))
    return int(raw)


def archive(rows, now):
    """Socrata last-update time is a conservative lower bound on eligibility, even for revisions."""
    require(isinstance(rows, list) and 0 < len(rows) < LIMIT)
    codes = {code: key for key, code in MARKETS.items()}
    history = {key: [] for key in MARKETS}
    for row in rows:
        key = codes[row["cftc_contract_market_code"]]
        reported = row["report_date_as_yyyy_mm_dd"]
        require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T00:00:00\.000", reported))
        point = {"date": reported[:10], "openInterest": _number(row["open_interest_all"])}
        for group, prefix in zip(GROUPS, ("asset_mgr", "lev_money")):
            point[group] = {k: _number(row[f"{prefix}_positions_{k}"]) for k in ("long", "short", "spread")}
        check_point(point)
        created, updated = instant(row[":created_at"]), instant(row[":updated_at"])
        require(point["date"] < created.astimezone(NY).date().isoformat() and created <= updated <= now)
        history[key].append({"point": point, "known": row[":updated_at"], "origin": "cftc"})
    dates = None
    for records in history.values():
        records.sort(key=lambda r: r["point"]["date"])
        days = [r["point"]["date"] for r in records]
        require(days and len(days) == len(set(days)) and (dates is None or dates == days))
        dates = days
    return {"version": "tff-1", "checked": _stamp(now), "watch": None, "history": history}


def _bootstrap(now):
    # Explicit, one-off initialization only. Never called by the timer or web process.
    import requests

    after = (now - timedelta(days=1120)).date().isoformat()
    codes = ",".join(f"'{c}'" for c in MARKETS.values())
    params = {"$select": FIELDS, "$limit": LIMIT, "$order": "report_date_as_yyyy_mm_dd DESC,cftc_contract_market_code ASC",
              "$where": f"cftc_contract_market_code in ({codes}) and report_date_as_yyyy_mm_dd >= '{after}T00:00:00'"}
    with requests.get("https://publicreporting.cftc.gov/resource/gpe5-46if.json", params=params, timeout=(5, 20),
                      allow_redirects=False, stream=True) as response:
        require(response.status_code == 200 and
                response.headers.get("Content-Type", "").split(";")[0].lower() == "application/json")
        raw = bytearray()
        for chunk in response.iter_content(64 * 1024):
            raw.extend(chunk)
            require(len(raw) <= 1_048_576)
    data = archive(json.loads(raw), now)
    dates = data["history"]["sp500"]
    require(dates[0]["point"]["date"] <= (now - timedelta(days=1095)).date().isoformat()
            and dates[-1]["point"]["date"] >= (now - timedelta(days=MAX_AGE)).date().isoformat())
    return data


def merge(previous, watch, now):
    """Keep earlier vintages. A Watch-only point becomes eligible when we first see it."""
    require(watch["schema"] == WATCH_SCHEMA and watch["error"] is None)
    fetched = instant(watch["fetchedAt"])
    attempted = instant(watch["attemptedAt"])
    require(fetched <= attempted <= now and attempted <= instant(watch["nextAttemptAt"])
            and now - fetched <= timedelta(hours=36))
    require(isinstance(watch["data"], list) and 4 <= len(watch["data"]) <= 8)
    markets = {m["id"]: m["history"] for m in watch["data"]}
    require(len(markets) == len(watch["data"]) and MARKETS.keys() <= markets.keys())
    if previous and previous["watch"]:
        require(fetched >= instant(previous["watch"]))
    history = {}
    for key in MARKETS:
        points = markets[key]
        require(isinstance(points, list) and 1 <= len(points) <= WATCH_MAX_REPORTS)
        records = list(previous["history"][key]) if previous else []
        current = {r["point"]["date"]: r for r in series(records)}
        last = ""
        for point in points:
            check_point(point)
            d = point["date"]
            require(last < d < fetched.astimezone(NY).date().isoformat())
            last = d
            if d in current:
                if current[d]["point"] == point:
                    continue
                require(fetched > instant(current[d]["known"]) and watch["fetchedAt"] != previous["watch"])
            records.append({"point": point, "known": _stamp(now), "origin": "watch"})
        require(not current or last >= max(current))
        require((now.astimezone(NY).date() - datetime.fromisoformat(last).date()).days <= MAX_AGE)
        # No missing observations inside the overlap, or different releases across markets.
        dates = [p["date"] for p in points]
        require(not {d for d in current if dates[0] <= d <= last} - set(dates))
        require(dates == [p["date"] for p in markets["sp500"]])
        history[key] = records
    return {"version": "tff-1", "checked": _stamp(now), "watch": watch["fetchedAt"], "history": history}


def refresh(directory, source, now):
    path = Path(directory) / FILE
    require(not path.parent.is_symlink() and path.parent.is_dir() and not path.parent.stat().st_mode & 0o022)
    with os.fdopen(os.open(path.parent / "positions.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = None
        if os.path.lexists(path):
            previous = load(path, now, lambda _, build, **kw: build())
        if source is None:
            require(previous is None)
            data = _bootstrap(now)
        else:
            stamp = snapshot_stamp(source)
            require(stamp[2] <= 1_048_576 and not source.stat().st_mode & 0o022)
            data = merge(previous, read_cache(source, stamp=stamp), now)
            if previous and previous["watch"] == data["watch"] and previous["history"] == data["history"]:
                return "unchanged"
        snapshot = seal(data)
        validate(snapshot, now)
        require(len(json.dumps(snapshot, allow_nan=False).encode()) <= MAX_BYTES)
        atomic_json(path, snapshot)
        return "updated"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", action="store_true", help="initialize once from the official TFF dataset")
    args = parser.parse_args()
    try:
        source = None if args.bootstrap else Path(os.environ["CREDENTIALS_DIRECTORY"]) / "positions.json"
        print(refresh("/var/lib/13flow", source, datetime.now(timezone.utc)))
    except ERRORS:
        sys.exit("CFTC import unavailable. No automatic provider retry.")


if __name__ == "__main__":
    main()
