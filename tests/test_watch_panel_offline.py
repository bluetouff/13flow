"""Offline contract tests. No network, external credentials or live databases."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import hashlib
import json

import pytest

from smartmoney.api import create_app
from smartmoney.api_signals import confluence_payload
from smartmoney.confluence_cache import current_inputs
from smartmoney.db import Store
from smartmoney.forms4 import parse_form4
from smartmoney.sample_confluence import sample_signals
from smartmoney.watch_metrics import calculate, officers, portfolio, quarters
from smartmoney.watch_reference import load_reference
from smartmoney.watch_store import refresh
from tests.test_db_offline import AAPL, MSFT, _save

CIK = "0000000001"
PERIODS = quarters("2026-03-31")


def seed(path):
    with Store(str(path)) as store:
        for i, q in enumerate(reversed(PERIODS)):
            _save(store, CIK, "Fund One", "One", f"{CIK}-26-{i:06d}", "13F-HR", q, q,
                  [("Apple", AAPL, 1000 + i * 10, 100 + i, ""), ("Microsoft", MSFT, 2000, 100, "")])
        store.apply_resolution(AAPL, "AAPL", None, "test", 1)
        store.apply_resolution(MSFT, "MSFT", None, "test", 1)


def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "1")
    monkeypatch.delenv("SMARTMONEY_DEMO", raising=False)
    return create_app(str(tmp_path / "market.db")).test_client()


def page(api):
    manifest = api.get("/api/watch/v1/panel")
    assert manifest.status_code == 200, manifest.json
    digest, = manifest.json["pages"]
    result = api.get("/api/watch/v1/panel?page=" + digest)
    assert hashlib.sha256(result.data).hexdigest() == digest
    return result.json


def test_read_only_incremental_and_independent(tmp_path, monkeypatch):
    # Freeze only the response clock; persisted event times must remain identical.
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: "2026-05-01T00:00:00+00:00")
    path = tmp_path / "market.db"
    seed(path)
    api = client(tmp_path, monkeypatch)
    assert api.get("/api/watch/v1/panel").status_code == 503
    assert not (tmp_path / "watch-v1.db").exists()
    routes = ("/api/events/filings", "/api/stocks/AAPL")
    before = [api.get(route).json for route in routes]
    fingerprint = hashlib.sha256(path.read_bytes()).digest()
    assert refresh(path, tmp_path)["loaded"] == 5
    assert refresh(path, tmp_path)["loaded"] == 0
    rows = page(api)
    assert rows["AAPL"]["managers"][0]["streak"] == 4
    assert rows["MSFT"]["holds"] == 1
    assert len(rows["AAPL"]["history"]) == 1
    assert [api.get(route).json for route in routes] == before
    assert all(value and "error" not in value for value in before)
    assert hashlib.sha256(path.read_bytes()).digest() == fingerprint
    assert api.get("/api/watch/v1/panel?tickers=AAPL").status_code == 400
    assert api.get("/api/watch/v1/panel?page=../../").status_code == 400
    assert api.post("/api/watch/v1/panel").status_code == 405

    with Store(str(path)) as store:
        _save(store, CIK, "Fund One", "One", CIK + "-26-000005", "13F-HR/A",
              "2026-05-01", PERIODS[0], [("Apple", AAPL, 990, 98, ""), ("Microsoft", MSFT, 2000, 100, "")],
              amendment_type="RESTATEMENT", amendment_number=1)
        store.apply_resolution(AAPL, "AAPL", None, "test", 1)
        store.apply_resolution(MSFT, "MSFT", None, "test", 1)
    assert api.get("/api/watch/v1/panel").status_code == 503
    assert refresh(path, tmp_path)["loaded"] == 1
    revised = page(api)["AAPL"]
    assert revised["trims"] == 1 and revised["managers"][0]["streak"] == 0
    assert "amendment" in revised["history"][0]["reasons"]
    assert len(revised["history"]) == 2

    def fail(*args):
        raise ValueError("publication failed")
    monkeypatch.setattr("smartmoney.watch_store._publish", fail)
    with pytest.raises(ValueError, match="publication failed"):
        refresh(path, tmp_path)
    assert page(api)["AAPL"] == revised


@pytest.mark.parametrize("single", [True, False], ids=["one-fund", "all-funds"])
def test_sync_publishes_panel_at_the_new_journal_head(tmp_path, monkeypatch, single):
    import run
    from smartmoney.edgar import Filing
    from smartmoney.portfolio import build_portfolio
    from smartmoney.parser import parse_info_table
    from smartmoney.registry import Fund
    from tests.test_offline import _table

    path = tmp_path / "market.db"
    seed(path)
    api = client(tmp_path, monkeypatch)
    before = refresh(path, tmp_path)
    fund = Fund("Fund One", "One", CIK, "Fund One")
    monkeypatch.setattr(run, "SUPERINVESTORS", [fund])
    monkeypatch.setattr(run, "by_label", lambda label: fund if label == fund.label else None)
    monkeypatch.setenv("SEC_UA", "fixture test@example.com")
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: pytest.fail("unexpected request"))

    amendment = Filing(CIK, CIK + "-26-000005", "13F-HR/A", "2026-05-01", PERIODS[0],
                       "primary_doc.xml", amendment_type="RESTATEMENT", amendment_number=1)
    monkeypatch.setattr(run.EdgarClient, "list_13f_filings", lambda *a, **k: [amendment])

    def portfolio(tracker, target, filing):
        assert target == fund and filing == amendment
        rows = [("Apple", AAPL, 990, 98, ""), ("Microsoft", MSFT, 2000, 100, "")]
        pf = build_portfolio(CIK, fund.label, PERIODS[0], filing.form, parse_info_table(_table(rows)))
        pf.positions[AAPL, ""].ticker = "AAPL"
        pf.positions[MSFT, ""].ticker = "MSFT"
        return pf

    monkeypatch.setattr(run.Tracker, "portfolio_for_filing", portfolio)
    args = ["--sync", fund.label] if single else ["--sync-all"]
    monkeypatch.setattr(run.sys, "argv", ["run.py", "--db", str(path), *args])
    run.main()
    journal = api.get("/api/events/filings?limit=1").json
    manifest = api.get("/api/watch/v1/panel")
    assert journal["head"] > before["head"]
    assert manifest.status_code == 200
    assert (manifest.json["stream"], manifest.json["head"]) == (journal["stream_id"], journal["head"])
    assert page(api)["AAPL"]["trims"] == 1


def test_v2_lossless_private_fields_and_corrupt_pages(tmp_path, monkeypatch):
    import sqlite3
    from smartmoney.watch_store import expand_row
    from deploy.check_public_output import contains_private_details
    path = tmp_path / "market.db"
    seed(path)
    http = client(tmp_path, monkeypatch)
    refresh(path, tmp_path)
    route = "/api/watch/v2/panel"
    legacy = http.get("/api/watch/v1/panel").json
    meta = http.get(route).json
    assert "compact" not in legacy and "sources" not in legacy
    assert meta["schema"] == "13flow/watch-panel/v2"
    assert all(meta[k] == legacy[k] for k in legacy if k not in ("pages", "schema"))
    assert len(meta["sources"]) == meta["funds"] == 1
    digest, = meta["pages"]
    new = http.get(route + "?page=" + digest)
    assert hashlib.sha256(new.data).hexdigest() == digest
    assert {k: expand_row(v, meta["sources"]) for k, v in new.json.items()} == page(http)
    assert not contains_private_details(new.text + json.dumps(meta))
    assert not any({"pDates", "panel", "expired"} & set(v) for v in new.json.values())
    assert http.get(route + "?tickers=AAPL").status_code == 400
    assert http.get(route + "?page=" + legacy["pages"][0]).status_code == 503
    assert http.get(route + "?page=" + digest + "&page=" + digest).status_code == 400
    with sqlite3.connect(tmp_path / "watch-v1.db") as db:
        db.execute("UPDATE pages SET payload='{}' WHERE digest=?", (digest,))
    assert http.get(route + "?page=" + digest).status_code == 503
    refresh(path, tmp_path)
    assert http.get(route + "?page=" + digest).data == new.data


def test_v2_when_legacy_budget_exhausted_and_atomic_rollback(tmp_path, monkeypatch):
    from smartmoney import watch_store
    path = tmp_path / "market.db"
    seed(path)
    http = client(tmp_path, monkeypatch)
    refresh(path, tmp_path)
    v1, v2 = "/api/watch/v1/panel", "/api/watch/v2/panel"
    legacy = page(http)
    manifest = http.get(v2).json
    key, = manifest["pages"]
    packed = http.get(v2 + "?page=" + key).data
    monkeypatch.setattr(watch_store, "PAGE_LIMIT", 1)
    monkeypatch.setattr(watch_store, "PAGE_BYTES", len(packed))
    refresh(path, tmp_path)
    assert http.get(v1).status_code == 503
    current = http.get(v2).json
    assert current["pages"] == [key]
    assert {k: watch_store.expand_row(row, current["sources"])
            for k, row in json.loads(packed).items()} == legacy
    monkeypatch.setattr(watch_store, "PAGE_BYTES", len(packed) - 1)
    with pytest.raises(OverflowError, match="budget"):
        refresh(path, tmp_path)
    assert http.get(v2).json == current
    assert http.get(v2 + "?page=" + key).data == packed


def test_expired_and_demo(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    seed(path)
    api = client(tmp_path, monkeypatch)
    refresh(path, tmp_path, now=datetime.now(timezone.utc) - timedelta(hours=37))
    assert api.get("/api/watch/v1/panel").status_code == 503
    assert api.get("/api/watch/v2/panel").status_code == 503
    refresh(path, tmp_path)
    monkeypatch.setenv("SMARTMONEY_DEMO", "1")
    assert create_app(str(path)).test_client().get("/api/watch/v1/panel").status_code == 503


def test_compact_full_universe_preserves_legacy(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    seed(path)
    api = client(tmp_path, monkeypatch)
    stamp = datetime.now(timezone.utc)
    signal = sample_signals()[0]
    signals = [replace(signal, ticker=f"X{i}") for i in range(2519)]
    signals[9] = replace(signal, ticker="BRK/B")
    payload = confluence_payload(signals, 90, metadata={
        "generated_at": stamp.isoformat(), "edgar_refresh_verified": True, "provider": "live_store_confluence",
        "effective_universe": "private-canary", "collection_policy": {"scan_min_funds": 2},
        "edgar_refresh": {"oldest_source_checked_at": stamp.isoformat(), "completed_at": stamp.isoformat(),
                          "issuers_checked": 2519, "issuers_requested": 2519, "issuer_failures": 0},
        "universe_coverage": {"report_date": PERIODS[0], "eligible_tickers": 2519,
                              "input_sha256": current_inputs(path)[1]}})
    cache = tmp_path / "confluence-90.json"
    payload["signals"][0]["insider"]["other_details"] = "excluded"
    cache.write_text(json.dumps(payload))
    response = api.get("/api/watch/v1/confluence")
    assert response.status_code == 200 and len(response.data) < 2_000_000
    compact = response.json
    assert "private-canary" not in response.get_data(as_text=True)
    assert "at least 2 tracked fund" in compact["metadata"]["effective_universe"]
    assert len(compact["signals"]) == 100
    assert compact["index"][9][0] == "BRK/B" and len(compact["index"][9]) == 7
    assert compact["index"][-1][0] == "X2518" and compact["kpis"] == payload["kpis"]
    assert "buyers" not in compact["signals"][0]["insider"]
    assert "other_details" not in compact["signals"][0]["insider"]
    original = api.get("/api/signals/confluence?window=90&min_score=0")
    assert original.status_code == 200 and len(original.json["signals"]) == 2519
    payload["metadata"]["edgar_refresh"]["issuer_failures"] = 1
    cache.write_text(json.dumps(payload))
    assert api.get("/api/watch/v1/confluence").status_code == 503
    payload["metadata"]["edgar_refresh"]["issuer_failures"] = 0
    payload["metadata"]["edgar_refresh"]["oldest_source_checked_at"] = (stamp - timedelta(hours=27)).isoformat()
    cache.write_text(json.dumps(payload))
    assert api.get("/api/watch/v1/confluence").status_code == 503
    assert api.get("/api/signals/confluence?window=90&min_score=0").status_code == 200


def holding(cik, amounts, symbol="TST"):
    return {period: {"positions": {AAPL: [symbol, amount, 10 * amount, .05, True]} if amount else {},
                     "name": cik, "accession": cik + "-26-000001", "filed": period, "amended": False}
            for period, amount in zip(PERIODS, amounts) if amount is not None}


def test_comparable_cohort_and_split_boundary():
    panel = {str(i): holding(str(i), path) for i, path in enumerate([
        [120, 110, 100, 90, 80], [50, 0, 0, 0], [0, 100], [100, 120, None, 130],
        [201, 200, 190], [42, None, 12], [200, 190, 180, 170]])}
    rows, segments = calculate(panel, PERIODS)
    row = rows["TST"]
    assert [row[k] for k in ("entries", "exits", "adds", "trims", "holds")] == [1, 1, 2, 1, 1]
    assert [m["streak"] for m in row["managers"]] == [4, 0, 0, 0, 0, 3]
    assert row["trendFunds"] == 3 and row["trend"][1]["holders"] == 2
    assert row["concentration"] == {"holders": 5, "topTen": 5, "topThreePct": round(52100 / 671, 4), "medianPct": 5}
    assert segments == {"all": [1, 0, 0], "exSeven": [1, 0, 0]}
    assert not calculate(panel, PERIODS, {"TST": {"splits": [PERIODS[0]]}})[0]
    panel["0"][PERIODS[0]]["positions"][AAPL][1] = 220
    assert not calculate(panel, PERIODS)[0]
    panel["0"][PERIODS[0]]["positions"][AAPL][0] = "OTHER"
    assert not calculate(panel, PERIODS, {"TST": {"splits": []}})[0]


def form(owner, day, *, kind="4", code="P", side="A"):
    return parse_form4(f"""<ownershipDocument><documentType>{kind}</documentType>
      <periodOfReport>{day}</periodOfReport><issuer><issuerCik>1</issuerCik></issuer>
      <reportingOwner><rptOwnerCik>{owner}</rptOwnerCik><isOfficer>1</isOfficer></reportingOwner>
      <nonDerivativeTransaction><transactionDate><value>{day}</value></transactionDate>
      <transactionCoding><transactionCode>{code}</transactionCode></transactionCoding>
      <transactionAmounts><transactionShares><value>50</value></transactionShares>
      <transactionAcquiredDisposedCode><value>{side}</value></transactionAcquiredDisposedCode>
      </transactionAmounts></nonDerivativeTransaction></ownershipDocument>""",
      accession=f"0000000001-26-{owner:06d}", filing_date=day)


def test_two_officers_strict_chronology_and_identity():
    forms = [form(1, "2026-05-01"), form(2, "2026-05-02"), form(2, "2026-05-02"),
             form(3, "2026-05-31"), form(4, "2026-06-01"), form(5, "2026-05-09", kind="4/A"),
             form(6, "2026-05-10", side=""), form(7, "2026-05-08", code="S"),
             replace(form(8, "2026-05-21"), is_officer=False), replace(form(9, "2026-05-23"), issuer_cik="0000000009")]
    result = officers(forms, "2026-05-01T10:00:00+00:00", "2026-06-05T00:00:00+00:00", CIK)
    assert result["count"] == 2 and [x["trade"] for x in result["proof"]] == ["2026-05-02", "2026-05-31"]


def test_amendment_prevents_stale_owner_confirmation():
    items = [form(1, "2026-05-10"), form(2, "2026-05-11"), form(1, "2026-05-20", kind="4/A")]
    evidence = officers(items, "2026-05-01T10:00:00+00:00", "2026-05-24T00:00:00+00:00", CIK)
    assert evidence["count"] == 1


def test_bad_quantity_excludes_symbol_without_synthetic_exit():
    fund = holding(CIK, [100, 110])
    fund[PERIODS[0]]["positions"] = portfolio([
        {"ticker": "TST", "cusip": AAPL, "shares": 0, "weight": 0, "value_usd": 0}])
    assert not calculate({CIK: fund}, PERIODS)[0]


def test_dated_reference_buckets_and_coverage(tmp_path):
    path = tmp_path / "watch-reference.json"
    detail = {"ticker": "AAPL", "sic_description": "Example sector", "currency_name": "usd", "market_cap": 2e9}
    data = {"asOf": PERIODS[0], "from": PERIODS[-1], "symbols": {
        "AAPL": {"overview": detail, "splits": {"status": "OK", "results": []}}}}
    path.write_text(json.dumps(data))
    ref = load_reference(path, PERIODS)
    rows, segments = calculate({CIK: holding(CIK, [120, 110], "AAPL")}, PERIODS, ref)
    assert rows["AAPL"]["splitsChecked"] is True
    assert segments == {"all": [1, 0, 0], "sector/Example sector": [1, 0, 0], "size/mid": [1, 0, 0]}
    assert load_reference(path, quarters("2025-12-31")) == {}
    data["symbols"]["AAPL"]["splits"]["next_url"] = "unused"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_reference(path, PERIODS)


def test_confirmations_reuse_checked_forms_and_new_timestamps_are_not_new_events(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    seed(path)
    api = client(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=8)
    refresh(path, tmp_path, now=start)
    forms = [form(i, (start + timedelta(days=i)).date().isoformat()) for i in [3, 5]]
    provider = SimpleNamespace(_prepared_filings={}, _issuer_ciks={"AAPL": CIK}, _as_of=now.date())
    payload = {"metadata": {"universe_coverage": {"report_date": PERIODS[0],
                                                   "input_sha256": current_inputs(path)[1]}},
               "signals": [{"ticker": "AAPL", "quadrant": "conviction", "score": 65}]}
    for hours in [1, 0]:
        checked = now - timedelta(hours=hours)
        provider._prepared_filings[CIK] = (180, forms, checked.isoformat(), [])
        refresh(path, tmp_path, now=checked, provider=provider, confluence=payload)
    row = page(api)["AAPL"]
    assert row["purchases"]["count"] == 2 and row["purchases"]["checkedAt"] == now.isoformat()
    assert row["purchases"]["anchor"] == start.isoformat()
    assert len(row["history"]) == 2 and "officers" in row["history"][0]["reasons"]
    assert row["history"][0]["sources"][0]["accession"] == forms[0].accession


def test_resolution_without_new_filing_is_seen(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    seed(path)
    api = client(tmp_path, monkeypatch)
    with Store(str(path)) as store:
        store.conn.execute("UPDATE holdings SET ticker=NULL WHERE cusip=?", (MSFT,))
    refresh(path, tmp_path)
    assert set(page(api)) == {"AAPL"}
    with Store(str(path)) as store:
        store.apply_resolution(MSFT, "MSFT", None, "test", 1)
    assert refresh(path, tmp_path)["loaded"] == 5
    assert refresh(path, tmp_path)["loaded"] == 0
    assert set(page(api)) == {"AAPL", "MSFT"}


def test_addition_checks_only_missing_symbols_and_preserves_split_dates(tmp_path, monkeypatch):
    from smartmoney import watch_reference
    path = tmp_path / "watch-reference.json"
    path.write_text(json.dumps({"asOf": PERIODS[0], "from": PERIODS[-1], "symbols": {
        "AAPL": {"overview": {"ticker": "AAPL", "sic_description": "Computers"}}}}))
    missing = {"LEN/B", "AAPL"}
    universe = missing | {"MSFT"}
    monkeypatch.delenv("MASSIVE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="required"):
        watch_reference.check_expansion(path, PERIODS, missing, universe)
    with pytest.raises(ValueError, match="Ambiguous"):
        watch_reference.check_expansion(path, PERIODS, missing, universe | {"LEN.B"})
    monkeypatch.setenv("MASSIVE_API_KEY", "fixture")
    calls = []
    events = [{"ticker": "LEN.B", "execution_date": PERIODS[0]},
              {"ticker": "MSFT", "execution_date": PERIODS[1]}]
    def get(route, params, key):
        assert route == "/stocks/v1/splits"
        assert params == {"limit": 5000, "execution_date.gte": "2025-04-01", "execution_date.lte": PERIODS[0]}
        calls.append(route)
        return reply
    monkeypatch.setattr(watch_reference, "_get", get)
    initial = path.read_bytes()
    for reply in (None, {"status": "OK", "results": []},
                  {"status": "OK", "results": events, "next_url": "pending"},
                  {"status": "OK", "results": [{"ticker": "AAPL", "execution_date": PERIODS[-1]}]}):
        with pytest.raises(ValueError):
            watch_reference.check_expansion(path, PERIODS, missing, universe)
        assert path.read_bytes() == initial
    calls.clear()
    reply = {"status": "OK", "results": events}
    for _ in range(2):
        watch_reference.check_expansion(path, PERIODS, missing, universe)
    assert len(calls) == 1
    assert load_reference(path, PERIODS) == {
        "LEN/B": {"splits": [PERIODS[0]]}, "AAPL": {"splits": [], "sector": "Computers"}}


def test_reference_collector_resumes_without_recording_provider_payload(tmp_path, monkeypatch):
    from smartmoney import watch_reference
    path = tmp_path / "market.db"
    seed(path)
    refresh(path, tmp_path)
    monkeypatch.setenv("MASSIVE_API_KEY", "fixture")
    monkeypatch.setattr(watch_reference.time, "sleep", lambda delay: None)
    calls = []

    def get(endpoint, params, key):
        calls.append(endpoint)
        if endpoint.endswith("/MSFT"):
            raise ValueError("provider unavailable")
        if endpoint.endswith("/AAPL"):
            assert params == {"date": PERIODS[0]}
            return {"results": {"ticker": "AAPL", "market_cap": 1e10, "currency_name": "usd",
                                "sic_description": "Example sector", "unrelated": "omit-this"}}
        assert params["ticker"] == "AAPL"
        return {"results": [{"execution_date": "2023-02-01", "ticker": "AAPL"}]}

    monkeypatch.setattr(watch_reference, "_get", get)
    with pytest.raises(ValueError, match="provider unavailable"):
        watch_reference.collect(tmp_path, 2)
    ref = tmp_path / "watch-reference.json"
    assert "omit-this" not in ref.read_text()
    assert load_reference(ref, PERIODS)["AAPL"]["splits"] == []
    with pytest.raises(ValueError):
        watch_reference.collect(tmp_path, 1)
    assert calls == ["/v3/reference/tickers/AAPL", "/stocks/v1/splits",
                     "/v3/reference/tickers/MSFT", "/v3/reference/tickers/MSFT"]
    with pytest.raises(ValueError):
        watch_reference.collect(tmp_path, 101)


def test_precompute_uses_one_listing_for_all_windows_and_watch(tmp_path, monkeypatch):
    import run
    from smartmoney.api import _StoreConfluence
    from smartmoney.forms4 import Form4Client

    path = tmp_path / "market.db"
    seed(path)
    api = client(tmp_path, monkeypatch)
    refresh(path, tmp_path, now=datetime.now(timezone.utc) - timedelta(days=2))
    monkeypatch.setenv("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "1")
    calls = []

    def index(provider):
        provider._issuer_ciks = {"AAPL": CIK}
        return provider._issuer_ciks

    def listed(client, cik, **kwargs):
        calls.append(cik)
        return []

    monkeypatch.setattr(_StoreConfluence, "_issuer_index", index)
    monkeypatch.setattr(Form4Client, "list_form4_accessions", listed)
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: pytest.fail("unexpected request"))
    assert run.cmd_confluence(str(path), "fixture test@example.com", [30, 90, 180]) == 0
    for days in (30, 90, 180):
        assert api.get(f"/api/signals/confluence?window={days}").json["kpis"]["n_signals"] == 1
    assert api.get("/api/watch/v1/confluence").json["index"][0][0] == "AAPL"
    assert page(api)["AAPL"]["purchases"]["count"] == 0
    assert calls == [CIK]
    monkeypatch.setenv("SMARTMONEY_CONFLUENCE_DEMO", "1")
    demo = create_app(str(path)).test_client()
    assert demo.get("/api/watch/v1/confluence").status_code == 503
    assert demo.get("/api/watch/v1/panel").status_code == 503
