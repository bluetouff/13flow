"""Read-only stock evidence, separate from Confluence scoring."""
from collections import Counter
from datetime import date
from decimal import Decimal
import re
from typing import NamedTuple

from .annual_financials import calendar_day
from .form4_insights import ACCESSION, CIK, Holding, _sec
from .portfolio import adjacent_quarters
from .validation_conviction import movement


class Move(NamedTuple):
    cik: str
    manager: str
    before: Holding
    after: Holding
    # Position and SH-only book in the same filing, excluding options.
    value: int
    book: int
    threshold: float
    quarters: int
    increases: int
    decreases: int

    @property
    def change(self):
        return self.after.shares - self.before.shares

    @property
    def fraction(self):
        shares = self.after.shares if self.change > 0 else self.before.shares
        return self.change * self.value / (shares * self.book)


class Trade(NamedTuple):
    day: str
    shares: int
    price: str


class Disclosure(NamedTuple):
    code: str
    name: str
    role: str
    filed: str
    accession: str
    document: str | None
    trades: tuple[Trade, ...]
    indirect: bool = False
    planned: bool = False

    @property
    def amount(self):
        return sum(Decimal(t.price) * t.shares for t in self.trades)


def stock_note(stock, case, today: date):
    """Use only the reviewed share class. Do not mix in current-quarter votes."""
    if (not case or case["symbol"] != stock["ticker"]
            or {h["cusip"] for h in stock["holders"]} != {case["cusip"]}):
        return None
    previous, current = case["quarters"]
    cutoff = date.fromisoformat(case["as_of"])
    if (not adjacent_quarters(previous, current) or cutoff > today
            or (stock["latest_13f_quarter"] or "") < current):
        return None

    moves = case["moves"]
    if len({m.cik for m in moves}) != len(moves):
        return None
    for m in moves:
        if not (CIK.fullmatch(m.cik) and int(m.cik)
                and ACCESSION.fullmatch(m.before.accession) and ACCESSION.fullmatch(m.after.accession)
                and previous < m.before.filed <= m.after.filed <= case["as_of"]
                and current < m.after.filed and m.before.accession != m.after.accession
                and min(m.before.shares, m.after.shares) >= 0
                and abs(m.change) * 200 > m.before.shares
                and 0 < m.value <= m.book and 3 <= m.quarters <= 4
                and min(m.increases, m.decreases) >= 20
                and 0 < m.threshold <= abs(m.fraction) <= 1):
            return None
    up = sum(m.change > 0 for m in moves)
    down = len(moves) - up
    if (up < max(3, down) or not up <= case["comparable"][0] <= case["v1"][0]
            or not down <= case["comparable"][1] <= case["v1"][1]):
        return None

    buys, sells = [], []
    seen = set()
    for doc in case["forms"]:
        filed = date.fromisoformat(doc.filed)
        if (doc.accession in seen or doc.code not in ("P", "S") or not doc.trades
                or not 0 <= (cutoff - filed).days <= 90):
            return None
        seen.add(doc.accession)
        for t in doc.trades:
            if (not 0 <= (cutoff - date.fromisoformat(t.day)).days <= 90
                    or t.day > doc.filed or t.shares <= 0 or Decimal(t.price) <= 0):
                return None
        try:
            link = _sec(case["cik"], doc.accession, doc.document)
        except ValueError:
            return None
        (buys if doc.code == "P" else sells).append((doc, link))
    bought = sum(d.amount for d, _ in buys)
    sold = sum(d.amount for d, _ in sells)
    if not buys or bought < sold:
        return None
    # Retrospective prices are deliberately separate from the selection.
    outcomes = [r for r in case["outcomes"] if r["end"] <= today.isoformat()]
    return dict(case, up=up, down=down, lead=max(moves, key=lambda m: m.fraction),
                buys=buys, sells=sells, bought=bought, sold=sold, outcomes=outcomes)


def _disclosures(rows):
    for code, name, role, filed, accession, document, lots, indirect, planned in rows:
        if (role not in {"ceo", "cfo", "coo", "vp", "director", "officer", "holder"}
                or not isinstance(name, str) or not 0 < len(name) <= 180
                or type(indirect) is not bool or type(planned) is not bool):
            raise ValueError("Invalid owner")
        calendar_day(filed)
        trades = []
        for day, shares, price in lots:
            calendar_day(day)
            if (type(shares) is not int or not 0 < shares < 2**53
                    or not re.fullmatch(r"[0-9]{1,14}(?:[.][0-9]{1,12})?", price)):
                raise ValueError("Invalid ownership row")
            trades.append(Trade(day, shares, price))
        yield Disclosure(code, name, role, filed, accession, document, tuple(trades), indirect, planned)


def automatic_note(stock, evidence, profiles, today):
    """Join only exact 13F pairs and the same verified Form 4 share class."""
    try:
        if (not profiles or not evidence or evidence["symbol"] != stock["ticker"]
                or evidence["status"] not in {"available", "no_eligible_purchase"}
                or evidence.get("relative", {}).get("status") != "available"
                or not 0 <= (today - calendar_day(evidence["as_of"])).days <= 5):
            return None
        previous, current = profiles["quarters"]
        if current != stock["latest_13f_quarter"] or not adjacent_quarters(previous, current):
            return None
        cusip = evidence["cusip"]
        counts = Counter(m["move"] for m in stock["movements"])
        v1 = (counts["NEW"] + counts["ADD"], counts["TRIM"] + counts["EXIT"])
        strong = []
        seen = set()
        comparable = [0, 0]
        for m, before, after, code in stock["_form4_basis"]:
            cik = m["cik"]
            if (code != cusip or cik in seen or m["previous_quarter"] != previous
                    or m["current_quarter"] != current or max(before.filed, after.filed) > evidence["as_of"]):
                return None
            seen.add(cik)
            if cik not in profiles["managers"]:
                continue
            left, right, up, down, n, rises, cuts = profiles["managers"][cik]
            if (before.amended or after.amended or [before.accession, before.filed] != left[:2]
                    or [after.accession, after.filed] != right[:2]):
                return None
            a, b = m["prev_value_usd"], m["curr_value_usd"]
            if not all(0 <= v < 2**53 and int(v) == v for v in (a, b)):
                continue
            a, b = int(a), int(b)
            change = movement((before.shares, a) if before.shares else None,
                              (after.shares, b) if after.shares else None, left[2], right[2],
                              prior_scale=left[3], current_scale=right[3])
            if not change:
                continue
            comparable[int(change < 0)] += 1
            threshold, value, total = (up, b, right[2]) if change > 0 else (down, a, left[2])
            if abs(change) >= threshold:
                strong.append(Move(cik, m["label"], before, after, value, total, threshold, n, rises, cuts))
        case = dict(symbol=stock["ticker"], issuer=stock["holders"][0]["issuer"], automatic=True,
                    cik=evidence["cik"], cusip=cusip, quarters=(previous, current), as_of=evidence["as_of"],
                    moves=sorted(strong, key=lambda x: -x.fraction), v1=v1, comparable=comparable,
                    forms=list(_disclosures(evidence["relative"]["forms"])), outcomes=())
        return stock_note(stock, case, today)
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError):
        return None
