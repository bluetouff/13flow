"""Identity, dated amounts and existing consumer contracts for the new cockpit view."""
import copy
import hashlib
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from html import unescape
from zipfile import ZipFile

import pytest

from smartmoney import trump_contracts, trump_evidence, trump_evidence_refresh, trump_purchases
from smartmoney.confluence_cache import current_inputs
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint
from smartmoney.trump import build_comparison
from smartmoney.trump_evidence_refresh import archive_catalog, candidates
from smartmoney.watch_store import refresh
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client, page


def _award_row(identifier="CONT_AWD_TEST_123", uei="QK5Z0ZKGXG77", amount=Decimal("-20.12")):
    return {"Award ID": "TEST123", "generated_internal_id": identifier, "Recipient UEI": uei,
            "Recipient Name": "Federal recipient", "Awarding Agency": "Agency", "Award Amount": amount,
            "Base Obligation Date": "2025-01-20"}


def test_awards_date_signed_verified_recipients_exact_amount_and_pagination(monkeypatch):
    monkeypatch.setattr(trump_contracts, "PAGE_SIZE", 1)
    root = "QK5Z0ZKGXG77"
    child = "E4650859YMU9"
    seen = []

    def fake_get(path, payload=None):
        if path.startswith("recipient/children/"):
            return [{"uei": child}]
        if path == "search/spending_by_award_count/":
            assert payload["filters"] == seen[0]["filters"]
            return {"spending_level": "awards", "results": {"contracts": 2}}
        seen.append(payload)
        idx = payload["page"]
        assert payload["filters"] == {"recipient_search_text": [root], "award_type_codes": ["A", "B", "C", "D"],
                                      "time_period": [{"start_date": "2025-01-20", "end_date": "2026-03-10", "date_type": "date_signed"}]}
        if idx == 2:
            assert payload["last_record_unique_id"] == 5 and payload["last_record_sort_value"] == "2000"
        results = [_award_row()] if idx == 1 else [_award_row("CONT_AWD_FOLLOW", child, Decimal("10.01"))]
        return {"spending_level": "awards", "results": results, "page_metadata": {
            "page": idx, "hasNext": idx == 1, "last_record_unique_id": 5, "last_record_sort_value": "2000",
        }}

    events, excluded = trump_contracts.awards([root], "2026-03-10", fake_get)
    assert excluded == 0
    assert len(seen) == 2 and [event["amount_usd"] for event in events] == ["-20.12", "10.01"]
    assert all(event["date"] == "2025-01-20" for event in events)

    def wrong_recipient(path, payload=None):
        response = fake_get(path, payload)
        if payload and payload.get("page") == 2:
            response["results"][0]["Recipient UEI"] = "UNRELATED001"
        return response

    assert trump_contracts.awards([root], "2026-03-10", wrong_recipient) == (events[:1], 1)


def test_exact_name_and_business_address_exclude_a_homonym():
    identity = {"cik": "1000000000", "name": "Example Corporation", "addresses": {"business": {
        "street1": "21 Test Boulevard", "city": "Town", "stateOrCountry": "IL", "zipCode": "60725",
    }}}
    recipient_id = "9b308edb-a62c-659b-704b-ef4e5cf3f795-C"

    def request(path, payload=None):
        if payload:
            return {"results": [{"id": recipient_id, "uei": "QK5Z0ZKGXG77", "name": "EXAMPLE CORP"}],
                    "page_metadata": {"hasNext": False}}
        assert path == f"recipient/{recipient_id}/"
        return {"uei": "QK5Z0ZKGXG77", "name": "EXAMPLE CORP", "location": {"country_code": "USA",
                "address_line1": "21 TEST BLVD STE #5", "city_name": "TOWN", "state_code": "IL", "zip": "60725"}}

    assert trump_contracts.roots(identity, request) == ["QK5Z0ZKGXG77"]
    identity["addresses"]["business"]["street1"] = "22 Test Boulevard"
    assert trump_contracts.roots(identity, request) == []


def test_ticker_collision_requires_the_name_reported_in_the_13f():
    index = {"one": {"ticker": "SATS", "title": "EchoStar Corporation", "cik_str": 1415404},
             "two": {"ticker": "SATS", "title": "Strive Inc.", "cik_str": 1920406},
             "three": {"ticker": "TRST", "title": "A Trust", "cik_str": 1234567}}
    holdings = [{"ticker": "SATS"}, {"ticker": "TRST", "sector": "funds"}]
    assert candidates(holdings, {"SATS": {"ECHOSTAR"}}, index) == {"SATS": ("0001415404", "EchoStar Corporation")}
    assert candidates(holdings, {"SATS": {"STRIVE", "ECHOSTAR"}}, index) == {}
    del index["one"]
    assert candidates(holdings, {"SATS": {"ECHOSTAR"}}, index) == {}


def test_archive_catalog_requires_contiguous_sec_quarters():
    a = '<a href="/files/structureddata/data/insider-transactions-data-sets/2025q1_form345.zip">Q1</a>'
    b = '<a href="https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/2025q2_form345.zip">Q2</a>'
    other = b.replace("www.sec.gov", "example.net")
    links, thru = archive_catalog(a + b + other, date(2025, 8, 1))
    assert len(links) == 2 and thru == date(2025, 6, 30)
    with pytest.raises(ValueError, match="Missing SEC"):
        archive_catalog(b, date(2025, 8, 1))


def test_select_officer_form4_purchases_by_trade_date_and_review_amendments(tmp_path):
    accession, correction, director = (f"0000320193-25-00000{i}" for i in range(1, 4))
    path = tmp_path / "sample.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("SUBMISSION.tsv", "ISSUERCIK\tACCESSION_NUMBER\tDOCUMENT_TYPE\tFILING_DATE\tDATE_OF_ORIG_SUB\n"
                         f"0000320193\t{accession}\t4\t22-JAN-2025\t\n"
                         f"0000320193\t{correction}\t4/A\t27-JAN-2025\t22-JAN-2025\n"
                         f"0000320193\t{director}\t4\t28-JAN-2025\t\n")
        archive.writestr("REPORTINGOWNER.tsv", "ACCESSION_NUMBER\tRPTOWNERCIK\tRPTOWNERNAME\tRPTOWNER_TITLE\tRPTOWNER_RELATIONSHIP\n"
                         f"{accession}\t0000211903\tAn Officer\tCEO\tDirector,Officer\n"
                         f"{correction}\t0000211903\tAn Officer\tCEO\tOfficer\n"
                         f"{director}\t0000211904\tOnly A Director\t\tDirector\n")
        archive.writestr("NONDERIV_TRANS.tsv", "ACCESSION_NUMBER\tTRANS_CODE\tTRANS_ACQUIRED_DISP_CD\tTRANS_DATE\tTRANS_SHARES\t"
                         "TRANS_PRICEPERSHARE\tSECURITY_TITLE\tDIRECT_INDIRECT_OWNERSHIP\tNONDERIV_TRANS_SK\n"
                         f"{accession}\tP\tA\t19-JAN-2025\t4\t10\tCommon\tD\t1\n"
                         f"{accession}\tP\tA\t20-JAN-2025\t1.25\t4.20\tCommon\tD\t2\n"
                         f"{accession}\tA\tA\t21-JAN-2025\t1000\t5\tCommon\tD\t3\n"
                         f"{director}\tP\tA\t27-JAN-2025\t10\t9\tCommon\tD\t4\n")
    docs = trump_purchases.bulk([path], {"0000320193"}, "2025-03-31")["0000320193"]
    original = trump_purchases.summarize([docs[accession], docs[director]], "2025-04-02", "2025-03-31")
    assert len(original["events"]) == 1 and original["events"][0]["date"] == "2025-01-20"
    assert trump_evidence._purchase_amount(original["events"][0]) is None
    assert original["events"][0]["price_verified"] is False
    final = trump_purchases.summarize(list(docs.values()), "2025-04-02", "2025-03-31")
    assert final["events"] == [] and [r["accession"] for r in final["review"]] == [correction, accession]
    assert final["review"][1]["dates"] == ["2025-01-20"]


def test_original_edgar_xml_preserves_subcent_price_and_confirms_archived_purchase():
    accession, issuer = "0000320193-25-000001", "0000320193"
    original = """<ownershipDocument><documentType>4</documentType>
      <issuer><issuerCik>320193</issuerCik></issuer>
      <reportingOwner><reportingOwnerId><rptOwnerCik>1</rptOwnerCik><rptOwnerName>Officer</rptOwnerName></reportingOwnerId>
      <reportingOwnerRelationship><isOfficer>1</isOfficer><officerTitle>CEO</officerTitle></reportingOwnerRelationship></reportingOwner>
      <nonDerivativeTable><nonDerivativeTransaction>
      <securityTitle><value>Common Stock</value></securityTitle><transactionDate><value>2025-02-12</value></transactionDate>
      <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>100000</value></transactionShares>
      <transactionPricePerShare><value>20.807</value></transactionPricePerShare>
      <transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
      <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
      </nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""
    sec = {"cik": issuer, "filings": {"recent": {"accessionNumber": [accession], "form": ["4"],
            "filingDate": ["2025-02-14"], "primaryDocument": ["doc.xml"]}, "files": []}}
    docs = trump_purchases.recent(sec, "2026-09-30", "2026-12-20", {accession: {"filed": "2025-02-14"}},
                                  lambda name: pytest.fail(name),
                                  lambda c, a, filed, form, _: trump_purchases.xml_document(original, c, a, filed, form),
                                  verify={accession})
    value = trump_purchases.summarize(docs, "2026-12-20", "2026-12-20")["events"][0]
    assert value["unit_price_usd"] == "20.807" and value["price_verified"]
    assert trump_evidence._purchase_amount(value) == Decimal("2080700")
    foreign = original.replace("</transactionPricePerShare>", '<footnoteId id="F1"/></transactionPricePerShare>')
    foreign = foreign.replace("</ownershipDocument>", '<footnotes><footnote id="F1">Price in CAD.</footnote></footnotes></ownershipDocument>')
    doc = trump_purchases.xml_document(foreign, issuer, accession, "2025-02-14", "4")
    assert trump_purchases.summarize([doc], "2026-12-20", "2026-12-20")["events"][0]["unit_price_usd"] is None


def _snapshot(path, today):
    current, digest = current_inputs(str(path))
    assert current == "2026-06-30"
    return {"input_sha256": digest, "periods": [current, "2026-03-31"], "issuers": {"AAPL": {
        "cik": "0000320193", "name": "Apple <Company>",
        "contracts": {"as_of": today, "through": today, "roots": ["QK5Z0ZKGXG77"], "excluded_recipients": 0, "events": [
            {"id": "CONT_AWD_P001", "number": "P001", "date": "2025-01-20", "amount_usd": "100.05",
             "agency": "<img src=x>", "recipient": "Apple", "uei": "QK5Z0ZKGXG77"},
            {"id": "CONT_AWD_P002", "number": "P002", "date": "2025-02-01", "amount_usd": "-10.00",
             "agency": "Agency", "recipient": "Apple", "uei": "QK5Z0ZKGXG77"},
        ]},
        "purchases": {"as_of": today, "through": today, "review": [], "events": [
            {"accession": "0000320193-25-000001", "line": 0, "date": "2025-01-21", "filed": "2025-01-23",
             "owner": "Executive <Person>", "owner_cik": "0000000001", "title": "CEO", "security": "Common",
             "shares": "1.25", "unit_price_usd": "4.20", "ownership": "D", "price_verified": True},
            {"accession": "0000320193-25-000002", "line": 0, "date": "2025-01-24", "filed": "2025-01-25",
             "owner": "Executive <Person>", "owner_cik": "0000000001", "title": "CEO", "security": "Common",
             "shares": "50", "unit_price_usd": None, "ownership": "I", "price_verified": True},
        ]},
    }}}


def test_cockpit_renders_dates_links_and_amounts_without_touching_watch(tmp_path, monkeypatch):
    db = seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    refresh(db, tmp_path)
    watch_before = page(api)
    baseline = api.get("/api/trump").json
    original_bytes = hashlib.sha256(db.read_bytes()).digest()
    today = datetime.now(timezone.utc).date().isoformat()
    source = _snapshot(db, today)
    target = tmp_path / trump_evidence.FILE
    target.write_text(json.dumps(trump_evidence.seal(source)))
    data = api.get("/api/trump?level=divergences").json
    first, second = data["rows"]
    assert first["ticker"] == "AAPL" and first["rank"] == 1 and first["gap_pp"] == baseline["rows"][0]["gap_pp"]
    assert first["contracts"]["amount_usd"] == "90.05"
    assert first["purchases"]["amount_usd"] == "5.2500" and first["purchases"]["unpriced"] == 1
    assert second["contracts"]["amount_usd"] is None and second["contracts"]["status"] == "unavailable"
    detail = api.get("/api/trump?level=divergences&q=aapl").json
    assert [r["date"] for r in detail["events"]] == ["2025-02-01", "2025-01-24", "2025-01-21", "2025-01-20"]
    assert detail["events"][0]["source_url"] == "https://www.usaspending.gov/award/CONT_AWD_P002/"
    assert detail["events"][2]["filed"] == "2025-01-23"
    only = api.get("/api/trump?level=divergences&q=AAPL&timeline=purchases").json
    assert [r["date"] for r in only["events"]] == ["2025-01-24", "2025-01-21"]
    for locale in ("", "/fr"):
        body = api.get(locale + "/trump?level=divergences&q=AAPL").text
        assert '&lt;img src=x&gt;' in body and "<img src=x>" not in body and "Executive &lt;Person&gt;" in body
        assert '<time datetime="2025-01-21">' in body and 'href="https://www.sec.gov/Archives/edgar/data/320193/' in body
        route = f"{locale}/trump?level=divergences"
        listing = unescape(api.get(route + "&sort=purchases&direction=asc&nearby=1").text)
        assert listing.count('aria-sort="ascending"') == 1
        assert 'id="evidence-results" tabindex="-1"' in listing
        assert f'href="{route}&sort=purchases&direction=desc&nearby=1#evidence-results"' in listing
        assert f'href="{route}&q=AAPL&sort=purchases&direction=asc&nearby=1#timeline"' in listing
        assert f'href="{route}&q=AAPL&timeline=purchases&sort=purchases&direction=asc&nearby=1#timeline"' in listing
        assert "&q=MSFT" not in listing
        nearby = unescape(api.get(route + "&q=AAPL&sort=contracts&direction=asc&nearby=1&from_page=2").text)
        assert f'href="{route}&sort=contracts&direction=asc&nearby=1&page=2#evidence-results"' in nearby
        assert f'href="{route}&q=AAPL&timeline=contracts&sort=contracts&direction=asc&nearby=1&from_page=2#timeline"' in nearby
        assert 'id="timeline" tabindex="-1"' in nearby and 'P001 ↗' in nearby and 'P002 ↗' not in nearby
        assert 'datetime="2025-01-24"' in nearby  # An unpriced, dated purchase still qualifies.
        assert f'href="{route}#evidence-intro"' in api.get(locale + "/trump").text
    for filters in ("sort=<script>", "sort=gap&direction=newest", "nearby=2", "sort=gap&sort=rank",
                    "from_page=1", "direction=asc", "q=AAPL&from_page=0"):
        assert api.get("/trump?level=divergences&" + filters).status_code == 400
    assert api.get("/trump?level=holdings&sort=gap").status_code == 400
    assert api.get("/api/trump?level=divergences&sort=gap").status_code == 400
    assert api.get("/api/trump?level=divergences&nearby=1").status_code == 400
    assert api.get("/api/trump?level=divergences").json == data
    assert api.get("/api/trump?level=divergences&base=global").status_code == 400
    assert api.get("/api/trump?level=divergences&timeline=purchases").status_code == 400
    assert api.get("/api/trump?level=divergences&q=%3Cimg%3E").status_code == 400
    assert api.get("/api/trump").json == baseline and page(api) == watch_before
    assert hashlib.sha256(db.read_bytes()).digest() == original_bytes
    wrong = copy.deepcopy(source)
    wrong["issuers"]["AAPL"]["contracts"]["events"][0]["id"] = "../injected"
    target.write_text(json.dumps(trump_evidence.seal(wrong)))
    assert api.get("/api/trump?level=divergences").json["coverage"]["contracts"]["checked"] == 0


def test_ranking_caps_at_exactly_100_without_reordering_ties(tmp_path):
    panel = {"periods": ["2026-09-30", "2026-06-30"], "observed": "2026-12-10", "input_sha256": "1" * 64,
             "selected": ["a"], "others": ["b"], "rows": {f"A{i:03}": ([('a', 'adds', '')], False) for i in range(109)}}
    prepared = build_comparison(panel, "others", None)

    def get(query, number):
        return trump_evidence.view(tmp_path, lambda key, factory, **kw: factory(), panel, prepared, query, number, "2026-12-20")

    ninth = get("", 9)
    assert ninth["total"] == 100 and ninth["pages"] == 9
    assert [r["ticker"] for r in ninth["rows"]] == ["A096", "A097", "A098", "A099"]
    assert get("A100", 1)["rows"] == []


def test_sort_uses_all_100_rows_and_keeps_unknown_amounts_last(tmp_path, monkeypatch):
    panel = {"periods": ["2026-09-30", "2026-06-30"], "observed": "2026-12-10", "input_sha256": "1" * 64,
             "selected": ["a"], "others": ["b"],
             "rows": {f"A{i:03}": ([("a", "adds" if i % 2 == 0 else "trims", "")], False) for i in range(109)}}
    prepared = build_comparison(panel, "others", None)
    amounts = {
        "A012": "10000000000000000000.00",
        "A013": "10000000000000000000.01",
        "A014": "10000000000000000000.01",
        "A015": "0.00",
        "A016": "-1.00",
        "A105": "90000000000000000000.00",
    }
    no_amount = {"status": "unavailable", "amount_usd": None}
    summaries = {ticker: {"contracts": {"status": "checked", "count": 1, "amount_usd": amount},
                          "purchases": no_amount} for ticker, amount in amounts.items()}
    for ticker, amount in (("A012", "2.0000000000000001"), ("A013", "2.0000000000000000")):
        summaries[ticker]["purchases"] = {"status": "checked", "count": 1, "amount_usd": amount}
    monkeypatch.setattr(trump_evidence, "_read_view", lambda *_, **kw: ({}, summaries, None, panel))

    def order(sort, direction, page_number=1):
        data = trump_evidence.view(tmp_path, None, panel, prepared, "", page_number, "2026-12-20",
                                   sort=sort, direction=direction)
        assert data["pages"] == 9 and data["total"] == 100
        return [(row["ticker"], row["rank"]) for row in data["rows"]]

    assert order("contracts", "desc")[:6] == [
        ("A013", 14), ("A014", 15), ("A012", 13), ("A015", 16), ("A016", 17), ("A000", 1)]
    assert order("contracts", "asc")[:6] == [
        ("A016", 17), ("A015", 16), ("A012", 13), ("A013", 14), ("A014", 15), ("A000", 1)]
    assert order("purchases", "desc")[:3] == [("A012", 13), ("A013", 14), ("A000", 1)]
    assert order("purchases", "asc")[:3] == [("A013", 14), ("A012", 13), ("A000", 1)]
    assert order("ticker", "desc")[0] == ("A099", 100)
    assert order("ticker", "desc", 9)[-1] == ("A000", 1)
    assert order("gap", "asc")[:2] == [("A001", 2), ("A003", 4)]
    assert order("gap", "desc")[:2] == [("A000", 1), ("A002", 3)]


def test_nearby_window_includes_both_seven_day_boundaries():
    issuer = {
        "contracts": {"events": [{"date": d} for d in (
            "2026-05-10", "2026-05-11", "2026-05-18", "2026-05-25", "2026-05-26")]},
        "purchases": {"events": [{"date": "2026-05-18"}, {"date": "2026-06-12"}]},
    }
    assert [r["date"] for r in trump_evidence._source_events(issuer, "contracts", True)] == [
        "2026-05-11", "2026-05-18", "2026-05-25"]
    assert [r["date"] for r in trump_evidence._source_events(issuer, "purchases", True)] == ["2026-05-18"]
    assert not list(trump_evidence._source_events({"contracts": issuer["contracts"]}, "contracts", True))


def test_collector_reads_existing_panel_and_only_replaces_its_own_snapshot(tmp_path, monkeypatch):
    db = seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    refresh(db, tmp_path)
    watch_before = page(api)
    old_comparison = api.get("/api/trump").json
    observed = datetime.now(timezone.utc)
    checkpoint = ConfluenceCheckpoint(tmp_path / "private-work")
    market_before = hashlib.sha256(db.read_bytes()).digest()

    def sec(url, *, limit):
        if url.endswith("/files/company_tickers.json"):
            return json.dumps({"0": {"ticker": "AAPL", "title": "Apple Inc.", "cik_str": 320193}}).encode()
        assert url == "https://data.sec.gov/submissions/CIK0000320193.json"
        return json.dumps({"cik": "0000320193", "name": "Apple Inc.", "addresses": {"business": {}}}).encode()

    calls = []

    def federal(path, payload=None):
        calls.append(path)
        if path.startswith("recipient/children/"):
            return []
        assert path == "search/spending_by_award/"
        return {"spending_level": "awards", "results": [_award_row()],
                "page_metadata": {"page": 1, "hasNext": False}}

    monkeypatch.setitem(trump_contracts.REVIEWED_ROOTS, "0000320193", ("QK5Z0ZKGXG77",))
    args = (tmp_path, db, checkpoint, sec, federal)
    assert trump_evidence_refresh.refresh(*args, sources=("contracts",), clock=observed)["contracts"] == 1
    assert len(calls) == 2
    assert trump_evidence_refresh.refresh(*args, sources=("contracts",), clock=observed)["contracts"] == 1
    assert len(calls) == 2
    assert api.get("/api/trump?level=divergences&q=AAPL").json["events"][0]["amount_usd"] == "-20.12"
    assert api.get("/api/trump").json == old_comparison and page(api) == watch_before
    assert hashlib.sha256(db.read_bytes()).digest() == market_before


def test_timeline_leaves_ambiguous_awards_unpublished(tmp_path):
    db = seed(tmp_path)
    today = datetime.now(timezone.utc).date().isoformat()
    report = _snapshot(db, today)
    copy_of = copy.deepcopy(report["issuers"]["AAPL"])
    copy_of["cik"] = "0000789019"
    report["issuers"]["MSFT"] = copy_of
    with pytest.raises(ValueError, match="multiple issuers"):
        trump_evidence.validate(trump_evidence.seal(report), report["input_sha256"], report["periods"], today)


@pytest.mark.parametrize("score_only", [False, True])
def test_zen_refresh_uses_verified_public_results_and_keeps_journals_separate(tmp_path, monkeypatch, score_only):
    import os
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy/refresh-trump-evidence.sh").read_text()
    assert "13flow-refresh.service" not in script and "--sync" not in script and "run.py" not in script
    assert "ReadOnlyPaths=/var/lib/13flow/13flow.db /var/lib/13flow/watch-v1.db" in script
    assert "--uid=flowingest --gid=flowapp" in script and "ProtectSystem=strict" in script
    script = script.replace("/opt/13flow", str(root)).replace("/var/lib/13flow", str(tmp_path))
    script = script.replace(".venv/bin/python", sys.executable).replace("13flow.db", "market.db")
    stubs = """
systemd-run() {
  [[ "$*" == *" -m smartmoney.trump_evidence_refresh --expected-sha $EXPECTED --slices $EXTRA" ]] || return 23
  [[ "$*" == *"RuntimeMaxSec=$RUNTIME "* ]] || return 26
  return "$JOB_STATUS"
}
runuser() {
  [[ "$1 $2 $3" == "-u flowapp --" ]] || return 24
  shift 3
  "$@"
}
"""
    sha = "a" * 40
    fake_curl = tmp_path / "curl"
    fake_curl.write_text("""#!/bin/bash
case "${!#}" in
  'https://13flow.eu/api/trump?level=capital') cat "$FIXTURE/capital" ;;
  'https://13flow.eu/api/trump?level=divergences') cat "$FIXTURE/listing" ;;
  'https://13flow.eu/api/trump?level=divergences&sort=cross') cat "$FIXTURE/cross" ;;
  'https://13flow.eu/api/trump?level=divergences&q=AAPL&timeline=contracts') cat "$FIXTURE/contracts" ;;
  'https://13flow.eu/api/trump?level=divergences&q=AAPL&timeline=purchases') cat "$FIXTURE/purchases" ;;
  'https://13flow.eu/fr/trump?level=divergences') cat "$FIXTURE/html" ;;
  'https://13flow.eu/api/events/filings?limit=1') cat "$FIXTURE/journal" ;;
  'https://13flow.eu/api/watch/v2/panel') cat "$FIXTURE/watch" ;;
  'https://l0g.fr/confluence.json') cat "$FIXTURE/log" ;;
  *) exit 25 ;;
esac
""")
    fake_curl.chmod(0o700)

    def run(status=0, revision=sha, mode=None):
        extra = [mode] if mode else []
        slices, source, runtime = {"--contracts-only": (12, "contracts", "210min"),
                                   "--history-only": (12, "history", "210min"),
                                   "--priority-only": (3, "priority", "55min"),
                                   "--retry-deferred": (1, "deferred", "20min"),
                                   "--review-recipients": (1, "recipients", "20min"),
                                   "--capital-only": (1, "capital", "20min"),
                                   "--score-sec": (1, "context-sec", "20min"),
                                   "--score-only": (1, "context", "20min"), None: (3, "all", "55min")}.get(
                                       mode, (0, "invalid", "0min"))
        return subprocess.run(["bash", "-c", stubs + script, "refresh", revision, *extra], text=True, capture_output=True,
                              env={"FIXTURE": str(tmp_path), "JOB_STATUS": str(status), "EXPECTED": sha,
                                   "EXTRA": f"{slices} --source {source}", "RUNTIME": runtime,
                                   "PATH": str(tmp_path) + os.pathsep + "/usr/bin:/bin"})

    if score_only:
        from tests.test_trump_context_offline import prepared, install
        db = prepared(tmp_path)
        install(tmp_path, db)
        monkeypatch.delenv("MASSIVE_API_KEY", raising=False)
        trump_evidence_refresh.collect(tmp_path, db, "User test@offline.test", 1, ("context",))
    else:
        db = seed(tmp_path)
        refresh(db, tmp_path)
        today = datetime.now(timezone.utc).date().isoformat()
        (tmp_path / trump_evidence.FILE).write_text(json.dumps(trump_evidence.seal(_snapshot(db, today))))
    api = client(tmp_path, monkeypatch)
    url = "/api/trump?level=divergences"
    for filename, route in (("listing", url), ("html", "/fr/trump?level=divergences"),
                            ("watch", "/api/watch/v2/panel"), ("contracts", url + "&q=AAPL&timeline=contracts"),
                            ("purchases", url + "&q=AAPL&timeline=purchases")):
        (tmp_path / filename).write_bytes(api.get(route).data)
    watch = json.loads((tmp_path / "watch").read_bytes())
    journal = {"producer_revision": sha, "status": "ok", "stream_id": watch["stream"], "head": watch["head"]}
    (tmp_path / "journal").write_text(json.dumps(journal))
    log = {"filingEvents": {"producerRevision": sha, "status": "ok", "streamId": watch["stream"], "cursor": watch["head"]},
           "sourceStatus": "fallback", "fallbackUsed": True, "items": []}
    (tmp_path / "log").write_text(json.dumps(log))
    if score_only:
        (tmp_path / "cross").write_bytes(api.get(url + "&sort=cross").data)
        result = run(mode="--score-only")
        assert result.returncode == 0 and "Score croisé" in result.stdout and "alignés" in result.stdout, result.stderr
        result = run(mode="--score-sec")
        assert result.returncode == 0 and "sans appel à Massive" in result.stdout and "alignés" in result.stdout
        result = run(mode="--history-only")
        assert result.returncode == 0 and "2/2 contrats" in result.stdout and "alignés" in result.stdout, result.stderr
        log["filingEvents"]["cursor"] -= 1
        (tmp_path / "log").write_text(json.dumps(log))
        assert "non alignés" in run(mode="--score-only").stderr
        assert "non alignés" in run(mode="--score-sec").stderr
        (tmp_path / "cross").write_text("{}")
        assert "différent du calcul local" in run(mode="--score-only").stderr
        return
    result = run()
    assert result.returncode == 0 and "alignés" in result.stdout, result.stderr
    assert "agrégat Confluence l0g dégradé" in result.stderr
    (tmp_path / "capital").write_bytes(api.get("/api/trump?level=capital").data)
    capital = run(mode="--capital-only")
    assert capital.returncode == 0 and "1789 Capital" in capital.stdout and "alignés" in capital.stdout, capital.stderr
    (tmp_path / "capital").write_text("{}")
    assert run(mode="--capital-only").returncode != 0
    contracts_only = run(mode="--contracts-only")
    assert contracts_only.returncode == 0 and "sans nouvelle collecte" in contracts_only.stdout
    targeted = run(mode="--priority-only")
    assert targeted.returncode == 0 and "titres avec achat" in targeted.stdout, targeted.stderr
    deferred = run(mode="--retry-deferred")
    assert deferred.returncode == 0 and "titres avec achat" in deferred.stdout, deferred.stderr
    reviewed = run(mode="--review-recipients")
    assert reviewed.returncode == 0 and "titres avec achat" in reviewed.stdout, reviewed.stderr
    assert run(mode="--unsupported").returncode == 2
    assert run(status=7).returncode == 7
    assert run(revision="short").returncode == 2
    log["filingEvents"]["cursor"] -= 1
    (tmp_path / "log").write_text(json.dumps(log))
    assert "non alignés" in run().stderr
    assert "non alignés" in run(mode="--contracts-only").stderr
    (tmp_path / "purchases").write_text("{}")
    assert "différentes du relevé" in run().stderr
    assert "différentes du relevé" in run(mode="--contracts-only").stderr


def test_resume_only_when_budget_expires_and_never_on_provider_refusal(tmp_path, monkeypatch):
    import sys

    refresh_job = trump_evidence_refresh
    sha = "1" * 40
    monkeypatch.setattr(sys, "argv", ["refresh", "--slices", "3", "--expected-sha", sha])
    monkeypatch.setenv("SMARTMONEY_DB", str(tmp_path / "market.db"))
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SEC_UA", "Offline user@offline.test")
    monkeypatch.setenv("SMARTMONEY_GIT_SHA", sha)
    monkeypatch.setenv("SMARTMONEY_EDGAR_RATE_PER_SEC", "1")
    slept = []
    calls = []

    def fixture(*args, sources, clock):
        calls.append(sources)
        return {"collection_paused": 1} if len(calls) == 1 else {"provider_paused": 1}

    monkeypatch.setattr(refresh_job, "refresh", fixture)
    monkeypatch.setattr(refresh_job.time, "sleep", slept.append)
    with ConfluenceCheckpoint(tmp_path / "other").locked():
        with pytest.raises(SystemExit, match="en cours"):
            refresh_job.main()
    monkeypatch.setenv("SMARTMONEY_GIT_SHA", "2" * 40)
    with pytest.raises(SystemExit, match="Version"):
        refresh_job.main()
    assert not calls
    monkeypatch.setenv("SMARTMONEY_GIT_SHA", sha)
    with pytest.raises(SystemExit, match="Pause demandée"):
        refresh_job.main()
    assert calls == [("contracts", "purchases")] * 2 and slept == [15]
