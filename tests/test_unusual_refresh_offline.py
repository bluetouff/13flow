"""Regression coverage for independent publication and the stock-page handoff."""
from datetime import timedelta
import json
from pathlib import Path
import sqlite3

import pytest

from smartmoney.api import create_app
from smartmoney.db import Store
from smartmoney.form4_insights import CACHE_DIR
from smartmoney.form4_refresh import refresh, SEC_TICKERS
from smartmoney.forms4 import Form4Client
from smartmoney.relative_profiles import periods, prepare
from smartmoney.unusual_pages import presentation, read
from smartmoney.unusual_refresh import publish, seed_history, FILE
from tests.test_db_offline import _save
from tests.test_form4_refresh_offline import CIK, SYMBOL, CUSIP, NOW, TODAY, filing, _submissions


@pytest.fixture
def local(tmp_path):
    path = tmp_path / "market.db"
    ids = {str(n).zfill(10) for n in range(1, 9)}
    with Store(str(path)) as db:
        for i, d in enumerate(periods("2026-09-30")):
            for c in ids:
                rows = [("Example", str(100000000+j), 10*(100+i*(1 if j<10 else -1)),
                         100+i*(1 if j<10 else -1), "") for j in range(20)]
                if i != 4:
                    rows.append(("Example", CUSIP, 400, 40, ""))
                _save(db, c, "Fund "+c, "Manager", f"{c}-26-{i:06d}", "13F-HR",
                      (TODAY-timedelta(days=8-i)).isoformat(), d, rows)
        db.conn.execute("UPDATE holdings SET ticker=?,ticker_confidence=1 WHERE cusip=?", (SYMBOL, CUSIP))
        db.conn.commit()
    with Store(str(path), read_only=True) as db:
        profiles = prepare(tmp_path, path, db.conn, ids, TODAY)
    (tmp_path / CACHE_DIR).mkdir()
    return tmp_path, path, profiles, {SYMBOL: {(CUSIP, SYMBOL, "")}, "OTHER": {("100000001", "Other", "")}}


def update(state, now=TODAY):
    directory, path, profiles, universe = state
    with Store(str(path), read_only=True) as db:
        return publish(directory, path, db.conn, universe, profiles, now)


def collect(state, entries):
    directory, _, _, universe = state
    own = Form4Client(user_agent="Test contact@example.org", cache_dir=directory / "xml")

    def sec(url, *, limit, raw=False):
        if url == SEC_TICKERS:
            return {"0": {"ticker": SYMBOL, "cik_str": int(CIK)}}
        if not raw:
            return _submissions(SYMBOL, CIK, entries)
        return next(body for meta, body in entries if meta[0].replace("-", "") in url)

    return refresh(directory / CACHE_DIR, universe, now=NOW, sec=sec, shared=own, own=own,
                   limit=2, relative=True)


def test_separate_daily_publication_and_failure_isolation(local):
    root, path, _, _ = local
    untouched = root / "confluence-90.json"
    untouched.write_bytes(b"untouched")
    before = path.stat().st_mtime_ns
    assert update(local)["activity_rebuilt"] == 1
    assert read(root, path, TODAY, symbol=SYMBOL)["counts"]["return"] == 8
    collect(local, [filing(1, 2001), filing(2, 2001, day="2026-12-11", after=75000)])
    assert update(local)["activity_updated"] == 1
    assert update(local)["activity_updated"] == 0
    result = read(root, path, TODAY, symbol=SYMBOL)
    assert len(result["groups"]) == 1 and result["forms"] == 2
    assert result["people"][0]["personal"]["pct"] == 100
    assert result["people"][0]["personal"]["kind"] == "history_review"
    assert read(root, path, TODAY, view="filers", kind="many")["total"] == 1
    other = root / CACHE_DIR / "OTHER.json"
    doc = json.loads((root / CACHE_DIR / (SYMBOL + ".json")).read_text())
    doc.update(symbol="OTHER", cusip="100000001")
    doc["activity"]["forms"][0]["document"] = "../unsafe"
    other.write_text(json.dumps(doc))
    assert update(local)["activity_updated"] == 1
    assert read(root, path, TODAY, symbol="OTHER")["status"] == "review"
    assert read(root, path, TODAY, symbol=SYMBOL)["forms"] == 2
    assert path.stat().st_mtime_ns == before and untouched.read_bytes() == b"untouched"
    assert read(root, path, TODAY+timedelta(days=6)) is None
    update(local, TODAY+timedelta(days=6))
    assert not read(root, path, TODAY+timedelta(days=6), symbol=SYMBOL)["groups"]
    path.touch()
    assert read(root, path, TODAY) is None


def test_repeated_filing_is_not_independent_and_plans_stay_out(local):
    root, path, _, _ = local
    a = filing(1, 2001, plan="1")
    collect(local, [a, a])
    update(local)
    row = read(root, path, TODAY, symbol=SYMBOL)
    assert len(row["groups"]) == row["forms"] == 1
    assert not row["people"]
    assert row["groups"][0]["filings"][0]["plan"]


def test_ambiguous_security_never_borrows_a_history(local):
    root, path, _, universe = local
    universe["SECOND"] = {(CUSIP, "Other", "")}
    update(local)
    assert not read(root, path, TODAY, symbol=SYMBOL)["code"]
    assert not read(root, path, TODAY, symbol="SECOND")["moves"]


def test_history_import_is_atomic_and_refuses_a_gap(tmp_path):
    record = [CIK, SYMBOL, "Example", "2024-01-03", "4/A", "0", "", [["0000002001"]], [], {}]
    batch = {"0000001234-24-000001": record}
    with pytest.raises(ValueError):
        seed_history(tmp_path, [("2024-03-31", batch), ("2024-09-30", batch)])
    with sqlite3.connect(tmp_path / FILE) as db:
        assert db.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 0


def test_pages_and_public_contract(local, monkeypatch):
    root, path, _, _ = local
    collect(local, [filing(1, 2001)])
    update(local)
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(root))
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "1")
    monkeypatch.delenv("SMARTMONEY_DEMO", raising=False)
    from smartmoney import unusual_pages
    original = unusual_pages.read
    monkeypatch.setattr(unusual_pages, "read", lambda cache, db, today, **opts: original(cache, db, TODAY, **opts))
    with create_app(str(path)).test_client() as client:
        for base in ("/fr/ruptures", "/unusual-activity"):
            for query in ("", "?view=insiders", "?view=filers", "?symbol=TEST", "?filter=all"):
                response = client.get(base+query)
                assert response.status_code == 200
                assert b'example.org' not in response.data
                assert str(root).encode() not in response.data
                assert b'issuer-form4' not in response.data and FILE.encode() not in response.data
                assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
            detail = client.get(base+"?symbol=TEST").text
            assert "https://www.sec.gov/Archives/edgar/data/1234/" in detail
            assert 'href="/fr/ruptures?symbol=TEST"' in detail
            assert 'href="/unusual-activity?symbol=TEST"' in detail
            for query in ("?view=invalid", "?view=funds&view=filers", "?symbol=../x", "?page=-5", "?q=a%0ab"):
                assert client.get(base+query).status_code == 400
            assert client.get(base+"?symbol=UNKNOWN").status_code == 404
            assert "<script>alert(1)</script>" not in client.get(base+"?q=<script>alert(1)</script>").text


@pytest.mark.parametrize("kind,shares", [("exit", 1), ("exit_long", 772461)])
@pytest.mark.parametrize("lang", ["fr", "en"])
def test_stock_exit_reports_absence_without_inventing_a_sale(local, kind, shares, lang):
    root, path, _, _ = local
    update(local)
    activity = read(root, path, TODAY, symbol=SYMBOL)
    move = activity["moves"][0]
    move["kind"] = kind
    move["points"][-2]["shares"] = shares
    move["points"][-1]["shares"] = 0
    app = create_app(str(path))
    with app.app_context():
        template = app.jinja_env.get_template("unusual-stock.html")
        rendered = template.render(activity=activity, ua=presentation(lang), fr=lang == "fr")
    if lang == "fr":
        quantity = "1 action" if shares == 1 else "772 461 actions"
        assert f"T2 26 · {quantity} → T3 26 · Ligne absente du 13F" in rendered
    else:
        quantity = "1 share" if shares == 1 else "772,461 shares"
        assert f"Q2 26 · {quantity} → Q3 26 · No longer listed in the 13F" in rendered
    assert move["points"][-1]["url"] in rendered


def test_scheduled_form4_run_publishes_and_reuses_activity(local, monkeypatch, capsys):
    """Exercise the timer entry point, including its queue and the offline SEC boundary."""
    from smartmoney import form4_refresh

    root, path, profiles, _ = local
    monkeypatch.setenv("SEC_UA", "Test contact@example.org")
    monkeypatch.setattr(form4_refresh, "datetime", type("Clock", (), {"now": staticmethod(lambda tz: NOW)}))
    monkeypatch.setattr(form4_refresh, "quality_gate_report",
                        lambda *a, **k: {"comparable_ciks": list(profiles["managers"])})
    entries = [filing(1, 2001)]
    requested = []

    def offline(session, limiter, url, *, limit):
        requested.append(url)
        if url == SEC_TICKERS:
            return json.dumps({"0": {"ticker": SYMBOL, "cik_str": int(CIK)}}).encode()
        if url.endswith(".json"):
            return json.dumps(dict(_submissions(SYMBOL, CIK, entries), name="Example")).encode()
        assert url.endswith(".xml")
        return entries[0][1].encode()

    monkeypatch.setattr(form4_refresh, "_raw", offline)
    args = ["--db", str(path), "--cache-dir", str(root)]
    assert form4_refresh.main(args) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["activity_scope"] == stats["activity_updated"] == 1
    assert read(root, path, TODAY, symbol=SYMBOL)["forms"] == 1
    requested.clear()
    assert form4_refresh.main(args) == 0
    assert json.loads(capsys.readouterr().out)["activity_updated"] == 0
    assert not requested


def test_first_publication_replays_previous_receipts_only_with_matching_xml(local):
    root, path, profiles, universe = local
    collect(local, [filing(1, 2001), filing(2, 2001, day="2026-12-11", after=75000)])
    prior = root / CACHE_DIR / (SYMBOL + ".json")
    doc = json.loads(prior.read_bytes())
    del doc["activity"]
    prior.write_text(json.dumps(doc))
    original = prior.read_bytes()
    client = Form4Client(user_agent="Test contact@example.org", cache_dir=root / "xml")

    def replay():
        with Store(str(path), read_only=True) as db:
            publish(root, path, db.conn, universe, profiles, TODAY, archives=(client,))
        return read(root, path, TODAY, symbol=SYMBOL)

    result = replay()
    assert result["forms"] == 2 and result["people"][0]["personal"]["pct"] == 100
    assert prior.read_bytes() == original
    doc["relative"]["forms"][0][1] = "Different owner"
    prior.write_text(json.dumps(doc))
    assert replay()["status"] == "review"
    original_xml = client._filing_cache_path(CIK, filing(2, 2001)[0][0])
    original_xml.write_text("{}")
    prior.write_bytes(original)
    assert replay()["status"] == "pending"
    prior.write_text(json.dumps({**doc, "relative": {"status": "no_signal"}}))
    assert replay()["status"] == "pending"
