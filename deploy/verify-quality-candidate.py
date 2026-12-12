"""Verify the assembled snapshot via its own HTTP handlers, offline as flowingest."""
import os
from pathlib import Path
import sys


def verify(client, sha):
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
    if (journal["status"] != "ok" or journal["stream_id"] != panel["stream"]
            or journal["head"] != panel["head"] or not panel["pages"]
            or panel["periods"][0] != gate["current_quarter"]):
        raise RuntimeError("Watch and filing journal disagree")
    print("Candidate API checks passed: quality, 30/90/180 days, Watch and filing journal.")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(SMARTMONEY_DB_READONLY="1", SMARTMONEY_CONFLUENCE_LIVE="0", SMARTMONEY_PRO_API="0")
    from smartmoney.api import create_app

    verify(create_app(os.environ["SMARTMONEY_DB"]).test_client(), os.environ["SMARTMONEY_GIT_SHA"])
