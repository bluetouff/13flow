"""Bind Confluence to the exact 13F inputs used by the offline collector."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from functools import lru_cache
from pathlib import Path

from .api_signals import confluence_cache_metadata
from .db import Store
from .stock_splits import comparison_revision


def scan_min_funds() -> int:
    return int(os.environ.get("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "3"))


def input_sha256(store, trusted, quarter):
    """Hash the comparison pair, not a row count, mtime or latest accession alone.

    Called inside the same read transaction as the institutional calculation.
    Resolution changes can affect signals without appending a filing event.
    """
    from .api import active_ciks
    from .registry import VERIFIED_CIKS
    ciks = sorted(trusted)
    if not quarter or not ciks:
        raise ValueError("No current institutional universe")
    digest = hashlib.sha256()

    def add(rows):
        digest.update(json.dumps(rows, separators=(",", ":"), allow_nan=False).encode())

    # Registering additional filers must not invalidate an unchanged snapshot
    # before its first collection. Bind them as soon as the DB includes them.
    loaded = {r[0] for r in store.conn.execute("SELECT cik FROM funds")}
    registry = active_ciks() - (VERIFIED_CIKS - loaded)
    add(["confluence-13f-v1", quarter, scan_min_funds(), sorted(registry), ciks])
    placeholders = ",".join("?" for _ in ciks)
    filings = store.conn.execute(
        f"""WITH periods AS (
                SELECT cik, report_date, accession,
                       ROW_NUMBER() OVER (PARTITION BY cik ORDER BY report_date DESC) AS seq
                FROM latest_filings WHERE report_date<=? AND cik IN ({placeholders})
            )
            SELECT p.cik, fn.label, p.report_date, p.accession, f.source_accessions
            FROM periods p JOIN funds fn ON fn.cik=p.cik
            JOIN portfolio_filings f ON f.accession=p.accession
            WHERE p.seq<=2 ORDER BY p.cik, p.report_date""",
        (quarter, *ciks),
    ).fetchall()
    add([tuple(row) for row in filings])
    # Hash source rows, including the composition map above. Avoid materializing
    # the composed holdings view for every historical filing on a cache check.
    accessions = sorted({a for row in filings for a in row["source_accessions"].split(",")})
    placeholders = ",".join("?" for _ in accessions)
    holdings = store.conn.execute(
        f"""SELECT accession, cusip, put_call, ticker, shares, value_usd, weight
            FROM holdings WHERE accession IN ({placeholders}) ORDER BY accession,cusip,put_call""",
        accessions,
    )
    while batch := holdings.fetchmany(1024):
        add([tuple(row) for row in batch])
    if any(row[1] == "sh_prn_type" for row in store.conn.execute("PRAGMA table_info(holdings)")):
        for row in store.conn.execute(
            f"""SELECT accession,cusip,put_call,sh_prn_type FROM holdings
                WHERE accession IN ({placeholders}) AND sh_prn_type!='SH'
                ORDER BY accession,cusip,put_call""", accessions
        ):
            add(tuple(row))
    return digest.hexdigest()


def _file_identity(info):
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Invalid snapshot path")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def snapshot_stamp(path):
    return _file_identity(path.lstat())


@lru_cache(maxsize=4)
def _current(path, stamp):
    from .api import _trusted_active_ciks
    with Store(str(path), read_only=True) as store:
        store.conn.execute("BEGIN")
        trusted, gate = _trusted_active_ciks(store)
        quarter = gate["current_quarter"]
        return quarter, input_sha256(store, trusted, quarter)


def database_stamp(path):
    """Include the WAL so recent commits invalidate in-process projections."""
    try:
        wal = snapshot_stamp(Path(str(path) + "-wal"))
    except FileNotFoundError:
        wal = None
    return snapshot_stamp(path), wal


def current_inputs(db_path):
    """Use file identity only for in-process memoization, never as provenance."""
    from .api import active_ciks
    path = Path(db_path).resolve()
    return _current(path, (*database_stamp(path), frozenset(active_ciks()), scan_min_funds()))


def read_cache(path, *, stamp=None):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        identity = _file_identity(os.fstat(fd))
        if stamp is not None and identity != stamp:
            raise ValueError("Confluence snapshot changed before read")
        raw = source.read(32_000_001)
        if stamp is not None and _file_identity(os.fstat(fd)) != stamp:
            raise ValueError("Confluence snapshot changed during read")
    if len(raw) > 32_000_000:
        raise ValueError("Oversized Confluence snapshot")
    return json.loads(raw)


def snapshot_receipt(payload, window):
    """Validate the published snapshot once before retaining its receipt."""
    meta = payload["metadata"]
    scope = meta["universe_coverage"]
    checks = meta["edgar_refresh"]
    rows = payload["signals"]
    if (meta["provider"] != "live_store_confluence" or meta.get("demo_mode") or meta.get("sample_data")
            or meta["edgar_refresh_verified"] is not True or not isinstance(rows, list) or not rows
            or payload["kpis"]["window_days"] != window or payload["kpis"]["n_signals"] != len(rows)
            or scope["eligible_tickers"] != len(rows) or checks["issuers_checked"] != len(rows)
            or checks["issuers_requested"] != len(rows) or checks["issuer_failures"] != 0
            or checks["completed_at"] != payload["generated_at"] or not checks["oldest_source_checked_at"]
            or any(not isinstance(row, dict) or not isinstance(row.get("ticker"), str)
                   or not row["ticker"].strip() for row in rows)):
        raise ValueError("Incomplete Confluence snapshot")
    return {"generated_at": payload["generated_at"], "metadata": {
        "edgar_refresh_verified": True,
        "universe_coverage": {k: scope[k] for k in ("report_date", "input_sha256", "movement_revision")
                               if k in scope},
        "edgar_refresh": {"oldest_source_checked_at": checks["oldest_source_checked_at"]},
    }}


@lru_cache(maxsize=6)
def _file_receipt(path, stamp, window):
    # Do not keep full signal arrays in each HTTP worker for the quality view.
    return snapshot_receipt(read_cache(path, stamp=stamp), window)


def cache_health(db_path, window, *, payload=None, directory=None, receipt=None, receipt_for=None):
    """Recheck time and current 13F inputs. A supplied receipt must already be validated."""
    try:
        if receipt_for is not None:
            receipt = receipt_for(window)
        if receipt is None:
            if payload is None:
                path = Path(directory) / f"confluence-{window}.json"
                receipt = _file_receipt(path, snapshot_stamp(path), window)
            else:
                receipt = snapshot_receipt(payload, window)
        metadata = confluence_cache_metadata(receipt)
        scope = receipt["metadata"]["universe_coverage"]
        if ((scope["report_date"], scope["input_sha256"]) != current_inputs(db_path)
                or scope.get("movement_revision") != comparison_revision(scope["report_date"])):
            metadata.update(cache_status="scope_changed", edgar_refresh_verified=False)
        return {**metadata, "generated_at": receipt["generated_at"]}
    except (OSError, sqlite3.Error):
        status = "unavailable"
    except (TypeError, KeyError, ValueError, AttributeError, RecursionError, OverflowError):
        status = "unverified"
    return {"cache_status": status, "edgar_refresh_verified": False, "generated_at": None}


def cache_statuses(db_path, directory, *, receipt_for=None):
    result = []
    for window in (30, 90, 180):
        metadata = cache_health(db_path, window, directory=directory, receipt_for=receipt_for)
        result.append({"window_days": window, "status": metadata["cache_status"],
                       "generated_at": metadata["generated_at"]})
    return result
