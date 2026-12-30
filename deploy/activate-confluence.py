#!/usr/bin/env python3
"""User-run activation: qualify caches before changing the served release."""
import argparse
import filecmp
import fcntl
import hashlib
import json
import re
import math
import os
import pwd
import grp
import runpy
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

APP = Path("/opt/13flow")
DATA = Path("/var/lib/13flow")
DB = DATA / "13flow.db"
DROPINS = Path("/etc/systemd/system/13flow-refresh.service.d")
TEMP_UNIT = DROPINS / "zzz-release-precompute.conf"
TARGETS = [DROPINS / "zz-confluence.conf", Path("/etc/13flow/13flow-confluence.env")]
CONFLUENCE_UNITS = [Path("/etc/systemd/system") / f"13flow-confluence.{kind}" for kind in ("service", "timer")]
WORKER_ENV = Path("/etc/13flow/13flow-confluence-worker.env")
STAMPED_FILES = [Path("/etc/systemd/system/13flow.service.d/version.conf"),
                 Path("/etc/systemd/system/13flow-pro.service.d/version.conf"),
                 Path("/etc/13flow/13flow-mcp.env")]
CACHES = [f"confluence-{w}.json" for w in (30, 90, 180)] + ["confluence-history.jsonl"]
DEPLOY_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
DEPLOY_COMMANDS = ("bash", "git", "flock", "journalctl", "systemctl", "systemd-analyze", "install",
                   "runuser", "rsync", "curl", "apache2ctl", "a2ensite")
# Pin the tested compact reader before an expansion can exceed V1 capacity.
WATCH_READER = "42b6c69fe2d3375c43f77569fb10b7f49eab759c8d1ab54aba1c98f79f43b178"
# A release gets longer slices than the scheduled worker. Keep the combined
# scan budget below the 24-hour lifetime of completed issuer checkpoints.
SLICE_MINUTES = 90
MAX_SLICES = 15


def run(args, **kwargs):
    return subprocess.run([str(arg) for arg in args], check=True, **kwargs)


def configure_host():
    # Privileged launchers can pass a minimal environment without PATH.
    # The publication and rollback scripts both need Debian's sbin tools.
    missing = [command for command in DEPLOY_COMMANDS if not shutil.which(command, path=DEPLOY_PATH)]
    if missing:
        raise SystemExit("Required deployment tools are missing: " + ", ".join(missing))
    os.environ["PATH"] = DEPLOY_PATH


def active(unit):
    result = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
    # A running Type=oneshot ingest is 'activating' until it finishes.
    return result.stdout.strip() in {"active", "activating", "reloading", "deactivating"}


def public(path):
    with urllib.request.urlopen("https://13flow.eu" + path, timeout=20) as response:
        return json.load(response)


def install(source, target, mode=0o644):
    run(["install", "-o", "root", "-g", "root", "-m", f"{mode:o}", source, target])


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sha", required=True, help="exact release commit")
    parser.add_argument("--previous-sha", required=True, help="expected currently served commit")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--quality-release", action="store_true",
                       help="stage the 13F quality repair and its dependent caches on a database copy")
    modes.add_argument("--add-funds", action="store_true",
                       help="stage only new managers on an already migrated database copy")
    modes.add_argument("--cache-only", action="store_true",
                       help="recompute Confluence and Watch against the existing 13F snapshot, then roll web workers")
    parser.add_argument("--reuse-staged", type=Path,
                        help="revalidate a complete add-funds stage against the unchanged live baseline")
    parser.add_argument("--resume-cache-stage", type=Path,
                        help="publish a completed cache-only stage after offline validation")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1],
                        help="Git checkout containing the release (default: this script's checkout)")
    args = parser.parse_args(argv)
    if not all(re.fullmatch(r"[0-9a-f]{40}", value) for value in (args.sha, args.previous_sha)):
        parser.error("Both revisions must be exact 40-character hexadecimal commits.")
    if args.reuse_staged is not None and not args.add_funds:
        parser.error("--reuse-staged requires --add-funds.")
    if args.resume_cache_stage is not None and not args.cache_only:
        parser.error("--resume-cache-stage requires --cache-only.")
    args.continuous = args.add_funds
    return args


@contextmanager
def ingest_lock():
    # This file belongs to the ingest user. Never create a root-owned lock
    # that would prevent the ordinary refresh units from running afterwards.
    fd = os.open(DATA / "edgar-ingest.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as lock:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("Invalid ingestion lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("SEC ingestion is busy; no changes made.") from None
        yield


def snapshot_stamp(path):
    """Observe closed snapshots only, including absence. Reject dangling sidecar links."""
    for suffix in ("-wal", "-shm", "-journal"):
        if os.path.lexists(str(path) + suffix):
            raise RuntimeError(f"Unclosed SQLite snapshot: {path.name}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RuntimeError(f"Unsafe snapshot: {path.name}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def check_snapshot(path):
    if not snapshot_stamp(path):
        raise RuntimeError(f"Missing SQLite snapshot: {path.name}")
    with path.open("rb") as f:
        header = f.read(20)
    # Do not let a privileged connection create WAL/SHM files in a directory
    # owned by the ingest user. Both Store.close and refresh-data use DELETE.
    if not header.startswith(b"SQLite format 3\0") or header[18:20] != b"\x01\x01":
        raise RuntimeError(f"Expected rollback journal SQLite snapshot: {path.name}")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise RuntimeError(f"Invalid SQLite snapshot: {path.name}")


def backup_market(saved, candidate, uid, gid, *, seed=True):
    check_snapshot(DB)
    backup = saved / DB.name
    with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as src, \
            closing(sqlite3.connect(backup)) as dst:
        src.backup(dst)
    backup.chmod(0o640)
    check_snapshot(backup)
    if seed:
        with backup.open("rb") as src, (candidate / DB.name).open("xb") as dest:
            shutil.copyfileobj(src, dest)
            os.fchown(dest.fileno(), uid, gid)
            os.fchmod(dest.fileno(), 0o640)
    return backup


def source_digest(source):
    digest = hashlib.sha256()
    modules = sorted(p.relative_to(source) for p in (source / "smartmoney").rglob("*.py"))
    if not modules:
        raise RuntimeError("Missing calculation modules")
    for path in [Path("run.py"), *modules]:
        digest.update(path.as_posix().encode() + b"\x00")
        digest.update(hashlib.sha256((source / path).read_bytes()).digest())
    return digest.hexdigest()


def check_stage(prior, directories):
    if (prior.parent != DATA.parent or prior.resolve(strict=True) != prior
            or not re.fullmatch(r"13flow-cache-[0-9a-f]{7}-[a-z0-9_]{8}", prior.name)):
        raise RuntimeError("Expected a complete local release staging directory")
    for path in (prior, *(prior / name for name in directories)):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise RuntimeError("Unprotected release baseline")


def copy_staged(staged, candidate, names, uid, gid):
    for name in names:
        item = staged / name
        stamp = snapshot_stamp(item)
        if not stamp:
            raise RuntimeError(f"Missing staged input: {name}")
        fd = os.open(item, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as src, (candidate / name).open("xb") as dest:
            info = os.fstat(src.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or info.st_nlink != 1
                    or (info.st_dev, info.st_ino) != stamp[:2]):
                raise RuntimeError(f"Unsafe staged input: {name}")
            shutil.copyfileobj(src, dest)
            if snapshot_stamp(item) != stamp:
                raise RuntimeError(f"Staged input changed while copying: {name}")
            os.fchown(dest.fileno(), uid, gid)
            os.fchmod(dest.fileno(), 0o640)


def reuse_additions(prior, work, candidate, uid, gid):
    check_stage(prior, ("saved", "source"))
    before = source_digest(prior / "source")
    after = source_digest(work / "source")
    # The complete dc8b437 import predates stock preloading and per-manager
    # deferrals. Pin both reviewed trees and require the entire roster on replay.
    if before != after and (before, after) != (
        "f1170926d8f582ef0938431baa538ef79a85c19a1af20de1c1e8496e0d6b60d0",
        "733eeb2a684a0a135cb8e8bd6c0eb4e95362db7550c317b013df51b9cb6f41b1",
    ):
        raise RuntimeError("Calculation code changed since staging")
    for name in ("baseline.json", f"saved/{DB.name}", "saved/watch-v1.db"):
        previous, current = prior / name, work / name
        if not snapshot_stamp(previous) or not filecmp.cmp(previous, current, shallow=False):
            raise RuntimeError(f"Live baseline changed since staging: {current.name}")

    staged = prior / "candidate"
    if staged.is_symlink() or not staged.is_dir():
        raise RuntimeError("Missing or unsafe staged candidate")
    names = [DB.name, "watch-v1.db", *CACHES]
    if os.path.lexists(staged / ".pending-13f.json"):
        if before != after:
            raise RuntimeError("Cross-version replay requires a complete original roster")
        names.append(".pending-13f.json")
    names += [name for name in ("watch-reference.json", "trump-history-v1.json")
              if os.path.lexists(staged / name)]
    copy_staged(staged, candidate, names, uid, gid)
    print("Saved 13F and Watch snapshots reused; validating all outputs.", flush=True)


def reuse_caches(prior, source, candidate, existing, reference, uid, gid):
    check_stage(prior, ("saved", "source", "candidate"))
    if source_digest(prior / "source") != source_digest(source):
        raise RuntimeError("Calculation code changed since staging")
    staged = prior / "candidate"
    watch = "watch-v1.db"
    original_watch, current_watch = prior / "saved" / watch, existing[DATA / watch]
    if not current_watch or not snapshot_stamp(original_watch) or not filecmp.cmp(
            original_watch, current_watch, shallow=False):
        raise RuntimeError("Live Watch baseline changed since staging")
    prior_reference = staged / reference.name
    if bool(snapshot_stamp(prior_reference)) != bool(snapshot_stamp(reference)) or (
            reference.exists() and not filecmp.cmp(prior_reference, reference, shallow=False)):
        raise RuntimeError("Watch reference changed since staging")
    history = CACHES[-1]
    current_history = existing[DATA / history]
    cockpit = "trump-history-v1.json"
    names = [*CACHES, watch]
    if snapshot_stamp(staged / cockpit):
        names.append(cockpit)
    copy_staged(staged, candidate, names, uid, gid)
    if current_history:
        with current_history.open("rb") as live, (candidate / history).open("rb") as recovered:
            while block := live.read(1024 * 1024):
                if recovered.read(len(block)) != block:
                    raise RuntimeError("Live Confluence history advanced since staging")
    print("Three staged windows reused. Validating against the live 13F snapshot without collection.", flush=True)


def check_cache_scope(source, candidate):
    # Read the single public calculation setting from the protected worker file.
    # Check with the release's own reader and keep the market DB read-only.
    prefix = "SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS="
    values = [line[len(prefix):] for line in WORKER_ENV.read_text().splitlines() if line.startswith(prefix)]
    if values and (len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,8}", values[0])):
        raise RuntimeError("Unexpected Confluence scan threshold")
    run(["runuser", "-u", "flowingest", "-g", "flowapp", "--", "/usr/bin/env",
         prefix + (values[0] if values else "3"), APP / ".venv/bin/python", "-IB", "-c",
         """
import sys
sys.path.insert(0, sys.argv[1])
from smartmoney.confluence_cache import cache_health
for window in (30, 90, 180):
    status = cache_health(sys.argv[2], window, directory=sys.argv[3])
    if not status["edgar_refresh_verified"]:
        sys.exit(f"Confluence {window}d: {status['cache_status']}. No files published.")
""", source, DB, candidate], timeout=120)


def release_workdir(sha, quality):
    # Never run the root deployment script out of an ingest-writable parent.
    parent = DATA.parent if quality else DATA
    if quality and (DATA.is_symlink() or parent.resolve() != parent
                    or parent.stat().st_uid != 0 or parent.stat().st_mode & 0o022
                    or parent.stat().st_dev != DATA.stat().st_dev):
        raise RuntimeError("Release requires a protected staging parent on the same filesystem")
    return Path(tempfile.mkdtemp(prefix=f"13flow-cache-{sha[:7]}-", dir=parent))


def driver_body(source, candidate, preflight, sha, quality, add_funds=False, reuse=False, *, cache_only=False):
    db = candidate / DB.name if quality else DB
    python = shlex.quote(str(APP / ".venv/bin/python"))
    setup = (
        "#!/bin/bash\nset -euo pipefail\numask 027\n"
        f'[[ "${{SMARTMONEY_DB:-{DB}}}" == {shlex.quote(str(DB))} ]] || exit 3\n'
        f"export SMARTMONEY_DB={shlex.quote(str(db))}\n"
        f"export SMARTMONEY_CACHE_DIR={shlex.quote(str(candidate))}\n"
        f"export SMARTMONEY_GIT_SHA={sha}\n"
        'export SMARTMONEY_EDGAR_RATE_PER_SEC=${SMARTMONEY_EDGAR_RATE_PER_SEC:-1.0}\n'
        f"cd {shlex.quote(str(source))}\n"
    )
    probe = f"{python} {shlex.quote(str(preflight))}\n"
    compute = (f'{python} -u run.py --db "$SMARTMONEY_DB" --confluence '
               f'--confluence-budget-seconds {SLICE_MINUTES * 60}')
    if cache_only:
        # Reuse verified, fresh Form 4 lists when available. Run only Confluence.
        return setup + "exec " + compute + " --confluence-windows 30,90,180 --reuse-form4-lists\n"
    if not quality:
        return setup + probe + "exec " + compute + "\n"
    verify = f'exec {python} -I deploy/verify-quality-candidate.py\n'
    if reuse:
        return setup + verify
    additions = " --add-funds" if add_funds else ""
    if add_funds:
        compute += " --reuse-form4-lists"
    # Only the staged DB is mutable. On a planned exit 75 the next invocation
    # resumes the same issuer batch without repeating the 13F import.
    return (
        setup
        + 'if [[ ! -f "$SMARTMONEY_CACHE_DIR/.quality-ready" ]]; then\n'
        + probe
        + f'{python} -u -m smartmoney.quality_release --db "$SMARTMONEY_DB"{additions} || exit 1\n'
        + 'touch "$SMARTMONEY_CACHE_DIR/.quality-ready"\nfi\n'
        + compute + f" --form4-cache-dir {shlex.quote(str(DATA / 'form4-filings'))}\n"
        + verify
    )


def precompute_with_progress():
    # Follow only this invocation's new logs; never print service environment files.
    journal = subprocess.Popen(["journalctl", "--unit=13flow-refresh.service", "--follow",
                                "--lines=0", "--no-pager", "--output=cat"])
    try:
        run(["systemctl", "start", "13flow-refresh.service"])
        status = int(subprocess.check_output(
            ["systemctl", "show", "13flow-refresh.service", "-p", "ExecMainStatus", "--value"], text=True).strip())
        if status not in (0, 75):
            raise RuntimeError(f"Unexpected precompute exit status: {status}")
        return status
    except subprocess.CalledProcessError:
        run(["journalctl", "--unit=13flow-refresh.service", "--lines=60",
             "--no-pager", "--output=cat"])
        raise
    finally:
        journal.terminate()
        try:
            journal.wait(timeout=5)
        except subprocess.TimeoutExpired:
            journal.kill()
            journal.wait()


def precompute_slices():
    # 75 is a planned yield, NEVER an upstream failure or a killed process.
    # A failed start propagates immediately without retrying provider errors.
    for number in range(1, MAX_SLICES + 1):
        print(f"Confluence work slice {number}/{MAX_SLICES} ({SLICE_MINUTES} minute budget).", flush=True)
        if precompute_with_progress() != 75:
            return
    raise RuntimeError(f"Confluence remains incomplete after {MAX_SLICES} slices; checkpoints retained.")


def watch_state(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        return json.loads(db.execute("SELECT payload FROM meta WHERE id=1").fetchone()[0])


def publish_cache_release(source, candidate, existing, args, check_watch):
    """Keep MCP and the filing database out of the web/cache transaction."""
    zen = runpy.run_path(str(source / "deploy/13flow-deploy"))
    rolling = runpy.run_path(str(source / "deploy/rolling.py"))
    live_watch = DATA / "watch-v1.db"
    _, stream, head = zen["producer"](args.previous_sha)
    before, after = watch_state(live_watch), watch_state(candidate / live_watch.name)
    if (after["stream"] != stream or after["head"] != head
            or after["input_sha256"] != before["input_sha256"]
            or datetime.fromisoformat(after["observed"]) <= datetime.fromisoformat(before["observed"])):
        raise RuntimeError("The recalculated Watch panel does not match the live filing snapshot.")
    names = [*CACHES, live_watch.name]
    anomaly = "trump-history-v1.json"
    if snapshot_stamp(candidate / anomaly):
        names.append(anomaly)
    uid, gid = pwd.getpwnam("flowingest").pw_uid, grp.getgrnam("flowapp").gr_gid

    def switch_caches(forward):
        for name in names:
            target = DATA / name
            if forward:
                os.replace(candidate / name, target)
            elif (backup := existing[target]) is not None:
                restored = candidate / ("restore-" + name)
                shutil.copy2(backup, restored)
                os.chown(restored, uid, gid)
                os.replace(restored, target)
            else:
                target.unlink(missing_ok=True)

    def validate(sha):
        zen["run"]("bash", "deploy/smoke-public.sh", cwd=APP, user="flowapp",
                   env={"EXPECTED_SHA": sha}, timeout=300)
        if sha == args.sha:
            rows = public("/api/stocks/MNST")["movements"]
            schroder = next((row for row in rows if row["cik"] == "0001086619"
                             and row["previous_quarter"] == "2026-06-30"
                             and row["current_quarter"] == "2026-09-30"), None)
            if schroder and (schroder["prev_shares"], schroder["curr_shares"]) == (9905932, 15781533):
                if (schroder["move"] != "TRIM"
                        or not math.isclose(schroder["share_change_pct"], -0.2034301769888992)):
                    raise RuntimeError("The live MNST movement does not match the split-adjusted regression case.")
        if zen["producer"](sha)[1:] != (stream, head):
            raise RuntimeError("The filing journal changed during activation.")
        if check_watch:
            check_watch(sha)

    rolling["deploy"](source, args.previous_sha, args.sha, validate,
                      zen["check_jobs"], zen["run"], APP, DATA, zen["VERSION"], WORKER_ENV,
                      switch_caches=switch_caches)


def activate(args, *, check_watch=None):
    if args.quality_release or args.add_funds:
        if os.geteuid() != 0:
            raise SystemExit("Run this activation personally with sudo.")
        with ingest_lock():
            return _activate(args, quality=True, check_watch=check_watch)
    return _activate(args, quality=False, check_watch=check_watch)


def _activate(args, *, quality, check_watch=None):
    SHA, PREVIOUS_SHA = args.sha, args.previous_sha
    CHECKOUT = args.source.resolve()
    reuse = getattr(args, "reuse_staged", None)
    resume = getattr(args, "resume_cache_stage", None)
    cache_only = getattr(args, "cache_only", False)
    continuous = getattr(args, "continuous", False)
    traffic = None
    if os.geteuid() != 0:
        raise SystemExit("Run this activation personally with sudo.")
    if TEMP_UNIT.exists() or TEMP_UNIT.is_symlink():
        raise SystemExit("A temporary refresh override already exists; no changes made.")
    if active("13flow-refresh.service") or active("13flow-confluence.service"):
        raise SystemExit("Ingestion is already running; no changes made.")
    if cache_only:
        # Refuse a busy collector before building or backing up the candidate.
        with ingest_lock():
            pass
    if public("/api/version").get("git_sha") != PREVIOUS_SHA:
        raise SystemExit("Unexpected production revision; no changes made.")
    run(["flock", "--version"], stdout=subprocess.DEVNULL)
    if args.add_funds:
        run(["runuser", "-u", "flowingest", "-g", "flowapp", "--", "/usr/bin/true"])
    work = release_workdir(SHA, quality or cache_only)
    gid = grp.getgrnam("flowapp").gr_gid
    uid = pwd.getpwnam("flowingest").pw_uid
    os.chown(work, 0, gid)
    work.chmod(0o750)
    saved = work / "saved"
    saved.mkdir(mode=0o700)
    source = work / "source"
    source.mkdir(mode=0o750)
    archive = saved / "source.tar"
    with archive.open("wb") as output:
        run(["git", "--no-replace-objects", "-c", f"safe.directory={CHECKOUT}",
             "-C", CHECKOUT, "archive", "--format=tar", SHA], stdout=output)
    with tarfile.open(archive) as bundle:
        bundle.extractall(source, filter="data")
    for path in [source, *source.rglob("*")]:
        if path.is_symlink():
            raise SystemExit("Unexpected source symlink; no changes made.")
        os.chown(path, 0, gid)
        path.chmod(0o750 if path.is_dir() else 0o640)
    if cache_only:
        zen = runpy.run_path(str(source / "deploy/13flow-deploy"))
        rolling = runpy.run_path(str(source / "deploy/rolling.py"))
        rolling["plan"](source, APP, zen["VERSION"], WORKER_ENV, PREVIOUS_SHA, SHA, staged_caches=True)
    if continuous:
        zen = runpy.run_path(str(source / "deploy/13flow-deploy"))
        rolling = runpy.run_path(str(source / "deploy/rolling.py"))
        availability = runpy.run_path(str(source / "deploy/availability.py"))
        traffic = availability["Availability"](source, APP, zen["run"], rolling["atomic"],
                                                PREVIOUS_SHA, rolling["projection"])
    route_env = {"PRESERVE_13FLOW_ROUTE": "1" if continuous else "0"}
    candidate = work / "candidate"
    candidate.mkdir(mode=0o750)
    os.chown(candidate, 0 if resume else uid, gid)
    candidate.chmod(0o750)
    watch_db = DATA / "watch-v1.db"
    watch_target = candidate / watch_db.name
    cockpit = DATA / "trump-history-v1.json"
    reference = DATA / "watch-reference.json"
    projection = DATA / "market-projection.json"
    inputs = [DB, watch_db, cockpit, reference, *(DATA / name for name in CACHES)]
    if args.add_funds:
        inputs.append(projection)
    stamps = {path: snapshot_stamp(path) for path in inputs} if quality or cache_only else {}
    existing = {}
    for index, target in enumerate([*(DATA / name for name in CACHES), cockpit, *TARGETS, *STAMPED_FILES,
                                    *CONFLUENCE_UNITS, WORKER_ENV, *([reference, projection] if args.add_funds else [])]):
        if target.is_symlink():
            raise SystemExit("Unexpected target symlink; no changes made.")
        backup = saved / str(index)
        existing[target] = backup if target.exists() else None
        if target.exists():
            shutil.copy2(target, backup)
    history = DATA / CACHES[-1]
    if history.exists() and reuse is None and resume is None:
        shutil.copy2(history, candidate / history.name)
        os.chown(candidate / history.name, uid, gid)
        (candidate / history.name).chmod(0o640)
    preflight = work / "preflight.py"
    preflight.write_text(
        "import os, sys\n"
        f"sys.path.insert(0, {str(source)!r})\n"
        "from smartmoney.api import _StoreConfluence\n"
        "from smartmoney.forms4 import Form4Client\n"
        "ua = os.environ.get('SEC_UA', '')\n"
        "if not ua or 'you@example.com' in ua:\n"
        "    raise SystemExit('A configured SEC contact is required; no cache changes made.')\n"
        "provider = _StoreConfluence(os.environ['SMARTMONEY_DB'], ua)\n"
        "index = provider._issuer_index()\n"
        "if not index:\n"
        "    raise SystemExit('SEC company index unavailable; no cache changes made.')\n"
        "ticker = sorted(index)[0]\n"
        "Form4Client(user_agent=ua).insider_filings(index[ticker], window_days=30, max_filings=1, strict=True)\n"
        "print('SEC preflight passed: company index and one bounded filing lookup.', flush=True)\n"
    )
    os.chown(preflight, 0, gid)
    preflight.chmod(0o640)
    driver = work / "precompute.sh"
    driver.write_text(driver_body(source, candidate, preflight, SHA, quality, args.add_funds,
                                  reuse is not None, cache_only=cache_only))
    os.chown(driver, 0, gid)
    driver.chmod(0o750)
    timer_was_active = active("13flow-refresh.timer")
    confluence_timer_was_active = active("13flow-confluence.timer")
    changed = False
    deployed = False
    attempted_deploy = False
    readers_stopped = False
    readers = ["13flow-mcp", "13flow-pro", "13flow"]
    phase = "precompute"
    try:
        run(["systemctl", "stop", "13flow-refresh.timer"])
        if confluence_timer_was_active:
            run(["systemctl", "stop", "13flow-confluence.timer"])
        if active("13flow-refresh.service") or active("13flow-confluence.service"):
            raise RuntimeError("Ingestion started during preparation; refusing to overlap it.")
        # Only the ingest user writes the optional Watch database. Copy its
        # closed snapshot after both writers have stopped, preserving history.
        if quality:
            gate = public("/api/data-quality")["quality_gate"]
            journal = public("/api/events/filings?limit=1")
            if (not gate["trusted_ciks"] or not gate["comparable_ciks"] or not gate["current_quarter"]
                    or journal["status"] != "ok" or journal["producer_revision"] != PREVIOUS_SHA
                    or not journal["stream_id"] or journal["head"] <= 0):
                raise RuntimeError("Missing live quality or journal baseline")
            baseline = work / "baseline.json"
            baseline.write_text(json.dumps({
                "gate": {k: gate[k] for k in ("current_quarter", "trusted_ciks", "comparable_ciks", "excluded_ciks")},
                "stream": journal["stream_id"], "head": journal["head"],
                "previous_db": str(DB) if args.add_funds else None,
            }))
            os.chown(baseline, 0, gid)
            baseline.chmod(0o640)
            existing[DB] = backup_market(saved, candidate, uid, gid, seed=reuse is None)
            print(f"SQLite backup verified: {existing[DB]}", flush=True)
        for item in (watch_db, reference):
            if item.is_symlink() or (item.exists() and not item.is_file()):
                raise RuntimeError("Unexpected Watch cache target")
            if item.exists():
                if item == watch_db:
                    if any(Path(str(item) + suffix).exists() for suffix in ("-journal", "-wal")):
                        raise RuntimeError("Watch writer has not closed its snapshot")
                    existing[item] = saved / item.name
                    shutil.copy2(item, existing[item])
                if reuse is None and resume is None:
                    with item.open("rb") as src, (candidate / item.name).open("xb") as dest:
                        shutil.copyfileobj(src, dest)
                        os.fchown(dest.fileno(), uid, gid)
                        os.fchmod(dest.fileno(), 0o640)
        existing.setdefault(watch_db, None)
        if reuse is not None:
            reuse_additions(reuse, work, candidate, uid, gid)
        if resume is not None:
            phase = "cache revalidation"
            reuse_caches(resume, source, candidate, existing, reference, uid, gid)
        protections = ""
        if quality:
            protections = (f"User=flowingest\nGroup=flowapp\nReadWritePaths={candidate}\n"
                           f"ReadOnlyPaths={DB} -{watch_db}\n")
        elif cache_only:
            protections = (f"EnvironmentFile={WORKER_ENV}\nUser=flowingest\nGroup=flowapp\n"
                           f"ReadWritePaths={candidate} {DATA}\nReadOnlyPaths={DB} -{watch_db}\n")
        # Allow extra time for the SEC import and snapshot checks outside the scan.
        # Snapshot verification and projection warming need more memory than the
        # routine collector. Keep a bound without making the CPU check swap-bound.
        memory = "MemoryMax=2G\n" if args.add_funds or cache_only else ""
        if resume is None:
            TEMP_UNIT.write_text(
                f"[Service]\n{memory}TimeoutStartSec=3h\nSuccessExitStatus=75\nExecStart=\n"
                f"{protections}ExecStart=/bin/bash {driver}\n"
            )
            TEMP_UNIT.chmod(0o644)
            run(["systemctl", "daemon-reload"])
            print("Precomputing complete SEC caches; existing production caches stay served.", flush=True)
            precompute_slices()
        if quality or cache_only:
            # Freeze names in the staging directory now that the unit has exited.
            os.chown(candidate, 0, gid)
            candidate.chmod(0o750)
            outputs = [watch_db.name, *CACHES]
            if quality:
                outputs.append(DB.name)
            if args.add_funds and (reference.exists() or os.path.lexists(candidate / reference.name)):
                outputs.append(reference.name)
            for name in outputs:
                staged = candidate / name
                if not snapshot_stamp(staged) or staged.stat().st_uid != uid:
                    raise RuntimeError(f"Missing or unsafe candidate output: {name}")
                staged.chmod(0o640)
            if quality:
                check_snapshot(candidate / DB.name)
            check_snapshot(watch_target)
        for window in (30, 90, 180):
            payload = json.loads((candidate / f"confluence-{window}.json").read_text())
            meta = payload.get("metadata") or {}
            receipt = meta.get("edgar_refresh") or {}
            generated = datetime.fromisoformat(payload["generated_at"])
            age = (datetime.now(timezone.utc) - generated).total_seconds()
            oldest = datetime.fromisoformat(receipt["oldest_source_checked_at"])
            source_age = (datetime.now(timezone.utc) - oldest).total_seconds()
            signals = payload.get("signals") or []
            assert 0 <= age <= 26 * 3600
            assert age <= source_age <= 26 * 3600
            assert meta.get("edgar_refresh_verified") is True
            assert receipt.get("issuers_checked", 0) > 0
            assert receipt.get("issuers_checked") == receipt.get("issuers_requested")
            assert receipt.get("issuer_failures") == 0
            assert signals and payload["kpis"]["n_signals"] == len(signals)
            assert all(math.isfinite(s["score"]) and 0 <= s["score"] <= 100 for s in signals)
            print(json.dumps({"window_days": window, "signals": len(signals),
                              "issuers_checked": receipt["issuers_checked"],
                              "unmapped_tickers": len((meta.get("universe_coverage") or {}).get("excluded_tickers", [])),
                              "generated_at": payload["generated_at"]}), flush=True)
        print("All three cache windows qualified.", flush=True)
        if cache_only:
            with ingest_lock():
                if (public("/api/version").get("git_sha") != PREVIOUS_SHA
                        or any(snapshot_stamp(path) != stamp for path, stamp in stamps.items())):
                    raise RuntimeError("Served revision or input snapshots changed during calculation.")
                if resume is None:
                    TEMP_UNIT.unlink()
                    run(["systemctl", "daemon-reload"])
                check_cache_scope(source, candidate)
                phase = "rolling cache publication"
                publish_cache_release(source, candidate, existing, args, check_watch)
            print(json.dumps({"activated_sha": SHA, "public_smoke": "passed",
                              "cache_windows": [30, 90, 180], "backup_directory": str(work)}), flush=True)
            return
        # Preserve the actual candidate's scan threshold and SEC cadence, including
        # settings inherited from host-specific refresh-service drop-ins.
        policy = meta["collection_policy"]
        scan_min, rate = policy["scan_min_funds"], policy["sec_rate_per_sec"]
        assert type(scan_min) is int and scan_min >= 1
        assert type(rate) in (int, float) and math.isfinite(rate) and 0 < rate <= 10
        worker_env = work / "confluence-worker.env"
        worker_env.write_text(f"SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS={scan_min}\n"
                              f"SMARTMONEY_EDGAR_RATE_PER_SEC={rate}\n"
                              f"SMARTMONEY_GIT_SHA={SHA}\n"
                              f"SMARTMONEY_CACHE_DIR={DATA}\n")
        worker_env.chmod(0o600)
        if quality:
            # A second deployment, an operator import, or a stale WAL must
            # never be overwritten by a batch calculated from an old snapshot.
            if public("/api/version").get("git_sha") != PREVIOUS_SHA:
                raise RuntimeError("Served revision changed during staging")
            phase = "publication"
            if traffic:
                zen["check_jobs"]()
                traffic.start(work, [path for path in inputs if path != projection])
                if any(snapshot_stamp(path) != stamp for path, stamp in stamps.items()):
                    raise RuntimeError("Data changed while warming the standby")
                zen["check_jobs"]()
                traffic.prepare(work)
                traffic.probe(True, PREVIOUS_SHA)
                traffic.switch(True)
            readers_stopped = True
            run(["systemctl", "stop", *readers])
            if any(snapshot_stamp(path) != stamp for path, stamp in stamps.items()):
                raise RuntimeError("Data changed during staging")
        phase = "publication"
        changed = True
        if quality:
            os.replace(candidate / DB.name, DB)
        for name in CACHES:
            os.replace(candidate / name, DATA / name)
        if watch_target.is_file() and not watch_target.is_symlink():
            staged_history = candidate / cockpit.name
            if snapshot_stamp(staged_history):
                if staged_history.stat().st_uid != uid:
                    raise RuntimeError("Unexpected cockpit history owner")
                staged_history.chmod(0o640)
                os.replace(staged_history, cockpit)
            os.replace(watch_target, watch_db)
        if args.add_funds:
            if (candidate / reference.name).exists():
                os.replace(candidate / reference.name, reference)
            # The staged read model is bound to the old path and inode stamp.
            # Rebuild it as the ingest user before any worker starts.
            print("Publishing the verified market read model.", flush=True)
            run(["runuser", "-u", "flowingest", "-g", "flowapp", "--",
                 APP / ".venv/bin/python", "-I", "-B", "-c",
                 "import sys; sys.path.insert(0,sys.argv[1]); "
                 "from smartmoney.public_projection import publish; publish(sys.argv[2],sys.argv[3])",
                 source, DB, DATA])
        deploy_dir = work / "deployment"
        deploy_dir.mkdir(mode=0o700)
        log = saved / "deploy.log"
        attempted_deploy = True
        print("Installing the release and restarting 13FLOW services.", flush=True)
        with log.open("w") as output:
            run(["bash", source / "deploy/deploy-code-safe.sh"],
                env={**os.environ, **route_env, "SHA": SHA, "SRC": str(source), "BACKUP_DIR": str(deploy_dir)},
                stdout=output, stderr=subprocess.STDOUT)
        deployed = True
        install(source / "deploy/13flow-refresh-confluence.conf", TARGETS[0])
        install(source / "deploy/13flow-confluence.env", TARGETS[1])
        install(worker_env, WORKER_ENV, mode=0o600)
        for unit in CONFLUENCE_UNITS:
            install(source / "deploy" / unit.name, unit)
        run(["systemd-analyze", "verify", *CONFLUENCE_UNITS])
        TEMP_UNIT.unlink()
        run(["systemctl", "daemon-reload"])
        budget = subprocess.check_output(
            ["systemctl", "show", "13flow-refresh.service", "-p", "TimeoutStartUSec", "--value"], text=True
        ).strip()
        assert budget == "2h", f"Unexpected refresh budget: {budget}"
        if traffic:
            traffic.probe(False, SHA)
            traffic.switch(False)
        phase = "public verification"
        with (saved / "smoke.log").open("w") as output:
            run(["bash", APP / "deploy/smoke-public.sh"],
                env={**os.environ, "EXPECTED_SHA": SHA}, stdout=output, stderr=subprocess.STDOUT)
        if check_watch:
            phase = "Watch verification"
            check_watch()
        print(json.dumps({"activated_sha": SHA, "public_smoke": "passed",
                          "cache_windows": [30, 90, 180], "backup_directory": str(work)}), flush=True)
    except BaseException:
        if (not cache_only or TEMP_UNIT.exists()) and active("13flow-refresh.service"):
            subprocess.run(["systemctl", "stop", "13flow-refresh.service"])
        if changed:
            if traffic:
                # Restore service on the old snapshot before touching the native workers.
                traffic.switch(True)
            if quality:
                run(["systemctl", "stop", *readers])
                snapshot_stamp(DB)
                snapshot_stamp(watch_db)
            for target, backup in existing.items():
                if backup is None:
                    target.unlink(missing_ok=True)
                elif target.parent == DATA:
                    restored = work / ("restore-" + target.name)
                    shutil.copy2(backup, restored)
                    os.chown(restored, uid, gid)
                    os.replace(restored, target)
                else:
                    shutil.copy2(backup, target)
            if deployed:
                previous = next(path for path in (work / "deployment").glob("13flow-backup-before-safe-deploy-*")
                                if path.is_dir() and not path.name.endswith("-etc"))
                rollback_dir = work / "rollback"
                rollback_dir.mkdir(mode=0o700)
                with (saved / "rollback.log").open("w") as output:
                    run(["bash", previous / "deploy/deploy-code-safe.sh"],
                        env={**os.environ, **route_env, "SHA": PREVIOUS_SHA, "SRC": str(previous),
                             "BACKUP_DIR": str(rollback_dir)}, stdout=output, stderr=subprocess.STDOUT)
            elif attempted_deploy or readers_stopped:
                run(["systemctl", "daemon-reload"])
                run(["systemctl", "restart", "13flow", "13flow-pro", "13flow-mcp"])
            if traffic:
                rolling["projection"](APP, APP, DATA, zen["run"])
                traffic.probe(False, PREVIOUS_SHA, mcp_revision=PREVIOUS_SHA if deployed else traffic.previous_mcp)
                traffic.switch(False)
        elif readers_stopped:
            run(["systemctl", "start", *readers])
        if traffic and traffic.routed_maybe:
            traffic.probe(False, PREVIOUS_SHA, mcp_revision=traffic.previous_mcp)
            traffic.switch(False)
        print(f"Activation failed during {phase}; previous caches retained/restored. Logs: {work}", file=sys.stderr)
        if phase == "precompute":
            print("Completed issuer checkpoints and validated Form 4 documents remain cached. "
                  "Fix the reported cause before resuming this activation.", file=sys.stderr)
        raise
    finally:
        TEMP_UNIT.unlink(missing_ok=True)
        run(["systemctl", "daemon-reload"])
        try:
            if traffic:
                traffic.close()
        finally:
            if timer_was_active and not (traffic and traffic.routed_maybe):
                run(["systemctl", "start", "13flow-refresh.timer"])
            if confluence_timer_was_active and not (traffic and traffic.routed_maybe):
                run(["systemctl", "start", "13flow-confluence.timer"])
    if quality:
        return
    run(["systemctl", "enable", "--now", "13flow-confluence.timer"])
    # Reuse the existing aggregator job; unrelated producer warnings do not undo 13FLOW.
    result = subprocess.run(["systemctl", "start", "l0g-risk.service"])
    print(json.dumps({"l0g_refresh_exit_status": result.returncode}), flush=True)


def locked_activation(args, *, check_watch=None):
    descriptor = os.open(DATA / "confluence-release.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another Confluence activation is running; no changes made.")
        activate(args, check_watch=check_watch)


def main(argv=None):
    args = arguments(argv)
    if os.geteuid() != 0 or sys.flags.optimize:
        raise SystemExit("Run this activation personally with sudo and Python checks enabled.")
    configure_host()
    if not (args.quality_release or args.add_funds or args.cache_only):
        return locked_activation(args)

    # Keep the same lock order and installed-reader checks as the code launcher.
    # Run the reader inside the rollback boundary, before resuming the timers.
    zen = runpy.run_path(str(Path(__file__).with_name("13flow-deploy")))
    operator = os.environ.get("SUDO_USER")
    if not operator or pwd.getpwnam(operator).pw_uid == 0 or os.uname().nodename.split(".")[0] != "zen":
        raise SystemExit("Run the release personally with sudo on Zen.")
    home = Path(pwd.getpwnam(operator).pw_dir)
    lock = zen["WATCH_LOCK"]
    lock.parent.mkdir(mode=0o700, exist_ok=True)
    zen["trusted"](lock.parent, True)
    with zen["lock"](lock, create=True):
        if args.cache_only:
            zen["check_jobs"]()
        zen["check_services"]()
        _, stream, head = zen["producer"](args.previous_sha)
        watch = zen["watch_release"](home)
        digest = zen["verify_watch"](watch, operator)
        if args.add_funds:
            reader = watch / "deploy/watch-panel.mjs"
            if hashlib.sha256(reader.read_bytes()).hexdigest() != WATCH_READER:
                raise RuntimeError("Install the verified 48-page Watch V2 reader before adding funds")
        probe = Path(__file__).with_name("smoke-watch.mjs").read_bytes()

        def check_watch(revision=args.sha):
            if zen["watch_release"](home) != watch or zen["verify_watch"](watch, operator) != digest:
                raise RuntimeError("Watch changed during staging")
            zen["producer"](revision)
            zen["run"]("./runtime/node", "--input-type=module", "-", revision, stream, str(head),
                       user=operator, cwd=watch, input=probe, timeout=180)

        if getattr(args, "continuous", False):
            protected = runpy.run_path(str(Path(__file__).with_name("rolling.py")))["protected"]
            with protected():
                locked_activation(args, check_watch=check_watch)
        else:
            locked_activation(args, check_watch=check_watch)
        zen["check_services"]()
        print(f"13FLOW vérifié {args.sha}, Watch conservé {watch.name}", flush=True)


if __name__ == "__main__":
    main()
