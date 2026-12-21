"""Zen orchestration with private fixtures, no network, sudo or real service calls."""
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy/13flow-deploy"
OLD, NEW, STREAM = "a" * 40, "b" * 40, "c" * 32


@pytest.fixture
def zen():
    return runpy.run_path(str(SCRIPT))["activate"].__globals__


def test_invalid_revision_rejected_before_sudo():
    result = subprocess.run([sys.executable, "-I", SCRIPT], input=b"", capture_output=True)
    assert result.returncode == 2
    for value in ("main", "HEAD", "SHA_13FLOW", OLD[:7], OLD.upper(), OLD + "/x", "-C"):
        result = subprocess.run([sys.executable, "-I", SCRIPT, value], capture_output=True)
        assert result.returncode == 2


def test_private_checkout_verifies_main_and_ancestry(zen, tmp_path):
    repo = tmp_path / "upstream"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()
    git("init", "-q", "-b", "main")
    (repo / "requirements.txt").write_text("unchanged")
    (repo / "deploy").mkdir()
    for name in ("deploy-code-safe.sh", "smoke-public.sh", "13flow-deploy", "smoke-watch.mjs"):
        (repo / "deploy" / name).write_text("exit 0\n")
    (repo / "deploy/activate-confluence.py").write_text("""
import os, subprocess, sys
from pathlib import Path
mode, source, repo, target, sha, base, previous = sys.argv[1:]
assert (mode, source, target, base) == ("--add-funds", "--source", "--sha", "--previous-sha")
assert os.environ["SUDO_USER"] == "operator" and sys.flags.isolated
assert Path(repo).is_dir() and Path(repo).parent == Path(__file__).parents[2]
subprocess.run(["git", "--no-replace-objects", "-C", repo, "archive", "--format=tar", sha],
               stdout=subprocess.DEVNULL, check=True)
Path("staged").write_text(previous + " " + sha)
""")
    git("add", ".")
    # Use isolated Git objects, without changing any local Git configuration.
    def revision():
        return subprocess.check_output(["git", "-C", repo, "rev-parse", "HEAD"], text=True).strip()
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base")
    old = revision()
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-qm", "target")
    new = revision()
    zen.update(APP=repo, REPO=str(repo), ENV={**zen["ENV"], "PATH": os.environ["PATH"]})
    def checkout(name, target, previous):
        work = tmp_path / name
        work.mkdir()
        return zen["checkout"](work, target, previous)
    assert (checkout("ok", new, old) / "requirements.txt").read_text() == "unchanged"
    zen.update(producer=lambda: (old, STREAM, 149), check_jobs=lambda: None,
               pwd=SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_dir=str(tmp_path))))
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tmp_path)
        temporary = zen["tempfile"].TemporaryDirectory
        patch.setattr(zen["tempfile"], "TemporaryDirectory", lambda **kw: temporary(dir=tmp_path))
        zen["activate"](new, False, "operator", add_funds=True)
    assert (tmp_path / "staged").read_text() == old + " " + new
    with pytest.raises(RuntimeError, match="main"):
        checkout("wrong", old, old)
    with pytest.raises(subprocess.CalledProcessError):
        checkout("fork", new, "e" * 40)
    (repo / "extra").symlink_to("requirements.txt")
    git("add", "extra")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "link")
    with pytest.raises(RuntimeError, match="Lien"):
        checkout("link", revision(), new)


def test_locks_exclusive_and_no_symlink(zen, tmp_path):
    lock = zen["lock"]
    file = tmp_path / "edgar-ingest.lock"
    with lock(file, create=True):
        with pytest.raises(RuntimeError, match="occupé"):
            with lock(file):
                pytest.fail("overlap")
    with lock(file):
        pass
    link = tmp_path / "link"
    link.symlink_to(file)
    with pytest.raises(OSError):
        with lock(link):
            pytest.fail("followed symlink")


def test_watch_current_must_match_process_and_public_release(zen, tmp_path, monkeypatch):
    base = tmp_path / "l0gwatch"
    release = base / "releases" / NEW
    (release / "runtime").mkdir(parents=True)
    (release / "runtime/node").touch()
    current = base / "current"
    current.symlink_to("releases/" + NEW)
    process = tmp_path / "proc/42"
    process.mkdir(parents=True)
    (process / "cwd").symlink_to(release)
    (process / "exe").symlink_to(release / "runtime/node")
    marker = f"L0GWATCH_SOURCE_SHA={NEW}\nL0GWATCH_BUILT_AT=2026-01-01T12:00:00Z\n".encode()
    (release / "source.env").write_bytes(marker)
    lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_uid=0, st_mode=lstat(p).st_mode)
                        if p == current else lstat(p))
    zen.update(WATCH_GATE=tmp_path / "gate", PROC=process.parent, trusted=lambda p, *a: lstat(p),
               unit=lambda *a: "42", get=lambda url: marker)
    assert zen["watch_release"](tmp_path) == release
    zen["WATCH_GATE"].touch()
    with pytest.raises(RuntimeError, match="Activation Watch"):
        zen["watch_release"](tmp_path)
    zen["WATCH_GATE"].unlink()
    zen["get"] = lambda url: marker.replace(NEW.encode(), OLD.encode())
    with pytest.raises(RuntimeError, match="publique"):
        zen["watch_release"](tmp_path)
    (process / "cwd").unlink()
    (process / "cwd").symlink_to(base)
    with pytest.raises(RuntimeError, match="current"):
        zen["watch_release"](tmp_path)


def test_producer_checks_service_and_worker_and_journal(zen, tmp_path):
    version = tmp_path / "version.conf"
    worker = tmp_path / "worker.env"
    version.write_text(f"[Service]\nEnvironment=SMARTMONEY_GIT_SHA={OLD}\n")
    worker.write_text(f"SMARTMONEY_GIT_SHA={OLD}\n")
    worker.chmod(0o600)
    tmp_path.chmod(0o755)
    journal = dict(producer_revision=OLD, status="ok", stream_id=STREAM, head=151)
    zen.update(WORKER=worker, VERSION=version, trusted=lambda p, *a: p.lstat(),
               get=lambda url: json.dumps(dict(git_sha=OLD) if url.endswith("/version") else journal))
    assert zen["producer"](OLD) == (OLD, STREAM, 151)
    with pytest.raises(RuntimeError, match="incohérent"):
        zen["producer"](NEW)
    journal["head"] = True
    with pytest.raises(RuntimeError, match="incohérent"):
        zen["producer"]()
    journal["head"] = 152
    worker.write_text(f"SMARTMONEY_GIT_SHA={NEW}\n")
    with pytest.raises(RuntimeError, match="worker"):
        zen["producer"]()
    version.write_text(f"Environment=SMARTMONEY_GIT_SHA={OLD}\nEnvironment=SMARTMONEY_GIT_SHA={NEW}\n")
    with pytest.raises(RuntimeError, match="systemd"):
        zen["producer"]()


def test_watch_updates_and_manifest_tampering(zen, tmp_path):
    active = tmp_path / "activator"
    active.write_text('NODE_REQUIRED_VERSION="v22.23.1"\n')
    service = tmp_path / "l0gwatch.service"
    service.write_text("[Service]\n")
    zen.update(ACTIVATOR=active, WATCH_SERVICE=service, trusted=lambda p, *a: p.lstat())
    def execute(program, *args, **kw):
        if program == "./runtime/node":
            assert kw["user"] == "operator"
            return b"v22.23.1\n"
        assert program == "python3" and kw["user"] == "operator"
        subprocess.run([sys.executable, *args], cwd=kw["cwd"], input=kw["input"], check=True)
    zen["run"] = execute
    digests = []
    for sha in (OLD, NEW):
        release = tmp_path / "l0gwatch/releases" / sha
        (release / "deploy").mkdir(parents=True)
        (release / "deploy/activate-release.sh").write_bytes(active.read_bytes())
        (release / "deploy/l0gwatch.service").write_bytes(service.read_bytes())
        (release / "source.env").write_text(sha)
        contents = "".join(f"{hashlib.sha256(file.read_bytes()).hexdigest()}  ./{file.relative_to(release)}\n"
                           for file in sorted(release.rglob("*")) if file.is_file()).encode()
        manifest = release / "MANIFEST.sha256"
        manifest.write_bytes(contents)
        # A local transfer directory is not part of the installed Watch release.
        digest = hashlib.sha256(contents).hexdigest()
        assert zen["verify_watch"](release, "operator") == digest
        directory = tmp_path / "l0gwatch-incoming" / sha
        directory.mkdir(parents=True)
        assert zen["verify_watch"](release, "operator") == digest
        archive = directory / f"l0gwatch-{sha}.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            info = tarfile.TarInfo("./MANIFEST.sha256")
            info.size = len(contents)
            bundle.addfile(info, io.BytesIO(contents))
        checksum = Path(str(archive) + ".sha256")
        checksum.write_text(f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  {archive.name}\n")
        digests.append(zen["verify_watch"](release, "operator"))
    assert digests[0] != digests[1]
    (release / "unexpected").write_text("extra")
    with pytest.raises(RuntimeError, match="altérés"):
        zen["verify_watch"](release, "operator")
    (release / "unexpected").unlink()
    manifest.write_bytes(contents + b"\n")
    with pytest.raises(RuntimeError, match="altérés"):
        zen["verify_watch"](release, "operator")
    manifest.write_bytes(contents)
    with pytest.raises(subprocess.CalledProcessError):
        zen["verify_package"](release, "operator", b"unrelated manifest")
    archive = archive.rename(archive.parent.parent / archive.name)
    with pytest.raises(RuntimeError, match="incomplet"):
        zen["verify_watch"](release, "operator")
    checksum = checksum.rename(archive.parent / checksum.name)
    assert zen["verify_watch"](release, "operator") == digest
    checksum.write_text("0" * 64 + "  " + archive.name + "\n")
    with pytest.raises(subprocess.CalledProcessError):
        zen["verify_watch"](release, "operator")
    archive.unlink()
    with pytest.raises(RuntimeError, match="incomplet"):
        zen["verify_watch"](release, "operator")
    checksum.unlink()
    archive.symlink_to(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="transfert"):
        zen["verify_watch"](release, "operator")
    archive.unlink()
    service.write_text("[Service]\n# changed\n")
    with pytest.raises(RuntimeError, match="systemd"):
        zen["verify_watch"](release, "operator")
    service.write_text("[Service]\n")
    (release / "source.env").write_text("different")
    with pytest.raises(RuntimeError, match="altérés"):
        zen["verify_watch"](release, "operator")


@pytest.fixture
def scenario(zen, tmp_path, monkeypatch):
    (tmp_path / "edgar-ingest.lock").touch()
    events = []
    producer = [OLD, STREAM, 149]
    def deploy(source, before, sha, validate):
        assert (source, before, sha) == (ROOT, OLD, NEW)
        with pytest.raises(RuntimeError, match="occupé"):
            with zen["lock"](zen["WATCH_LOCK"]):
                pytest.fail("unlocked")
        events.append("deploy")
        producer[0] = NEW
        validate(sha)
    def verify(probe, operator, watch, sha, stream, head):
        assert (sha, stream, head) == tuple(producer)
        events.append("checked")
    temporary = zen["tempfile"].TemporaryDirectory
    monkeypatch.setattr(zen["tempfile"], "TemporaryDirectory",
                        lambda **kw: temporary(dir=tmp_path, prefix=kw["prefix"]))
    zen.update(APP=ROOT, DATA=tmp_path, WATCH_LOCK=tmp_path / "watch/lock",
               OVERRIDE=tmp_path / "override", trusted=lambda *a: None,
               pwd=SimpleNamespace(getpwnam=lambda name: SimpleNamespace(pw_dir=str(tmp_path))),
               checkout=lambda *args: events.append("checkout") or ROOT,
               producer=lambda: tuple(producer), check_services=lambda: None,
               watch_release=lambda home: home / "watch", verify_watch=lambda *a: "digest",
               unit=lambda *a: "inactive", postflight=verify, rolling=deploy, check_jobs=lambda: None)
    return events


def test_update_and_recheck_skip_restart(zen, scenario):
    zen["activate"](NEW, True, "operator")
    assert scenario == ["checkout", "checked"]
    zen["activate"](NEW, False, "operator")
    zen["activate"](NEW, False, "operator")
    assert scenario[2:] == ["checkout", "deploy", "checked", "checked"]


def test_current_check_without_sha_never_checks_out_or_restarts(zen, scenario):
    zen["activate"](None, True, "operator")
    assert scenario == ["checked"]


def test_fund_addition_is_exclusive_and_repeat_only_verifies(zen, scenario):
    with pytest.raises(RuntimeError, match="ajout"):
        zen["activate"](NEW, True, "operator", add_funds=True)
    zen["activate"](OLD, False, "operator", add_funds=True)
    assert scenario == ["checked"]


@pytest.mark.parametrize("sha,check", [(OLD, False), (None, True), (NEW, True)])
@pytest.mark.parametrize("collector", ["13flow-refresh.service", "13flow-confluence.service"])
def test_read_only_checks_allow_busy_ingestion(zen, scenario, sha, check, collector):
    zen["unit"] = lambda name, field: "activating" if name == collector else "inactive"
    with zen["lock"](zen["DATA"] / "edgar-ingest.lock"):
        zen["activate"](sha, check, "operator")
    assert scenario == (["checkout", "checked"] if sha == NEW else ["checked"])


@pytest.mark.parametrize("install", [True, False])
def test_ingestion_still_blocks_every_write(zen, scenario, install):
    zen["install_launcher"] = lambda: pytest.fail("installation during ingestion")
    with zen["lock"](zen["DATA"] / "edgar-ingest.lock"):
        with pytest.raises(RuntimeError, match="edgar-ingest.lock"):
            zen["activate"](None if install else NEW, install, "operator", install=install)
    assert scenario == ([] if install else ["checkout"])


@pytest.mark.parametrize("final", [(OLD, STREAM, 150), (OLD, STREAM, 148),
                                   (OLD, "d" * 32, 149), (NEW, STREAM, 149)])
def test_live_check_rejects_mixed_snapshots(zen, scenario, capsys, final):
    zen["producer"] = iter([(OLD, STREAM, 149), (OLD, STREAM, 149), final]).__next__
    with pytest.raises(RuntimeError, match="journal"):
        zen["activate"](OLD, False, "operator")
    assert scenario == ["checked"]
    assert "13FLOW vérifié" not in capsys.readouterr().out


def test_read_only_checks_keep_release_locks_and_reject_failed_service(zen, scenario):
    zen["WATCH_LOCK"].parent.mkdir()
    for path in (zen["WATCH_LOCK"], zen["DATA"] / "confluence-release.lock"):
        with zen["lock"](path, create=True):
            with pytest.raises(RuntimeError, match="occupé"):
                zen["activate"](None, True, "operator")
    zen["unit"] = lambda *a: "failed"
    with pytest.raises(RuntimeError, match="failed"):
        zen["activate"](OLD, False, "operator")
    assert not scenario


def test_install_checks_live_first_without_deploy(zen, scenario):
    zen["install_launcher"] = lambda: scenario.append("install")
    zen["activate"](None, True, "operator", install=True)
    assert scenario == ["checked", "install"]
    with pytest.raises(RuntimeError, match="Installation seule"):
        zen["activate"](NEW, False, "operator", install=True)
    digests = iter(["first", "changed"])
    zen["verify_watch"] = lambda *a: next(digests)
    with pytest.raises(RuntimeError, match="Watch a changé"):
        zen["activate"](None, True, "operator", install=True)
    assert scenario == ["checked", "install", "checked"]


def test_install_files_no_overwrite_and_rollback(zen, tmp_path, monkeypatch):
    directory = tmp_path / "deploy"
    directory.mkdir()
    launcher = directory / "13flow-deploy"
    probe = directory / "smoke-watch.mjs"
    zen.update(APP=tmp_path, grp=SimpleNamespace(getgrnam=lambda _: SimpleNamespace(gr_gid=os.getgid())))
    lstat = Path.lstat
    def metadata(path):
        info = lstat(path)
        return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink, st_uid=0, st_gid=info.st_gid)
    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(os, "fchown", lambda *a: None)
    launcher.write_bytes(b"existing")
    with pytest.raises(RuntimeError, match="existant"):
        zen["install_launcher"]()
    assert not probe.exists() and launcher.read_bytes() == b"existing"
    launcher.unlink()
    zen["install_launcher"]()
    zen["install_launcher"]()
    assert launcher.read_bytes() == SCRIPT.read_bytes() and launcher.stat().st_mode & 0o777 == 0o750
    assert probe.read_bytes() == SCRIPT.with_name(probe.name).read_bytes() and probe.stat().st_mode & 0o777 == 0o640


def test_code_only_command_blocks_first_13f_migration(zen, scenario, tmp_path):
    zen["APP"] = tmp_path / "old-app"
    with pytest.raises(RuntimeError, match="quality-release"):
        zen["activate"](NEW, False, "operator")
    assert scenario == ["checkout"]


@pytest.mark.parametrize("reason", ["collector", "journal", "watch", "override"])
def test_failed_preflight_never_deploys(zen, scenario, reason):
    if reason == "collector":
        zen["unit"] = lambda *a: "activating"
    elif reason == "journal":
        zen["producer"] = iter([(OLD, STREAM, 149), (OLD, STREAM, 150)]).__next__
    elif reason == "watch":
        def reject(*args):
            raise RuntimeError("integrity")
        zen["verify_watch"] = reject
    else:
        zen["OVERRIDE"].touch()
    with pytest.raises(RuntimeError):
        zen["activate"](NEW, False, "operator")
    assert scenario == ["checkout"]


def test_watch_change_after_deploy_is_not_success(zen, scenario, capsys):
    zen["verify_watch"] = lambda *a: "before" if "checked" not in scenario else "after"
    with pytest.raises(RuntimeError, match="Watch a changé"):
        zen["activate"](NEW, False, "operator")
    output = capsys.readouterr()
    assert "13FLOW vérifié" not in output.out


def test_scheduled_job_blocks_changes_only(zen, scenario):
    def blocked():
        raise RuntimeError("scheduled")
    zen["check_jobs"] = blocked
    for add in (True, False):
        with pytest.raises(RuntimeError, match="scheduled"):
            zen["activate"](NEW, False, "operator", add_funds=add)
    assert not scenario
    zen["activate"](None, True, "operator")
    assert scenario == ["checked"]


def test_check_does_not_run_candidate_probe(zen, scenario, tmp_path):
    zen["checkout"] = lambda *a: tmp_path
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy/smoke-watch.mjs").write_text("untrusted")
    probes = []
    zen["postflight"] = lambda probe, *a: probes.append(probe)
    zen["activate"](NEW, True, "operator")
    assert probes == [(ROOT / "deploy/smoke-watch.mjs").read_bytes()]
    assert not scenario
