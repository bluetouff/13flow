"""Historical identity, federal scope and targeted collection, with no network calls."""
from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest

from smartmoney import trump_contracts as awards, trump_evidence as evidence
from smartmoney import trump_evidence_refresh as job, trump_exhibits as exhibits
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint
from smartmoney.trump import build_comparison
from smartmoney.trump_identity import REVIEWED
from smartmoney.trump_recipients import GROUPS, Group, Recipient
from smartmoney.watch_store import refresh
from tests.test_trump_evidence_offline import _snapshot, _award_row
from tests.test_trump_ledger_offline import CIK, SUB, PARENT, TODAY, docs, submission, searches, profile, result
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client

PERIODS = ("2026-09-30", "2026-06-30")


@pytest.mark.parametrize("ticker", ["AVB", "EA", "SATS"])
def test_historical_security_requires_dated_identifier_and_names(ticker):
    share = REVIEWED[PERIODS][ticker]
    index = {0: {"ticker": ticker, "cik_str": 1920406, "title": "Strive, Inc."}}
    def resolve(labels=share.names, ids=None, periods=PERIODS, sector="unknown"):
        return job.candidates([{"ticker": ticker, "sector": sector}], {ticker: set(labels)}, index,
                              securities={ticker: ids if ids is not None else {(PERIODS[1], share.cusip)}},
                              periods=periods)
    assert resolve() == {ticker: (share.cik, share.issuer)}
    assert not resolve(ids=set())
    assert not resolve(ids={(PERIODS[1], share.cusip), (PERIODS[0], "999999999")})
    assert not resolve(labels=(*share.names, "STRIVE"))
    assert not resolve(periods=("2026-12-31", PERIODS[0]))
    assert not resolve(sector="funds")
    panel = dict(periods=list(PERIODS), observed="2026-12-20", selected=["a"], others=["b"],
                 rows={ticker: ([("a", "adds", "")], False)})
    lookup = {"observed": "2026-12-20", "index": {ticker: {"issuer_cik": "0001920406", "sector": "H"}}}
    entry = build_comparison(panel, "others", lookup)[1][0][3]
    assert entry["sector"] == "unknown" and "issuer_cik" not in entry


def test_reassigned_symbol_never_displays_new_owners_evidence(tmp_path):
    share = REVIEWED[PERIODS]["SATS"]
    panel = dict(periods=list(PERIODS), observed=TODAY, selected=["a"], others=["b"],
                 rows={"SATS": ([("a", "adds", "")], False)}, input_sha256="1"*64)
    ranked = build_comparison(panel, "others", None)
    def detail(cik):
        body = {"input_sha256": panel["input_sha256"], "periods": panel["periods"], "issuers": {
            "SATS": dict(cik=cik, name="Test", contracts=None, purchases=None)}}
        (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(body)))
        return evidence.view(tmp_path, lambda key, fn, **kw: fn(), panel, ranked, "SATS", 1, TODAY)
    assert detail(share.cik)["sources"]["identity"].endswith(share.filing)
    other = detail("0001920406")
    assert other["rows"][0]["issuer_cik"] is None and "identity" not in other["sources"]


def test_foreign_reports_only_accept_named_ownership_table_or_exhibit(tmp_path):
    doc = submission()
    doc["filings"]["recent"]["form"][0] = "20-F"
    def fetch(url, *, limit):
        if url.endswith("-index.htm"):
            return b"<tr><td>1</td><td>report.htm iXBRL</td><td>20-F</td><td>123</td></tr>"
        assert url.endswith("/report.htm")
        return b"""<table><tr><td>Name</td><td>Country/Region</td><td>Ownership Interest</td></tr>
        <tr><td>(%)</td></tr><tr><td>Example Services LLC</td><td>U.S.</td><td>100</td></tr>
        <tr><td>Other LLC</td><td>U.S.</td><td>25</td></tr></table>
        <table><tr><td>Unrelated Inc</td><td>US</td><td>100</td></tr></table>"""
    source = exhibits.discover(doc, fetch, tmp_path, TODAY, searches, None)
    exhibits.validate(source, CIK)
    assert source["exhibit"]["reports"][0]["form"] == "20-F"
    assert source["roots"] == [SUB.uei]
    assert exhibits._names(b"<tr><td>Name</td><td>Country/Region</td><td>Ownership Interest</td></tr>",
                           embedded=True) == {}


def test_amendment_without_list_and_numbered_subsidiaries(tmp_path):
    doc = submission()
    doc["filings"]["recent"] = dict(form=["10-K/A", "10-K"], reportDate=["2024-12-31"] * 2,
                                    filingDate=["2025-01-31", "2025-01-22"],
                                    accessionNumber=["0000320193-25-000002", "0000320193-25-000001"])
    def amended(url, *, limit):
        if url.endswith("000002-index.htm"):
            return b"<tr><td>1</td><td>main.htm</td><td>10-K/A</td><td>123</td></tr>"
        return docs(url, limit=limit)
    assert exhibits.discover(doc, amended, tmp_path, TODAY, searches, None)["roots"] == [SUB.uei]
    assert list(exhibits._names(b"<tr><td>1.</td><td>Test LLC</td><td>DE</td></tr>").values()) == ["Test LLC"]
    assert list(exhibits._names(b"<p>Example Inc.</p><script>Misleading LLC</script>").values()) == ["Example Inc."]
    assert not exhibits._names(b"<tr><td>Former LLC</td><td>DE</td><td>25%</td></tr>")
    assert not exhibits._names(b"<tr><td>Minority LLC</td><td>25%</td></tr>")
    assert not exhibits._names(b"<tr><td>Minority LLC</td><td>DE</td><td>25</td></tr>")
    assert not exhibits._names(b"<tr><td>Minority LLC</td><td>DE</td><td>25</td><td>%</td></tr>")
    assert exhibits._names(b"<tr><td>Owned LLC</td><td>DE</td><td>100.00</td><td>%</td></tr>")


def test_more_than_sixty_names_never_turn_truncated_search_into_zero():
    names = {("GENERIC", str(i), "LLC"): f"Generic {i} LLC" for i in range(72)}
    seen = []
    def fetch(path, payload):
        seen.extend(payload["filters"]["recipient_search_text"])
        return result([])
    assert exhibits._match(submission(), names, fetch, TODAY) is None
    assert set(seen) == set(names.values())
    with pytest.raises(ValueError, match="Incomplete"):
        exhibits._match(submission(), names, lambda *_: dict(result([]), page_metadata={"page": 1, "hasNext": True}), TODAY)


def test_confirmed_empty_scope_needs_parent_and_latest_disclosure(tmp_path, monkeypatch):
    group = Group("Apple Inc", "unused", (Recipient(SUB.name, SUB.uei, SUB.profile, PARENT),),
                  verify_subsidiaries=True)
    monkeypatch.setitem(GROUPS, CIK, group)
    parents = profile()["parents"]
    def get(path, payload=None):
        if payload is None:
            return dict(profile(), parents=parents)
        assert payload["filters"]["recipient_search_text"] == [SUB.uei] and payload["subawards"] is False
        return result([])
    def run():
        return exhibits.discover(submission(), docs, tmp_path, TODAY, get, None, reviewed=group)
    source = run()
    assert source["events"] == [] and not source["excluded_recipients"]
    exhibits.validate(source, CIK)
    parents.append({"parent_uei": "OTHER1234567", "parent_name": "Competing Group"})
    with pytest.raises(ValueError, match="Competing"):
        run()
    parents.pop()
    def sold(url, *, limit):
        return docs(url, limit=limit).replace(b"Services LLC", b"Former LLC")
    (tmp_path / "later").mkdir()
    assert exhibits.discover(submission(), sold, tmp_path / "later", TODAY, get, None, reviewed=group) is None


def test_all_recipient_types_only_resolve_identity_and_old_names_are_dated():
    sec = {"cik": "1000000000", "name": "Example Corporation", "addresses": {"business": {
        "street1": "21 Test Boulevard", "city": "Town", "stateOrCountry": "IL", "zipCode": "60725"}},
        "formerNames": [{"name": "Prior LLC", "from": "2024-03-04", "to": "2025-01-24"}]}
    def get(path, payload=None):
        if path == "recipient/":
            candidates = [] if payload["award_type"] == "contracts" else [
                {"id": SUB.profile, "uei": SUB.uei, "name": "Example Corp"}]
            return result(candidates)
        if path.startswith("recipient/"):
            assert path == f"recipient/{SUB.profile}/"
            return {"recipient_id": SUB.profile, "name": "Example Corp", "uei": SUB.uei,
                    "parent_name": "Example Corp", "parent_uei": SUB.uei,
                    "parents": [{"parent_uei": SUB.uei, "parent_name": "Example Corp"}],
                    "location": {"country_code": "USA", "address_line1": "21 TEST BLVD", "city_name": "Town",
                                 "state_code": "IL", "zip": "60725"}}
        assert payload["filters"]["award_type_codes"] == ["A", "B", "C", "D"]
        assert payload["filters"]["recipient_search_text"] == [SUB.uei]
        def row(n, name, date):
            return {**_award_row(f"CONT_AWD_{n}", SUB.uei), "Recipient Name": name, "Base Obligation Date": date}
        return result([row(1, "Prior LLC", "2025-01-21"), row(2, "Prior LLC", "2025-01-25"),
                       row(3, "Former Subsidiary LLC", "2025-02-01")])
    source = job._contracts_for(sec, get, TODAY)
    assert [r["id"] for r in source["events"]] == ["CONT_AWD_1"] and source["excluded_recipients"] == 2


def test_registration_without_awards_requires_two_filings_same_office_and_single_parent(tmp_path, monkeypatch):
    doc = submission()
    doc["addresses"]["business"] = dict(street1="21 Test Boulevard", city="Town", stateOrCountry="IL", zipCode="60725")
    info = {"period": "2024-12-31", "path": "320193/000032019325000001/sub.htm", "filed": "2025-01-22"}
    key = awards._legal_name("Apple Services LLC")
    reports = [(info, {key: "Apple Services LLC"}),
               ({**info, "period": "2023-12-31", "filed": "2024-01-22", "path": "320193/000032019324000001/sub.htm"},
                {key: "Apple Services LLC"})]
    monkeypatch.setattr(exhibits, "_reports", lambda *_: reports)
    child = dict(profile(), name="Apple Services LLC", location=dict(
        country_code="USA", address_line1="21 TEST BLVD", city_name="Town", state_code="IL", zip="60725"))
    queries = []
    def get(path, payload=None):
        if path == "recipient/":
            assert payload["keyword"] == "APPLE SERVICES LLC" and payload["award_type"] == "all"
            return result([dict(name="Apple Services LLC", id=SUB.profile, uei=SUB.uei)])
        if payload is None:
            assert path == f"recipient/{SUB.profile}/"
            return child
        queries.append(payload["filters"]["recipient_search_text"])
        return result([])
    def run():
        return exhibits.discover(doc, docs, tmp_path, TODAY, get, None)
    source = run()
    exhibits.validate(source, CIK)
    assert queries == [["Apple Services LLC"], [SUB.uei]]
    assert source["roots"] == [SUB.uei] and not source["events"]
    child["location"]["zip"] = "99999"
    assert run() is None
    child["location"]["zip"] = "60725"
    child["parents"].append({"parent_uei": "OTHER1234567", "parent_name": "Other Corp"})
    assert run() is None
    child["parents"].pop()
    reports[1][1].clear()
    assert run() is None


@pytest.mark.parametrize("outcome", ["recipient", "collection", "success"])
def test_targeted_refresh_preserves_form4_and_distinguishes_unknown_from_zero(tmp_path, monkeypatch, outcome):
    db = seed(tmp_path)
    refresh(db, tmp_path)
    api = client(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    body = _snapshot(db, now.date().isoformat())
    apple = body["issuers"]["AAPL"]
    apple.update(contracts=None, name="Apple Inc")
    other = deepcopy(apple)
    other.update(cik="0000789019", name="Microsoft Corp")
    other["purchases"]["events"] = []
    body["issuers"]["MSFT"] = other
    target = tmp_path / evidence.FILE
    target.write_text(json.dumps(evidence.seal(body)))
    before = db.read_bytes()
    def sec(url, *, limit):
        if url.endswith("company_tickers.json"):
            return json.dumps({t: {"cik_str": int(r["cik"]), "ticker": t, "title": r["name"]}
                               for t, r in body["issuers"].items()}).encode()
        assert url.endswith(f"CIK{CIK}.json")
        if outcome == "collection":
            raise job.ProviderPause("SEC", 503)
        return json.dumps({"cik": CIK, "name": "Apple Inc", "addresses": {"business": {}}}).encode()
    if outcome == "success":
        monkeypatch.setitem(awards.REVIEWED_ROOTS, CIK, (SUB.uei,))
    def federal(path, payload=None):
        assert outcome == "success"
        return [] if path.startswith("recipient/") else result([])
    report = job.refresh(tmp_path, db, ConfluenceCheckpoint(tmp_path / "work"), sec, federal,
                         sources=("priority",), clock=now)
    assert (report.get("provider_paused") == 1) == (outcome == "collection")
    saved = json.loads(target.read_text())["data"]["issuers"]
    assert db.read_bytes() == before and saved["MSFT"] == other and saved["AAPL"]["purchases"] == apple["purchases"]
    route = "/fr/trump?level=divergences"
    detail = api.get("/api/trump?level=divergences&q=AAPL").json["rows"][0]["contracts"]
    html = api.get(route + "&nearby=1").text
    if outcome == "success":
        assert detail["status"] == "checked" and detail["count"] == 0 and "review" not in detail
        assert "1 / 2" in html and "1 / 1" in html and "Aucun contrat recensé" in api.get(route).text
    else:
        assert detail["review"] == outcome and detail["status"] == "unavailable" and "count" not in detail
        assert "0 / 2" in html and "AAPL · 2 jours" in html
        assert "q=AAPL&amp;timeline=purchases#timeline" in html
        saved["AAPL"]["contract_review"] = "private-error"
        with pytest.raises(ValueError):
            evidence.validate(evidence.seal({**body, "issuers": saved}), body["input_sha256"], body["periods"],
                              now.date().isoformat())
