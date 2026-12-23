"""Closing the ingest writer must leave a self-contained, read-only snapshot."""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from smartmoney import db


@pytest.mark.parametrize("pinned", [False, True])
def test_close_waits_for_wal_reader_without_replaying_writes(tmp_path, monkeypatch, pinned):
    path = tmp_path / "market.db"
    writer = db.Store(str(path))
    writer.upsert_fund("1", "Before")
    reader = db.Store(str(path), read_only=True)
    if pinned:
        reader.conn.execute("BEGIN")
    assert reader.conn.execute("SELECT label FROM funds").fetchall()[0][0] == "Before"

    trace = []
    writer.conn.set_trace_callback(trace.append)
    writer.upsert_fund("1", "After")
    writer.conn.execute("PRAGMA busy_timeout=0")
    # An idle reader blocks only the journal switch, a pinned one the checkpoint.
    assert writer.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == int(pinned)
    waits = []

    def release(delay):
        waits.append(delay)
        reader.close()

    monkeypatch.setattr(db, "time", SimpleNamespace(monotonic=lambda: sum(waits), sleep=release))
    writer.close()
    assert len(waits) == 1 and waits[0] > 0
    assert sum(sql.startswith("INSERT INTO funds") for sql in trace) == 1
    assert trace.count("COMMIT") == 1
    assert not (tmp_path / "market.db-wal").exists()
    with db.Store(str(path), read_only=True) as snapshot:
        assert snapshot.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert snapshot.conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert snapshot.conn.execute("SELECT label FROM funds").fetchone()[0] == "After"


def test_persistent_reader_fails_closed_and_snapshot_is_recoverable(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    writer = db.Store(str(path))
    writer.upsert_fund("1", "Recorded")
    waits = []
    monkeypatch.setattr(db, "time", SimpleNamespace(monotonic=lambda: sum(waits), sleep=waits.append))
    with db.Store(str(path), read_only=True):
        with pytest.raises(sqlite3.OperationalError, match="still busy after commit"):
            writer.close()
        with pytest.raises(sqlite3.ProgrammingError):
            writer.conn.execute("SELECT 1")
    assert sum(waits) == pytest.approx(30)
    assert 0 < min(waits) <= max(waits) <= 0.5
    with closing(sqlite3.connect(path)) as conn:
        db.finish_snapshot(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert conn.execute("SELECT label FROM funds").fetchall() == [("Recorded",)]


def test_snapshot_refuses_pending_writes_and_allows_in_memory_store():
    with db.Store(":memory:") as store:
        store.conn.execute("BEGIN")
        with pytest.raises(RuntimeError, match="uncommitted"):
            db.finish_snapshot(store.conn)
        assert store.conn.in_transaction
        store.conn.rollback()


def test_io_error_is_not_retried(tmp_path, monkeypatch):
    class BrokenConnection(sqlite3.Connection):
        def execute(self, sql, *args):
            if "wal_checkpoint" in sql:
                raise sqlite3.OperationalError("disk I/O error")
            return super().execute(sql, *args)

    monkeypatch.setattr(db, "time", SimpleNamespace(monotonic=lambda: 0, sleep=pytest.fail))
    with closing(sqlite3.connect(tmp_path / "market.db", factory=BrokenConnection)) as conn:
        with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
            db.finish_snapshot(conn)
