"""Synthetic issuer identities and contradictory SEC evidence, offline only."""
from datetime import date, datetime, timezone
import json
import sqlite3

import pytest

from smartmoney.form4_identity import Share, _schedule_matches, schedule_proof, share_support
from smartmoney.form4_refresh import SEC_TICKERS, refresh
from smartmoney.forms4 import Form4Client

CIK = "0000001234"
CUSIP = "123456789"
ACC = "0000009876-26-000005"
SHARE = Share("2026-09-30", CUSIP, "common")
TODAY = date(2026, 12, 29)


def schedule(kind="G", title="Common Stock", amendment=False):
    key, event, suffix = (("issuerCik", "eventDateRequiresFilingThisStatement", "g") if kind == "G"
                          else ("issuerCIK", "dateOfEvent", "D"))
    form = "SCHEDULE 13" + kind + ("/A" if amendment else "")
    return f"""<edgarSubmission xmlns="http://www.sec.gov/edgar/schedule13{suffix}">
        <headerData><submissionType>{form}</submissionType>
        <filerInfo><filer><filerCredentials><cik>0000009876</cik></filerCredentials></filer>
        <liveTestFlag>LIVE</liveTestFlag></filerInfo></headerData>
        <formData><coverPageHeader>
        <securitiesClassTitle>{title}</securitiesClassTitle><{event}>09/30/2026</{event}>
        <issuerInfo><{key}>{CIK}</{key}>
        <issuerCusips><issuerCusipNumber>{CUSIP}</issuerCusipNumber></issuerCusips></issuerInfo>
        </coverPageHeader></formData></edgarSubmission>"""


def test_schedule_requires_exact_issuer_cusip_class_date_and_live_document():
    for kind in ("G", "D"):
        for amended in (True, False):
            form = "SCHEDULE 13" + kind + ("/A" if amended else "")
            xml = schedule(kind, "Class A Common Stock, $0.01 par value", amended)
            share = SHARE._replace(label="a")
            assert _schedule_matches(xml, form, CIK, share, "2026-11-05")
            assert not _schedule_matches(xml, form, "0000009876", share, "2026-11-05")
            assert not _schedule_matches(xml, form, CIK, SHARE, "2026-11-05")
            for old, new in (("09/30/2026", "06/30/2026"), ("09/30/2026", "11/06/2026"),
                             ("09/30/2026", "09/31/2026"), (CUSIP, "123456780"), ("LIVE", "TEST"),
                             ("Class A", "Class B"), ("Common", "Preferred"),
                             ("Common Stock", "ADR"), ("Common Stock", "Warrant"),
                             ("</issuerCusips>", "<issuerCusipNumber>123456780</issuerCusipNumber></issuerCusips>")):
                assert not _schedule_matches(xml.replace(old, new), form, CIK, share, "2026-11-05")


def test_schedule_does_not_fall_back_to_older_or_follow_untrusted_paths(tmp_path):
    cache = Form4Client(user_agent="Test contact@example.org", cache_dir=tmp_path)
    recent = {"form": ["SCHEDULE 13G"] * 2, "filingDate": ["2026-11-09", "2026-11-10"],
              "accessionNumber": [ACC, "0000009876-26-000006"],
              "primaryDocument": ["primary_doc.xml", "../../untrusted.xml"]}
    calls = []

    def sec(url, **kwargs):
        calls.append(url)
        return schedule(title="Preferred Stock")
    assert not schedule_proof(recent, CIK, SHARE, TODAY, sec, cache)
    assert not calls
    recent["primaryDocument"][1] = "xslSCHEDULE_13G_X02/primary_doc.xml"
    assert not schedule_proof(recent, CIK, SHARE, TODAY, sec, cache)
    assert calls == ["https://www.sec.gov/Archives/edgar/data/1234/000000987626000006/primary_doc.xml"]
    assert not list(tmp_path.iterdir())


def test_independent_recent_managers_and_conflicting_instruments():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE filings (cik, report_date, accession, form, filing_date, source_issue);
        CREATE VIEW latest_filings AS SELECT cik,report_date,accession FROM filings;
        CREATE TABLE holdings (accession, ticker, cusip, title_of_class, ticker_confidence, shares,
                               sh_prn_type, put_call);
        CREATE TABLE filing_revisions (accession, status);
        CREATE TABLE filing_components (accession);
    """)
    for acc in ("one", "two"):
        db.execute("INSERT INTO filings VALUES (?, '2026-09-30', ?, '13F-HR','2026-11-10', NULL)", (acc, acc))
        db.execute("INSERT INTO holdings VALUES (?, 'TEST', ?, 'COM', .95, 10, 'SH', '')", (acc, CUSIP))
    assert share_support(db, TODAY, {"one", "two"}) == {"TEST": SHARE}
    assert not share_support(db, TODAY, {"one"})
    assert not share_support(db, date(2026, 10, 30), {"one", "two"})
    assert not share_support(db, date(2027, 4, 1), {"one", "two"})
    db.commit()
    for change in ("UPDATE filings SET cik='one'", "UPDATE filings SET source_issue='bad'",
                   "INSERT INTO filing_revisions VALUES ('one','partial')",
                   "INSERT INTO filing_components VALUES ('two')", "UPDATE holdings SET shares=0",
                   "UPDATE holdings SET ticker_confidence=.90", "UPDATE holdings SET put_call='PUT'",
                   "UPDATE holdings SET title_of_class='SPONSORED ADR'",
                   "INSERT INTO holdings VALUES ('one','TEST','123456789','SER C GROUP',1,1,'SH','')",
                   "UPDATE holdings SET title_of_class='CL A' WHERE accession='two'",
                   "INSERT INTO holdings VALUES ('one','TEST', '987654321','COM',1,1,'SH','')",
                   "INSERT INTO holdings VALUES ('one','OTHER','123456789','COM',1,1,'SH','')",
                   "INSERT INTO holdings VALUES ('one','TEST','123456789','PFD',1,1,'SH','')"):
        db.execute(change)
        assert not share_support(db, TODAY, {"one", "two"}), change
        db.rollback()
    db.execute("UPDATE holdings SET title_of_class='COM CL A'")
    assert share_support(db, TODAY, {"one", "two"})["TEST"].label == "a"


@pytest.mark.parametrize("tickers,witness,expected", [
    (["TEST"], "", "no_eligible_purchase"),
    (["TEST", "TESTW"], "", "identity_review"),
    (["TEST", "TESTW"], "Preferred Stock", "identity_review"),
    (["TEST", "TESTW"], "Common Stock", "no_eligible_purchase"),
    (["TEST", "TESTW"], "Class A Common Stock", "identity_review"),
    (["TESTW"], "Common Stock", "identity_review"),
])
def test_refresh_requires_table_i_for_multiple_listings(tmp_path, tickers, witness, expected):
    folder = tmp_path / "private"
    folder.mkdir()
    cache = Form4Client(user_agent="Test contact@example.org", cache_dir=folder / "xml")
    calls = []

    def sec(url, *, limit, raw=False):
        calls.append(url)
        if url == SEC_TICKERS:
            return {"0": {"ticker": "TEST", "cik_str": int(CIK)}}
        if not raw:
            return {"cik": int(CIK), "name": "Unmatched", "tickers": tickers,
                    "filings": {"files": [], "recent": {
                        "form": ["SCHEDULE 13G", "4"], "accessionNumber": [ACC, "0000009876-26-000004"],
                        "filingDate": ["2026-11-07", "2026-11-05"],
                        "primaryDocument": ["primary_doc.xml", "ownership.xml"]}}}
        if url.endswith("/primary_doc.xml"):
            return schedule()
        return f"""<ownershipDocument><documentType>4</documentType>
            <issuer><issuerCik>{CIK}</issuerCik><issuerTradingSymbol>TEST</issuerTradingSymbol></issuer>
            <reportingOwner><rptOwnerCik>2001</rptOwnerCik></reportingOwner>
            <nonDerivativeTable><nonDerivativeHolding><securityTitle><value>{witness}</value></securityTitle>
            </nonDerivativeHolding></nonDerivativeTable></ownershipDocument>"""

    for day in (26, 29):
        result = refresh(folder, {"TEST": {(CUSIP, "NAME", "")}}, limit=1, sec=sec, own=cache, shared=cache,
                         now=datetime(2026, 12, day, 16, tzinfo=timezone.utc), support={"TEST": SHARE})
        assert result[expected] == 1
    if expected != "identity_review":
        review = json.loads((folder / "TEST.json").read_text())["review"]
        assert review["schedule"]["accession"] == ACC
        assert len([u for u in calls if u.endswith("primary_doc.xml")]) == 1


def test_two_symbols_sharing_cik_and_class_cannot_borrow_the_same_proof(tmp_path):
    cache = Form4Client(user_agent="Test contact@example.org", cache_dir=tmp_path / "xml")
    symbols = {"FIRST": SHARE, "SECOND": SHARE._replace(cusip="987654321")}

    def sec(url, *, limit, raw=False):
        if url == SEC_TICKERS:
            return {k: {"ticker": k, "cik_str": int(CIK)} for k in symbols}
        assert not raw
        return {"cik": int(CIK), "name": "Unmatched", "tickers": list(symbols),
                "filings": {"files": [], "recent": {
                    "form": ["SCHEDULE 13G"], "accessionNumber": [ACC],
                    "filingDate": ["2026-11-07"], "primaryDocument": ["primary_doc.xml"]}}}

    scope = {s: {(share.cusip, "NAME", "a")} for s, share in symbols.items()}
    support = {s: share._replace(label="a") for s, share in symbols.items()}
    counts = refresh(tmp_path, scope, limit=2, sec=sec, own=cache, shared=cache,
                     now=datetime(2026, 12, 29, 16, tzinfo=timezone.utc), support=support)
    assert counts["identity_review"] == 2 and not counts["failed"]
