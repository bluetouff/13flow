"""Exercise the release transaction locally, with no root commands or network."""
import ast
import hashlib
import importlib.util
import io
import json
import os
import runpy
import shlex
import sqlite3
import subprocess
import tarfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "deploy" / "activate-confluence.py"
SHA, PREVIOUS = "a" * 40, "b" * 40


@pytest.fixture
def release():
    spec = importlib.util.spec_from_file_location("confluence_release", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_exact_revisions_are_required_and_running_oneshot_is_busy(release, monkeypatch):
    with pytest.raises(SystemExit):
        release.arguments(["--sha", "main", "--previous-sha", PREVIOUS])
    assert release.arguments(["--sha", SHA, "--previous-sha", PREVIOUS]).sha == SHA
    monkeypatch.setattr(release.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout="activating\n", returncode=3))
    assert release.active("13flow-refresh.service") is True


@pytest.mark.parametrize("failure", [None, "cursor", "partial", "reader", "movement"])
def test_cache_release_switch_preserves_filings_and_rolls_back(release, monkeypatch, tmp_path, failure):
    from deploy.rolling import transaction

    data, staged = tmp_path / "live", tmp_path / "candidate"
    data.mkdir()
    staged.mkdir()
    names = [*release.CACHES, "watch-v1.db", "trump-history-v1.json"]
    previous = {}
    for name in names:
        (data / name).write_bytes(b"old-" + name.encode())
        (staged / name).write_bytes(b"new-" + name.encode())
        backup = tmp_path / f"backup-{name}"
        backup.write_bytes((data / name).read_bytes())
        previous[data / name] = backup
    (data / "13flow.db").write_bytes(b"13F snapshot")
    journal = ("c" * 32, 5809)
    calls = []

    def watch_state(path):
        candidate = path.parent == staged
        head = journal[1] + int(candidate and failure == "cursor")
        observed = "2026-12-28T11:00:00+00:00" if candidate else "2026-12-28T10:00:00+00:00"
        return dict(stream=journal[0], head=head, observed=observed, input_sha256="same")

    def verify(sha):
        calls.append(("watch", sha))
        if failure == "reader" and sha == SHA:
            raise RuntimeError("reader rejected")

    def roll(source, old, new, validate, check_jobs, run, app, directory, version, worker, *, switch_caches):
        assert directory == data
        assert (old, new) == (PREVIOUS, SHA)
        transaction(lambda: switch_caches(True), validate, lambda: switch_caches(False), old, new)

    def execute(program, *args, **kwargs):
        assert (program, *args) == ("bash", "deploy/smoke-public.sh")
        revision = kwargs["env"]["EXPECTED_SHA"]
        calls.append(revision)
        expected = b"old-" if revision == PREVIOUS else b"new-"
        assert all((data / name).read_bytes() == expected + name.encode() for name in names)

    zen = {"producer": lambda sha: (sha, *journal), "run": execute, "check_jobs": lambda: None, "VERSION": None}
    monkeypatch.setattr(release.runpy, "run_path",
                        lambda path: zen if path.endswith("13flow-deploy") else {"deploy": roll})
    monkeypatch.setattr(release, "DATA", data)
    monkeypatch.setattr(release, "watch_state", watch_state)
    movement = dict(cik="0001086619", previous_quarter="2026-06-30", current_quarter="2026-09-30",
                    prev_shares=9905932, curr_shares=15781533,
                    move="ADD" if failure == "movement" else "TRIM", share_change_pct=-0.2034301769888992)
    monkeypatch.setattr(release, "public", lambda path: {"movements": [movement]})
    monkeypatch.setattr(release.os, "chown", lambda *args: None)
    monkeypatch.setattr(release.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=os.getuid()))
    monkeypatch.setattr(release.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=os.getgid()))
    if failure == "partial":
        replace = os.replace

        def partial(source, target):
            if source == staged / "confluence-90.json":
                raise OSError("second cache failed")
            return replace(source, target)

        monkeypatch.setattr(release.os, "replace", partial)
    args = SimpleNamespace(sha=SHA, previous_sha=PREVIOUS)
    if failure:
        with pytest.raises(OSError if failure == "partial" else RuntimeError):
            release.publish_cache_release(tmp_path, staged, previous, args, verify)
    else:
        release.publish_cache_release(tmp_path, staged, previous, args, verify)
    expected = b"old-" if failure else b"new-"
    assert all((data / name).read_bytes() == expected + name.encode() for name in names)
    assert (data / "13flow.db").read_bytes() == b"13F snapshot"
    assert calls == {None: [SHA, ("watch", SHA)], "cursor": [],
                     "partial": [PREVIOUS, ("watch", PREVIOUS)],
                     "movement": [SHA, PREVIOUS, ("watch", PREVIOUS)],
                     "reader": [SHA, ("watch", SHA), PREVIOUS, ("watch", PREVIOUS)]}[failure]


@pytest.mark.parametrize("available", [True, False])
def test_deployment_resolves_sbin_with_a_minimal_launcher_environment(release, monkeypatch, available):
    monkeypatch.delenv("PATH")

    def which(command, *, path):
        assert path == "/usr/sbin:/usr/bin:/sbin:/bin"
        if command == "runuser":
            return "/usr/sbin/runuser" if available else None
        return "/usr/bin/" + command

    monkeypatch.setattr(release.shutil, "which", which)
    if available:
        release.configure_host()
        assert os.environ["PATH"] == release.DEPLOY_PATH
    else:
        with pytest.raises(SystemExit, match="missing: runuser"):
            release.configure_host()
        assert "PATH" not in os.environ


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("mode", ["--quality-release", "--add-funds", "--cache-only"])
def test_quality_release_locks_watch_and_checks_its_installed_reader(release, monkeypatch, tmp_path, changed, mode):
    seen = []
    lock = tmp_path / "watch.lock"
    watch = tmp_path / "watch"
    reader = watch / "deploy/watch-panel.mjs"
    reader.parent.mkdir(parents=True)
    reader.write_bytes(b"fixture")
    monkeypatch.setattr(release, "WATCH_READER", hashlib.sha256(reader.read_bytes()).hexdigest())
    digests = iter(["initial", "changed" if changed else "initial"])
    zen = runpy.run_path(str(SCRIPT.with_name("13flow-deploy")))
    zen.update(WATCH_LOCK=lock, trusted=lambda *a: None, check_services=lambda: seen.append("services"),
               producer=lambda sha: (sha, "c" * 32, 123), watch_release=lambda _: watch,
               verify_watch=lambda *a: next(digests), check_jobs=lambda: None)

    def reader(*args, **kwargs):
        assert args[-3:] == (SHA, "c" * 32, "123")
        assert kwargs["user"] == "operator" and kwargs["cwd"] == watch
        assert kwargs["input"] == SCRIPT.with_name("smoke-watch.mjs").read_bytes()
        seen.append("reader")

    def activate(args, *, check_watch):
        assert args.quality_release == (mode == "--quality-release")
        assert args.add_funds == (mode == "--add-funds")
        assert args.cache_only == (mode == "--cache-only")
        with pytest.raises(RuntimeError, match="occupé"), zen["lock"](lock):
            pytest.fail("unlocked")
        seen.append("activation")
        check_watch()

    zen["run"] = reader
    rolling = runpy.run_path(str(SCRIPT.with_name("rolling.py")))
    monkeypatch.setattr(release, "runpy", SimpleNamespace(
        run_path=lambda path: rolling if Path(path).name == "rolling.py" else zen))
    monkeypatch.setattr(release, "configure_host", lambda: None)
    monkeypatch.setattr(release, "locked_activation", activate)
    monkeypatch.setattr(release.os, "geteuid", lambda: 0)
    monkeypatch.setattr(release.os, "uname", lambda: SimpleNamespace(nodename="zen"))
    monkeypatch.setenv("SUDO_USER", "operator")
    monkeypatch.setattr(release.pwd, "getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path), pw_uid=1000))
    args = [mode, "--sha", SHA, "--previous-sha", PREVIOUS]
    if mode == "--add-funds":
        with monkeypatch.context() as context:
            context.setattr(release, "WATCH_READER", "0" * 64)
            context.setitem(zen, "verify_watch", lambda *a: "initial")
            with pytest.raises(RuntimeError, match="48-page"):
                release.main(args)
            assert seen == ["services"]
            seen.clear()
    if changed:
        with pytest.raises(RuntimeError, match="Watch changed"):
            release.main(args)
        assert seen == ["services", "activation"]
    else:
        release.main(args)
        assert seen == ["services", "activation", "reader", "services"]


def test_journal_follower_is_reaped_on_a_refresh_failure(release, monkeypatch):
    actions = []
    process = SimpleNamespace(terminate=lambda: actions.append("terminate"), wait=lambda **kwargs: actions.append("wait"))
    monkeypatch.setattr(release.subprocess, "Popen", lambda *args, **kwargs: process)

    def run(args, **kwargs):
        if args[0] == "systemctl":
            raise subprocess.CalledProcessError(1, args)
        actions.append("diagnostics")

    monkeypatch.setattr(release, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        release.precompute_with_progress()
    assert actions == ["diagnostics", "terminate", "wait"]


@pytest.mark.parametrize("final", [0, "failure"])
def test_slices_continue_only_planned_yields_never_failed_ingestion(release, monkeypatch, final):
    statuses = iter([75, 75, final])
    calls = []

    def precompute():
        calls.append(True)
        status = next(statuses)
        if status == "failure":
            raise subprocess.CalledProcessError(1, ["systemctl", "start"])
        return status

    monkeypatch.setattr(release, "precompute_with_progress", precompute)
    if final == "failure":
        with pytest.raises(subprocess.CalledProcessError):
            release.precompute_slices()
    else:
        release.precompute_slices()
    assert len(calls) == 3


def test_pending_slices_have_a_finite_total_budget(release, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(release, "precompute_with_progress", lambda: calls.append(True) or 75)
    with pytest.raises(RuntimeError, match="15 slices"):
        release.precompute_slices()
    assert len(calls) == 15
    assert "15/15 (90 minute budget)" in capsys.readouterr().out
    assert 20 * 60 < len(calls) * release.SLICE_MINUTES < 24 * 60


def _insert(db, value):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS history (message TEXT)")
        conn.execute("INSERT INTO history VALUES (?)", (value,))


def _messages(db):
    with closing(sqlite3.connect(db)) as conn:
        return [r[0] for r in conn.execute("SELECT message FROM history ORDER BY rowid")]


@pytest.mark.parametrize("quality,failure_phase,continuous", [
    (False, "precompute", False), (False, "smoke", False), (False, None, False),
    (True, "precompute", False), (True, "smoke", False), (True, "concurrent", False),
    (True, "sidecar", False), (True, "publish", False), (True, "version", False),
    (True, "reader", False), (True, None, False),
    (True, None, True), (True, "smoke", True), (True, "standby", True), (True, "attach", True),
])
def test_release_restores_caches_and_timer_on_failure_and_retains_source_checkpoints(
        release, tmp_path, monkeypatch, quality, failure_phase, continuous):
    data, app, dropins = (tmp_path / name for name in ("data", "app", "dropins"))
    for path in (data, app, dropins):
        path.mkdir()
    targets = [dropins / "zz-confluence.conf", tmp_path / "confluence.env"]
    stamps = [tmp_path / "version.conf"]
    for name, value in {"DATA": data, "APP": app, "DB": data / "market.db", "DROPINS": dropins,
                        "TEMP_UNIT": dropins / "zzz-release-precompute.conf", "TARGETS": targets,
                        "CONFLUENCE_UNITS": [tmp_path / f"13flow-confluence.{kind}" for kind in ("service", "timer")],
                        "WORKER_ENV": tmp_path / "worker.env",
                        "STAMPED_FILES": stamps}.items():
        monkeypatch.setattr(release, name, value)
    cockpit = data / "trump-history-v1.json"
    previous_files = [*(data / name for name in release.CACHES), data / "watch-v1.db", cockpit, *targets, *stamps,
                      *release.CONFLUENCE_UNITS, release.WORKER_ENV]
    for path in previous_files:
        path.write_text("previous content")
    watch = data / "watch-v1.db"
    if quality:
        (data / "edgar-ingest.lock").touch()
        _insert(release.DB, "live market")
        previous_files.remove(watch)
        watch.unlink()
        _insert(watch, "live watch")
        # Local test path need not be owned by root.
        monkeypatch.setattr(release, "release_workdir",
                            lambda sha, quality: Path(release.tempfile.mkdtemp(prefix="13flow-cache-", dir=data)))
    monkeypatch.setattr(release.os, "geteuid", lambda: 0)
    monkeypatch.setattr(release.os, "chown", lambda *args: None)
    monkeypatch.setattr(release.os, "fchown", lambda *args: None)
    monkeypatch.setattr(release.grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=os.getgid()))
    monkeypatch.setattr(release.pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=os.getuid()))
    baseline = {"current_quarter": "2026-09-30", "trusted_ciks": ["1"],
                "comparable_ciks": ["1"], "excluded_ciks": []}
    journal = {"producer_revision": PREVIOUS, "status": "ok", "stream_id": "c" * 32, "head": 10}
    monkeypatch.setattr(release, "public", lambda path: {
        "/api/version": {"git_sha": PREVIOUS}, "/api/data-quality": {"quality_gate": baseline},
        "/api/events/filings?limit=1": journal}[path])
    monkeypatch.setattr(release, "active", lambda unit: unit == "13flow-refresh.timer")
    commands = []

    events = []

    class Standby:
        routed_maybe = False
        previous_mcp = "d" * 40

        def __init__(self, *args):
            pass

        def prepare(self, work):
            assert work.parent == data
            events.append("prepare")
            if failure_phase == "attach":
                raise RuntimeError("Apache still has a direct route")

        def start(self, work, paths):
            assert _messages(release.DB) == ["live market"]
            assert release.DB in paths and watch in paths
            events.append("standby-ready")
            if failure_phase == "standby":
                raise RuntimeError("Standby failed to start")

        def switch(self, standby):
            self.routed_maybe = standby
            events.append("standby-routed" if standby else "native-routed")

        def probe(self, standby, revision, *, mcp_revision=None):
            if standby:
                assert events[-1] == "prepare" and revision == PREVIOUS
                events.append("standby-probed")
                return
            expected = ["live market"] + (["new market"] if revision == SHA else [])
            assert _messages(release.DB) == expected
            events.append(revision)

        def close(self):
            assert not self.routed_maybe
            events.append("closed")

    def runtime(path):
        return {
            "13flow-deploy": {"run": lambda *args: None, "check_jobs": lambda: None},
            "availability.py": {"Availability": Standby},
            "rolling.py": {"atomic": lambda *args: None, "projection": lambda *args: None},
        }[Path(path).name]

    if continuous:
        monkeypatch.setattr(release.runpy, "run_path", runtime)

    def run(args, **kwargs):
        args = [str(item) for item in args]
        commands.append(args)
        if continuous and args[:2] == ["systemctl", "stop"] and "13flow" in args[2:]:
            assert events[-1] == "standby-routed"
            events.append("native-stopped")
        if args[0] == "git":
            with tarfile.open(fileobj=kwargs["stdout"], mode="w") as archive:
                for name in ("deploy/13flow-refresh-confluence.conf", "deploy/13flow-confluence.env",
                             "deploy/13flow-confluence.service", "deploy/13flow-confluence.timer"):
                    body = b"candidate config"
                    entry = tarfile.TarInfo(name)
                    entry.size = len(body)
                    archive.addfile(entry, io.BytesIO(body))
        elif args[0] == "install":
            Path(args[-1]).write_bytes(Path(args[-2]).read_bytes())
        elif args[0] == "bash" and args[1].endswith("deploy-code-safe.sh"):
            assert kwargs["env"]["PRESERVE_13FLOW_ROUTE"] == ("1" if continuous else "0")
            work = Path(kwargs["env"]["BACKUP_DIR"])
            (work / "13flow-backup-before-safe-deploy-fixture").mkdir()
        elif args[0] == "bash" and args[1].endswith("smoke-public.sh") and failure_phase == "smoke":
            assert json.loads((data / "confluence-90.json").read_text())["signals"]
            raise subprocess.CalledProcessError(1, args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(release, "run", run)
    monkeypatch.setattr(release.subprocess, "check_output", lambda *args, **kwargs: "2h\n")
    monkeypatch.setattr(release.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))

    def precompute():
        assert release.TEMP_UNIT.exists()
        assert "TimeoutStartSec=3h\n" in release.TEMP_UNIT.read_text()
        if quality:
            with pytest.raises(SystemExit, match="busy"), release.ingest_lock():
                pytest.fail("ingest lock released during staging")
            unit = release.TEMP_UNIT.read_text()
            assert "ReadOnlyPaths=" in unit and "User=flowingest" in unit
        checkpoint = data / "form4-filings"
        checkpoint.mkdir()
        (checkpoint / "validated-fixture.json").write_text("checkpoint retained")
        if failure_phase == "precompute":
            raise subprocess.CalledProcessError(1, ["systemctl", "start"])
        candidate = next(data.glob("13flow-cache-*/candidate"))
        (candidate / cockpit.name).write_text("candidate cockpit history")
        if quality:
            assert json.loads((candidate.parent / "baseline.json").read_text()) == {
                "gate": baseline, "stream": journal["stream_id"], "head": 10,
                "previous_db": str(release.DB) if args.add_funds else None}
            if args.add_funds:
                (candidate / "watch-reference.json").write_text("new reference")
            _insert(candidate / release.DB.name, "new market")
            _insert(candidate / watch.name, "new watch")
            assert _messages(release.DB) == ["live market"]
            if failure_phase == "concurrent":
                _insert(release.DB, "other writer")
            if failure_phase == "sidecar":
                (candidate / (release.DB.name + "-wal")).touch()
            if failure_phase == "version":
                monkeypatch.setattr(release, "public", lambda path: {"git_sha": "c" * 40})
        else:
            assert (candidate / "watch-v1.db").read_text() == "previous content"
            (candidate / "watch-v1.db").write_text("candidate Watch history")
        generated = datetime.now(timezone.utc).isoformat()
        for window in (30, 90, 180):
            payload = {"generated_at": generated, "signals": [{"score": 10}], "kpis": {"n_signals": 1},
                       "metadata": {"collection_policy": {"scan_min_funds": 1, "sec_rate_per_sec": 1.0},
                                    "edgar_refresh_verified": True, "edgar_refresh": {
                           "issuers_checked": 1, "issuers_requested": 1, "issuer_failures": 0,
                           "oldest_source_checked_at": generated}}}
            (candidate / f"confluence-{window}.json").write_text(json.dumps(payload))
        (candidate / "confluence-history.jsonl").write_text("candidate history")

    monkeypatch.setattr(release, "precompute_with_progress", precompute)
    if failure_phase == "publish":
        replace = os.replace

        def fail_partial(src, dst):
            if src.name == "confluence-90.json" and src.parent.name == "candidate":
                raise OSError("publication interrupted")
            return replace(src, dst)

        monkeypatch.setattr(release.os, "replace", fail_partial)
    additions = quality and (continuous or failure_phase in ("reader", None))
    if additions:
        for name in ("watch-reference.json", "market-projection.json"):
            (data / name).write_text("previous content")
            previous_files.append(data / name)
    args = SimpleNamespace(sha=SHA, previous_sha=PREVIOUS, source=tmp_path / "checkout",
                           quality_release=quality and not additions, add_funds=additions, continuous=continuous)
    def check_watch():
        assert _messages(release.DB) == ["live market", "new market"]
        raise RuntimeError("Reader rejected candidate")

    if failure_phase:
        error = {"concurrent": RuntimeError, "sidecar": RuntimeError, "version": RuntimeError,
                 "reader": RuntimeError, "standby": RuntimeError, "attach": RuntimeError,
                 "publish": OSError}.get(failure_phase, subprocess.CalledProcessError)
        with pytest.raises(error):
            release.activate(args, check_watch=check_watch if failure_phase == "reader" else None)
        assert all(path.read_text() == "previous content" for path in previous_files)
    else:
        release.activate(args)
        assert cockpit.read_text() == "candidate cockpit history"
        if additions:
            assert (data / "watch-reference.json").read_text() == "new reference"
            assert commands.index(["runuser", "-u", "flowingest", "-g", "flowapp", "--", "/usr/bin/true"]) < next(
                i for i, cmd in enumerate(commands) if cmd[0] == "git"
            )
            assert any(cmd[0] == "runuser" and str(release.DB) in cmd for cmd in commands)
        assert json.loads((data / "confluence-90.json").read_text())["kpis"]["n_signals"] == 1
        if not quality:
            assert (data / "watch-v1.db").read_text() == "candidate Watch history"
        assert "SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS=1" in release.WORKER_ENV.read_text()
        assert "SMARTMONEY_EDGAR_RATE_PER_SEC=1.0" in release.WORKER_ENV.read_text()
        assert f"SMARTMONEY_GIT_SHA={SHA}" in release.WORKER_ENV.read_text()
    assert not release.TEMP_UNIT.exists()
    assert ["systemctl", "start", "13flow-refresh.timer"] in commands
    assert (data / "form4-filings" / "validated-fixture.json").read_text() == "checkpoint retained"
    deploys = [cmd for cmd in commands if cmd[0] == "bash" and cmd[1].endswith("deploy-code-safe.sh")]
    assert len(deploys) == {"smoke": 2, "reader": 2, None: 1}.get(failure_phase, 0)
    if continuous:
        assert events[-1] == "closed"
        if failure_phase == "standby":
            assert events == ["standby-ready", "closed"]
        elif failure_phase == "attach":
            assert events == ["standby-ready", "prepare", "closed"]
        else:
            assert events[:7] == ["standby-ready", "prepare", "standby-probed",
                                  "standby-routed", "native-stopped", SHA, "native-routed"]
            if failure_phase == "smoke":
                assert events[7:] == ["standby-routed", "native-stopped", PREVIOUS, "native-routed", "closed"]
    if quality:
        assert _messages(next(data.glob("13flow-cache-*/saved/market.db"))) == ["live market"]
        added = ["other writer"] if failure_phase == "concurrent" else []
        assert _messages(release.DB) == ["live market"] + (added if failure_phase else ["new market"])
        assert _messages(watch) == ["live watch"] + ([] if failure_phase else ["new watch"])
        assert not any("l0g-risk.service" in cmd for cmd in commands)
        if failure_phase == "concurrent":
            assert ["systemctl", "start", "13flow-mcp", "13flow-pro", "13flow"] in commands
        if failure_phase == "publish":
            assert ["systemctl", "restart", "13flow", "13flow-pro", "13flow-mcp"] in commands
        with release.ingest_lock():
            pass


def test_generated_preflight_and_driver_are_valid_and_bounded(release):
    scope = {"source": Path("/var/lib/13flow/fixture/source"), "candidate": Path("/var/lib/13flow/fixture/candidate"),
             "preflight": Path("/var/lib/13flow/fixture/preflight.py"), "APP": release.APP, "DB": release.DB,
             "SHA": SHA, "shlex": shlex, "driver_body": release.driver_body, "quality": False,
             "args": SimpleNamespace(add_funds=False), "reuse": None, "cache_only": False}
    checked = set()
    for node in ast.walk(ast.parse(SCRIPT.read_text())):
        if (not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute)
                or node.func.attr != "write_text" or not isinstance(node.func.value, ast.Name)):
            continue
        name = node.func.value.id
        if name not in {"preflight", "driver"}:
            continue
        body = eval(compile(ast.Expression(node.args[0]), "<release-body>", "eval"), scope)
        if name == "preflight":
            compile(body, "<preflight>", "exec")
            assert "max_filings=1, strict=True" in body
        else:
            subprocess.run(["bash", "-n"], input=body, text=True, check=True)
            scope["quality"] = True
            staged = eval(compile(ast.Expression(node.args[0]), "<release-body>", "eval"), scope)
            subprocess.run(["bash", "-n"], input=staged, text=True, check=True)
            for script in (body, staged):
                assert "--confluence-budget-seconds 5400" in script
            assert "SMARTMONEY_DB=/var/lib/13flow/fixture/candidate/13flow.db" in staged
            assert "source " not in staged and ".env" not in staged
            assert staged.index("smartmoney.quality_release") < staged.index("--confluence")
            assert staged.index("--confluence") < staged.index("verify-quality-candidate.py")
        checked.add(name)
    assert checked == {"preflight", "driver"}
    cache_driver = release.driver_body(scope["source"], scope["candidate"], scope["preflight"],
                                       SHA, False, cache_only=True)
    subprocess.run(["bash", "-n"], input=cache_driver, text=True, check=True)
    assert f"SMARTMONEY_DB={release.DB}" in cache_driver
    assert "--confluence-windows 30,90,180 --reuse-form4-lists" in cache_driver
    assert not any(word in cache_driver for word in ("--sync", "quality_release", "refresh-data.sh"))


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_quality_backup_refuses_unclosed_live_snapshot(release, tmp_path, monkeypatch, suffix):
    db = tmp_path / "live.db"
    monkeypatch.setattr(release, "DB", db)
    _insert(db, "live market")
    (tmp_path / (db.name + suffix)).symlink_to(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="Unclosed"):
        release.backup_market(tmp_path / "saved", tmp_path / "candidate", os.getuid(), os.getgid())
    assert not (tmp_path / "saved").exists()


def test_quality_driver_stages_once_when_confluence_yields(release, tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    monkeypatch.setattr(release, "DATA", tmp_path)
    monkeypatch.setattr(release, "DB", tmp_path / "market.db")
    monkeypatch.setattr(release, "APP", tmp_path)
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/bin/bash\nset -eu\n'
        '[[ "$SMARTMONEY_DB" == "$SMARTMONEY_CACHE_DIR/market.db" ]] || exit 3\n'
        'echo "$*" >> "$SMARTMONEY_CACHE_DIR/commands"\n'
        'if [[ "$*" == *"run.py"* && ! -e "$SMARTMONEY_CACHE_DIR/checkpoint" ]]; then\n'
        '    touch "$SMARTMONEY_CACHE_DIR/checkpoint"\n'
        '    exit 75\n'
        'fi\n'
    )
    python.chmod(0o750)
    driver = release.driver_body(tmp_path, candidate, tmp_path / "probe.py", SHA, True, add_funds=True)
    for status in (75, 0):
        run = subprocess.run(["bash"], env={"PATH": os.defpath}, input=driver, text=True)
        assert run.returncode == status
    cmds = (candidate / "commands").read_text()
    assert cmds.count("smartmoney.quality_release") == cmds.count("probe.py") == 1
    assert cmds.count("verify-quality-candidate.py") == 1
    assert cmds.count("--form4-cache-dir") == cmds.count("run.py") == 2
    assert cmds.count("--add-funds") == 1
    assert cmds.count("--reuse-form4-lists") == 2
    for quality in (False, True):
        body = release.driver_body(tmp_path, candidate, tmp_path / "probe.py", SHA, quality)
        assert "--reuse-form4-lists" not in body and "--add-funds" not in body


@pytest.mark.parametrize("failure", [None, "baseline", "code", "link", "sidecar"])
def test_reuse_complete_manager_stage_requires_unchanged_baseline(release, monkeypatch, tmp_path, failure):
    data = tmp_path / "live"
    monkeypatch.setattr(release, "DATA", data)
    monkeypatch.setattr(release, "DB", data / "13flow.db")
    prior = tmp_path / "13flow-cache-abcdef0-abc_1234"
    work = tmp_path / "retry"
    for folder in (prior, work):
        (folder / "saved").mkdir(parents=True)
        (folder / "candidate").mkdir()
        (folder / "source/smartmoney").mkdir(parents=True)
        for name in ("baseline.json", "saved/13flow.db", "saved/watch-v1.db"):
            (folder / name).write_text(name)
        for name in ("source/run.py", "source/smartmoney/api.py"):
            (folder / name).write_text(name)

    staged = prior / "candidate"
    candidate = work / "candidate"
    names = ("13flow.db", "watch-v1.db", *release.CACHES, "watch-reference.json", ".pending-13f.json")
    for name in names:
        (staged / name).write_text("staged " + name)

    if failure == "baseline":
        (work / "saved/13flow.db").write_text("changed live data")
    elif failure == "code":
        (work / "source/run.py").write_text("changed calculations")
    elif failure == "link":
        (staged / "13flow.db").unlink()
        (staged / "13flow.db").symlink_to(work / "saved/13flow.db")
    elif failure == "sidecar":
        (staged / "13flow.db-wal").touch()
    if failure:
        with pytest.raises(RuntimeError):
            release.reuse_additions(prior, work, candidate, os.getuid(), os.getgid())
        assert not list(candidate.iterdir())
    else:
        release.reuse_additions(prior, work, candidate, os.getuid(), os.getgid())
        assert {file.name: file.read_text() for file in candidate.iterdir()} == {
            name: "staged " + name for name in names}
        driver = release.driver_body(work, candidate, work / "probe.py", SHA, True, True, reuse=True)
        assert "verify-quality-candidate.py" in driver
        assert "quality_release" not in driver and "run.py" not in driver


@pytest.mark.parametrize("failure", [None, "watch", "history", "reference", "code", "link", "missing"])
def test_cache_recovery_reuses_only_an_unchanged_baseline(release, monkeypatch, tmp_path, failure):
    data = tmp_path / "live"
    data.mkdir()
    monkeypatch.setattr(release, "DATA", data)
    prior = tmp_path / "13flow-cache-2032267-gvcdsppn"
    source, candidate = tmp_path / "new-source", tmp_path / "new-candidate"
    staged = prior / "candidate"
    staged.mkdir(parents=True)
    candidate.mkdir()
    (prior / "saved").mkdir()
    historical = b"live history\n"
    prior_watch = prior / "saved/watch-v1.db"
    prior_watch.write_bytes(b"watch before")
    watch = data / prior_watch.name
    watch.write_bytes(prior_watch.read_bytes())
    history = data / release.CACHES[-1]
    history.write_bytes(historical)
    reference = data / "watch-reference.json"
    reference.write_bytes(b"reference")
    (staged / reference.name).write_bytes(reference.read_bytes())
    for folder in (prior / "source", source):
        (folder / "smartmoney").mkdir(parents=True)
        (folder / "smartmoney/api.py").touch()
        (folder / "run.py").write_text("collection code")
    names = [*release.CACHES, watch.name, "trump-history-v1.json"]
    for name in names:
        (staged / name).write_bytes(b"new " + name.encode())
    (staged / history.name).write_bytes(historical + b"staged rows\n")
    existing = {watch: watch, history: history}
    if failure == "watch":
        watch.write_bytes(b"updated Watch")
    elif failure == "history":
        history.write_bytes(historical + b"advanced history\n")
    elif failure == "reference":
        reference.write_bytes(b"updated reference")
    elif failure == "code":
        (source / "run.py").write_text("changed collection code")
    elif failure == "link":
        (staged / "confluence-30.json").unlink()
        (staged / "confluence-30.json").symlink_to(prior_watch)
    elif failure == "missing":
        (staged / "confluence-30.json").unlink()
    args = (prior, source, candidate, existing, reference, os.getuid(), os.getgid())
    if failure:
        with pytest.raises(RuntimeError, match={
            "watch": "Watch baseline", "history": "Confluence history", "reference": "Watch reference",
            "code": "Calculation code", "link": "Unsafe snapshot", "missing": "Missing staged",
        }[failure]):
            release.reuse_caches(*args)
    else:
        release.reuse_caches(*args)
        assert {file.name: file.read_bytes() for file in candidate.iterdir()} == {
            name: (staged / name).read_bytes() for name in names}
        (candidate / watch.name).unlink()
        assert (staged / watch.name).is_file()


@pytest.mark.parametrize("resume", [False, True])
def test_cache_activation_checks_plan_before_collection_and_never_collects_on_resume(
        release, monkeypatch, tmp_path, resume):
    data, work = tmp_path / "data", tmp_path / "work"
    data.mkdir()
    work.mkdir()
    db, watch = data / "13flow.db", data / "watch-v1.db"
    db.write_bytes(b"live filing snapshot")
    _insert(watch, "live watch")
    unit = tmp_path / "override.conf"
    worker = tmp_path / "worker.env"
    touched = []
    monkeypatch.setattr(release, "DATA", data)
    monkeypatch.setattr(release, "DB", db)
    monkeypatch.setattr(release, "TEMP_UNIT", unit)
    monkeypatch.setattr(release, "TARGETS", [])
    monkeypatch.setattr(release, "STAMPED_FILES", [])
    monkeypatch.setattr(release, "CONFLUENCE_UNITS", [])
    monkeypatch.setattr(release, "WORKER_ENV", worker)
    monkeypatch.setattr(release, "active", lambda name: False)
    monkeypatch.setattr(release.os, "geteuid", lambda: 0)
    monkeypatch.setattr(release.os, "chown", lambda *args: None)
    monkeypatch.setattr(release.pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=os.getuid()))
    monkeypatch.setattr(release.grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=os.getgid()))
    monkeypatch.setattr(release, "public", lambda path: {"git_sha": PREVIOUS})
    monkeypatch.setattr(release, "release_workdir", lambda *args: work)
    (data / "edgar-ingest.lock").touch()

    def run(args, **kwargs):
        if args[0] == "git":
            with tarfile.open(fileobj=kwargs["stdout"], mode="w"):
                pass
        elif args[0] == "systemctl":
            assert args[1] != "start"

    def plan(*args, staged_caches):
        assert staged_caches
        touched.append("rolling plan")
        if not resume:
            raise RuntimeError("protected file differs")

    def reuse(prior, source, candidate, existing, reference, uid, gid):
        assert not unit.exists()
        assert _messages(existing[watch]) == ["live watch"]
        assert prior == tmp_path / "prior"
        _insert(candidate / watch.name, "recovered watch")
        (candidate / release.CACHES[-1]).touch()
        date = datetime.now(timezone.utc).isoformat()
        for window in (30, 90, 180):
            payload = {"generated_at": date, "signals": [{"score": 10}], "kpis": {"n_signals": 1},
                       "metadata": {"edgar_refresh_verified": True, "edgar_refresh": {
                           "issuers_checked": 1, "issuers_requested": 1, "issuer_failures": 0,
                           "oldest_source_checked_at": date}}}
            (candidate / f"confluence-{window}.json").write_text(json.dumps(payload))
        touched.append("saved caches")

    monkeypatch.setattr(release, "run", run)
    monkeypatch.setattr(release.runpy, "run_path",
                        lambda path: {"plan": plan} if path.endswith("rolling.py") else {"VERSION": None})
    monkeypatch.setattr(release, "reuse_caches", reuse)
    monkeypatch.setattr(release, "precompute_slices", lambda: pytest.fail("SEC collection started"))
    monkeypatch.setattr(release, "check_cache_scope", lambda *a: touched.append("cache scope"))
    monkeypatch.setattr(release, "publish_cache_release", lambda *a: touched.append("publication"))
    args = SimpleNamespace(sha=SHA, previous_sha=PREVIOUS, cache_only=True,
                           source=tmp_path, quality_release=False, add_funds=False,
                           resume_cache_stage=tmp_path / "prior" if resume else None)
    if resume:
        release.activate(args)
        assert touched == ["rolling plan", "saved caches", "cache scope", "publication"]
    else:
        with pytest.raises(RuntimeError, match="protected file differs"):
            release.activate(args)
        assert touched == ["rolling plan"]
    assert not unit.exists()
    assert db.read_bytes() == b"live filing snapshot"


def test_candidate_requires_exact_13f_deferrals(tmp_path, monkeypatch):
    from smartmoney import registry
    verify = runpy.run_path(str(SCRIPT.with_name("verify-quality-candidate.py")))["verify_expansion"]
    a, b = registry.ADDITIONAL_MANAGERS[:2]
    monkeypatch.setattr(registry, "ADDITIONAL_MANAGERS", [a, b])
    previous = {"trusted_ciks": ["old"], "comparable_ciks": ["old"], "excluded_ciks": ["excluded"]}
    accepted = ["old", a.cik.zfill(10)]
    pending = b.cik.zfill(10)
    gate = {"trusted_ciks": accepted, "comparable_ciks": accepted, "excluded_ciks": ["excluded"]}
    receipt = tmp_path / ".pending-13f.json"
    with pytest.raises(RuntimeError, match="Incomplete"):
        verify(previous, gate, 2, tmp_path)
    for rejected in (["old"], [pending, pending], [pending, a.cik.zfill(10)], ["unknown"]):
        receipt.write_text(json.dumps(rejected))
        with pytest.raises(RuntimeError, match="Invalid"):
            verify(previous, gate, 2, tmp_path)
    receipt.write_text(json.dumps([pending]))
    verify(previous, gate, 2, tmp_path)
    with pytest.raises(RuntimeError, match="Incomplete"):
        verify(previous, {**gate, "excluded_ciks": ["excluded", pending]}, 2, tmp_path)
    with pytest.raises(RuntimeError, match="Incomplete"):
        verify(previous, {**gate, "trusted_ciks": accepted + [pending]}, 2, tmp_path)
    with pytest.raises(RuntimeError, match="Incomplete"):
        verify(previous, gate, 3, tmp_path)


def test_candidate_rejects_lost_history_and_unexplained_symbols(tmp_path):
    verify = runpy.run_path(str(SCRIPT.with_name("verify-quality-candidate.py")))["verify_history"]
    before, after = tmp_path / "old", tmp_path / "new"
    periods = ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30"]
    for folder in (before, after):
        folder.mkdir()
        with closing(sqlite3.connect(folder / "market.db")) as db, db:
            for table in ("funds", "filings", "holdings", "filing_events"):
                db.execute(f"CREATE TABLE {table} (value TEXT)")
                db.execute(f"INSERT INTO {table} VALUES ('original')")
        with closing(sqlite3.connect(folder / "watch-v1.db")) as db, db:
            db.executescript("CREATE TABLE observations(seq INTEGER); INSERT INTO observations VALUES(1);"
                             "CREATE TABLE current(ticker TEXT); INSERT INTO current VALUES('AAPL');")
            if folder == before:
                db.execute("INSERT INTO current VALUES ('ABC')")
        (folder / "confluence-history.jsonl").write_bytes(b"first\n")
    args = before / "market.db", after / "market.db", periods, {"AAPL"}
    ref = after / "watch-reference.json"
    for date in (periods[1], periods[0]):
        ref.write_text(json.dumps({"asOf": periods[0], "from": periods[-1], "symbols": {
            "ABC": {"splits": {"status": "OK", "results": [{"ticker": "ABC", "execution_date": date}]}}}}))
        with pytest.raises(RuntimeError, match="Unexplained" if date == periods[1] else "No new"):
            verify(*args)
    history = after / "confluence-history.jsonl"
    history.write_bytes(b"other\nnew\n")
    with pytest.raises(RuntimeError, match="history changed"):
        verify(*args)
    history.write_bytes(b"first\nnew\n")
    verify(*args)
    for file, table in (("watch-v1.db", "observations"), ("market.db", "holdings")):
        with closing(sqlite3.connect(after / file)) as db, db:
            db.execute(f"DELETE FROM {table}")
        with pytest.raises(RuntimeError, match=table):
            verify(*args)


def test_stock_cpu_gate_blocks_slow_or_unprepared_workers(monkeypatch):
    verify = runpy.run_path(str(SCRIPT.with_name("verify-quality-candidate.py")))["verify_stock_cpu"]
    client = SimpleNamespace(application=SimpleNamespace(extensions={"warm_public_market": lambda: False}),
                             get=lambda route: SimpleNamespace(status_code=200))
    with pytest.raises(RuntimeError, match="preload"):
        verify(client)
    client.application.extensions["warm_public_market"] = lambda: True
    with monkeypatch.context() as context:
        context.setattr(verify.__globals__["time"], "process_time", iter(range(14)).__next__)
        with pytest.raises(RuntimeError, match="CPU budget"):
            verify(client)


def test_staged_candidate_uses_the_real_read_only_api(release, tmp_path, monkeypatch):
    from smartmoney.api_signals import confluence_payload
    from smartmoney.sample_confluence import sample_signals
    from tests.confluence_fixtures import dated_cache
    from tests.test_watch_panel_offline import client, refresh, seed
    spec = importlib.util.spec_from_file_location("verify", SCRIPT.with_name("verify-quality-candidate.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("SMARTMONEY_GIT_SHA", SHA)
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: pytest.fail("unexpected request"))
    db = tmp_path / "market.db"
    seed(db)
    api = client(tmp_path, monkeypatch)
    for days in (30, 90, 180):
        payload = confluence_payload(sample_signals(days), days)
        cache = tmp_path / f"confluence-{days}.json"
        cache.write_text(json.dumps(dated_cache(db, payload, days)))
    with pytest.raises(RuntimeError, match="watch/v2/panel"):
        module.verify(api, SHA)
    refresh(db, tmp_path)
    module.verify(api, SHA)
    panel = api.get("/api/watch/v2/panel").get_json()
    gate = api.get("/api/data-quality").get_json()["quality_gate"]
    baseline = {"stream": panel["stream"], "head": panel["head"], "gate": gate}
    module.verify(api, SHA, baseline)
    for changed in ({"head": panel["head"] + 1}, {"stream": "wrong"},
                    {"gate": {**gate, "comparable_ciks": ["not-in-candidate"]}}):
        with pytest.raises(RuntimeError, match="perimeter"):
            module.verify(api, SHA, {**baseline, **changed})
    with closing(sqlite3.connect(tmp_path / "watch-v1.db")) as watch, watch:
        watch.execute("UPDATE pages SET payload='{}'")
    with pytest.raises(RuntimeError, match="Invalid Watch page"):
        module.verify(api, SHA, baseline)
    with pytest.raises(RuntimeError, match="revision"):
        module.verify(api, PREVIOUS)
    payload["metadata"]["universe_coverage"]["input_sha256"] = "0" * 64
    cache.write_text(json.dumps(payload))
    with pytest.raises(RuntimeError, match="window=180"):
        module.verify(api, SHA)
