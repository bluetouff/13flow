"""
Offline data-quality checks. No network, no EDGAR.
"""

import tempfile
from pathlib import Path

from smartmoney.api import create_app
from smartmoney.db import Store
from smartmoney.quality import data_quality_report, quality_gate_report, signal_quarter
from tests.test_db_offline import AAPL, KO, MSFT, _save


def _seed_quality_db(path):
    store = Store(path)
    _save(store, "0000000001", "Unit Bug Fund", "PM1", "A1", "13F-HR",
          "2024-05-15", "2024-03-31",
          [("APPLE INC", AAPL, 1_000_000, 100, "")])
    _save(store, "0000000001", "Unit Bug Fund", "PM1", "A2", "13F-HR",
          "2024-08-14", "2024-06-30",
          [("APPLE INC", AAPL, 1_000, 100, "")])
    _save(store, "0000000001", "Unit Bug Fund", "PM1", "A3", "13F-HR",
          "2024-11-14", "2024-09-30",
          [("APPLE INC", AAPL, 1_100_000, 100, "")])

    _save(store, "0000000002", "Stable Fund", "PM2", "B1", "13F-HR",
          "2024-05-15", "2024-03-31",
          [("COCA COLA", KO, 1_000, 50, "")])
    _save(store, "0000000002", "Stable Fund", "PM2", "B2", "13F-HR",
          "2024-08-14", "2024-06-30",
          [("MICROSOFT", MSFT, 1_100, 50, "")])
    return store


def test_quality_reports_read_filing_history_once_per_call(tmp_path):
    with _seed_quality_db(str(tmp_path / "quality.db")) as store:
        report = data_quality_report(store, limit=1, include_gate=True)
        assert report.pop("quality_gate") == quality_gate_report(store)
        assert report == data_quality_report(store, limit=1)
        active = {"0000000002"}
        for report_fn in (data_quality_report, quality_gate_report):
            statements = []
            store.conn.set_trace_callback(statements.append)
            try:
                report = report_fn(store, active_ciks=active)
            finally:
                store.conn.set_trace_callback(None)
            reads = [sql.lower() for sql in statements if sql.lstrip().lower().startswith("select")]
            assert sum("join portfolio_filings" in sql for sql in reads) == 1
            assert len(reads) <= 3  # history, active funds and global reporting dates
            assert report["summary"]["stale_funds"] == 0

        # A subsequent call must see new filings without waiting for a cache expiry.
        assert quality_gate_report(store, active_ciks=active)["current_quarter"] == "2024-06-30"
        _save(store, "0000000002", "Stable Fund", "PM2", "B3", "13F-HR",
              "2024-11-14", "2024-09-30",
              [("MICROSOFT", MSFT, 1_200, 50, "")])
        assert data_quality_report(store, active_ciks=active)["summary"]["current_quarter"] == "2024-09-30"
        assert quality_gate_report(store, active_ciks=active)["current_quarter"] == "2024-09-30"


def test_data_quality_report_flags_aum_jumps_and_strict_unit_candidates():
    with tempfile.TemporaryDirectory() as d:
        store = _seed_quality_db(str(Path(d) / "quality.db"))
        try:
            report = data_quality_report(store, aum_jump_threshold=100, limit=10)
        finally:
            store.close()

    assert report["summary"]["funds_scanned"] == 2
    assert report["summary"]["aum_jump_warnings"] == 2
    assert report["summary"]["current_aum_jump_warnings"] == 1
    assert report["summary"]["historical_aum_jump_warnings"] == 1
    assert report["summary"]["unit_scale_candidates"] == 1
    assert report["summary"]["current_unit_scale_candidates"] == 1
    assert report["summary"]["historical_unit_scale_candidates"] == 0
    assert report["summary"]["current_quarter"] == "2024-09-30"
    assert report["summary"]["current_status"] == "review"
    assert {w["fund"]["label"] for w in report["warnings"]} == {"Unit Bug Fund"}
    assert {w["temporal_scope"] for w in report["warnings"]} == {
        "current_quarter", "historical",
    }

    candidate = report["unit_scale_candidates"][0]
    assert candidate["action"] == "MULTIPLY_1000"
    assert candidate["current"]["accession"] == "A2"
    assert candidate["status"] == "operator_review_required"
    assert candidate["affects_current_quarter"] is True


def test_data_quality_report_flags_stale_funds_and_duplicate_labels():
    with tempfile.TemporaryDirectory() as d:
        store = Store(str(Path(d) / "surface.db"))
        try:
            _save(store, "0000000001", "Duplicate Fund", "PM1", "A1", "13F-HR",
                  "2024-05-15", "2024-03-31",
                  [("APPLE INC", AAPL, 1_000, 100, "")])
            _save(store, "0000000002", "Duplicate Fund", "PM2", "B1", "13F-HR",
                  "2024-05-15", "2024-03-31",
                  [("COCA COLA", KO, 1_000, 50, "")])
            _save(store, "0000000002", "Duplicate Fund", "PM2", "B2", "13F-HR",
                  "2024-08-14", "2024-06-30",
                  [("COCA COLA", KO, 1_100, 50, "")])
            report = data_quality_report(store, aum_jump_threshold=100, limit=10)
        finally:
            store.close()

    assert report["summary"]["status"] == "review"
    assert report["summary"]["stale_funds"] == 1
    assert report["summary"]["duplicate_labels"] == 1
    assert report["summary"]["review_items"] == 2
    assert report["freshness_warnings"][0]["fund"]["cik"] == "0000000001"
    assert report["freshness_warnings"][0]["latest_dataset_quarter"] == "2024-06-30"
    duplicate = report["duplicate_label_warnings"][0]
    assert duplicate["label"] == "Duplicate Fund"
    assert {f["cik"] for f in duplicate["funds"]} == {"0000000001", "0000000002"}


def test_partial_new_quarter_does_not_empty_public_signal_surfaces():
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d) / "partial-quarter.db")
        store = Store(db)
        try:
            for i in range(10):
                cik = f"00000001{i:02d}"
                _save(store, cik, f"Current Fund {i}", f"PM{i}", f"Q1-{i}", "13F-HR",
                      "2026-05-15", "2026-03-31",
                      [("APPLE INC", AAPL, 1_000 + i, 100, "")])
            _save(store, "0000000999", "Early New Quarter Fund", "Early PM", "Q2-early", "13F-HR",
                  "2026-07-06", "2026-06-30",
                  [("MICROSOFT", MSFT, 1_000, 50, "")])
            store.conn.execute("UPDATE holdings SET ticker='AAPL' WHERE cusip=?", (AAPL,))
            store.conn.execute("UPDATE holdings SET ticker='MSFT' WHERE cusip=?", (MSFT,))
            store.conn.commit()

            assert signal_quarter(store) == "2026-03-31"
            gate = quality_gate_report(store)
            assert gate["summary"]["stale_funds"] == 0
            assert gate["summary"]["trusted_funds"] == 11
        finally:
            store.close()

        client = create_app(db, secure_cookies=False, open_mode=True).test_client()
        stocks = client.get("/stocks").get_data(as_text=True)
        assert "AAPL" in stocks
        assert "<tbody></tbody>" not in stocks


def test_data_quality_endpoint_is_public_read_only_and_validates_params():
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d) / "quality-api.db")
        store = _seed_quality_db(db)
        store.close()
        client = create_app(db, secure_cookies=False, open_mode=True).test_client()

        r = client.get("/api/data-quality?threshold=100&limit=5")
        assert r.status_code == 200
        payload = r.get_json()
        assert payload["summary"]["status"] == "review"
        assert payload["summary"]["current_status"] == "review"
        assert payload["summary"]["current_quarter"] == "2024-09-30"
        assert payload["summary"]["current_review_items"] == 3
        assert payload["summary"]["historical_review_items"] == 1
        assert payload["summary"]["unit_scale_candidates"] == 1
        assert len(payload["warnings"]) == 2
        assert all("temporal_scope" in warning for warning in payload["warnings"])

        bad = client.get("/api/data-quality?threshold=abc")
        assert bad.status_code == 400 and bad.is_json


def test_quality_cache_filters_before_limit_and_detects_new_filing(tmp_path, monkeypatch):
    from smartmoney import api
    from tests.test_watch_panel_offline import client

    path = tmp_path / "market.db"
    with _seed_quality_db(str(path)) as s:
        expected = {(threshold, limit): data_quality_report(s, threshold, limit, include_gate=True)
                    for threshold, limit in ((100, 1), (2, 500), (1100, 5), (1101, 5), (100, 500))}
    worker = client(tmp_path, monkeypatch)
    calls = []
    original = api.public_quality_inputs

    def trace(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(api, "public_quality_inputs", trace)
    for (threshold, limit), report in expected.items():
        result = worker.get(f"/api/data-quality?limit={limit}&threshold={threshold}").json
        assert result.pop("reporting_changes") == []
        result.pop("confluence_caches")
        assert result == report
        assert result["quality_gate"] == expected[100, 1]["quality_gate"]
    assert len(calls) == 1
    assert worker.get("/api/data-quality?threshold=invalid").status_code == 400
    with Store(str(path)) as s:
        _save(s, "0000000002", "Stable Fund", "PM2", "B3", "13F-HR",
              "2024-11-14", "2024-09-30", [("MICROSOFT", MSFT, 1_200, 50, "")])
    assert worker.get("/api/data-quality").json["summary"]["stale_funds"] == 0
    assert len(calls) == 2


def test_quality_summary_matches_report_without_loading_findings(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    path = tmp_path / "quality.db"
    with _seed_quality_db(str(path)):
        pass
    client = create_app(str(path), open_mode=True).test_client()

    fields = {"current_quarter", "current_review_items", "historical_review_items",
              "current_status", "status"}
    for threshold in (2, 100, 1101):
        query = f"/api/data-quality?threshold={threshold}&limit=1"
        full = client.get(query)
        compact = client.get(query + "&view=summary")
        assert compact.status_code == full.status_code == 200
        assert client.get(query + "&view=full").json == full.json
        report = full.json
        decisions = report["quality_gate"]["funds"]
        counts = {
            "active_funds": len(decisions),
            "signal_eligible_funds": sum(row["signal_eligible"] for row in decisions),
            "comparable_funds": sum(row["moves_eligible"] for row in decisions),
        }
        assert compact.json == {
            "summary": {field: report["summary"][field] for field in fields},
            "quality_gate": {"summary": counts},
            "confluence_caches": report["confluence_caches"],
        }
        assert len(compact.data) < len(full.data)
    for suffix in ("view=other", "view=", "view=summary&view=full", "view=summary&threshold=abc"):
        assert client.get("/api/data-quality?" + suffix).status_code == 400


def test_empty_quality_summary_keeps_zero_counts_and_unavailable_snapshots(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    response = create_app(str(tmp_path / "market.db"), open_mode=True).test_client().get(
        "/api/data-quality?view=summary"
    )
    assert response.status_code == 200
    assert response.json["summary"]["current_quarter"] is None
    assert response.json["quality_gate"]["summary"] == {
        "active_funds": 0, "signal_eligible_funds": 0, "comparable_funds": 0,
    }
    assert [(row["window_days"], row["status"]) for row in response.json["confluence_caches"]] == [
        (30, "unavailable"), (90, "unavailable"), (180, "unavailable"),
    ]


def test_public_quality_surface_filters_legacy_ciks_when_registry_is_present():
    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d) / "active-surface.db")
        store = Store(db)
        try:
            _save(store, "0001079114", "Greenlight", "David Einhorn", "OLD", "13F-HR",
                  "2024-02-14", "2023-12-31",
                  [("APPLE INC", AAPL, 1_000, 100, "")])
            _save(store, "0001489933", "Greenlight", "David Einhorn", "NEW", "13F-HR",
                  "2024-08-14", "2024-06-30",
                  [("MICROSOFT", MSFT, 2_000, 50, "")])
        finally:
            store.close()

        client = create_app(db, secure_cookies=False, open_mode=True).test_client()

        funds = client.get("/api/funds").get_json()
        assert [f["cik"] for f in funds] == ["0001489933"]

        quality = client.get("/api/data-quality").get_json()
        assert quality["summary"]["funds_scanned"] == 1
        assert quality["summary"]["stale_funds"] == 0
        assert quality["summary"]["duplicate_labels"] == 0


def test_quality_gate_automatically_excludes_untrusted_funds_from_signals():
    with tempfile.TemporaryDirectory() as d:
        store = Store(str(Path(d) / "gate.db"))
        try:
            _save(store, "0000000001", "Trusted Fund", "PM1", "T1", "13F-HR",
                  "2026-02-14", "2025-12-31",
                  [("APPLE INC", AAPL, 1_000, 100, "")])
            _save(store, "0000000001", "Trusted Fund", "PM1", "T2", "13F-HR",
                  "2026-05-15", "2026-03-31",
                  [("APPLE INC", AAPL, 1_100, 110, "")])

            _save(store, "0000000002", "Stale Fund", "PM2", "S1", "13F-HR",
                  "2026-02-14", "2025-12-31",
                  [("APPLE INC", AAPL, 1_000, 100, "")])

            _save(store, "0000000003", "Partial Fund", "PM3", "P1", "13F-HR/A",
                  "2026-05-15", "2026-03-31",
                  [("APPLE INC", AAPL, 900, 10, "")])

            _save(store, "0000000004", "Jump Fund", "PM4", "J1", "13F-HR",
                  "2026-02-14", "2025-12-31",
                  [("APPLE INC", AAPL, 1, 1, "")])
            _save(store, "0000000004", "Jump Fund", "PM4", "J2", "13F-HR",
                  "2026-05-15", "2026-03-31",
                  [("APPLE INC", AAPL, 200_000, 100, "")])

            gate = quality_gate_report(store)
        finally:
            store.close()

    by_label = {f["label"]: f for f in gate["funds"]}
    assert gate["summary"]["trusted_funds"] == 1
    assert gate["trusted_ciks"] == ["0000000001"]
    assert by_label["Trusted Fund"]["status"] == "trusted"
    assert by_label["Stale Fund"]["status"] == "stale"
    assert by_label["Partial Fund"]["status"] == "quarantined"
    assert by_label["Jump Fund"]["status"] == "quarantined"
    assert {r["code"] for r in by_label["Jump Fund"]["reasons"]} == {"current_aum_jump"}


def test_historical_anomaly_stays_auditable_without_failing_current_quarter():
    with tempfile.TemporaryDirectory() as d:
        store = Store(str(Path(d) / "historical-anomaly.db"))
        try:
            for accession, filing_date, report_date, total_value in (
                ("H1", "2025-05-15", "2025-03-31", 1_000_000),
                ("H2", "2025-08-14", "2025-06-30", 1_000),
                ("H3", "2025-11-14", "2025-09-30", 1_100_000),
                ("H4", "2026-02-14", "2025-12-31", 1_200_000),
            ):
                _save(store, "0000000005", "Recovered Fund", "PM5", accession, "13F-HR",
                      filing_date, report_date,
                      [("APPLE INC", AAPL, total_value, 100, "")])

            report = data_quality_report(store, aum_jump_threshold=100, limit=10)
            gate = quality_gate_report(store, aum_jump_threshold=100)
        finally:
            store.close()

    assert report["summary"]["status"] == "review"
    assert report["summary"]["current_status"] == "ok"
    assert report["summary"]["current_quarter"] == "2025-12-31"
    assert report["summary"]["current_review_items"] == 0
    assert report["summary"]["historical_review_items"] == 3
    assert all(not item["affects_current_quarter"] for item in report["warnings"])
    assert report["unit_scale_candidates"][0]["temporal_scope"] == "historical"
    assert gate["summary"]["status"] == "ok"
    assert gate["trusted_ciks"] == ["0000000005"]
    assert gate["funds"][0]["reasons"] == [{"code": "passed_automated_quality_gate"}]
