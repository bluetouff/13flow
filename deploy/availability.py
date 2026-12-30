"""Keep the last validated 13FLOW generation serving during a data release."""

import grp
import json
import os
import pwd
from pathlib import Path
import re
import runpy
import secrets
import shutil
import socket
import stat
import subprocess
import time
from urllib.request import build_opener, ProxyHandler


VHOST = Path("/etc/apache2/sites-available/13flow.conf")
ENABLED = Path("/etc/apache2/sites-enabled/13flow.conf")
MONITOR = Path("/etc/apache2/conf-enabled/13flow-release-drain.conf")
SYSTEMD = Path("/run/systemd/system")
RELAY = "13flow-route-relay.service"
SERVICES = (
    ("13flow.service", "13flow-standby.service", 8000, 18000),
    ("13flow-pro.service", "13flow-pro-standby.service", 8001, 18001),
    ("13flow-mcp.service", "13flow-mcp-standby.service", 8849, 18849),
)
ROUTES = (("/", "/", 8000, 18000), ("/api/pro/", "/api/pro/", 8001, 18001),
          ("/api/mcp", "/mcp", 8849, 18849), ("/api/agent-stats", "/stats", 8849, 18849))


def route_to_relay(config, ports):
    for path, target, old, alternate in ROUTES:
        port = ports[old]
        address = f"http://127.0.0.1:{old}{target}".encode()
        key = re.escape(path.encode()) + rb"[ \t]+"
        pattern = rb"(?m)^([ \t]*ProxyPass[ \t]+" + key + rb")" + re.escape(address) + rb"([ \t][^\n]+)$"
        proxy = f"http://127.0.0.1:{port}{target}".encode()
        config, count = re.subn(pattern, lambda m: m[1] + proxy + m[2] + b" disablereuse=On", config)
        reverse = rb"(?m)^([ \t]*ProxyPassReverse[ \t]+" + key + rb")" + re.escape(address) + rb"$"
        fallback = f"http://127.0.0.1:{alternate}{target}".encode()
        config, reverse_count = re.subn(reverse, lambda m: m[0] + b"\n" + m[1] + fallback, config)
        if count != 1 or reverse_count != 1:
            raise RuntimeError(f"Unexpected Apache route for {path}")
    return config


def scoreboard(body):
    """Match occupied event MPM processes to worker generations, failing closed."""
    current, = map(int, re.findall(r"<dt>Parent Server MPM Generation: (\d+)</dt>", body))
    table, = re.findall(r'<th rowspan="2">Slot</th><th rowspan="2">PID</th>'
                        r'<th rowspan="2">Stopping</th>.*?</table>', body, re.S)
    rows = re.findall(r"<tr><td>(\d+)</td><td>([1-9]\d*)</td><td>(yes|no)( \(old gen\))?</td>"
                      r"<td>\d+</td><td>(yes|no)</td>", table)
    total, = map(int, re.findall(r"<tr><td>Sum</td><td>(\d+)</td>", table))
    if not rows or len(rows) != total or len({row[1] for row in rows}) != total:
        raise ValueError("Incomplete Apache process list")
    details = {}
    for slot, gen, pid in re.findall(r"<tr><td><b>(\d+)-(\d+)</b></td><td>([1-9]\d*)</td>", body):
        details.setdefault((slot, pid), set()).add(int(gen))
    generations = set()
    ready = False
    for slot, pid, stopping, old, accepting in rows:
        gens = details.get((slot, pid), set())
        if old:
            gen, = gens
            if gen >= current:
                raise ValueError("Inconsistent old Apache process generation")
        else:
            if gens and gens != {current}:
                raise ValueError("Inconsistent Apache process generation")
            gen = current
            ready |= stopping == "no" and accepting == "yes"
        generations.add(gen)
    return current, generations, ready


def unit_text(text, original, alternate, port, secondary, root, state, env):
    # Reuse the installed service directives and append only the two isolated
    # filesystem views and the standby assignments. No process runs as root.
    if original != "13flow-mcp.service":
        target = f"--bind 127.0.0.1:{port} "
        if text.count(target) != 1:
            raise RuntimeError(f"Unexpected listener in {original}")
        text = text.replace(target, f"--bind 127.0.0.1:{secondary} ")
    tag = alternate.removesuffix(".service")
    override = (
        "\n[Service]\n"
        f"RuntimeDirectory=\nRuntimeDirectory={tag}\n"
        f"Environment=HOME=%t/{tag}\n"
        f"BindReadOnlyPaths={root}:/opt/13flow\n"
        f"EnvironmentFile={env}\n"
    )
    if original == "13flow-mcp.service":
        # Separate telemetry writers. The standby records its own interval in
        # this retained release directory and cannot overwrite live counters.
        override += (
            "StateDirectory=\n"
            f"BindPaths={state}:/var/lib/13flow-mcp\n"
            "ReadWritePaths=\nReadWritePaths=/var/lib/13flow-mcp\n"
            "SocketBindAllow=\n"
            f"SocketBindAllow=tcp:{secondary}\n"
        )
    return text + override


def new_file(path, data, mode=0o600):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
    except BaseException:
        path.unlink()
        raise


def owned_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_nlink != 1 or info.st_mode & 0o022:
        raise RuntimeError(f"Untrusted release file: {path.name}")
    return path.read_bytes()


class Availability:
    def __init__(self, source, app, run, atomic, version, projection, *, relay_source=None):
        self.app, self.run, self.atomic = app, run, atomic
        self.version, self.projection = version, projection
        if (b'PRESERVE_13FLOW_ROUTE' not in (app / "deploy/deploy-code-safe.sh").read_bytes()
                or b'PRESERVE_13FLOW_ROUTE' not in (source / "deploy/deploy-code-safe.sh").read_bytes()):
            raise RuntimeError("The live and candidate deployers must support retained routing")
        self.normal = owned_file(VHOST)
        if ENABLED.resolve(strict=True) != VHOST or self.normal != (app / "deploy/apache-13flow.conf").read_bytes():
            raise RuntimeError("Apache routing differs from the installed release")
        if self.normal != (source / "deploy/apache-13flow.conf").read_bytes():
            raise RuntimeError("Apache configuration changes need a separate activation")
        frozen = (
            "deploy/13flow.service", "deploy/13flow-pro.service",
            "deploy/apache-13flow-stats.conf", "deploy/apache-zen-default.conf",
            "requirements.txt", "wsgi.py", "smartmoney/pro.py", "server.json",
        )
        mcp = set()
        for root in (source, app):
            for directory, children, names in os.walk(root / "mcp-server"):
                if "node_modules" in children:
                    children.remove("node_modules")
                mcp.update((Path(directory) / name).relative_to(root) for name in names)
        for path in (*frozen, *sorted(mcp)):
            before, after = app / path, source / path
            if (not before.is_file() or not after.is_file()
                    or before.read_bytes() != after.read_bytes()):
                raise RuntimeError(f"Separate activation required for {path}")
        self.relay_source = relay_source or source / "deploy/route-relay.py"
        owned_file(self.relay_source)
        relay = runpy.run_path(str(self.relay_source))
        if relay["TARGETS"] != tuple(tuple(row[index] for row in SERVICES) for index in (2, 3)):
            raise RuntimeError("Relay and application port assignments differ")
        self.ports = relay["PORTS"]
        self.routed = route_to_relay(self.normal, dict(zip(relay["TARGETS"][0], self.ports, strict=True)))
        if run("systemctl", "show", RELAY, "-p", "LoadState", "--value", capture=True).strip() != b"not-found":
            raise RuntimeError("A previous 13FLOW relay needs inspection")
        self.units = {}
        for original, alternate, _, _ in SERVICES:
            if os.path.lexists(SYSTEMD / alternate):
                raise RuntimeError("A previous standby needs inspection")
            config = run("systemctl", "cat", "--no-pager", original, capture=True).decode()
            unsafe = r"(?m)^[ \t]*(?:ExecStartPre|ExecStartPost|ExecStop|ExecStopPost|ExecReload|ExecCondition|Conflicts|PartOf|BindsTo|OnFailure|OnSuccess|PropagatesStopTo)[ \t]*="
            if re.search(unsafe, config):
                raise RuntimeError(f"Unverified lifecycle directives in {original}")
            self.units[original] = config
        if os.path.lexists(MONITOR):
            raise RuntimeError("A previous standby monitor needs inspection")
        mods = run("apache2ctl", "-M", capture=True)
        if b"status_module" not in mods or b"mpm_event_module" not in mods:
            raise RuntimeError("Apache event MPM and mod_status are required for graceful drainage")
        for port in (18000, 18001, 18849, 18080, *self.ports):
            with socket.socket() as test:
                test.bind(("127.0.0.1", port))
        self.created = []
        self.running = []
        self.scratch = []
        self.attached = False
        self.forwarded = False
        self.relay_started = False
        self.routed_maybe = False
        self.configs = {self.normal}
        self.monitors = []
        self.previous_mcp = self._mcp_revision(8849)

    def _generation(self):
        opener = build_opener(ProxyHandler({}))
        with opener.open(self.local_status, timeout=3) as response:
            if response.geturl() != self.local_status:
                raise RuntimeError("Unexpected Apache status response")
            body = response.read(8_000_001)
        if len(body) > 8_000_000:
            raise RuntimeError("Apache status response exceeds limit")
        return scoreboard(body.decode("utf-8", "replace"))

    def _await(self, ready, *, seconds=100, interval=.2, error="13FLOW backend did not become ready"):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                if ready():
                    return
            except (OSError, RuntimeError, ValueError, KeyError, subprocess.CalledProcessError):
                pass
            time.sleep(interval)
        raise RuntimeError(error)

    def _reload(self):
        self.run("apache2ctl", "configtest", timeout=15)
        self.run("systemctl", "reload", "apache2", timeout=30)

    def _get(self, port, endpoint, user):
        return self.run("curl", "-qfsS", "--max-time", "15", "--max-filesize", "5000000",
                        f"http://127.0.0.1:{port}{endpoint}", user=user, capture=True, timeout=16)

    def _mcp_revision(self, port):
        health = json.loads(self._get(port, "/healthz", "flowmcp"))
        revision = health["server"]["sha"]
        if (health["ok"] is not True or not re.fullmatch(r"[a-f0-9]{40}", revision)
                or health["access"] != {"proToolsEnabled": False, "x402Enabled": False}):
            raise RuntimeError("MCP backend revision or access policy differs")
        return revision

    def probe(self, standby, revision, *, mcp_revision=None):
        _, _, public, public_alt = SERVICES[0]
        _, _, pro, pro_alt = SERVICES[1]
        _, _, mcp, mcp_alt = SERVICES[2]
        get = self._get
        port = public_alt if standby else public
        version = json.loads(get(port, "/api/version", "flowapp"))
        if version["git_sha"] != revision or version["public_state"] != "LIVE":
            raise RuntimeError("Public backend revision or publication status differs")
        if b"<footer" not in get(port, "/fr", "flowapp"):
            raise RuntimeError("French backend page did not render")
        port = pro_alt if standby else pro
        if json.loads(get(port, "/api/version", "flowpro"))["git_sha"] != revision:
            raise RuntimeError("Pro backend revision differs")
        get(port, "/api/pro/v1/openapi.json", "flowpro")
        expected_mcp = self.previous_mcp if standby else mcp_revision or revision
        if self._mcp_revision(mcp_alt if standby else mcp) != expected_mcp:
            raise RuntimeError("Unexpected MCP backend revision")

    def _apache_route(self, config, label):
        if owned_file(VHOST) not in self.configs:
            raise RuntimeError("Apache route changed outside the release")
        path = "/" + secrets.token_hex(24)
        self.local_status = "http://127.0.0.1:18080" + path
        monitor = f"""
Listen 127.0.0.1:18080
<VirtualHost 127.0.0.1:18080>
    ServerName localhost
    ProxyPassInherit Off
    ProxyPass / !
    <Location "/">
        Require all denied
    </Location>
    <LocationMatch "^{path}$">
        SetHandler server-status
        Require local
    </LocationMatch>
    CustomLog /dev/null common
</VirtualHost>
"""
        # The route and its private monitor include are installed together.
        # Older Apache configurations cannot answer the new monitor URL.
        fragment = VHOST.parent / (".13flow-release-" + secrets.token_hex(12) + ".conf")
        new_file(fragment, monitor.encode())
        self.monitors.append(fragment)
        rendered = config + f'\nInclude "{fragment}"\n'.encode()
        self.configs.add(rendered)
        self.atomic(VHOST, rendered)
        self._reload()
        first = None

        def drained():
            nonlocal first
            generation, processes, ready = self._generation()
            if first is None:
                first = generation
            return ready and min(processes) >= first

        print(f"Apache {label}: waiting for processes that predate this route.", flush=True)
        self._await(drained, seconds=1200, interval=2,
                    error=f"Apache {label}: previous route may still be in use")
        print(f"Apache {label}: previous route drained.", flush=True)
        return rendered

    def prepare(self, work):
        account = pwd.getpwnam("flowapp")
        directory = work / "relay"
        directory.mkdir(mode=0o750)
        os.chown(directory, 0, account.pw_gid)
        directory.chmod(0o750)
        control = directory / "control"
        control.mkdir(mode=0o700)
        os.chown(control, account.pw_uid, account.pw_gid)
        self.control = control / "socket"
        self.selection = directory / "selection"
        new_file(self.selection, b"0", 0o640)
        os.chown(self.selection, 0, account.pw_gid)
        self.selection.chmod(0o640)
        relay = directory / "relay.py"
        new_file(relay, owned_file(self.relay_source), 0o640)
        os.chown(relay, 0, account.pw_gid)
        relay.chmod(0o640)
        self.relay_started = True
        self.run("systemd-run", "--quiet", "--collect", f"--unit={RELAY}",
                 "--property=Type=exec", "--property=User=flowapp", "--property=Restart=on-failure",
                 "--property=NoNewPrivileges=yes", "--property=ProtectSystem=strict",
                 "--property=ProtectHome=yes", "--property=PrivateTmp=yes",
                 f"--property=ReadWritePaths={control}", "--property=RestrictAddressFamilies=AF_INET AF_UNIX",
                 "--property=IPAddressDeny=any", "--property=IPAddressAllow=localhost",
                 "--property=SocketBindDeny=any",
                 *(f"--property=SocketBindAllow=tcp:{port}" for port in self.ports),
                 "/usr/bin/python3", "-I", "-B", relay, directory, timeout=30)
        self._await(lambda: self._route_status() == (0, 0, 0), seconds=20)
        self.attached = True
        self.relay_config = self._apache_route(self.routed, "attach")
        self.forwarded = True

    def _route_status(self):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(2)
            client.connect(str(self.control))
            with client.makefile("rb") as stream:
                selected, main, standby = json.loads(stream.readline(128))
        if selected not in (0, 1) or type(main) is not int or type(standby) is not int or min(main, standby) < 0:
            raise ValueError("Invalid 13FLOW relay status")
        return selected, main, standby

    def start(self, work, paths):
        market = work / "standby-data"
        account = pwd.getpwnam("flowingest")
        market.mkdir(mode=0o750)
        self.scratch.append(market)
        os.chown(market, account.pw_uid, grp.getgrnam("flowapp").gr_gid)
        for path in paths:
            if path.is_file():
                self.run("cp", "-aT", "--reflink=auto", path, market / path.name, timeout=120)
        state = work / "standby-mcp-state"
        account = pwd.getpwnam("flowmcp")
        state.mkdir(mode=0o700)
        os.chown(state, account.pw_uid, account.pw_gid)
        telemetry = Path("/var/lib/13flow-mcp/agent-stats.json")
        if telemetry.is_file() and not telemetry.is_symlink():
            shutil.copyfile(telemetry, state / telemetry.name)
            os.chown(state / telemetry.name, account.pw_uid, account.pw_gid)
            (state / telemetry.name).chmod(0o600)

        tree = work / "standby-code"
        self.scratch.append(tree)
        self.run("cp", "-aT", "--reflink=auto", self.app, tree, timeout=180)
        self.projection(tree, self.app, market, self.run)
        web_env = work / "standby-web.env"
        new_file(web_env, (f"SMARTMONEY_DB={market}/13flow.db\nSMARTMONEY_CACHE_DIR={market}\n"
                          "SMARTMONEY_DB_READONLY=1\nSMARTMONEY_CONFLUENCE_LIVE=0\n").encode())
        env = work / "standby-mcp.env"
        new_file(env, b"MCP_HOST=127.0.0.1\nMCP_PORT=18849\nMCP_13FLOW_API_BASE=http://127.0.0.1:18000\nMCP_13FLOW_PRO_API_BASE=http://127.0.0.1:18001\n")
        for original, alternate, p, q in SERVICES:
            path = SYSTEMD / alternate
            config = unit_text(self.units[original], original, alternate, p, q, tree, state, env if original == "13flow-mcp.service" else web_env)
            new_file(path, config.encode())
            self.created.append(path)
        self.run("systemd-analyze", "verify", *self.created, timeout=30)
        self.run("systemctl", "daemon-reload", timeout=30)
        for _, name, _, _ in SERVICES:
            self.running.append(name)
            self.run("systemctl", "start", name, timeout=180)
        self._await(lambda: self.probe(True, self.version) is None, seconds=180)

    def switch(self, standby):
        if not self.forwarded or owned_file(VHOST) != self.relay_config:
            raise RuntimeError("13FLOW relay route is unavailable")
        self.routed_maybe = True
        selected = int(standby)
        self.atomic(self.selection, str(selected).encode())

        def drained():
            state = self._route_status()
            return state[0] == selected and state[2 - selected] == 0

        self._await(drained, seconds=90, error="13FLOW backend still has live connections")
        self.routed_maybe = standby

    def close(self):
        if self.routed_maybe:
            print("Standby retained because 13FLOW requests may still use it.", flush=True)
            return
        if self.attached:
            self.forwarded = False
            self._apache_route(self.normal, "detach")
            self.atomic(VHOST, self.normal)
            self._reload()
            self.attached = False
        for fragment in self.monitors:
            fragment.unlink()
        if self.relay_started:
            self.run("systemctl", "stop", RELAY, timeout=30)
        if self.running:
            self.run("systemctl", "stop", *reversed(self.running), timeout=180)
        for path in self.created:
            path.unlink()
        if self.created:
            self.run("systemctl", "daemon-reload", timeout=30)
        for path in self.scratch:
            if path.exists():
                shutil.rmtree(path)
