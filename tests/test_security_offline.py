"""
Security regression tests. No network (DNS resolution disabled in URL checks).

Locks in the hardening so a future refactor can't silently reopen a hole.
"""

import json
import tempfile
from pathlib import Path

import pytest

from smartmoney.netsec import (validate_public_url, validate_email_recipient,
                               SSRFError, AddressError)
from smartmoney.parser import parse_info_table
from smartmoney.channels import EmailChannel, WebhookChannel
from tests.test_offline import _table


# ---- SSRF guard ----------------------------------------------------------
def test_ssrf_blocks_internal_targets():
    bad = [
        "http://127.0.0.1/x", "http://localhost/x", "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.5/", "http://192.168.1.1/", "http://[::1]/", "http://metadata/",
        "http://foo.internal/", "http://bar.local/", "ftp://example.com/", "file:///etc/passwd",
        "https://" + "a" * 4000,
    ]
    for url in bad:
        with pytest.raises(SSRFError):
            validate_public_url(url, resolve_dns=False)


def test_ssrf_allows_public_https():
    assert validate_public_url("https://hooks.example.com/abc", resolve_dns=False)
    assert validate_public_url("http://93.184.216.34/x", resolve_dns=False)  # public literal IP


def test_webhook_send_refuses_internal():
    class Boom:  # should never be reached
        def post(self, *a, **k): raise AssertionError("posted to internal URL!")
    ch = WebhookChannel("http://169.254.169.254/", session=Boom(), resolve_dns=False)
    with pytest.raises(SSRFError):
        ch.send(_FakeAlert())


# ---- email header injection ---------------------------------------------
def test_email_recipient_validation():
    validate_email_recipient("ok@example.com")
    for bad in ["a@b.com\nBcc: evil@x.com", "a@b.com\r\nSubject: x", "no-at-sign",
                "x@y", "a@@b.com", "\x00@b.com", ".a@b.com", "a.@b.com",
                "a@b..com", "!@!." + "!." * 98]:
        with pytest.raises(AddressError):
            validate_email_recipient(bad)


def test_email_channel_blocks_injected_recipient():
    sent = {}
    class FakeSMTP:
        def __init__(self, *a): pass
        def starttls(self, context=None): pass
        def login(self, *a): pass
        def send_message(self, msg): sent["msg"] = msg
        def quit(self): pass
    ch = EmailChannel("smtp.x", 587, "u", "p", "from@x.com", smtp_factory=FakeSMTP)
    with pytest.raises(AddressError):
        ch.send(_FakeAlert(), to_addr="a@b.com\nBcc: evil@x.com")
    assert "msg" not in sent                          # nothing sent
    ch.send(_FakeAlert(), to_addr="good@x.com")       # valid recipient works
    assert sent["msg"]["To"] == "good@x.com"


# ---- XML hardening -------------------------------------------------------
def test_xml_rejects_entity_bomb():
    bomb = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
            '<!ENTITY lol2 "&lol;&lol;&lol;">]><informationTable>&lol2;</informationTable>')
    with pytest.raises(Exception):
        parse_info_table(bomb)


def test_xml_normal_still_parses():
    rows = parse_info_table(_table([("APPLE INC", "037833100", 1000, 100, "")]))
    assert len(rows) == 1 and rows[0].cusip == "037833100"


@pytest.mark.parametrize("kind", ["13f", "form4"])
def test_sec_xml_requires_no_dtd_and_observes_byte_limit(kind, monkeypatch):
    from defusedxml.common import DTDForbidden
    from smartmoney import forms4, parser

    module, parse = ((parser, parser._parse_xml) if kind == "13f"
                     else (forms4, forms4._safe_xml))
    with pytest.raises(DTDForbidden):
        parse("<!DOCTYPE report><report/>")
    document = "<report>été</report>"
    size = len(document.encode("utf-8"))
    monkeypatch.setattr(module, "_MAX_XML_BYTES", size)
    assert parse(document).text == "été"
    if kind == "form4":
        assert parse(document.encode("utf-8")).text == "été"
    with pytest.raises(ValueError, match="size limit"):
        parse(document + " ")


# ---- API input validation + headers --------------------------------------
def test_api_failure_keeps_exception_details_private(tmp_path, caplog, monkeypatch):
    from smartmoney.api import _StoreConfluence, create_app

    db = str(tmp_path / "empty.db")
    app = create_app(db)
    marker = "private-error-detail"

    def unavailable(*args, **kwargs):
        raise RuntimeError(marker)

    app.add_url_rule("/test-error", view_func=unavailable)
    client = app.test_client()
    response = client.get("/test-error")
    assert response.status_code == 500
    assert response.get_json() == {"error": "internal_error"}
    assert "no-store" in response.headers["Cache-Control"]
    monkeypatch.setattr("requests.get", unavailable)
    assert _StoreConfluence(db, "test")._issuer_index() == {}
    monkeypatch.setattr("smartmoney.confluence_cache.database_stamp", unavailable)
    dashboard = client.get("/app")
    assert dashboard.status_code == 200 and marker not in dashboard.get_data(as_text=True)
    assert marker not in caplog.text
    for event in ("unhandled error", "SEC issuer index fetch failed",
                  "dashboard live-status injection failed"):
        assert any(event in msg and "RuntimeError" in msg for msg in caplog.messages)


def test_api_validation_and_headers():
    flask = pytest.importorskip("flask")  # noqa: F841
    from smartmoney.api import create_app
    with tempfile.TemporaryDirectory() as d:
        app = create_app(str(Path(d) / "empty.db"))
        c = app.test_client()
        assert c.get("/api/fund/not-a-cik").status_code == 400      # rejects junk CIK
        assert c.get("/api/compare?ciks=abc,def").status_code == 400
        r = c.get("/api/funds")
        assert r.status_code == 200
        assert r.headers.get("X-Content-Type-Options") == "nosniff"
        assert r.headers.get("X-Frame-Options") == "DENY"


def test_apache_method_policy_separates_public_and_pro_api():
    root = Path(__file__).resolve().parents[1]
    public_conf = (root / "deploy" / "apache-13flow.conf").read_text(encoding="utf-8")
    pro_conf = (root / "deploy" / "apache-13flow-pro.conf").read_text(encoding="utf-8")

    assert "<LimitExcept GET HEAD OPTIONS>" in public_conf
    assert "<LimitExcept GET HEAD OPTIONS POST PUT PATCH DELETE>" in pro_conf
    assert "ProxyPass        /api/pro/ http://127.0.0.1:8001/api/pro/" in pro_conf
    assert "<LimitExcept GET HEAD OPTIONS POST PUT PATCH DELETE>" in public_conf
    assert "ProxyPass        /api/pro/ http://127.0.0.1:8001/api/pro/" in public_conf
    assert "api/pro/|pro/admin/login" in public_conf


def test_mcp_modsecurity_parser_bug_is_bounded_without_disabling_inspection():
    root = Path(__file__).resolve().parents[1]
    public_conf = (root / "deploy" / "apache-13flow.conf").read_text(encoding="utf-8")
    mcp_location = public_conf.split('<LocationMatch "^/api/mcp$">', 1)[1].split(
        "</LocationMatch>", 1
    )[0]
    smoke = (root / "deploy" / "smoke-public.sh").read_text(encoding="utf-8")
    client = (root / "mcp-server" / "test-client.mjs").read_text(encoding="utf-8")
    readme = (root / "mcp-server" / "README.md").read_text(encoding="utf-8")

    assert "SecRequestBodyAccess Off" not in mcp_location
    assert "SecRuleEngine Off" not in mcp_location
    assert 'case "$mcp_malformed_status" in' in smoke
    assert "MCP malformed JSON rejected by ModSecurity 2.x (500)" in smoke
    assert "EXPECT_WAF_REJECTIONS ? [400, 500] : 400" in client
    assert "https://github.com/owasp-modsecurity/ModSecurity/issues/2807" in readme


def test_dependency_security_floors_are_pinned():
    root = Path(__file__).resolve().parents[1]
    requirements = {
        line.partition("#")[0].strip()
        for line in (root / "requirements.txt").read_text(encoding="utf-8").splitlines()
    }
    project = (root / "pyproject.toml").read_text(encoding="utf-8")
    for minimum in ("certifi>=2026.10.18", "urllib3>=2.8.0", "werkzeug>=3.1.9"):
        assert minimum in requirements
        assert f'"{minimum}"' in project

    package = json.loads(
        (root / "mcp-server" / "package.json").read_text(encoding="utf-8")
    )
    package_lock = json.loads(
        (root / "mcp-server" / "package-lock.json").read_text(encoding="utf-8")
    )
    install_guide = (root / "deploy" / "INSTALL_DEBIAN_APACHE.md").read_text(
        encoding="utf-8"
    )

    assert package["dependencies"]["@modelcontextprotocol/sdk"] == "1.32.1"
    assert package_lock["packages"][""]["dependencies"]["@modelcontextprotocol/sdk"] == "1.32.1"
    assert package_lock["packages"]["node_modules/@modelcontextprotocol/sdk"]["version"] == "1.32.1"
    assert package["dependencies"]["zod"] == "4.6.7"
    assert package_lock["packages"][""]["dependencies"]["zod"] == "4.6.7"
    assert package_lock["packages"]["node_modules/zod"]["version"] == "4.6.7"
    assert package["overrides"]["@hono/node-server"] == "2.1.6"
    assert package["overrides"]["body-parser"] == "2.4.0"
    assert package["overrides"]["cross-spawn"] == "7.1.2"
    assert package["overrides"]["fast-uri"] == "3.1.9"
    assert package["overrides"]["hono"] == "4.13.26"
    assert package["overrides"]["ip-address"] == "10.7.4"
    assert package["overrides"]["proxy-addr"] == "2.0.8"
    assert package["overrides"]["qs"] == "6.16.1"
    assert (
        package_lock["packages"]["node_modules/@hono/node-server"]["version"] == "2.1.6"
    )
    assert package_lock["packages"]["node_modules/body-parser"]["version"] == "2.4.0"
    assert {
        entry["version"] for path, entry in package_lock["packages"].items()
        if path.endswith("node_modules/cross-spawn")
    } == {"7.1.2"}
    assert package_lock["packages"]["node_modules/fast-uri"]["version"] == "3.1.9"
    assert package_lock["packages"]["node_modules/hono"]["version"] == "4.13.26"
    assert package_lock["packages"]["node_modules/ip-address"]["version"] == "10.7.4"
    assert package_lock["packages"]["node_modules/proxy-addr"]["version"] == "2.0.8"
    assert package_lock["packages"]["node_modules/qs"]["version"] == "6.16.1"
    assert '"pip>=26.2.1"' in install_guide


def test_public_smoke_distinguishes_retired_pricing_from_market_values():
    root = Path(__file__).resolve().parents[1]
    smoke = (root / "deploy" / "smoke-public.sh").read_text(encoding="utf-8")

    assert "has_retired_19_offer_copy" in smoke
    assert "! has_retired_19_offer_copy \"$out\"" in smoke
    assert "! grep -q '\\$19' \"$out\"" not in smoke


def test_private_stats_apache_boundary_and_csp_are_isolated():
    root = Path(__file__).resolve().parents[1]
    public_conf = (root / "deploy" / "apache-13flow.conf").read_text(encoding="utf-8")
    stats_conf = (root / "deploy" / "apache-13flow-stats.conf").read_text(encoding="utf-8")

    assert "IncludeOptional /etc/apache2/13flow-stats.conf" in public_conf
    assert "combined env=!13flow_stats_request" in public_conf
    assert 'LogFormat "%h %l - %t \\"%m %U\\" %>s %b" 13flow_stats_security' in public_conf
    assert "13flow_stats_access.log 13flow_stats_security env=13flow_stats_request" in public_conf
    assert '^/(?!stats(?:/|$)|api/mcp$|api/pro/' in public_conf
    assert 'ProxyPassMatch "^/stats(?:/|$)" !' in stats_conf
    assert 'RedirectMatch 302 "^/stats$" "/stats/"' in stats_conf
    stats_directory, stats_location = stats_conf.split('<LocationMatch "^/stats(?:/|$)">', 1)
    assert "AuthType Basic" not in stats_directory
    assert "AuthType Basic" in stats_location
    assert "AuthBasicProvider file" in stats_location
    assert "AuthUserFile /etc/apache2/13flow-stats.htpasswd" in stats_location
    assert "<Limit GET HEAD>\n        Require valid-user\n    </Limit>" in stats_location
    assert "<LimitExcept GET HEAD>" in stats_conf
    assert "private, no-store, max-age=0" in stats_conf
    assert "noindex, nofollow, noarchive" in stats_conf
    assert "Header onsuccess unset Content-Security-Policy" in stats_conf
    assert "Header always unset Content-Security-Policy" in stats_conf
    assert "script-src 'self' 'unsafe-inline' 'unsafe-eval'" in stats_conf
    assert "style-src 'self' 'unsafe-inline'" in stats_conf
    assert "connect-src 'none'" in stats_conf
    assert "object-src 'none'" in stats_conf
    assert "frame-ancestors 'none'" in stats_conf


def test_private_stats_generation_minimizes_data_and_is_sandboxed():
    root = Path(__file__).resolve().parents[1]
    generator = (root / "deploy" / "generate-stats.sh").read_text(encoding="utf-8")
    installer = (root / "deploy" / "install-stats.sh").read_text(encoding="utf-8")
    smoke = (root / "deploy" / "smoke-private-stats.sh").read_text(encoding="utf-8")
    service = (root / "deploy" / "13flow-stats.service").read_text(encoding="utf-8")
    timer = (root / "deploy" / "13flow-stats.timer").read_text(encoding="utf-8")

    for script_name in ("generate-stats.sh", "install-stats.sh", "smoke-private-stats.sh"):
        assert (root / "deploy" / script_name).stat().st_mode & 0o111

    for option in ("--anonymize-ip", "--anonymize-level=2", "--no-query-string", "--keep-last=90"):
        assert option in generator
    assert "--external-assets" in generator
    assert "mktemp --suffix=.html" in generator
    assert 'mv -f -- "$temporary_report"' in generator
    assert "htpasswd -i -B -C 12" in installer
    assert "${#password} -lt 16" in installer
    assert "groupadd --system \"$stats_user_name\"" in installer
    assert "--gid \"$stats_user_name\" --groups adm" in installer
    assert "chmod 640 \"$password_stage\"" in installer
    assert "chown root:www-data \"$password_stage\"" in installer
    assert "base64 --wrap=0" in installer
    assert 'header = "Authorization: Basic %s"' in installer
    assert "unset basic_auth" in installer
    assert "runuser -u \"$stats_user_name\" -- test -r /var/log/apache2/13flow_access.log" in installer
    assert "Refusing symlinked statistics runtime path" in installer
    assert "goaccess.css" in installer and "goaccess.js" in installer
    assert 'status" != "401"' in smoke
    assert "expected exactly one CSP header" in smoke
    assert 'redirect_location" != "/stats/"' in smoke
    assert 'redirect_location" != "$SITE/stats/"' in smoke
    assert "User=flowstats" in service
    assert "SupplementaryGroups=adm" in service
    assert "UMask=0077" in service
    for control in (
        "NoNewPrivileges=yes", "PrivateNetwork=yes", "ProtectSystem=strict",
        "ProtectHome=yes", "ProtectProc=invisible", "RestrictNamespaces=yes",
        "CapabilityBoundingSet=", "RestrictAddressFamilies=AF_UNIX",
        "SystemCallFilter=@system-service", "SystemCallErrorNumber=EPERM",
        "IPAddressDeny=any",
        "StateDirectoryMode=0700", "ReadOnlyPaths=/var/log/apache2",
        "InaccessiblePaths=-/etc/13flow -/etc/apache2/13flow-stats.htpasswd",
    ):
        assert control in service
    assert "OnCalendar=*:0/15" in timer
    assert "Persistent=true" in timer


def test_zen_default_vhost_is_inert_first_order_and_separately_logged():
    root = Path(__file__).resolve().parents[1]
    vhost = (root / "deploy" / "apache-zen-default.conf").read_text(encoding="utf-8")
    page = (root / "deploy" / "zen-default" / "index.html").read_text(encoding="utf-8")
    css = (root / "deploy" / "zen-default" / "zen.css").read_text(encoding="utf-8")
    deploy = (root / "deploy" / "deploy-code-safe.sh").read_text(encoding="utf-8")
    cert_activator_path = root / "deploy" / "activate-zen-default-cert.sh"
    cert_activator = cert_activator_path.read_text(encoding="utf-8")

    assert vhost.count("<VirtualHost *:") == 2
    assert "<VirtualHost *:80>" in vhost and "<VirtualHost *:443>" in vhost
    assert vhost.count("ServerName zen.invalid") == 2
    assert vhost.count("ServerAlias toonux.org toonux.com l0g.me l0g.us w2p.org") == 2
    assert vhost.count("DocumentRoot /var/www/html/zen-default") == 2
    assert vhost.count("FallbackResource /index.html") == 2
    assert vhost.count("<LimitExcept GET HEAD>") == 2
    assert "ProxyPass" not in vhost
    assert "zen_default_access.log zen_default_minimal" in vhost
    assert "13flow_access.log" not in vhost
    assert "script-src 'none'" in vhost
    assert "connect-src 'none'" in vhost
    assert "frame-ancestors 'none'" in vhost
    assert "X-Robots-Tag \"noindex, nofollow, noarchive\"" in vhost
    assert vhost.count('Header always unset Strict-Transport-Security') == 1
    assert vhost.count('Header always set Strict-Transport-Security "max-age=31536000"') == 1
    assert "includeSubDomains" not in vhost
    assert "preload" not in vhost
    assert "powered by Debian GNU Linux" in page
    assert "runned by bluetouff" in page
    assert "no service mapped to this hostname" in page
    assert "<script" not in page.lower()
    assert 'href="/zen.css"' in page
    assert "url(" not in css.lower()
    assert cert_activator_path.stat().st_mode & 0o111
    assert "zen_hosts=(toonux.org toonux.com l0g.me l0g.us w2p.org)" in cert_activator
    assert "openssl x509" in cert_activator and '-checkhost "$zen_host"' in cert_activator
    assert "apache2ctl configtest" in cert_activator
    assert "systemctl reload apache2" in cert_activator
    assert "default server zen.invalid" in cert_activator
    assert "The active ZEN vhost does not reference the dedicated certificate twice" in cert_activator
    assert "ZEN_DEFAULT_VHOST=/etc/apache2/sites-available/000-zen-default.conf" in deploy
    assert "ZEN_DEFAULT_CERT_DIR=/etc/letsencrypt/live/zen-default" in deploy
    assert "ZEN_DEFAULT_HOSTS=(toonux.org toonux.com l0g.me l0g.us w2p.org)" in deploy
    assert "the dedicated ZEN default certificate is incomplete" in deploy
    assert "openssl x509" in deploy and '-checkhost "$zen_host"' in deploy
    assert 'zen_default_cert_name=zen-default' in deploy
    assert "a2ensite 000-zen-default.conf" in deploy
    assert "apache2ctl -S" in deploy
    assert "default server zen.invalid" in deploy
    assert "ZEN default vhost map: verified for HTTP and HTTPS." in deploy
    assert "http://127.0.0.1/arbitrary/path" not in deploy
    assert "exit 4" not in deploy
    assert "set -Eeuo pipefail" in deploy
    assert "fail_deploy()" in deploy and "return 1" in deploy
    assert "trap rollback ERR" in deploy


def test_safe_deploy_restarts_and_stamps_pro_service():
    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy" / "deploy-code-safe.sh").read_text(encoding="utf-8")

    assert "systemctl stop 13flow-pro" in script
    assert "stamp_sha 13flow-pro.service" in script
    assert "systemctl restart 13flow-pro" in script
    assert "http://127.0.0.1:8001/api/pro/v1/openapi.json" in script
    assert "sudo EXPECTED_SHA=$SHA" in script
    assert "statistics installation is incomplete" in script
    assert "statistics password file ownership or mode is unsafe" in script
    assert '"$APP_DIR/deploy/apache-13flow-stats.conf" "$STATS_APACHE_FRAGMENT"' in script
    assert "systemctl restart 13flow-stats.timer" in script
    assert "systemctl start 13flow-stats.service" in script


# ---- helpers -------------------------------------------------------------
class _FakeAlert:
    target = ""
    def to_dict(self): return {"x": 1}
    def to_text(self): return "body"
    def subject(self): return "subject\r\nInjected: nope"   # CRLF must be stripped


def test_alert_subject_crlf_stripped_in_email():
    sent = {}
    class FakeSMTP:
        def __init__(self, *a): pass
        def starttls(self, context=None): pass
        def login(self, *a): pass
        def send_message(self, msg): sent["msg"] = msg
        def quit(self): pass
    EmailChannel("h", 587, "", "", "f@x.com", smtp_factory=FakeSMTP).send(
        _FakeAlert(), to_addr="g@x.com")
    assert "\n" not in sent["msg"]["Subject"] and "\r" not in sent["msg"]["Subject"]


if __name__ == "__main__":
    import sys
    sys.exit(pytest.main([__file__, "-q"]))
