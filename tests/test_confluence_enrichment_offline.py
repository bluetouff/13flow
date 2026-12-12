"""Cached cockpit enrichment must stay read-only and fit the HTTP work budget."""
import copy
import hashlib
import json

from smartmoney import api
from smartmoney.db import Store
from smartmoney.analytics import ConsensusMove
from smartmoney.diff import Move
from tests.confluence_fixtures import dated_cache
from tests.test_db_offline import _save, AAPL, MSFT


def test_html_signals_only_enrich_the_requested_ticker(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        _save(store, "0000000001", "One", "Fixture", "A1", "13F-HR",
              "2026-05-14", "2026-03-31",
              [("Apple", AAPL, 333, 10, ""), ("Microsoft", MSFT, 777, 20, "")])
        store.conn.execute("UPDATE holdings SET ticker='aapl' WHERE cusip=?", (AAPL,))
        store.conn.execute("UPDATE holdings SET ticker='MSFT' WHERE cusip=?", (MSFT,))
    cache = tmp_path / "confluence-90.json"
    cache.write_text(json.dumps(dated_cache(path, {"signals": [
        {"ticker": t, "institutional": {"fund_labels": ["One"]}}
        for t in ("MSFT", "AAPL")
    ]})))
    calls = []
    enrich = api._enrich_confluence_cache_payload

    def traced_enrich(db, payload):
        calls.append([row["ticker"] for row in payload["signals"]])
        return enrich(db, payload)

    monkeypatch.setattr(api, "_enrich_confluence_cache_payload", traced_enrich)
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    client = api.create_app(str(path)).test_client()
    listing = client.get("/signals").get_data(as_text=True)
    assert "/signals/AAPL" in listing and "/signals/MSFT" in listing
    assert client.get("/signals/UNKNOWN").status_code == 404
    assert calls == []
    assert "$333" in client.get("/signals/aapl").get_data(as_text=True)
    assert calls == [["AAPL"]]
    full = client.get("/api/signals/confluence").get_json()
    assert [s["institutional"]["total_value_usd"] for s in full["signals"]] == [777, 333]
    assert calls[-1] == ["MSFT", "AAPL"]
    cache.write_text('{"signals": []}')
    assert client.get("/signals/AAPL").status_code == 404


def test_bulk_enrichment_preserves_amendments_prior_holdings_and_signal_fields(tmp_path):
    path = tmp_path / 'market.db'
    with Store(str(path)) as store:
        # Low-weight AAPL was already held by One. Two previously held an option,
        # which must not count as a prior ordinary-share holding.
        for cik, label, put in (('0000000001', 'One', ''), ('0000000002', 'Two', 'PUT')):
            _save(store, cik, label, 'Fixture', f'{cik}-25-000001', '13F-HR',
                  '2025-11-14', '2025-09-30', [('Fixture', AAPL, 100, 10, put)])
            _save(store, cik, label, 'Fixture', f'{cik}-26-000001', '13F-HR',
                  '2026-05-14', '2026-03-31',
                  [('Fixture', AAPL, 100, 10, ''), ('Large fixture', MSFT, 9900, 990, '')])
        _save(store, '0000000001', 'One', 'Fixture', '0000000001-26-000002', '13F-HR/A',
              '2026-05-15', '2026-03-31', [('Fixture', AAPL, 100, 10, '')], 'NEW HOLDINGS', 1)
        _save(store, '0000000003', 'Missing current', 'Fixture', '0000000003-25-000001', '13F-HR',
              '2025-11-14', '2025-09-30', [('Fixture', AAPL, 800, 80, '')])
        store.conn.execute('UPDATE holdings SET ticker=? WHERE cusip=?', ('aapl', AAPL))
        store.conn.execute('UPDATE holdings SET ticker=? WHERE cusip=?', ('MSFT', MSFT))
    original = {
        'metadata': {'observed_at': '2026-05-16T12:00:00Z'},
        'kpis': {'n_signals': 3, 'window_days': 90},
        'signals': [
            {'ticker': 'AAPL', 'score': 17.25, 'insider': {'buy_value_usd': 123.45},
             'institutional': {'fund_labels': ['One', 'Two', 'Missing current'], 'funds_accumulating': 2}},
            {'ticker': 'MSFT', 'score': 12, 'institutional': {'fund_labels': ['One']}},
            {'ticker': 'UNMAPPED', 'score': 8, 'institutional': {'fund_labels': ['One'], 'total_value_usd': 5}},
        ],
    }
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    result = api._enrich_confluence_cache_payload(str(path), copy.deepcopy(original))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    aapl, msft, unmapped = result['signals']
    assert aapl['institutional']['total_value_usd'] == 300
    assert aapl['institutional']['avg_weight_pct'] == ((200 / 10100 + 100 / 10000) / 2 * 100)
    assert aapl['institutional']['conviction_funds'] == 1
    assert msft['institutional']['total_value_usd'] == 9900
    assert msft['institutional']['conviction_funds'] == 1
    assert unmapped == original['signals'][2]
    assert result['kpis'] == original['kpis']
    assert result['metadata']['observed_at'] == original['metadata']['observed_at']
    assert aapl['score'] == 17.25 and aapl['insider'] == original['signals'][0]['insider']


def test_many_cached_signals_do_not_rescan_all_portfolios_per_ticker(tmp_path, monkeypatch):
    path = tmp_path / 'volume.db'
    labels = [f'Fixture fund {n}' for n in range(24)]
    quarters = ['2024-12-31', '2025-03-31', '2025-06-30', '2025-09-30', '2025-12-31', '2026-03-31']
    with Store(str(path)) as store:
        for fund, label in enumerate(labels):
            cik = f'{fund + 1:010d}'
            store.conn.execute('INSERT INTO funds(cik,label) VALUES (?,?)', (cik, label))
            for quarter, day in enumerate(quarters):
                accession = f'{cik}-26-{quarter:06d}'
                store.conn.execute('INSERT INTO filings(accession,cik,form,report_date,filing_date,total_value,n_positions) '
                                   'VALUES (?,?,\'13F-HR\',?,?,8000,80)', (accession, cik, day, day))
                store.conn.executemany('INSERT INTO holdings(accession,cusip,ticker,value_usd,shares,weight) '
                                       'VALUES (?,?,?,100,10,0.0125)',
                                       [(accession, f'{ticker:09d}', f'T{ticker}') for ticker in range(80)])
    payload = {'signals': [{'ticker': f'T{ticker}', 'institutional': {'fund_labels': labels}}
                           for ticker in range(80)]}
    steps = 0

    def budget_store(*args, **kwargs):
        store = Store(*args, **kwargs)

        def progress():
            nonlocal steps
            steps += 1000
            return steps > 6_000_000

        store.conn.set_progress_handler(progress, 1000)
        return store

    monkeypatch.setattr(api, 'Store', budget_store)
    result = api._enrich_confluence_cache_payload(str(path), payload)
    assert len(result['signals']) == 80
    assert all(signal['institutional']['total_value_usd'] == 2400 for signal in result['signals'])
    assert all(signal['institutional']['conviction_funds'] == 0 for signal in result['signals'])
    assert steps <= 6_000_000


def test_precompute_enrichment_has_a_bounded_database_work_budget(tmp_path, monkeypatch):
    path = tmp_path / 'precompute.db'
    labels = [f'Fixture fund {n}' for n in range(24)]
    quarters = ['2024-12-31', '2025-03-31', '2025-06-30', '2025-09-30', '2025-12-31', '2026-03-31']
    with Store(str(path)) as store:
        for fund, label in enumerate(labels):
            cik = f'{fund + 1:010d}'
            store.conn.execute('INSERT INTO funds(cik,label) VALUES (?,?)', (cik, label))
            for quarter, day in enumerate(quarters):
                accession = f'{cik}-26-{quarter:06d}'
                store.conn.execute('INSERT INTO filings(accession,cik,form,report_date,filing_date,total_value,n_positions) '
                                   'VALUES (?,?,\'13F-HR\',?,?,8000,80)', (accession, cik, day, day))
                store.conn.executemany('INSERT INTO holdings(accession,cusip,ticker,value_usd,shares,weight) '
                                       'VALUES (?,?,?,100,10,0.0125)',
                                       [(accession, f'{ticker:09d}', f'T{ticker}') for ticker in range(80)])
    # Isolate enrichment cost, leaving consensus and quality semantics to their own tests.
    moves = [ConsensusMove(f'{n:09d}', f'T{n}', 'Fixture', 24, labels, ['ADD'] * 24) for n in range(80)]
    ciks = {f'{i + 1:010d}' for i in range(len(labels))}
    monkeypatch.setattr(api, '_trusted_active_ciks', lambda store: (ciks, {"current_quarter": quarters[-1]}))
    monkeypatch.setattr(api, 'consensus_moves', lambda *args, kinds, **kwargs: moves if Move.ADD in kinds else [])
    steps = 0

    def budget_store(*args, **kwargs):
        store = Store(*args, **kwargs)

        def progress():
            nonlocal steps
            steps += 1000
            return steps > 6_000_000

        store.conn.set_progress_handler(progress, 1000)
        return store

    monkeypatch.setattr(api, 'Store', budget_store)
    provider = api._StoreConfluence(str(path), '13flow-tests test@example.com')
    result = provider._institutional(issuer_index={f'T{n}': f'{n + 1:010d}' for n in range(80)})
    assert len(result) == 80
    assert all(signal.total_value_usd == 2400 for signal in result.values())
    assert all(signal.conviction_funds == 0 for signal in result.values())
    assert steps <= 6_000_000
