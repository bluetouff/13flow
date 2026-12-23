"""Read-only futures context. Never used by a ranking, score or public JSON feed."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

from .confluence_cache import read_cache, snapshot_stamp
from .trump_evidence import LIMIT, _read_view, day, seal
from .trump_identity import REVIEWED

FILE = "trump-cftc/positions-v1.json"
MARKETS = {"sp500": "13874A", "nasdaq": "209742", "ust2": "042601", "ust10": "043602"}
GROUPS = ("assetManagers", "leveragedFunds")
NY = ZoneInfo("America/New_York")
MAX_AGE = 11  # Watch's maximum observation age, in calendar days.
MAX_BYTES = 2_097_152
ERRORS = (OSError, KeyError, TypeError, ValueError, OverflowError, AttributeError, RecursionError)


def require(ok):
    if not ok:
        raise ValueError("Invalid financial futures snapshot")


def instant(value):
    require(isinstance(value, str) and len(value) == 24 and value.endswith("Z"))
    stamp = datetime.fromisoformat(value[:-1] + "+00:00")
    require(stamp.isoformat(timespec="milliseconds") == value[:-1] + "+00:00")
    return stamp


def check_point(point):
    require(set(point) == {"date", "openInterest", *GROUPS})
    day(point["date"])
    oi = point["openInterest"]
    require(type(oi) is int and 0 < oi < 10**15)
    for group in GROUPS:
        values = point[group]
        require(set(values) == {"long", "short", "spread"} and
                all(type(n) is int and 0 <= n <= oi for n in values.values()))
    for side in ("long", "short"):
        require(sum(point[g][side] + point[g]["spread"] for g in GROUPS) <= oi)


def validate(snapshot, now):
    data = snapshot["data"]
    require(snapshot == seal(data) and set(data) == {"version", "checked", "watch", "history"}
            and data["version"] == "tff-1" and set(data["history"]) == set(MARKETS))
    checked = instant(data["checked"])
    require(checked <= now and (data["watch"] is None or instant(data["watch"]) <= checked))
    for records in data["history"].values():
        require(isinstance(records, list) and 1 <= len(records) <= 1500)
        seen = set()
        for row in records:
            require(set(row) == {"point", "known", "origin"} and row["origin"] in ("watch", "cftc"))
            point = row["point"]
            check_point(point)
            known = instant(row["known"])
            require(known <= checked and point["date"] < known.astimezone(NY).date().isoformat())
            key = point["date"], row["known"]
            require(key not in seen)
            seen.add(key)
    return data


def load(path, now, cached):
    stamp = snapshot_stamp(path)
    require(0 < stamp[2] <= MAX_BYTES and not path.stat().st_mode & 0o022)
    return cached("trump_futures", lambda: validate(read_cache(path, stamp=stamp), now),
                  version=stamp, immutable_snapshot=True)


def series(records, before=None):
    """Select the last version available strictly before a trade's NY calendar day."""
    chosen = {}
    for row in records:
        if before and instant(row["known"]).astimezone(NY).date().isoformat() >= before:
            continue
        key = row["point"]["date"]
        if key not in chosen or chosen[key]["known"] < row["known"]:
            chosen[key] = row
    return [chosen[k] for k in sorted(chosen)]


def net(point, group):
    return point[group]["long"] - point[group]["short"]


def _tail(history, group):
    # Give each ISO week one vote across both reporting cadences. Compare
    # only complete preceding weeks with the present net/open interest.
    last = history[-1]["point"]
    end = date.fromisoformat(last["date"])
    monday = end - timedelta(days=end.weekday())
    start = monday - timedelta(weeks=156)
    weekly = {}
    for row in history[:-1]:
        point = row["point"]
        d = date.fromisoformat(point["date"])
        if start <= d < monday:
            weekly[d.isocalendar()[:2]] = Fraction(net(point, group), point["openInterest"])
    if len(weekly) != 156:
        return None
    share = Fraction(net(last, group), last["openInterest"])
    # Ties are not extreme. Require strictly more than 90% on one side.
    lower = sum(s < share for s in weekly.values())
    higher = sum(s > share for s in weekly.values())
    return 1 if lower * 10 > 9 * 156 else -1 if higher * 10 > 9 * 156 else 0


def reading(records, as_of, *, before=None):
    history = series(records, before)
    if not history:
        return None
    latest = history[-1]
    point = latest["point"]
    d = date.fromisoformat(point["date"])
    known_day = instant(latest["known"]).astimezone(NY).date()
    # A holiday can put the previous Tuesday 13 days behind a Monday
    # purchase when that Monday's own release must be excluded.
    if not 0 <= (as_of - d).days <= (14 if before else MAX_AGE) or (as_of - known_day).days > MAX_AGE:
        return None
    prior = history[-2]["point"] if len(history) > 1 else None
    if prior and (d - date.fromisoformat(prior["date"])).days > MAX_AGE:
        prior = None
    groups = []
    for group in GROUPS:
        balance = net(point, group)
        groups.append({**point[group], "net": balance, "share": 100 * balance / point["openInterest"],
                       "change": balance - net(prior, group) if prior else None,
                       "tail": None if before else _tail(history, group)})
    return {"date": point["date"], "prior": prior and prior["date"], "oi": point["openInterest"],
            "known": known_day.isoformat(), "origin": latest["origin"],
            "groups": groups, "opposed": bool(prior and groups[0]["change"] * groups[1]["change"] < 0)}


def _context(market, day_of_trade, item, periods, verified):
    # This is a retrospective comparison. Quarter-end reports don't date
    # trades. Never project a later quarter onto an older purchase.
    same_quarter = bool(item and periods[1] < day_of_trade <= periods[0])
    selection = item["selection"]["net"] if same_quarter else None
    others = item["benchmark"]["net"] if same_quarter else None
    change = market["groups"][1]["change"] if market else None
    return {"market": market, "selection": selection, "others": others,
            "divergence": bool(verified and selection and change and selection * change < 0)}


def _detect(directory, cached, panel, prepared, prior, today, market_path):
    from .trump_context import ORDINARY, plan_for, references

    periods = panel["periods"]
    issuers, _, _, source = _read_view(directory, cached, panel["input_sha256"], periods, today,
                                       ranked=prepared[1], market_path=market_path)
    refs, _ = references(directory, cached, source, today)
    if not issuers or refs["as_of"] is None:
        return None
    reviewed = REVIEWED.get(tuple(periods), {})
    checked = candidates = matches = 0
    results = []
    for _, ticker, _, item in prepared[1][:LIMIT]:
        record = issuers.get(ticker)
        if not record or item.get("sector") == "funds" or not record["purchases"]:
            continue
        cik = record["cik"]
        if (item.get("issuer_cik") != cik or ticker in reviewed and reviewed[ticker].cik != cik):
            continue
        source = record["purchases"]
        flags = refs["issuers"].get(cik, {})
        days = {}
        for event in source["events"]:
            d = event["date"]
            if periods[1] < d <= periods[0]:
                days.setdefault(d, [])
                if (ORDINARY.fullmatch(event["security"].strip()) and event["unit_price_usd"] is not None
                        and plan_for(flags, event) is False):
                    days[d].append(event)
        candidates += len(days)
        if source["review"] or source["through"] < periods[0]:
            continue
        hits = []
        for d, events in sorted(days.items(), reverse=True):
            if not events:
                continue
            market = prior(d)
            if not market or not market["prior"]:
                continue
            checked += 1
            result = _context(market, d, item, periods, True)
            if result["divergence"]:
                hits.append({**result, "date": d, "accession": events[0]["accession"]})
        if hits:
            matches += len(hits)
            results.append({**hits[0], "ticker": ticker, "cik": cik, "days": len(hits)})
    return {"period": periods[0], "candidates": candidates, "checked": checked, "matches": matches,
            "rows": sorted(results, key=lambda row: row["ticker"])}


def view(directory, cached, data=None, prepared=None, now=None, *, panel=None, market_path=None):
    """Presentation only, after slicing. Do not write to the shared case or comparison objects."""
    now = now or datetime.now(timezone.utc)
    try:
        snapshot = load(Path(directory) / FILE, now, cached)
        today = now.astimezone(NY).date()
        history = snapshot["history"]["sp500"]
        readings = {}

        def prior(d):
            if d not in readings:
                readings[d] = reading(history, date.fromisoformat(d), before=d)
            return readings[d]

        if data is None:
            markets = {k: reading(snapshot["history"][k], today) for k in MARKETS}
            stale = not snapshot["watch"] or now - instant(snapshot["watch"]) > timedelta(hours=36)
            detection = _detect(directory, cached, panel, prepared, prior, today.isoformat(), market_path) if panel else None
            return {"markets": markets, "stale": stale, "available": any(markets.values()), "detection": detection}
        items = {t: item for _, t, _, item in prepared[1][:data["total"]]}
        cases = {}
        for case in data.get("cases", ()):
            key = case["ticker"], case["date"]
            cases[key] = _context(prior(case["date"]), case["date"], items.get(case["ticker"]), data["periods"],
                                  case["buyers"] > 0 and case["verified_usd"] > 0 and not case["review"])
        days = {e["date"] for e in data.get("events", ()) if e["kind"] == "purchases"}
        if data.get("purchase_day") and data.get("events"):
            days.add(data["purchase_day"])
        timeline = {d: prior(d) for d in days}
        return {"cases": cases, "timeline": timeline}
    except ERRORS:
        return None
