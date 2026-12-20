"""Retrospective Trump cockpit comparison. Never contact providers on a public read."""
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path

from .confluence_cache import read_cache, snapshot_stamp
from .trump_anomaly import WEEKS, sequence
from .trump_evidence import FRESHNESS_DAYS, LIMIT, SINCE, cik, day, decimal, seal
from .trump_obligations import summary
from .watch_metrics import ACCESSION

FILE = "trump-context-v1.json"
METHOD = "13f-contracts-officers-v2"
REVENUE_TAGS = ("RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues", "SalesRevenueNet")
TAX_INCLUSIVE = "RevenueFromContractWithCustomerIncludingAssessedTax"
ORDINARY = re.compile(r"(?:class [a-z0-9-]+ )?(?:common|ordinary)(?: stocks?| shares?)?"
                      r"(?:,? (?:(?:no|without) par value|(?:par value )?\$[0-9.]+(?: par value)?))?", re.I)


def validate(snapshot, panel, today):
    body = snapshot["data"]
    if (set(body) != {"input_sha256", "periods", "as_of", "issuers"} or snapshot != seal(body)
            or body["input_sha256"] != panel["input_sha256"] or body["periods"] != panel["periods"]
            or not panel["periods"][0] <= day(body["as_of"]) <= today
            or not isinstance(body["issuers"], dict) or len(body["issuers"]) > LIMIT):
        raise ValueError("Invalid contextual references")
    cutoff = panel["periods"][1]
    for number, item in body["issuers"].items():
        cik(number)
        if (set(item) != {"plans", "revenue"} or not isinstance(item["plans"], dict)
                or len(item["plans"]) > 3000):
            raise ValueError("Invalid issuer context")
        for accession, flag in item["plans"].items():
            if (not ACCESSION.fullmatch(accession) or not isinstance(flag, list) or len(flag) != 2
                    or not SINCE <= day(flag[0]) <= body["as_of"] or type(flag[1]) is not bool):
                raise ValueError("Invalid filing flag")
        r = item["revenue"]
        if r is None:
            continue
        if not isinstance(r, dict):
            raise ValueError("Invalid annual revenue reference")
        common = {"start", "end", "filed", "accession", "tag", "usd", "verified"}
        if set(r) == common | {"source", "form"}:
            if (r["source"] not in ("sec", "sec-xbrl") or r["form"] not in ("10-K", "10-K/A")
                    or (r["source"] == "sec-xbrl" and r["form"] != "10-K")):
                raise ValueError("Invalid SEC revenue source")
        elif set(r) != common | {"massive_filed"} or not r["end"] <= day(r["massive_filed"]) <= cutoff:
            raise ValueError("Invalid revenue provenance")
        tags = (*REVENUE_TAGS, TAX_INCLUSIVE) if r.get("source") == "sec-xbrl" else REVENUE_TAGS
        if (r["tag"] not in tags or not ACCESSION.fullmatch(r["accession"])
                or not panel["periods"][0] <= day(r["verified"]) <= body["as_of"]
                or not day(r["start"]) < day(r["end"]) <= day(r["filed"]) <= cutoff
                or not re.fullmatch(r"[1-9][0-9]{0,15}", r["usd"]) or decimal(r["usd"]) > 2**53 - 1
                or not 350 <= (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days + 1 <= 380
                or (date.fromisoformat(cutoff) - date.fromisoformat(r["end"])).days > 550):
            raise ValueError("Invalid annual revenue reference")
    return body


def references(directory, cached, panel, today):
    path = Path(directory) / FILE
    try:
        stamp = snapshot_stamp(path)
        key = stamp, panel["input_sha256"], tuple(panel["periods"]), today
        doc = cached("trump_context", lambda: validate(read_cache(path, stamp=stamp), panel, today),
                     version=key, immutable_snapshot=True)
        return doc, stamp
    except (OSError, KeyError, TypeError, ValueError, AttributeError, ArithmeticError, RecursionError):
        return {"issuers": {}, "as_of": None}, None


def plan_for(item, event):
    flag = item.get("plans", {}).get(event["accession"])
    return flag[1] if flag and flag[0] == event["filed"] else None


def totals(contracts, periods, today):
    """Signed USD attributed to award dates. Use only complete, in-scope calendar quarters."""
    end = date.fromisoformat(periods[0])
    start = date.fromisoformat(periods[1]) + timedelta(days=1)
    if (not contracts or contracts["through"] < periods[0] or contracts["excluded_recipients"]
            or (date.fromisoformat(today) - date.fromisoformat(contracts["through"])).days > FRESHNESS_DAYS):
        return None
    known = max([SINCE] + [e["since"] for e in contracts.get("exhibit", {}).get("entities", [])])
    if known > start.isoformat():
        return None
    prior_start = start.replace(year=start.year - 1).isoformat()
    prior_end = end.replace(year=end.year - 1).isoformat()
    if "ledger" in contracts:
        amounts = contracts["ledger"]["monthly"].items()
    else:
        amounts = ((r["date"][:7], r["amount_usd"]) for r in contracts["events"])
    current = previous = Decimal(0)
    with localcontext() as ctx:
        ctx.prec = 60
        for month, value in amounts:
            if periods[1][:7] < month <= periods[0][:7]:
                current += Decimal(value)
            elif prior_start[:7] <= month <= prior_end[:7]:
                previous += Decimal(value)
    return current, previous if known <= prior_start else None, prior_end


def _points(value):
    return float(Decimal(value).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def _timing(issuer, periods, today, ref):
    """Bound the best possible timing bonus when some forms lack a checkbox."""
    awards, buys = issuer["contracts"], issuer["purchases"]
    end = date.fromisoformat(periods[0])
    start = date.fromisoformat(periods[1]) + timedelta(days=1)
    known = max([SINCE] + [e["since"] for e in awards.get("exhibit", {}).get("entities", [])])
    if (not buys or buys["review"] or (date.fromisoformat(today) - date.fromisoformat(buys["through"])).days > FRESHNESS_DAYS
            or date.fromisoformat(min(awards["through"], buys["through"])) < end + timedelta(days=7)
            or date.fromisoformat(known) > start - timedelta(days=WEEKS * 7 - 1)):
        return 0, 10, None, None
    filings = {}
    checked, unknown = set(), set()
    for event in buys["events"]:
        if not periods[1] < event["date"] <= periods[0] or not ORDINARY.fullmatch(event["security"].strip()):
            continue
        flag = plan_for(ref, event)
        filings[event["accession"]] = flag
        if flag is not True:
            (checked if flag is False else unknown).add(date.fromisoformat(event["date"]))
    counts = {key: sum(v is value for v in filings.values())
              for key, value in (("declared", True), ("unchecked", False), ("unknown", None))}

    def best(dates):
        window = sequence(issuer, periods, today, SINCE, FRESHNESS_DAYS, purchase_dates=dates)
        if not window:
            return 0, None
        # A routine week (at or below the median) cannot earn points.
        points = max(0, 2 * window["lower"] - WEEKS) * Decimal(10) / WEEKS
        return _points(points), window

    confirmed, window = best(checked)
    ceiling = best(checked | unknown)[0] if unknown - checked else confirmed
    return confirmed, ceiling, window, counts


def quarters(source, periods, today, history):
    amounts = totals(source, periods, today)
    if amounts is None:
        return None
    revised, previous, prior_end = amounts
    start = date.fromisoformat(periods[1]) + timedelta(days=1)
    current = summary(source, start.isoformat(), periods[0], revised, history)
    prior = (summary(source, start.replace(year=start.year - 1).isoformat(), prior_end, previous, history)
             if previous is not None else None)
    return current, prior, prior_end


def components(issuer, periods, today, ref, history):
    amounts = quarters(issuer["contracts"], periods, today, history)
    if amounts is None:
        return None
    quarter, prior, prior_end = amounts
    current = Decimal(quarter["close_usd"]) if quarter["close_usd"] is not None else None
    previous = Decimal(prior["close_usd"]) if prior and prior["close_usd"] is not None else None
    revenue = ref.get("revenue")
    season = weight = bp = None
    if current is not None and current <= 0:
        season = weight = 0  # No positive obligations, regardless of either denominator.
    elif current is not None and previous is not None:
        excess = max(0, current - max(0, previous))
        season = _points(10 * excess / current)
    if revenue and current is not None:
        with localcontext() as ctx:
            ctx.prec = 60
            bp = current * 10000 / Decimal(revenue["usd"])
            weight = _points(min(10, max(0, bp) / 10))
            bp = format(bp.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP), "f")
    timing, ceiling, window, filings = _timing(issuer, periods, today, ref)
    return {"quarter_usd": quarter["close_usd"], "previous_end": prior_end,
            "previous_usd": prior["close_usd"] if prior else None,
            "history": quarter, "previous_history": prior,
            "revenue": revenue, "revenue_bp": bp,
            "filings": filings, "window": window, "season": season, "weight": weight,
            "timing": timing if timing == ceiling else None, "timing_min": timing, "timing_max": ceiling}


def combine(anomaly, context):
    if not anomaly or context is None:
        return None
    base = _points(Decimal(str(anomaly["score"])) * Decimal("0.7"))
    certain = base + sum(context[k] for k in ("season", "weight") if context[k] is not None)
    minimum = round(certain + context["timing_min"], 1)
    maximum = round(certain + context["timing_max"] + 10 * sum(context[k] is None for k in ("season", "weight")), 1)
    return {**context, "base": base, "min": minimum, "max": maximum,
            "score": minimum if minimum == maximum else None}
