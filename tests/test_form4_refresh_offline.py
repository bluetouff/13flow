from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os

import requests

from smartmoney.form4_insights import CACHE_DIR, Holding, automatic_note, read_evidence
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint
from smartmoney.form4_refresh import SEC_DATA, SEC_TICKERS, _issuer, _prune_xml, main, refresh
from smartmoney.form4_transactions import reviewed_purchases
from smartmoney.forms4 import Form4Client


CIK = "0000001234"
SYMBOL = "TEST"
CUSIP = "123456789"
TODAY = date(2026, 12, 28)
NOW = datetime(2026, 12, 28, 16, tzinfo=timezone.utc)


def filing(n, owner, day="2026-12-10", *, form="4", direct="D", plan="0",
           shares=25000, after=50000, notes="", security="Common Stock", balance=True):
    accession = f"{CIK}-26-{n:06d}"
    footnotes = f'<footnotes><footnote id="F1">{notes}</footnote></footnotes>' if notes else ""
    ref = '<footnoteId id="F1"/>' if notes else ""
    owned = f"<value>{after}</value>" if balance else ""
    xml = f"""<ownershipDocument>
        <documentType>{form}</documentType><aff10b5One>{plan}</aff10b5One>
        <issuer><issuerCik>{CIK}</issuerCik><issuerTradingSymbol>{SYMBOL}</issuerTradingSymbol></issuer>
        <reportingOwner><reportingOwnerId><rptOwnerCik>{owner}</rptOwnerCik>
          <rptOwnerName>Owner {owner}</rptOwnerName></reportingOwnerId>
          <reportingOwnerRelationship><isDirector>1</isDirector></reportingOwnerRelationship>
        </reportingOwner>
        <nonDerivativeTable><nonDerivativeTransaction>
          <securityTitle><value>{security}</value></securityTitle>
          <transactionDate><value>{day}</value></transactionDate>
          <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
          <transactionAmounts><transactionShares><value>{shares}</value></transactionShares>
            <transactionPricePerShare><value>4.00</value>{ref}</transactionPricePerShare>
            <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode>
          </transactionAmounts>
          <postTransactionAmounts><sharesOwnedFollowingTransaction>{owned}</sharesOwnedFollowingTransaction></postTransactionAmounts>
          <ownershipNature><directOrIndirectOwnership><value>{direct}</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction></nonDerivativeTable>{footnotes}
    </ownershipDocument>"""
    return (accession, day, form, "xslF345X06/ownership.xml"), xml


def purchases(rows):
    return reviewed_purchases(rows, cik=CIK, symbol=SYMBOL, security_class="common", as_of=TODAY)


def test_identical_direct_orders_by_different_owners_remain_distinct():
    a, b = filing(1, 2001), filing(2, 2002)
    assert [r.owner for r in purchases([a, b, a])] == ["0000002001", "0000002002"]
    assert len(purchases([a, filing(3, 2001)])) == 0
    assert not purchases([a, filing(4, 2002, direct="I")])
    assert not purchases([a, filing(5, 2002, notes="Joint account")])


def test_amendment_quarantines_only_its_owner_and_excludes_plans_and_wrong_classes():
    docs = [filing(1, 2001), filing(2, 2002, day="2026-12-11"),
            filing(3, 2001, day="2026-12-13", form="4/A"),
            filing(4, 2003, plan="1"), filing(5, 2004, plan=""),
            filing(6, 2005, security="Class A Common Stock"),
            filing(7, 2006, notes="Under the stock purchase plan"),
            filing(8, 2007, balance=False), filing(9, 2008, security="Preferred stock"),
            filing(10, 2009, notes="Price is in Canadian dollars", day="2026-12-14")]
    assert [r.owner for r in purchases(docs)] == ["0000002002"]


def test_automatic_reports_three_signals_sharing_one_trade_table():
    reports = purchases([filing(i, n, day) for i, (n, day) in enumerate((
        (2001, "2026-12-10"), (2001, "2026-12-11"), (2001, "2026-12-12"),
        (2002, "2026-12-11"), (2003, "2026-12-12"),
    ), 1)])
    prior = Holding(4, "2026-08-11", f"{CIK}-26-000025")
    current = Holding(1, "2026-12-20", f"{CIK}-26-000027")
    stock = {"ticker": SYMBOL, "holders": [{"cusip": CUSIP}], "latest_13f_quarter": "2026-09-30",
             "_form4_basis": [({"move": "TRIM", "cik": CIK, "label": "Manager",
                                "previous_quarter": "2026-06-30"}, prior, current, CUSIP)]}
    evidence = {"symbol": SYMBOL, "cik": CIK, "cusip": CUSIP, "as_of": TODAY.isoformat(),
                "status": "available", "reports": reports}
    note = automatic_note(stock, evidence)
    assert [s["kind"] for s in note["blocks"]] == ["cluster", "repeat", "divergent"]
    assert len(note["trades"]) == 5 and note["position_count"] == 1
    cluster, repeat, divergent = note["blocks"]
    assert cluster["amount"] == Decimal(500000) and repeat["amount"] == Decimal(300000)
    assert divergent["threshold"] == "2026-12-20"
    assert [b["kind"] for b in automatic_note({**stock, "_form4_basis": []}, evidence)["blocks"]] == [
        "cluster", "repeat"]
    assert automatic_note(stock, {**evidence, "cusip": "987654321"}) is None


def _submissions(symbol, cik, docs=()):
    return {"cik": int(cik), "name": symbol, "tickers": [symbol], "filings": {
        "recent": {k: [r[0][i] for r in docs] for i, k in enumerate(
                   ("accessionNumber", "filingDate", "form", "primaryDocument"))}, "files": []}}


def test_uncertain_listing_and_shard_are_not_used():
    data = _submissions(SYMBOL, CIK)
    data["tickers"].append("TESTB")
    assert _issuer(lambda *a, **k: data, SYMBOL, CIK, CUSIP, {SYMBOL}, "", TODAY) == ("identity_review", ())
    assert _issuer(lambda *a, **k: data, SYMBOL, CIK, CUSIP, {SYMBOL}, "a", TODAY) == ("a", ())
    data["tickers"] = [SYMBOL]
    assert _issuer(lambda *a, **k: data, SYMBOL, CIK, CUSIP, {"OTHER CO"}, "", TODAY) == ("identity_review", ())


def test_xml_expiration_is_confined_to_old_regular_cache_entries(tmp_path):
    expired = tmp_path / f"{CIK}-{CIK}-26-000001.json"
    recent = tmp_path / f"{CIK}-{CIK}-26-000002.json"
    unrelated = tmp_path / "notes.json"
    symlink = tmp_path / f"{CIK}-{CIK}-26-000003.json"
    for path in (expired, recent, unrelated):
        path.write_text("{}")
    symlink.symlink_to(unrelated)
    old = (NOW - timedelta(days=121)).timestamp()
    os.utime(expired, (old, old))
    os.utime(unrelated, (old, old))
    os.utime(symlink, (old, old), follow_symlinks=False)
    os.utime(recent, (NOW.timestamp(), NOW.timestamp()))
    assert _prune_xml(tmp_path, NOW) == 1
    assert not expired.exists() and recent.exists() and unrelated.exists() and symlink.is_symlink()


def test_scheduled_slice_yields_to_market_ingestion_before_opening_database(tmp_path, monkeypatch, capsys):
    directory = tmp_path / CACHE_DIR
    directory.mkdir()
    monkeypatch.setenv("SEC_UA", "Test contact@example.org")
    with ConfluenceCheckpoint(directory).locked():
        assert main(["--db", str(tmp_path / "not-present.db")]) == 0
    assert json.loads(capsys.readouterr().out) == {"ingest_busy": 1}
    assert not list(directory.iterdir())


def test_refresh_rotates_past_invalid_issuer_checkpoints_and_respects_sec_pause(tmp_path):
    cache = tmp_path / CACHE_DIR
    cache.mkdir()
    shared = Form4Client(user_agent="Test contact@example.org", cache_dir=tmp_path / "shared")
    own = Form4Client(user_agent="Test contact@example.org", cache_dir=tmp_path / "own")
    entries = [filing(1, 2001), filing(2, 2002, "2026-12-11"), filing(3, 2003, "2026-12-12")]
    calls = []
    def sec(url, *, limit, raw=False):
        calls.append(url)
        if url == SEC_TICKERS:
            return {str(i): {"ticker": t, "cik_str": k} for i, (t, k) in enumerate(
                    (("BAD", 1), (SYMBOL, int(CIK))))}
        if url == f"{SEC_DATA}/submissions/CIK0000000001.json":
            raise ValueError("Malformed issuer")
        if not raw:
            return _submissions(SYMBOL, CIK, entries)
        return next(xml for meta, xml in entries if meta[0].replace("-", "") in url)
    scope = {"BAD": {(CUSIP, "BAD", "")}, SYMBOL: {(CUSIP, SYMBOL, "")}}
    stats = refresh(cache, scope, now=NOW, sec=sec, shared=shared, own=own, limit=2)
    assert stats["failed"] == stats["available"] == 1
    assert len(list((tmp_path / "own").glob("*.json"))) == 3
    assert not list((tmp_path / "shared").iterdir())
    assert len(read_evidence(tmp_path, SYMBOL, TODAY)["reports"]) == 3
    assert read_evidence(tmp_path, SYMBOL, TODAY + timedelta(days=6)) is None
    calls.clear()
    refresh(cache, scope, now=NOW + timedelta(minutes=30), sec=sec, shared=shared, own=own, limit=2)
    assert not calls
    def paused(*args, **kwargs):
        r = requests.Response()
        r.status_code = 429
        r.headers["Retry-After"] = "7200"
        raise requests.HTTPError(response=r)
    stats = refresh(cache, scope, now=NOW + timedelta(hours=12), sec=paused, shared=shared, own=own, limit=2)
    assert stats["provider_paused"] == 1
    queue = json.loads((cache / "_queue.json").read_text())
    assert queue["pause_until"] == (NOW + timedelta(hours=14)).isoformat()
    assert refresh(cache, scope, now=NOW + timedelta(hours=13), sec=sec, shared=shared, own=own, limit=2)[
        "provider_paused"] == 1
    assert not calls


def test_post_filing_trade_quarantines_all_named_accounts_only():
    good = filing(1, 2001)
    meta, xml = filing(2, 2001, "2026-12-24")
    early = (meta[0], "2026-11-25", *meta[2:])
    # Two reporting owners mirror acquisitions in separate filings.
    extra = "<reportingOwner><rptOwnerCik>2002</rptOwnerCik></reportingOwner>"
    xml = xml.replace("<nonDerivativeTable>", extra + "<nonDerivativeTable>")
    for sequence in ([good, (early, xml)], [(early, xml), good]):
        audit = {}
        result = reviewed_purchases([*sequence, filing(3, 2002), filing(4, 2003)], cik=CIK,
                                    symbol=SYMBOL, security_class="common", as_of=TODAY, audit=audit)
        assert [r.owner for r in result] == ["0000002003"]
        assert audit == {"trade_after_filing": [meta[0]]}


def test_sysco_successor_is_separate_from_predecessor_and_requires_dated_evidence(tmp_path):
    from smartmoney.form4_identity import SYSCO_CIK, SYSCO_CUSIP
    client = Form4Client(user_agent="Test contact@example.org", cache_dir=tmp_path / "xml")
    docs = {}
    for i, day in enumerate(("2026-12-15", "2026-12-16", "2026-12-17"), 1):
        meta, xml = filing(i, 2001, day)
        docs[meta] = xml.replace(CIK, SYSCO_CIK).replace(SYMBOL, "SYY")
    proof = [(("0001104659-26-137625", "2026-12-16", "8-K12B", "cover.htm"), ""),
             (("0001140361-26-048879", "2026-12-18", "SCHEDULE 13D", "primary_doc.xml"), "")]
    data = _submissions("SYY", SYSCO_CIK, [*docs.items(), *proof])
    data.update(name="Sysco Holdings Corp", tickers=[])

    def sec(url, *, limit, raw=False):
        if url == SEC_TICKERS:
            return {"0": {"ticker": "SYY", "cik_str": int(SYSCO_CIK)}}
        if not raw:
            assert url.endswith("CIK0002134688.json")
            return data
        assert "/data/2134688/" in url
        return next(v for k, v in docs.items() if k[0].replace("-", "") in url)

    folder = tmp_path / CACHE_DIR
    folder.mkdir()
    stats = refresh(folder, {"SYY": {("871829107", "SYSCO", "")}}, now=NOW,
                    sec=sec, shared=client, own=client, limit=1)
    assert stats["available"] == 1
    record = read_evidence(tmp_path, "SYY", TODAY)
    assert record["cik"] == SYSCO_CIK and record["cusip"] == SYSCO_CUSIP
    assert [p.day for r in record["reports"] for p in r.purchases] == ["2026-12-17"]
    assert automatic_note({"ticker": "SYY", "holders": [{"cusip": "871829107"}]}, record) is None

    def resolve(cusip="871829107", day=TODAY):
        return _issuer(sec, "SYY", SYSCO_CIK, cusip, {"SYSCO"}, "", day, audit={})[0]
    assert resolve("123456789") == "identity_review"
    assert resolve(day=date(2026, 12, 17)) == "identity_review"
    data["tickers"] = ["OTHER"]
    assert resolve() == "identity_review"
    data["tickers"] = ["SYY"]
    data["filings"]["recent"]["accessionNumber"][-1] = "0001140361-26-048880"
    assert resolve() == "identity_review"
