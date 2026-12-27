"""Verify the assembled snapshot via its own HTTP handlers, offline as flowingest."""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import time
from contextlib import closing


def verify_history(previous_db, candidate_db, periods, symbols):
    """Run on closed snapshots before switching workers. Never attach writable live data."""
    from smartmoney.watch_reference import load_reference
    before, after = previous_db.parent, candidate_db.parent
    watch = "watch-v1.db"
    for source, target, tables in (
        (previous_db, candidate_db, ("funds", "filings", "holdings", "filing_events")),
        (before / watch, after / watch, ("observations",)),
    ):
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("ATTACH DATABASE ? AS prior", (source.as_uri() + "?mode=ro",))
            for table in tables:
                # Both identifiers come from the fixed lists above.
                delta = f"SELECT * FROM prior.{table} EXCEPT SELECT * FROM main.{table}"
                if db.execute(f"SELECT 1 FROM ({delta}) LIMIT 1").fetchone():
                    raise RuntimeError(f"Historical rows changed: {table}")
            if target.name == watch:
                previous = {r[0] for r in db.execute("SELECT ticker FROM prior.current")}
                current = {r[0] for r in db.execute("SELECT ticker FROM main.current")}
                if not previous or current != symbols:
                    raise RuntimeError("Watch manifest differs from stored symbols")
                removed = previous - symbols
                if removed:
                    facts = load_reference(after / "watch-reference.json", periods)
                    for ticker in removed:
                        dates = facts.get(ticker, {}).get("splits", [])
                        if not any(periods[1] < day <= periods[0] for day in dates):
                            raise RuntimeError("Unexplained Watch symbol loss")
    history = "confluence-history.jsonl"
    with (before / history).open("rb") as old, (after / history).open("rb") as new:
        while chunk := old.read(1024 * 1024):
            if chunk != new.read(len(chunk)):
                raise RuntimeError("Confluence history changed")
        if not new.read(1):
            raise RuntimeError("No new Confluence history")
    print(f"History verified: filings, positions, journal, observations, signals; {len(removed)} splits.")


def verify_stock_cpu(client):
    if not client.application.extensions["warm_public_market"]():
        raise RuntimeError("Candidate market preload failed")
    for route in ("/stocks/", "/api/stocks/"):
        samples = []
        for ticker in ("AAPL", "MSFT", "AMZN", "GOOGL", "META", "NVDA", "TSLA"):
            start = time.process_time()
            response = client.get(route + ticker)
            samples.append(1000 * (time.process_time() - start))
            if response.status_code != 200:
                raise RuntimeError("Missing stock detail")
        median = statistics.median(samples)
        print(f"{route} CPU ms: median={median:.2f} max={max(samples):.2f}")
        if median >= 100 or max(samples) >= 500:
            raise RuntimeError("Candidate stock CPU budget exceeded")


def verify_expansion(previous, gate, panel_count, directory):
    from smartmoney.registry import ADDITIONAL_MANAGERS

    receipt = directory / ".pending-13f.json"
    pending = []
    if os.path.lexists(receipt):
        if receipt.is_symlink() or not receipt.is_file() or receipt.stat().st_size > 32768:
            raise RuntimeError("Invalid 13F deferral report")
        pending = json.loads(receipt.read_bytes())
    if not isinstance(pending, list) or not all(isinstance(cik, str) for cik in pending):
        raise RuntimeError("Invalid 13F deferral report")
    known = set(previous["trusted_ciks"]) | set(previous["excluded_ciks"])
    additions = {fund.cik.zfill(10) for fund in ADDITIONAL_MANAGERS} - known
    deferred = set(pending)
    if len(deferred) != len(pending) or not deferred < additions:
        raise RuntimeError("Invalid 13F deferral report")
    accepted = additions - deferred
    expected = set(previous["comparable_ciks"]) | accepted
    if (set(gate["comparable_ciks"]) != expected or panel_count != len(expected)
            or set(gate["trusted_ciks"]) != set(previous["trusted_ciks"]) | accepted
            or not set(gate["excluded_ciks"]) - set(previous["excluded_ciks"]) <= deferred):
        raise RuntimeError("Incomplete manager expansion")
    print(f"13F expansion verified: {len(accepted)} added, {len(deferred)} pending.")


def verify(client, sha, baseline=None):
    from smartmoney.watch_metrics import INDEX_SYMBOL
    from smartmoney.watch_store import PAGE_BYTES, PAGE_LIMIT, SYMBOL_LIMIT, expand_row

    def get(path):
        response = client.get(path)
        if response.status_code != 200 or not response.is_json:
            raise RuntimeError(f"Candidate check failed: {path} (HTTP {response.status_code})")
        return response.get_json()

    version = get("/api/version")
    if version["git_sha"] != sha or version["demo"]:
        raise RuntimeError("Candidate revision mismatch")
    gate = get("/api/data-quality")["quality_gate"]
    if not gate["trusted_ciks"] or not gate["current_quarter"]:
        raise RuntimeError("Missing signal universe")
    for window in (30, 90, 180):
        result = get(f"/api/signals/confluence?window={window}")
        meta = result["metadata"]
        if (meta["cache_status"] != "fresh" or meta["edgar_refresh_verified"] is not True
                or meta["served_from_cache"] is not True
                or meta["universe_coverage"]["report_date"] != gate["current_quarter"]
                or result["kpis"]["window_days"] != window):
            raise RuntimeError("Stale or incompatible candidate signals")
        if window == 90:
            compact = get("/api/watch/v1/confluence")
            if (compact["metadata"]["generated_at"] != result["generated_at"]
                    or compact["kpis"] != result["kpis"]):
                raise RuntimeError("Watch and Confluence disagree")
    journal = get("/api/events/filings?limit=1")
    panel = get("/api/watch/v2/panel")
    if (journal["status"] != "ok" or journal["producer_revision"] != sha
            or journal["stream_id"] != panel["stream"] or journal["head"] != panel["head"]
            or not 0 < len(panel["pages"]) <= PAGE_LIMIT
            or panel["periods"][0] != gate["current_quarter"]):
        raise RuntimeError("Watch and filing journal disagree")
    if baseline:
        old = baseline["gate"]
        if (journal["stream_id"] != baseline["stream"] or journal["head"] < baseline["head"]
                or gate["current_quarter"] != old["current_quarter"]
                or any(not set(old[key]).issubset(gate[key])
                       for key in ("trusted_ciks", "comparable_ciks", "excluded_ciks"))):
            raise RuntimeError("Candidate would change the previous reporting perimeter or journal")
    symbols = set()
    breadth = [0, 0, 0]
    for digest in panel["pages"]:
        response = client.get("/api/watch/v2/panel", query_string={"page": digest})
        if (response.status_code != 200 or not response.is_json or len(response.data) > PAGE_BYTES
                or hashlib.sha256(response.data).hexdigest() != digest):
            raise RuntimeError("Invalid Watch page")
        rows = response.get_json()
        if (not isinstance(rows, dict) or not rows or symbols.intersection(rows)
                or not all(INDEX_SYMBOL.fullmatch(ticker) for ticker in rows)):
            raise RuntimeError("Invalid Watch symbols")
        for row in rows.values():
            managers = expand_row(row, panel["sources"])["managers"]
            if (not managers or len({m["cik"] for m in managers}) != len(managers)
                    or any(sum(m["move"] == k for m in managers) != row[k]
                           for k in ("entries", "adds", "trims", "exits", "holds"))):
                raise RuntimeError("Invalid Watch manager details")
            counts = [row[key] for key in ("entries", "adds", "trims", "exits")]
            if not all(type(n) is int and 0 <= n <= panel["funds"] for n in counts):
                raise RuntimeError("Invalid Watch counts")
            net = counts[0] + counts[1] - counts[2] - counts[3]
            breadth[0 if net > 0 else 1 if net < 0 else 2] += 1
        symbols.update(rows)
    if len(symbols) > SYMBOL_LIMIT or breadth != panel["segments"]["all"]:
        raise RuntimeError("Incomplete Watch panel")
    if baseline and baseline.get("previous_db"):
        if journal["head"] <= baseline["head"]:
            raise RuntimeError("Missing new manager journal events")
        market = Path(os.environ["SMARTMONEY_DB"])
        verify_expansion(baseline["gate"], gate, panel["funds"], market.parent)
        verify_history(Path(baseline["previous_db"]), market, panel["periods"], symbols)
        verify_stock_cpu(client)
    from smartmoney.trump_profiles import PROFILES
    selected = set(gate["comparable_ciks"]) & PROFILES.keys()
    if selected:
        comparison = get("/api/trump")
        issuers = get("/api/trump?level=issuers")
        if (set(comparison["selection_ciks"]) != selected or comparison["periods"] != panel["periods"][:2]
                or comparison["observed"] != panel["observed"] or comparison["symbols"] != len(symbols)
                or set(issuers["selection_ciks"]) != selected or issuers["report_date"] != panel["periods"][0]
                or not 0 < issuers["covered"] <= issuers["held"]):
            raise RuntimeError("Cockpit coverage differs from Watch")
        for level in ("holdings", "issuers", "people"):
            response = client.get("/fr/trump", query_string={"level": level})
            if (response.status_code != 200 or b'?section=profiles#profiles' not in response.data
                    or (level != "people" and b'data-panel="ready"' not in response.data)):
                raise RuntimeError("Incomplete cockpit page")
        profiles = client.get("/fr/trump", query_string={"section": "profiles"})
        if profiles.status_code != 200 or profiles.data.count(b'data-group="') != len(PROFILES):
            raise RuntimeError("Incomplete cockpit profiles")
        filings = client.get("/fr/trump", query_string={"detail": comparison["rows"][0]["ticker"]})
        if filings.status_code != 200 or filings.data.count(b'class="compare-detail"') != 1:
            raise RuntimeError("Cockpit filing details are not scoped to the requested ticker")
    print(f"Candidate API checks passed: quality, 30/90/180 days, {len(symbols)} Watch symbols, "
          f"{len(panel['pages'])} pages, journal {journal['head']}.")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(SMARTMONEY_DB_READONLY="1", SMARTMONEY_CONFLUENCE_LIVE="0", SMARTMONEY_PRO_API="0")
    from smartmoney.api import create_app

    cache = Path(os.environ["SMARTMONEY_CACHE_DIR"])
    baseline = json.loads((cache.parent / "baseline.json").read_text())
    market = os.environ["SMARTMONEY_DB"]
    if baseline.get("previous_db"):
        # A copied snapshot has a new file identity. Measure the same
        # prepared read model the production workers will receive.
        from smartmoney.public_projection import publish
        publish(market, cache)
    verify(create_app(market).test_client(), os.environ["SMARTMONEY_GIT_SHA"], baseline)
