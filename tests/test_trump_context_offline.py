"""Offline-only combined cockpit. No financial or filing providers are contacted."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from zipfile import ZipFile

import pytest
import requests

from smartmoney import trump_context as ctx, trump_context_refresh as worker
from smartmoney import trump_evidence as evidence, trump_evidence_refresh as job
from smartmoney import trump_obligations as obligations
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint
from tests.test_trump_anomaly_offline import prepared, TARGET
from tests.test_trump_evidence_offline import _snapshot
from tests.test_watch_panel_offline import client, page

PERIODS = ["2026-06-30", "2026-03-31"]
TODAY = "2026-07-20"
CIK = "0000000001"
ACC = "0000000002-26-000001"
FILING = "0000000001-26-000002"


def record():
    return {"cik": CIK, "name": "Test Issuer",
            "contracts": {"through": TODAY, "as_of": TODAY, "excluded_recipients": 0, "roots": ["QK5Z0ZKGXG77"],
                          "events": [{"date": date, "amount_usd": amount, "id": f"CONT_AWD_{i}", "number": str(i),
                                      "recipient": "Test Issuer", "agency": "Test", "uei": "QK5Z0ZKGXG77"}
                                     for i, (date, amount) in enumerate([
                                         ("2025-06-30", "50.00"), ("2026-06-17", "101.01"), ("2026-06-17", "-1.01")])]},
            "purchases": {"through": TODAY, "as_of": TODAY, "review": [], "events": [
                {"accession": ACC, "line": 0, "date": "2026-06-10", "filed": "2026-06-11", "owner_cik": "0000000002",
                 "owner": "Test Officer", "title": "CFO", "security": "Common Stock", "shares": "1.25", "ownership": "D",
                 "price_verified": False, "unit_price_usd": None}]}}


def refs(flag=False):
    return {"revenue": {"usd": "20000", "start": "2025-01-01", "end": "2025-12-31", "filed": "2026-02-20",
                        "massive_filed": "2026-02-20", "tag": "Revenues", "accession": FILING, "verified": TODAY},
            "plans": {ACC: ["2026-06-11", flag]} if flag is not None else {}}


def initial(r):
    return {e["id"]: [[e["date"], "0", e["amount_usd"]]] for e in (r["contracts"] or {}).get("events", [])}


def cross(r, ref, today=TODAY):
    return ctx.combine({"score": 80}, ctx.components(r, PERIODS, today, ref, initial(r)))


@pytest.mark.parametrize("ledger", [False, True])
def test_same_quarter_signed_amounts_and_plan_bounds(ledger):
    r = record()
    if ledger:
        r["contracts"].update(ledger={"monthly": {"2025-06": "50.00", "2026-06": "100.00", "2026-03": "9000"},
                                      "days": {"2025-06-30": 1, "2026-06-17": 2, "2026-03-01": 1}}, events=[])
    x = cross(r, refs())
    if ledger:
        assert x["quarter_usd"] is x["previous_usd"] is x["weight"] is x["season"] is None
        assert x["history"]["revised_usd"] == "100.00" and x["previous_history"]["revised_usd"] == "50.00"
        assert x["score"] is None and (x["min"], x["max"]) == (66, 86)
        return
    assert (x["quarter_usd"], x["previous_usd"], x["previous_end"]) == ("100.00", "50.00", "2025-06-30")
    assert (x["base"], x["season"], x["weight"], x["revenue_bp"]) == (56, 5, 5, "50.0000")
    assert x["score"] == x["min"] == x["max"] == 76 and x["window"]["count"] == 2
    assert cross(r, refs(True))["score"] == 66
    x = cross(r, refs(None))
    assert x["timing"] is x["score"] is None and (x["min"], x["max"]) == (66, 76)
    assert x["filings"]["unknown"] == 1
    x = cross(r, {})
    assert x["max"] == 81 and x["min"] == 61 and x["weight"] is None
    r["purchases"]["events"] *= 2
    assert cross(r, refs())["filings"]["unchecked"] == 1
    r["purchases"]["events"][0]["security"] = "6% Preferred"
    assert cross(r, refs())["score"] == 66


def test_seasonality_and_missing_coverage_are_not_zeroes():
    r = record()
    r["contracts"]["events"][0]["amount_usd"] = "120.00"
    assert cross(r, refs())["season"] == 0
    r["contracts"]["events"][0]["amount_usd"] = "-5"
    assert cross(r, refs())["season"] == 10
    r["contracts"]["events"][1]["amount_usd"] = "0.01"
    x = cross(r, refs())
    assert x["quarter_usd"] == "-1.00" and x["season"] == x["weight"] == 0
    r = record()
    r["contracts"]["exhibit"] = {"entities": [{"since": "2025-04-02"}]}
    x = cross(r, refs())
    assert x["previous_usd"] is x["season"] is None and x["max"] - x["min"] == 10
    r["contracts"]["exhibit"]["entities"][0]["since"] = "2026-04-02"
    assert cross(r, refs()) is None
    r = record()
    assert cross(r, refs(), "2026-07-28") is None
    r["contracts"]["excluded_recipients"] = 1
    assert cross(r, refs()) is None
    r = record()
    r["purchases"]["review"] = [{}]
    assert cross(r, refs())["timing"] is None
    r["purchases"]["review"] = []
    r["purchases"]["through"] = "2026-07-06"
    assert cross(r, refs(), "2026-07-07")["timing"] is None
    r["contracts"]["through"] = "2026-06-29"
    assert cross(r, refs()) is None


@pytest.mark.parametrize("buy", ["2026-06-17", "2026-06-09", "2026-07-01"])
def test_same_day_more_than_seven_days_and_later_quarter_do_not_score(buy):
    r = record()
    r["purchases"]["events"][0]["date"] = buy
    if buy == "2026-07-01":
        r["contracts"]["events"][1]["date"] = "2026-07-02"
    assert cross(r, refs())["timing"] == 0


def archive(work, flag):
    with ZipFile(work / "2026q2_form345.zip", "w") as data:
        data.writestr("SUBMISSION.tsv", "ISSUERCIK\tACCESSION_NUMBER\tDOCUMENT_TYPE\tFILING_DATE\tAFF10B5ONE\n"
                      f"1\t{ACC}\t4\t11-JUN-2026\t{flag}\n")


def test_local_plan_evidence_matches_filing_and_owner_and_fails_closed(tmp_path, monkeypatch):
    docs = {"X00": record()}
    work = tmp_path / "trump-evidence"
    work.mkdir()
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("No network"))
    xml = """<ownershipDocument><documentType>4</documentType><aff10b5One>1</aff10b5One>
    <issuer><issuerCik>1</issuerCik></issuer>
    <reportingOwner><rptOwnerCik>2</rptOwnerCik><rptOwnerName>Test Officer</rptOwnerName><isOfficer>1</isOfficer></reportingOwner>
    <nonDerivativeTable><nonDerivativeTransaction>
    <securityTitle><value>Common Stock</value></securityTitle><transactionDate><value>2026-06-10</value></transactionDate>
    <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
    <transactionAmounts><transactionShares><value>1.25</value></transactionShares>
    <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
    <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
    </nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""
    path = work / f"{CIK}-{ACC}.json"
    path.write_text(json.dumps({"xml": xml}))
    assert worker.plans(work, docs)[CIK][ACC] == ["2026-06-11", True]
    path.write_text(json.dumps({"xml": xml.replace("1.25", "5.5")}))
    assert not worker.plans(work, docs)
    path.write_text(json.dumps({"xml": xml}))
    archive(work, "0")
    assert not worker.plans(work, docs)
    path.unlink()
    assert worker.plans(work, docs)[CIK][ACC] == ["2026-06-11", False]
    archive(work, "")
    assert not worker.plans(work, docs)
    monkeypatch.setenv("SEC_UA", "Test officer@offline.test")
    shared = job.Form4Client(user_agent="Test officer@offline.test", cache_dir=tmp_path / "form4-filings")
    shared._write_filing_cache(shared._filing_cache_path(CIK, ACC), xml)
    assert worker.plans(work, docs)[CIK][ACC] == ["2026-06-11", True]


def providers():
    income = {"cik": CIK, "timeframe": "annual", "period_end": "2025-12-31",
              "filing_date": "2026-02-20", "revenue": 20000}
    fact = {"start": "2025-01-01", "end": "2025-12-31", "filed": "2026-02-20", "accn": FILING,
            "form": "10-K", "fp": "FY", "val": 20000}
    return income, {"cik": 1, "facts": {"us-gaap": {"Revenues": {"units": {"USD": [fact]}}}}}


def test_only_matching_dated_massive_and_sec_annual_dollars():
    income, facts = providers()
    def run():
        return worker.annual(CIK, PERIODS[1], lambda *args: {"results": [income]},
                             lambda *args, **kw: json.dumps(facts), TODAY)
    assert run() == refs()["revenue"]
    for field, invalid in [("timeframe", "quarterly"), ("cik", "0000000003"), ("filing_date", "2026-04-01"),
                           ("revenue", 20001), ("revenue", 0), ("revenue", True), ("revenue", 20000.1)]:
        income, facts = providers()
        income[field] = invalid
        assert run() is None
    for field, invalid in [("form", "10-Q"), ("start", "2025-10-01"), ("filed", "2026-04-01"), ("val", 30000)]:
        income, facts = providers()
        facts["facts"]["us-gaap"]["Revenues"]["units"]["USD"][0][field] = invalid
        assert run() is None
    income, facts = providers()
    units = facts["facts"]["us-gaap"]["Revenues"]["units"]
    units["EUR"] = units.pop("USD")
    assert run() is None


def submissions():
    return {"cik": CIK, "filings": {"recent": {
        "form": ["10-K"], "filingDate": ["2026-02-20"], "reportDate": ["2025-12-31"],
        "accessionNumber": [FILING]}}}


def test_sec_annual_requires_matching_latest_filing_and_unambiguous_amount():
    index = submissions()
    _, facts = providers()
    recent = index["filings"]["recent"]
    gaap = facts["facts"]["us-gaap"]
    fact = gaap["Revenues"]["units"]["USD"][0]

    def run():
        def sec(url, *, limit):
            return json.dumps({f"https://data.sec.gov/submissions/CIK{CIK}.json": index,
                               f"https://data.sec.gov/api/xbrl/companyfacts/CIK{CIK}.json": facts}[url])
        return worker.annual(CIK, PERIODS[1], None, sec, TODAY)

    expected = refs()["revenue"]
    del expected["massive_filed"]
    expected.update(source="sec", form="10-K")
    assert run() == expected
    for data, key, invalid in ((index, "cik", 2), (facts, "cik", 2), (recent, "form", ["10-Q"]),
                               (recent, "reportDate", []), (recent, "filingDate", ["2026-02-21"]),
                               (recent, "accessionNumber", [ACC]), (fact, "fp", "Q4"),
                               (fact, "form", "10-K/A"), (fact, "start", "2025-08-01"),
                               (fact, "val", 0), (fact, "val", -10), (fact, "val", 2**53),
                               (fact, "val", 1.5), (fact, "val", True)):
        original, data[key] = data[key], invalid
        assert run() is None
        data[key] = original
    gaap["SalesRevenueNet"] = {"units": {"USD": [{**fact, "val": 30000}]}}
    assert run() is None
    del gaap["SalesRevenueNet"]
    # Customer contracts are a component, while conflicting consolidated totals block publication.
    gaap["RevenueFromContractWithCustomerExcludingAssessedTax"] = {"units": {"USD": [{**fact, "val": 17000}]}}
    assert run() == expected
    gaap["Revenues"]["units"]["USD"].append({**fact, "val": 19000})
    assert run() is None
    gaap["Revenues"]["units"]["USD"].pop()
    del gaap["RevenueFromContractWithCustomerExcludingAssessedTax"]
    # A later amendment cannot influence the earlier cutoff. Once in scope,
    # its own annual facts must be available, with the matching accession.
    for key, value in zip(("form", "reportDate", "filingDate", "accessionNumber"),
                          ("10-K/A", "2025-12-31", "2026-04-01", ACC)):
        recent[key].append(value)
    assert run() == expected
    recent["filingDate"][-1] = "2026-03-01"
    assert run() is None
    fact.update(form="10-K/A", accn=ACC, filed="2026-03-01")
    assert run() == {**expected, "form": "10-K/A", "accession": ACC, "filed": "2026-03-01"}
    recent["filingDate"][0] = "2026-03-01"
    assert run() is None


def test_missing_filing_uses_only_the_matching_consolidated_xbrl_instance():
    base = f"https://www.sec.gov/Archives/edgar/data/1/{FILING.replace('-', '')}/"
    index = (b"<tr><td>EXTRACTED XBRL INSTANCE DOCUMENT</td><td>annual.xml</td>"
             b"<td>XML</td><td>1234</td></tr>")
    amount = f'<g:{ctx.TAX_INCLUSIVE} contextRef="year" unitRef="usd">20000</g:{ctx.TAX_INCLUSIVE}>'
    xml = f"""<xbrl xmlns="http://www.xbrl.org/2003/instance" xmlns:g="http://fasb.org/us-gaap/2025"
        xmlns:d="http://xbrl.sec.gov/dei/2025" xmlns:iso4217="http://www.xbrl.org/2003/iso4217">
      <context id="year"><entity><identifier scheme="http://www.sec.gov/CIK">{CIK}</identifier></entity>
      <period><startDate>2025-01-01</startDate><endDate>2025-12-31</endDate></period></context>
      <unit id="usd"><measure>iso4217:USD</measure></unit>
      <d:EntityCentralIndexKey contextRef="year">{CIK}</d:EntityCentralIndexKey>
      <d:DocumentType contextRef="year">10-K</d:DocumentType>
      <d:DocumentPeriodEndDate contextRef="year">2025-12-31</d:DocumentPeriodEndDate>
      <d:DocumentFiscalPeriodFocus contextRef="year">FY</d:DocumentFiscalPeriodFocus>
      {amount}{amount}</xbrl>"""
    def run(document, listing=index):
        def sec(url, *, limit):
            return {f"https://data.sec.gov/submissions/CIK{CIK}.json": json.dumps(submissions()),
                    f"https://data.sec.gov/api/xbrl/companyfacts/CIK{CIK}.json": json.dumps(
                        {"cik": 1, "facts": {"us-gaap": {"Revenues": {"units": {"USD": []}}}}}),
                    base + FILING + "-index.htm": listing, base + "annual.xml": document.encode()}[url]
        return worker.annual(CIK, PERIODS[1], None, sec, TODAY)

    r = run(xml)
    assert (r["source"], r["tag"], r["usd"], r["accession"]) == ("sec-xbrl", ctx.TAX_INCLUSIVE, "20000", FILING)
    panel = {"periods": PERIODS, "input_sha256": "0" * 64}
    ctx.validate(evidence.seal({**panel, "as_of": TODAY, "issuers": {CIK: {"plans": {}, "revenue": r}}}), panel, TODAY)
    assert run(xml, index.replace(b"annual.xml", b"../annual.xml")) is None
    assert run(xml, index + index.replace(b"annual.xml", b"other.xml")) is None
    for before, after in (("USD", "EUR"), ("iso4217=", "fake="), (CIK, "0000000002"),
                          ("10-K", "10-Q"), ("</entity>", "<segment/></entity>"),
                          ("2025-01-01", "2025-07-01"), ("2025-12-31", "2026-01-31"),
                          ("20000", "20001"), ("20000", "1.25"), ("us-gaap/2025", "other/2025")):
        assert run(xml.replace(before, after, 1)) is None
    with pytest.raises(ValueError):
        run("<!DOCTYPE xbrl>" + xml)


def install(tmp_path, db):
    today = datetime.now(timezone.utc).date().isoformat()
    raw = _snapshot(db, today)
    r = record()
    for part in ("contracts", "purchases"):
        r[part].update(through=today, as_of=today)
    raw["issuers"] = {"X00": r}
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(raw)))
    history = {**raw, "as_of": today, "issuers": {"X00": {"source": obligations.source_key(r), "awards": initial(r)}}}
    (tmp_path / obligations.FILE).write_text(json.dumps(evidence.seal(history)))
    work = tmp_path / "trump-evidence"
    work.mkdir(exist_ok=True)
    archive(work, "false")
    return raw


def test_sec_only_no_massive_even_with_key_and_no_filing_downloads(tmp_path, monkeypatch):
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: TODAY + "T12:00:00+00:00")
    db = prepared(tmp_path)
    install(tmp_path, db)
    api = client(tmp_path, monkeypatch)
    monkeypatch.setenv("MASSIVE_API_KEY", "offline")
    monkeypatch.setattr(worker, "_get", lambda *a: pytest.fail("No Massive"))
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("No network"))
    calls = []

    def sec(session, rate, url, *, limit):
        calls.append(url)
        return json.dumps({f"https://data.sec.gov/submissions/CIK{CIK}.json": submissions(),
                           f"https://data.sec.gov/api/xbrl/companyfacts/CIK{CIK}.json": providers()[1]}[url]).encode()

    monkeypatch.setattr(job, "_raw", sec)
    def consumers():
        return (db.read_bytes(), (tmp_path / "watch-v1.db").read_bytes(), (tmp_path / evidence.FILE).read_bytes(),
                api.get("/api/watch/v2/panel").json, page(api), api.get("/api/events/filings").json,
                api.get("/api/trump").json, api.get(TARGET).json, api.get(TARGET + "&sort=anomaly").json)

    before = consumers()
    for _ in range(2):
        report = job.collect(tmp_path, db, "User test@offline.test", 1, ("context-sec",))
        assert report["verified_revenue"] == report["verified_flags"] == 1
        assert not report["revenue_unavailable"] and len(calls) == 2
        assert consumers() == before
    detail = api.get(TARGET + "&sort=cross&q=X00").json["rows"][0]["cross"]
    assert detail["weight"] == 5 and detail["revenue_bp"] == "50.0000"
    assert detail["revenue"]["source"] == "sec" and "massive_filed" not in detail["revenue"]
    for prefix in ("", "/fr"):
        html = api.get(prefix + "/trump?level=divergences&sort=cross&q=X00").text
        assert "SEC 10-K" in html and FILING + "-index.htm" in html and "Massive · " not in html
    path = tmp_path / ctx.FILE
    snapshot = json.loads(path.read_bytes())["data"]
    for invalid in ({"source": "other"}, {"form": "10-Q"}, {"massive_filed": "2026-02-20"}):
        copy = deepcopy(snapshot)
        copy["issuers"][CIK]["revenue"].update(invalid)
        path.write_text(json.dumps(evidence.seal(copy)))
        assert api.get(TARGET + "&sort=cross").json["cross_coverage"]["revenue"] == 0


def test_isolated_refresh_public_sort_provenance_and_unchanged_consumers(tmp_path, monkeypatch):
    # The filing journal stamps each response even when its contents have not changed.
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: TODAY + "T12:00:00+00:00")
    db = prepared(tmp_path, selected_quarters=2)
    raw = install(tmp_path, db)
    api = client(tmp_path, monkeypatch)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("No network"))
    monkeypatch.delenv("MASSIVE_API_KEY", raising=False)
    monkeypatch.setattr(job, "refresh", lambda *a, **k: pytest.fail("Never run the evidence ingest"))
    def consumers():
        return (db.read_bytes(), (tmp_path / "watch-v1.db").read_bytes(), (tmp_path / evidence.FILE).read_bytes(),
                api.get("/api/watch/v2/panel").json, page(api), api.get("/api/events/filings").json,
                api.get("/api/trump").json, api.get(TARGET).json, api.get(TARGET + "&sort=anomaly").json)
    def refresh():
        return job.collect(tmp_path, db, "User test@offline.test", 1, ("context",))
    before = consumers()
    url = TARGET + "&sort=cross"
    listing = api.get(url).json
    assert listing["cross_coverage"] == {"available": 1, "exact": 0, "revenue": 0, "as_of": None}
    assert listing["rows"][0]["cross"]["min"] == 75
    assert listing["rows"][0]["cross"]["max"] == 95
    assert refresh()["revenue_provider_unconfigured"] == 1
    assert api.get(url + "&direction=asc").json["rows"][0]["cross"]["min"] == 85
    assert api.get(url + "&direction=asc").json["rows"][1]["cross"] is None
    income, facts = providers()
    def massive(path, params, key):
        assert path == "/stocks/financials/v1/income-statements"
        assert params["cik"] == CIK and params["filing_date.lte"] == PERIODS[1]
        return {"results": [income]}
    def sec(session, rate, url, **kw):
        assert url == f"https://data.sec.gov/api/xbrl/companyfacts/CIK{CIK}.json"
        return json.dumps(facts).encode()
    monkeypatch.setenv("MASSIVE_API_KEY", "offline")
    monkeypatch.setattr(worker, "_get", massive)
    monkeypatch.setattr(job, "_raw", sec)
    assert refresh()["verified_revenue"] == 1
    monkeypatch.setattr(worker, "_get", lambda *a: pytest.fail("Existing revenue must be reused"))
    assert refresh()["verified_revenue"] == 1
    detail = api.get(url + "&q=X00").json
    assert detail["rows"][0]["cross"]["score"] == 90
    assert detail["rows"][0]["anomaly"]["score"] == 100
    assert api.get(url + "&q=X00&timeline=purchases").json["events"][0]["filing_plan_10b5_1"] is False
    assert "filing_plan_10b5_1" not in api.get(TARGET + "&q=X00&timeline=purchases").json["events"][0]
    for prefix in ("", "/fr"):
        html = api.get(prefix + "/trump?level=divergences&sort=cross&q=X00").text
        assert "10b5-1" in html and "cross-grid" in html and FILING + "-index.htm" in html
        assert 'data-cross="1"' in api.get(prefix + "/trump?level=divergences&sort=cross").text
    path = tmp_path / ctx.FILE
    snapshot = json.loads(path.read_text())["data"]
    for problem in ("panel", "wrong type", "future", "bad amount", "corrupt"):
        copy = deepcopy(snapshot)
        item = copy["issuers"][CIK]
        if problem == "panel":
            copy["input_sha256"] = "0" * 64
        elif problem == "wrong type":
            item["plans"][ACC][1] = 0
        elif problem == "future":
            item["revenue"]["filed"] = "2026-04-01"
        elif problem == "bad amount":
            item["revenue"]["usd"] = "0"
        path.write_text(json.dumps(evidence.seal(copy)) if problem != "corrupt" else "{")
        assert api.get(url).json["cross_coverage"]["as_of"] is None
        assert api.get(url).json["rows"][0]["cross"]["min"] == 75
    assert 'class="nearby-case"' in api.get("/fr/trump?level=divergences&nearby=1").text
    assert consumers() == before
    raw["issuers"]["X00"]["cik"] = "0000000123"
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(raw)))
    assert api.get(url).json["cross_coverage"]["available"] == 0
    assert 'class="nearby-case"' not in api.get("/fr/trump?level=divergences&nearby=1").text


def test_massive_refusal_stays_explicit_without_an_automatic_sec_retry(tmp_path, monkeypatch):
    db = prepared(tmp_path)
    install(tmp_path, db)
    monkeypatch.setenv("MASSIVE_API_KEY", "offline")
    monkeypatch.setattr(job, "_raw", lambda *a, **kw: pytest.fail("No implicit SEC fallback"))

    def denied(*args):
        raise ValueError("Massive HTTP 403")

    monkeypatch.setattr(worker, "_get", denied)
    report = job.collect(tmp_path, db, "User test@offline.test", 1, ("context",))
    assert report["reference_error"] == 1 and report["massive_http"] == 403
    assert report["verified_revenue"] == 0 and report["revenue_unavailable"] == 1


def test_provider_refusal_and_evidence_changed_during_collection(tmp_path, monkeypatch):
    db = prepared(tmp_path)
    install(tmp_path, db)
    checkpoint = ConfluenceCheckpoint(tmp_path / "trump-evidence")
    today = datetime.now(timezone.utc).date().isoformat()
    monkeypatch.setenv("MASSIVE_API_KEY", "offline")
    monkeypatch.setattr(worker, "_get", lambda *a: {"results": [providers()[0]]})
    calls = []
    def refused(*a, **kw):
        calls.append(1)
        raise job.ProviderPause("SEC", 429)
    result = worker.refresh(tmp_path, db, checkpoint, refused, today)
    assert result["context_paused"] == 1 and calls == [1]
    assert result["verified_flags"] == 1 and result["verified_revenue"] == 0
    original = (tmp_path / ctx.FILE).read_bytes()
    def changed(*a, **kw):
        (tmp_path / evidence.FILE).touch()
        return json.dumps(providers()[1])
    with pytest.raises(ValueError, match="Inputs changed"):
        worker.refresh(tmp_path, db, checkpoint, changed, today)
    assert (tmp_path / ctx.FILE).read_bytes() == original
