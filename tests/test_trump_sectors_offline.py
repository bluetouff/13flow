"""Offline checks for cockpit aggregates and the optional SEC reference."""
from datetime import datetime, timezone
from io import BytesIO, UnsupportedOperation
import json
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from smartmoney import trump_sectors as sectors
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint, atomic_json
from smartmoney.trump import compare, sector_chart
from smartmoney.watch_metrics import quarters
from smartmoney.watch_store import refresh
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client, page


PERIOD = "2026-06-30"
OBSERVED = datetime(2026, 8, 1, tzinfo=timezone.utc)


class Stream(BytesIO):
    # The SEC writes a data descriptor after the compressed table.
    def seek(self, *args):
        raise UnsupportedOperation()


def archive(body):
    stream = Stream()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as z:
        z.writestr("sub.txt", "filed\tcik\tsic\n" + body)
        z.writestr("num.txt", "ignored")
    return stream.getvalue()


def files():
    companies = ["AAPL", "MSFT", "BRK-B", "BOTH", "CONFLICT", "DUPE", "DUPE"]
    responses = {
        "company_tickers.json": json.dumps({str(i): {"ticker": t, "cik_str": i, "title": f"Test <{i}>"}
                                            for i, t in enumerate(companies, 1)}),
        "company_tickers_mf.json": json.dumps({
            "fields": ["cik", "seriesId", "classId", "symbol"],
            "data": [[8, "S000000001", "C000000002", "FUND"],
                     [9, "S000000004", "C000000005", "BOTH"]]}),
    }
    for end in quarters(PERIOD)[:4]:
        key = f"dera/data/financial-statement-data-sets/{end[:4]}q{int(end[5:7]) // 3}.zip"
        rows = [(1, "3571"), (3, "6331"), (4, "6022"), (5, "4841"), (6, "3571")]
        rows += [(5, "6022")] if end == PERIOD else [(2, "7372"), (1, "6022")]
        responses[key] = archive("".join(f"{end.replace('-', '')}\t{cik}\t{sic}\n" for cik, sic in rows))
    return responses


def test_sic_periods_conflicts_share_classes_and_exact_statistics():
    lookup = sectors.validate(sectors.build(PERIOD, OBSERVED, files().__getitem__), PERIOD)
    assert set(lookup["index"]) == {"AAPL", "MSFT", "BRK-B", "FUND"}
    assert lookup["index"]["MSFT"]["sic_period"] == "2026-03-31"
    assert lookup["index"]["AAPL"]["sic"] == "3571"
    panel = {"periods": quarters(PERIOD)[:2], "selected": ["a", "b", "c"], "others": ["d", "e"],
             "observed": OBSERVED.isoformat(), "rows": {
                 "BRK/B": ([("a", "adds", "1"), ("b", "entries", "2"),
                            ("d", "exits", "3"), ("e", "trims", "4")], True),
                 "FUND": ([("a", "trims", "1"), ("d", "adds", "3")], True),
                 "CONFLICT": ([("a", "holds", "1")], True),
                 "MSFT": ([("b", "adds", "2"), ("d", "adds", "3")], True)}}
    result = compare(panel, reference=lookup)
    # Exact signed numerators on denominator 6 are 10, -5, 0, -1.
    s = result["summary"]
    assert s["signed"] == pytest.approx({"mean_pp": 100 / 6, "median_pp": -100 / 12})
    assert s["absolute"] == pytest.approx({"mean_pp": 400 / 6, "median_pp": 50})
    assert (s["opposite"], s["same"], s["neutral"]) == (2, 1, 1)
    assert result["rows"][0]["issuer_cik"] == "0000000003"
    groups = result["sectors"]["groups"]
    assert set(groups) == {"H", "I", "funds", "unknown"}
    assert groups["H"]["absolute"]["median_pp"] == pytest.approx(1000 / 6)
    assert sector_chart(result, "absolute") == {
        "divisions": ["H", "I"], "other": ["funds", "unknown"], "scale": 168}
    assert sector_chart(result, "signed")["scale"] == 167
    assert compare(panel, base="global")["summary"]["absolute"]["mean_pp"] == pytest.approx(160 / 6)
    for filt in ({"view": "higher"}, {"query": "NONE"}, {"sector": "funds"}, {"sector": "unknown"}):
        filtered = compare(panel, reference=lookup, **filt)
        assert filtered["matched"] == (0 if "query" in filt else 1)
        assert filtered["summary"] == s and filtered["sectors"] == result["sectors"]


def test_reject_incomplete_or_inconsistent_sec_data():
    raw = archive("20260610\t1\t3571\n")
    end = raw.index(b"PK\x07\x08")
    for damaged in (raw[:10], raw.replace(b"sub.txt", b"num.txt"), raw[:end + 7],
                    raw[:end + 4] + bytes(4) + raw[end + 8:]):
        with pytest.raises(ValueError):
            sectors._submission_table(damaged)
    inputs = files()
    inputs["dera/data/financial-statement-data-sets/2026q2.zip"] = archive("20260101\t1\t3571\n")
    with pytest.raises(ValueError, match="interval"):
        sectors.build(PERIOD, OBSERVED, inputs.__getitem__)
    snapshot = sectors.build(PERIOD, OBSERVED, files().__getitem__)
    with pytest.raises(ValueError):
        sectors.validate(snapshot, "2026-09-30")
    snapshot["data"]["issuers"]["AAPL"][1] = "7372"
    with pytest.raises(ValueError):
        sectors.validate(snapshot, PERIOD)


def test_quarterly_reference_only_and_contract_isolation(tmp_path, monkeypatch):
    market = seed(tmp_path)
    refresh(market, tmp_path)
    api = client(tmp_path, monkeypatch)
    monkeypatch.setenv("SMARTMONEY_DB", str(market))
    inputs, calls = files(), []

    def fetch(name):
        calls.append(name)
        return inputs[name]

    monkeypatch.setattr(sectors, "_fetcher", lambda: fetch)
    # The journal includes the HTTP response time even if no event has changed.
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: OBSERVED.isoformat())
    routes = ("/api/watch/v1/panel", "/api/events/filings", "/api/funds", "/api/stocks/AAPL")

    def existing():
        return [market.read_bytes(), (tmp_path / "watch-v1.db").read_bytes(), page(api),
                *(api.get(url).json for url in routes)]

    before = existing()
    missing = api.get("/api/trump").json
    assert missing["sectors"] is None and missing["summary"]["absolute"]["mean_pp"] == 75
    assert api.get("/api/trump?sector=D").status_code == 503
    assert "Classification SEC indisponible" in api.get("/fr/trump").text
    with ConfluenceCheckpoint(tmp_path / "other").locked(), pytest.raises(RuntimeError, match="already"):
        sectors.main()
    assert not calls
    sectors.main()
    assert calls == list(inputs)
    sectors.main()
    report = api.get("/api/trump?sector=D&view=opposite&q=AAPL").json
    assert report["summary"] == missing["summary"] and report["matched"] == 1
    assert report["sectors"]["classified"] == 2 and report["sectors"]["unknown"] == 0
    assert report["rows"][0]["sector"] == "D" and report["rows"][0]["sic"] == "3571"
    assert all(report["rows"][0][k] == v for k, v in missing["rows"][0].items())
    assert api.get("/api/trump?base=global").json["summary"]["absolute"]["median_pp"] == 25
    for url, title in (("/fr/trump", "Écarts par secteur"), ("/trump", "Gaps by industry")):
        body = api.get(url + "?sector=D&measure=signed").text
        assert body.index('class="gap-summary" data-measure="signed"') < body.index(title) < body.index('id="moves"')
        assert 'class="sector-chart signed"' in body and "SIC 3571" not in body
        details = api.get(url + "?sector=D&measure=signed&detail=AAPL").text
        assert "SIC 3571" in details and details.count('class="compare-detail"') == 1
        assert "Test &lt;1&gt;" in details and "Test <1>" not in details
        preview = api.get(url + "?sector=D&view=opposite&q=AAPL&display=json").text
        assert json.loads(preview.split('class="gap-json" tabindex="0">')[1].split('</pre>')[0]) == report
        assert "Test <1>" not in preview and "display=json#moves" in preview
        assert 'class="gap-summary"' not in api.get(url + "?level=people").text
    for query in ("sector=", "sector=Z", "sector=D&sector=I", "level=issuers&sector=D",
                  "measure=signed", "display=json", "level=people&sector=D"):
        assert api.get("/api/trump?" + query).status_code == 400
    assert api.get("/trump?measure=other").status_code == 400
    assert calls == list(inputs)
    assert existing() == before

    path = tmp_path / sectors.FILE
    atomic_json(path, {"sha256": "bad", "data": {}})
    assert api.get("/api/trump").json == missing
    assert api.get("/api/trump?sector=D").status_code == 503
    assert "Filtre indisponible" in api.get("/fr/trump?sector=D").text
    previous = path.read_bytes()
    inputs["company_tickers.json"] = b""
    with pytest.raises(ValueError):
        sectors.main()
    assert path.read_bytes() == previous and existing() == before


def test_zen_job_checks_the_public_result_without_ingestion(tmp_path, monkeypatch):
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy/refresh-sectors.sh").read_text()
    assert "13flow-refresh.service" not in script and "--sync" not in script
    script = script.replace("/opt/13flow", str(root)).replace("/var/lib/13flow", str(tmp_path))
    script = script.replace(".venv/bin/python", sys.executable).replace("13flow.db", "market.db")
    stubs = """
systemd-run() {
  [[ "$*" == *" --uid=flowingest --gid=flowapp "* ]]
  [[ "$*" == *" -B -m smartmoney.trump_sectors" ]]
  return "$JOB_STATUS"
}
runuser() {
  [[ "$1 $2 $3" == "-u flowapp --" ]]
  shift 3
  if [[ "$1" == curl ]]; then
    [[ "${!#}" == "https://13flow.eu/api/trump" ]]
    cat "$FIXTURE"
  else
    "$@"
  fi
}
"""

    def run(status=0):
        return subprocess.run(["bash", "-c", stubs + script], capture_output=True, text=True,
                              env={"FIXTURE": str(feed), "JOB_STATUS": str(status), "PATH": "/usr/bin:/bin"})

    refresh(seed(tmp_path), tmp_path)
    api = client(tmp_path, monkeypatch)
    atomic_json(tmp_path / sectors.FILE, sectors.build(PERIOD, OBSERVED, files().__getitem__))
    feed = tmp_path / "api"
    result = api.get("/api/trump").json
    feed.write_text(json.dumps(result))
    good = run()
    assert good.returncode == 0 and "2 titres classés" in good.stdout, good.stderr
    assert run(7).returncode == 7
    result["sectors"]["groups"]["D"]["absolute"]["mean_pp"] += 1
    feed.write_text(json.dumps(result))
    assert run().returncode != 0


def test_sec_downloads_are_bounded_and_do_not_follow_redirects(monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace

    monkeypatch.setenv("SEC_UA", "Offline user@example.org")
    with pytest.raises(ValueError):
        sectors._fetcher()
    monkeypatch.setenv("SEC_UA", "Offline user@offline.test")
    monkeypatch.setenv("SMARTMONEY_EDGAR_RATE_PER_SEC", "8")
    calls = []

    def get(url, headers, stream, timeout, allow_redirects):
        assert stream and not allow_redirects and timeout > 0
        assert headers["Accept-Encoding"] == "identity"
        assert url.startswith("https://www.sec.gov/files/")
        name = url.removeprefix("https://www.sec.gov/files/")
        calls.append(name)
        if name.endswith(".zip"):
            assert headers["Range"] == "bytes=0-1999999"
            return nullcontext(SimpleNamespace(status_code=206, raw=BytesIO(b"X" * 2_000_001)))
        assert "Range" not in headers
        return nullcontext(SimpleNamespace(status_code=302))

    monkeypatch.setattr("requests.get", get)
    monkeypatch.setattr("smartmoney.edgar.RateLimiter.wait", lambda self: None)
    fetch = sectors._fetcher()
    with pytest.raises(ValueError, match="unavailable"):
        fetch("company_tickers.json")
    with pytest.raises(ValueError, match="Oversized"):
        fetch("dera/data/financial-statement-data-sets/2026q2.zip")
    assert len(calls) == 2
