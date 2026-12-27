"""Cross-process reuse stays private, optional and bound to the exact input."""
import json
from pathlib import Path
import runpy
import sqlite3
import subprocess
import sys

import pytest

from smartmoney import api, public_projection, trump
from smartmoney.db import Store
from smartmoney.watch_store import refresh
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client

ROUTES = ("/api/consensus/cockpit", "/api/consensus/buys?min_funds=1",
          "/api/consensus/holdings?min_funds=1", "/api/watchlist/discover",
          "/api/watchlist/discover?min_score=50", "/api/live-status", "/api/trust-artifact",
          "/api/product-status", "/api/funds")


def test_compact_books_preserve_commas_and_reject_invalid_references():
    buys = {"funds": ["Example, Ltd.", "Other"], "n_funds": 2}
    holdings = {"funds": "Example, Ltd.,Other", "n_funds": 2}
    books = {"buys": [None, None, [buys]], "holdings": [None, None, [holdings]]}
    original = json.dumps(books)
    public_projection._pack_books(books)
    public_projection._unpack_books(books)
    assert json.dumps(books) == original
    public_projection._pack_books(books)
    buys["funds"][0] = -1
    with pytest.raises(ValueError, match="references"):
        public_projection._unpack_books(books)


def test_quality_never_combines_a_cached_report_with_newer_checks(tmp_path, monkeypatch):
    from smartmoney import confluence_cache

    path = seed(tmp_path)
    worker = client(tmp_path, monkeypatch)
    assert worker.get("/api/data-quality").status_code == 200
    statuses = confluence_cache.cache_statuses

    def correct_during_request(*args, **kwargs):
        with sqlite3.connect(path) as writer:
            writer.execute("UPDATE funds SET label='Corrected' WHERE cik='0001067983'")
        return statuses(*args, **kwargs)

    with monkeypatch.context() as race:
        race.setattr(confluence_cache, "cache_statuses", correct_during_request)
        response = worker.get("/api/data-quality")
        assert response.status_code == 503 and response.json == {"error": "quality_snapshot_changed"}
    assert b"Corrected" in worker.get("/api/data-quality").data


def test_cross_worker_reuse_matches_database_without_recalculation(tmp_path, monkeypatch):
    path = seed(tmp_path)
    monkeypatch.setattr(api, "_now_iso", lambda: "2026-10-10T00:00:00+00:00")
    http = client(tmp_path, monkeypatch)
    expected = [http.get(url).json for url in ROUTES]
    stocks = http.get("/stocks").data.split(b"<tbody>")[1].split(b"</tbody>")[0]
    quality = http.get("/api/data-quality").json
    refresh(path, tmp_path)
    cache = tmp_path / public_projection.FILE
    assert cache.stat().st_mode & 0o777 == 0o640
    stamp = cache.stat().st_mtime_ns

    def unexpected(*args, **kwargs):
        pytest.fail("worker recomputed an already published result")

    monkeypatch.setattr(api, "consensus_moves", unexpected)
    monkeypatch.setattr(Store, "consensus_holdings", unexpected)
    monkeypatch.setattr(Store, "coverage", unexpected)
    monkeypatch.setattr(Store, "fund_value_timelines", unexpected)
    monkeypatch.setattr(Store, "latest_filing_metadata", unexpected)
    monkeypatch.setattr(api, "data_quality_report", unexpected)
    monkeypatch.setattr("requests.sessions.Session.request", unexpected)
    public_projection.publish(path, tmp_path)
    assert cache.stat().st_mtime_ns == stamp
    for _ in range(3):
        worker = client(tmp_path, monkeypatch)
        assert [worker.get(url).json for url in ROUTES] == expected
        with monkeypatch.context() as no_query:
            no_query.setattr(api, "public_quality_inputs", unexpected)
            no_query.setattr(api, "_trusted_active_ciks", unexpected)
            for url in ("/coverage", "/fr/coverage", "/status", "/fr/status",
                        "/trust-artifact", "/fr/trust-artifact"):
                assert worker.get(url).status_code == 200
            first = worker.get("/stocks")
            second = worker.get("/stocks")
            assert stocks and stocks in first.data and stocks in second.data
            assert first.headers["Content-Security-Policy"] != second.headers["Content-Security-Policy"]
            assert first.cache_control.no_store and second.cache_control.no_store
            assert worker.get("/api/data-quality").json == quality
        assert worker.get("/" + cache.name).status_code == 404
        assert worker.get("/api/watch/v1/panel").json.get("key") is None
        assert all(str(tmp_path) not in str(payload) for payload in expected)


@pytest.mark.parametrize("damage", ["truncated", "checksum", "implementation", "symlink", "missing"])
def test_invalid_projection_recalculates_but_never_writes(tmp_path, monkeypatch, damage):
    path = seed(tmp_path)
    public_projection.publish(path, tmp_path)
    file = tmp_path / public_projection.FILE
    expected = client(tmp_path, monkeypatch).get(ROUTES[0]).json
    if damage == "truncated":
        file.write_text("{")
    elif damage == "checksum":
        doc = json.loads(file.read_text())
        doc["data"]["holdings"][2] = []
        file.write_text(json.dumps(doc))
    elif damage == "implementation":
        monkeypatch.setattr(public_projection, "_implementation", lambda: "changed")
    else:
        file.rename(tmp_path / "old")
        if damage == "symlink":
            file.symlink_to(tmp_path / "old")
    original = file.read_bytes() if file.exists() else None
    calls = []
    moves = api.consensus_moves

    def compute(*a, **kw):
        calls.append(True)
        return moves(*a, **kw)

    monkeypatch.setattr(api, "consensus_moves", compute)
    worker = client(tmp_path, monkeypatch)
    assert worker.get(ROUTES[0]).json == expected
    assert calls == [True]
    assert (file.read_bytes() if file.exists() else None) == original


@pytest.mark.parametrize("mode,wal", [(0o600, False), (0o640, False), (0o640, True)])
def test_daily_refresh_leaves_a_reusable_snapshot(tmp_path, monkeypatch, mode, wal):
    import os
    from smartmoney.confluence_cache import database_stamp

    path = seed(tmp_path)
    path.chmod(mode)
    public_projection.publish(path, tmp_path)
    if wal:  # Previous run committed but could not return to rollback mode.
        from contextlib import closing
        with closing(sqlite3.connect(path)) as writer:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = database_stamp(path)
    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy/refresh-data.sh").read_text()
    step = script.split(' - "$DB" <<\'PY\'\n')[1].split("\nPY\n")[0]
    subprocess.run([sys.executable, "-B", "-", str(path)], cwd=root, input=step,
                   env={**os.environ, "SMARTMONEY_CACHE_DIR": str(tmp_path)}, text=True, check=True)
    assert path.stat().st_mode & 0o777 == 0o640
    with Store(str(path), read_only=True) as snapshot:
        assert snapshot.conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    if mode == 0o640 and not wal:
        assert database_stamp(path) == before
    monkeypatch.setattr(api, "consensus_moves", lambda *_a, **_kw: pytest.fail("cold rebuild"))
    assert client(tmp_path, monkeypatch).get(ROUTES[0] + "?view=preview").status_code == 200


def test_worker_picks_up_late_publication_without_restart(tmp_path, monkeypatch):
    path = seed(tmp_path)
    http = client(tmp_path, monkeypatch)
    assert http.get("/app").status_code == 200
    public_projection.publish(path, tmp_path)
    monkeypatch.setattr(api, "consensus_moves", lambda *_a, **_kw: pytest.fail("stale miss"))
    assert http.get(ROUTES[0] + "?view=preview").status_code == 200


def test_deploy_requires_verified_projection_but_watch_can_continue(tmp_path, monkeypatch):
    path = seed(tmp_path)
    monkeypatch.setattr(public_projection, "atomic_json", lambda *args: None)
    with pytest.raises(ValueError, match="could not be verified"):
        public_projection.publish(path, tmp_path)
    assert refresh(path, tmp_path)["symbols"] > 0
    assert client(tmp_path, monkeypatch).get(ROUTES[0]).status_code == 200


def test_preloaded_stock_details_match_cold_reads_and_refresh_on_replacement(tmp_path, monkeypatch):
    path = seed(tmp_path)
    refresh(path, tmp_path)
    worker = client(tmp_path, monkeypatch)
    expected = {ticker: worker.get("/api/stocks/" + ticker).json for ticker in ("AAPL", "MSFT")}
    assert worker.application.extensions["warm_public_market"]()
    with monkeypatch.context() as warm:
        warm.setattr(api, "_public_active_ciks", lambda *_: pytest.fail("unexpected 13F query"))
        for ticker, payload in expected.items():
            assert worker.get("/api/stocks/" + ticker.lower()).json == payload
        first = worker.get("/stocks/AAPL")
        second = worker.get("/stocks/AAPL")
        assert first.status_code == second.status_code == 200
        assert first.headers["Content-Security-Policy"] != second.headers["Content-Security-Policy"]
        assert b"Test &lt;0&gt;" in first.data
        assert worker.get("/api/stocks/invalid!").status_code == 400
    replacement = tmp_path / "corrected.db"
    with sqlite3.connect(path) as src, sqlite3.connect(replacement) as dest:
        src.backup(dest)
        dest.execute("UPDATE holdings SET ticker='FIX' WHERE ticker='AAPL'")
    replacement.replace(path)
    assert worker.get("/api/stocks/AAPL").json["holder_count"] == 0
    assert worker.get("/api/stocks/FIX").json["holder_count"] == expected["AAPL"]["holder_count"]
    monkeypatch.setattr(api, "_public_active_ciks", lambda *_: pytest.fail("stale worker cache"))
    assert worker.get("/api/stocks/AAPL").json["holder_count"] == 0


def test_preload_preserves_snapshot_checks_after_fork_and_wal_commit(tmp_path, monkeypatch):
    path = seed(tmp_path)
    refresh(path, tmp_path)
    worker = client(tmp_path, monkeypatch)
    assert worker.application.extensions["warm_public_market"]()
    monkeypatch.setattr(trump, "_snapshot", lambda *_: pytest.fail("loaded twice"))
    monkeypatch.setattr(trump, "build_comparison", lambda *_: pytest.fail("ranked twice"))
    with monkeypatch.context() as warm:
        warm.setattr(trump, "compare", lambda *_a, **_kw: pytest.fail("reassembled default data"))
        render = api.render_template

        def layout_only(template, **context):
            assert template in {"navigation.html", "site-head.html"}
            return render(template, **context)

        warm.setattr(api, "render_template", layout_only)
        assert worker.get("/api/trump").status_code == 200
        assert b'data-panel="ready"' in worker.get("/trump").data
        assert b'data-panel="ready"' in worker.get("/fr/trump").data
    assert b"AAPL" in worker.get("/api/trust-artifact").data
    assert b"Renamed" not in worker.get("/api/funds").data
    assert b"Renamed" not in worker.get("/coverage").data
    assert b"Renamed" not in worker.get("/fr/coverage").data
    assert worker.get("/api/exposure?ticker=AAPL").status_code == 200
    assert worker.get("/api/stocks/aapl").json["holder_count"] > 0
    assert b"/stocks/AAPL" in worker.get("/stocks").data
    assert b"Renamed" not in worker.get("/api/data-quality").data
    before = worker.get(ROUTES[0]).json
    with sqlite3.connect(path) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE holdings SET ticker='ReVisEd' WHERE ticker='AAPL'")
        writer.execute("UPDATE funds SET label='Renamed' WHERE cik='0001067983'")
        writer.commit()
        with pytest.raises(ValueError, match="not checkpointed"):
            public_projection.publish(path, tmp_path)
        assert worker.get("/api/stocks/AAPL").json["holder_count"] == 0
        assert worker.get("/api/stocks/REVISED").json["holder_count"] > 0
        directory = worker.get("/stocks")
        assert b"/stocks/REVISED" in directory.data and b"/stocks/AAPL" not in directory.data
        assert b"Renamed" in worker.get("/api/data-quality").data
        assert b"Renamed" in worker.get("/api/funds").data
        for url in ("/api/trust-artifact", "/trust-artifact", "/fr/trust-artifact"):
            trust = worker.get(url).data
            assert b"ReVisEd" in trust and b"AAPL" not in trust
        for url in ("/coverage", "/fr/coverage", "/api/live-status"):
            assert b"Renamed" in worker.get(url).data
        assert worker.get(ROUTES[0]).json["revision"] != before["revision"]
        assert worker.get("/api/trump").status_code == 503
        assert worker.get("/api/exposure?ticker=AAPL").status_code == 503


@pytest.mark.parametrize("fail", [False, True])
def test_prepare_before_stop_with_isolated_package(tmp_path, fail):
    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy/deploy-code-safe.sh").read_text()
    start = script.index("# Prepare the new read model")
    end = script.index('backup="$BACKUP_DIR/')
    assert start < end < script.index("systemctl stop 13flow-mcp")
    assert script.index("from smartmoney.watch_store import refresh") < script.rindex("systemctl restart 13flow\n")
    path = seed(tmp_path)
    phase = (script[start:end].replace("/var/tmp/", str(tmp_path) + "/")
             .replace("/var/lib/13flow/13flow.db", str(path))
             .replace("/var/lib/13flow", str(tmp_path))
             .replace("-o root -g \"$WEB_GROUP\"", ""))
    stubs = """
set -Eeuo pipefail
set -- --zen
APP_DIR=$PWD WEB_GROUP=fixture
chgrp() { :; }
runuser() {
  [[ "$1 $2 $3 $4 $5" == "-u flowingest -g fixture --" ]]
  shift 6
  if [[ "$FAIL" == 1 ]]; then return 73; fi
  "$PYTHON" "$@"
}
"""
    result = subprocess.run(["bash", "-c", stubs + phase + 'echo READY'], cwd=tmp_path,
                            env={"PATH": "/usr/bin:/bin", "SRC": str(root),
                                 "PYTHON": sys.executable, "FAIL": str(int(fail))},
                            capture_output=True, text=True)
    assert result.returncode == (73 if fail else 0), result.stderr
    assert ("READY" in result.stdout) != fail
    assert not list(tmp_path.glob("13flow-views.*"))
    assert (tmp_path / public_projection.FILE).exists() != fail
    if not fail:
        from smartmoney.confluence_cache import database_stamp
        version = path.resolve(), database_stamp(path), frozenset(api.active_ciks())
        assert public_projection.read(tmp_path, version) is not None


def test_preload_is_public_readonly_only(tmp_path, monkeypatch):
    config = Path(__file__).resolve().parents[1] / "gunicorn.conf.py"
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "1")
    monkeypatch.setenv("SMARTMONEY_DEMO", "0")
    monkeypatch.setenv("SMARTMONEY_PRO_API", "0")
    assert runpy.run_path(str(config))["preload_app"]
    monkeypatch.setenv("SMARTMONEY_PRO_API", "1")
    assert not runpy.run_path(str(config))["preload_app"]
    monkeypatch.delenv("SMARTMONEY_PRO_API")
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "0")
    assert not runpy.run_path(str(config))["preload_app"]
