"""Portfolio weight changes never rewrite public Watch data or request a filing."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import sqlite3

import pytest

from smartmoney import exposure_prices, watch_reference
from smartmoney.db import Store
from smartmoney.exposure import summarize
from smartmoney.watch_store import refresh
from tests.test_db_offline import AAPL, MSFT, _save
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client, page


def test_eight_entries_and_a_reduction():
    lines = [[.08, .02, 800, 200, "a"]] + [[0, .001, 0, 10, "b"]] * 8
    totals = summarize(lines, 7, ("2026-06-30", 10))
    assert totals["filers"] == 9
    assert totals["previous_mean_pct"] == pytest.approx(8 / 9)
    assert totals["current_mean_pct"] == pytest.approx(2.8 / 9)
    assert totals["mean_change_bp"] == pytest.approx(-520 / 9)
    assert totals["median_change_bp"] == 10
    assert totals["divergent"] and totals["share_change"] == -520
    assert totals["constant_price_usd"] == -5200
    assert summarize([], 0) is None
    assert summarize([[.02, .08, 200, 200, "a"]], 0)["divergent"] is False
    assert summarize([[.02, .08, 200, 200, "a"]], 0)["constant_price_usd"] is None
    assert summarize([[.02, .08, 200, 800, "a"]] + [[.001, 0, 10, 0, "b"]] * 8, -7)["divergent"]
    assert not summarize([[.02, .02, 200, 210, "a"]], 1)["divergent"]


def test_weight_contract_and_isolation(tmp_path, monkeypatch):
    path = seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: pytest.fail("unexpected request"))
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: "2026-10-10T00:00:00+00:00")
    uri = "/api/exposure?ticker=aapl"
    assert api.get(uri).status_code == 503
    for q in ("", "ticker=X&ticker=Y", "ticker=ZZ&x=3", "ticker=%3Cimg%3E", "ticker=../a"):
        assert api.get("/api/exposure?" + q).status_code == 400
    assert api.post(uri).status_code == 405
    assert refresh(path, tmp_path)["loaded"] > 0
    def existing():
        return (page(api), api.get("/api/watch/v1/panel").json["pages"],
                api.get("/api/stocks/AAPL").json, api.get("/api/events/filings").json,
                api.get("/api/watch/v1/confluence").status_code)
    before = existing()
    fingerprint = hashlib.sha256(path.read_bytes()).digest()
    assert api.get("/api/exposure?ticker=BAD").status_code == 404
    e = api.get(uri).json
    assert e["periods"] == ["2026-06-30", "2026-03-31"]
    assert e["filers"] == 2 and e["adding"] == e["reducing"] == 1
    assert not e["divergent"] and e["net"] == 0
    assert e["previous_shares"] == e["current_shares"] == 200 and e["share_change"] == 0
    assert e["previous_mean_pct"] == pytest.approx(100 / 3)
    assert e["current_mean_pct"] == pytest.approx(50 * (11 / 31 + 9 / 29))
    assert e["price_date"] is e["constant_price_usd"] is None
    assert e["filings"][0]["change_bp"] < 0 and e["filings"][1]["change_bp"] > 0
    assert all(f["previous_accession"] != f["accession"] for f in e["filings"])
    stock = api.get("/stocks/AAPL")
    assert stock.status_code == 200 and "Mean change" in stock.text and "Test &lt;0&gt;" in stock.text
    exposure_html = stock.text.split('id="exposure"', 1)[1].split("</section>", 1)[0]
    assert exposure_html.count('class="ex-line"') == e["filers"]
    assert "Test &lt;0&gt;" in exposure_html and "Test <0>" not in exposure_html
    for filing in e["filings"]:
        assert f'{filing["previous_accession"]}-index.htm' in exposure_html
        assert f'{filing["accession"]}-index.htm' in exposure_html
        assert f'{filing["previous_pct"]:.3f}%' in exposure_html
        assert f'{filing["current_pct"]:.3f}%' in exposure_html
        assert f'{filing["change_bp"]:+.2f} bp' in exposure_html
    for lang in ("", "/fr"):
        html = api.get(lang + "/trump?view=weight&q=AAPL").text
        assert 'id="symbol-AAPL"' in html and "ex-group" not in html and "Test <0>" not in html
        detail = api.get(lang + "/trump?view=weight&q=AAPL&detail=AAPL").text
        assert 'id="symbol-AAPL" open' in detail and "ex-group" in detail and "Test <0>" not in detail
        assert ("Écarts de poids" if lang else "Weight gaps") in html
    row = api.get("/api/trump?view=weight&q=AAPL").json["rows"][0]
    assert row["selection"]["exposure"]["filers"] == 1
    assert row["benchmark"]["exposure"]["filers"] == 1
    assert row["gap_pp"] == 150
    assert row["weight_gap_bp"] == pytest.approx(10000 * (11 / 31 - 9 / 29))
    assert api.get("/api/trump?base=global&q=AAPL").json["rows"][0]["benchmark"]["exposure"]["mean_change_bp"] == e["mean_change_bp"]
    assert api.get("/api/trump?level=people&view=weight").status_code == 400
    assert existing() == before and fingerprint == hashlib.sha256(path.read_bytes()).digest()
    assert refresh(path, tmp_path)["loaded"] == 0
    assert existing() == before
    assert api.get(uri).json["filings"] == e["filings"]


def divergent_panel(path):
    with Store(str(path)) as s:
        for i, cik in enumerate(["0002059583", "0001393825", "0001710477", "0001067983"]):
            for j, quarter in enumerate(["2026-03-31", "2026-06-30"]):
                amount = [(800, 200), (0, 10), (0, 10), (100, 0)][i][j]
                lines = [("Microsoft", MSFT, 100000 - amount * 10, 1000, "")]
                if amount:
                    lines.append(("Apple", AAPL, amount * 10, amount, ""))
                _save(s, cik, f"Test fund {i}", "Manager", f"{cik}-26-{j:06d}", "13F-HR", quarter, quarter, lines)
        s.apply_resolution(AAPL, "AAPL", None, "test", 1)
        s.apply_resolution(MSFT, "MSFT", None, "test", 1)


def test_divergence_and_exits(tmp_path, monkeypatch):
    market = tmp_path / "market.db"
    divergent_panel(market)
    refresh(market, tmp_path)
    api = client(tmp_path, monkeypatch)
    data = api.get("/api/trump?view=divergent").json
    assert data["matched"] == data["summary"]["divergent_symbols"] == 1
    row, = data["rows"]
    left, right = row["selection"]["exposure"], row["benchmark"]["exposure"]
    assert left["net"] == 1 and left["divergent"] and left["median_change_bp"] == 10
    assert right["previous_mean_pct"] == 1 and right["current_mean_pct"] == 0
    assert right["net"] == -1 and not right["divergent"]
    assert row["weight_gap_bp"] == pytest.approx(-580 / 3 + 100)
    assert api.get("/api/trump?view=divergent&q=MSFT").json["matched"] == 0
    html = api.get("/fr/trump?view=divergent&detail=" + row["ticker"]).text
    assert "Solde et poids de signes opposés" in html
    assert api.get("/api/exposure?ticker=MSFT").json["share_change"] == 0


@pytest.mark.parametrize("error", ["old", "tampered", "stale", "partial"])
def test_missing_or_corrupt_weights_do_not_break_counts(tmp_path, monkeypatch, error):
    path = seed(tmp_path)
    refresh(path, tmp_path)
    api = client(tmp_path, monkeypatch)
    prior = page(api)
    with sqlite3.connect(tmp_path / "watch-v1.db") as db:
        if error == "stale":
            meta = json.loads(db.execute("SELECT payload FROM meta").fetchone()[0])
            meta["observed"] = (datetime.now(timezone.utc) - timedelta(hours=37)).isoformat()
            db.execute("UPDATE meta SET payload=?", (json.dumps(meta),))
        elif error == "old":
            db.execute("DROP TABLE weight_pairs")
        elif error == "partial":
            meta = db.execute("SELECT payload FROM meta").fetchone()[0]
            raw = '{"AAPL":{}}'
            db.execute("UPDATE weight_pairs SET payload=?, digest=?", (raw, hashlib.sha256((meta+raw).encode()).hexdigest()))
        else:
            db.execute("UPDATE weight_pairs SET digest='invalid'")
    assert api.get("/api/exposure?ticker=AAPL").status_code == 503
    assert api.get("/api/trump?view=weight").status_code == 503
    if error != "stale":
        assert page(api) == prior and api.get("/api/trump").json["rows"][0]["gap_pp"] == 150
        assert api.get("/api/trump").json["rows"][0]["divergent"] is None
        assert "Poids comparables indisponibles pour ces trimestres" in api.get("/fr/trump?view=weight").text
        assert api.get("/stocks/AAPL").status_code == 200


def test_grouped_close_and_split_guard(tmp_path, monkeypatch):
    path = seed(tmp_path)
    refresh(path, tmp_path)
    api = client(tmp_path, monkeypatch)
    monkeypatch.setattr("smartmoney.exposure_prices.time.sleep", lambda _: None)
    monkeypatch.setenv("MASSIVE_API_KEY", "fixture")
    period = "2026-06-30"
    t = int(datetime.fromisoformat(period + "T20:00:00+00:00").timestamp() * 1000)
    response = {"adjusted": False, "resultsCount": 2, "results": [
        {"T": "AAPL", "c": 12, "t": t}, {"T": "MSFT", "c": 23, "t": t}]}
    splits = {"results": [{"ticker": "MSFT", "execution_date": period}]}
    def fetch(url, params, key, **kwargs):
        if url == "/stocks/v1/splits":
            assert params["execution_date.gte"] == "2026-04-01" and params["execution_date.lte"] == period
            return splits
        assert url.endswith(period) and params == {"adjusted": "false"}
        return response
    monkeypatch.setattr(watch_reference, "_get", fetch)
    before = page(api)
    exposure_prices.collect(tmp_path, period)
    report = api.get("/api/exposure?ticker=AAPL").json
    assert report["price_date"] == period and report["constant_price_usd"] == 0
    html = api.get("/fr/trump?view=weight&detail=AAPL").text
    assert "Cours du 2026-06-30" in html and "Massive" in html
    assert api.get("/api/exposure?ticker=MSFT").status_code == 404
    assert api.get("/api/trump?view=weight").json["matched"] == 1
    assert page(api) == before
    snapshot = tmp_path / exposure_prices.FILE
    previous = snapshot.read_bytes()
    for change in ({"next_url": "ignored"}, {"adjusted": True}, {"resultsCount": 1}):
        with monkeypatch.context() as m:
            for k, v in change.items():
                m.setitem(response, k, v)
            with pytest.raises(ValueError):
                exposure_prices.collect(tmp_path, period)
    splits["next_url"] = "ignored"
    with pytest.raises(ValueError):
        exposure_prices.collect(tmp_path, period)
    assert snapshot.read_bytes() == previous


@pytest.mark.parametrize("fails", [False, True])
def test_price_import_cli_reports_status_only(tmp_path, monkeypatch, capsys, fails):
    import run

    period = "2026-06-30"
    db = tmp_path / "market.db"
    monkeypatch.setattr("sys.argv", ["run.py", "--db", str(db), "--exposure-prices"])
    monkeypatch.setenv("MASSIVE_API_KEY", "fixture")
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr("smartmoney.confluence_cache.current_inputs", lambda _: (period, ""))
    calls = []

    def collect(directory, requested_period):
        calls.append((directory, requested_period))
        if fails:
            raise OSError("fixture import failure")
        return {"period": period, "date": period, "symbols": 2, "excluded": 1}

    monkeypatch.setattr(exposure_prices, "collect", collect)
    if fails:
        with pytest.raises(SystemExit) as error:
            run.main()
        assert str(error.value) == "Price import stopped (OSError). Previous reference retained."
    else:
        run.main()

    assert calls == [(str(tmp_path), period)]
    output = capsys.readouterr()
    assert output.out == ("" if fails else "Price reference imported.\n")
    assert not output.err
