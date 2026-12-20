"""Review purchase days, independently of quarterly 13F scores, from validated local records."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction

from .trump_anomaly import WEEKS
from .trump_context import ORDINARY, plan_for
from .trump_evidence import FRESHNESS_DAYS, NEARBY_DAYS, SINCE, TIMELINE_SIZE, _purchase_amount
from .trump_obligations import at

SPAN = range(-NEARBY_DAYS, NEARBY_DAYS + 1)
REFERENCE_DAYS = WEEKS * 5
MIN_POSITIVE_WEEKS = 4


def _ordinal(value):
    return date.fromisoformat(value).toordinal()


def _comparison(day, following, window, covered, start):
    # 26 weeks of weekday anchors. Even the latest control window ends
    # before the first day of the observed window. Weekends still count for awards.
    stop = day - 2 * NEARBY_DAYS
    first = stop - 7 * WEEKS
    if start > first - NEARBY_DAYS:
        return None
    hits = sum(d in covered for d in range(first, stop) if date.fromordinal(d).weekday() < 5)
    history = {"hits": hits, "days": REFERENCE_DAYS, "percent": round(100 * hits / REFERENCE_DAYS)}
    if following is None:
        return history
    # Compare like-sized blocks, excluding the purchase day and its entire preceding week.
    weeks = [window(end - 7, end - 1)["amount"]
             for end in range(day - NEARBY_DAYS, day - NEARBY_DAYS - 7 * WEEKS, -7)]
    if None in weeks:
        return history
    positive = [v for v in weeks if v > 0]
    return {**history, "positive": len(positive), "lower": sum(v < following for v in positive)}


def _priority(case):
    """Conservative editorial tiers, not probabilities. Only strictly later signatures qualify."""
    after, history = case["after"], case["history"]
    if not case["complete"]:
        return 3, "incomplete"
    if not after["count"]:
        return (5, "same") if case["same"]["count"] else (6, "after")
    if not case["eligible"]:
        return 4, "plan" if case["planned"] else "security"
    if after["amount"] is None or case["before"]["amount"] is None:
        return 3, "missing"
    if after["amount"] <= 0:
        return 2, "nonpositive"
    if not history:
        return 3, "history"
    if history["hits"] * 2 >= history["days"]:
        return 2, "frequent"
    if "positive" not in history:
        return 3, "missing"
    if history["positive"] < MIN_POSITIVE_WEEKS:
        return 3, "limited"
    if history["lower"] * 4 < history["positive"] * 3:
        return 2, "ordinary"
    if after["amount"] <= case["before"]["amount"]:
        return 2, "previous"
    if case["review"] or case["unknown"] or case["unpriced"]:
        return 1, "verify"
    return 0, "review"


def _order(case):
    history = case["history"] or {}
    share = Fraction(history["lower"], history["positive"]) if history.get("positive") else 0
    # Never use the full-period totals, a 13F score or a number of trade lines as a proxy.
    return (case["tier"], history.get("hits", REFERENCE_DAYS + 1), -share,
            -case["buyers"], -case["verified_usd"], -case["ordinal"], case["ticker"])


def _purchase_day(events, ref):
    ordinary = [e for e in events if ORDINARY.fullmatch(e["security"].strip())]
    eligible = [e for e in ordinary if plan_for(ref, e) is not True]
    verified = [e for e in eligible if plan_for(ref, e) is False and e["unit_price_usd"] is not None]
    prices = [_purchase_amount(e) for e in events]
    owners = {e["owner_cik"]: e["owner"] for e in events}
    return {
        "owner": next(iter(owners.values())) if len(owners) == 1 else None, "officers": len(owners),
        "paid": sum(prices) if None not in prices else None,
        "eligible": len(eligible), "planned": len(ordinary) - len(eligible),
        "unknown": any(plan_for(ref, e) is None for e in eligible),
        "unpriced": any(e["unit_price_usd"] is None for e in eligible),
        "buyers": len({e["owner_cik"] for e in verified}),
        "verified_usd": sum(_purchase_amount(e) for e in verified),
    }


def _cases(ticker, issuer, ref, today, actions):
    awards, purchases = issuer["contracts"], issuer["purchases"]
    if not awards or not purchases or not purchases["events"]:
        return
    if "ledger" in awards:
        counts = {_ordinal(d): n for d, n in awards["ledger"]["days"].items()}
        by_day = None  # Monthly dollars cannot be allocated to individual days.
    else:
        counts, by_day = Counter(), defaultdict(list)
        for event in awards["events"]:
            day = _ordinal(event["date"])
            counts[day] += 1
            by_day[day].append(event)
    covered = {d + delta for d in counts for delta in SPAN}
    grouped = defaultdict(list)
    for event in purchases["events"]:
        day = _ordinal(event["date"])
        if day in covered:
            grouped[day].append(event)
    if not grouped:
        return
    start = max([_ordinal(SINCE)] + [_ordinal(e["since"]) for e in awards.get("exhibit", {}).get("entities", [])])
    through = _ordinal(min(awards["through"], purchases["through"]))
    fresh = _ordinal(today) - through <= FRESHNESS_DAYS

    def window(first, last):
        dates = range(first, last + 1)
        end = date.fromordinal(last).isoformat()
        events = [e for d in dates for e in by_day.get(d, ())] if by_day is not None else []
        count = sum(counts.get(d, 0) for d in dates)
        complete = last <= through and len(events) == count and all(e["id"] in actions for e in events)
        return {"count": count, "end": end,
                "revised": sum(Decimal(e["amount_usd"]) for e in events) if len(events) == count else None,
                "amount": sum(at(actions[e["id"]], end) for e in events) if complete else None}

    for day, trades in grouped.items():
        calendar = [(date.fromordinal(day + i).isoformat(), counts.get(day + i, 0)) for i in SPAN]
        case = {
            "ticker": ticker, "issuer": issuer["name"], "date": date.fromordinal(day).isoformat(),
            "ordinal": day, "revised_through": awards["through"],
            "complete": fresh and not awards["excluded_recipients"]
                        and start <= day - NEARBY_DAYS and day + NEARBY_DAYS <= through,
            "review": bool(purchases["review"]),
            "before": window(day - NEARBY_DAYS, day - 1), "same": window(day, day),
            "after": window(day + 1, day + NEARBY_DAYS),
            "calendar": calendar, "peak": max(n for _, n in calendar),
            "next_day": next((i for i in range(1, NEARBY_DAYS + 1) if day + i in counts), None),
            **_purchase_day(trades, ref),
        }
        # Purchases sort before signatures on the same day. Link straight to the first purchase.
        case["timeline_page"] = case["after"]["count"] // TIMELINE_SIZE + 1
        case["history"] = (_comparison(day, case["after"]["amount"], window, covered, start)
                           if case["complete"] else None)
        case["tier"], case["reason"] = _priority(case)
        yield case


def ranking(issuers, references, today, histories):
    with localcontext() as ctx:
        ctx.prec = 100
        cases = [case for ticker, issuer in issuers.items()
                 for case in _cases(ticker, issuer, references.get(issuer["cik"], {}), today,
                                    histories.get(ticker, {}))]
        return sorted(cases, key=_order)
