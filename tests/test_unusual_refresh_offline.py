"""Regression coverage for independent publication and the stock-page handoff."""
from datetime import timedelta
import json
from pathlib import Path
import sqlite3

import pytest
import requests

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


def collect(state, entries, *, now=NOW, shard=None, paused=None):
    directory, _, _, universe = state
    own = Form4Client(user_agent="Test contact@example.org", cache_dir=directory / "xml")

    def sec(url, *, limit, raw=False):
        if url == SEC_TICKERS:
            return {"0": {"ticker": SYMBOL, "cik_str": int(CIK)}}
        if not raw:
            if shard is None:
                return _submissions(SYMBOL, CIK, entries)
            if url.endswith("-submissions-001.json"):
                return _submissions(SYMBOL, CIK, shard)["filings"]["recent"]
            data = _submissions(SYMBOL, CIK, entries)
            data["filings"]["files"] = [{"name": f"CIK{CIK}-submissions-001.json", "filingTo": "2026-10-01"}]
            return data
        if paused and paused.replace("-", "") in url:
            response = requests.Response()
            response.status_code = 429
            raise requests.HTTPError(response=response)
        return next(body for meta, body in entries + (shard or []) if meta[0].replace("-", "") in url)

    return refresh(directory / CACHE_DIR, universe, now=now, sec=sec, shared=own, own=own,
                   limit=2, relative=True)


@pytest.fixture
def quarter_end(local):
    update(local)
    with sqlite3.connect(local[0] / FILE) as db:
        db.execute("INSERT INTO coverage VALUES('archive','2026-09-30')")
    return local


@pytest.mark.parametrize("offset,expected", [(2, 0), (3, 1), (6, 1)])
def test_history_continues_across_verified_empty_dates(quarter_end, offset, expected):
    root, path, _, _ = quarter_end
    now = NOW + timedelta(days=offset)
    stats = collect(quarter_end, [filing(1, 2001)], now=now)
    assert stats["history_reconciled"] == expected
    update(quarter_end, now.date())
    assert read(root, path, now.date(), symbol=SYMBOL)["people"][0]["personal"]["kind"] == "quiet"
    with sqlite3.connect(root / FILE) as db:
        assert db.execute("SELECT through FROM coverage WHERE identity!='archive'").fetchone() == (now.date().isoformat(),)
    stats = collect(quarter_end, [filing(1, 2001)], now=now+timedelta(days=2))
    assert not stats["history_reconciled"]


@pytest.mark.parametrize("amended", [True, False])
def test_existing_gap_is_rechecked_once_without_waiting_two_days(local, amended):
    root, path, _, _ = local
    now = NOW + timedelta(days=3)
    entries = [filing(1, 2001)]
    if amended:
        entries.append(filing(2, 2001, "2026-10-01", form="4/A"))
    # A legacy receipt checked on Dec 31 starts on Oct 2. It predates gap handling.
    collect(local, entries, now=now)
    update(local, now.date())
    with sqlite3.connect(root / FILE) as db:
        db.execute("INSERT INTO coverage VALUES('archive','2026-09-30')")
    assert read(root, path, now.date(), symbol=SYMBOL)["people"][0]["personal"]["kind"] == "history_review"
    stats = collect(local, entries, now=now+timedelta(minutes=30))
    assert stats["queued"] == 1 and stats["history_reconciled"] == int(not amended)
    update(local, now.date())
    kind = read(root, path, now.date(), symbol=SYMBOL)["people"][0]["personal"]["kind"]
    assert kind == ("history_review" if amended else "quiet")
    assert collect(local, entries, now=now+timedelta(hours=1))["queued"] == 0


def test_older_amendment_with_continuous_coverage_keeps_normal_rotation(quarter_end):
    root, path, _, _ = quarter_end
    now = NOW + timedelta(days=3)
    record = [CIK, SYMBOL, "Example", "2026-09-10", "4/A", "0", "", [["0000002001"]], [], {}]
    with sqlite3.connect(root / FILE) as db:
        db.execute("INSERT INTO history VALUES(?,?,?,?,?)",
                   (CIK, "0000002001", CIK+"-26-000003", record[3], json.dumps(record)))
    entries = [filing(1, 2001)]
    collect(quarter_end, entries, now=now)
    update(quarter_end, now.date())
    assert read(root, path, now.date(), symbol=SYMBOL)["people"][0]["personal"]["kind"] == "history_review"
    queue = root / CACHE_DIR / "_queue.json"
    queue.write_text(json.dumps({**json.loads(queue.read_text()), "history_attempts": {}}))
    assert collect(quarter_end, entries, now=now+timedelta(hours=1))["queued"] == 0


def test_late_filed_sale_in_missing_shard_is_prior_only_and_idempotent(quarter_end):
    root, path, _, _ = quarter_end
    now = NOW + timedelta(days=3)
    meta, xml = filing(2, 2001, "2026-10-01")
    sale = (meta, xml.replace("2026-10-01", "2026-09-30").replace(">P<", ">S<").replace(">A<", ">D<"))
    stats = collect(quarter_end, [filing(1, 2001)], now=now, shard=[sale, sale])
    assert stats["history_reconciled"] == 1
    doc = json.loads((root / CACHE_DIR / (SYMBOL+".json")).read_text())
    assert len(doc["relative"]["forms"]) == len(doc["activity"]["forms"]) == len(doc["reports"]) == 1
    for _ in range(2):
        update(quarter_end, now.date())
        data = read(root, path, now.date(), symbol=SYMBOL)
        assert data["forms"] == 1
        ev = data["people"][0]["personal"]
        assert ev["kind"] == "reversal" and ev["prior"]["sales"] == 1
        assert ev["prior"]["links"][0]["filed"] == "2026-10-01"
        assert ev["prior"]["links"][0]["url"].endswith(meta[0]+"-index.html")
        with sqlite3.connect(root / FILE) as db:
            db.execute("UPDATE companies SET stamp=NULL")
            assert db.execute("SELECT COUNT(*) FROM history").fetchone()[0] == 2


@pytest.mark.parametrize("terms,kind", [({}, "repeat"), ({"plan": "1"}, "quiet"), ({"direct": "I"}, "quiet")])
def test_missing_purchase_cannot_become_a_second_recent_buy(quarter_end, terms, kind):
    root, path, _, _ = quarter_end
    now = NOW + timedelta(days=3)
    earlier = filing(2, 2001, "2026-10-01", **terms)
    collect(quarter_end, [earlier, filing(1, 2001), earlier], now=now)
    update(quarter_end, now.date())
    data = read(root, path, now.date(), symbol=SYMBOL)
    assert data["forms"] == 1
    event = data["people"][0]["personal"]
    assert event["kind"] == kind and event["prior"]["previous"] == int(kind == "repeat")
    assert event["filing"]["qty"] == 25000 and event["pct"] == 100


@pytest.mark.parametrize("problem", ["amendment", "class", "symbol", "conflict", "pause", "mismatched_receipt",
                                     "ambiguous", "invalid_metadata"])
def test_uncertain_bridge_keeps_current_signal_and_history_unverified(quarter_end, problem):
    root, path, _, _ = quarter_end
    now = NOW + timedelta(days=3)
    meta, xml = filing(2, 2001, "2026-10-01", form="4/A" if problem == "amendment" else "4",
                       security="Class A Common Stock" if problem == "class" else "Common Stock")
    if problem == "symbol":
        xml = xml.replace(">TEST<", ">OTHER<")
    if problem == "conflict":
        meta = (filing(1, 2001)[0][0], *meta[1:])
    if problem == "ambiguous":
        meta, xml = filing(2, 2001, "2026-10-01", notes="Joint account")
    if problem == "invalid_metadata":
        meta = (*meta[:2], "4 ", meta[3])
    stats = collect(quarter_end, [filing(1, 2001), (meta, xml)], now=now,
                    paused=meta[0] if problem == "pause" else None)
    assert stats["available"] == 1 and not stats["failed"]
    assert stats["provider_paused"] == int(problem == "pause")
    if problem == "mismatched_receipt":
        receipt = root / CACHE_DIR / (SYMBOL+".json")
        doc = json.loads(receipt.read_text())
        doc["activity"]["history"]["identity"] += "X"
        receipt.write_text(json.dumps(doc))
    else:
        assert stats["history_incomplete"] == 1
    update(quarter_end, now.date())
    data = read(root, path, now.date(), symbol=SYMBOL)
    assert data["forms"] == 1 and data["people"][0]["personal"]["kind"] == "history_review"
    with sqlite3.connect(root / FILE) as db:
        assert db.execute("SELECT * FROM coverage").fetchall() == [("archive", "2026-09-30")]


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
