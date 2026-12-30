"""Quarter-specific common-share evidence, restricted to the Form 4 companion.

The cover-page pairs below were checked against TradingSymbol and Security12bTitle
in the same SEC context (Citigroup uses the 8-K's exhibit 99.2). These references
alone never admit an issuer. Require current filings, the latest matching 13G,
continuous 13Fs from two managers and a Table I witness on each refresh.
"""
from collections import defaultdict
from pathlib import Path
import sqlite3
from typing import NamedTuple

from .annual_financials import ACCESSION, CIK, calendar_day
from .form4_identity import _COMMON, _INCOMPATIBLE, _CLASS, Share, schedule_proof
from .relative_profiles import DIRECTORY, _historical, periods
from .stock_splits import split_between
from .trump_identity import issuer_key

QUARTER = "2026-09-30"


class Review(NamedTuple):
    cik: str
    cusip: str
    name: str
    event: str
    schedule: str
    form: str
    cover: str
    document: str
    corroborating: str = ""


REVIEWED = {
    "BHVN": Review(
        "0001935979", "G1110E107", "Biohaven Ltd.",
        "2026-09-30", "0001274173-26-000262", "10-Q", "0001935979-26-000092", "bhvn-20260930.htm"),
    "BVFL": Review(
        "0001302387", "05603E208", "BV Financial, Inc.",
        "2026-06-30", "0001109448-26-000241", "10-Q", "0001193125-26-459848", "bvfl-20260930.htm"),
    "C": Review(
        "0000831001", "172967424", "CITIGROUP INC",
        "2026-03-31", "0002100119-26-000307", "8-K", "0001104659-26-136290", "c-20261209x8k.htm"),
    "CATY": Review(
        "0000861842", "149150104", "CATHAY GENERAL BANCORP",
        "2026-03-31", "0002100119-26-000314", "10-Q", "0001437749-26-035607", "caty20260930_10q.htm",
        "0002100121-26-000213"),
    "CBFV": Review(
        "0001605301", "12479G101", "CB Financial Services, Inc.",
        "2026-06-30", "0002012383-26-002215", "10-Q", "0001605301-26-000045", "cbfv-20260930.htm"),
    "CBOE": Review(
        "0001374310", "12503M108", "Cboe Global Markets, Inc.",
        "2026-03-31", "0001109448-26-000168", "10-Q", "0001628280-26-068447", "cboe-20260930.htm"),
    "CBRL": Review(
        "0001067294", "22410J106", "CRACKER BARREL OLD COUNTRY STORE, INC",
        "2026-09-30", "0001104659-26-128327", "10-Q", "0001104659-26-133636", "cbrl-20261030x10q.htm",
        "0000052388-26-000473"),
    "CBU": Review(
        "0000723188", "203607106", "COMMUNITY FINANCIAL SYSTEM, INC.",
        "2026-06-30", "0000315066-26-001962", "10-Q", "0001104659-26-123882", "cbu-20260930x10q.htm"),
    "CCB": Review(
        "0001437958", "19046P209", "COASTAL FINANCIAL CORP",
        "2026-03-13", "0000102909-26-000927", "10-Q", "0001437958-26-000082", "ck1437958-20260930.htm"),
    "CCC": Review(
        "0001818201", "12510Q100", "CCC Intelligent Solutions Holdings Inc.",
        "2026-06-30", "0000080255-26-000576", "10-Q", "0001193125-26-437061", "ccc-20260930.htm"),
    "CCSI": Review(
        "0001866633", "20848V105", "Consensus Cloud Solutions, Inc.",
        "2026-03-31", "0001172661-26-001434", "10-Q", "0001866633-26-000023", "ccs-20260930.htm"),
}


def review_period(today):
    return 0 <= (today - calendar_day(QUARTER)).days <= 135


def _witnesses(conn, profiles, today):
    """Match the instrument, not an inferred symbol. Do not edit the ticker map."""
    candidates = defaultdict(dict)
    rejected = set()
    codes = {entry.cusip: ticker for ticker, entry in REVIEWED.items()}
    marks = ",".join("?" for _ in codes)
    for symbol, code, name, title, manager, acc, count, day in conn.execute(f"""
        SELECT upper(h.ticker), h.cusip, h.issuer, h.title_of_class, f.cik,
               h.accession, h.shares, f.filing_date
        FROM holdings h JOIN latest_filings l USING(accession)
        JOIN filings f USING(accession)
        WHERE (h.cusip IN ({marks}) OR h.ticker COLLATE NOCASE IN ({marks}))
          AND l.report_date=? AND h.put_call='' AND h.sh_prn_type='SH'""",
        (*codes, *REVIEWED, QUARTER),
    ):
        ticker = codes.get(code)
        if symbol in REVIEWED and ticker != symbol:
            rejected.add(symbol)
        if not ticker:
            continue
        label = " ".join(title.upper().split()) if isinstance(title, str) else ""
        if (symbol and symbol != ticker) or _INCOMPATIBLE.search(label) or _CLASS.fullmatch(label):
            rejected.add(ticker)
            continue
        # The profile builder excludes amendments, incomplete books and bad units.
        profile = profiles["managers"].get(manager)
        if (profile and profile[1][:2] == [acc, day] and QUARTER < day <= today.isoformat()
                and _COMMON.fullmatch(label) and isinstance(name, str)
                and issuer_key(name) == issuer_key(REVIEWED[ticker].name)
                and isinstance(count, (int, float)) and 0 < count < 2**53 and count == int(count)):
            candidates[ticker][manager] = count
    return {t: rows for t, rows in candidates.items() if t not in rejected and len(rows) >= 2}


def reviewed_books(conn, cache, profiles, today):
    """Intersect the same managers across every quarter from the 13G event."""
    if not profiles or profiles["quarters"][-1] != QUARTER or not review_period(today):
        return {}
    votes = _witnesses(conn, profiles, today)
    for day in reversed(periods(QUARTER)[-3:]):
        needed = {t for t in votes if REVIEWED[t].event <= day}
        if not needed:
            break
        managers = set().union(*(votes[t].keys() for t in needed))
        try:
            path = Path(cache) / DIRECTORY / "history" / (day + ".json")
            book = _historical(conn, path, day, managers, today)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OSError, sqlite3.Error):
            # A missing old book must not suppress a current-quarter review.
            book = {}
        for t in needed:
            item = REVIEWED[t]
            for cik, count in list(votes[t].items()):
                row = book.get(cik)
                position = row[4].get(item.cusip) if row else None
                if (not isinstance(position, list) or len(position) != 2
                        or not all(type(v) is int and 0 < v < 2**53 for v in position)
                        or (day == QUARTER and position[0] != count)
                        or (day in profiles["quarters"] and
                            row[:4] != profiles["managers"][cik][profiles["quarters"].index(day)])):
                    del votes[t][cik]
            if len(votes[t]) < 2 or split_between(item.cusip, item.event, QUARTER):
                del votes[t]
        del book
    return {t: {"quarter": QUARTER, "revision": profiles["key"], "managers": sorted(rows)[:2]}
            for t, rows in votes.items()}


def reviewed_issuer(symbol, cik, cusip, data, today, sec, cache, evidence):
    entry = REVIEWED[symbol]
    if (not evidence or not cache or not review_period(today) or (cik, cusip) != (entry.cik, entry.cusip)
            or data["name"] != entry.name or symbol not in data["tickers"]):
        return None
    recent = data["filings"]["recent"]
    fields = ("form", "accessionNumber", "filingDate", "primaryDocument")
    matches = 0
    for form, acc, filed, doc in zip(*(recent[k] for k in fields), strict=True):
        if calendar_day(filed) > today:
            continue
        if acc == entry.cover:
            if (form, doc) != (entry.form, entry.document) or filed < QUARTER:
                return None
            matches += 1
        if form == entry.form + "/A" and filed >= QUARTER:
            return None
    if matches != 1:
        return None
    accessions = (entry.schedule, entry.corroborating) if entry.corroborating else (entry.schedule,)
    proof = schedule_proof(recent, cik, Share(QUARTER, cusip, "common"), today, sec, cache,
                           reviewed_event=entry.event, reviewed_accessions=accessions)
    if not proof:
        return None
    return dict(**evidence, cover=entry.cover, schedule=proof, event=entry.event)


def current_binding(doc, profiles, today):
    """Do not carry evidence into another market revision or beyond its review period."""
    if not doc or not profiles or doc.get("status") not in {"available", "no_eligible_purchase"}:
        return False
    try:
        entry = REVIEWED.get(doc["symbol"])
        audit = doc["review"]
        proof = audit["binding"]
        schedule = proof["schedule"]
        managers = set(proof["managers"])
        return bool(entry and (doc["cik"], doc["cusip"]) == (entry.cik, entry.cusip)
                    and profiles["quarters"][-1] == proof["quarter"] == QUARTER
                    and review_period(today)
                    and proof["revision"] == profiles["key"] and proof["cover"] == entry.cover
                    and len(proof["managers"]) == len(managers) == 2 and managers <= profiles["managers"].keys()
                    and all(CIK.fullmatch(manager) and int(manager) for manager in managers)
                    and schedule["accession"] == entry.schedule and proof["event"] == entry.event
                    and schedule["label"] == "common" and schedule["quarter"] == QUARTER
                    and schedule.get("corroborating", {}).get("accession", "") == entry.corroborating
                    and ACCESSION.fullmatch(audit["class_witness"]))
    except (AttributeError, TypeError, KeyError, IndexError):
        return False
