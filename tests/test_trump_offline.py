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
    with pytest.raises(SystemExit, match="44/45"):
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
    assert len(PROFILES) == 45 and set(PROFILES) == TRUMP_CIKS <= VERIFIED_CIKS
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
    compact = compare(data, filings_for="")
    assert compact == {
        **result, "rows": [{key: value for key, value in row.items() if key != "filings"} for row in result["rows"]],
    }
    expanded = compare(data, filings_for="TEST")
    assert expanded == {**compact, "rows": [first, *compact["rows"][1:]]}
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
            assert f"<span>{title}</span>" in page_html
            assert page_html.count(f'href="{route[lang]}" class="tracker-nav"') == 2
            if path == "/funds":
                assert f"<strong>{title}</strong>" in page_html
                assert f"{len(PROFILES)} tracked filers" in page_html
                continue
            feature = page_html.split('class="tracker-feature"')[1].split('</section>')[0]
            assert f'href="{route[lang]}"' in feature and str(len(PROFILES)) in feature
            assert f'href="{route[lang]}?section=profiles#profiles"' in feature
            for params in ("sort=anomaly&direction=desc", "nearby=1"):
                destination = f'{route[lang]}?level=divergences&{params}'
                assert f'href="{destination}#evidence-intro"' in feature
                # Direct links must still land on the unavailable state without a Watch panel.
                body = api.get(destination).text
                assert 'data-panel="unavailable"' in body and body.count('id="evidence-intro"') == 1


def test_pages_api_and_isolation(tmp_path, monkeypatch):
    path = seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    assert api.get("/api/trump").status_code == 503
    html = api.get("/fr/trump").text
    assert 'data-panel="unavailable"' in html and '?section=profiles#profiles' in html
    assert 'data-group="' not in html
    profiles = api.get("/fr/trump?section=profiles").text
    assert profiles.count('data-group="') == len(PROFILES)
    assert 'href="/funds/0001024896"' in profiles and 'href="/funds/0001710477"' not in profiles
    refresh(path, tmp_path)
    prior = page(api)
    digest = hashlib.sha256(path.read_bytes()).digest()
    funds = api.get("/api/funds").json
    assert len(funds) == 4 and "0001024896" in {f["cik"] for f in funds}
    for prefix in ("", "/fr"):
        response = api.get(prefix + "/trump")
        assert response.status_code == 200 and 'data-panel="ready"' in response.text
        assert 'data-group="' not in response.text and 'class="compare-detail"' not in response.text
        assert 'detail=AAPL#symbol-AAPL' in response.text
        assert 'section=profiles#profiles' in response.text
        assert 'hreflang="fr" href="/fr/trump"' in response.text
        details = api.get(prefix + "/trump?detail=AAPL")
        assert details.status_code == 200 and details.text.count('class="compare-detail"') == 1
        assert 'id="symbol-AAPL" open' in details.text
        assert 'Test &lt;2&gt;' in details.text and "Test <2>" not in details.text
        assert 'href="/funds/0002059583"' in details.text
        assert api.get(prefix + "/trump?section=profiles").text.count('data-group="') == len(PROFILES)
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
    for params in ("detail=AAPL", "section=profiles"):
        assert api.get("/api/trump?" + params).status_code == 400
    for params in ("detail=", "detail=aapl", "detail=AAPL&detail=MSFT", "detail=AAPL&display=json",
                   "level=issuers&detail=AAPL", "section=other", "section=profiles&q=AAPL"):
        assert api.get("/trump?" + params).status_code == 400
    assert 'class="compare-detail"' not in api.get("/trump?detail=MISS").text
    monkeypatch.setenv("SMARTMONEY_DEMO", "1")
    assert create_app(str(path)).test_client().get("/api/trump").status_code == 503


def test_comparison_reuses_rankings_and_default_pages_until_inputs_change(tmp_path, monkeypatch):
    from smartmoney import api as api_module, trump

    path = seed(tmp_path)
    refresh(path, tmp_path)
    http = client(tmp_path, monkeypatch)
    builds, renders = [], []
    real_build = trump.build_comparison
    real_render = api_module.render_template

    def build(panel, base, reference):
        builds.append(base)
        return real_build(panel, base, reference)

    def render(template, **context):
        if template == "trump.html":
            renders.append(context["lang"])
        return real_render(template, **context)

    monkeypatch.setattr(trump, "build_comparison", build)
    monkeypatch.setattr(api_module, "render_template", render)
    first = http.get("/trump")
    second = http.get("/trump")
    assert first.headers["Content-Security-Policy"] != second.headers["Content-Security-Policy"]
    assert first.headers["Cache-Control"] == second.headers["Cache-Control"] == "no-store"
    assert 'data-panel="ready"' in first.text and 'data-panel="ready"' in second.text
    assert http.get("/fr/trump").status_code == 200
    first_rank = http.get("/api/trump").json
    assert http.get("/api/trump?view=higher&q=MISS").json["rows"] == []
    assert http.get("/api/trump?view=weight&page=99").status_code == 200
    assert http.get("/api/trump?base=global").status_code == 200
    assert http.get("/api/trump").json == first_rank
    assert renders == ["en", "fr"]
    assert builds == ["others", "global"]

    elapsed = api_module.time.time() + 60
    monkeypatch.setattr(api_module.time, "time", lambda: elapsed)
    assert http.get("/trump").status_code == 200
    assert http.get("/fr/trump").status_code == 200
    with monkeypatch.context() as reuse:
        reuse.setattr(trump, "compare", lambda *_a, **_kw: pytest.fail("rebuilt default comparison"))
        assert http.get("/api/trump?base=others&view=all&page=1&q=").json == first_rank
        assert 'data-panel="ready"' in http.get("/trump?level=holdings").text
    assert renders == ["en", "fr"]
    assert builds == ["others", "global"]

    # A new reference changes results even though the 13F journal hasn't moved.
    from smartmoney.exposure_prices import FILE
    from smartmoney.watch_store import encode
    prices = {"period": first_rank["periods"][0], "date": first_rank["periods"][0],
              "adjusted": False, "closes": {"AAPL": 123.45}, "excluded": []}
    (tmp_path / FILE).write_text(json.dumps({"data": prices, "sha256": hashlib.sha256(encode(prices).encode()).hexdigest()}))
    changed = http.get("/api/trump?q=AAPL").json
    assert changed["rows"][0]["selection"]["exposure"]["price_date"] == prices["date"]
    assert http.get("/api/trump").json != first_rank
    assert http.get("/trump").status_code == 200
    assert renders == ["en", "fr", "en"]
    assert builds == ["others", "global", "others"]


def test_unchanged_watch_panel_expires_even_after_preload(tmp_path, monkeypatch):
    from smartmoney import watch_api

    path = seed(tmp_path)
    refresh(path, tmp_path)
    http = client(tmp_path, monkeypatch)
    assert http.application.extensions["warm_public_market"]()
    observed = datetime.fromisoformat(http.get("/api/trump").json["observed"])

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed + timedelta(hours=36, seconds=1)

    monkeypatch.setattr(watch_api, "datetime", Later)
    assert http.get("/api/trump").status_code == 503
    for url in ("/trump", "/fr/trump"):
        assert 'data-panel="unavailable"' in http.get(url).text


@pytest.mark.parametrize("case", ["stale", "tampered", "revision", "unmatched", "page_bytes"])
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
            elif case == "page_bytes":
                db.execute("UPDATE pages SET payload='{}' WHERE digest=?", (meta["pages"][0],))
            else:
                meta["pages"] = ["a" * 64]
                db.execute("INSERT INTO pages VALUES(?,?)", ("a" * 64, "{}"))
            db.execute("UPDATE meta SET payload=?", (json.dumps(meta),))
    assert api.get("/api/trump").status_code == 503
    assert 'data-panel="unavailable"' in api.get("/trump").text
