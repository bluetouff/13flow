"""Unit tests for retaining a ready 13FLOW backend through an Apache reload."""
from pathlib import Path
import runpy

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
api = runpy.run_path(str(DEPLOY / "availability.py"))
ROUTES = api["ROUTES"]
route_to_relay = api["route_to_relay"]
scoreboard = api["scoreboard"]
unit_text = api["unit_text"]
Availability = api["Availability"]


def test_only_13flow_routes_use_relay_without_backend_connection_reuse():
    original = (DEPLOY / "apache-13flow.conf").read_bytes()
    ports = {8000: 19000, 8001: 19001, 8849: 19849}
    modified = route_to_relay(original, ports)
    restored = modified
    for public, target, direct, standby in ROUTES:
        native = f"http://127.0.0.1:{direct}{target}".encode()
        relay = f"http://127.0.0.1:{ports[direct]}{target}".encode()
        alternate = f"http://127.0.0.1:{standby}{target}".encode()
        old = next(line for line in original.splitlines() if
                   line.strip().startswith(b"ProxyPass ") and native in line)
        new = old.replace(native, relay) + b" disablereuse=On"
        assert new in modified
        restored = restored.replace(new, old)
        extra = next(line for line in modified.splitlines() if
                     line.strip().startswith(b"ProxyPassReverse ") and alternate in line)
        assert public.encode() in extra
        restored = restored.replace(extra + b"\n", b"")
    assert restored == original
    with pytest.raises(RuntimeError, match="Unexpected Apache route"):
        route_to_relay(original.replace(b":8849/stats", b":9999/stats"), ports)


def test_scoreboard_uses_all_occupied_processes_and_rejects_an_unknown_old_process():
    doc = """<dt>Parent Server MPM Generation: 9</dt>
      <table><th rowspan="2">Slot</th><th rowspan="2">PID</th><th rowspan="2">Stopping</th>
      <tr><td>0</td><td>701</td><td>yes (old gen)</td><td>0</td><td>no</td></tr>
      <tr><td>2</td><td>900</td><td>no</td><td>0</td><td>yes</td></tr>
      <tr><td>Sum</td><td>2</td></tr></table>
      <tr><td><b>0-7</b></td><td>701</td><td>0/0/1</td><td>G
      <tr><td><b>1-8</b></td><td>-</td><td>0/0/1</td><td>.
      <tr><td><b>2-9</b></td><td>900</td><td>1/1/1</td><td>W"""
    assert scoreboard(doc) == (9, {7, 9}, True)
    with pytest.raises(ValueError):
        scoreboard(doc.replace("<b>0-7</b></td><td>701", "<b>0-7</b></td><td>702"))


@pytest.mark.parametrize("filename,original,alternate,port,new", [
    ("deploy/13flow.service", "13flow.service", "13flow-standby.service", 8000, 18000),
    ("deploy/13flow-pro.service", "13flow-pro.service", "13flow-pro-standby.service", 8001, 18001),
    ("mcp-server/deploy/13flow-mcp.service", "13flow-mcp.service", "13flow-mcp-standby.service", 8849, 18849),
])
def test_standby_uses_loopback_and_keeps_service_hardening(filename, original, alternate, port, new):
    live = (DEPLOY.parent / filename).read_text()
    standby = unit_text(live, original, alternate, port, new, "/var/lib/release/code",
                        "/var/lib/release/mcp-state", "/var/lib/release/env")
    assert "NoNewPrivileges=yes" in standby
    assert "ProtectSystem=strict" in standby
    assert "ProtectHome=yes" in standby
    assert "BindReadOnlyPaths=/var/lib/release/code:/opt/13flow" in standby
    if original.endswith("mcp.service"):
        assert "SocketBindDeny=any" in standby
        assert standby.endswith("SocketBindAllow=\nSocketBindAllow=tcp:18849\n")
        assert "BindPaths=/var/lib/release/mcp-state:/var/lib/13flow-mcp" in standby
        assert "MCP_X402_ENABLED=0" in standby
    else:
        assert f"--bind 127.0.0.1:{new} " in standby
        assert f"--bind 127.0.0.1:{port} " not in standby


def test_switch_waits_for_only_previous_13flow_connections(tmp_path, monkeypatch):
    proxy = object.__new__(Availability)
    proxy.routed_maybe = False
    proxy.forwarded = True
    vhost = tmp_path / "test.conf"
    vhost.write_bytes(b"relay")
    proxy.relay_config = vhost.read_bytes()
    proxy.selection = tmp_path / "selection"
    proxy._generation = lambda: pytest.fail("A traffic switch must not inspect Apache")
    proxy._reload = lambda: pytest.fail("A traffic switch must not reload Apache")
    monkeypatch.setitem(Availability.switch.__globals__, "VHOST", vhost)
    monkeypatch.setitem(Availability.switch.__globals__, "owned_file", Path.read_bytes)
    proxy.atomic = Path.write_bytes

    status = iter([(1, 1, 10), (1, 0, 10)])
    proxy._route_status = lambda: next(status)

    def await_drain(ready, **options):
        assert not ready()
        assert ready()

    proxy._await = await_drain
    proxy.switch(True)
    assert proxy.selection.read_bytes() == b"1" and proxy.routed_maybe

    def timeout(ready, **options):
        assert not ready()
        raise RuntimeError("Drain timed out")

    proxy._await = timeout
    proxy._route_status = lambda: (0, 11, 1)
    with pytest.raises(RuntimeError, match="Drain timed out"):
        proxy.switch(False)
    assert proxy.routed_maybe and proxy.selection.read_bytes() == b"0"
    proxy.close()  # No process cleanup on uncertain routing.
