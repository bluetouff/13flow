"""Additional, dated evidence for the stock-page Form 4 collector only."""

from collections import defaultdict
from datetime import datetime
import hashlib
import re
from typing import NamedTuple

from .amendments import COMPOSITION_STATUS_SQL
from .annual_financials import ACCESSION, CIK, SYMBOL, calendar_day
from .form4_transactions import common_class
from .forms4 import _safe_xml


class Share(NamedTuple):
    quarter: str
    cusip: str
    label: str


_CLASS = re.compile(r"(?:(?:COM(?:MON)?(?: STOCK| SHS| NEW)?|CAP STK) )?CL(?:ASS)? ([A-Z0-9])"
                    r"(?: COM(?: STK| NEW)?| NEW)?")
_COMMON = re.compile(r"COM(?: NEW| SHS| STK)?|COMMON(?: STOCK| SHARES)?|ORDINARY SHARES")
_INCOMPATIBLE = re.compile(r"\b(?:ADS|ADR|PFD|PREF|PREFERRED|DEPOSITARY|WARRANTS?|UNITS?|ETF|"
                           r"SPONSORED|SPON|RIGHTS?|NOTES?|BONDS?|DEBT|SER|SERIES|BEN|BENEFICIAL|"
                           r"FUND|WTS?|REPSTG|DEB|UT)\b|\*W EXP")


def share_support(conn, today, managers):
    """Require independent, complete 13Fs for the same instrument in the latest quarter."""
    quarter, = conn.execute("SELECT MAX(report_date) FROM latest_filings").fetchone()
    if not quarter or not 0 <= (today - calendar_day(quarter)).days <= 135:
        return {}
    symbols, identifiers = defaultdict(set), defaultdict(set)
    votes = defaultdict(lambda: defaultdict(set))
    excluded = set()
    for symbol, cusip, title, manager in conn.execute(f"""
        SELECT UPPER(h.ticker), h.cusip, h.title_of_class, f.cik
        FROM latest_filings l JOIN filings f USING(accession)
        JOIN holdings h USING(accession)
        LEFT JOIN filing_revisions r USING(accession)
        WHERE l.report_date=? AND f.filing_date BETWEEN l.report_date AND ?
          AND f.source_issue IS NULL AND {COMPOSITION_STATUS_SQL}='complete'
          AND f.form IN ('13F-HR','13F-HR/A') AND h.put_call='' AND h.sh_prn_type='SH'
          AND h.shares>0 AND h.ticker_confidence>=.95
          AND NOT EXISTS (SELECT 1 FROM filing_components c WHERE c.accession=f.accession)
    """, (quarter, today.isoformat())):
        if manager not in managers:
            continue
        symbols[cusip].add(symbol)
        identifiers[symbol].add(cusip)
        if not isinstance(title, str):
            continue
        title = " ".join(title.upper().split())
        if _INCOMPATIBLE.search(title):
            excluded.add(symbol)
            continue
        if match := _CLASS.fullmatch(title):
            label = match[1].lower()
        elif _COMMON.fullmatch(title):
            label = "common"
        else:
            continue
        witnesses = votes[symbol][label]
        if len(witnesses) < 2:
            witnesses.add(manager)
    result = {}
    for symbol, labels in votes.items():
        if symbol in excluded or len(identifiers[symbol]) != 1 or not symbol or not SYMBOL.fullmatch(symbol):
            continue
        cusip, = identifiers[symbol]
        if len(symbols[cusip]) != 1 or not cusip or not re.fullmatch(r"[A-Z0-9]{9}", cusip):
            continue
        # A generic "COM" label never disambiguates two named classes.
        explicit = labels.keys() - {"common"}
        if len(explicit) > 1:
            continue
        label = next(iter(explicit), "common")
        if len(labels[label]) >= 2:
            result[symbol] = Share(quarter, cusip, label)
    return result


def _text(root, path):
    nodes = root.findall(path)
    if len(nodes) != 1 or len(nodes[0]) or not nodes[0].text:
        return ""
    return nodes[0].text.strip()


def _schedule_class(title):
    title = " ".join(title.casefold().split())
    title = re.sub(r",? (?:no|without) par value(?: per share)?$", "", title)
    return common_class(title)


def _schedule_matches(xml, form, cik, share, filed, *, reviewed_event=None):
    kind = form.removesuffix("/A")[-1]
    namespace = "http://www.sec.gov/edgar/schedule13" + ("g" if kind == "G" else "D")
    root = _safe_xml(xml)
    ns = "{" + namespace + "}"
    if root.tag != ns + "edgarSubmission":
        return False
    if (_text(root, f"{ns}headerData/{ns}submissionType") != form
            or _text(root, f"{ns}headerData/{ns}filerInfo/{ns}liveTestFlag") != "LIVE"):
        return False
    headers = root.findall(f"{ns}formData/{ns}coverPageHeader")
    if len(headers) != 1:
        return False
    head, = headers
    if len(head.findall(ns + "issuerInfo")) != 1:
        return False
    issuer = ns + "issuerInfo/" + ns
    identifier = issuer + ("issuerCik" if kind == "G" else "issuerCIK")
    event = _text(head, ns + ("eventDateRequiresFilingThisStatement" if kind == "G" else "dateOfEvent"))
    try:
        day = datetime.strptime(event, "%m/%d/%Y").date().isoformat()
    except ValueError:
        return False
    title = _text(head, ns + "securitiesClassTitle")
    if reviewed_event is not None:
        # Only the dated reviews can bridge earlier events, with separate 13F continuity.
        if day != reviewed_event or day > share.quarter:
            return False
        title = re.sub(r"^Common Stock \(Par Value (\$[0-9]+\.[0-9]+)\)$",
                       r"Common Stock, par value \1", title, flags=re.I)
    elif day < share.quarter:
        return False
    return (day <= filed and _text(head, identifier) == cik
            and _text(head, issuer + "issuerCusips/" + ns + "issuerCusipNumber") == share.cusip
            and _schedule_class(title) == share.label)


def schedule_proof(recent, cik, share, today, sec, cache, *, reviewed_event=None, reviewed_accessions=()):
    """Only the latest filing day. Check both documents for a reviewed pair."""
    if not CIK.fullmatch(cik) or not int(cik) or bool(reviewed_event) != bool(reviewed_accessions):
        return None
    cols = ("accessionNumber", "filingDate", "form", "primaryDocument")
    entries = []
    for acc, filed, form, doc in zip(*(recent[k] for k in cols), strict=True):
        if form not in {"SCHEDULE 13G", "SCHEDULE 13G/A", "SCHEDULE 13D", "SCHEDULE 13D/A"}:
            continue
        if calendar_day(filed) > today or filed < (reviewed_event or share.quarter):
            continue
        if not ACCESSION.fullmatch(acc):
            return None
        if acc[:10] != cik:
            entries.append((filed, acc, form, doc))
    if not entries:
        return None
    # Preserve EDGAR's ordering within a filing day, not the filer's CIK order.
    latest = max(entries, key=lambda row: row[0])
    if not reviewed_accessions:
        return _schedule_document(latest, cik, share, sec, cache, None)
    same_day = [row for row in entries if row[0] == latest[0]]
    if (len(same_day) != len(reviewed_accessions) or len(same_day) > 2
            or {row[1] for row in same_day} != set(reviewed_accessions)
            or any(row[2] not in {"SCHEDULE 13G", "SCHEDULE 13G/A"} for row in same_day)):
        return None
    by_id = {row[1]: row for row in same_day}
    proofs = [_schedule_document(by_id[acc], cik, share, sec, cache, reviewed_event)
              for acc in reviewed_accessions]
    if not all(proofs):
        return None
    if len(proofs) == 2:
        proofs[0]["corroborating"] = proofs[1]
    return proofs[0]


def _schedule_document(entry, cik, share, sec, cache, reviewed_event):
    filed, acc, form, doc = entry
    kind = form.removesuffix("/A")[-1]
    if not re.fullmatch(rf"(?:xslSCHEDULE_13{kind}_X0[12]/)?primary_doc\.xml", doc):
        return None
    path = cache._filing_cache_path(cik, acc)
    xml = cache._read_filing_cache(path)
    downloaded = xml is None
    if downloaded:
        url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-', '')}/primary_doc.xml"
        xml = sec(url, limit=1_500_000, raw=True)
    if not _schedule_matches(xml, form, cik, share, filed, reviewed_event=reviewed_event):
        return None
    if downloaded:
        cache._write_filing_cache(path, xml)
    return dict(form=form, accession=acc, filed=filed, quarter=share.quarter, label=share.label,
                sha256=hashlib.sha256(xml.encode("utf-8")).hexdigest())


# Sysco's 8-K12B establishes succession. The 13D identifies the NEW common stock.
# Same NYSE ticker, different CIK and CUSIP. Do not join the predecessor's 13Fs.
SYSCO_CIK = "0002134688"
SYSCO_CUSIP = "87184T101"
SYSCO_CLOSE = "2026-12-16"


def sysco_successor(data, cusip, today):
    if (cusip not in {"871829107", SYSCO_CUSIP} or data["name"] != "Sysco Holdings Corp"
            or data["tickers"] not in ([], ["SYY"]) or today.isoformat() < "2026-12-18"):
        return False
    recent = data["filings"]["recent"]
    entries = set(zip(recent["form"], recent["filingDate"], recent["accessionNumber"], strict=True))
    return {("8-K12B", SYSCO_CLOSE, "0001104659-26-137625"),
            ("SCHEDULE 13D", "2026-12-18", "0001140361-26-048879")} <= entries
