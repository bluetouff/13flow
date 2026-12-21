"""Small searches, exact SEC evidence and safe resumption without network access."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json

import pytest
import requests

from smartmoney import trump_contracts as federal, trump_evidence_refresh as job, trump_exhibits as exhibits
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint
from tests.test_trump_ledger_offline import (
    ACC, CIK, GROUPS, SUB, TODAY, docs, profile, result, row, sec, setup, submission,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No network in subsidiary tests")
    monkeypatch.setattr(requests.Session, "request", forbidden)


def names(count):
    strings = [SUB.name] + [f"Other {n} LLC" for n in range(1, count)]
    return {federal._legal_name(s): s for s in strings}


def test_only_successful_batches_resume_and_profiles_are_reverified(tmp_path):
    pending = names(10)
    calls = []
    profiles = []
    refuse = True

    def get(path, payload=None):
        if not payload:
            assert path == f"recipient/{SUB.profile}/"
            profiles.append(path)
            return profile()
        terms = payload["filters"]["recipient_search_text"]
        assert 1 <= len(terms) <= 4
        calls.append(terms)
        if len(calls) == 2 and refuse:
            raise job.ProviderPause("USAspending", 503)
        return result([row(1)]) if SUB.name in terms else result([])

    def run(today=TODAY):
        return exhibits._match(submission(), pending, get, today, work=tmp_path)

    with pytest.raises(job.ProviderPause):
        run()
    assert len(calls) == 2 and not profiles
    state, = tmp_path.glob("subs-search-*")
    assert json.loads(state.read_text())["completed"] == 1
    assert "Award Amount" not in state.read_text()
    refuse = False
    entities, _ = run()
    assert entities == [SUB] and len(calls) == 4 and calls[1] == calls[2]
    assert len(profiles) == 1 and len(calls[-1]) == 2
    assert run()[0] == [SUB] and len(profiles) == 2 and len(calls) == 4
    run("2025-02-03")
    assert len(calls) == 7
    pending.update(names(11))
    run("2025-02-03")
    assert len(calls) == 10
    broken = json.loads(state.read_text())
    broken["hits"][SUB.uei][1] = "../private"
    state.write_text(json.dumps(broken))
    with pytest.raises(ValueError, match="candidate"):
        run("2025-02-03")
    assert len(calls) == 10


def test_partial_results_never_become_a_positive_or_zero(tmp_path, monkeypatch):
    monkeypatch.setattr(exhibits, "SEARCH_REQUESTS", 1)
    terms = []

    def get(path, payload):
        terms.append(payload["filters"]["recipient_search_text"])
        return result([])

    with pytest.raises(ValueError, match="budget"):
        exhibits._match(submission(), names(6), get, TODAY, work=tmp_path)
    assert len(terms) == 1
    with pytest.raises(ValueError, match="Incomplete"):
        exhibits._match(submission(), names(6), lambda *_: dict(result([]), page_metadata={"page": 1, "hasNext": True}),
                        TODAY, work=tmp_path)
    assert exhibits._match(submission(), names(6), get, TODAY, work=tmp_path) is None
    assert len(terms) == 2 and len(set(terms[0] + terms[1])) == 6
    invalid = {**row(2), "recipient_id": "not-a-profile"}
    with pytest.raises(ValueError, match="Unverifiable"):
        exhibits._match(submission(), names(1), lambda *_: result([invalid]), TODAY, work=tmp_path)


def test_current_legal_name_only_and_unambiguous_parallel_rows():
    raw = b"""<table>
     <tr><td>Current Corporation <i>(f/k/a Former Inc.)</i></td><td>DE</td><td>100%</td></tr>
     <tr><td>Parent LLC, dba Brand</td><td>NY</td></tr>
     <tr><td>Minor LLC (f/k/a Prior Inc.)</td><td>DE</td><td>45%</td></tr>
     <tr><td><p>First LLC</p><p>Second LLC</p><p>&#8203;</p></td><td><p>WY</p><p>DE</p></td>
         <td><p>100%</p><p>40%</p></td></tr>
     <tr><td><p>Unknown LLC</p><p>Unclear Inc</p></td><td>WY</td></tr>
     </table>"""
    assert list(exhibits._names(raw).values()) == ["Current Corporation", "Parent LLC", "First LLC"]
    assert exhibits._names(b"<p>Current LLC, dba Other Inc.</p>") == {("CURRENT", "LLC"): "Current LLC"}


def test_second_address_line_requires_building_and_exact_us_street():
    doc = submission()
    address = doc["addresses"]["business"] = dict(street1="Two Example Place", street2="255 Test Street, Suite 300",
                                                 city="Newton", stateOrCountry="MA", zipCode="02458")
    office = federal.business_address(doc)
    location = dict(country_code="USA", address_line1="255 TEST ST", city_name="Newton", state_code="MA", zip="02458")
    assert federal.same_office(office, {"location": location})
    assert not federal.same_office(office, {"location": {**location, "zip": "02459"}})
    for change in ({"street1": "PO Box 45"}, {"street1": "C/O Test Corporation"}, {"street2": "100 Suite"},
                   {"street2": "234 PO BOX"}, {"isForeignLocation": 1}):
        doc["addresses"]["business"] = {**address, **change}
        assert federal.business_address(doc) is None
    doc["addresses"]["business"] = {**address, "street1": "34 Main Street"}
    assert federal.business_address(doc) != office


def registration():
    doc = submission()
    doc["filings"]["recent"] = dict(form=["S-1", "S-1/A", "EFFECT", "424B4"], fileNumber=["333-123456"] * 4,
                                    filingDate=["2025-01-19", "2025-01-20", "2025-01-21", "2025-01-22"],
                                    accessionNumber=[ACC, "0000320193-25-000002", "9999999995-25-000003",
                                                     "0000320193-25-000004"])
    return doc


def filing(url, *, limit):
    if url.endswith("000002-index.htm"):
        return b"<tr><td>1</td><td>main.htm</td><td>S-1/A</td><td>123</td></tr>"
    return docs(url, limit=limit).replace(b"10-K", b"S-1")


def registration_get(path, payload=None):
    if not payload:
        return profile()
    if "recipient_id" in payload["fields"]:
        return result([row(1)])
    return result([row(1), row(2, signed="2025-01-23")])


def test_prospectus_boundaries_provenance_and_public_links(tmp_path, monkeypatch):
    db, api, target = setup(tmp_path, monkeypatch)
    monkeypatch.delitem(GROUPS, CIK)

    def fetch(url, *, limit):
        if url.endswith("/files/company_tickers.json"):
            return sec(url, limit=limit)
        if url.endswith(f"CIK{CIK}.json"):
            return json.dumps(registration()).encode()
        return filing(url, limit=limit)

    report = job.refresh(tmp_path, db, ConfluenceCheckpoint(tmp_path / "work"), fetch, registration_get,
                         sources=("priority",), clock=datetime.fromisoformat(TODAY).replace(tzinfo=timezone.utc))
    assert report["exhibit_matches"] == 1
    source = json.loads(target.read_text())["data"]["issuers"]["AAPL"]["contracts"]
    assert source["exhibit"]["entities"][0]["since"] == "2025-01-22"
    assert [a["date"] for a in source["events"]] == ["2025-01-23"]
    assert source["excluded_recipients"] == 1
    for prefix in ("", "/fr"):
        response = api.get(prefix + "/trump?level=divergences&q=AAPL")
        assert response.status_code == 200 and "S-1" in response.text
        assert "/320193/000032019325000004/0000320193-25-000004-index.htm" in response.text
        assert "/320193/000032019325000001/sub.htm" in response.text
    for patch in ({"accession": "../../invalid"}, {"prospectus": "2025-01-18"}, {"form": "other"}):
        altered = deepcopy(source)
        altered["exhibit"]["reports"][0].update(patch)
        with pytest.raises(ValueError):
            exhibits.validate(altered, CIK)


@pytest.mark.parametrize("reason", ["withdrawn", "different", "not-effective", "future", "expired", "duplicate"])
def test_registration_alone_is_insufficient(tmp_path, reason):
    doc = registration()
    recent = doc["filings"]["recent"]
    if reason == "withdrawn":
        recent["form"][1] = "RW"
    elif reason == "different":
        recent["fileNumber"][3] = "333-123457"
    elif reason == "not-effective":
        recent["form"][2] = "8-K"
    elif reason == "future":
        recent["filingDate"][3] = "2025-03-01"
    elif reason == "expired":
        recent["filingDate"][0] = "2023-12-01"
    else:
        recent["form"][1] = "S-1"
    def forbidden(*args, **kwargs):
        pytest.fail("No external lookup from an unverified registration")
    assert exhibits.discover(doc, forbidden, tmp_path, TODAY, forbidden, None) is None


def test_registration_needs_a_verified_post_ipo_award(tmp_path):
    def get(path, payload=None):
        if payload and "recipient_id" not in payload["fields"]:
            return result([row(1)])
        return registration_get(path, payload)
    assert exhibits.discover(registration(), filing, tmp_path, TODAY, get, None) is None


def test_rate_and_redacted_diagnostics_are_specific_to_subsidiary_searches(tmp_path, monkeypatch, capsys):
    db, _, target = setup(tmp_path, monkeypatch)
    monkeypatch.delitem(GROUPS, CIK)
    calls, rates = [], []

    def raw(session, limiter, url, **kwargs):
        if url.endswith("/files/company_tickers.json"):
            return sec(url, limit=1)
        if url.endswith(f"CIK{CIK}.json"):
            doc = submission()
            today = datetime.now(timezone.utc).date()
            doc["filings"]["recent"]["reportDate"] = [(today - timedelta(days=100)).isoformat()]
            doc["filings"]["recent"]["filingDate"] = [(today - timedelta(days=50)).isoformat()]
            return json.dumps(doc).encode()
        if url.startswith(exhibits.ARCHIVE):
            return docs(url, limit=kwargs["limit"])
        calls.append(kwargs["payload"])
        assert limiter._min_interval == 1
        raise requests.ReadTimeout("private-url-text")

    monkeypatch.setattr(job, "_raw", raw)
    monkeypatch.setattr(job.RateLimiter, "wait", lambda self: rates.append(self._min_interval))
    report = job.collect(tmp_path, db, "test", 1, ("priority",))
    assert report["provider_paused"] == 1 and rates == [4.0] and len(calls) == 1
    assert calls[0]["filters"]["recipient_search_text"] == [SUB.name]
    data = target.read_text()
    log = capsys.readouterr().out
    assert "recherche de filiales" in log and "délai dépassé" in log
    assert all(value not in log + data for value in ("private-url-text", SUB.name, "recipient_search_text"))
    assert "délai dépassé" not in data and json.loads(data)["data"]["issuers"]["AAPL"]["contracts"] is None
