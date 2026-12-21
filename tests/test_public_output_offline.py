"""Exercise the publication gate without making requests outside the test app."""

from pathlib import Path

import pytest

from deploy.check_public_output import check_downloads, contains_private_details, only_theme_local_storage
from smartmoney.db import Store
from tests.test_db_offline import AAPL, _save
from tests.test_open_mode_offline import _admin_pbkdf2, create_app


@pytest.mark.parametrize("reference", [
    'localStorage.setItem("13flow-theme", "dark")',
    'localStorage.getItem("form-draft")',
    'window.localStorage',
    'LOCALSTORAGE',
])
def test_storage_check_exempts_only_the_fixed_theme_read(reference):
    head = '<script>const theme = localStorage.getItem("13flow-theme");'
    assert only_theme_local_storage("<p>No storage</p>")
    assert only_theme_local_storage(head + "</script>")
    assert not only_theme_local_storage(head + reference + ";</script>")


def test_pilot_and_pro_pages_only_read_theme_from_local_storage(tmp_path):
    client = create_app(str(tmp_path / "market.db"), open_mode=True).test_client()
    for path in ("/pilot/request", "/pro/onboarding", "/pro/workspace"):
        response = client.get(path)
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert only_theme_local_storage(body), path
        assert ("sessionstorage" in body.casefold()) == (path != "/pilot/request"), path


@pytest.mark.parametrize("body", [
    "sudo example", "systemctl list-timers", "Traceback (most recent call last)",
    r'{"source":"\/opt\/example"}', r'{"note":"\u002fvar\u002flib\u002fexample"}',
    "&#47;etc/example", "%2Ftmp%2Fexample", "unexpected.jsonl", "sec_rate_per_sec",
    "external_checks", "operator_policy", "admin_transform", "apiBase", "history_path_configured",
])
def test_private_output_is_rejected_without_logging_it(tmp_path, capsys, body):
    path = tmp_path / "response.txt"
    path.write_text(body, encoding="utf-8")
    assert not check_downloads(tmp_path)
    assert body not in capsys.readouterr().err
    path.write_text("https://13flow.eu/api/security-posture", encoding="utf-8")
    assert check_downloads(tmp_path)


def test_anonymous_responses_exclude_operator_details(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        raise OSError("private-canary")

    monkeypatch.setattr("http.client.HTTPConnection.request", offline)
    monkeypatch.setattr("requests.sessions.Session.request", offline)
    db = str(tmp_path / "market.db")
    with Store(db) as store:
        _save(store, "0001067983", "Fixture Fund", "Fixture Manager",
              "0001-26-000001", "13F-HR", "2026-05-15", "2026-03-31",
              [("APPLE INC", AAPL, 1000, 100, "")])
        store.apply_resolution(AAPL, "AAPL", None, "test", 1)
    monkeypatch.setenv("SMARTMONEY_PRO_API", "1")
    monkeypatch.setenv("SMARTMONEY_PRO_DB", str(tmp_path / "pro.db"))
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SMARTMONEY_GIT_SHA", "private-canary")
    monkeypatch.setenv("SMARTMONEY_ADMIN_PANEL_USER", "private-canary")
    monkeypatch.setenv("SMARTMONEY_ADMIN_SESSION_SECRET", "test-private-canary-session")
    monkeypatch.setenv("SMARTMONEY_ADMIN_PASSWORD_PBKDF2", _admin_pbkdf2("dummy"))
    app = create_app(db, secure_cookies=False, open_mode=True)
    client = app.test_client()
    root = Path(__file__).resolve().parents[1]
    fixtures = {"cik": "0001067983", "ticker": "AAPL", "watchlist_id": "demo",
                "key_id": "demo", "alert_id": "demo", "filename": "missing.txt"}

    def check(method, path):
        with client.open(path, method=method, json={} if method != "GET" else None) as response:
            if response.status_code >= 500 and response.status_code != 503:
                pytest.fail(f"Unexpected {response.status_code} on {method} {path}")
            if path.startswith(("/assets/", "/funds/", "/stocks/", "/api/fund/", "/api/stocks/")):
                assert response.status_code == 200, path
            if path.startswith("/api/pro/v1/admin/"):
                assert response.status_code in {401, 403}, path
            body = str(response.headers) + response.data.decode("utf-8", errors="replace")
            if contains_private_details(body) or "private-canary" in body or str(tmp_path) in body:
                pytest.fail(f"Private output on {method} {path}")

    for rule in app.url_map.iter_rules():
        for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
            if rule.rule.startswith("/assets/"):
                directory = root / rule.rule.split("<")[0].strip("/")
                for asset in sorted(directory.iterdir()):
                    if asset.suffix in {".js", ".css", ".svg", ".woff2", ".ttf"}:
                        check(method, "/" + asset.relative_to(root).as_posix())
            else:
                values = {key: fixtures[key] for key in rule.arguments}
                check(method, rule.build(values)[1])
    check("GET", "/missing-page")
    check("GET", "/api/data-quality?view=summary")
    check("GET", "/api/data-quality?view=invalid")
    check("GET", "/fr/trump?section=profiles")
    check("GET", "/trump?detail=AAPL")
    check("GET", "/api/signals/confluence?view=preview")
