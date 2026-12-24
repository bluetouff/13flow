"""MCP release transactions with real directory swaps and simulated services."""
from contextlib import contextmanager, nullcontext
import json
import os
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
OLD, NEW, API, STREAM = "a" * 40, "b" * 40, "c" * 40, "d" * 32


@pytest.mark.parametrize("failure", [None, "npm", "watch", "start", "health", "https", "l0g", "unit"])
def test_mcp_deploy_preserves_or_restores_production(tmp_path, monkeypatch, failure):
    rolling = runpy.run_path(str(ROOT / "deploy/rolling.py"))["deploy_mcp"].__globals__
    app, source = tmp_path / "app", tmp_path / "source"
    env, unit = tmp_path / "mcp.env", tmp_path / "13flow-mcp.service"
    for root, release in ((app, OLD), (source, NEW)):
        mcp = root / "mcp-server"
        (mcp / "deploy").mkdir(parents=True)
        (mcp / "deploy/apache-13flow-mcp.conf").write_text("unchanged")
        (mcp / "deploy/13flow-mcp.service").write_text("modified" if root == source and failure == "unit"
                                                     else "unchanged")
        (mcp / "server.mjs").write_text(release)
        (root / "server.json").write_text("{}")
    (app / "13flow.db").write_bytes(b"database")
    (app / "mcp-server/node_modules").mkdir()
    (app / "mcp-server/node_modules/old").touch()
    env.write_text(f"MCP_GIT_SHA={OLD}\nOTHER=preserved\n")
    env.chmod(0o640)
    unit.write_text("unchanged")
    lstat = Path.lstat

    def metadata(path):
        info = lstat(path)
        if path in (tmp_path, app, app / "mcp-server", env, unit):
            return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink, st_uid=0, st_gid=info.st_gid)
        return info

    monkeypatch.setattr(Path, "lstat", metadata)
    monkeypatch.setattr(os, "fchown", lambda *args: None)
    events = []
    alive = True
    ran = None

    def execute(program, *args, **kwargs):
        nonlocal alive, ran
        if program == "git":
            assert args[-2:] == (OLD, NEW)
        else:
            assert program == "systemctl" and args[1:] == ("13flow-mcp.service",)
            events.append(args[0])
            if args[0] == "start":
                ran = (app / "mcp-server/server.mjs").read_text()
                if ran == NEW and failure == "start":
                    raise RuntimeError("start")
                alive = True
            else:
                alive = False

    def health(_, revision):
        assert alive and f"MCP_GIT_SHA={revision}\n" in env.read_text()
        if ran == NEW and failure == "health":
            raise RuntimeError("health")

    def tools(_):
        if ran == NEW and failure == "https":
            raise RuntimeError("https")
        return {"get_confluence_signals", "get_live_status"}

    def prepare(original, stage, _):
        assert alive and (app / "mcp-server/server.mjs").read_text() == OLD
        if failure == "npm":
            raise RuntimeError("npm")
        return rolling["shutil"].copytree(original, stage / "new")

    def consumers():
        if failure == "watch" or (ran == NEW and failure == "l0g"):
            raise RuntimeError(failure)

    rolling.update(prepare_mcp=prepare, mcp_health=health, mcp_tools=tools, protected=nullcontext,
                   await_ready=lambda check, *args, **kwargs: check())
    if failure:
        with pytest.raises(RuntimeError):
            rolling["deploy_mcp"](source, source / "git", NEW, consumers, execute, app,
                                  env=env, unit_file=unit)
    else:
        rolling["deploy_mcp"](source, source / "git", NEW, consumers, execute, app,
                              env=env, unit_file=unit)
    expected = OLD if failure else NEW
    assert (app / "mcp-server/server.mjs").read_text() == expected
    assert env.read_text() == f"MCP_GIT_SHA={expected}\nOTHER=preserved\n"
    assert env.stat().st_mode & 0o777 == 0o640
    assert alive and (app / "13flow.db").read_bytes() == b"database"
    if failure in ("npm", "watch", "unit"):
        assert not events and not list(tmp_path.glob(".13flow-mcp-*"))
    else:
        backup, = tmp_path.glob(".13flow-mcp-*")
        assert backup.stat().st_mode & 0o777 == 0o700
        assert (backup / "13flow-mcp.env").read_text() == f"MCP_GIT_SHA={OLD}\nOTHER=preserved\n"
        if failure:
            assert events == ["stop", "start", "stop", "start"]
            assert (app / "mcp-server/node_modules/old").is_file()
        else:
            assert events == ["stop", "start"]
            assert (backup / "previous/node_modules/old").is_file()


@pytest.mark.parametrize("advance", [False, True])
def test_mcp_mode_holds_release_locks_and_uses_live_producer(tmp_path, monkeypatch, advance):
    zen = runpy.run_path(str(ROOT / "deploy/13flow-deploy"))["mcp_deploy"].__globals__
    release_lock = tmp_path / "watch.lock"
    active = []
    events = []
    head = 149

    @contextmanager
    def lock(path, *, create):
        assert create
        active.append(path)
        try:
            yield
        finally:
            assert active.pop() == path

    def verify():
        assert active == [release_lock, tmp_path / "confluence-release.lock"]

    def checkout(_, sha, previous, *, mcp_only):
        verify()
        assert (sha, previous, mcp_only) == (NEW, API, True)
        return ROOT

    def execute(program, *args, **kwargs):
        assert program == "./runtime/node" and args[-3:] == (API, STREAM, "149")
        events.append("watch")

    def get(url):
        assert url == "https://l0g.fr/confluence.json"
        return json.dumps(dict(sourceStatus="ok", fallbackUsed=False,
                               filingEvents=dict(status="ok", streamId=STREAM, producerRevision=API, cursor=149)))

    def deploy(source, repo, revision, consumers, run, app):
        nonlocal head
        verify()
        assert (source, revision) == (ROOT, NEW)
        consumers()
        if advance:
            head += 1
        consumers()

    temporary = zen["tempfile"].TemporaryDirectory
    monkeypatch.setattr(zen["tempfile"], "TemporaryDirectory", lambda **kwargs: temporary(dir=tmp_path))
    zen.update(APP=ROOT, DATA=tmp_path, WATCH_LOCK=release_lock, OVERRIDE=tmp_path / "override",
               pwd=SimpleNamespace(getpwnam=lambda _: SimpleNamespace(pw_dir=tmp_path)),
               trusted=lambda *args: None, lock=lock, producer=lambda: (API, STREAM, head),
               checkout=checkout, watch_release=lambda _: tmp_path, verify_watch=lambda *a: "digest",
               check_services=lambda: None, run=execute, get=get,
               runpy=SimpleNamespace(run_path=lambda _: {"deploy_mcp": deploy}))
    zen["mcp_deploy"](NEW, "operator")
    assert events == ["watch", "watch"] and not active
