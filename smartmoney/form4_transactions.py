"""Strict, supplemental Form 4 processing. The Confluence parser stays separate."""

from collections import defaultdict
from decimal import Decimal
import hashlib
import re
import unicodedata

from .annual_financials import ACCESSION, CIK, calendar_day
from .form4_insights import Purchase, Report
from .forms4 import _amount, _coding_code, _safe_xml, _txt, _value_of


_COMMON = re.compile(r"(?:class ([a-z0-9]+) )?(?:common stock|common shares|ordinary shares)"
                     r"(?:,? (?:par value )?\$[0-9.]+(?: par value)?(?: per share)?)?")
_DECIMAL = re.compile(r"(?:[0-9]{1,14}(?:\.[0-9]{1,12})?|\.[0-9]{1,12})")
_MECHANICAL = re.compile(r"offering|private placement|privately negotiated|purchase agreement|"
                         r"reinvestment|purchase plan|10b5-1|payroll|joint(?:ly| account| tenant)", re.I)
_OTHER_CURRENCY = re.compile(r"\b(?:CAD|AUD|NZD|HKD|SGD|EUR|GBP|CHF|JPY|CNY|SEK|NOK|"
                             r"Canadian dollars?|Australian dollars?|euros?|sterling|yen)\b|[€£¥]|(?:CA|HK|AU|C|A)\$",
                             re.I)


def common_class(title):
    match = _COMMON.fullmatch(" ".join(title.casefold().split()))
    return (match[1] or "common") if match else None


def _quantity(text):
    if not _DECIMAL.fullmatch(text):
        return None
    return Decimal(text)


def _cik(text):
    number = text.zfill(10)
    if not CIK.fullmatch(number) or not int(number):
        raise ValueError("Invalid ownership CIK")
    return number


def _name(text):
    result = " ".join(text.split())
    if not 0 < len(result) <= 180 or any(unicodedata.category(c) in {"Cc", "Cf"} for c in result):
        raise ValueError("Invalid ownership display name")
    return result


def _role(owner):
    flag = lambda tag: _txt(owner, tag).lower() in {"1", "true"}
    if flag("isOfficer"):
        title = _txt(owner, "officerTitle").casefold()
        for role, pattern in (("ceo", r"\bceo\b|chief executive"),
                              ("cfo", r"\bcfo\b|chief financial"),
                              ("coo", r"\bcoo\b|chief operating"),
                              ("vp", r"\bvp\b|vice president")):
            if re.search(pattern, title):
                return role
        return "officer"
    return "director" if flag("isDirector") else ""


def reviewed_purchases(documents, *, cik, symbol, security_class, as_of, save=None, audit=None, after_day=None,
                       relative=None, historical=False):
    """Keep distinct direct lots. Omit ambiguous amendments and related holdings."""
    seen = {}
    quarantined = set()
    lots = defaultdict(list)
    uncertain = set()
    balances = defaultdict(set)
    examined = 0
    for meta, xml in documents:
        accession, filed, form, document = meta
        if not ACCESSION.fullmatch(accession) or calendar_day(filed) > as_of:
            raise ValueError("Invalid ownership filing")
        digest = hashlib.sha256(xml.encode("utf-8")).digest()
        if accession in seen:
            if seen[accession] != (meta, digest):
                raise ValueError("Conflicting ownership accession")
            continue
        seen[accession] = meta, digest
        root = _safe_xml(xml)
        issuer = root.find("{*}issuer")
        owners = root.findall("{*}reportingOwner")
        accounts = tuple(_cik(_txt(o, "rptOwnerCik")) for o in owners)
        actual = _cik(_txt(issuer, "issuerCik"))
        if (actual != cik and cik not in accounts) or not accounts or _txt(root, "documentType") != form:
            raise ValueError("Mismatched ownership filing")
        if save is not None:
            save(accession, xml)
        if actual != cik and cik in accounts:
            continue  # The requested company is a reporting owner of another issuer.
        if relative is not None:
            if historical and any(re.search(r"\bjoint(?:ly| account| tenant)", " ".join(n.itertext()), re.I)
                                  for n in root.findall(".//{*}footnote")):
                raise ValueError("Unresolved historical joint ownership")
            if _txt(issuer, "issuerTradingSymbol").upper() == symbol:
                relative.add(meta, root, owners, accounts, security_class)
            elif historical:
                raise ValueError("Unresolved historical ownership symbol")
            if calendar_day(filed) <= relative.first:
                continue  # Only the companion includes the day exactly 90 days ago.
        if form == "4/A":
            # Quarantine this owner's in-window originals. A partial amendment
            # cannot be distinguished safely from a full replacement by its date alone.
            quarantined.update(accounts)
            continue
        if _txt(issuer, "issuerTradingSymbol").upper() != symbol:
            continue
        if (audit is not None and (audit.get("multiple_listings") or audit.get("binding"))
                and not audit.get("class_witness")):
            table = root.find("{*}nonDerivativeTable")
            if table is not None and any(
                row.tag.rsplit("}", 1)[-1] in {"nonDerivativeHolding", "nonDerivativeTransaction"}
                and common_class(_value_of(row, "securityTitle")) == security_class for row in table
            ):
                audit["class_witness"] = accession
        plan = _txt(root, "aff10b5One").lower()
        role = _role(owners[0])
        notes = {n.get("id"): " ".join(n.itertext()) for n in root.findall(".//{*}footnote")}
        for row in root.findall("./{*}nonDerivativeTable/{*}nonDerivativeTransaction"):
            if (_coding_code(row) != "P" or _amount(row, "transactionAcquiredDisposedCode").upper() != "A"
                    or common_class(_value_of(row, "securityTitle")) != security_class):
                continue
            examined += 1
            if examined > 5000:
                raise ValueError("Ownership line budget exceeded")
            day = _value_of(row, "transactionDate")
            day = re.sub(r"(Z|[+-](?:0[0-9]|1[0-3]):[0-5][0-9]|[+-]14:00)$", "", day)
            if calendar_day(day) > calendar_day(filed):
                # There is no reliable replacement date. Quarantine every named
                # account across filings, including any mirrored direct lots.
                quarantined.update(accounts)
                if audit is not None:
                    audit.setdefault("trade_after_filing", []).append(accession)
                continue
            if after_day and day <= after_day:
                continue
            shares = _quantity(_amount(row, "transactionShares"))
            price = _quantity(_amount(row, "transactionPricePerShare"))
            after = _quantity(_amount(row, "sharesOwnedFollowingTransaction"))
            if not shares or not price:
                continue
            refs = {n.get("id") for n in row.findall(".//{*}footnoteId")}
            if any(ref not in notes for ref in refs):
                raise ValueError("Unresolved ownership note")
            direct = _value_of(row, "directOrIndirectOwnership").upper() == "D"
            purchase = None
            if (len(owners) == 1 and role and plan in {"0", "false"} and direct
                    and not any(_MECHANICAL.search(notes[ref]) or _OTHER_CURRENCY.search(notes[ref]) for ref in refs)
                    and shares == int(shares) and after is not None and after == int(after)
                    and shares < 2**53 and after < 2**53):
                purchase = Purchase(day, int(shares), format(price.normalize(), "f"), int(after))
                balances[accounts[0], day, int(after)].add((accession, shares, price))
            elif not direct or len(owners) != 1:
                # Indirect or joint reports can describe the same shares in
                # differently aggregated rows for the same reporting owner.
                uncertain.update((owner, day) for owner in accounts)
            lots[day, shares, price].append((accounts, meta, purchase, owners[0], role))

    kept = defaultdict(list)
    for candidates in lots.values():
        # A joint/indirect line with the same economics can mirror a direct one.
        # Distinct eligible personal owners can buy the same size at the same price.
        if any(p is None for _, _, p, _, _ in candidates):
            continue
        by_owner = defaultdict(list)
        for account, meta, purchase, owner, role in candidates:
            if (account[0] not in quarantined and (account[0], purchase.day) not in uncertain
                    and len(balances[account[0], purchase.day, purchase.after]) == 1):
                by_owner[account[0]].append((meta, purchase, owner, role))
        for account, rows in by_owner.items():
            if len({r[1].after for r in rows}) != len(rows) or len({r[0] for r in rows}) != 1:
                continue  # Refiled lots or duplicated balances require a review.
            for meta, purchase, owner, role in rows:
                kept[meta, account, _name(_txt(owner, "rptOwnerName")), role].append(purchase)

    return tuple(Report(account, name, role, filed, accession, document, tuple(sorted(purchases)))
                 for (meta, account, name, role), purchases in sorted(kept.items())
                 for accession, filed, _, document in (meta,))
