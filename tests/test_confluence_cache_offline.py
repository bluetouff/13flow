"""Cache provenance must reflect completed EDGAR work, not a later HTTP read."""
import gzip
import json
import hashlib
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from flask import Flask

import run
from smartmoney import api
from smartmoney.api import _StoreConfluence, _sec_issuer_symbol
from smartmoney.api_signals import (
    ConfluenceUnavailable, UnconfiguredConfluenceProvider,
    confluence_cache_metadata, make_signals_blueprint,
)
from smartmoney.crosssignal import InstitutionalSignal
from smartmoney.confluence_cache import cache_statuses, current_inputs
from smartmoney.forms4 import Form4Client, parse_form4
from smartmoney.db import Store
from smartmoney.sample_confluence import sample_signals
from tests.test_db_offline import _save
from tests.test_forms4_offline import CEO_BUY_XML


NOW = datetime(2026, 10, 3, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("age_hours,status,verified", [(1, "fresh", True), (26, "fresh", True), (27, "stale", False)])
def test_cache_attestation_expires_without_changing_its_calculation_time(age_hours, status, verified):
    generated = (NOW - timedelta(hours=age_hours)).isoformat()
    payload = {"generated_at": generated, "metadata": {"edgar_refresh_verified": True}}
    health = confluence_cache_metadata(payload, now=NOW)
    assert health["cache_status"] == status
    assert health["edgar_refresh_verified"] is verified
    assert health["cache_age_seconds"] == age_hours * 3600
    assert payload["generated_at"] == generated


@pytest.mark.parametrize("generated", [None, "bad date", "2026-10-03T10:00:00", (NOW + timedelta(hours=1)).isoformat()])
def test_undated_invalid_or_future_cache_never_gets_a_freshness_attestation(generated):
    health = confluence_cache_metadata({"generated_at": generated, "metadata": {"edgar_refresh_verified": True}}, now=NOW)
    assert health["cache_status"] == "unknown"
    assert health["cache_age_seconds"] is None
    assert health["edgar_refresh_verified"] is False


def test_legacy_cache_without_scope_is_not_served_or_rewritten(tmp_path):
    original = {"metadata": {}, "signals": [{"ticker": "FIXTURE", "score": 12}], "kpis": {"n_signals": 1}}
    path = tmp_path / "confluence-90.json"
    path.write_text(json.dumps(original))
    before = path.read_bytes()
    app = Flask(__name__)
    app.register_blueprint(make_signals_blueprint(UnconfiguredConfluenceProvider(), cache_dir=tmp_path))
    response = app.test_client().get("/api/signals/confluence?window=90")
    assert response.status_code == 503
    payload = response.get_json()
    assert "signals" not in payload
    assert payload["metadata"]["served_from_cache"] is False
    assert payload["metadata"]["cache_status"] == "unverified"
    assert payload["metadata"]["edgar_refresh_verified"] is False
    assert path.read_bytes() == before


def test_dashboard_compact_ranking_and_snapshot_bound_evidence(tmp_path, monkeypatch):
    from smartmoney import confluence_cache
    from tests.confluence_fixtures import dated_cache
    from tests.test_watch_panel_offline import seed, client, PERIODS

    db_path = tmp_path / "market.db"
    seed(db_path)
    http = client(tmp_path, monkeypatch)
    base = "/api/signals/confluence"
    signals = [
        {"ticker": ticker, "issuer_name": ticker + " company", "score": 99 - i / 10,
         "quadrant": "neutral", "quadrant_label": "Neutral", "x": i / 300, "y": -0.2,
         "institutional": {"funds_accumulating": 2, "fund_labels": ["First", "Second"]},
         "insider": {"n_buyers": 3, "buy_value_usd": 1234.56, "buyers": [{"role": "Executive"}]},
         "rationale": "Detailed evidence. " * 20}
        for i, ticker in enumerate([f"T{i}" for i in range(250)] + ["BRK/B"])
    ]
    payload = dated_cache(db_path, {"signals": signals})
    path = tmp_path / "confluence-90.json"
    path.write_text(json.dumps(payload))
    real_read = confluence_cache.read_cache
    reads = []

    def tracked_read(*args, **kwargs):
        reads.append(args[0])
        return real_read(*args, **kwargs)

    monkeypatch.setattr(confluence_cache, "read_cache", tracked_read)
    full = http.get(base)
    compact = http.get(base + "?view=summary")
    assert compact.status_code == 200 and compact.json["schema"] == "13flow/confluence-summary/v1"
    assert compact.json["metadata"]["universe_coverage"] == {"report_date": PERIODS[0]}
    assert compact.json["kpis"] == full.json["kpis"]
    assert compact.json["generated_at"] == full.json["generated_at"]
    assert [row[0] for row in compact.json["index"]] == [row["ticker"] for row in full.json["signals"]]
    assert compact.json["index"][-1] == [
        "BRK/B", "BRK/B company", "neutral", "Neutral", 74.0, 250 / 300, -0.2, 2, 3, 1234.56,
    ]
    assert len(compact.data) < len(full.data) / 4 and b"Detailed evidence" not in compact.data
    preview = http.get(base + "?view=preview")
    assert preview.status_code == 200 and preview.json == {
        **compact.json, "schema": "13flow/confluence-preview/v1", "index": compact.json["index"][:12],
    }
    assert len(preview.data) < len(compact.data) / 4
    assert b"Detailed evidence" not in preview.data
    preview_packed = http.get(base + "?view=preview", headers={"Accept-Encoding": "gzip"})
    assert preview_packed.content_encoding == "gzip" and "Accept-Encoding" in preview_packed.vary
    assert gzip.decompress(preview_packed.data) == preview.data
    for query in ("min_score=90", "ticker=T1", "revision=old", "view=summary"):
        assert http.get(base + "?view=preview&" + query).status_code == 400
    packed = http.get(base + "?view=summary", headers={"Accept-Encoding": "gzip"})
    assert "Accept-Encoding" in packed.vary and packed.content_encoding == "gzip"
    assert gzip.decompress(packed.data) == compact.data
    query = {"view": "detail", "window": 90, "ticker": "BRK/B", "revision": payload["generated_at"]}
    assert http.get(base, query_string=query).json == {
        "signal": signals[-1], "generated_at": payload["generated_at"], "window_days": 90,
    }
    assert http.get(base, query_string={**query, "ticker": "ABSENT"}).status_code == 404
    assert http.get(base, query_string={**query, "revision": ""}).status_code == 400
    assert http.get(base, headers={"Accept-Encoding": "gzip"}).content_encoding is None
    assert http.get(base + "?view=summary&min_score=90").json["kpis"]["n_signals"] == 91
    filtered = http.get(base + "?min_score=90").json
    assert filtered["signals"] == full.json["signals"][:91]
    assert http.get(base).json["kpis"] == full.json["kpis"]
    assert reads == [path], "all views and filters should reuse one file read"
    calls = []

    def enrich(snapshot):
        calls.append([row["ticker"] for row in snapshot["signals"]])
        return snapshot

    app = Flask(__name__)
    app.register_blueprint(make_signals_blueprint(UnconfiguredConfluenceProvider(), cache_dir=tmp_path,
                                                  db_path=db_path, cache_enricher=enrich))
    with app.test_client() as client:
        summary = client.get(base + "?view=summary").get_json()
        assert summary["index"] == compact.json["index"]
        assert calls == []
        assert client.get(base, query_string=query).get_json()["signal"] == signals[-1]
        assert calls == [["BRK/B"]]
    aged = datetime.fromisoformat(payload["generated_at"]) + timedelta(hours=27)
    with monkeypatch.context() as mp:
        mp.setattr(confluence_cache, "confluence_cache_metadata",
                   lambda receipt: confluence_cache_metadata(receipt, now=aged))
        stale = http.get(base + "?view=summary").get_json()
        assert stale["metadata"]["cache_status"] == "stale"
        assert stale["metadata"]["edgar_refresh_verified"] is False
        assert stale["index"] == compact.json["index"]
        stale_preview = http.get(base + "?view=preview").get_json()
        assert stale_preview == {
            **stale, "schema": "13flow/confluence-preview/v1", "index": stale["index"][:12],
        }
    assert http.get(base + "?view=summary").data == compact.data
    replacement = path.with_suffix(".next")
    replacement.write_text(json.dumps(dated_cache(db_path, {"signals": signals})))
    replacement.replace(path)
    assert http.get(base, query_string=query).status_code == 409
    legacy = dated_cache(db_path, {"signals": [{"ticker": "BRK/B", "score": 74.0}]})
    path.write_text(json.dumps(legacy))
    legacy_query = {**query, "revision": legacy["generated_at"]}
    assert http.get(base, query_string=legacy_query).json["signal"] == legacy["signals"][0]
    assert http.get(base + "?view=summary").status_code == 503
    path.write_text("{}")
    assert http.get(base + "?view=summary").status_code == 503
    assert http.get(base + "?view=preview").status_code == 503
    path.unlink()
    assert http.get(base, query_string=query).status_code == 503
    assert http.get(base + "?view=preview").status_code == 503


def test_confluence_preview_never_calls_live_provider():
    class NoLiveProvider:
        def confluence(self, window):
            pytest.fail("A preview must not trigger live ingestion")

    app = Flask(__name__)
    app.register_blueprint(make_signals_blueprint(NoLiveProvider()))
    response = app.test_client().get("/api/signals/confluence?view=preview&window=180")
    assert response.status_code == 503 and response.json["error"] == "confluence_unavailable"


def test_html_signal_lookup_preserves_first_match_and_api_case(tmp_path, monkeypatch):
    from tests.confluence_fixtures import dated_cache
    from tests.test_watch_panel_offline import seed, client

    db = tmp_path / "market.db"
    seed(db)
    rows = [{"ticker": "aapl", "rationale": "First match", "score": 0},
            {"ticker": "AAPL", "rationale": "Other match", "score": 1}]
    payload = dated_cache(db, {"signals": rows})
    payload["metadata"]["institutional_enrichment"] = {"quarters_ago": 0}
    (tmp_path / "confluence-90.json").write_text(json.dumps(payload))
    worker = client(tmp_path, monkeypatch)
    listing = worker.get("/signals").data
    assert listing.index(b"/signals/aapl") < listing.index(b"/signals/AAPL")
    assert b"First match" in worker.get("/signals/AaPl").data
    query = {"view": "detail", "ticker": "AAPL", "revision": payload["generated_at"]}
    assert worker.get("/api/signals/confluence", query_string=query).json["signal"] == rows[1]


def test_prewarmed_quality_and_all_views_recheck_age_and_replacement(tmp_path, monkeypatch):
    from smartmoney import confluence_cache
    from tests.confluence_fixtures import dated_cache
    from tests.test_watch_panel_offline import seed, client, refresh
    from smartmoney.api_signals import confluence_payload

    db = tmp_path / "market.db"
    seed(db)
    refresh(db, tmp_path)
    cache = tmp_path / "confluence-90.json"
    payload = dated_cache(db, confluence_payload(sample_signals(90), 90))
    payload["metadata"]["institutional_enrichment"] = {"quarters_ago": 0}
    payload["metadata"]["operator_policy"] = "private-canary"
    generated = datetime.fromisoformat(payload["generated_at"])
    oldest = generated - timedelta(hours=2)
    payload["metadata"]["edgar_refresh"]["oldest_source_checked_at"] = oldest.isoformat()
    cache.write_text(json.dumps(payload))
    worker = client(tmp_path, monkeypatch)
    base = "/api/signals/confluence"
    reads = []
    read = confluence_cache.read_cache

    def trace(path, **kw):
        if path == cache:
            reads.append(path)
        return read(path, **kw)

    monkeypatch.setattr(confluence_cache, "read_cache", trace)
    render = api.render_template
    renders = []

    def trace_directory(template, **context):
        if template == "directory.html" and context.get("kind") == "signals":
            renders.append(len(context["rows"]))
        return render(template, **context)

    monkeypatch.setattr(api, "render_template", trace_directory)
    assert worker.application.extensions["warm_public_market"]()
    assert reads == [cache]
    signal_count = len(payload["signals"])
    assert renders == [signal_count]
    ticker = payload["signals"][0]["ticker"]
    link = f'href="/signals/{ticker}"'.encode()
    detail = f"/signals/{ticker.lower()}"
    first = worker.get("/signals")
    assert link in first.data and first.cache_control.no_store
    assert b"private-canary" not in first.data
    monkeypatch.setattr(confluence_cache, "confluence_cache_metadata",
                        lambda receipt: confluence_cache_metadata(receipt, now=clock))
    for seconds, status in ((1, "fresh"), (86400, "fresh"), (86401, "stale")):
        clock = generated + timedelta(seconds=seconds)
        quality = worker.get("/api/data-quality").json
        assert quality["confluence_caches"][1]["status"] == status
        listing = worker.get("/signals")
        assert listing.headers["Content-Security-Policy"] != first.headers["Content-Security-Policy"]
        assert (link in listing.data) == (status == "fresh")
        assert worker.get(detail).status_code == (200 if status == "fresh" else 404)
        for suffix in ("", "?min_score=50", "?view=summary", "?view=summary&min_score=50"):
            response = worker.get(base + suffix)
            assert response.status_code == 200 and b"private-canary" not in response.data
            meta = response.json["metadata"]
            assert meta["cache_status"] == status
            assert meta["edgar_refresh_verified"] == (status == "fresh")
            if "summary" not in suffix:
                assert meta["cache_age_seconds"] == seconds
                assert meta["source_age_seconds"] == seconds + 7200
    assert reads == [cache] and renders == [signal_count, 0]
    clock = generated + timedelta(seconds=2)
    replacement = tmp_path / "next.json"
    payload["signals"][0]["issuer_name"] = 'Revised "issuer"'
    replacement.write_text(json.dumps(payload))
    replacement.replace(cache)
    assert worker.get(base).json["signals"] == payload["signals"]
    assert worker.get(base + "?view=summary").json["index"][0][1] == 'Revised "issuer"'
    assert b"Revised &#34;issuer&#34;" in worker.get("/signals").data
    assert renders == [signal_count, 0, signal_count]
    assert reads == [cache, cache]
    cache.unlink()
    assert worker.get(base).status_code == 503
    assert link not in worker.get("/signals").data
    assert worker.get(detail).status_code == 404
    assert worker.get("/api/data-quality").json["confluence_caches"][1]["status"] == "unavailable"


def test_cache_read_rejects_replaced_file_under_its_old_identity(tmp_path):
    from smartmoney.confluence_cache import read_cache, snapshot_stamp

    cache = tmp_path / "confluence-90.json"
    cache.write_text('{"revision": 1}')
    original = snapshot_stamp(cache)
    new = tmp_path / "next.json"
    new.write_text('{"revision": 2}')
    new.replace(cache)
    with pytest.raises(ValueError, match="snapshot changed"):
        read_cache(cache, stamp=original)
    assert read_cache(cache, stamp=snapshot_stamp(cache)) == {"revision": 2}


@pytest.mark.parametrize("change", ["new_fund", "same_accession", "baseline", "ticker", "policy", "registry"])
def test_changed_13f_inputs_retire_current_scores_and_schedule_refresh(tmp_path, monkeypatch, change):
    from tests.test_watch_panel_offline import seed, client, page, CIK, PERIODS
    from smartmoney.watch_store import refresh

    path = tmp_path / "market.db"
    seed(path)
    monkeypatch.setenv("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "1")
    monkeypatch.setenv("SMARTMONEY_CONFLUENCE_LIVE", "1")
    monkeypatch.setenv("SEC_UA", "fixture test@example.com")
    http = client(tmp_path, monkeypatch)
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: pytest.fail("unexpected request"))
    monkeypatch.setattr(Form4Client, "list_form4_accessions", lambda *a, **kw: [])
    # Watch needs the provider's original ticker index in addition to the lookup.
    def index(provider):
        provider._issuer_ciks = {"AAPL": CIK}
        return provider._issuer_ciks

    monkeypatch.setattr(_StoreConfluence, "_issuer_index", index)
    windows = (30, 90, 180)
    assert run.cmd_confluence(str(path), "fixture test@example.com", windows) == 0
    assert [item["status"] for item in cache_statuses(path, tmp_path)] == ["fresh"] * 3
    assert http.get("/api/watch/v1/confluence").status_code == 200
    assert page(http)["AAPL"]["signal"]
    assert b"/signals/AAPL" in http.get("/signals").data
    assert http.get("/signals/AAPL").status_code == 200
    assert http.get("/api/signals/confluence?window=90&min_score=100").json["signals"] == []
    assert http.get("/api/signals/confluence?window=45").status_code == 503
    assert http.get("/api/signals/confluence").json["metadata"]["universe_coverage"]["report_date"] == PERIODS[0]
    cached = http.get("/api/signals/confluence?view=summary")
    assert cached.status_code == 200
    query = {"view": "detail", "ticker": cached.json["index"][0][0], "revision": cached.json["generated_at"]}
    assert http.get("/api/signals/confluence", query_string=query).status_code == 200
    with Store(str(path)) as store:
        if change == "new_fund":
            for i, period in enumerate(PERIODS[:2]):
                _save(store, "0000000002", "Second", "PM", f"0000000002-26-{i:06d}", "13F-HR",
                      period, period, [("Apple", "037833100", 1000, 100 + i, "")])
        elif change == "policy":
            monkeypatch.setenv("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "2")
        elif change == "registry":
            monkeypatch.setattr(api, "active_ciks", lambda: {CIK})
        else:
            # Bypass the event journal, as happens with a ticker resolution.
            accession = store._accession_for(CIK, PERIODS[int(change == "baseline")])["accession"]
            if change == "ticker":
                store.conn.execute("UPDATE holdings SET ticker='OTHER' WHERE accession=? AND ticker='MSFT'",
                                   (accession,))
            else:
                store.conn.execute("UPDATE holdings SET shares=shares+1 WHERE accession=?", (accession,))
            store.conn.commit()
        # Also invalidate while pages are still in the WAL.
        assert http.get("/api/watch/v1/confluence").status_code == 503
        assert http.get("/api/signals/confluence?view=summary").status_code == 503
        assert http.get("/api/signals/confluence", query_string=query).status_code == 503
    assert http.get("/api/watch/v1/panel").status_code == 503
    refresh(path, tmp_path)
    rows = page(http)
    assert not any(row.get("signal") for row in rows.values())
    if change == "same_accession":
        assert rows["AAPL"]["managers"][0]["shares"] == 105
    if change == "ticker":
        assert "MSFT" not in rows
    assert http.get("/signals/AAPL").status_code == 404
    assert "Signals unavailable" in http.get("/signals").get_data(as_text=True)
    statuses = cache_statuses(path, tmp_path)
    assert [item["status"] for item in statuses] == ["scope_changed"] * 3
    for window in windows:
        response = http.get(f"/api/signals/confluence?window={window}")
        assert response.status_code == 503 and "signals" not in response.json
        assert response.json["metadata"]["edgar_refresh_verified"] is False
        assert response.json["metadata"]["cache_status"] == "scope_changed"
        assert http.get(f"/api/signals/confluence?view=summary&window={window}").status_code == 503
        assert http.get(f"/api/signals/confluence?view=preview&window={window}").status_code == 503
    calls = []
    monkeypatch.setattr(run, "_precompute_confluence", lambda *args, **kwargs: calls.append(args[2]))
    assert run.cmd_confluence(str(path), "fixture test@example.com", windows, if_due=True) == 0
    assert calls == [[180, 90, 30]]


def test_input_digest_is_memoized_for_unchanged_files_and_ignores_old_revisions(tmp_path, monkeypatch):
    from tests.test_watch_panel_offline import seed, CIK, PERIODS
    from smartmoney import confluence_cache

    path = tmp_path / "market.db"
    seed(path)
    calls = []
    hash_inputs = confluence_cache.input_sha256

    def observed(*args):
        calls.append(True)
        return hash_inputs(*args)

    monkeypatch.setattr(confluence_cache, "input_sha256", observed)
    original = current_inputs(path)
    assert current_inputs(path) == original and len(calls) == 1
    with Store(str(path)) as store:
        _save(store, CIK, "Fund One", "One", CIK + "-26-000005", "13F-HR/A",
              PERIODS[1], PERIODS[-1], [("Apple", "037833100", 1000, 50, "")],
              amendment_type="RESTATEMENT", amendment_number=1)
    assert current_inputs(path) == original and len(calls) == 2


def test_scope_matches_the_consensus_quarter_during_partial_publication(tmp_path, monkeypatch):
    from tests.test_db_offline import AAPL
    from tests.test_watch_panel_offline import client
    path = tmp_path / "market.db"
    monkeypatch.setenv("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "3")
    with Store(str(path)) as store:
        for i in range(11):
            cik = f"{i + 1:010d}"
            for n, quarter in enumerate(["2025-12-31", "2026-03-31", "2026-06-30"][:2 + (i == 0)]):
                _save(store, cik, f"Fund {i}", "PM", f"{cik}-26-{n:06d}", "13F-HR",
                      quarter, quarter, [("Apple", AAPL, 1000, 100 + n * 5, "")])
        store.apply_resolution(AAPL, "AAPL", None, "test", 1)
    provider = _StoreConfluence(str(path), "fixture test@example.com")
    result = provider._institutional(issuer_index={"AAPL": "0000320193"})
    assert result["AAPL"].funds_accumulating == 11
    scope = provider.confluence_metadata()["universe_coverage"]
    assert scope["report_date"] == "2026-03-31"
    assert current_inputs(path) == (scope["report_date"], scope["input_sha256"])
    worker = client(tmp_path, monkeypatch)
    directory = worker.get("/stocks").data
    assert b"Q1 2026" in directory and b"/stocks/AAPL" in directory
    assert worker.get("/api/data-quality").json["quality_gate"]["current_quarter"] == scope["report_date"]


@pytest.mark.parametrize("damage", ["unsigned", "wrong_window", "checksum", "malformed", "symlink"])
def test_current_timestamp_does_not_authorize_an_invalid_cache(tmp_path, monkeypatch, damage):
    from tests.test_watch_panel_offline import seed, client
    from tests.confluence_fixtures import dated_cache
    path = tmp_path / "market.db"
    seed(path)
    http = client(tmp_path, monkeypatch)
    cache = tmp_path / "confluence-90.json"
    original = dated_cache(path, {"signals": [{"ticker": "AAPL"}]})
    cache.write_text(json.dumps(original))
    assert cache_statuses(path, tmp_path)[1]["status"] == "fresh"
    other = tmp_path / "candidate.json"
    if damage == "unsigned":
        del original["metadata"]["universe_coverage"]["input_sha256"]
    elif damage == "wrong_window":
        original["kpis"]["window_days"] = 30
    elif damage == "checksum":
        original["metadata"]["universe_coverage"]["input_sha256"] = "0" * 64
    if damage == "symlink":
        cache.rename(other)
        cache.symlink_to(other)
    else:
        other.write_text("{" if damage == "malformed" else json.dumps(original))
        other.replace(cache)
    assert cache_statuses(path, tmp_path)[1]["status"] != "fresh"
    assert http.get("/api/signals/confluence?window=90").status_code == 503
    assert http.get("/api/watch/v1/confluence").status_code == 503
    assert http.get("/signals/AAPL").status_code == 404


@pytest.mark.parametrize("failure", [None, "fetch", "mapping"])
def test_live_provider_attests_only_complete_issuer_checks(monkeypatch, failure):
    provider = _StoreConfluence("unused-fixture.db", "13flow-tests test@example.com")
    monkeypatch.setattr(provider, "_institutional", lambda **kwargs: {"FIXTURE": InstitutionalSignal(ticker="FIXTURE", funds_accumulating=3)})
    monkeypatch.setattr(provider, "_issuer_index", lambda: {"OTHER" if failure == "mapping" else "FIXTURE": "0000000001"})

    class FixtureClient:
        def __init__(self, **kwargs):
            pass

        def insider_filings(self, cik, *, window_days, strict):
            assert strict is True
            if failure == "fetch":
                raise RuntimeError("fixture upstream failure")
            return []  # A successful SEC lookup can legitimately find no purchases.

    monkeypatch.setattr("smartmoney.forms4.Form4Client", FixtureClient)
    assert provider.confluence_metadata()["edgar_refresh_verified"] is False
    if failure:
        with pytest.raises(ConfluenceUnavailable):
            provider.confluence(90)
    else:
        provider.confluence(90)
    metadata = provider.confluence_metadata()
    assert metadata["edgar_refresh_verified"] is (not failure)
    if failure:
        assert metadata["generated_at"] is None
    else:
        assert datetime.fromisoformat(metadata["generated_at"]).tzinfo is not None
    assert metadata["edgar_refresh"]["issuer_failures"] == int(failure is not None)
    if failure is None:
        with ThreadPoolExecutor(max_workers=1) as executor:
            assert executor.submit(provider.confluence_metadata).result()["edgar_refresh_verified"] is False
        assert provider.confluence_metadata()["edgar_refresh_verified"] is True


def test_strict_form4_fetch_reports_a_failed_filing(monkeypatch):
    client = Form4Client(user_agent="13flow-tests test@example.com")
    monkeypatch.setattr(client, "list_form4_accessions", lambda *args, **kwargs: [{"accession": "fixture", "filing_date": "2026-10-01"}])
    monkeypatch.setattr(client, "fetch_ownership_xml", lambda *args: "invalid XML")
    assert client.insider_filings("0000000001") == []
    with pytest.raises(Exception):
        client.insider_filings("0000000001", strict=True)


@pytest.mark.parametrize("failure", [None, "incomplete", "scope_changed"])
def test_precompute_publishes_complete_windows_atomically_and_preserves_failed_runs(tmp_path, monkeypatch, failure):
    from tests.confluence_fixtures import dated_cache
    from tests.test_watch_panel_offline import seed

    db = tmp_path / "fixture.db"
    seed(db)
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    paths = [tmp_path / f"confluence-{window}.json" for window in (30, 90)]
    for path in paths:
        path.write_text('{"previous":true}')
    calculated = []
    stamp = {}

    class FixtureProvider:
        def __init__(self, *args, **kwargs):
            self.window = None

        def confluence(self, window):
            calculated.append(window)
            self.window = window
            return sample_signals(window)

        def confluence_metadata(self):
            payload = dated_cache(db, {"signals": sample_signals(self.window)}, self.window)
            stamp[self.window] = payload["generated_at"]
            if self.window == 30 and failure == "scope_changed":
                monkeypatch.setenv("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "42")
            return {**payload["metadata"], "generated_at": payload["generated_at"],
                    "edgar_refresh_verified": not (failure == "incomplete" and self.window == 30)}

    monkeypatch.setattr("smartmoney.api._StoreConfluence", FixtureProvider)
    if failure:
        with pytest.raises(ConfluenceUnavailable):
            run.cmd_confluence(str(tmp_path / "fixture.db"), "13flow-tests test@example.com", [30, 90])
        assert all(path.read_text() == '{"previous":true}' for path in paths)
        assert not (tmp_path / "confluence-history.jsonl").exists()
    else:
        run.cmd_confluence(str(tmp_path / "fixture.db"), "13flow-tests test@example.com", [30, 90])
        for path in paths:
            payload = json.loads(path.read_text())
            assert payload["generated_at"] == stamp[payload["kpis"]["window_days"]]
            assert payload["metadata"]["edgar_refresh_verified"] is True
            assert payload["signals"]
            assert stat.S_IMODE(path.stat().st_mode) == 0o640
        assert (tmp_path / "confluence-history.jsonl").is_file()
    assert not list(tmp_path.glob(".confluence-*"))
    assert calculated == [90, 30]


@pytest.mark.parametrize("ticker,expected", [
    ("BRK/B", "BRK-B"), ("brk.b", "BRK-B"), ("HEI/A", "HEI-A"),
    ("AAPL", "AAPL"), ("NO/A", None), ("QQQ", None),
    ("AAPL 1 12/01/28", None), ("BRK/B 1 12/01/28", None),
])
def test_sec_aliases_require_a_confirmed_whole_share_class_symbol(ticker, expected):
    assert _sec_issuer_symbol(ticker, {"AAPL": "1", "BRK-B": "2", "HEI-A": "3"}) == expected
    assert _sec_issuer_symbol("BRK/B", {"BRK/B": "1", "BRK-B": "2"}) == "BRK/B"


def test_unmapped_securities_are_disclosed_without_scoring_or_mutating_holdings(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    tickers = ["AAPL", "BRK/B", "QQQ", "AAPL 1 12/01/28", "MISSING"]
    ciks = [f"{n:010d}" for n in range(1, 4)]
    with Store(str(path)) as store:
        for cik in ciks:
            _save(store, cik, f"Fund {cik}", "Fixture", f"{cik}-26-000001", "13F-HR",
                  "2026-05-14", "2026-03-31", [("Previous", "000000099", 100, 10, "")])
            _save(store, cik, f"Fund {cik}", "Fixture", f"{cik}-26-000002", "13F-HR",
                  "2026-08-14", "2026-06-30",
                  [("Security fixture", f"{n:09d}", 100, 10, "") for n in range(1, 6)])
        for n, ticker in enumerate(tickers, 1):
            store.conn.execute("UPDATE holdings SET ticker=? WHERE cusip=?", (ticker, f"{n:09d}"))
    monkeypatch.setattr(api, "_trusted_active_ciks", lambda store: (ciks, {"current_quarter": "2026-06-30"}))
    monkeypatch.setenv("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "3")
    provider = _StoreConfluence(str(path), "13flow-tests test@example.com")
    monkeypatch.setattr(provider, "_issuer_index", lambda: {"AAPL": "0000000001", "BRK-B": "0000000002"})
    fetched = []
    enriched = []
    enrich = provider._institutional_enrichment

    def capture_enrichment(rows, *args):
        enriched.extend({row["ticker"] for row in rows})
        return enrich(rows, *args)

    monkeypatch.setattr(provider, "_institutional_enrichment", capture_enrichment)

    class FixtureClient:
        def __init__(self, **kwargs):
            pass

        def insider_filings(self, cik, **kwargs):
            fetched.append(cik)
            return []

    monkeypatch.setattr("smartmoney.forms4.Form4Client", FixtureClient)
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    signals = provider.confluence(90)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert {signal.ticker for signal in signals} == {"AAPL", "BRK/B"}
    assert set(enriched) == {"AAPL", "BRK/B"}
    assert sorted(fetched) == ["0000000001", "0000000002"]
    metadata = provider.confluence_metadata()
    scope = metadata["universe_coverage"]
    assert (scope["candidate_tickers"], scope["eligible_tickers"]) == (5, 2)
    assert scope["ticker_aliases"] == {"BRK/B": "BRK-B"}
    assert scope["excluded_tickers"] == [
        {"ticker": ticker, "reason": "not_mapped_to_sec_company_index"}
        for ticker in sorted(tickers[2:])
    ]
    assert metadata["edgar_refresh_verified"] is True


@pytest.mark.parametrize("index", [{}, {"OTHER": "0000000001"}])
def test_no_eligible_universe_cannot_be_attested_as_an_empty_screen(monkeypatch, index):
    provider = _StoreConfluence("unused-fixture.db", "13flow-tests test@example.com")
    monkeypatch.setattr(provider, "_issuer_index", lambda: index)
    monkeypatch.setattr(provider, "_institutional", lambda **kwargs: {})
    with pytest.raises(ConfluenceUnavailable):
        provider.confluence(90)
    assert provider.confluence_metadata()["edgar_refresh_verified"] is False


@pytest.fixture
def fixed_filing_date(monkeypatch):
    class FixedDate(date):
        @classmethod
        def today(cls):
            return NOW.date()

    monkeypatch.setattr(api, "date", FixedDate)


@pytest.mark.parametrize("precompute", [True, False])
def test_only_cli_batches_reuse_filings_and_filter_by_filing_date(monkeypatch, precompute, fixed_filing_date):
    provider = _StoreConfluence("unused-fixture.db", "13flow-tests test@example.com", precompute=precompute)
    institutional_calls = []

    def institutional(**kwargs):
        institutional_calls.append(True)
        return {"FIXTURE": InstitutionalSignal(ticker="FIXTURE", funds_accumulating=3)}

    monkeypatch.setattr(provider, "_institutional", institutional)
    monkeypatch.setattr(provider, "_issuer_index", lambda: {"FIXTURE": "0001234567"})
    # All transactions are old: eligibility still follows the filing date, including
    # late disclosures, exactly as a fresh Form4Client lookup would.
    xml = CEO_BUY_XML.replace("2026-05-29", "2025-01-01")
    forms = [parse_form4(xml, accession=str(age), filing_date=(NOW.date() - timedelta(days=age)).isoformat())
             for age in (0, 30, 31, 90, 91, 180)]
    lookups = []
    aggregated = {}

    class FixtureClient:
        def __init__(self, **kwargs):
            pass

        def insider_filings(self, cik, *, window_days, strict, max_filings=60):
            assert strict is True and max_filings == 60
            lookups.append(window_days)
            return [form for form in forms if int(form.accession) <= window_days]

    from smartmoney.crosssignal import aggregate_insider_activity

    def capture(ticker, forms, *, window_days):
        aggregated[window_days] = [int(form.accession) for form in forms]
        return aggregate_insider_activity(ticker, forms, window_days=window_days)

    monkeypatch.setattr("smartmoney.forms4.Form4Client", FixtureClient)
    monkeypatch.setattr("smartmoney.crosssignal.aggregate_insider_activity", capture)
    receipts = []
    for window in (180, 90, 30):
        assert provider.confluence(window)
        metadata = provider.confluence_metadata()
        assert metadata["edgar_refresh_verified"] is True
        receipts.append(metadata["edgar_refresh"])
    assert aggregated == {180: [0, 30, 31, 90, 91, 180], 90: [0, 30, 31, 90], 30: [0, 30]}
    assert lookups == ([180] if precompute else [180, 90, 30])
    assert len(institutional_calls) == (1 if precompute else 3)
    assert [receipt["issuers_reused"] for receipt in receipts] == ([0, 1, 1] if precompute else [0, 0, 0])
    if precompute:
        assert len({receipt["started_at"] for receipt in receipts}) == 1


@pytest.mark.parametrize("last_row", [{"ticker": "BAD", "cik_str": 0}, {"ticker": "AAPL", "cik_str": 2}])
def test_invalid_index_never_leaves_partially_accepted_company_mappings(monkeypatch, last_row):
    provider = _StoreConfluence("unused-fixture.db", "13flow-tests test@example.com")
    response = SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"0": {"ticker": "AAPL", "cik_str": 1}, "1": last_row})
    monkeypatch.setattr("requests.get", lambda *args, **kwargs: response)
    assert provider._issuer_index() == {}


@pytest.mark.parametrize("recent", [None, {}, {"form": [], "accessionNumber": []},
                                       {"form": ["4"], "accessionNumber": [], "filingDate": []},
                                       {"form": "4", "accessionNumber": [], "filingDate": []},
                                       {"form": ["4"], "accessionNumber": ["0000000001-26-000001"], "filingDate": [""]}])
def test_strict_sec_submissions_reject_missing_invalid_or_truncated_columns(monkeypatch, recent):
    client = Form4Client(user_agent="13flow-tests test@example.com")
    response = SimpleNamespace(json=lambda: {"filings": {"recent": recent}})
    monkeypatch.setattr(client, "_get", lambda *args: response)
    with pytest.raises((KeyError, TypeError, ValueError)):
        client.insider_filings("0000000001", strict=True)


def test_strict_form4_accepts_an_empty_valid_feed_and_rejects_another_xml_issuer(monkeypatch):
    client = Form4Client(user_agent="13flow-tests test@example.com")
    response = SimpleNamespace(json=lambda: {"filings": {"recent": {
        "form": [], "accessionNumber": [], "filingDate": [],
    }}})
    monkeypatch.setattr(client, "_get", lambda *args: response)
    assert client.insider_filings("0000000001", strict=True) == []
    wrong = {"cik": "2", **response.json()}
    monkeypatch.setattr(client, "_get", lambda *args: SimpleNamespace(json=lambda: wrong))
    with pytest.raises(ValueError, match="issuer"):
        client.insider_filings("0000000001", strict=True)
    monkeypatch.setattr(client, "list_form4_accessions", lambda *args, **kwargs: [
        {"accession": "0000000001-26-000001", "filing_date": "2026-10-01"},
    ])
    monkeypatch.setattr(client, "fetch_ownership_xml", lambda *args: CEO_BUY_XML)
    with pytest.raises(ValueError, match="issuer"):
        client.insider_filings("0000000001", strict=True)


def test_upstream_failure_stops_before_requesting_other_issuers(monkeypatch):
    import requests
    provider = _StoreConfluence("unused-fixture.db", "13flow-tests test@example.com")
    monkeypatch.setattr(provider, "_institutional", lambda **kwargs: {
        ticker: InstitutionalSignal(ticker=ticker, funds_accumulating=3) for ticker in ("FIRST", "LATER")
    })
    monkeypatch.setattr(provider, "_issuer_index", lambda: {"FIRST": "0000000001", "LATER": "0000000002"})
    checked = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def insider_filings(self, cik, **kwargs):
            checked.append(cik)
            raise requests.HTTPError("private upstream detail", response=SimpleNamespace(status_code=403))

    monkeypatch.setattr("smartmoney.forms4.Form4Client", Client)
    with pytest.raises(ConfluenceUnavailable, match="HTTP 403") as failure:
        provider.confluence(180)
    assert "private upstream detail" not in str(failure.value)
    assert checked == ["0000000001"]
    assert provider.confluence_metadata()["edgar_refresh_verified"] is False


def test_share_classes_reuse_one_issuer_lookup_and_preserve_windowed_exclusions(monkeypatch, fixed_filing_date):
    provider = _StoreConfluence("unused-fixture.db", "fixture test@example.com", precompute=True)
    monkeypatch.setattr(provider, "_institutional", lambda **kwargs: {
        ticker: InstitutionalSignal(ticker=ticker, funds_accumulating=3) for ticker in ("GOOG", "GOOGL")})
    monkeypatch.setattr(provider, "_issuer_index", lambda: {"GOOG": "0001652044", "GOOGL": "0001652044"})
    excluded = {"accession": "0001168404-26-000041", "filing_date": (NOW.date() - timedelta(days=45)).isoformat(),
                "issuer_cik": "0001788451", "requested_cik": "0001652044",
                "reason": "requested_company_is_reporting_owner_only"}
    checked = []

    class Client:
        def __init__(self, **kwargs):
            self.non_issuer_filings = []

        def insider_filings(self, cik, **kwargs):
            checked.append(cik)
            self.non_issuer_filings.append(excluded)
            return []

    monkeypatch.setattr("smartmoney.forms4.Form4Client", Client)
    for window in (180, 90, 30):
        signals = provider.confluence(window)
        assert {signal.ticker for signal in signals} == {"GOOG", "GOOGL"}
        receipt = provider.confluence_metadata()["edgar_refresh"]
        assert receipt["issuers_checked"] == receipt["issuers_requested"] == 2
        assert receipt["non_issuer_filings"] == ([excluded] if window >= 45 else [])
    assert checked == ["0001652044"]
