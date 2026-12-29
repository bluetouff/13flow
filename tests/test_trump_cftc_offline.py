"""Financial futures are historical context only. No tests contact a data provider."""
from datetime import date, datetime, timedelta, timezone
import json

import pytest

from smartmoney import trump_cftc as c, trump_cftc_import as job, trump_context, trump_evidence as evidence
from smartmoney.confluence_checkpoint import atomic_json
from smartmoney.watch_store import refresh
from tests.test_trump_evidence_offline import _snapshot
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client

NOW = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)


def observation(day, value=10):
    return {"date": day, "openInterest": 1000, "leveragedFunds": {"long": 30, "short": value, "spread": 5},
            "assetManagers": {"long": value, "short": 10, "spread": 20}}


def record(d, published, value=10):
    return {"point": observation(d, value), "known": published + "T20:30:01.123Z", "origin": "cftc"}


def watch(now):
    today = now.astimezone(c.NY).date()
    stamp = job._stamp(now - timedelta(hours=1))
    return {"schema": job.WATCH_SCHEMA, "error": None, "attemptedAt": stamp, "fetchedAt": stamp,
            "nextAttemptAt": job._stamp(now + timedelta(hours=5)),
            "data": [{"id": key, "history": [observation((today - timedelta(days=5)).isoformat()),
                                             observation((today - timedelta(days=3)).isoformat(), 70)]}
                     for key in c.MARKETS]}


def test_pretrade_ny_date_revisions_holidays_and_signal_direction():
    history = [record("2026-10-27", "2026-10-30"), record("2026-11-03", "2026-11-06", 40),
               record("2026-11-10", "2026-11-16", 50), record("2026-11-10", "2026-11-18", 1)]

    def prior(d):
        return c.reading(history, date.fromisoformat(d), before=d)

    assert prior("2026-10-30") is None
    r = prior("2026-11-16")
    assert r["opposed"] and r["date"] == "2026-11-03"
    assert r["groups"][1]["net"] == -10 and r["groups"][1]["change"] == -30
    assert prior("2026-11-18")["groups"][1]["net"] == -20
    assert prior("2026-11-19")["groups"][1]["net"] == 29
    assert prior("2026-12-01") is None
    history[-1]["known"] = "2026-11-19T02:00:00.000Z"
    assert prior("2026-11-19")["known"] == "2026-11-18"
    assert c.reading(history, date(2026, 11, 22)) is None


def test_three_year_extremes_weight_weeks_once_use_open_interest_and_reject_ties():
    start = date(2023, 12, 18)
    history = []
    for n in range(157):
        monday = start + timedelta(weeks=n)
        history.append(record(monday.isoformat(), (monday + timedelta(days=2)).isoformat(), 200))
        if n < 156:
            history.append(record((monday + timedelta(days=2)).isoformat(), (monday + timedelta(days=4)).isoformat(), 50))
    assert c._tail(history, "leveragedFunds") == -1
    assert c._tail(history, "assetManagers") == 1
    assert c._tail(history[2:], "leveragedFunds") is None
    history[-1]["point"]["openInterest"] = 10000
    assert c._tail(history, "leveragedFunds") == 1
    history[-1]["point"] = observation(monday.isoformat(), 50)
    assert c._tail(history, "assetManagers") == 0


def official():
    stamp = "2026-12-18T20:30:09.962Z"
    return [{"cftc_contract_market_code": code, "report_date_as_yyyy_mm_dd": "2026-12-16T00:00:00.000",
             "open_interest_all": "1000", ":created_at": stamp, ":updated_at": stamp,
             **{g + "_positions_" + side: "40" for g in ("asset_mgr", "lev_money")
                for side in ("long", "short", "spread")}} for code in c.MARKETS.values()]


def test_archive_refuses_partial_future_invalid_and_non_tff_markets():
    rows = official()
    c.validate(c.seal(job.archive(rows, NOW)), NOW)
    for invalid in [rows[:-1], rows + rows, rows * 351]:
        with pytest.raises(ValueError):
            job.archive(invalid, NOW)
    for field, value in [("cftc_contract_market_code", "133741"), ("open_interest_all", "159"),
                         ("asset_mgr_positions_long", "1.5"), (":updated_at", "2026-12-22T00:00:00.000Z"),
                         (":created_at", "2026-12-14T20:30:10.000Z")]:
        with pytest.raises((ValueError, KeyError)):
            job.archive([{**rows[0], field: value}, *rows[1:]], NOW)


def test_local_copy_deduplicates_and_preserves_known_dates_on_revision(tmp_path, monkeypatch):
    target = tmp_path / c.FILE
    target.parent.mkdir()
    source = tmp_path / "input.json"
    initial = watch(NOW)
    atomic_json(source, initial)
    assert job.refresh(tmp_path, source, NOW) == "updated"
    old = target.stat().st_mtime_ns
    assert job.refresh(tmp_path, source, NOW) == "unchanged" and target.stat().st_mtime_ns == old
    monkeypatch.setattr(job, "_bootstrap", lambda *a: pytest.fail("No network on replay"))
    with pytest.raises(ValueError):
        job.refresh(tmp_path, None, NOW)
    newer = watch(NOW + timedelta(hours=2))
    newer["data"][0]["history"][1]["assetManagers"]["long"] += 5
    atomic_json(source, newer)
    assert job.refresh(tmp_path, source, NOW + timedelta(hours=2)) == "updated"
    saved = c.validate(json.loads(target.read_text()), NOW + timedelta(hours=2))
    hist = saved["history"]["sp500"]
    assert len(hist) == 3 and c.series(hist, "2026-12-21") == []
    assert c.series(hist, "2026-12-22")[-1]["point"]["assetManagers"]["long"] == 75
    original = target.read_bytes()
    for bad in (initial, {**newer, "error": "rate_limited"}, {**newer, "schema": "other"}):
        atomic_json(source, bad)
        with pytest.raises(ValueError):
            job.refresh(tmp_path, source, NOW + timedelta(hours=3))
        assert target.read_bytes() == original
    link = tmp_path / "alias"
    link.symlink_to(source)
    with pytest.raises(ValueError):
        job.refresh(tmp_path, link, NOW)


def test_watch_twice_weekly_window_and_per_market_limit(tmp_path):
    source = tmp_path / "input.json"
    target = tmp_path / c.FILE
    target.parent.mkdir()
    days = [NOW.date() - timedelta(days=n) for n in range(400, 1, -1)]
    reports = [d for d in days if d.weekday() in (0, 2)]
    assert len(reports) == 114
    # Keep the same dates across markets, including for the overflow case.
    extras = [d for d in days if d not in reports][:15]
    for step, count in enumerate((64, 65, 114, 128, 129)):
        now = NOW + timedelta(hours=step)
        raw = watch(now)
        dates = sorted(reports[-count:] + extras[:max(0, count - len(reports))])
        points = [observation(d.isoformat()) for d in dates]
        for market in raw["data"]:
            market["history"] = points
        atomic_json(source, raw)
        if count == 129:
            original = target.read_bytes()
            with pytest.raises(ValueError):
                job.refresh(tmp_path, source, now)
            assert target.read_bytes() == original
            continue
        assert job.refresh(tmp_path, source, now) == "updated"
        saved = c.validate(json.loads(target.read_text()), now)
        for history in saved["history"].values():
            assert len(history) == count
            assert [r["point"] for r in c.series(history)] == points
        assert job.refresh(tmp_path, source, now) == "unchanged"


@pytest.mark.parametrize("reason", ["missing", "duplicate", "reordered", "old", "future",
                                    "rate_limited", "overlap", "boolean", "injection"])
def test_watch_rejects_malformed_and_stale_sources(reason):
    raw = watch(NOW)
    data = raw["data"]
    history = data[0]["history"]
    if reason == "missing":
        data.pop()
    elif reason == "duplicate":
        data.append(data[0])
    elif reason == "reordered":
        history.reverse()
    elif reason == "old":
        raw = watch(NOW - timedelta(hours=37))
    elif reason == "future":
        raw = watch(NOW + timedelta(hours=2))
    elif reason == "rate_limited":
        raw["error"] = reason
    elif reason == "overlap":
        history[0]["leveragedFunds"]["long"] = 980
    elif reason == "boolean":
        history[0]["leveragedFunds"]["short"] = False
    else:
        history[0]["title"] = "<img onerror=alert(1)>"
    with pytest.raises(ValueError):
        job.merge(None, raw, NOW)


def install(tmp_path):
    now = datetime.now(timezone.utc)
    snapshot = job.merge(None, watch(now), now)
    older = [record("2025-01-07", "2025-01-10"), record("2025-01-14", "2025-01-17", 60),
             record("2026-05-05", "2026-05-08"), record("2026-05-12", "2026-05-15", 60),
             record("2026-05-26", "2026-05-29"), record("2026-06-02", "2026-06-05", 60)]
    snapshot["history"]["sp500"] = older + snapshot["history"]["sp500"]
    target = tmp_path / c.FILE
    target.parent.mkdir()
    atomic_json(target, c.seal(snapshot))
    return target


def test_context_does_not_change_api_scores_order_or_priorities(tmp_path, monkeypatch):
    db = seed(tmp_path)
    refresh(db, tmp_path)
    api = client(tmp_path, monkeypatch)
    atomic_json(tmp_path / evidence.FILE, c.seal(_snapshot(db, datetime.now(timezone.utc).date().isoformat())))
    urls = ["/api/trump?level=divergences" + suffix for suffix in ("", "&sort=cross", "&sort=anomaly")]
    before = [api.get(url).data for url in urls]
    route = "/fr/trump?level=divergences&nearby=1"

    def ranking():
        return [s.split(">", 1)[0] for s in api.get(route).text.split('<article class="nearby-case"')[1:]]

    ranks = ranking()
    assert ranks and 'data-panel="unavailable"' in api.get("/trump?level=markets").text
    target = install(tmp_path)
    for prefix in ("", "/fr"):
        response = api.get(prefix + "/trump?level=markets")
        assert response.status_code == 200 and response.text.count('class="market-row"') == 8
        assert 'id="market-detection-title"' in response.text and 'data-panel="ready"' in response.text
        assert "attemptedAt" not in response.text and "l0g-watch/" not in response.text
    for bad in ["/api/trump?level=markets", "/fr/trump?level=markets&q=ABC", "/trump?level=markets&level=markets"]:
        assert api.get(bad).status_code == 400
    assert "17/01/2025" in api.get(route).text
    detail = api.get(route + "&q=AAPL&purchase_day=2025-01-21").text
    assert "17/01/2025" in detail and "50 contrats" in detail
    assert [api.get(url).data for url in urls] == before and ranking() == ranks
    target.write_text('{"data":"<img src=secret>"}')
    assert "Relevé antérieur indisponible" in api.get(route).text
    assert "src=secret" not in api.get("/trump?level=markets").text
    assert [api.get(url).data for url in urls] == before and ranking() == ranks


def test_detector_only_links_verified_quarterly_purchases_and_independent_market_changes(tmp_path, monkeypatch):
    db = seed(tmp_path)
    today = datetime.now(timezone.utc).date().isoformat()
    source = _snapshot(db, today)
    issuer = source["issuers"]["AAPL"]
    issuer["contracts"] = None
    events = issuer["purchases"]["events"]
    events[0].update(date="2026-05-18", filed="2026-05-19")
    events.append(dict(events[0], line=2))
    issuer["purchases"]["events"] = sorted(events, key=lambda e: e["date"])
    atomic_json(tmp_path / evidence.FILE, c.seal(source))
    install(tmp_path)
    item = {"issuer_cik": issuer["cik"], "selection": {"net": 1}, "benchmark": {"net": -2}}
    prepared = ({}, [(0, "AAPL", 0, item)], [])
    context = {"periods": source["periods"], "input_sha256": source["input_sha256"], "as_of": today,
               "issuers": {issuer["cik"]: {"plans": {events[0]["accession"]: [events[0]["filed"], False]},
                                           "revenue": None}}}

    def detect():
        atomic_json(tmp_path / trump_context.FILE, c.seal(context))
        return c.view(tmp_path, lambda _, build, **kw: build(), prepared=prepared, panel=source)["detection"]

    result = detect()
    assert result["checked"] == result["matches"] == result["candidates"] == 1
    assert result["rows"][0]["market"]["groups"][1]["change"] == -50
    item["selection"]["net"] = -1
    assert detect()["matches"] == 0
    item["selection"]["net"] = 1
    item["issuer_cik"] = "0000000002"
    assert detect()["checked"] == 0
    item["issuer_cik"] = issuer["cik"]
    flags = context["issuers"][issuer["cik"]]["plans"]
    flags[events[0]["accession"]][1] = True
    assert detect()["checked"] == 0
    flags.clear()
    assert detect()["checked"] == 0


def test_real_score_and_13f_form4_divergence_are_independent(tmp_path, monkeypatch):
    from tests.test_trump_anomaly_offline import prepared, TARGET
    from tests.test_trump_context_offline import install as context_fixture, refs, CIK

    db = prepared(tmp_path, selected_quarters=2)
    src = context_fixture(tmp_path, db)
    src["issuers"]["X00"]["purchases"]["events"][0].update(price_verified=True, unit_price_usd="10")
    atomic_json(tmp_path / evidence.FILE, c.seal(src))
    atomic_json(tmp_path / trump_context.FILE, c.seal({
        **src, "as_of": datetime.now(timezone.utc).date().isoformat(), "issuers": {CIK: refs()}}))
    api = client(tmp_path, monkeypatch)
    cross = TARGET + "&sort=cross"
    scores = api.get(cross).json
    assert scores["rows"][0]["cross"]["score"] is not None
    target = install(tmp_path)
    for lang in ("/fr", ""):
        body = api.get(lang + "/trump?level=markets").text
        assert 'class="market-match"' in body and "X00" in body
        assert "0000000002-26-000001-index.htm" in body
    assert api.get(cross).json == scores
    target.write_text("invalid")
    assert api.get(cross).json == scores


def test_bootstrap_refuses_redirect_and_truncation_without_retry(tmp_path, monkeypatch):
    import requests

    (tmp_path / c.FILE).parent.mkdir()
    calls = []

    class Response:
        status_code = 302
        headers = {"Content-Type": "application/json"}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def iter_content(self, size):
            yield b" " * 1_048_577

    def request(url, **kwargs):
        assert url == "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
        assert not kwargs["allow_redirects"] and kwargs["stream"]
        calls.append(url)
        return Response()

    monkeypatch.setattr(requests, "get", request)
    for code in (302, 429, 503, 200):
        Response.status_code = code
        with pytest.raises(ValueError):
            job.refresh(tmp_path, None, NOW)
        assert not (tmp_path / c.FILE).exists()
    assert len(calls) == 4
