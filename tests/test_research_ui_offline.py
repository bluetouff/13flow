"""Exercise the server-rendered research views without network access."""
import json

from smartmoney.api import create_app
from smartmoney.db import Store
from tests.confluence_fixtures import dated_cache
from tests.test_db_offline import AAPL, _save


def _client(tmp_path, monkeypatch, *, empty=False):
    monkeypatch.delenv("SMARTMONEY_DEMO", raising=False)
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    db = str(tmp_path / "ui.db")
    with Store(db) as store:
        if not empty:
            for cik, label, quarter, filing, value in [
                ("0000000001", "Earlier", "2025-12-31", "2026-02-13", 500000),
                ("0000000002", "Current", "2025-12-31", "2026-02-13", 2000),
                ("0000000002", "Current", "2026-03-31", "2026-05-12", 2000),
                ("0000000003", "New <fund>", "2026-03-31", "2026-05-12", 4000),
            ]:
                _save(store, cik, label, 'A "manager" & Co.', cik + "-" + quarter,
                      "13F-HR", filing, quarter, [("Apple", AAPL, value, 100, "")])
    return create_app(db, open_mode=True).test_client()


def test_overview_compares_same_quarter_and_escapes_labels(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    page = client.get("/fr").get_data(as_text=True)
    table = page.split("<tbody>")[1].split("</tbody>")[0]
    assert "T1 2026" in page and "Earlier" not in table
    assert "4,0 k$" in table
    assert table.index("New &lt;fund&gt;") < table.index("Current")
    assert table.count("<polyline") == 1  # flat series; first-time filers have no trend
    assert "2.00,15.50 98.00,15.50" in table
    assert 'href="/funds/0000000003"' in table
    funds = client.get("/funds").get_data(as_text=True)
    assert "Earlier" in funds and "2025-12-31" in funds
    assert "A &#34;manager&#34; &amp; Co." in funds
    assert "<fund>" not in funds


def test_research_ui_without_data_remains_navigable(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch, empty=True)
    for url in ("/", "/fr", "/funds", "/stocks", "/signals", "/faq", "/app"):
        resp = client.get(url)
        assert resp.status_code == 200
        page = resp.get_data(as_text=True)
        assert 'id="primary-links"' in page and 'id="finder"' in page
        assert 'assets/ui/site.css' in page and 'assets/ui/site.js' in page
        assert "'unsafe-inline'" not in resp.headers["Content-Security-Policy"].split("script-src")[1].split(";")[0]
    page = client.get("/").get_data(as_text=True)
    assert "No portfolios available" in page and "DEGRADED" in page
    assert "<polyline" not in page and "LIVE · EDGAR" not in page
    assert "Signals unavailable" in client.get("/signals").get_data(as_text=True)
    app = client.get("/app").get_data(as_text=True)
    assert 'id="main" data-build="open"' in app
    assert 'id="mast-meta">Latest 13F' in app
    assert 'id="srcBadge" class="badge live"' not in app
    for name in ("site.js", "site.css", "cockpit.css", "confluence.js", "flow.svg", "mark.svg"):
        assert client.get("/assets/ui/" + name).status_code == 200
    assert client.get("/assets/ui/dashboard.html").status_code == 404


def test_navigation_links_to_support_in_the_page_language(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch, empty=True)
    for path in ("/", "/fr", "/app", "/funds", "/developers", "/fr/developers"):
        page = client.get(path).get_data(as_text=True)
        nav = page.split("</nav>", 1)[0]
        fr = path.startswith("/fr")
        label = "Soutenir" if fr else "Support"
        target = "https://l0g.fr/soutenir/" if fr else "https://l0g.fr/en/support/"
        assert nav.count('class="support-link"') == 1, path
        assert f'href="{target}"' in nav, path
        assert f'aria-label="{label} l0g"' in nav, path
        assert f"<span>{label}</span>" in nav, path


def test_signal_directory_keeps_zero_distinct_from_missing(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    (tmp_path / "confluence-90.json").write_text(json.dumps(dated_cache(tmp_path / "ui.db", {"signals": [
        {"ticker": "AAPL", "score": 0, "issuer_name": "A&B"},
        {"ticker": "MSFT", "rationale": "Review <tag>"},
    ]})), encoding="utf-8")
    page = client.get("/signals").get_data(as_text=True)
    assert 'href="/signals/AAPL"' in page and "A&amp;B" in page
    assert 'class="amount">0<' in page and 'class="amount">—<' in page
    assert "Review &lt;tag&gt;" in page
    detail = client.get("/signals/MSFT").get_data(as_text=True)
    assert "Review &lt;tag&gt;" in detail and "Review <tag>" not in detail
    assert "<b>—</b>" in detail and "<b>None</b>" not in detail
