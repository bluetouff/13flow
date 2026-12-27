import gzip
from datetime import date

import pytest

from smartmoney import differential as delta
from smartmoney.db import Store
from tests.test_manager_expansion_offline import Archive, AAPL, FUND, Q1, Q2, seed

TODAY = date(2026, 7, 2)


def archive(through, rows):
    content = ("Description: Master Index of EDGAR Dissemination Feed\n"
               f"Last Data Received: {through:%B %d, %Y}\n"
               "CIK|Company Name|Form Type|Date Filed|Filename\n----------\n"
               f"2|Other|4|{through}|edgar/data/2/0000000002-26-000001.txt\n")
    for f in rows:
        content += (f"{int(f.cik)}|Fund|{f.form}|{f.filing_date}|"
                    f"edgar/data/{int(f.cik)}/{f.accession}.txt\n")
    return gzip.compress(content.rstrip().encode())


def test_incremental_new_amended_replay_and_withdrawal(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        seed(store)
    client = Archive()
    client.add(Q1, [(AAPL, 100, 10, "")])
    initial = client.add(Q2, [(AAPL, 200, 20, "")])
    indexes = {(2026, 3): archive(TODAY, []), (2026, 2): archive(date.fromisoformat(Q2), [initial])}
    calls = []
    def fetch(_, key):
        calls.append(key)
        return indexes[key]
    monkeypatch.setattr(delta, "fetch_index", fetch)

    def sync():
        return delta.sync(client, path, [FUND], resolver_factory=lambda: None, today=TODAY)

    assert sync() == 2
    stamp = path.stat().st_mtime_ns
    assert sync() == 0 and client.reads == 2 and len(client.listed) == 1
    assert path.stat().st_mtime_ns == stamp
    assert calls == [(2026, 3), (2026, 2)] * 2
    amend = client.add(Q2, [(AAPL, 210, 21, "")], amendment="RESTATEMENT")
    indexes[(2026, 2)] = archive(date.fromisoformat(Q2), [initial, amend])
    assert sync() == 1 and sync() == 0
    assert client.reads == 3 and len(client.listed) == 2
    indexes[(2026, 2)] = archive(date.fromisoformat(Q2), [initial])
    with pytest.raises(ValueError, match="withdrawal"):
        sync()
    with Store(str(path), read_only=True) as db:
        assert db.has_filing(initial.accession) and db.has_filing(amend.accession)
        assert db.load_portfolio(amend.cik, Q2).total_value == 210


def test_daily_retries_absent_addition_without_blocking_healthy_filers(tmp_path, monkeypatch, caplog):
    from smartmoney.registry import by_label

    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        seed(store)
    other = by_label("Cantor Fitzgerald Investment Advisors")
    client = Archive()
    rows = [client.add(Q2, [(AAPL, 200, 20, "")], cik=other.cik.zfill(10))]
    monkeypatch.setattr(delta, "ADDITIONAL_MANAGERS", [FUND, other])
    monkeypatch.setattr(delta, "fetch_index", lambda _, k: (
        archive(TODAY, []) if k == (2026, 3) else archive(date.fromisoformat(Q2), rows)))

    def sync():
        return delta.sync(client, path, [FUND, other], resolver_factory=lambda: None, today=TODAY)

    assert sync() == 1
    assert "deferred" in caplog.text
    client.listed.clear()
    rows.append(client.add(Q2, [(AAPL, 300, 30, "")]))
    assert sync() == 1
    assert client.listed == [FUND.cik.zfill(10)]
    assert sync() == 0


def test_interrupted_batch_rolls_back_and_replay_skips_existing(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        seed(store)
    client = Archive()
    initial = client.add(Q2, [(AAPL, 200, 20, "")])
    rows = [initial]
    monkeypatch.setattr(delta, "fetch_index", lambda _, k: (
        archive(TODAY, []) if k == (2026, 3) else archive(date.fromisoformat(Q2), rows)))

    def sync():
        return delta.sync(client, path, [FUND], resolver_factory=lambda: None, today=TODAY)

    assert sync() == 1
    amendment = client.add(Q2, [(AAPL, 250, 25, "")], amendment="RESTATEMENT")
    rows.append(amendment)
    with Store(str(path), read_only=True) as db:
        before = list(db.conn.execute("SELECT * FROM filing_events ORDER BY sequence"))

    def interrupt(*args):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as m:
        m.setattr("smartmoney.db.filing_checks.refresh_units", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            sync()
    with Store(str(path), read_only=True) as db:
        assert db.stored_accessions(initial.cik) == {initial.accession}
        assert list(db.conn.execute("SELECT * FROM filing_events ORDER BY sequence")) == before
        assert db.load_portfolio(initial.cik, Q2).total_value == 200
    assert sync() == 1 and sync() == 0
    assert client.reads == 3  # original once, failed amendment once, retry once


def test_overlap_at_new_year_and_index_disagreement(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    calls = []

    def fetch(_, key):
        calls.append(key)
        return archive(date(2026, 12 if key[1] == 4 else 9, 30), [])

    monkeypatch.setattr(delta, "fetch_index", fetch)
    with Store(str(path)) as store:
        seed(store)
        delta.plan(store, [FUND], None, date(2027, 1, 1))
    assert calls == [(2026, 4), (2026, 3)]
    absent = Archive().add(Q2, [(AAPL, 200, 20, "")])
    monkeypatch.setattr(delta, "fetch_index", lambda _, k: (
        archive(TODAY, []) if k == (2026, 3) else archive(date.fromisoformat(Q2), [absent])))
    with pytest.raises(ValueError, match="disagree"):
        delta.sync(Archive(), path, [FUND], resolver_factory=None, today=TODAY)


def test_sunday_does_not_relist_older_untracked_filings(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        seed(store)
    client = Archive()
    old = client.add("2025-12-31", [(AAPL, 10, 1, "")])
    q1 = client.add(Q1, [(AAPL, 100, 10, "")])
    q2 = client.add(Q2, [(AAPL, 200, 20, "")])
    data = {(2026, 3): archive(TODAY, []),
            (2026, 2): archive(date.fromisoformat(Q2), [q2]),
            (2026, 1): archive(date.fromisoformat(Q1), [q1]),
            (2025, 4): archive(date(2025, 12, 31), [old])}
    monkeypatch.setattr(delta, "fetch_index", lambda _, k: data[k])
    sunday = date(2026, 7, 5)
    assert delta.sync(client, path, [FUND], resolver_factory=lambda: None, today=sunday) == 2
    assert delta.sync(None, path, [FUND], resolver_factory=None, today=sunday) == 0
    assert client.reads == 2


def test_rejects_stale_truncated_or_misdirected_index():
    f = Archive().add(Q2, [(AAPL, 100, 10, "")])
    data = archive(date(2026, 6, 30), [f])
    def parse(blob, day=date(2026, 6, 30)):
        return delta.index_rows(blob, (2026, 2), day, {f.cik})
    assert parse(data)[1][f.accession][0] == f.cik
    with pytest.raises((EOFError, OSError, ValueError)):
        parse(data[:-4])
    with pytest.raises(ValueError, match="Inconsistent"):
        parse(gzip.compress(gzip.decompress(data).replace(b"edgar/data/", b"other/")))
    with pytest.raises(ValueError, match="Stale"):
        parse(archive(date(2026, 6, 20), []))


def test_daily_only_defers_empty_sequoia_seed_without_changing_registry(tmp_path, monkeypatch, caplog):
    from dataclasses import replace
    from smartmoney.registry import active_ciks, by_label

    seed_fund = by_label("Ruane Cunniff")
    before = active_ciks()
    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        seed(store)
    client = Archive()
    filing = client.add(Q2, [(AAPL, 12, 1, "")])
    rows = []
    monkeypatch.setattr(delta, "fetch_index", lambda _, k: (
        archive(TODAY, []) if k == (2026, 3) else archive(date.fromisoformat(Q2), rows)))

    def sync():
        return delta.sync(client, path, [seed_fund, FUND], resolver_factory=lambda: None, today=TODAY)

    with pytest.raises(ValueError, match="No current filing"):
        delta.sync(Archive(), path, [FUND], resolver_factory=None, today=TODAY)
    rows.append(filing)
    assert sync() == 1 and sync() == 0
    assert "0000089043" in caplog.text and client.listed == [filing.cik]
    assert active_ciks() == before
    with Store(str(path), read_only=True) as db:
        assert not db.stored_accessions("0000089043") and not db.stored_accessions("0001720792")
    rows.append(replace(filing, cik="0000089043", accession="0000089043-26-000001"))
    with pytest.raises(ValueError, match="Sequoia 13F identity"):
        sync()
