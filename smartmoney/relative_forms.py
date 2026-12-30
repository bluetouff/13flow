"""Form 4 companion evidence. Never add amounts from separate signal families."""
from collections import defaultdict
from datetime import timedelta
import re

from .annual_financials import calendar_day
from .form4_insights import MAX_TRADES
from .form4_transactions import _name, _quantity, _role, common_class, _OTHER_CURRENCY
from .forms4 import _amount, _coding_code, _txt, _value_of
from .relative_conviction import Disclosure, Trade


class Filings:
    """One bounded issuer window, shared XML parser, independent P/S reconciliation."""

    def __init__(self, today, after=None):
        self.first = today - timedelta(days=90)
        self.after = after
        self.forms = []
        self.activity = []
        self.rows = 0
        self.balances = set()
        self.lots = {}
        self.amended = set()
        self.traders = set()
        self.review = False

    def add(self, meta, root, owners, accounts, security_class):
        if self.review:
            return
        try:
            self._read(meta, root, owners, accounts, security_class)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            self.review = True

    def _read(self, meta, root, owners, accounts, security_class):
        accession, filed, form, document = meta
        if form == "4/A":
            self.amended.update(accounts)
            if not accounts or any(_coding_code(row) in {"P", "S"} for row in
                                   root.findall("./{*}nonDerivativeTable/{*}nonDerivativeTransaction")):
                self.review = True
            return
        footnotes = root.findall(".//{*}footnote")
        notes = {n.get("id"): " ".join(n.itertext()) for n in footnotes}
        if len(notes) != len(footnotes) or not all(notes):
            raise ValueError("Ambiguous ownership footnotes")
        grouped = defaultdict(int)
        planned = _txt(root, "aff10b5One").lower() in {"1", "true"}
        sides = set()
        rows = []
        for row in root.findall("./{*}nonDerivativeTable/{*}nonDerivativeTransaction"):
            code = _coding_code(row)
            if code not in {"P", "S"}:
                continue
            self.rows += 1
            if (self.rows > MAX_TRADES or len(accounts) != 1
                    or common_class(_value_of(row, "securityTitle")) != security_class
                    or _amount(row, "transactionAcquiredDisposedCode") != {"P": "A", "S": "D"}[code]):
                raise ValueError("Unresolved lot")
            day = re.sub(r"(Z|[+-]\d\d:\d\d)$", "", _value_of(row, "transactionDate"))
            if not self.first <= calendar_day(day) <= calendar_day(filed) or (self.after and day <= self.after):
                raise ValueError("Trade outside the covered period")
            shares = _quantity(_amount(row, "transactionShares"))
            price = _quantity(_amount(row, "transactionPricePerShare"))
            balance = _quantity(_amount(row, "sharesOwnedFollowingTransaction"))
            direct = _value_of(row, "directOrIndirectOwnership")
            if (not shares or not price or shares != int(shares) or shares >= 2**53
                    or balance is None or direct not in {"D", "I"}):
                raise ValueError("Unverified transaction terms")
            refs = [n.get("id") for n in row.findall(".//{*}footnoteId")]
            text = " ".join(notes[ref] for ref in refs)
            if _OTHER_CURRENCY.search(text):
                raise ValueError("Currency requires review")
            if re.search(r"10b5-1|purchase plan|reinvestment|payroll", text, re.I):
                planned = True
            sides.add((code, direct))
            key = accounts[0], day, balance
            lot = day, code, shares, price
            if (len(sides) != 1 or key in self.balances
                    or (lot in self.lots and (direct == "I" or self.lots[lot] == "I"))):
                raise ValueError("Ambiguous ownership or duplicate")
            self.balances.add(key)
            self.lots[lot] = direct
            grouped[day, price] += int(shares)
            rows.append([day, str(int(shares)), format(balance, "f"),
                         _value_of(row, "natureOfOwnership")[:180]])
        if grouped:
            self.traders.update(accounts)
            code, direct = sides.pop()
            owner = owners[0]
            role = _role(owner) or ("holder" if _txt(owner, "isTenPercentOwner").lower() in {"1", "true"} else "")
            if not role:
                raise ValueError("Unverified reporting role")
            trades = tuple(Trade(d, n, format(p, "f")) for (d, p), n in sorted(grouped.items()))
            self.forms.append(Disclosure(code, _name(_txt(owner, "rptOwnerName")), role, filed, accession,
                                         document, trades, direct == "I", planned))

            # Reuse exactly the lots accepted above, independently of the net-buy rule.
            from .unusual_activity import activity_receipt
            # Dividend reinvestment on a phantom stock award is not a Table I purchase plan.
            # Exclude only that phrase, only on notes referenced exclusively by Table II.
            derivative = set(root.findall("./{*}derivativeTable//{*}footnoteId"))
            outside = {n.get("id") for n in root.findall(".//{*}footnoteId") if n not in derivative}
            for key in {n.get("id") for n in derivative} - outside:
                if re.search(r"\bphantom stock\b", notes.get(key, ""), re.I):
                    notes[key] = re.sub(r"\bdividend reinvestment\b", "", notes[key], flags=re.I)
            self.activity.append(activity_receipt(self.forms[-1], accounts[0], rows, notes))

    def result(self):
        if self.review or self.amended & self.traders:
            return {"status": "review"}
        buys = sum(f.amount for f in self.forms if f.code == "P")
        sales = sum(f.amount for f in self.forms if f.code == "S")
        if not buys or buys < sales:
            return {"status": "no_signal"}
        return {"status": "available", "forms": self.forms}
