"""Private USAspending backoff, shared by every contract mode under the ingestion lock."""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from .confluence_cache import read_cache, snapshot_stamp
from .confluence_checkpoint import atomic_json
from .trump_evidence import CIK, LIMIT

FILE = "usaspending-pause-v1.json"
HOUR = 3600
DAY = 24 * HOUR
LAST_SECOND = 253402300799  # 9999-12-31 23:59:59 UTC


def _deadline(header, now):
    """Retry-After is either seconds from receipt or an absolute HTTP date."""
    if header is None:
        return 0
    value = header.strip()
    if re.fullmatch(r"[0-9]+", value):
        digits = value.lstrip("0") or "0"
        return min(LAST_SECOND, now + int(digits)) if len(digits) <= 12 else LAST_SECOND
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0, math.ceil(parsed.timestamp()))
    except (ValueError, TypeError, OSError, OverflowError, IndexError):
        # A malformed header must not cause an immediate retry or enter the journal.
        return now + DAY


def load(work, *, legacy_snapshot=None):
    path = work / FILE
    try:
        stamp = snapshot_stamp(path)
    except FileNotFoundError:
        # Older snapshots remember an interrupted company but no HTTP deadline.
        # Import their publication time once, never the date of the next restart.
        until = 0 if legacy_snapshot is None else math.ceil(snapshot_stamp(legacy_snapshot)[3] / 1e9) + HOUR
        state = {"until": until, "strikes": int(bool(until)), "recent": []}
        atomic_json(path, state)
        return state
    return read(path, stamp)


def read(path, stamp):
    """Validate an existing checkpoint without initializing one."""
    if stamp[2] > 8192:
        raise ValueError("Oversized USAspending checkpoint")
    state = read_cache(path, stamp=stamp)
    if (not isinstance(state, dict) or set(state) != {"until", "strikes", "recent"}
            or type(state["until"]) is not int or not 0 <= state["until"] <= LAST_SECOND
            or type(state["strikes"]) is not int or not 0 <= state["strikes"] <= 6
            or not isinstance(state["recent"], list) or len(state["recent"]) > LIMIT
            or not all(isinstance(n, str) and CIK.fullmatch(n) for n in state["recent"])
            or len(set(state["recent"])) != len(state["recent"])):
        raise ValueError("Invalid USAspending checkpoint")
    return state


def remember(work, state, number):
    """Move a manual attempt to the back even if validation fails locally."""
    recent = [n for n in state["recent"] if n != number] + [number]
    atomic_json(work / FILE, {**state, "recent": recent[-LIMIT:]})


def defer(work, state, number, status, retry_after, now):
    # These are local safety floors. Never shorten a longer provider deadline.
    strikes = 1 if now >= state["until"] + DAY else min(6, state["strikes"] + 1)
    floor = {403: DAY, 429: 6 * HOUR}.get(status, HOUR)
    delay = min(DAY, floor * 2 ** (strikes - 1))
    until = max(state["until"], now + delay, _deadline(retry_after, now))
    updated = {**state, "until": until, "strikes": strikes}
    if number is None:  # Direct federal recipients have no 13F issuer to rotate.
        atomic_json(work / FILE, updated)
    else:
        remember(work, updated, number)
    return until


def notice(until):
    date = datetime.fromtimestamp(until, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return f"USAspending en pause. Aucune reprise avant le {date}."
