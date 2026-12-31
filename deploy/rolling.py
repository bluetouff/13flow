"""Code-only releases. The caller holds all producer and consumer locks."""
import json
import os
from pathlib import Path
import pwd
import re
import runpy
import shutil
import signal
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager, nullcontext


def require(condition):
    if not condition:
        raise RuntimeError("Release invariant failed")


def atomic(path, content):
    old = path.lstat()
    require(stat.S_ISREG(old.st_mode) and not old.st_uid and not old.st_mode & 0o022 and old.st_nlink == 1)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(content)
            out.flush()
            os.fchown(out.fileno(), old.st_uid, old.st_gid)
            os.fchmod(out.fileno(), stat.S_IMODE(old.st_mode))
            os.fsync(out.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def transaction(install, validate, restore, previous, revision):
    try:
        install()
        validate(revision)
    except BaseException:
        print("Échec du déploiement. Restauration en cours.", flush=True)
        try:
            restore()
            validate(previous)
        except BaseException as exc:
            raise RuntimeError("Retour arrière non validé. Vérification requise.") from exc
        print("Retour arrière vérifié.", flush=True)
        raise


@contextmanager
def protected():
    def interrupt(*args):
        raise InterruptedError("Activation interrompue")

    handlers = {sig: signal.signal(sig, interrupt) for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, prior in handlers.items():
            signal.signal(sig, prior)


def probe(address, revision, run, *, socket=None, screen=None, warmup=False):
    def get(path, seconds=12):
        args = ("--unix-socket", socket) if socket else ()
        try:
            data = run("curl", "-qfsS", "--max-time", str(seconds), "--max-filesize", "5000000",
                       *args, "-w", "%{http_code}", address + path, capture=True, user="flowapp",
                       stderr=subprocess.DEVNULL)
        except subprocess.CalledProcessError as exc:
            if socket:
                raise RuntimeError(f"Sonde privée {path} en échec (curl {exc.returncode})") from None
            raise
        require(data.endswith(b"200"))
        if screen and screen(data[:-3].decode()):
            raise PermissionError("Public output rejected")
        return data[:-3]

    version = json.loads(get("/api/version"))
    require(version["git_sha"] == revision and version["public_state"] == "LIVE")
    if warmup:
        # A code change invalidates the live projection. Populate the two shared
        # read models once, on the private worker only, before the timed checks.
        require(socket and screen)
        for route in ("/alternatives", "/trust-artifact"):
            start = time.monotonic()
            require(b"<footer" in get(route, seconds=90))
            print(f"Préchauffage privé {route} {time.monotonic() - start:.1f} s", flush=True)
        return
    if screen:
        for route in ("/alternatives", "/trust-artifact", "/fr/alternatives", "/fr/trust-artifact"):
            require(b"<footer" in get(route))


def await_ready(check, alive, timeout=60):
    end = time.monotonic() + timeout
    while alive():
        try:
            check()
            return
        except (RuntimeError, ValueError, KeyError, subprocess.CalledProcessError):
            if time.monotonic() >= end:
                break
            time.sleep(.25)
    raise RuntimeError("Service non prêt")


def check_candidate(proc, sock, revision, run, screen):
    def listening():
        require(sock.is_socket())
        probe("http://localhost", revision, run, socket=sock)

    start = time.monotonic()
    try:
        await_ready(listening, lambda: proc.poll() is None, timeout=150)
    except RuntimeError:
        reason = "délai dépassé" if proc.poll() is None else "processus arrêté"
        raise RuntimeError(f"Démarrage privé non validé ({reason})") from None
    print(f"Démarrage privé {time.monotonic() - start:.1f} s", flush=True)
    probe("http://localhost", revision, run, socket=sock, screen=screen, warmup=True)
    probe("http://localhost", revision, run, socket=sock, screen=screen)


def candidate(stage, app, data, revision, run):
    account = pwd.getpwnam("flowapp")
    screen = runpy.run_path(str(stage / "deploy/check_public_output.py"))["contains_private_details"]
    # sudo may choose a root-only parent for temporary files. The unprivileged
    # server and probe both need to traverse the parent of the private directory.
    with tempfile.TemporaryDirectory(prefix="13flow-probe-", dir="/tmp") as tmp:
        sock = Path(tmp) / "probe.sock"
        os.chown(tmp, account.pw_uid, account.pw_gid)
        env = dict(PATH=os.defpath, HOME=tmp, TMPDIR=tmp, SMARTMONEY_DB_READONLY="1", SMARTMONEY_OPEN="1",
                   SMARTMONEY_CACHE_DIR=str(data), SMARTMONEY_DB=str(data / "13flow.db"),
                   SMARTMONEY_GIT_SHA=revision, PYTHONDONTWRITEBYTECODE="1")
        with subprocess.Popen([app / ".venv/bin/gunicorn", "--workers", "1", "--timeout", "100", "--bind",
                               "unix:" + str(sock), "--umask", "63", "wsgi:app"],
                              cwd=stage, env=env, user=account.pw_uid, group=account.pw_gid,
                              extra_groups=[], start_new_session=True, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL) as proc:
            try:
                check_candidate(proc, sock, revision, run, screen)
            finally:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)


def workers(name, run):
    pid = run("systemctl", "show", name, "-p", "MainPID", "--value", capture=True).strip()
    require(pid.isdigit() and int(pid) > 1)
    return pid, set(Path("/proc", pid.decode(), "task", pid.decode(), "children").read_bytes().split())


def refresh_workers(app, revision, services, run):
    marker = app / ".reload-revision"
    with marker.open("x") as f:
        f.write(revision)
        os.fchmod(f.fileno(), 0o644)
    try:
        for name, address in services:
            master, prior = workers(name, run)
            require(prior)
            run("systemctl", "kill", "--kill-whom=main", "--signal=HUP", name, timeout=15)

            def ready():
                after, current = workers(name, run)
                require(after == master and len(current) == len(prior) and not current.intersection(prior))
                probe(address, revision, run)
            # HUP warms the public market before forking, including on rollback.
            await_ready(ready, lambda: True, timeout=150)
    finally:
        marker.unlink(missing_ok=True)


def stage_files(source, stage, run):
    run("rsync", "-a", "--exclude=.git", "--exclude=.venv", "--exclude=/mcp-server",
        "--chown=root:flowapp", "--chmod=D750,F640", str(source) + "/", str(stage) + "/", timeout=120)
    for path in [*stage.joinpath("deploy").glob("*.sh"), stage / "deploy/13flow-deploy"]:
        path.chmod(0o750)
    stage.chmod(0o751)


def sync_code(source, app, run):
    run("rsync", "-a", "--checksum", "--delay-updates", "--delete-delay",
        "--exclude=.git", "--exclude=.venv", "--exclude=/mcp-server",
        "--exclude=/gunicorn.conf.py", "--exclude=/.reload-revision",
        "--exclude=*.db", "--exclude=*.db-*",
        str(source) + "/", str(app) + "/", timeout=120)
    # Keep the existing tree traversable by the isolated MCP identity.
    app.chmod(0o751)


def plan(source, app, version, worker, previous, revision, *, staged_caches=False):
    # Never attempt an in-place infrastructure migration as a rolling update.
    frozen = ["requirements.txt", "server.json", "smartmoney/registry.py",
              "smartmoney/watch_store.py", "smartmoney/watch_metrics.py",
              "deploy/apache-13flow.conf",
              "deploy/apache-13flow-stats.conf", "deploy/apache-zen-default.conf"]
    for root in (source, app):
        for path in (root / "mcp-server").iterdir():
            if path.name != "node_modules":
                for file in ([path] if path.is_file() else path.rglob("*")):
                    if file.is_file():
                        frozen.append(file.relative_to(root))
    services = []
    configs = {}
    for name in ("13flow.service", "13flow-pro.service"):
        path = Path("deploy") / name
        frozen.append(path)
        bind, = re.findall(r"--bind (127[.]0[.]0[.]1:[0-9]+)\s", (source / path).read_text())
        services.append((name, "http://" + bind))
        target = version.parents[1] / (name + ".d") / version.name
        configs[target] = "Environment=SMARTMONEY_GIT_SHA="
    for rel in sorted({Path(path) for path in frozen}):
        old, new = app / rel, source / rel
        if (not old.is_file() or old.resolve() != old or not new.is_file() or new.resolve() != new):
            raise RuntimeError(f"Fichier absent ou chemin inattendu : {rel}")
        # A Watch calculation change may travel with its recalculated panel.
        # Keep the storage schema and runtime infrastructure on dedicated releases.
        if staged_caches and rel == Path("smartmoney/watch_metrics.py"):
            continue
        if new.read_bytes() != old.read_bytes():
            raise RuntimeError(f"Activation dédiée nécessaire pour {rel}")
    configs[worker] = "SMARTMONEY_GIT_SHA="
    changes = {}
    for path, prefix in configs.items():
        require(path.resolve(strict=True) == path)
        old = path.read_bytes()
        line = (prefix + previous).encode()
        require([v for v in old.splitlines() if v.startswith(prefix.encode())] == [line])
        changes[path] = old, re.sub(b"^" + re.escape(line) + b"$", (prefix + revision).encode(), old, flags=re.M)
    return services, changes


def projection(package, app, data, run):
    run("runuser", "-u", "flowingest", "-g", "flowapp", "--", app / ".venv/bin/python",
        "-I", "-B", "-c", "import sys; sys.path.insert(0,sys.argv[1]); "
        "from smartmoney.public_projection import publish; publish(*sys.argv[2:])",
        package, data / "13flow.db", data, cwd=package, timeout=300)


def mcp_health(run, revision):
    body = run("curl", "-qfsS", "--max-time", "3", "--max-filesize", "64000",
               "http://127.0.0.1:8849/healthz", user="flowmcp", capture=True,
               stderr=subprocess.DEVNULL, timeout=5)
    health = json.loads(body)
    require(health["ok"] is True and health["server"]["sha"] == revision
            and health["access"] == {"proToolsEnabled": False, "x402Enabled": False})


def mcp_tools(run):
    query = '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
    body = run("curl", "-qfsS", "--proto", "=https", "--max-time", "15", "--max-filesize", "500000",
               "-H", "Content-Type: application/json", "-H", "Accept: application/json, text/event-stream",
               "--data", query, "https://13flow.eu/api/mcp", user="nobody", capture=True, timeout=20)
    tools = json.loads(body)["result"]["tools"]
    names = {tool["name"] for tool in tools}
    require({"get_live_status", "get_confluence_signals"} <= names and len(names) == len(tools)
            and not any(name.startswith("pro.") or name in {"get_pro_offer", "get_payment_policy"}
                        for name in names)
            and all(tool["annotations"]["readOnlyHint"] is True
                    and tool["annotations"]["destructiveHint"] is False for tool in tools))
    return names


def prepare_mcp(source, stage, run):
    candidate = stage / "new"
    shutil.copytree(source, candidate)
    # Install the committed npm registry artifacts with scripts disabled and a private cache.
    packages = json.loads((candidate / "package-lock.json").read_bytes())["packages"]
    require(not os.path.lexists(candidate / ".npmrc") and not os.path.lexists(candidate / "node_modules")
            and packages and all(
        re.fullmatch(r"https://registry[.]npmjs[.]org/[A-Za-z0-9@._%/+~-]+[.]tgz", entry.get("resolved", ""))
        and re.fullmatch(r"sha512-[A-Za-z0-9+/]+={0,2}", entry.get("integrity", ""))
        for path, entry in packages.items() if path))
    cache = stage / "npm-cache"
    cache.mkdir(mode=0o700)
    global_config = stage / "npm-global.conf"
    global_config.touch(mode=0o644)
    global_config.chmod(0o644)
    installer = pwd.getpwnam("nobody")
    stage.chmod(0o711)
    try:
        run("chown", "-hR", f"{installer.pw_uid}:{installer.pw_gid}", candidate, timeout=30)
        os.chown(cache, installer.pw_uid, installer.pw_gid)
        run("npm", "ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund",
            "--userconfig=/dev/null", f"--globalconfig={global_config}", "--registry=https://registry.npmjs.org",
            cwd=candidate, user="nobody", env={"HOME": str(cache)}, capture=True, timeout=180)
        run("chown", "-hR", "root:flowmcp", candidate, timeout=30)
        run("chmod", "-R", "u=rwX,g=rX,o=", candidate, timeout=30)
        run("/usr/bin/node", "--check", "server.mjs", cwd=candidate, user="flowmcp", timeout=15)
        run("/usr/bin/node", "--input-type=module", "-e",
            'import "@modelcontextprotocol/sdk/server/mcp.js";'
            'import "@modelcontextprotocol/sdk/server/streamableHttp.js"; import "zod"; import "./telemetry.mjs";',
            cwd=candidate, user="flowmcp", timeout=15)
    finally:
        stage.chmod(0o700)
    shutil.rmtree(cache)
    return candidate


def deploy_mcp(source, repo, revision, verify_consumers, run, app, *,
               env=Path("/etc/13flow/13flow-mcp.env"),
               unit_file=Path("/etc/systemd/system/13flow-mcp.service")):
    unit = "13flow-mcp.service"
    target = app / "mcp-server"
    source_mcp = source / target.name
    require(app.resolve(strict=True) == app and target.resolve(strict=True) == target
            and target.is_dir() and env.resolve(strict=True) == env
            and unit_file.resolve(strict=True) == unit_file)
    for path in (app.parent, app, target, env.parent, env, unit_file):
        info = path.lstat()
        require(info.st_uid == 0 and not info.st_mode & 0o022)
    require(all(stat.S_ISREG(path.lstat().st_mode) and path.lstat().st_nlink == 1
                for path in (env, unit_file)))
    if (unit_file.read_bytes() != (source_mcp / "deploy" / unit).read_bytes()
            or (app / "server.json").read_bytes() != (source / "server.json").read_bytes()
            or (target / "deploy/apache-13flow-mcp.conf").read_bytes()
            != (source_mcp / "deploy/apache-13flow-mcp.conf").read_bytes()):
        raise RuntimeError("Configuration systemd, Apache ou registre MCP modifiée. Activation dédiée requise.")
    old_env = env.read_bytes()
    markers = re.findall(rb"^MCP_GIT_SHA=([^\r\n]*)$", old_env, re.M)
    require(len(markers) == 1 and re.fullmatch(rb"[a-f0-9]{40}", markers[0]))
    previous = markers[0].decode()
    run("git", "--no-replace-objects", "-C", repo, "merge-base", "--is-ancestor", previous, revision,
        timeout=30)
    mcp_health(run, previous)
    tools = mcp_tools(run)
    backup = Path(tempfile.mkdtemp(prefix=".13flow-mcp-", dir=app.parent))
    retain = False
    try:
        staged = prepare_mcp(source_mcp, backup, run)
        old = backup / "previous"
        shutil.copy2(env, backup / "13flow-mcp.env")
        verify_consumers()
        require(env.read_bytes() == old_env)
        new_env = re.sub(rb"^MCP_GIT_SHA=[a-f0-9]{40}$",
                         b"MCP_GIT_SHA=" + revision.encode(), old_env, flags=re.M)

        def install():
            nonlocal retain
            retain = True
            print("Sauvegarde MCP :", backup, flush=True)
            run("systemctl", "stop", unit, timeout=30)
            target.rename(old)
            staged.rename(target)
            atomic(env, new_env)
            run("systemctl", "start", unit, timeout=30)

        def restore():
            if old.exists():
                run("systemctl", "stop", unit, timeout=30)
                if target.exists():
                    target.rename(backup / "failed")
                old.rename(target)
                atomic(env, old_env)
            run("systemctl", "start", unit, timeout=30)

        def validate(sha):
            await_ready(lambda: mcp_health(run, sha), lambda: True, timeout=25)
            require(tools <= mcp_tools(run))
            if old.exists():
                verify_consumers()

        with protected():
            transaction(install, validate, restore, previous, revision)
        print(f"MCP 13FLOW vérifié {revision}", flush=True)
    finally:
        if not retain:
            shutil.rmtree(backup)


def deploy(source, previous, revision, validate, check_jobs, run, app, data, version, worker, *, switch_caches=None):
    services, changes = plan(source, app, version, worker, previous, revision,
                             staged_caches=switch_caches is not None)
    config = app / "gunicorn.conf.py"
    original = config.read_bytes()
    require(not os.path.lexists(app / ".reload-revision"))
    for _, address in services:
        probe(address, previous, run)
    issuer_gate = os.environ.get("SMARTMONEY_ISSUER_DISCLOSURES", "")
    if issuer_gate and (switch_caches is not None or not re.fullmatch(r"[a-f0-9]{64}", issuer_gate)):
        raise ValueError("Invalid issuer disclosure activation scope")
    issuer_work = (tempfile.TemporaryDirectory(prefix="13flow-issuer-release-", dir=data.parent)
                   if issuer_gate else nullcontext(None))
    with tempfile.TemporaryDirectory(dir=app.parent) as tmp, issuer_work as issuer_dir:
        stage = Path(tmp)
        stage_files(source, stage, run)
        candidate(stage, app, data, revision, run)
        issuer = None
        if issuer_dir:
            publisher = runpy.run_path(str(stage / "deploy/issuer-disclosures-release.py"))["IssuerRelease"]
            issuer = publisher(data, Path(issuer_dir), stage, app, run, issuer_gate)
        check_jobs()
        # Reuse the audited backup location, outside the served tree.
        backups = Path("/var/backups/13flow-deploy")
        for path in (*reversed(backups.parents), backups):
            if path == backups:
                path.mkdir(exist_ok=True, mode=0o700)
            info = path.lstat()
            require(stat.S_ISDIR(info.st_mode) and info.st_uid == info.st_gid == 0 and not info.st_mode & 0o022)
        require(stat.S_IMODE(info.st_mode) == 0o700)
        saved = Path(tempfile.mkdtemp(dir=backups, prefix="release-"))
        tree = saved / "tree"
        run("cp", "-aT", app, tree, timeout=180)
        for path in changes:
            run("cp", "--parents", "-a", path, saved)
        print("Sauvegarde terminée :", saved, flush=True)
        check_jobs()
        reloading = False
        touched = False

        def publish(src, index, sha):
            nonlocal reloading, touched
            if index:
                if issuer:
                    issuer.publish()
                else:
                    projection(stage, app, data, run)
                check_jobs()
                touched = True
            elif issuer:
                issuer.restore()
                if not touched:
                    projection(app, app, data, run)
                    return
            elif not touched:
                projection(app, app, data, run)
                return
            if switch_caches:
                switch_caches(bool(index))
            sync_code(src, app, run)
            for path, pair in changes.items():
                atomic(path, pair[index])
            run("systemctl", "daemon-reload", timeout=60)
            try:
                if index or reloading:
                    # The previous release might predate the reload hook.
                    atomic(config, (stage / config.name).read_bytes())
                    reloading = True
                    refresh_workers(app, sha, services, run)
            finally:
                if not index:
                    atomic(config, original)
            if not index:
                projection(app, app, data, run)

        def verify_release(sha):
            validate(sha)
            if issuer and sha == revision:
                issuer.verify_public()

        with protected():
            transaction(lambda: publish(stage, 1, revision), verify_release,
                        lambda: publish(tree, 0, previous), previous, revision)
