"""Descriptive evidence for the 13F / Form 4 companion, separate from scoring.

Inputs are reviewed share books and screened, single-owner Table I filings.
A missing book is None. A missing line in a reviewed book is encoded as 0.
"""
from collections import defaultdict
from decimal import Decimal
import re

from .annual_financials import calendar_day, CIK
from .form4_insights import _sec
from .form4_transactions import common_class, _quantity
from .portfolio import adjacent_quarters
from .stock_splits import split_between
from .watch_metrics import _suspect_split


def trajectory(cusip, manager, points):
    """Classify the last transition only. Preserve gaps and the original filings."""
    if len(points) != 6:
        raise ValueError("Six quarter ends required")
    history = []
    uncertain = False
    for i, (day, shares, value, accession, filed) in enumerate(points):
        if i and not adjacent_quarters(points[i - 1][0], day):
            raise ValueError("Nonconsecutive quarters")
        if shares is None:
            if any(x is not None for x in (value, accession, filed)):
                raise ValueError("Partial share book")
            history.append(dict(day=day, shares=None))
            continue
        if (type(shares) is not int or type(value) is not int or min(shares, value) < 0
                or bool(shares) != bool(value) or calendar_day(filed) < calendar_day(day)):
            raise ValueError("Invalid 13F position")
        if i >= 4:
            prev, count, amount = points[i - 1][:3]
            if split_between(cusip, prev, day) or (shares and count and
                    _suspect_split((0, count, amount), (0, shares, value))):
                uncertain = True
        history.append(dict(day=day, shares=shares, filed=filed, url=_sec(manager, accession)))
    q = [p["shares"] for p in history]
    before, after = q[-2:]
    if before is None or after is None or before == after:
        raise ValueError("No comparable movement")
    # Presence alone is independent of the number of shares or their unit.
    if not before:
        label = "short" if None in q else "return" if any(q[:-2]) else "first"
    elif not after:
        label = "exit_long" if all(q[-5:-1]) else "exit"
    elif uncertain:
        label = "review"
    elif after < before:
        label = "trim"
    elif q[-3] and q[-3] < before:
        label = "faster" if after - before > before - q[-3] else "build"
    else:
        label = "add"
    return dict(points=history, change=after - before, kind=label, cik=manager)


def _balance(lots):
    """A single chain only. Different accounts or duplicated balances are ambiguous."""
    before = after = None
    last = ""
    if not lots:
        raise ValueError("Missing lots")
    for day, size, balance, _ in lots:
        calendar_day(day)
        n, end = _quantity(size), _quantity(balance)
        if not n or n != int(n) or end is None or end < n:
            raise ValueError("Invalid quantity or balance")
        if last > day or (after is not None and end - n != after):
            return None
        if before is None:
            before = end - n
        last, after = day, end
    return before, after


_PLAN = re.compile(r"10b5[- ]?1|purchase plan|reinvest|payroll", re.I)
_REVIEW = re.compile(r"inadvertent|correction|jointly|private placement|subscription agreement", re.I)


def prior_activity(rows, *, issuer, owner, symbol, security_class, start, stop):
    """Return comparable pre-window days, without silently treating 4/A as a new trade."""
    daily = defaultdict(int)
    links = {}
    seen = set()
    review = False
    for accession, record in rows:
        cik, ticker, _, filed, form, plan, _, accounts, trades, notes = record
        if cik != issuer or owner not in {a[0] for a in accounts} or not start <= filed < stop:
            raise ValueError("Wrong historical filing")
        if accession in seen:
            raise ValueError("Repeated historical accession")
        seen.add(accession)
        url = _sec(issuer, accession)
        if form != "4" or len(accounts) != 1 or symbol != ticker:
            review = True
            continue
        if str(plan).lower() not in ("0", "false"):
            continue
        for title, day, code, side, n, _, _, mode, refs in trades:
            if code not in ("P", "S") or mode != "D":
                continue
            qty = _quantity(n)
            if (not qty or qty != int(qty) or not start <= day <= filed
                    or common_class(title) != security_class or any(k not in notes for k in refs)
                    or side != {"P": "A", "S": "D"}[code]):
                review = True
                continue
            if _PLAN.search(" ".join(notes[k] for k in refs)):
                continue
            daily[day, code] += int(qty)
            links[accession] = dict(accession=accession, url=url, filed=filed, code=code)
    buys = [qty for (_, code), qty in daily.items() if code == "P"]
    sales = [day for day, code in daily if code == "S"]
    return dict(previous=len(buys), sales=len(sales), peak=max(buys, default=0), review=review,
                links=sorted(links.values(), key=lambda a: a["filed"], reverse=True))


def ownership(issuer, forms, managers):
    """Count reporting CIKs, never infer independent beneficial owners or net against 13Fs."""
    seen, groups, lots = {}, defaultdict(list), set()
    for f in forms:
        key = f["accession"]
        owner = f["owner"]
        if not CIK.fullmatch(owner) or not int(owner) or f["side"] not in ("P", "S"):
            raise ValueError("Invalid reporting owner or side")
        if key in seen:
            if f != seen[key]:
                raise ValueError("Inconsistent Form 4")
            continue
        seen[key] = f
        if f["side"] != "P":
            continue
        url = _sec(issuer, key, f["document"])
        for day, size, end, _ in f["lots"]:
            lot = owner, day, Decimal(end)
            if lot in lots or calendar_day(day) > calendar_day(f["filed"]):
                raise ValueError("Conflicting Form 4 lots")
            lots.add(lot)
        balance = _balance(f["lots"])
        qty = sum(int(Decimal(row[1])) for row in f["lots"])
        groups[owner].append(dict(**f, url=url, balance=balance, qty=qty))
    result = []
    for owner, filings in groups.items():
        filings.sort(key=lambda f: (f["lots"][0][0], f["filed"], f["accession"]))
        direct = [f for f in filings if not f["plan"] and not f["indirect"]]
        indirect = [f for f in filings if not f["plan"] and f["indirect"]]
        match = next((m for m in managers if m["cik"] == owner), None)
        result.append(dict(owner=owner, name=filings[-1]["name"], direct=direct,
                           indirect=indirect, filings=filings, match=match))
    return result


def personal_activity(group, prior):
    """First qualifying purchase filing per reporting person, never a sum of percentages."""
    direct = group["direct"]
    if not direct:
        return None
    filing = direct[0]
    pair = filing["balance"]
    if (filing["role"] == "holder" or pair is None or _REVIEW.search(filing.get("notes", "")) or filing.get("review")
            or group["match"] or len({row[0] for row in filing["lots"]}) != 1):
        return dict(kind="review", filing=filing, pct=None, prior=prior)
    before, after = pair
    pct = (after - before) * 100 / before if before else None
    if prior["review"]:
        kind = "history_review"
    elif not prior["previous"]:
        kind = "reversal" if prior["sales"] else "quiet"
    elif prior["previous"] >= 3 and filing["qty"] > prior["peak"]:
        kind = "record"
    else:
        kind = "repeat"
    return dict(kind=kind, filing=filing, pct=pct, prior=prior)


def activity_receipt(disclosure, owner, rows, notes):
    """Keep the original balances, never copy free-form SEC notes into the web model."""
    text = " ".join(notes.values())
    vehicle = ""
    if disclosure.indirect:
        names = set(re.findall(
            r"\b(?:Common Shares|shares of common stock) held by ([A-Z][A-Za-z0-9 &.'-]+, (?:Ltd\.|L\.P\.|LLC))",
            text))
        if len(names) == 1 and len(rows) == 1:
            candidate = names.pop()
            if len(candidate) <= 100 and f"{int(Decimal(rows[0][2])):,}" in text:
                vehicle = candidate
    return dict(owner=owner, name=disclosure.name, role=disclosure.role, side=disclosure.code,
                filed=disclosure.filed, accession=disclosure.accession, document=disclosure.document,
                lots=rows, indirect=disclosure.indirect, plan=disclosure.planned or bool(_PLAN.search(text)),
                vehicle=vehicle, review=bool(_REVIEW.search(text)))
