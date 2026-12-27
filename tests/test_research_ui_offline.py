"""Exercise the server-rendered research views without network access."""
import gzip
import json
import re
import sqlite3
from html.parser import HTMLParser

from smartmoney import api
from smartmoney.api import create_app
from smartmoney.db import Store
from tests.confluence_fixtures import dated_cache
from tests.test_db_offline import AAPL, NVDA, _save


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


def test_annual_filing_notes_are_bilingual_and_preserve_filing_dates(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch, empty=True)
    cases = {
        "AVGO": ("2026-12-16", {"2026-08-14", "2026-11-16"}, "106.531", "6,666,450", 6),
        "ORCL": ("2026-06-22", {"2026-05-15", "2026-02-17"}, "55.663", "4,440,008", 6),
        "OXY": ("2026-02-18", {"2025-11-14", "2026-02-17"}, "22.019", "264,941,431", 4),
        "NVDA": ("2026-02-25", {"2025-11-13", "2025-11-14", "2026-02-17"}, "215.938", "11,011,752", 8),
        "GOOGL": ("2026-02-05", {"2025-08-14", "2025-11-14"}, "91.447", "17,846,142", 8),
        "GOOG": ("2026-02-05", {"2025-08-14", "2025-11-14"}, "91.447", "7,596,819", 8),
        "UNH": ("2026-03-02", {"2025-11-13", "2025-11-14", "2026-02-13", "2026-02-17"}, "19.697", "1,197,273", 6),
        "TSLA": ("2026-01-29", {"2025-08-14", "2025-11-14"}, "12.771", "1,609,828", 6),
        "BA": ("2026-01-30", {"2025-08-14", "2025-11-14"}, "-12.080", "3,010,551", 4),
    }
    for ticker, (cutoff, filed, amount, shares, link_count) in cases.items():
        en_path = f"/stocks/{ticker}"
        fr_path = f"/fr{en_path}"
        blocks = []
        for lang, path, title in (
            ("en", en_path, "What changed in the 10-K"),
            ("fr", fr_path, "Ce qui a changé dans le 10-K"),
        ):
            response = client.get(path)
            assert response.status_code == 200
            html = response.get_data(as_text=True)
            assert f'<html lang="{lang}">' in html
            assert f'hreflang="en" href="{en_path}"' in html
            assert f'hreflang="fr" href="{fr_path}"' in html
            block = html.split('id="annual-filing"', 1)[1].split('</section>', 1)[0]
            assert title in block
            assert f'datetime="{cutoff}"' in block
            assert (amount.replace(".", ",") if lang == "fr" else amount) in block
            assert (shares.replace(",", " ") if lang == "fr" else shares) in block
            links = re.findall(r'href="([^"]+)"', block)
            assert len(links) == link_count
            assert all(link.startswith("https://www.sec.gov/Archives/edgar/data/") for link in links)
            holdings = block.split('id="annual-holdings"', 1)[1]
            filing_days = set(re.findall(r'(?:filed|déposé le) <time datetime="([^"]+)"', holdings))
            assert filing_days == filed
            assert all(day < cutoff for day in filing_days)
            if ticker == "ORCL":
                assert "13F/A" in holdings and "0000919574-26-003414-index.htm" in holdings
            if ticker in {"GOOG", "GOOGL"}:
                assert "Berkshire Hathaway · GOOGL" in holdings
                assert "TCI · GOOGL" in holdings and "TCI · GOOG" in holdings
            blocks.append(links)
        assert blocks[0] == blocks[1]

    assert b'id="annual-filing"' not in client.get("/stocks/PLTR").data
    assert client.get("/fr/stocks/PLTR").status_code == 404


def test_stock_holder_rows_keep_all_positions_and_escape_labels(tmp_path, monkeypatch):
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    db = str(tmp_path / "holders.db")
    label = '<img src=x onerror="alert(1)"> & fund'
    records = (
        ("0001067983", "0001067983-26-000001", label),
        ("0001103804", "0001103804-26-000002", "Second fund"),
    )
    with Store(db) as store:
        for cik, accession, name in records:
            _save(store, cik, name, "", accession, "13F-HR", "2026-05-14", "2026-03-31",
                  [("NVIDIA CORP", NVDA, 1000, 100, "")])
        store.apply_resolution(NVDA, "NVDA", None, "override", 1.0)
    client = create_app(db, open_mode=True).test_client()
    for prefix, heading, weight in (
        ("", "Latest Holders", "100.00%"),
        ("/fr", "Détenteurs au dernier trimestre", "100,00 %"),
    ):
        response = client.get(f"{prefix}/stocks/NVDA")
        assert response.status_code == 200
        table = response.text.split(f"<h2>{heading}</h2>", 1)[1].split("</tbody>", 1)[0]
        rows = table.split("<tbody>", 1)[1]
        assert rows.count("<tr>") == len(records)
        assert f'<td class="num">{weight}</td>' in rows
        assert '<img src=x' not in rows
        assert '&lt;img src=x onerror=&quot;alert(1)&quot;&gt; &amp; fund' in rows
        for cik, accession, _ in records:
            assert f'href="/funds/{cik}"' in rows
            assert f'https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace("-", "")}/' in rows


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
    portrait = client.get("/assets/ui/trump-tracker.webp")
    assert portrait.status_code == 200 and portrait.mimetype == "image/webp"
    assert portrait.data[8:12] == b"WEBP"
    assert client.get("/assets/ui/other.webp").status_code == 404
    assert client.get("/assets/ui/dashboard.html").status_code == 404
    flows = client.get("/api/consensus/cockpit").json
    assert flows["date"] is None and flows["funds_tracked"] == 0
    assert flows["buys"] == flows["holdings"] == []
    preview = client.get("/api/consensus/cockpit?view=preview").json
    assert preview["counts"] == {"buys": 0, "holdings": 0}
    assert preview["date"] is None and preview["revision"] == flows["revision"]


def test_public_pages_load_native_controls_and_same_origin_fonts(tmp_path, monkeypatch):
    class Elements(HTMLParser):
        def __init__(self, source):
            super().__init__()
            self.tags = []
            self.feed(source)

        def handle_starttag(self, tag, attrs):
            self.tags.append((tag, dict(attrs)))

    client = _client(tmp_path, monkeypatch)
    for path in ("/", "/fr", "/app", "/funds"):
        response = client.get(path)
        tags = Elements(response.get_data(as_text=True)).tags
        by_id = {attrs["id"]: (tag, attrs) for tag, attrs in tags if "id" in attrs}
        assert ("meta", {"name": "color-scheme", "content": "light dark"}) in tags, path
        assert any(tag == "script" and attrs.get("src", "").endswith("/ui/site.js")
                   and "defer" in attrs for tag, attrs in tags), path
        assert by_id["main"][1]["tabindex"] == "-1", path
        assert any(tag == "details" and attrs.get("class") == "mobile-nav"
                   for tag, attrs in tags), path
        assert by_id["finder"][1]["closedby"] == "any", path
        assert any(tag == "form" and attrs.get("method") == "dialog" for tag, attrs in tags), path
        assert any(tag == "link" and attrs.get("href") == "/assets/fonts/13flow-fonts-v2.css"
                   for tag, attrs in tags), path
        csp = response.headers["Content-Security-Policy"]
        assert "form-action 'none'" in csp
        assert all(attrs.get("nonce") and f"'nonce-{attrs['nonce']}'" in csp
                   for tag, attrs in tags if tag == "script" and "src" not in attrs), path
    table = Elements(client.get("/funds").get_data(as_text=True)).tags
    assert ("caption", {"class": "sr", "id": "directory-caption"}) in table
    assert any(tag == "div" and attrs.get("aria-labelledby") == "directory-caption"
               and attrs.get("tabindex") == "0" for tag, attrs in table)
    font = client.get("/assets/fonts/hanken-grotesk-400.woff2")
    assert font.status_code == 200 and font.data.startswith(b"wOF2")
    assert font.headers["Cache-Control"] == "public, max-age=31536000, immutable"
    assert len(font.data) < len(client.get("/assets/fonts/hanken-grotesk-400.ttf").data)


def test_flow_ranking_matches_full_api_and_invalidates_on_wal_commit(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "1")
    monkeypatch.delenv("SMARTMONEY_DEMO", raising=False)
    with Store(str(path)) as store:
        for cik in ("0000000001", "0000000002"):
            _save(store, cik, "Fund " + cik, "PM", cik + "-1", "13F-HR", "2026-02-13",
                  "2025-12-31", [("Apple", AAPL, 700, 10, "")])
            _save(store, cik, "Fund " + cik, "PM", cik + "-2", "13F-HR", "2026-05-12",
                  "2026-03-31", [("Apple", AAPL, 700, 10, ""), ("Nvidia", NVDA, 500, 5, "")])
        store.apply_resolution(AAPL, "AAPL", None, "test", 1)
        store.apply_resolution(NVDA, "NVDA", None, "test", 1)

    base = "/api/consensus/cockpit"
    calls = []
    real_moves = api.consensus_moves

    def count_moves(*args, **kwargs):
        calls.append(True)
        return real_moves(*args, **kwargs)

    monkeypatch.setattr(api, "consensus_moves", count_moves)
    client = create_app(str(path)).test_client()
    full_buys = client.get("/api/consensus/buys?min_funds=2").json
    full_holds = client.get("/api/consensus/holdings?min_funds=2").json
    response = client.get(base)
    summary = response.json
    assert summary["schema"] == "13flow/consensus-cockpit/v1"
    assert summary["date"] == full_buys["date"] == full_holds["date"] == "2026-03-31"
    assert summary["funds_tracked"] == 2
    columns = ("cusip", "ticker", "issuer", "n_funds")
    assert summary["buys"] == [[row[key] for key in columns] for row in full_buys["rows"]]
    assert summary["holdings"] == [[row[key] for key in (*columns, "total_value")] for row in full_holds["rows"]]
    assert len(calls) == 1
    assert "Accept-Encoding" in response.vary
    packed = client.get(base, headers={"Accept-Encoding": "gzip"})
    assert packed.content_encoding == "gzip" and gzip.decompress(packed.data) == response.data
    assert client.get(base, headers={"Accept-Encoding": "gzip;q=0"}).data == response.data

    query = {"book": "buys", "cusip": NVDA, "revision": summary["revision"]}
    row = client.get(base, query_string=query).json["row"]
    assert set(zip(row["funds"], row["moves"])) == set(zip(full_buys["rows"][0]["funds"],
                                                           full_buys["rows"][0]["moves"]))
    holding = client.get(base, query_string={**query, "book": "holdings"}).json["row"]
    assert holding == next(row for row in full_holds["rows"] if row["cusip"] == NVDA)
    assert client.get(base, query_string={**query, "cusip": "ABSENT"}).status_code == 404
    assert client.get(base, query_string={**query, "book": "unknown"}).status_code == 400
    assert client.get(base, query_string={**query, "revision": "x"}).status_code == 400
    assert len(calls) == 1  # both rankings and details reuse the same snapshot

    writer = sqlite3.connect(path)
    try:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        writer.execute("UPDATE holdings SET issuer='Nvidia Updated' WHERE cusip=?", (NVDA,))
        writer.commit()
        assert path.with_name("market.db-wal").exists()
        assert client.get(base, query_string=query).status_code == 409
        fresh = client.get(base).json
        assert client.get(base + "?view=preview").json["revision"] == fresh["revision"]
        assert fresh["buys"][0][2] == "Nvidia Updated"
        assert fresh["revision"] != summary["revision"] and len(calls) == 2
    finally:
        writer.close()


def test_preview_is_the_first_page_of_both_rankings(tmp_path, monkeypatch):
    base = "/api/consensus/cockpit"
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "1")
    path = tmp_path / "market.db"
    with Store(str(path)) as s:
        for i in ("1", "2"):
            cik = i.zfill(10)
            for q, date in enumerate(("2025-12-31", "2026-03-31")):
                rows = [("Issuer", str(j).zfill(9), 1000, 10 + q, "") for j in range(1, 26)]
                _save(s, cik, "Fund " + i, "PM", i + str(q), "13F-HR", date, date, rows)
    http = create_app(str(path)).test_client()
    url = base + "?view=preview"
    response = http.get(url)
    preview = response.json
    full = http.get(base).json
    assert preview["schema"] == "13flow/consensus-preview/v1"
    for key in ("date", "funds_tracked", "revision"):
        assert preview[key] == full[key]
    for key in ("buys", "holdings"):
        assert preview["counts"][key] == len(full[key]) == 25
        assert preview[key] == full[key][:20]
    assert gzip.decompress(http.get(url, headers={"Accept-Encoding": "gzip"}).data) == response.data
    for invalid in ("?view=full", "?view=preview&view=preview", "?view=preview&book=buys"):
        assert http.get(base + invalid).status_code == 400


def test_legacy_consensus_and_discovery_reuse_snapshot_across_query_variants(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    with Store(str(tmp_path / "ui.db")) as store:
        store.apply_resolution(AAPL, "AAPL", None, "test", 1)
    gates, buys = [], []
    real_gate, real_buys = api._trusted_active_ciks, api.consensus_moves

    def gate(*args, **kwargs):
        gates.append(True)
        return real_gate(*args, **kwargs)

    def moves(*args, **kwargs):
        buys.append(True)
        return real_buys(*args, **kwargs)

    monkeypatch.setattr(api, "_trusted_active_ciks", gate)
    monkeypatch.setattr(api, "consensus_moves", moves)
    base = "/api/consensus/buys"
    initial = client.get(base + "?min_funds=1").json
    for min_funds in (2, 3, 5):
        other = client.get(base, query_string={"min_funds": min_funds, "date": initial["date"]}).json
        assert other["rows"] == [r for r in initial["rows"] if r["n_funds"] >= min_funds]
    assert len(buys) == 1
    discover = "/api/watchlist/discover"
    detail = client.get(discover + "?limit=1").json
    assert detail["items"][0]["ticker"] == "AAPL"
    assert detail["metadata"]["candidate_scan_limit"] == 3
    assert client.get(discover + "?min_score=100").json["items"] == []
    assert client.get(discover + "?limit=2").json["items"][0] == detail["items"][0]
    assert len(gates) == 2  # one consensus book, one discovery universe
    with sqlite3.connect(tmp_path / "ui.db") as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("UPDATE holdings SET issuer='Corrected' WHERE cusip=?", (AAPL,))
        writer.commit()
        updated = client.get(discover + "?limit=1").json
        assert updated["items"][0]["discovery"]["issuer"] == "Corrected"
        assert client.get(base + "?min_funds=1").status_code == 200
        assert len(gates) == 4 and len(buys) == 2


def test_dashboard_status_reuses_snapshot_and_follows_database_update(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    calls = []
    real_quality = api.data_quality_report

    def count_quality(*args, **kwargs):
        calls.append(True)
        return real_quality(*args, **kwargs)

    monkeypatch.setattr(api, "data_quality_report", count_quality)
    assert "3 funds" in client.get("/app").get_data(as_text=True)
    assert "3 funds" in client.get("/app").get_data(as_text=True)
    assert len(calls) == 1
    with Store(str(tmp_path / "ui.db")) as store:
        _save(store, "0000000004", "Next", "PM", "Next-1", "13F-HR", "2026-05-12",
              "2026-03-31", [("Nvidia", NVDA, 500, 5, "")])
    assert "4 funds" in client.get("/app").get_data(as_text=True)
    assert len(calls) == 2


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
