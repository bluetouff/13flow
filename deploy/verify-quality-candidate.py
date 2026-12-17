"""Verify the assembled snapshot via its own HTTP handlers, offline as flowingest."""
import hashlib
import json
import os
from pathlib import Path
import sys


def verify(client, sha, baseline=None):
    from smartmoney.watch_metrics import INDEX_SYMBOL
    from smartmoney.watch_store import PAGE_BYTES, PAGE_LIMIT, SYMBOL_LIMIT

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
    panel = get("/api/watch/v1/panel")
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
        response = client.get("/api/watch/v1/panel", query_string={"page": digest})
        if (response.status_code != 200 or not response.is_json or len(response.data) > PAGE_BYTES
                or hashlib.sha256(response.data).hexdigest() != digest):
            raise RuntimeError("Invalid Watch page")
        rows = response.get_json()
        if (not isinstance(rows, dict) or not rows or symbols.intersection(rows)
                or not all(INDEX_SYMBOL.fullmatch(ticker) for ticker in rows)):
            raise RuntimeError("Invalid Watch symbols")
        for row in rows.values():
            counts = [row[key] for key in ("entries", "adds", "trims", "exits")]
            if not all(type(n) is int and 0 <= n <= panel["funds"] for n in counts):
                raise RuntimeError("Invalid Watch counts")
            net = counts[0] + counts[1] - counts[2] - counts[3]
            breadth[0 if net > 0 else 1 if net < 0 else 2] += 1
        symbols.update(rows)
    if len(symbols) > SYMBOL_LIMIT or breadth != panel["segments"]["all"]:
        raise RuntimeError("Incomplete Watch panel")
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
            if (response.status_code != 200 or response.data.count(b'data-group="') != len(PROFILES)
                    or (level != "people" and b'data-panel="ready"' not in response.data)):
                raise RuntimeError("Incomplete cockpit page")
    print(f"Candidate API checks passed: quality, 30/90/180 days, {len(symbols)} Watch symbols, "
          f"{len(panel['pages'])} pages, journal {journal['head']}.")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(SMARTMONEY_DB_READONLY="1", SMARTMONEY_CONFLUENCE_LIVE="0", SMARTMONEY_PRO_API="0")
    from smartmoney.api import create_app

    baseline = Path(os.environ["SMARTMONEY_CACHE_DIR"]).parent / "baseline.json"
    verify(create_app(os.environ["SMARTMONEY_DB"]).test_client(), os.environ["SMARTMONEY_GIT_SHA"],
           json.loads(baseline.read_text()))
