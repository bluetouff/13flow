"""Read-only, bounded Watch views. Never trigger a provider call on a GET."""
import hashlib
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, Response, jsonify, request

from .api_signals import confluence_cache_metadata, public_confluence_metadata
from .confluence_cache import cache_health, current_inputs, read_cache
from .crosssignal import QUADRANTS
from .db import Store
from .watch_metrics import INDEX_SYMBOL, SYMBOL
from .watch_store import PAGE_BYTES, state


def compact(data):
    meta = data["metadata"]
    receipt = confluence_cache_metadata(data)
    if (meta.get("provider") != "live_store_confluence" or not receipt["edgar_refresh_verified"] or receipt["source_age_seconds"] is None
            or meta.get("demo_mode") or meta.get("sample_data")):
        raise ValueError("Unverified cache")
    checks = meta["edgar_refresh"]
    rows = data["signals"]
    if (checks["issuer_failures"] != 0 or checks["issuers_checked"] != checks["issuers_requested"]
            or checks["issuers_checked"] != len(rows) or checks["completed_at"] != data["generated_at"]
            or meta["universe_coverage"]["eligible_tickers"] != len(rows)):
        raise ValueError("Incomplete source checks")
    totals = data["kpis"]
    if (totals["window_days"] != 90 or len(rows) != totals["n_signals"] or not rows
            or sum(r["quadrant"] == "conviction" for r in rows) != totals["n_conviction"]
            or sum(bool(r["insider"]["n_c_suite_buyers"] and r["insider"]["is_cluster"])
                   for r in rows) != totals["n_csuite_clusters"]):
        raise ValueError("Inconsistent totals")
    selected = []
    index = []
    names = set()
    for r in rows:
        if not INDEX_SYMBOL.fullmatch(r["ticker"]) or r["ticker"] in names:
            raise ValueError("Invalid symbol index")
        names.add(r["ticker"])
        activity = r["insider"]
        index.append([r["ticker"], r["quadrant"], QUADRANTS[r["quadrant"]],
                      activity["buy_value_usd"], activity["sell_value_usd"],
                      activity["n_buyers"], activity["n_c_suite_buyers"]])
        if len(selected) == 100 or not SYMBOL.fullmatch(r["ticker"]):
            continue
        selected.append({
            **{k: r[k] for k in ("ticker", "issuer_name", "quadrant", "quadrant_label",
                                 "score", "verdict", "rationale")},
            "breakdown": {k: r["breakdown"][k] for k in (
                "agreement", "dollars", "insider", "institutional", "penalty")},
            "institutional": {k: r["institutional"][k] for k in (
                "avg_weight_pct", "conviction_funds", "funds_accumulating", "funds_trimming",
                "net_funds", "quarters_ago", "total_value_usd")},
            "insider": {k: activity[k] for k in (
                "buy_value_usd", "conviction_units", "days_since_last_buy", "is_cluster",
                "max_stake_increase_pct", "n_buyers", "n_c_suite_buyers", "net_value_usd",
                "recency_weighted_buy_usd", "recent_cluster_n", "sell_value_usd", "window_days")},
        })
    public = public_confluence_metadata(meta)
    metadata = {k: public[k] for k in ("validation_status", "score_interpretation", "calibration_status",
                                        "known_limitations", "effective_universe")}
    metadata.update(receipt, generated_at=data["generated_at"],
                    report_date=meta["universe_coverage"]["report_date"],
                    oldest_source_checked_at=meta["edgar_refresh"]["oldest_source_checked_at"])
    if not selected:
        raise ValueError("Missing signal details")
    return {"schema": "13flow/watch-confluence/v1", "metadata": metadata,
            "kpis": totals, "signals": selected, "index": index}


def _reading(directory, market_path, page, *, project=None, compact=False):
    path = directory / "watch-v1.db"
    if path.is_symlink() or not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        meta = state(db)
        now = datetime.now(timezone.utc)
        age = (now - datetime.fromisoformat(meta["observed"])).total_seconds()
        if not 0 <= age <= 36 * 3600:
            return None
        with Store(str(market_path), read_only=True) as source:
            stamp = source.conn.execute("""SELECT (SELECT event_id FROM filing_events ORDER BY sequence LIMIT 1),
                                             coalesce(max(sequence),0) FROM filing_events""").fetchone()
        if not meta["stream"] or tuple(stamp) != (meta["stream"], meta["head"]):
            return None
        if (meta["periods"][0], meta.get("input_sha256")) != current_inputs(market_path):
            return None
        if project is not None:
            # Keep derived views on the same verified snapshot as the public reader.
            return project(db, meta)
        version = meta.pop("compact", None)
        if compact:
            if not version:
                return None
            meta.update(pages=version["pages"], sources=version["sources"])
        if not meta["pages"]:
            return None
        if page:
            if page not in meta["pages"]:
                return None
            row = db.execute("SELECT payload FROM pages WHERE digest=?", (page,)).fetchone()
            if (not row or len(row[0]) > PAGE_BYTES
                    or hashlib.sha256(row[0].encode()).hexdigest() != page):
                return None
            return row[0]
        public = {key: meta[key] for key in ("stream", "head", "periods", "input_sha256", "active",
                                            "observed", "cohort", "segments", "pages")}
        if compact:
            public["sources"] = meta["sources"]
        return {**public, "funds": len(meta["funds"])}


def blueprint(directory, market_path, demo):
    bp = Blueprint("watch", __name__, url_prefix="/api/watch")
    directory = Path(directory)

    @bp.get("/v1/confluence")
    def confluence():
        path = directory / "confluence-90.json"
        try:
            if demo:
                raise ValueError
            data = read_cache(path)
            if not cache_health(market_path, 90, payload=data)["edgar_refresh_verified"]:
                raise ValueError
            result = jsonify(compact(data))
            if result.calculate_content_length() > 2_000_000:
                raise ValueError
            return result
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return jsonify(error="watch_confluence_unavailable"), 503

    @bp.get("/v1/panel")
    def legacy_panel():
        return panel(1)

    @bp.get("/v2/panel")
    def compact_panel():
        return panel(2)

    def panel(version):
        page = request.args.get("page")
        if request.args and (set(request.args) != {"page"} or len(request.args.getlist("page")) != 1
                             or not re.fullmatch(r"[a-f0-9]{64}", page or "")):
            return jsonify(error="invalid_page"), 400
        try:
            result = None if demo else _reading(directory, market_path, page, compact=version == 2)
        except (OSError, sqlite3.Error, KeyError, ValueError, TypeError):
            result = None
        if not result:
            return jsonify(error="panel_unavailable"), 503
        if page:
            return Response(result, mimetype="application/json")
        return jsonify(schema=f"13flow/watch-panel/v{version}", **result)

    return bp
