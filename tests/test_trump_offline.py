"""Descriptive comparisons stay separate from the existing 13F and Watch contracts."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import runpy
import sqlite3
from html import unescape
from urllib.parse import urlsplit

import pytest

from smartmoney.api import create_app
from smartmoney.db import Store
from smartmoney.registry import TRUMP_CIKS, VERIFIED_CIKS
from smartmoney.trump import compare
from smartmoney.trump_profiles import GROUPS, PROFILES
from smartmoney.watch_store import refresh
from tests.test_db_offline import AAPL, MSFT, _save
from tests.test_watch_panel_offline import client, page


def test_zen_cockpit_requires_installed_registry_and_distinct_filings(tmp_path):
    deploy = Path(__file__).resolve().parents[1] / "deploy"
    verify = runpy.run_path(str(deploy / "check-cockpit.py"))["verify"]
    script = (deploy / "deploy-code-safe.sh").read_text()
    assert script.index("check-cockpit.py") < script.index('cp -aT "$APP_DIR" "$backup"')
    path = tmp_path / "market.db"
    with pytest.raises(SystemExit):
        verify(path, TRUMP_CIKS)
    assert not path.exists()
    ids = sorted(TRUMP_CIKS)
    db = sqlite3.connect(path)
    with db:
        db.execute("CREATE TABLE filings (cik TEXT)")
        db.executemany("INSERT INTO filings VALUES (?)", [(i,) for i in ids[1:] + [ids[-1], "0000000001"]])
    with pytest.raises(SystemExit, match="36/37"):
        verify(path, TRUMP_CIKS)
    with db:
        db.execute("INSERT INTO filings VALUES (?)", (ids[0],))
    db.close()
    with pytest.raises(SystemExit):
        verify(path, frozenset())
    before = path.read_bytes()
    verify(path, TRUMP_CIKS)
    assert path.read_bytes() == before


def test_roster():
    assert len(PROFILES) == 37 and set(PROFILES) == TRUMP_CIKS <= VERIFIED_CIKS
    for profile in PROFILES.values():
        assert profile.en and profile.fr and profile.name and profile.group in GROUPS
        assert len(profile.sources) >= 2
        for url in profile.sources:
            parsed = urlsplit(url)
            assert parsed.scheme == "https" and parsed.hostname and not parsed.username


def test_exact_gaps_opposition_ties_and_paging():
    data = {"periods": ["2026-09-30", "2026-06-30"], "observed": "2026-11-18",
            "selected": ["a", "b", "c"], "others": ["d", "e"],
            "rows": {"TEST": ([("a", "entries", "1"), ("b", "adds", "2"),
                               ("d", "trims", "3"), ("e", "exits", "4")], True),
                     "TWO": ([("a", "trims", "1"), ("b", "adds", "2"),
                              ("d", "entries", "3")], False)}}
    data["rows"].update({f"A{i:02}": ([("a", "holds", "1")], False) for i in range(13)})
    result = compare(data)
    assert result["opposite_count"] == 1 and result["symbols"] == 15
    first = result["rows"][0]
    assert first["selection"]["net"] == 2 and first["selection"]["net_pct"] == 66.67
    assert first["benchmark"]["net_pct"] == -100 and first["gap_pp"] == 166.67
    assert first["opposite"] and first["splits_checked"]
    assert compare(data, view="opposite")["matched"] == 1
    assert compare(data, view="lower")["rows"][0]["ticker"] == "TWO"
    assert compare(data, view="higher")["matched"] == 1
    assert compare(data, query="MISS")["rows"] == []
    second = compare(data, page=2)
    assert [r["ticker"] for r in second["rows"]] == ["A10", "A11", "A12"]
    overall = compare(data, base="global")
    assert overall["benchmark_size"] == 5 and overall["opposite_count"] == 0
    assert overall["rows"][0]["gap_pp"] == 66.67
    assert overall["rows"][0]["benchmark"]["net"] == 0


def seed(tmp_path):
    path = tmp_path / "market.db"
    with Store(str(path)) as s:
        for i, cik in enumerate(["0002059583", "0001393825", "0001067983", "0001024896"]):
            for j, q in enumerate(["2026-03-31", "2026-06-30"]):
                if i == 3 and j == 0:
                    continue
                rows = [("Microsoft", MSFT, 2000, 100, "")]
                if i != 1:
                    shares = 100 + (10 if i == 0 else -10) * j
                    rows.append(("Apple", AAPL, shares * 10, shares, ""))
                _save(s, cik, f"Test <{i}>", "Manager", f"{cik}-26-{j:06d}", "13F-HR", q, q, rows)
        s.apply_resolution(AAPL, "AAPL", None, "test", 1)
        s.apply_resolution(MSFT, "MSFT", None, "test", 1)
    return path


def test_watch_title_and_form4_scope(tmp_path, monkeypatch):
    seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    route = next(r for r in api.get("/api/i18n").json["routes"] if r["id"] == "trump")
    for lang, title in (("fr", "veille de fonds liés à l'administration Trump"),
                        ("en", "Tracking funds linked to the Trump administration")):
        assert route[lang + "_label"] == title
        html = unescape(api.get(route[lang]).text)
        assert f"<h1>{title}</h1>" in html and f"<title>{title} · 13FLOW</title>" in html
        intro = html.split('class="comparison-intro">')[1].split('</header>')[0]
        assert '<a href="/signals">Confluence</a>' in intro and 'Form 4' in intro and '13F' in intro
        for path in (("/fr",) if lang == "fr" else ("/", "/funds")):
            page_html = unescape(api.get(path).text)
            assert f"<strong>{title}</strong>" in page_html and f"<span>{title}</span>" in page_html


def test_pages_api_and_isolation(tmp_path, monkeypatch):
    path = seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    assert api.get("/api/trump").status_code == 503
    html = api.get("/fr/trump").text
    assert 'data-panel="unavailable"' in html and html.count('data-group="') == 37
    assert 'href="/funds/0001024896"' in html and 'href="/funds/0001710477"' not in html
    refresh(path, tmp_path)
    prior = page(api)
    digest = hashlib.sha256(path.read_bytes()).digest()
    funds = api.get("/api/funds").json
    assert len(funds) == 4 and "0001024896" in {f["cik"] for f in funds}
    for prefix in ("", "/fr"):
        response = api.get(prefix + "/trump")
        assert response.status_code == 200 and 'data-panel="ready"' in response.text
        assert response.text.count('data-group="') == 37
        assert 'hreflang="fr" href="/fr/trump"' in response.text
        assert 'Test &lt;2&gt;' in response.text and "Test <2>" not in response.text
        assert 'href="/funds/0002059583"' in response.text
        assert f'href="{prefix}/trump"' in api.get(prefix or "/").text
    report = api.get("/api/trump?view=opposite&q=aapl").json
    assert report["selection_size"] == 2 and report["benchmark_size"] == 1
    assert "0001024896" not in report["selection_ciks"]
    assert report["rows"][0]["gap_pp"] == 150
    assert api.get("/api/trump?base=global&q=AAPL").json["rows"][0]["gap_pp"] == 50
    assert api.get("/api/funds").json == funds and page(api) == prior
    assert digest == hashlib.sha256(path.read_bytes()).digest()
    assert api.post("/api/trump").status_code == 405
    for params in ("base=test", "view=other", "q=%3Cimg%3E", "q=a&q=b", "page=0", "index=1"):
        assert api.get("/api/trump?" + params).status_code == 400
    monkeypatch.setenv("SMARTMONEY_DEMO", "1")
    assert create_app(str(path)).test_client().get("/api/trump").status_code == 503


@pytest.mark.parametrize("case", ["stale", "tampered", "revision", "unmatched"])
def test_snapshot_fails_closed_even_after_warmup(tmp_path, monkeypatch, case):
    path = seed(tmp_path)
    refresh(path, tmp_path)
    api = client(tmp_path, monkeypatch)
    assert api.get("/api/trump").status_code == 200
    if case == "revision":
        with Store(str(path)) as store:
            assert store.conn.execute("UPDATE holdings SET ticker=NULL WHERE cusip=?", (MSFT,)).rowcount
    else:
        with sqlite3.connect(tmp_path / "watch-v1.db") as db:
            meta = json.loads(db.execute("SELECT payload FROM meta").fetchone()[0])
            if case == "stale":
                meta["observed"] = (datetime.now(timezone.utc) - timedelta(hours=37)).isoformat()
            elif case == "unmatched":
                meta["funds"] = ["0001067983"]
            else:
                meta["pages"] = ["a" * 64]
                db.execute("INSERT INTO pages VALUES(?,?)", ("a" * 64, "{}"))
            db.execute("UPDATE meta SET payload=?", (json.dumps(meta),))
    assert api.get("/api/trump").status_code == 503
    assert 'data-panel="unavailable"' in api.get("/trump").text
