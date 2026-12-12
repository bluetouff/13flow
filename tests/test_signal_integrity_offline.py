"""Cross-surface invariants: raw disclosures are not always signal inputs."""
import pytest

from smartmoney import quality_release
from smartmoney.api import create_app
from smartmoney.db import Store
from smartmoney.diff import diff_portfolios
from smartmoney.edgar import Filing
from smartmoney.filing_checks import _outliers
from smartmoney.parser import parse_info_table
from smartmoney.quality import data_quality_report, quality_gate_report
from smartmoney.registry import ARCHIVES, active_ciks, by_label
from tests.test_db_offline import AAPL, KO, MSFT, _save
from tests.test_offline import _table
from tests.test_repair_offline import document

EMINENCE = "0001107310"
BAUPOST = "0001061768"
DUQUESNE = "0001536411"
PEERS = ["0001067983", "0001350694", "0001167483"]
DATES = ["2026-03-31", "2026-06-30", "2026-09-30", "2026-12-31"]


def save(store, cik, period, amount=100_000, rows=None):
    if rows is None:
        rows = [("Test security", symbol, amount, 10, "") for symbol in (AAPL, KO, MSFT)]
    return _save(store, cik, "Fund " + cik, "Test", f"{cik}-26-{period:06d}",
                 "13F-HR", DATES[period-1], DATES[period-1], rows)


def http(path, monkeypatch):
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "1")
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(path.parent))
    return create_app(str(path), secure_cookies=False, open_mode=True).test_client()


@pytest.mark.parametrize("bad", ["", "NaN", "inf", "1,23", "1e10", "-5", "1 00"])
def test_invalid_13f_quantities_are_not_zeroes(bad):
    for value, shares in ((bad, 10), (100, bad)):
        with pytest.raises(ValueError):
            parse_info_table(_table([("Security", AAPL, value, shares, "")]))


def test_placeholder_does_not_create_entry_exits_or_aum(tmp_path, monkeypatch):
    db = tmp_path / "market.db"
    with Store(str(db)) as s:
        save(s, EMINENCE, 1)
        empty = save(s, EMINENCE, 2, rows=[("Placeholder", "000000000", 0, 0, "")])
        assert not empty.positions
        # A legacy, already imported sentinel must be ignored, not deleted.
        s.conn.execute("INSERT INTO holdings(accession,cusip,value_usd,shares,weight) VALUES(?,?,0,0,0)",
                       (EMINENCE + "-26-000002", "000000000"))
        s.conn.execute("UPDATE filings SET n_positions=1 WHERE report_date=?", (DATES[1],))
        assert not s.load_portfolio(EMINENCE).positions
        assert s.conn.execute("SELECT COUNT(*) FROM holdings WHERE cusip='000000000'").fetchone()[0] == 1
        assert s.consensus_holdings(DATES[1], 1) == []
    c = http(db, monkeypatch)
    d = c.get("/api/fund/" + EMINENCE).get_json()
    assert d["portfolio_status"] == d["moves_status"] == "no_usable_holdings"
    assert not any(d["moves"].values()) and d["positions"] == [] and d["aum"] is None
    assert b"valuation unavailable" in c.get("/funds/" + EMINENCE).data
    assert c.get("/api/funds").get_json()[0]["aum"] is None
    with Store(str(db)) as s:
        save(s, EMINENCE, 3)
        issue = data_quality_report(s)["portfolio_warnings"][0]
        assert issue["affects_current_quarter"] and issue["event_quarter"] == DATES[1]
        assert not quality_gate_report(s)["trusted_ciks"]
    assert c.get("/api/fund/" + EMINENCE).get_json()["moves_status"] == "no_usable_holdings"
    with Store(str(db)) as s:
        save(s, EMINENCE, 4)
        assert not data_quality_report(s)["portfolio_warnings"][0]["affects_current_quarter"]
        assert quality_gate_report(s)["comparable_ciks"] == [EMINENCE]


@pytest.mark.parametrize("gap", [False, True])
def test_first_report_and_missing_previous_quarter_cannot_generate_trades(tmp_path, monkeypatch, gap):
    db = tmp_path / "market.db"
    with Store(str(db)) as s:
        if gap:
            save(s, EMINENCE, 1, rows=[("Other", KO, 500, 5, "")])
        save(s, EMINENCE, 3, rows=[("Apple", AAPL, 500, 5, "")])
        s.conn.execute("UPDATE holdings SET ticker='AAPL' WHERE cusip=?", (AAPL,))
        gate = quality_gate_report(s)
        assert not gate["comparable_ciks"]
        assert gate["trusted_ciks"] == ([] if gap else [EMINENCE])
    c = http(db, monkeypatch)
    d = c.get("/api/fund/" + EMINENCE).get_json()
    assert d["moves_status"] == "missing_comparison_quarter" and not any(d["moves"].values())
    stock = c.get("/api/stocks/AAPL").get_json()
    assert stock["movements"] == [] and stock["holder_count"] == int(not gap)
    assert c.get("/api/consensus/buys?min_funds=1").get_json()["rows"] == []
    for item in c.get("/api/watchlist/discover").get_json()["items"]:
        assert not item["movement_summary"]["new_positions"]


@pytest.mark.parametrize(("amount", "direction"), [(100, "lower"), (100_000_000, "higher")])
def test_corroborated_unit_error_blocks_two_windows_without_rescaling(tmp_path, monkeypatch, amount, direction):
    db = tmp_path / "market.db"
    with Store(str(db)) as s:
        save(s, BAUPOST, 2, amount)
        for peer in PEERS[:2]:
            save(s, peer, 2)
        assert not quality_gate_report(s)["excluded_ciks"]
        save(s, PEERS[2], 2)
        assert s.load_portfolio(BAUPOST).total_value == 3 * amount
        assert s.fund_value_timeline(BAUPOST)[-1]["total_value"] is None
        assert all(r["n_funds"] == 3 for r in s.consensus_holdings(DATES[1], 1))
        assert not s.conviction_timeline(BAUPOST, AAPL)
        report = data_quality_report(s, include_gate=True)
        assert report["quality_gate"]["excluded_ciks"] == [BAUPOST]
        issue, = report["portfolio_warnings"]
        assert (issue["type"], issue["direction"], issue["divergent"]) == ("unit_mismatch", direction, 3)
    c = http(db, monkeypatch)
    d = c.get("/api/fund/" + BAUPOST).get_json()
    assert d["aum"] is None and d["portfolio_status"] == "unit_mismatch" and d["positions"] == []
    artifact = c.get("/api/trust-artifact").get_json()
    assert {r["fund_count"] for r in artifact["rows"]} == {3}
    with Store(str(db)) as s:
        save(s, BAUPOST, 3)
        assert BAUPOST in quality_gate_report(s)["excluded_ciks"]
        save(s, BAUPOST, 4)
        assert BAUPOST in quality_gate_report(s)["comparable_ciks"]
        assert data_quality_report(s)["summary"]["historical_review_items"] == 1
        save(s, BAUPOST, 2)
        assert not data_quality_report(s)["portfolio_warnings"]
        assert s.load_portfolio(BAUPOST, DATES[1]).availability == "available"


def test_unit_evidence_requires_a_consistent_direction_and_80_percent():
    rows = [(p, symbol, 100000, 10) for p in PEERS for symbol in "ABCDE"]
    suspect = [(BAUPOST, symbol, 100, 10) for symbol in "ABC"]
    assert not list(_outliers(rows + suspect + [(BAUPOST, "D", 1e8, 10)]))
    suspect.append((BAUPOST, "E", 100, 10))
    assert list(_outliers(rows + suspect + [(BAUPOST, "D", 1e8, 10)])) == [(BAUPOST, "lower", 4, 5)]


def test_release_is_repeatable_and_keeps_archived_managers_separate(tmp_path, monkeypatch):
    db = tmp_path / "market.db"
    parent = quality_release.PARENT
    assert by_label("Pershing Square").cik.zfill(10) == parent
    assert parent in active_ciks() and set(ARCHIVES).isdisjoint(active_ciks())
    filings = [Filing(parent, *r, "primary_doc.xml") for r in quality_release.REPORTS]
    sources = {f.accession: document(f, symbol, value) for f, symbol, value in
               zip(filings, [AAPL, KO, "123456789"], [100, 200, 400])}

    class Offline:
        def get_text(self, url):
            return sources[url.split("/")[-1].removesuffix(".txt")]

    with Store(str(db)) as s:
        for archived in ARCHIVES:
            save(s, archived, 1)
        save(s, EMINENCE, 3, rows=[])
        for peer in PEERS:
            save(s, peer, 3)
        save(s, DUQUESNE, 3, 100)
        save(s, BAUPOST, 3, 100)
        result = quality_release.prepare(s, Offline())
        assert result == quality_release.prepare(s, Offline())
        baseline = s.load_portfolio(parent, DATES[1])
        assert baseline.total_value == 300 and len(baseline.source_accessions) == 2
        assert s.load_portfolio(parent).total_value == 400
        assert not diff_portfolios(s.load_portfolio("0001336528"), baseline).changes
    c = http(db, monkeypatch)
    q = c.get("/api/data-quality").get_json()
    assert {r["cik"] for r in q["reporting_changes"]} == set(ARCHIVES)
    assert parent in q["quality_gate"]["comparable_ciks"]
    assert {r["window_days"] for r in q["confluence_caches"]} == {30, 90, 180}
    assert all(r["status"] == "unavailable" for r in q["confluence_caches"])
    assert set(ARCHIVES).isdisjoint(f["cik"] for f in c.get("/api/funds").get_json())
    assert b"/funds/0002026053" in c.get("/funds/0001336528").data
    with Store(str(db)) as s:
        save(s, BAUPOST, 3)
        with pytest.raises(ValueError, match="reporting perimeter"):
            quality_release.prepare(s, Offline())


def test_archived_only_snapshot_has_no_active_fallback(tmp_path, monkeypatch):
    db = tmp_path / "market.db"
    with Store(str(db)) as s:
        save(s, "0000949509", 3)
        assert not quality_gate_report(s, active_ciks=set())["funds"]
    c = http(db, monkeypatch)
    assert c.get("/api/funds").get_json() == []
    assert not c.get("/api/data-quality").get_json()["quality_gate"]["trusted_ciks"]
    assert c.get("/api/fund/0000949509").get_json()["archive"]["reason"] == "multiple_managers"


def test_display_threshold_does_not_change_eligibility(tmp_path):
    with Store(str(tmp_path / "market.db")) as s:
        save(s, EMINENCE, 1)
        save(s, EMINENCE, 2, 100_000_000)
        filtered = data_quality_report(s, aum_jump_threshold=2000, include_gate=True)
        assert not filtered["warnings"]
        assert filtered["quality_gate"] == quality_gate_report(s)
        assert filtered["quality_gate"]["excluded_ciks"] == [EMINENCE]
