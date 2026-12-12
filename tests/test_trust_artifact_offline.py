"""Correctness and SQLite work budget of the shared FR/EN trust artifact."""
from smartmoney import api
from smartmoney.db import Store
from tests.test_db_offline import AAPL, KO, MSFT, _save


def _client(path, monkeypatch, ciks):
    monkeypatch.setattr(api, "active_ciks", lambda: ciks)
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "1")
    monkeypatch.setenv("SMARTMONEY_PUBLIC_PAYLOAD_CACHE_SECONDS", "0")
    app = api.create_app(path)
    app.testing = True
    return app.test_client()


def test_artifact_uses_latest_complete_revision_per_active_fund(tmp_path, monkeypatch):
    path = str(tmp_path / "market.db")
    with Store(path) as s:
        _save(s, "1", "One", "Manager", "A1", "13F-HR", "2026-05-01", "2026-03-31",
              [("Apple", AAPL, 100, 10, ""), ("Apple", AAPL, 25, 2, "Put")])
        _save(s, "1", "One", "Manager", "A2", "13F-HR/A", "2026-05-01", "2026-03-31",
              [("Apple", AAPL, 40, 4, ""), ("Microsoft", MSFT, 50, 5, "")], "NEW HOLDINGS", 1)
        # A late restatement changes the freshness date, not the selected quarter.
        _save(s, "1", "One", "Manager", "OLD", "13F-HR/A", "2026-08-25", "2025-12-31",
              [("Apple", AAPL, 900, 90, "")], "RESTATEMENT", 1)
        _save(s, "2", "Two", "Manager", "B1", "13F-HR", "2026-02-01", "2025-12-31",
              [("Apple", AAPL, 35, 3, "")])
        _save(s, "3", "Three", "Manager", "C1", "13F-HR", "2026-05-02", "2026-03-31",
              [("Cola", KO, 800, 8, "")])
        # Do not silently substitute the last complete report for an incomplete one.
        _save(s, "3", "Three", "Manager", "C2", "13F-HR/A", "2026-08-04", "2026-06-30",
              [("Cola", KO, 90, 9, "")], "NEW HOLDINGS", 1)
        _save(s, "4", "Inactive", "Manager", "D1", "13F-HR", "2026-11-01", "2026-09-30",
              [("Apple", AAPL, 700, 7, "")])
        s.conn.execute("UPDATE holdings SET ticker=CASE WHEN cusip=? THEN 'AAPL' ELSE '' END", (AAPL,))
    client = _client(path, monkeypatch, {"0000000001", "0000000002", "0000000003"})
    artifact = client.get("/api/trust-artifact").get_json()
    assert artifact["data_as_of"] == "2026-08-25"
    assert artifact["latest_13f_quarter"] == "2026-06-30"
    assert artifact["rows"] == [
        {"symbol": "AAPL", "fund_count": 2, "value_usd": 200, "position_count": 3},
        {"symbol": MSFT, "fund_count": 1, "value_usd": 50, "position_count": 1},
    ]
    for url in ("/fr/trust-artifact", "/trust-artifact"):
        assert "<td>AAPL</td><td>2</td>" in client.get(url).get_data(as_text=True)


def test_empty_artifact_has_no_dates_or_positions(tmp_path, monkeypatch):
    path = str(tmp_path / "empty.db")
    with Store(path) as s:
        s.upsert_fund("1", "No reports")
    artifact = _client(path, monkeypatch, {"0000000001"}).get("/api/trust-artifact").get_json()
    assert artifact["rows"] == [] and artifact["ticker_count"] == 0
    assert artifact["data_as_of"] is None and artifact["latest_13f_quarter"] is None


def test_refresh_between_metadata_and_positions_keeps_one_snapshot(tmp_path, monkeypatch):
    path = str(tmp_path / "refresh.db")
    client = _client(path, monkeypatch, {"0000000001"})
    with Store(path) as writer:
        _save(writer, "1", "One", "Manager", "A1", "13F-HR", "2026-05-01", "2026-03-31",
              [("Apple", AAPL, 100, 10, "")])
        original = Store.latest_filing_metadata

        def refresh_after_read(reader, ciks):
            latest = original(reader, ciks)
            _save(writer, "1", "One", "Manager", "A1", "13F-HR", "2026-05-03", "2026-03-31",
                  [("Apple", AAPL, 200, 20, "")])
            return latest

        with monkeypatch.context() as patch:
            patch.setattr(Store, "latest_filing_metadata", refresh_after_read)
            first = client.get("/api/trust-artifact").get_json()
        second = client.get("/api/trust-artifact").get_json()
        assert (first["data_as_of"], first["rows"][0]["value_usd"]) == ("2026-05-01", 100)
        assert (second["data_as_of"], second["rows"][0]["value_usd"]) == ("2026-05-03", 200)


def test_artifact_does_not_scan_historical_holdings(tmp_path, monkeypatch):
    path = str(tmp_path / "budget.db")
    ciks = {"0000000001", "0000000002"}
    with Store(path) as s:
        for cik in sorted(ciks):
            s.upsert_fund(cik, "Fixture " + cik)
            for year in range(2014, 2026):
                accession = f"{cik}-{year}"
                s.conn.execute(
                    "INSERT INTO filings(accession,cik,form,report_date) VALUES(?,?,'13F-HR',?)",
                    (accession, cik, f"{year}-12-31"),
                )
                s.conn.executemany(
                    "INSERT INTO holdings(accession,cusip,value_usd,shares,weight) VALUES(?,?,100,1,?)",
                    ((accession, f"{n+1:09d}", 1 / 300) for n in range(300)),
                )

    # Measure work, not wall time. Count all connections on a cold API request.
    steps = 0

    def progress():
        nonlocal steps
        steps += 1000
        return steps > 200_000

    def measured_store(*args, **kwargs):
        store = Store(*args, **kwargs)
        store.conn.set_progress_handler(progress, 1000)
        return store

    monkeypatch.setattr(api, "Store", measured_store)
    artifact = _client(path, monkeypatch, ciks).get("/api/trust-artifact").get_json()
    assert 0 < steps <= 200_000
    assert artifact["ticker_count"] == artifact["sample_limit"] == 250
    assert [r["symbol"] for r in artifact["rows"]] == [f"{n+1:09d}" for n in range(250)]
    assert all(r["value_usd"] == 200 and r["fund_count"] == 2 for r in artifact["rows"])
