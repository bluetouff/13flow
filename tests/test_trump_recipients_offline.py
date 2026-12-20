"""Contract identity, deduplication and cache isolation in the Trump cockpit."""
from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import json
import re

import pytest

from smartmoney import trump_contracts as contracts, trump_evidence as evidence
from smartmoney import trump_evidence_refresh as job
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint
from smartmoney.trump_recipients import GROUPS, Group, Recipient
from smartmoney.watch_store import refresh
from tests.test_trump_evidence_offline import _award_row, _snapshot
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client, page


ROOT = Recipient("Example Parent Inc", "PARENT123456", "00000000-0000-0000-0000-000000000001-P")
CHILD = Recipient("Example Child LLC", "CHILD1234567", "00000000-0000-0000-0000-000000000002-C")
OTHER = "OTHER1234567"
GROUP = Group("Example Parent Inc", "123/000000012325000001/subsidiaries.htm", (ROOT, CHILD),
              ("Example Labs LLC",))
DATE = "2026-12-20"


def _profile(entity):
    return {"recipient_id": entity.profile, "uei": entity.uei, "name": entity.name}


def _row(entity=CHILD, identifier="CONT_AWD_SHARED"):
    return {**_award_row(identifier, entity.uei), "Recipient Name": entity.name}


def _page(*rows):
    return {"spending_level": "awards", "results": list(rows), "page_metadata": {"page": 1, "hasNext": False}}


def test_reviewed_registry_has_unique_ueis_and_two_public_sources():
    known = {uei for entries in contracts.REVIEWED_ROOTS.values() for uei in entries}
    for number, group in GROUPS.items():
        assert evidence.cik(number) == number and number not in contracts.REVIEWED_ROOTS
        assert re.fullmatch(r"[0-9]+/[0-9]{18}/[a-zA-Z0-9_-]+[.]htm", group.filing)
        assert not group.additional_source or group.additional_source.startswith("https://cloud.google.com/")
        assert 1 <= len(group.roots) <= 12
        for entity in group.recipients:
            assert contracts.PROFILE.fullmatch(entity.profile) and evidence.UEI.fullmatch(entity.uei)
            assert entity.uei not in known
            known.add(entity.uei)


@pytest.mark.parametrize("changed", [{"uei": OTHER}, {"name": "Unrelated LLC"}, {"recipient_id": ROOT.profile}])
def test_changed_profiles_abort_the_group_instead_of_publishing_a_subtotal(monkeypatch, changed):
    monkeypatch.setitem(GROUPS, "0000000123", GROUP)
    sec = {"cik": 123, "name": "EXAMPLE PARENT INCORPORATED"}
    calls = []

    def get(path):
        calls.append(path)
        if path == f"recipient/{ROOT.profile}/":
            return _profile(ROOT)
        assert path == f"recipient/{CHILD.profile}/"
        return {**_profile(CHILD), **changed}

    with pytest.raises(ValueError, match="identity changed"):
        job._contracts_for(sec, get, DATE)
    calls.clear()
    with pytest.raises(ValueError, match="SEC issuer"):
        job._contracts_for({**sec, "name": "Example Finance"}, get, DATE)
    assert calls == []


def test_address_equivalence_keeps_house_number_direction_and_postcode():
    def address(street, zip_code="04092"):
        return contracts._address(street, "Town", "ME", zip_code)
    assert address("One South Street") == address("1 S St", "04092-0001")
    assert address("1 S St") != address("1 N St")
    assert address("1 S St") != address("2 S St")
    assert address("1 S St") != address("1 S St", "04099")
    assert address("One") is None


def test_joint_results_require_documented_names_and_uei_and_deduplicate():
    def get(path, payload=None):
        if path.startswith("recipient/children/"):
            return [{"uei": CHILD.uei, "name": CHILD.name}, {"uei": OTHER, "name": "Former Business LLC"},
                    {"uei": "LABS12345678", "name": "Example Labs LLC"}]
        if payload["filters"]["recipient_search_text"] == [CHILD.uei]:
            return _page(_row())
        return _page(_row(), {**_row(identifier="CONT_AWD_LEGACY"), "Recipient UEI": OTHER,
                              "Recipient Name": "Former Business LLC"},
                     {**_row(identifier="CONT_AWD_OTHER"), "Recipient Name": "Wrong Name LLC"},
                     {**_row(identifier="CONT_AWD_CLONE"), "Recipient UEI": "UNKNOWN12345"},
                     {**_row(identifier="CONT_AWD_LABS"), "Recipient UEI": "LABS12345678",
                      "Recipient Name": "Example Labs, L.L.C.", "Award Amount": Decimal("27.20")})

    events, excluded = contracts.awards(GROUP.roots, DATE, get, group=GROUP)
    assert len(events) == 2 and excluded == 3
    assert sum(Decimal(e["amount_usd"]) for e in events) == Decimal("7.08")
    with pytest.raises(ValueError, match="Incomplete reviewed"):
        contracts.awards([ROOT.uei], DATE, get, group=GROUP)


@pytest.mark.parametrize("count", [True, -1, 1, 3, 100001])
def test_large_or_inconsistent_count_never_produces_a_partial_total(monkeypatch, count):
    monkeypatch.setattr(contracts, "PAGE_SIZE", 1)
    pages = []

    def get(path, payload=None):
        if path.startswith("recipient/children/"):
            return []
        if path == "search/spending_by_award_count/":
            return {"spending_level": "awards", "results": {"contracts": count}}
        pages.append(payload["page"])
        response = _page(_row(ROOT, "CONT_AWD_" + str(payload["page"])))
        response["page_metadata"].update(page=payload["page"], hasNext=payload["page"] == 1,
                                         last_record_unique_id=1, last_record_sort_value="42")
        return response

    with pytest.raises(contracts.AwardLimit if count == 100001 else ValueError):
        contracts.awards([ROOT.uei], DATE, get)
    assert pages == ([1, 2] if count == 3 else [1])


def test_recipient_belonging_to_two_groups_cannot_leak_through_distinct_awards():
    def record(number, root, identifier):
        return {"cik": number, "contracts": {"roots": [root], "excluded_recipients": 0,
                                             "events": [{"uei": CHILD.uei, "id": identifier}]}}
    records = {"A": record("0000000001", ROOT.uei, "one"), "B": record("0000000002", OTHER, "two")}
    job._exclude_conflicts(records, defaultdict(int))
    assert all(r["contracts"]["events"] == [] and r["contracts"]["excluded_recipients"] == 1
               for r in records.values())
    records = {"A": record("0000000001", ROOT.uei, "one"), "B": record("0000000002", CHILD.uei, "two")}
    # Even if the second issuer loses its entire scope, its award ID is
    # still disputed when another beneficiary is given for the same award.
    records["A"]["contracts"]["events"].append({"uei": ROOT.uei, "id": "two"})
    notes = defaultdict(int)
    job._exclude_conflicts(records, notes)
    assert not records["A"]["contracts"]["events"] and records["B"]["contracts"] is None
    assert notes["disputed_awards"] == 1 and records["A"]["contracts"]["excluded_recipients"] == 2


def test_reviewed_group_bypasses_old_negative_without_reloading_13f_or_form4(tmp_path, monkeypatch):
    cik = "0000320193"
    monkeypatch.setitem(GROUPS, cik, Group("Apple Inc", GROUP.filing, (CHILD,)))
    db = seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    refresh(db, tmp_path)

    def consumers():
        return (db.read_bytes(), page(api), api.get("/api/watch/v2/panel").json,
                api.get("/api/events/filings?limit=1").json, api.get("/api/trump").json)

    monkeypatch.setattr("smartmoney.api._now_iso", lambda: "2026-12-20T12:00:00+00:00")
    before = consumers()
    assert before[2]["head"] == before[3]["head"] > 0
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    previous = _snapshot(db, today)
    old = previous["issuers"]["AAPL"]
    old.update(name="Apple Inc", contracts=None)
    target = tmp_path / evidence.FILE
    target.write_text(json.dumps(evidence.seal(previous)))
    work = tmp_path / "work"
    checkpoint = ConfluenceCheckpoint(work)
    (work / "recipients.json").write_text(json.dumps({"date": today, "matches": {cik: False}}))

    def sec(url, *, limit):
        if url.endswith("/files/company_tickers.json"):
            return json.dumps({"0": {"ticker": "AAPL", "title": "Apple Inc", "cik_str": 320193}}).encode()
        assert url == f"https://data.sec.gov/submissions/CIK{cik}.json"
        return json.dumps({"cik": cik, "name": "Apple Inc"}).encode()

    def federal(path, payload=None):
        if path == f"recipient/{CHILD.profile}/":
            return _profile(CHILD)
        if path.startswith("recipient/children/"):
            return []
        assert path == "search/spending_by_award/"
        return _page(_row())

    job.refresh(tmp_path, db, checkpoint, sec, federal, sources=("contracts",), clock=now)
    record = json.loads(target.read_text())["data"]["issuers"]["AAPL"]
    assert record["purchases"] == old["purchases"]
    assert record["contracts"]["roots"] == [CHILD.uei]
    assert consumers() == before
    for language in ("", "/fr"):
        response = api.get(language + "/trump?level=divergences&q=AAPL")
        assert response.status_code == 200 and CHILD.uei in response.text
        assert f"https://www.usaspending.gov/recipient/{CHILD.profile}/latest" in response.text
        assert f"https://www.sec.gov/Archives/edgar/data/{GROUP.filing}" in response.text
    monkeypatch.setitem(GROUPS, cik, Group("Apple Inc", GROUP.filing, (ROOT, CHILD)))
    result = job.refresh(tmp_path, db, checkpoint, sec, lambda *_: _profile(CHILD),
                         sources=("contracts",), clock=now)
    assert result["contracts_unavailable"] == 1
    assert json.loads(target.read_text())["data"]["issuers"]["AAPL"] == record
    assert GROUP.filing not in api.get("/fr/trump?level=divergences&q=AAPL").text

    def partial_index(url, *, limit):
        assert url.endswith("/files/company_tickers.json")
        return json.dumps({"1": {"ticker": "MSFT", "title": "Microsoft Corp", "cik_str": 789019}}).encode()

    saved = target.read_bytes()
    with pytest.raises(ValueError, match="issuer scope"):
        job.refresh(tmp_path, db, checkpoint, partial_index, federal, sources=("contracts",), clock=now)
    assert target.read_bytes() == saved
    target.write_bytes(saved[:-1])
    with pytest.raises(ValueError, match="cannot be verified"):
        job.refresh(tmp_path, db, checkpoint, sec, federal, sources=("contracts",), clock=now)
    assert target.read_bytes() == saved[:-1] and consumers() == before
