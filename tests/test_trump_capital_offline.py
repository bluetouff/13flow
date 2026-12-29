"""The private-market review never enters 13F comparisons or SEC collection."""
import json
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import urlsplit

import pytest

from smartmoney import trump_capital as capital, trump_evidence as evidence
from smartmoney import trump_evidence_refresh as job, trump_spending_pause as pause
from smartmoney.trump_profiles import PROFILES
from tests.test_watch_panel_offline import client


def test_capital_routes_are_separate_and_bilingual(tmp_path, monkeypatch):
    api = client(tmp_path, monkeypatch)
    monkeypatch.setattr("smartmoney.trump.read_panel", lambda *args: pytest.fail("unnecessary 13F read"))
    url = "/api/trump?level=capital"
    data = api.get(url).get_json()
    assert data["schema"] == "13flow/trump-capital/v1" and data["coverage"] == "partial"
    assert len({r["name"] for r in data["portfolio"]}) == len(data["portfolio"]) == 38
    assert {r["name"] for r in data["portfolio"] if r["exit_reported"]} == capital.EXITED
    assert set(data["announcements"]) <= set(capital.PORTFOLIO)
    assert {r["name"] for r in data["listings"]} <= capital.EXITED
    assert "2021-01-20" < data["fund_i"]["first_sale"] < data["partner_since"] == "2024-11"
    assert data["form4"][0]["shares"] == sum([43553, 21307, 32864, 66237, 33575, 8832,
                                              6699, 12092, 4800, 1600, 1400, 4594, 6])
    assert [(r["scope"], r["code"]) for r in data["form4"]] == [("issuer_executive", "S"), ("outside_portfolio", "A")]
    links = data["first_term"] + data["consultation"]["members"] + data["second_term"]
    assert len({item["firm"] for item in links}) == len(links)
    for term in ("first", "second"):
        assert all(capital._term(item["event_date"]) == term for item in data[term + "_term"])
    pairs = [item["related_13f"] for item in links if item.get("related_13f")]
    assert len({row["cik"] for row in pairs}) == 8
    profiled = {cik for cik, profile in PROFILES.items() if profile.event_date}
    assert {row["cik"] for row in pairs} == profiled
    assert "0001913045" not in PROFILES and "0001965234" not in PROFILES
    for item in links:
        if pair := item.get("related_13f"):
            profile = PROFILES[pair["cik"]]
            assert profile.name == pair["filer"]
            assert profile.event_date == item.get("event_date", data["consultation"]["event_date"])
            assert {r["source"] for r in pair["reports"]} <= set(profile.sources)
            if item in data["consultation"]["members"]:
                assert profile.group == "first_roster" and data["consultation"]["source"] in profile.sources
            else:
                assert set(item["sources"]) <= set(profile.sources)
    for row in pairs:
        assert [r["quarter"] for r in row["reports"]] == ["2026-06-30", "2026-09-30"]
        for report in row["reports"]:
            assert report["source"].startswith(f"https://www.sec.gov/Archives/edgar/data/{int(row['cik'])}/")
    for path in ("/fr/trump", "/trump"):
        resp = api.get(path + "?level=capital")
        assert resp.status_code == 200 and 'id="capital-contracts"' in resp.text
        assert ("Entre les mandats" if path.startswith("/fr") else "Between terms") in resp.text
        for item in data["first_term"] + data["second_term"]:
            assert item["person"] in resp.text and item["sources"]
            for source in item["sources"]:
                assert urlsplit(source).scheme == "https" and source in resp.text
        assert "237" in resp.text and "PSQH" in resp.text and "10b5-1" in resp.text
        assert data["fund_i"]["source"] in resp.text
        assert "13F" in resp.text and "SC US (TTGP)" in resp.text
        for cik in profiled:
            assert f'href="{path}?section=profiles#cik-{cik}"' in resp.text
    for suffix in ("&level=capital", "&q=ABC", "&page=1", "&base=others", "&nearby=1", "&section=profiles"):
        assert api.get(url + suffix).status_code == 400
        assert api.get("/trump?level=capital" + suffix).status_code == 400
    assert not (tmp_path / "market.db").exists()


def test_terms_and_financing_are_independent():
    report = capital.summarize(capital.REVIEW, capital.REVIEWED)
    assert report["count"] == 15
    axiom, hadrian = report["companies"]
    assert [r["count"] for r in axiom["by_term"].values()] == [2, 7, 5]
    assert axiom["by_announcement"]["after"] == {"count": 3, "net_usd": "49999833.23"}
    assert axiom["by_announcement"]["before"]["net_usd"] == "561691525.95"
    assert hadrian["by_announcement"]["after"]["count"] == 1
    event = capital.ANNOUNCEMENTS["Hadrian"]
    assert event["date"] < hadrian["awards"][0]["date"] < event["follow_on_date"]
    assert hadrian["by_term"]["second"]["net_usd"] == "79436000.00"
    assert [capital._term(day) for day in ("2021-01-19", "2021-01-20", "2025-01-19", "2025-01-20")] == [
        "first", "between", "between", "second"]
    doc = deepcopy(capital.REVIEW)
    row = doc["awards"]["Axiom Space"][0]
    row.update(date="2026-02-12", amount_usd="-33.01")
    a = capital.summarize(doc, capital.REVIEWED)["companies"][0]
    assert a["by_announcement"]["same_day"] == {"count": 1, "net_usd": "-33.01"}
    assert sum(Decimal(r["net_usd"]) for r in a["by_term"].values()) == sum(
        Decimal(r["net_usd"]) for r in a["by_announcement"].values())


@pytest.mark.parametrize("bad", ["uei", "recipient", "number", "duplicate", "missing", "amount", "date", "seal"])
def test_invalid_snapshot_has_no_invented_zero_or_substitute(tmp_path, bad):
    doc = deepcopy(capital.REVIEW)
    rows = doc["awards"]["Axiom Space"]
    if bad == "duplicate":
        rows.append(rows[0])
    elif bad == "missing":
        rows.pop()
    elif bad != "seal":
        rows[0][{"amount": "amount_usd"}.get(bad, bad)] = {
            "amount": "1.001", "date": "2017-01-19", "uei": "G2G9S5DZJGP7"
        }.get(bad, "OTHER")
    snapshot = evidence.seal(doc)
    if bad == "seal":
        snapshot["sha256"] = ""
    (tmp_path / capital.FILE).write_text(json.dumps(snapshot))
    assert capital.view(tmp_path)["contracts"] is None


def test_bounded_refresh_retains_verified_awards_and_respects_pause(tmp_path, monkeypatch):
    path = tmp_path / capital.FILE
    db = tmp_path / "market.db"
    requested = []
    mode = "ok"

    def raw(session, limiter, url, *, limit, payload=None):
        assert url == "https://api.usaspending.gov/api/v2/search/spending_by_award/"
        assert payload["filters"]["time_period"][0]["start_date"] == "2017-01-20"
        uei, = payload["filters"]["recipient_search_text"]
        requested.append(uei)
        name = next(n for n, (key, _) in capital.RECIPIENTS.items() if key == uei)
        if mode == "pause":
            raise job.ProviderPause("USAspending", 503, "60")
        rows = [{"generated_internal_id": a["id"], "Award ID": a["number"],
                 "Recipient UEI": uei, "Recipient Name": a["recipient"],
                 "Base Obligation Date": a["date"], "Award Amount": a["amount_usd"],
                 "Awarding Agency": a["agency"]} for a in capital.REVIEW["awards"][name]]
        if mode == "missing" and name == "Hadrian":
            rows.clear()
        if name == "Axiom Space":
            rows[1]["Award Amount"] = "1200000.01"
        return json.dumps({"results": rows, "spending_level": "awards",
                           "page_metadata": {"page": 1, "hasNext": False}}).encode()

    def refresh():
        return job.collect(tmp_path, db, "User test@offline.test", 1, ("capital",))

    monkeypatch.setattr(job, "_raw", raw)
    assert refresh()["capital_awards"] == 15
    assert len(requested) == 2 and not db.exists()
    assert not (tmp_path / evidence.FILE).exists()
    assert capital.view(tmp_path)["contracts"]["companies"][0]["by_term"]["first"]["net_usd"] == "1200000.01"
    saved = path.read_bytes()
    mode = "missing"
    with pytest.raises(ValueError, match="Missing previously verified"):
        refresh()
    mode = "pause"
    assert refresh() == {"provider_paused": 1}
    calls = len(requested)
    assert refresh() == {"provider_paused": 1} and len(requested) == calls
    assert path.read_bytes() == saved
    state = pause.load(tmp_path / "trump-evidence")
    assert state["recent"] == [] and state["until"] > datetime.now(timezone.utc).timestamp()
