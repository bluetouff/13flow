"""Exercise a real prefork server on a private socket, without host services."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from deploy import rolling


ROOT = Path(__file__).resolve().parents[1]
OLD, NEW = "1" * 40, "2" * 40


def test_rolling_plan_only_accepts_watch_metrics_with_staged_caches(tmp_path):
    source, app = tmp_path / "source", tmp_path / "app"
    metrics = "smartmoney/watch_metrics.py"
    store = "smartmoney/watch_store.py"
    frozen = [metrics, store, "requirements.txt", "server.json", "smartmoney/registry.py",
              "deploy/apache-13flow.conf", "deploy/apache-13flow-stats.conf",
              "deploy/apache-zen-default.conf", "deploy/13flow.service",
              "deploy/13flow-pro.service", "mcp-server/server.mjs"]
    for root in (source, app):
        for name in frozen:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / name).read_bytes())
    for unit in ("13flow", "13flow-pro"):
        config = tmp_path / f"{unit}.service.d" / "version.conf"
        config.parent.mkdir()
        config.write_text(f"Environment=SMARTMONEY_GIT_SHA={OLD}\n")
    version = tmp_path / "13flow.service.d/version.conf"
    worker = tmp_path / "worker.env"
    worker.write_text(f"SMARTMONEY_GIT_SHA={OLD}\n")

    (app / metrics).write_text("# previous watch calculation")
    with pytest.raises(RuntimeError, match=metrics):
        rolling.plan(source, app, version, worker, OLD, NEW)
    services, changes = rolling.plan(source, app, version, worker, OLD, NEW, staged_caches=True)
    assert len(services) == 2 and changes[worker][1] == f"SMARTMONEY_GIT_SHA={NEW}\n".encode()

    (app / store).write_text("# unexpected schema change")
    with pytest.raises(RuntimeError, match=store):
        rolling.plan(source, app, version, worker, OLD, NEW, staged_caches=True)
    (app / store).write_bytes((source / store).read_bytes())
    (source / metrics).unlink()
    (source / metrics).symlink_to(app / metrics)
    with pytest.raises(RuntimeError, match=metrics):
        rolling.plan(source, app, version, worker, OLD, NEW, staged_caches=True)


@pytest.mark.parametrize("failure", [OSError, RuntimeError, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("during", ["install", "postflight"])
def test_rollback(failure, during):
    log = []

    def install():
        log.append("install")
        if during == "install":
            raise failure

    def verify(rev):
        log.append(rev)
        if rev == NEW:
            raise failure

    with pytest.raises(failure):
        rolling.transaction(install, verify, lambda: log.append("restore"), OLD, NEW)
    assert log[-2:] == ["restore", OLD]


def test_rollback_failure_is_not_success():
    def fail(*args):
        raise ValueError
    with pytest.raises(RuntimeError, match="non validé"):
        rolling.transaction(lambda: None, fail, lambda: None, OLD, NEW)


def test_candidate_rejects_private_body_without_echoing_it(capsys):
    def fake(*args, **kwargs):
        if args[-1].endswith("/api/version"):
            return json.dumps(dict(git_sha=NEW, public_state="LIVE")).encode() + b"200"
        return b"<footer>private-canary</footer>200"

    with pytest.raises(PermissionError) as err:
        rolling.probe("", NEW, fake, screen=lambda body: "private-canary" in body)
    assert "private-canary" not in str(err.value) + str(capsys.readouterr())
    with pytest.raises(RuntimeError):
        rolling.probe("", OLD, fake)


def test_slow_candidate_warms_once_then_checks_both_languages(monkeypatch):
    elapsed = 0
    requests = []
    proc = SimpleNamespace(poll=lambda: None)
    sock = SimpleNamespace(is_socket=lambda: elapsed >= 75)

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(rolling, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance))

    def run(*args, **kwargs):
        assert args[args.index("--unix-socket") + 1] is sock and kwargs["user"] == "flowapp"
        path = args[-1].removeprefix("http://localhost")
        limit = int(args[args.index("--max-time") + 1])
        cold = path in ("/alternatives", "/trust-artifact") and (path, 90) not in requests
        requests.append((path, limit))
        if cold:
            assert limit > 40
            advance(40)
        if path == "/api/version":
            return json.dumps(dict(git_sha=NEW, public_state="LIVE")).encode() + b"200"
        return b"<footer>200"

    rolling.check_candidate(proc, sock, NEW, run, lambda body: False)
    assert [path for path, limit in requests if limit > 12] == ["/alternatives", "/trust-artifact"]
    assert requests[-5:] == [(path, 12) for path in (
        "/api/version", "/alternatives", "/trust-artifact", "/fr/alternatives", "/fr/trust-artifact")]


@pytest.mark.parametrize("failure", ["private", "timeout", "wrong-sha", "missing-footer"])
def test_candidate_rejects_failed_warmup_or_final_check(failure, capsys):
    proc = SimpleNamespace(poll=lambda: None)
    sock = SimpleNamespace(is_socket=lambda: True)
    warmed = False

    def run(*args, **kwargs):
        nonlocal warmed
        if args[-1].endswith("/api/version"):
            sha = OLD if warmed and failure == "wrong-sha" else NEW
            return json.dumps(dict(git_sha=sha, public_state="LIVE")).encode() + b"200"
        if not warmed:
            if failure == "private":
                return b"<footer>private-canary200"
            if failure == "timeout":
                raise subprocess.CalledProcessError(28, ["private-canary"])
            warmed = True
        if failure == "missing-footer" and args[-1].endswith("/fr/trust-artifact"):
            return b"200"
        return b"<footer>200"

    with pytest.raises(PermissionError if failure == "private" else RuntimeError) as err:
        rolling.check_candidate(proc, sock, NEW, run, lambda body: "private-canary" in body)
    if failure == "timeout":
        assert "/alternatives" in str(err.value) and "curl 28" in str(err.value)
    assert "private-canary" not in str(err.value) + str(capsys.readouterr())


@pytest.mark.parametrize("exited", [True, False])
def test_candidate_startup_stays_bounded(exited, monkeypatch):
    ticks = iter([0, 0, 151])
    monkeypatch.setattr(rolling, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    proc = SimpleNamespace(poll=lambda: 1 if exited else None)
    sock = SimpleNamespace(is_socket=lambda: False)
    with pytest.raises(RuntimeError, match="processus arrêté" if exited else "délai dépassé"):
        rolling.check_candidate(proc, sock, NEW, None, None)


def test_candidate_socket_is_private_and_outside_operator_tempdir(tmp_path, monkeypatch):
    private = tmp_path / "operator-only"
    private.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "tempdir", str(private))
    account = rolling.pwd.getpwuid(os.getuid())
    monkeypatch.setattr(rolling.pwd, "getpwnam", lambda name: account)
    owned = []
    monkeypatch.setattr(os, "chown", lambda *args: owned.append(args))

    def inspect(command, *, env, user, group, **kwargs):
        home = Path(env["HOME"])
        assert env["TMPDIR"] == str(home)
        assert home.parent == Path("/tmp")
        assert home.stat().st_mode & 0o777 == 0o700
        assert owned == [(str(home), user, group)]
        assert "unix:" + str(home / "probe.sock") in command
        assert int(command[command.index("--timeout") + 1]) > 90
        raise InterruptedError("stop before launching")

    monkeypatch.setattr(subprocess, "Popen", inspect)
    with pytest.raises(InterruptedError, match="stop before launching"):
        rolling.candidate(ROOT, ROOT, tmp_path, NEW, None)
    assert not Path(owned[0][0]).exists()


def test_busy_job_detected_without_disclosing_job_details():
    import runpy
    check = runpy.run_path(str(ROOT / "deploy/13flow-deploy"))["check_jobs"]
    check.__globals__["run"] = lambda *a, **k: b""
    check()
    check.__globals__["run"] = lambda *a, **k: b"private-canary"
    with pytest.raises(RuntimeError) as err:
        check()
    assert "private-canary" not in str(err.value)


@pytest.mark.parametrize("revision,ready_at,served,success", [
    (NEW, 71, NEW, True),
    (OLD, 63, OLD, True),
    (NEW, 149, NEW, True),
    (NEW, 151, NEW, False),
    (NEW, 71, OLD, False),
])
def test_reload_waits_for_workers_and_matching_revision(
        tmp_path, monkeypatch, revision, ready_at, served, success):
    elapsed = 0
    marker = tmp_path / ".reload-revision"

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def workers(name, run):
        return 1, {2, 3} if elapsed < ready_at else {4, 5}

    def run(*args, **kwargs):
        assert marker.read_text() == revision
        if args[0] == "systemctl":
            assert "--signal=HUP" in args
            return
        assert elapsed >= ready_at and args[-1].endswith("/api/version")
        return json.dumps(dict(git_sha=served, public_state="LIVE")).encode() + b"200"

    monkeypatch.setattr(rolling, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance))
    monkeypatch.setattr(rolling, "workers", workers)
    services = [("sample", "http://localhost")]
    if success:
        rolling.refresh_workers(tmp_path, revision, services, run)
        assert elapsed == ready_at
    else:
        with pytest.raises(RuntimeError, match="Service non prêt"):
            rolling.refresh_workers(tmp_path, revision, services, run)
        assert elapsed == 150
    assert not marker.exists()


@pytest.mark.parametrize("preload", [True, False])
def test_live_reload_and_reversion(tmp_path, preload, monkeypatch):
    config = (ROOT / "gunicorn.conf.py").read_text()
    (tmp_path / "gunicorn.conf.py").write_text(config.split("def on_reload")[0])
    package = tmp_path / "smartmoney"
    package.mkdir()
    (package / "__init__.py").write_text("")
    module = package / "sample.py"
    module.write_text("version = 'old'")
    (tmp_path / "wsgi.py").write_text("""
import os, json
from smartmoney.sample import version
def app(env, start_response):
    start_response('200 OK', [('Content-Type','application/json')])
    return [json.dumps(dict(git_sha=os.environ['SMARTMONEY_GIT_SHA'],
                            public_state='LIVE', code=version)).encode()]
""")
    env = dict(os.environ, SMARTMONEY_DB_READONLY="1", SMARTMONEY_PRO_API=str(int(not preload)),
               SMARTMONEY_GIT_SHA=OLD, PYTHONDONTWRITEBYTECODE="1")
    with tempfile.TemporaryDirectory(dir="/tmp") as work:
        env["HOME"] = work
        def workers(name, run):
            return proc.pid, set(subprocess.check_output(["pgrep", "-P", str(proc.pid)]).split())
        monkeypatch.setattr(rolling, "workers", workers)
        sock = Path(work) / "test.sock"
        def execute(*args, **kw):
            if args[0] == "systemctl":
                assert args[1:4] == ("kill", "--kill-whom=main", "--signal=HUP")
                proc.send_signal(signal.SIGHUP)
                return
            return subprocess.check_output([args[0], args[1], "--unix-socket", sock, *args[2:]],
                                           stderr=subprocess.DEVNULL)

        def request():
            return json.loads(execute("curl", "-qfsS", "--max-time", "3", "http://localhost/"))

        observed = []
        stop = threading.Event()
        def observe():
            while not stop.is_set():
                try:
                    result = request()
                    observed.append((result["git_sha"], result["code"]))
                except Exception:
                    observed.append("error")

        with subprocess.Popen([sys.executable, "-m", "gunicorn", "-w", "2", "--bind",
                               "unix:" + str(sock), "wsgi:app"], cwd=tmp_path, env=env) as proc:
            watcher = threading.Thread(target=observe)
            try:
                # The first response can arrive before Gunicorn has forked
                # both workers. Measure reloads from a fully started server.
                def ready():
                    request()
                    if len(workers("sample", execute)[1]) != 2:
                        raise RuntimeError("Waiting for both test workers")

                rolling.await_ready(ready, lambda: proc.poll() is None, 6)
                watcher.start()
                (tmp_path / "gunicorn.conf.py").write_text(config)
                for revision, label in ((NEW, "new"), (OLD, "old")):
                    module.write_text(f"version = '{label}'")
                    rolling.refresh_workers(tmp_path, revision, [("sample", "http://localhost")], execute)
                    time.sleep(.2)
                    assert request()["code"] == label
                    assert not (tmp_path / ".reload-revision").exists()
            finally:
                stop.set()
                if watcher.ident:
                    watcher.join(5)
                proc.terminate()
        assert set(observed) == {(OLD, "old"), (NEW, "new")}
        print("requests:", len(observed))
