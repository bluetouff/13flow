"""Large contract series, SEC affiliation evidence and isolation from upstream inputs."""
from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest

from smartmoney import trump_evidence as evidence, trump_ledger as ledger, trump_exhibits as exhibits
from smartmoney import trump_evidence_refresh as job
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint, ConfluencePending
from smartmoney.trump_recipients import GROUPS, Group, Recipient
from smartmoney.watch_store import refresh
from tests.test_trump_evidence_offline import _award_row, _snapshot
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client, page

CIK = "0000320193"
SUB = Recipient("Example Services LLC", "CHILD1234567", "00000000-0000-0000-0000-000000000001-C")
PARENT = "PARENT123456"
GROUP = Group("Apple Inc", "320193/000032019325000001/subsidiaries.htm", (SUB,), ledger=True)
TODAY = "2025-02-02"
ACC = "0000320193-25-000001"


def row(i, signed="2025-01-21", amount="1.25"):
    return {**_award_row(f"CONT_AWD_{i:04}", SUB.uei, Decimal(amount)),
            "Base Obligation Date": signed, "Recipient Name": SUB.name, "recipient_id": SUB.profile}


def profile():
    return {"recipient_id": SUB.profile, "uei": SUB.uei, "name": SUB.name, "parent_uei": PARENT,
            "parent_name": "Apple Inc", "parents": [{"parent_uei": PARENT, "parent_name": "Apple Inc"}]}


def result(rows):
    return {"spending_level": "awards", "results": rows, "page_metadata": {"page": 1, "hasNext": False}}


class Federal:
    def __init__(self):
        self.rows = [row(i) for i in range(26)] + [row(30, TODAY, "-0.11")]
        self.calls = []
        self.pause = False

    def __call__(self, path, payload=None):
        if path == f"recipient/{SUB.profile}/":
            return profile()
        filters = payload["filters"]
        assert filters["recipient_search_text"] == [SUB.uei]
        time, = filters["time_period"]
        start, end = time["start_date"], time["end_date"]
        changes = time["date_type"] == "last_modified_date"
        field = "Last Modified Date" if changes else "Base Obligation Date"
        rows = [r for r in self.rows if start <= r.get(field, "")[:10] <= end]
        if path == "search/spending_by_award_count/":
            return {"spending_level": "awards", "results": {"contracts": len(rows)}}
        assert path == "search/spending_by_award/" and field in payload["fields"]
        self.calls.append((start, end, changes))
        if self.pause and start == "2025-02-01":
            raise ConfluencePending()
        return result(rows)


def setup(tmp_path, monkeypatch):
    monkeypatch.setitem(GROUPS, CIK, GROUP)
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: "2025-02-02T12:00:00+00:00")
    db = seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    refresh(db, tmp_path)
    target = tmp_path / evidence.FILE
    initial = _snapshot(db, "2025-01-31")
    initial["issuers"]["AAPL"].update(name="Apple Inc", contracts=None)
    target.write_text(json.dumps(evidence.seal(initial)))
    return db, api, target


def sec(url, *, limit):
    if url.endswith("/files/company_tickers.json"):
        return json.dumps({"0": {"ticker": "AAPL", "title": "Apple Inc", "cik_str": 320193}}).encode()
    assert url == f"https://data.sec.gov/submissions/CIK{CIK}.json"
    return json.dumps({"cik": CIK, "name": "Apple Inc"}).encode()


def test_resumable_months_revisions_pagination_and_nearby(tmp_path, monkeypatch):
    db, api, target = setup(tmp_path, monkeypatch)
    federal = Federal()
    def consumers():
        return (db.read_bytes(), page(api), api.get("/api/watch/v2/panel").json,
                api.get("/api/events/filings?limit=1").json, api.get("/api/trump").json,
                json.loads(target.read_text())["data"]["issuers"]["AAPL"]["purchases"])

    def run(today=TODAY):
        return job.refresh(tmp_path, db, ConfluenceCheckpoint(tmp_path / "work"), sec, federal,
                           sources=("contracts",), clock=datetime.fromisoformat(today).replace(tzinfo=timezone.utc))

    before = consumers()
    original = target.read_bytes()
    federal.pause = True
    assert run()["collection_paused"] == 1
    assert target.read_bytes() == original
    federal.pause = False
    assert run()["contracts"] == 1
    assert federal.calls.count(("2025-01-20", "2025-01-31", False)) == 1
    record = json.loads(target.read_text())["data"]["issuers"]["AAPL"]
    source = record["contracts"]
    assert source["events"] == [] and source["ledger"]["monthly"] == {"2025-01": "32.50", "2025-02": "-0.11"}
    assert consumers() == before
    path = "/api/trump?level=divergences&q=AAPL"
    response = api.get(path).json
    assert response["rows"][0]["contracts"]["amount_usd"] == "32.39"
    assert response["pages"] == 2 and response["rows"][0]["contracts"]["count"] == 27
    assert "sha256" not in str(response) and "ledger" not in str(response)
    assert response["events"][0]["id"] == "CONT_AWD_0030"
    assert [r["kind"] for r in response["events"][1:3]] == ["purchases", "purchases"]
    assert len(api.get(path + "&page=2").json["events"]) == 5
    assert len(api.get(path + "&timeline=contracts&page=2").json["events"]) == 3
    assert len(api.get(path + "&timeline=purchases").json["events"]) == 2
    assert "CONT_AWD_0030" not in api.get("/fr/trump?level=divergences&q=AAPL&nearby=1").text
    assert "CONT_AWD_0025" in api.get("/fr/trump?level=divergences&q=AAPL&nearby=1").text
    assert "AAPL" in api.get("/fr/trump?level=divergences&nearby=1").text
    # A revision to a January award is reflected even though its signing date and the count are unchanged.
    federal.rows[0].update({"Award Amount": Decimal("12.34"), "Last Modified Date": "2025-02-03 02:01:00"})
    federal.calls.clear()
    run("2025-02-03")
    assert federal.calls == [("2025-01-31", "2025-01-31", True), ("2025-02-01", "2025-02-03", True)]
    assert api.get(path).json["rows"][0]["contracts"]["amount_usd"] == "43.48"
    assert consumers() == before
    old = target.read_bytes()
    bad = json.loads(old)["data"]["issuers"]["AAPL"]["contracts"]["ledger"]
    ledger._path(tmp_path, bad["sha256"]).write_bytes(b"corrupt")
    data = api.get(path).json["rows"][0]
    assert data["contracts"]["status"] == "unavailable" and data["purchases"]["status"] == "checked"
    with pytest.raises(ValueError, match="cannot be verified"):
        run("2025-02-04")
    assert target.read_bytes() == old and consumers() == before


def test_ledger_rejects_bad_counts_cross_issuer_duplicates_and_symlinks(tmp_path, monkeypatch):
    monkeypatch.setitem(GROUPS, CIK, GROUP)
    fed = Federal()
    def collect(forbidden=()):
        return ledger.collect(tmp_path, tmp_path, CIK, TODAY, fed, None, forbidden)
    with pytest.raises(ValueError, match="Conflicting"):
        collect({"CONT_AWD_0000"})
    source = collect()
    with pytest.raises(ValueError, match="conflicts"):
        ledger.check_collisions(tmp_path, {"A": {"cik": CIK, "contracts": source},
            "B": {"cik": "0000000123", "contracts": {"events": [{"id": "CONT_AWD_0001"}]}}})
    reference = source["ledger"]
    path = ledger._path(tmp_path, reference["sha256"])
    old = path.rename(tmp_path / "moved")
    path.symlink_to(old)
    with pytest.raises(ValueError):
        ledger.open_read(tmp_path, reference)
    with pytest.raises(ValueError):
        ledger._path(tmp_path, "../../trump")
    source["ledger"]["monthly"]["2025-01"] = "0.001"
    with pytest.raises(ValueError):
        ledger.validate(source, CIK)
    fed.rows[0]["Recipient UEI"] = PARENT
    fed.rows.append(row(42))
    with pytest.raises(ValueError, match="Unexpected recipient"):
        collect()


def docs(url, *, limit):
    prefix = "https://www.sec.gov/Archives/edgar/data/320193/000032019325000001/"
    if url == prefix + ACC + "-index.htm":
        return b"""<table><tr><td>1</td><td>10-K</td><td>main.htm</td><td>10-K</td><td>8</td></tr>
          <tr><td>2</td><td>Exhibit</td><td><a href="https://invalid.test">sub.htm</a></td>
          <td>EX-21.1</td><td>123</td></tr></table>"""
    assert url == prefix + "sub.htm"
    return b"""<table><tr><td>Name</td><td>State</td></tr>
     <tr><td><b>Example</b>&nbsp;Services LLC</td><td>DE</td></tr></table>"""


def submission():
    return {"name": "Apple Inc.", "cik": CIK, "addresses": {"business": {}}, "filings": {"recent": {
        "form": ["10-K", "4", "13F-HR"], "accessionNumber": [ACC], "reportDate": ["2024-12-31"],
        "filingDate": ["2025-01-22"]}}}


def searches(path, payload=None):
    if path == f"recipient/{SUB.profile}/":
        return profile()
    assert path == "search/spending_by_award/"
    if payload["filters"]["recipient_search_text"] == [SUB.name]:
        return result([row(1), {**row(2), "Recipient Name": "Unrelated LLC"}])
    assert payload["filters"]["recipient_search_text"] == [SUB.uei]
    return result([row(1)])


def test_exhibit_is_scoped_dated_cached_and_visible_in_both_languages(tmp_path, monkeypatch):
    db, api, target = setup(tmp_path, monkeypatch)
    monkeypatch.delitem(GROUPS, CIK)
    def fetch(url, *, limit):
        if url.endswith("/files/company_tickers.json"):
            return sec(url, limit=limit)
        if url.endswith("CIK0000320193.json"):
            return json.dumps(submission()).encode()
        return docs(url, limit=limit)
    work = tmp_path / "work"
    report = job.refresh(tmp_path, db, ConfluenceCheckpoint(work), fetch, searches, sources=("contracts",),
                         clock=datetime.fromisoformat(TODAY).replace(tzinfo=timezone.utc))
    assert report["exhibit_matches"] == 1
    source = json.loads(target.read_text())["data"]["issuers"]["AAPL"]["contracts"]
    assert source == exhibits.discover(submission(), lambda *_: pytest.fail("re-read"), work, TODAY, searches, None)
    for prefix in ("", "/fr"):
        response = api.get(prefix + "/trump?level=divergences&q=AAPL")
        assert response.status_code == 200 and "Exhibit 21" in response.text and SUB.uei in response.text
        assert "/320193/000032019325000001/sub.htm" in response.text and "invalid.test" not in response.text
    source["exhibit"]["reports"][0]["path"] = "320193/000032019325000001/../file.htm"
    with pytest.raises(ValueError):
        exhibits.validate(source, CIK)


@pytest.mark.parametrize("bad", [{"parent_uei": SUB.uei}, {"parent_name": "Other Inc"}, {"parents": []},
                                   {"name": "Wrong LLC"}, {"uei": PARENT}, {"recipient_id": "different"}])
def test_exhibit_rejects_homonyms_and_historical_parent_only(tmp_path, bad):
    def get(path, payload=None):
        return {**profile(), **bad} if payload is None else searches(path, payload)
    assert exhibits.discover(submission(), docs, tmp_path, TODAY, get, None) is None


def test_exhibit_avoids_path_traversal_and_pre_affiliation_dates(tmp_path):
    def hostile(url, *, limit):
        assert url.endswith("-index.htm")
        return docs(url, limit=limit).replace(b"sub.htm", b"../sub.htm")
    assert exhibits.discover(submission(), hostile, tmp_path, TODAY, searches, None) is None
    doc = submission()
    doc["filings"]["recent"]["reportDate"] = ["2025-01-22"]
    assert exhibits.discover(doc, docs, tmp_path, TODAY, searches, None) is None


def test_exhibit_search_includes_abbreviations_without_relaxing_identity():
    name = "Example Services Corporation"
    def get(path, payload=None):
        if payload is None:
            return {**profile(), "name": "Example Services Corp."}
        assert payload["filters"]["recipient_search_text"] == [name, "EXAMPLE SERVICES CORP"]
        return result([{**row(1), "Recipient Name": "EXAMPLE SERVICES CORP"}])
    names = exhibits._names(f"<tr><td>{name}</td><td>NY</td></tr>".encode())
    entities, parent = exhibits._match(submission(), names, get, TODAY)
    assert entities == [Recipient(name, SUB.uei, SUB.profile)] and parent == PARENT


def test_exhibit_parent_cannot_also_identify_a_different_issuer(tmp_path):
    source = exhibits.discover(submission(), docs, tmp_path, TODAY, searches, None)
    records = {"A": {"cik": CIK, "contracts": source},
               "B": {"cik": "0000000123", "contracts": {"roots": [PARENT], "events": []}}}
    notes = {"recipient_identity_conflicts": 0}
    job._exclude_conflicts(records, notes)
    assert notes["recipient_identity_conflicts"] == 2
    assert all(r["contracts"] is None for r in records.values())


def test_changed_federal_count_keeps_last_verified_ledger_and_purchases(tmp_path, monkeypatch):
    db, api, target = setup(tmp_path, monkeypatch)
    federal = Federal()
    def run(day, get):
        return job.refresh(tmp_path, db, ConfluenceCheckpoint(tmp_path / "work"), sec, get,
                           sources=("contracts",), clock=datetime.fromisoformat(day).replace(tzinfo=timezone.utc))
    run(TODAY, federal)
    previous = json.loads(target.read_text())
    def wrong_count(path, payload=None):
        answer = federal(path, payload)
        if path.endswith("_count/") and payload["filters"]["time_period"][0]["end_date"] == "2025-02-03":
            answer["results"]["contracts"] += 1
        return answer
    assert run("2025-02-03", wrong_count)["contracts_unavailable"] == 1
    assert previous == json.loads(target.read_text())
    assert api.get("/api/trump?level=divergences&q=AAPL").json["rows"][0]["contracts"]["through"] == TODAY


def test_new_recipients_recheck_their_parent_not_just_their_name():
    for number in ("0000721371", "0001361538", "0001481582"):
        group = GROUPS[number]
        assert len(group.recipients) == (1 if number == "0001361538" else 2)
        assert all(evidence.UEI.fullmatch(r.parent_uei) for r in group.recipients)
        def wrong_parent(path):
            entity = next(r for r in group.recipients if path == f"recipient/{r.profile}/")
            return dict(name=entity.name, uei=entity.uei, recipient_id=entity.profile,
                        parent_name=group.issuer, parent_uei="OTHER1234567")
        with pytest.raises(ValueError, match="parent changed"):
            job.trump_contracts.roots({"name": group.issuer, "cik": number}, wrong_parent)


def test_parent_checked_recipients_do_not_expand_to_unreviewed_namesakes(monkeypatch):
    child = Recipient(SUB.name, SUB.uei, SUB.profile, PARENT)
    monkeypatch.setitem(GROUPS, CIK, Group("Apple Inc", GROUP.filing, (child,)))
    def get(path, payload=None):
        if path == f"recipient/{SUB.profile}/":
            return profile()
        assert path == "search/spending_by_award/"
        return result([row(1), {**row(2), "Recipient UEI": "OTHER1234567"}])
    source = job._contracts_for(submission(), get, TODAY)
    assert [event["uei"] for event in source["events"]] == [SUB.uei]
    assert source["excluded_recipients"] == 1


@pytest.mark.parametrize("suffix", ["junk", " 25:00:00", " 00:90:00"])
def test_changes_only_includes_valid_modification_dates(tmp_path, monkeypatch, suffix):
    monkeypatch.setitem(GROUPS, CIK, GROUP)
    fed = Federal()
    ledger.collect(tmp_path, tmp_path, CIK, TODAY, fed, None, ())
    fed.rows[0]["Last Modified Date"] = TODAY + suffix
    with pytest.raises(ValueError, match="modification date"):
        ledger.collect(tmp_path, tmp_path, CIK, "2025-02-03", fed, None, ())
