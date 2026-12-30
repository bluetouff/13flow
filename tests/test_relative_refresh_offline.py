"""Automatic refresh, point-in-time checks and separation from existing signals."""
from datetime import timedelta
import json

from smartmoney.db import Store
from smartmoney.form4_insights import CACHE_DIR, Holding, read_evidence
from smartmoney.form4_refresh import refresh, SEC_TICKERS
from smartmoney.form4_transactions import reviewed_purchases
from smartmoney.forms4 import Form4Client
from smartmoney.relative_conviction import automatic_note
from smartmoney.relative_forms import Filings
from smartmoney.relative_profiles import periods, prepare, read_profiles
from tests.test_db_offline import _save
from tests.test_form4_refresh_offline import filing, _submissions, CIK, SYMBOL, CUSIP, TODAY, NOW


def window(*documents):
    relative = Filings(TODAY)
    reviewed_purchases(documents, cik=CIK, symbol=SYMBOL, security_class="common", as_of=TODAY,
                       relative=relative)
    return json.loads(json.dumps(relative.result()))


def test_receipts_deduplicate_and_isolate_amendments_and_mixed_currencies():
    a = filing(1, 2001)
    assert len(window(a, a)["forms"]) == 1
    assert len(window(a, filing(2, 2002))["forms"]) == 2
    assert window(a, filing(2, 2001))["status"] == "review"
    assert window(a, filing(2, 2002, direct="I"))["status"] == "review"
    assert window(filing(1, 2001, notes="Payment in CAD"))["status"] == "review"
    assert window(filing(1, 2001, security="Preferred stock"))["status"] == "review"
    assert window(filing(1, 2001, plan="1"))["forms"][0][-1] is True
    amendment, xml = filing(2, 2002, form="4/A")
    assert window(a, (amendment, xml))["status"] == "review"
    corrected = xml.replace("<transactionCode>P", "<transactionCode>A")
    assert window(a, (amendment, corrected))["status"] == "available"
    assert window(a, (amendment, corrected.replace("2002", "2001")))["status"] == "review"


def test_sales_can_cancel_a_signal_and_old_trades_are_never_recent():
    buy = filing(1, 2001)
    meta, xml = filing(2, 2002, shares=30000)
    sell = (meta, xml.replace("<transactionCode>P", "<transactionCode>S").replace(
        "<transactionAcquiredDisposedCode><value>A", "<transactionAcquiredDisposedCode><value>D"))
    assert window(buy, sell)["status"] == "no_signal"
    meta, xml = filing(3, 2003, day=(TODAY-timedelta(days=91)).isoformat())
    assert window(((meta[0], TODAY.isoformat(), *meta[2:]), xml))["status"] == "review"


def test_automatic_slice_rechecks_without_touching_shared_cache(tmp_path):
    directory = tmp_path / CACHE_DIR
    directory.mkdir()
    client = Form4Client(user_agent="Test contact@example.org", cache_dir=tmp_path / "own")
    shared = Form4Client(user_agent="Test contact@example.org")
    entries = [filing(1, 2001, day=(TODAY-timedelta(days=90)).isoformat())]
    calls = []

    def sec(url, *, limit, raw=False):
        calls.append(url)
        if url == SEC_TICKERS:
            return {"0": {"ticker": SYMBOL, "cik_str": int(CIK)}}
        if not raw:
            return _submissions(SYMBOL, CIK, entries)
        return next(xml for meta, xml in entries if meta[0].replace("-", "") in url)

    def visit(now):
        return refresh(directory, {SYMBOL: {(CUSIP, SYMBOL, "")}}, now=now,
                       sec=sec, shared=shared, own=client, limit=1, relative=True)

    visit(NOW)
    evidence = read_evidence(tmp_path, SYMBOL, TODAY)
    assert evidence["relative"]["status"] == "available"
    assert not evidence["reports"]
    calls.clear()
    visit(NOW+timedelta(minutes=30))
    assert not calls
    visit(NOW+timedelta(days=2))
    assert read_evidence(tmp_path, SYMBOL, TODAY+timedelta(days=2))["relative"]["status"] == "no_signal"


def test_rolling_profiles_are_cached_and_market_revisions_invalidate(tmp_path):
    path = tmp_path / "market.db"
    ids = {str(n).zfill(10) for n in range(1, 9)}
    with Store(str(path)) as db:
        for i, d in enumerate(periods("2026-09-30")):
            for c in ids:
                rows = [("Example", str(100000000+j), 10*(100+i*(1 if j<10 else -1)),
                         100+i*(1 if j<10 else -1), "") for j in range(20)]
                _save(db, c, "Fund "+c, "Manager", f"{c}-26-{i:06d}", "13F-HR",
                      (TODAY-timedelta(days=8-i)).isoformat(), d, rows)
    with Store(str(path), read_only=True) as db:
        result = prepare(tmp_path, path, db.conn, ids, TODAY)
        assert len(result["managers"]) == len(ids)
        stamp = (tmp_path / "relative-90/profiles.json").stat().st_mtime_ns
        assert prepare(tmp_path, path, db.conn, ids, TODAY) == result
        assert (tmp_path / "relative-90/profiles.json").stat().st_mtime_ns == stamp
        assert read_profiles(tmp_path, str(path), TODAY) == result
    path.touch()
    assert read_profiles(tmp_path, path, TODAY) is None


def test_partial_local_history_never_replaces_archive_or_resurrects_amendments(tmp_path):
    path = tmp_path / "market.db"
    ids = {str(n).zfill(10) for n in range(1, 9)}
    dates = periods("2026-09-30")
    history = tmp_path / "relative-90/history"
    history.mkdir(parents=True)
    with Store(str(path)) as db:
        for i, d in enumerate(dates):
            filed = (TODAY-timedelta(days=8-i)).isoformat()
            positions = {str(100000000+j): [n, 10*n] for j in range(20)
                         for n in [100+i*(1 if j < 10 else -1)]}
            books = {}
            for c in sorted(ids):
                acc = f"{c}-26-{i:06d}"
                books[c] = [acc, filed, 20000, 1000, positions]
                if i < 4 and c != "0000000001":
                    continue
                rows = [("Example", code, val, qty, "") for code, (qty, val) in positions.items()]
                _save(db, c, "Fund "+c, "Manager", acc, "13F-HR", filed, d, rows)
            if i < 4:
                (history / (d+".json")).write_text(json.dumps(dict(period=d, as_of=filed, books=books)))
    archived = {p: p.read_bytes() for p in history.iterdir()}
    with Store(str(path), read_only=True) as db:
        initial = prepare(tmp_path, path, db.conn, ids, TODAY)
        assert set(initial["managers"]) == ids and set(initial["sizes"].values()) == {8}
    with Store(str(path)) as db:
        _save(db, "0000000001", "Fund 0000000001", "Manager", "0000000001-26-000120",
              "13F-HR/A", TODAY.isoformat(), dates[2], rows, "RESTATEMENT", 1)
    with Store(str(path), read_only=True) as db:
        changed = prepare(tmp_path, path, db.conn, ids, TODAY)
        assert changed["sizes"][dates[2]] == 7
        assert set(changed["managers"]) == ids - {"0000000001"}
        assert all(p.read_bytes() == v for p, v in archived.items())


def test_exact_pair_required_and_current_period_not_used_for_history():
    ev = dict(status="available", symbol=SYMBOL, cusip=CUSIP, as_of=TODAY.isoformat(), cik=CIK,
              relative=window(filing(1, 2001)))
    data = {"latest_13f_quarter": "2026-09-30", "ticker": SYMBOL, "movements": [],
            "holders": [{"cusip": CUSIP, "issuer": "Test"}], "_form4_basis": []}
    profiles = {"quarters": ["2026-06-30", "2026-09-30"], "managers": {}}
    for i in range(3):
        c = str(i+1).zfill(10)
        before = Holding(0, "2026-08-03", c+"-26-000001")
        after = Holding(10, "2026-11-02", c+"-26-000002")
        m = dict(cik=c, label="Manager", move="NEW", previous_quarter="2026-06-30",
                 current_quarter="2026-09-30", prev_value_usd=0, curr_value_usd=100)
        data["movements"].append(m)
        data["_form4_basis"].append((m, before, after, CUSIP))
        profiles["managers"][c] = [[h.accession, h.filed, 1000, 1000] for h in (before, after)] + [
            .10, .05, 4, 30, 30]
    assert automatic_note(data, ev, profiles, TODAY)["up"] == 3
    assert automatic_note(data, ev, profiles, TODAY+timedelta(days=6)) is None
    assert automatic_note(data, dict(ev, cusip="222222222"), profiles, TODAY) is None
    assert automatic_note(data, dict(ev, as_of="2026-10-31"), profiles, TODAY) is None
    profiles["managers"][c][1][0] = c+"-26-000003"
    assert automatic_note(data, ev, profiles, TODAY) is None
