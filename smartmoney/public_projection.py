"""Optional, private read models produced by the offline publisher only."""
from __future__ import annotations

import hashlib
import json
import logging
from functools import lru_cache
from pathlib import Path

from .confluence_cache import database_stamp, read_cache, snapshot_stamp
from .confluence_checkpoint import atomic_json

FILE = "market-projection.json"
MAX_BYTES = 32_000_000


@lru_cache(maxsize=1)
def _implementation():
    # A code-only deploy can change eligibility, calculations or the schema.
    digest = hashlib.sha256()
    for module in sorted(Path(__file__).parent.glob("*.py")):
        digest.update(module.name.encode())
        digest.update(hashlib.sha256(module.read_bytes()).digest())
    return digest.hexdigest()


def key(version):
    path, stamp, registry = version
    # A journal head alone misses re-resolutions and corrections. Only reuse
    # the exact checkpointed DB. A WAL or a moved staged DB takes the slow path.
    if stamp[1] is not None:
        return None
    return _digest([_implementation(), str(path), stamp[0], sorted(registry)])


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _pack_books(data):
    # Store labels once. Keep the public representation and ordering unchanged.
    labels = {}
    for book in ("buys", "holdings"):
        for row in data[book][2]:
            # SQL holdings is a GROUP_CONCAT string (including embedded commas).
            # Tokenize for storage only; never infer a fund count from its parts.
            parts = row["funds"].split(",") if book == "holdings" else row["funds"]
            row["funds"] = [labels.setdefault(name, len(labels)) for name in parts]
    data["book_labels"] = list(labels)


def _unpack_books(data):
    labels = data.pop("book_labels")
    if not isinstance(labels, list) or not all(isinstance(s, str) for s in labels):
        raise ValueError("Invalid book labels")
    for book in ("buys", "holdings"):
        for row in data[book][2]:
            ids = row["funds"]
            if (not isinstance(ids, list) or (book == "buys" and len(ids) != row["n_funds"])
                    or not all(type(i) is int and 0 <= i < len(labels) for i in ids)):
                raise ValueError("Invalid book references")
            parts = [labels[i] for i in ids]
            row["funds"] = ",".join(parts) if book == "holdings" else parts


def read(directory, version):
    path = Path(directory) / FILE
    try:
        expected = key(version)
        if expected is None:
            return None
        doc = read_cache(path, stamp=snapshot_stamp(path))
        data = doc["data"]
        if (data["key"] != expected or doc["sha256"] != _digest(data)
                or database_stamp(version[0]) != version[1]):
            return None
        for book in ("buys", "holdings"):
            period, count, rows = data[book]
            if not isinstance(period, str) or type(count) is not int or not isinstance(rows, list):
                return None
        items, latest, gate = data["discovery"]
        quality = data["quality"]
        trust = data["trust"]
        if (not isinstance(items, list) or not isinstance(gate, dict)
                or data["buys"][:2] != data["holdings"][:2]
                or not isinstance(data["funds"], list)
                or not isinstance(trust["rows"], list) or len(trust["rows"]) > 250
                or not {"data_as_of", "latest_13f_quarter"} <= trust.keys()
                or gate["current_quarter"] != data["buys"][0]
                or quality["quality_gate"] != gate
                or not isinstance(quality["warnings"], list)
                or not isinstance(data["stocks"], list) or len(data["stocks"]) > 300
                or latest not in (None, gate["current_quarter"])
                or not isinstance(data["coverage"].get("per_fund"), list)):
            return None
        _unpack_books(data)
        return data
    except (OSError, KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
        return None


def publish(db_path, directory):
    from .api import create_app
    from .registry import active_ciks
    path = Path(db_path).resolve()
    version = path, database_stamp(path), frozenset(active_ciks())
    identity = key(version)
    if identity is None:
        raise ValueError("Market database not checkpointed")
    if read(directory, version) is not None:
        return
    app = create_app(str(path))
    data = {"key": identity, **app.extensions["build_market_projection"](version)}
    _pack_books(data)
    doc = {"data": data, "sha256": _digest(data)}
    if len(json.dumps(doc)) > MAX_BYTES or database_stamp(path) != version[1]:
        raise ValueError("Market snapshot changed or too large")
    atomic_json(Path(directory) / FILE, doc)
    if read(directory, version) is None:
        raise ValueError("Published market snapshot could not be verified")


def publish_optional(db_path, directory):
    try:
        publish(db_path, directory)
    except Exception as exc:
        # Never roll back valid Watch history for an optional accelerator.
        logging.getLogger(__name__).warning("Market projection skipped (%s)", type(exc).__name__)
