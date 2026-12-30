"""Unit tests for retaining a ready 13FLOW backend through an Apache reload."""
from pathlib import Path
import runpy

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
api = runpy.run_path(str(DEPLOY / "availability.py"))
ROUTES = api["ROUTES"]
route_to_standby = api["route_to_standby"]
scoreboard = api["scoreboard"]
unit_text = api["unit_text"]
Availability = api["Availability"]


def test_repoint_only_the_eight_proxy_directives():
    original = (DEPLOY / "apache-13flow.conf").read_bytes()
    alternate = route_to_standby(original)
    differences = [(a, b) for a, b in zip(original.splitlines(), alternate.splitlines(), strict=True) if a != b]
    assert len(differences) == 8
    for old, new in differences:
        assert old.strip().split()[0] in (b"ProxyPass", b"ProxyPassReverse")
        assert any(old.replace(f":{src}/".encode(), f":{dst}/".encode()) == new
                   for _, _, src, dst in ROUTES)
    with pytest.raises(RuntimeError, match="Unexpected Apache route"):
        route_to_standby(original.replace(b":8849/stats", b":9999/stats"))


def test_scoreboard_uses_occupied_slots_from_all_generations():
    doc = """<dt>Parent Server MPM Generation: 9</dt>
      <table><tr><th>Srv</th></tr>
      <tr><td><b>0-7</b></td><td>701</td><td>0/0/1</td><td>G
      <tr><td><b>1-8</b></td><td>-</td><td>0/0/1</td><td>.
      <tr><td><b>2-9</b></td><td>900</td><td>1/1/1</td><td>W"""
    assert scoreboard(doc) == (9, {7, 9})
    with pytest.raises(RuntimeError):
        scoreboard("<h1>Service Unavailable</h1>")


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


def test_ambiguous_switch_never_stops_the_standby(tmp_path, monkeypatch):
    proxy = object.__new__(Availability)
    proxy.monitor_ready = True
    proxy.routed_maybe = False
    proxy.normal, proxy.routed = b"primary", b"standby"
    vhost = tmp_path / "test.conf"
    vhost.write_bytes(proxy.normal)
    monkeypatch.setitem(Availability.switch.__globals__, "VHOST", vhost)
    monkeypatch.setitem(Availability.switch.__globals__, "owned_file", Path.read_bytes)
    proxy._generation = lambda: (1, {0, 1})
    proxy._reload = lambda: None
    proxy.atomic = Path.write_bytes

    def timeout(ready):
        assert not ready()
        raise RuntimeError("Drain timed out")

    proxy._await = timeout
    with pytest.raises(RuntimeError, match="Drain timed out"):
        proxy.switch(True)
    assert proxy.routed_maybe and vhost.read_bytes() == proxy.routed
    proxy.close()  # No process cleanup on uncertain routing.
