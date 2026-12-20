"""Reproducible, offline review priorities, without changing downstream data."""
from datetime import date, datetime, timedelta, timezone
import hashlib
import json

import pytest
import requests

from smartmoney import trump_anomaly as anomaly, trump_evidence as evidence, trump_evidence_refresh as job
from smartmoney.db import Store
from smartmoney.registry import active_ciks
from smartmoney.trump_profiles import PROFILES
from smartmoney.trump_sectors import FILE as SECTORS
from smartmoney.watch_metrics import quarters
from smartmoney.watch_store import encode, refresh
from tests.test_db_offline import _save
from tests.test_trump_evidence_offline import _snapshot
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client, page


PERIODS = quarters("2026-06-30")
TARGET = "/api/trump?level=divergences"
LEFT = sorted(active_ciks() & set(PROFILES))[:5]
RIGHT = sorted(active_ciks() - set(PROFILES))[:5]


def write_history(path, body):
    digest = hashlib.sha256(encode(body).encode()).hexdigest()
    path.write_text(encode({"data": body, "sha256": digest}))


def prepared(tmp_path, moves=(20, 0, 0, 0, 0), *, selected_quarters=5):
    path = tmp_path / "market.db"
    ids = {f"AA{i:07}": f"X{i:02}" for i in range(24)}
    with Store(str(path)) as s:
        for i, cik in enumerate(LEFT + RIGHT):
            for j, period in enumerate(PERIODS[:selected_quarters] if cik in LEFT else PERIODS):
                rows = []
                for k, (cusip, ticker) in enumerate(ids.items()):
                    delta = (1 if cik in LEFT else -1) * (moves[j] if k == 0 else 0)
                    shares = 100 + delta
                    rows.append((ticker, cusip, shares * 20, shares, ""))
                _save(s, cik, f"Filer {i}", "Manager", f"{cik}-26-{j:06d}", "13F-HR", period, period, rows)
        for cusip, ticker in ids.items():
            s.apply_resolution(cusip, ticker, None, "test", 1)
    refresh(path, tmp_path)
    now = datetime.now(timezone.utc)
    issuers = {sym: [i+1, "3571" if i else "3671", PERIODS[0], sym] for i, sym in enumerate(ids.values()) if i < 23}
    # Two classes represent a single peer issuer.
    issuers["X22"] = issuers["X21"]
    sector = dict(issuers=issuers, funds=["FUND"], observed=now.isoformat(), period=PERIODS[0])
    (tmp_path / SECTORS).write_text(encode({"data": sector, "sha256": hashlib.sha256(encode(sector).encode()).hexdigest()}))
    return path


def test_five_dates_sector_peers_default_contracts_and_read_only_fallback(tmp_path, monkeypatch):
    path = prepared(tmp_path)
    api = client(tmp_path, monkeypatch)
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: "2026-12-20T12:00:00+00:00")
    def consumers():
        return (path.read_bytes(), (tmp_path / "watch-v1.db").read_bytes(), page(api),
                api.get("/api/watch/v2/panel").json, api.get("/api/events/filings").json,
                api.get("/api/trump").json, api.get(TARGET).json)

    def offline(*a, **kw):
        pytest.fail("No network in scoring")
    monkeypatch.setattr(requests.Session, "request", offline)
    before = consumers()
    assert "anomaly" not in before[-1]["rows"][0]
    url = TARGET + "&sort=anomaly"
    detail = api.get(url + "&q=X00").json
    assert detail["anomaly_method"] == "13f-sector-v1"
    item = detail["rows"][0]["anomaly"]
    assert item["score"] == 100 and item["parts"] == [50, 30, 20]
    assert item["holders"] == [5, 5] and item["median_gap_pp"] == 0
    assert item["periods"] == PERIODS and item["gaps"] == [200, 0, 0, 0]
    assert item["peers"] == 21 and item["scope"] == "D" and detail["scored"] == 23
    assert api.get(url + "&q=X01").json["rows"][0]["anomaly"]["scope"] == "35"
    assert api.get(url + "&q=X23").json["rows"][0]["anomaly"] is None
    assert api.get(url).json["rows"][0]["ticker"] == "X00"
    last = api.get(url + "&direction=asc&page=2").json["rows"]
    assert last[-2]["ticker"] == "X00" and last[-1]["anomaly"] is None
    for route in ("/fr/trump", "/trump"):
        response = api.get(route + "?level=divergences")
        assert 'data-scored="23"' in response.text and 'sort=anomaly' in response.text
        assert 'class="anomaly-history"' in api.get(route + "?level=divergences&q=X00").text
    assert api.get(url + "&sort=rank").status_code == 400
    assert api.get("/api/trump?sort=anomaly").status_code == 400
    params = api.get("/api/openapi.json").json["paths"]["/api/trump"]["get"]["parameters"]
    assert next(p["schema"]["enum"] for p in params if p["name"] == "sort") == ["anomaly", "cross"]
    assert consumers() == before
    history = tmp_path / anomaly.FILE
    doc = json.loads(history.read_text())
    for fault in ("wrong panel", "bad score", "corrupt", "missing"):
        if fault == "wrong panel":
            write_history(history, {**doc["data"], "observed": "2026-01-01"})
        elif fault == "bad score":
            doc["data"]["series"]["X00"][0][0] = 9999
            write_history(history, doc["data"])
        elif fault == "corrupt":
            history.write_text("{}")
        else:
            history.unlink()
        assert api.get(url).json["scored"] == 0
        assert consumers() == before


def test_zero_ties_and_missing_history_or_splits():
    assert anomaly._percentile([0, 0, 0], 0) == 0
    assert anomaly._percentile([1, 2, 2, 4], 2) == 50
    meta = {"periods": PERIODS, "funds": LEFT + RIGHT}
    panel = {c: {q: {"positions": {"cusip": ["X", 100, 1000, 0.1]}} for q in PERIODS} for c in meta["funds"]}
    def calc(facts=None):
        return anomaly.history(panel, meta, {"X": {}}, facts or {})
    assert calc()["series"]["X"] == [[0]*4, 0]
    assert not calc({"X": {"splits": [PERIODS[2]]}})["series"]
    panel[LEFT[0]][PERIODS[2]]["positions"]["cusip"][1] = 200
    assert not calc()["series"]
    assert calc({"X": {"splits": []}})["series"]
    del panel[RIGHT[0]][PERIODS[3]]
    assert calc()["periods"] == PERIODS[:2]
    del panel[RIGHT[0]][PERIODS[1]]
    assert calc() is None


def test_short_selection_uses_one_sector_method_and_no_fictitious_history(tmp_path, monkeypatch):
    # Compare the same response timestamp even when rendering spans several seconds.
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: "2026-12-20T12:00:00+00:00")
    def offline(*a, **kw):
        pytest.fail("No network for a short cohort")
    monkeypatch.setattr(requests.Session, "request", offline)
    path = prepared(tmp_path, selected_quarters=2)
    api = client(tmp_path, monkeypatch)
    url = TARGET + "&sort=anomaly"

    def consumers():
        return (path.read_bytes(), (tmp_path / "watch-v1.db").read_bytes(),
                api.get("/api/watch/v2/panel").json, page(api), api.get("/api/events/filings").json,
                api.get("/api/trump").json, api.get(TARGET).json)

    baseline = consumers()
    assert "anomaly_method" not in baseline[-1] and "anomaly" not in baseline[-1]["rows"][0]
    doc = api.get(url).json
    assert doc["anomaly_method"] == "13f-sector-pair-v1" and doc["scored"] == 23
    rows = doc["rows"] + api.get(url + "&page=2").json["rows"]
    assert rows[-1]["anomaly"] is None
    for row in rows[:-1]:
        a = row["anomaly"]
        assert a["periods"] == PERIODS[:2] and a["gaps"] == [row["gap_pp"]]
        assert a["median_gap_pp"] is None and a["peers"] >= 20
        assert a["selected"] == a["others"] == 5 and len(a["parts"]) == 2
    assert rows[0]["ticker"] == "X00" and rows[0]["anomaly"]["parts"] == [60, 40]
    assert api.get(url + "&q=X00").json["rows"][0] == rows[0]
    for path_prefix, label in (("/fr", "provisoire"), ("", "Provisional")):
        route = path_prefix + "/trump?level=divergences&sort=anomaly"
        listing = api.get(route).text
        detail = api.get(route + "&q=X00").text
        assert label in listing and label in detail
        assert "data-method=\"13f-sector-pair-v1\"" in listing
        assert "60 points" in detail and "40 points" in detail and "50 points" not in detail
        assert 'class="anomaly-history"' not in detail
    assert consumers() == baseline
    # Even a resealed snapshot must agree with the public pair and membership.
    history = tmp_path / anomaly.FILE
    original = history.read_text()
    for fault in ("wrong gap", "extra date", "lost manager", "extra gap"):
        doc = json.loads(original)
        body = doc["data"]
        if fault == "wrong gap":
            body["series"]["X00"][0][0] -= 1
        elif fault == "extra date":
            body["periods"].append(PERIODS[2])
        elif fault == "lost manager":
            body["selected"].pop()
        else:
            body["series"]["X00"][0].append(0)
        write_history(history, body)
        invalid = api.get(url).json
        assert invalid["scored"] == 0 and invalid["anomaly_method"] is None
    assert consumers() == baseline


def test_short_cohort_split_window_and_automatic_transition():
    meta = {"periods": PERIODS, "funds": LEFT + RIGHT}
    panel = {c: {q: {"positions": {"cusip": ["X", 100, 1000, 0.1]}} for q in PERIODS} for c in meta["funds"]}
    prior = panel[LEFT[0]].pop(PERIODS[2])

    def calc(splits):
        return anomaly.history(panel, meta, {"X": {}}, {"X": {"splits": splits}})

    assert calc([PERIODS[1]])["series"]["X"] == [[0], 0]
    assert not calc([PERIODS[0]])["series"]
    panel[LEFT[0]][PERIODS[2]] = prior
    assert calc([])["periods"] == PERIODS and not calc([PERIODS[1]])["series"]
    for c in LEFT:
        panel[c][PERIODS[-1]]["positions"].clear()
        panel[c][PERIODS[-2]]["positions"].clear()
    assert not calc([])["series"]  # never mix a pair into a five-quarter ranking


def test_outlier_in_either_direction_and_missing_industry_peers(tmp_path, monkeypatch):
    prepared(tmp_path, (-10, 10, 0, -10, 0))
    api = client(tmp_path, monkeypatch)
    url = TARGET + "&sort=anomaly&q=X00"
    out = api.get(url).json["rows"][0]["anomaly"]
    assert out["gaps"] == [-200, 200, 200, -200] and out["median_gap_pp"] == 200
    assert out["score"] == 100
    history = tmp_path / anomaly.FILE
    doc = json.loads(history.read_text())
    for symbol in ("X01", "X02"):
        del doc["data"]["series"][symbol]
    write_history(history, doc["data"])
    assert api.get(url).json["rows"][0]["anomaly"] is None


def test_score_failure_does_not_invalidate_panel(tmp_path, monkeypatch):
    path = seed(tmp_path)
    def failed(*args):
        raise ValueError("optional")
    monkeypatch.setattr(anomaly, "history", failed)
    assert refresh(path, tmp_path)["symbols"] == 2
    api = client(tmp_path, monkeypatch)
    assert page(api) and api.get(TARGET).status_code == 200
    monkeypatch.setattr(anomaly, "history", lambda *args: {})
    monkeypatch.setattr(anomaly, "publish", failed)
    assert refresh(path, tmp_path)["loaded"] == 0
    assert page(api) and api.get(TARGET + "&sort=anomaly").json["scored"] == 0


@pytest.mark.parametrize("ledger", [True, False])
def test_sequence_watches_actual_order_coverage_and_prior_intensity(ledger):
    day = date(2026, 6, 30)
    def dated(n):
        return (day + timedelta(days=n)).isoformat()
    end = dated(7)
    days = {dated(0): 2, dated(1): 1, dated(7): 2, dated(-181): 4, dated(-182): 9}
    events = [{"date": d, "amount_usd": "-0.01" if d == dated(1) else "1.25"}
              for d, n in days.items() for _ in range(n)]
    awards = {"through": end, "events": events}
    if ledger:
        awards.update(ledger={"days": days}, events=[])
    buys = {"through": end, "events": [{"date": dated(i)} for i in (0, 0, 1, -92)], "review": []}
    def run(today=end):
        return anomaly.sequence(dict(contracts=awards, purchases=buys), PERIODS[:2], today, evidence.SINCE, 7)
    assert run() == {"purchase": dated(0), "until": dated(7), "count": 3, "prior_median": 0, "lower": 25,
                     "weeks": 26, "tested": 1, "through": end, "amount_usd": None if ledger else "2.49",
                     "prior_median_usd": None if ledger else "0"}
    assert run(dated(15)) is None
    buys["through"] = dated(6)
    assert run() is None
    buys["through"] = end
    buys["review"] = [{}]
    assert run() is None
    buys["review"] = []
    awards["exhibit"] = {"entities": [{"since": dated(-180)}]}
    assert run() is None


@pytest.mark.parametrize("provider,code", [("SEC", 403), ("USAspending", 429), ("USAspending", 503)])
def test_provider_stop_identified_without_response_details(tmp_path, monkeypatch, capsys, provider, code):
    path = seed(tmp_path)
    refresh(path, tmp_path)
    now = datetime.now(timezone.utc)
    calls = []
    def raw(session, limiter, url, **kwargs):
        if url.endswith("/files/company_tickers.json"):
            return b'{"0":{"ticker":"AAPL","title":"Apple Inc","cik_str":320193}}'
        if provider == "USAspending" and url.endswith(".json"):
            return b'{"cik":320193,"name":"Apple Inc"}'
        calls.append(url)
        reply = requests.Response()
        reply.status_code = code
        raise requests.HTTPError("sensitive-text", response=reply)
    monkeypatch.setattr(job, "_raw", raw)
    monkeypatch.setitem(job.trump_contracts.REVIEWED_ROOTS, "0000320193", ("QK5Z0ZKGXG77",))
    source = _snapshot(path, now.date().isoformat())
    source["issuers"]["AAPL"]["contracts"] = None
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(source)))
    report = job.collect(tmp_path, path, "test", 1, ("contracts",))
    output = capsys.readouterr().out
    assert report["provider_paused"] == 1 and len(calls) == 1
    assert f"{provider} (HTTP {code})" in output and "sensitive-text" not in output


def test_provider_stop_on_first_request_is_not_a_budget_expiry(tmp_path, monkeypatch):
    import sys
    monkeypatch.setattr(sys, "argv", ["refresh", "--slices", "12", "--source", "contracts"])
    monkeypatch.setenv("SMARTMONEY_DB", str(tmp_path / "market.db"))
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SEC_UA", "Offline user@offline.test")
    monkeypatch.setenv("SMARTMONEY_EDGAR_RATE_PER_SEC", "1")

    def denied(*args):
        raise job.ProviderPause("SEC", 429)
    monkeypatch.setattr(job, "collect", denied)
    monkeypatch.setattr(job.time, "sleep", lambda *_: pytest.fail("No retry on refusal"))
    with pytest.raises(SystemExit, match=r"SEC \(HTTP 429\)"):
        job.main()


@pytest.mark.parametrize("selected_quarters", [2, 5])
def test_public_gate_checks_real_html_and_api_against_the_same_panel(tmp_path, monkeypatch, selected_quarters):
    from pathlib import Path
    import subprocess
    from tests.test_trump_context_offline import install
    db = prepared(tmp_path, selected_quarters=selected_quarters)
    install(tmp_path, db)
    api = client(tmp_path, monkeypatch)
    smoke = (Path(__file__).resolve().parents[1] / "deploy/smoke-public.sh").read_text()
    script = (smoke[smoke.index("json_check() {"):smoke.index("contains_none() {")]
              + 'tmpdir=$1; fetch(){ [[ -s "$2" ]]; }; ok(){ :; }; bad(){ exit 19; }\n'
              + smoke[smoke.index('if fetch "/api/trump?level=divergences&sort=anomaly"'):
                      smoke.index('for level in issuers people; do')])

    def check():
        return subprocess.run(["bash", "-c", script, "test", str(tmp_path)], capture_output=True).returncode

    (tmp_path / "watch-panel.json").write_bytes(api.get("/api/watch/v2/panel").data)
    (tmp_path / "trump.json").write_bytes(api.get("/api/trump").data)
    payload = tmp_path / "anomaly.json"
    payload.write_bytes(api.get(TARGET + "&sort=anomaly").data)
    cross = tmp_path / "cross.json"
    cross.write_bytes(api.get(TARGET + "&sort=cross").data)
    html = tmp_path / "anomaly.html"
    html.write_bytes(api.get("/fr/trump?level=divergences&sort=anomaly").data)
    assert check() == 0
    original_cross = cross.read_bytes()
    broken = json.loads(original_cross)
    broken["rows"][0]["cross"]["history"]["later_usd"] = "0.01"
    cross.write_text(encode(broken))
    assert check() == 19
    broken = json.loads(original_cross)
    broken["rows"][0]["cross"]["min"] += 1
    cross.write_text(encode(broken))
    assert check() == 19
    cross.write_text(encode({**json.loads(original_cross), "cross_coverage": {"available": 40, "exact": 0}}))
    assert check() == 19
    cross.write_bytes(original_cross)
    original = html.read_text()
    html.write_text(original.replace('data-scored="23"', 'data-scored="22"'))
    assert check() == 19
    html.write_text(original)
    valid = json.loads(payload.read_bytes())
    payload.write_text(encode({**valid, "total": 23}))
    assert check() == 19
    payload.write_text(encode({**valid, "rows": valid["rows"][:1]}))
    assert check() == 19
    payload.write_text(encode({**valid, "scored": 0}))
    assert check() == 19
    bad_method = "13f-sector-v1" if selected_quarters == 2 else "13f-sector-pair-v1"
    payload.write_text(encode({**valid, "anomaly_method": bad_method}))
    assert check() == 19
    valid["rows"][0]["anomaly"]["median_gap_pp"] = 0 if selected_quarters == 2 else None
    payload.write_text(encode(valid))
    assert check() == 19
    payload.unlink()
    assert check() == 19
    (tmp_path / SECTORS).unlink()
    (tmp_path / "trump.json").write_bytes(api.get("/api/trump").data)
    cross.write_bytes(api.get(TARGET + "&sort=cross").data)
    payload.write_bytes(api.get(TARGET + "&sort=anomaly").data)
    html.write_bytes(api.get("/fr/trump?level=divergences&sort=anomaly").data)
    assert check() == 0 and json.loads(payload.read_bytes())["scored"] == 0
