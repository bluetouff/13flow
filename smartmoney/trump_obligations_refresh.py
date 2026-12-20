"""Bounded USAspending-only reconstruction from the current verified award list."""
from __future__ import annotations

import json
import math
import re
import time
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import requests

from . import trump_evidence as evidence, trump_obligations as history, trump_spending_pause as pause
from .confluence_cache import database_stamp, snapshot_stamp
from .confluence_checkpoint import ConfluencePending, atomic_json
from .trump import read_panel
from .trump_anomaly import WEEKS

BATCH = 40
FIELDS = ["Award ID", "Mod", "Action Date", "Transaction Amount", "Recipient UEI"]


class Unreconciled(ValueError):
    """A dated award changed or cannot be reconciled. Keep unrelated awards usable."""


def _verified(award, through, actions):
    try:
        return history.verify(award, through, sorted(actions))
    except ValueError as exc:
        raise Unreconciled("Unverified award actions") from exc


def _action(day, mod, value):
    if isinstance(value, str):
        value = evidence.decimal(value, signed=True)
    if (type(value) not in (int, Decimal) or not Decimal(value).is_finite()
            or not -16 <= Decimal(value).as_tuple().exponent <= 20 or not isinstance(mod, str)):
        raise ValueError("Invalid obligation")
    return [evidence.day(day), mod, format(Decimal(value), "f")]


def _page(doc, limit):
    meta, rows = doc["page_metadata"], doc["results"]
    if (type(meta["page"]) is not int or meta["page"] != 1 or type(meta["hasNext"]) is not bool
            or meta.get("hasPrevious", False) is not False or (not meta["hasNext"] and meta.get("next") is not None)
            or not isinstance(rows, list) or len(rows) > limit or (meta["hasNext"] and len(rows) != limit)):
        raise ValueError("Invalid federal transaction page")
    return rows, meta["hasNext"]


def single(federal, award, through):
    limit = history.MAX_ACTIONS
    rows, more = _page(federal("transactions/", {"award_id": award["id"], "page": 1, "limit": limit}), limit)
    if more:
        raise ValueError("Incomplete federal transaction page")
    _, _, number, agency, parent, parent_agency = award["id"].split("_")
    actions = []
    for row in rows:
        day, mod, usd = _action(row["action_date"], row["modification_number"], row["federal_action_obligation"])
        prefix = f"CONT_TX_{agency}_{parent_agency}_{number}_{mod}_{parent}_"
        if (award["number"] != number or not row["id"].startswith(prefix)
                or not re.fullmatch(r"[0-9]+", row["id"][len(prefix):])):
            raise ValueError("Award transaction mismatch")
        actions.append([day, mod, usd])
    return _verified(award, through, actions)


def _batch(federal, awards, through):
    # Keep each query to one complete page. Never stitch together ambiguous date ties.
    if len(awards) == 1:
        try:
            yield awards[0]["id"], single(federal, awards[0], through)
        except Unreconciled:
            yield awards[0]["id"], None
        return
    wanted = {e["id"]: e for e in awards}
    payload = {"filters": {"award_type_codes": ["A", "B", "C", "D"],
                           "award_ids": sorted({e["number"] for e in awards}),
                           "time_period": [{"start_date": min(e["date"] for e in awards), "end_date": through}]},
               "fields": FIELDS, "page": 1, "limit": 100, "sort": "Action Date", "order": "asc"}
    rows, more = _page(federal("search/spending_by_transaction/", payload), 100)
    if more:
        middle = len(awards) // 2
        yield from _batch(federal, awards[:middle], through)
        yield from _batch(federal, awards[middle:], through)
        return
    grouped = defaultdict(list)
    for row in rows:
        key = row["generated_internal_id"]
        if key not in wanted:  # A PIID alone need not uniquely identify the award.
            continue
        if row["Award ID"] != wanted[key]["number"] or row["Recipient UEI"] != wanted[key]["uei"]:
            raise ValueError("Award recipient mismatch")
        grouped[key].append(_action(row["Action Date"], row["Mod"], row["Transaction Amount"]))
    if not grouped:
        raise ValueError("No matching award in transaction search")
    for key, award in wanted.items():
        try:
            yield key, _verified(award, through, grouped[key])
        except Unreconciled:
            yield key, None


def _targets(issuers, panel):
    end = date.fromisoformat(panel["periods"][0])
    start = date.fromisoformat(panel["periods"][1]) + timedelta(days=1)
    prior = (start.replace(year=start.year - 1).isoformat(), end.replace(year=end.year - 1).isoformat())
    tasks = defaultdict(list)
    for ticker, issuer in issuers.items():
        source = issuer["contracts"]
        if not source or "ledger" in source:
            continue
        days = {date.fromisoformat(e["date"]) for e in (issuer["purchases"] or {}).get("events", ())}
        close, controls = set(), set()
        for d in days:
            close.update((d + timedelta(days=i)).isoformat() for i in range(-7, 8))
            controls.update((d - timedelta(days=i)).isoformat() for i in range(8, WEEKS * 7 + 8))
        for event in source["events"]:
            d = event["date"]
            if d in close:
                priority = 0
            elif start.isoformat() <= d <= panel["periods"][0] or prior[0] <= d <= prior[1]:
                priority = 1
            elif d in controls:
                priority = 2
            else:
                continue
            tasks[priority, ticker].append(event)
    # Finish small cohorts before starting higher-volume transaction searches.
    return sorted(tasks.items(), key=lambda item: (len(item[1]) > BATCH, item[0][0], len(item[1]), item[0][1]))


def refresh(directory, db_path, checkpoint, federal, clock, provider_pause):
    started = time.monotonic()
    work = checkpoint.directory
    day = clock.date().isoformat()
    directory = Path(directory)
    source_path, path = directory / evidence.FILE, directory / history.FILE

    def local(name, build, **kwargs):
        return build()

    db_stamp = database_stamp(db_path)
    panel = read_panel(directory, str(db_path), local)
    if not panel:
        raise ValueError("Verified comparison required")
    stamp = snapshot_stamp(source_path)
    issuers = evidence.read_snapshot(directory, local, panel["input_sha256"], panel["periods"], day)
    if not issuers:
        raise ValueError("Verified evidence required")
    histories = history.load(path, snapshot_stamp(path), issuers, panel, day) if path.exists() else {}
    tasks = _targets(issuers, panel)
    total = sum(len(events) for _, events in tasks)
    pending = [(ticker, [e for e in events if e["id"] not in histories.get(ticker, {})])
               for (_, ticker), events in tasks]
    remaining = sum(len(events) for _, events in pending)
    report = {"target": total, "reused": total - remaining, "new": 0,
              "ledgers": sum("ledger" in (r["contracts"] or {}) for r in issuers.values())}
    if not remaining:
        return report
    legacy = any(r.get("contract_review") == "collection" for r in issuers.values())
    state = pause.load(work, legacy_snapshot=source_path if legacy else None)
    if clock.timestamp() < state["until"]:
        print(pause.notice(state["until"]), flush=True)
        return {**report, "provider_paused": 1}
    rejected = 0
    size_estimate = len(json.dumps(histories))
    try:
        for ticker, events in pending:
            if not events:
                continue
            issuer = issuers[ticker]
            through = issuer["contracts"]["through"]
            print(f"{ticker} · {len(events)} historiques à vérifier", flush=True)
            size = BATCH if len(events) > BATCH else 1
            for i in range(0, len(events), size):
                batch = events[i:i + size]
                if not all(re.fullmatch(r"[A-Z0-9-]{1,60}", e["number"]) for e in batch):
                    raise ValueError("Invalid award number")
                for key, actions in _batch(federal, batch, through):
                    if actions is None:
                        rejected += 1
                        if rejected >= BATCH and report["new"] == 0:
                            raise ValueError("No verified transactions")
                        continue
                    size_estimate += len(json.dumps({key: actions}))
                    if size_estimate > 31_950_000:
                        raise ValueError("Oversized history snapshot")
                    histories.setdefault(ticker, {})[key] = actions
                    report["new"] += 1
    except provider_pause as error:
        now = math.ceil(clock.timestamp() + time.monotonic() - started)
        until = pause.defer(work, state, issuer["cik"], error.status, error.retry_after, now)
        print(str(error), pause.notice(until), flush=True)
        report["provider_paused"] = 1
    except ConfluencePending:
        report["collection_paused"] = 1
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError, requests.RequestException) as error:
        print(f"{ticker} · historique non vérifié ({type(error).__name__})", flush=True)
        report["history_error"] = 1
    if rejected:
        report["unreconciled"] = rejected
        report["history_error"] = 1
    if report["new"]:
        body = {"input_sha256": panel["input_sha256"], "periods": panel["periods"], "as_of": day,
                "issuers": {t: {"source": history.source_key(issuers[t]), "awards": awards}
                            for t, awards in histories.items()}}
        snapshot = evidence.seal(body)
        if len(json.dumps(snapshot, allow_nan=False)) > 32_000_000:
            raise ValueError("Oversized history snapshot")
        current = read_panel(directory, str(db_path), local)
        if (not current or any(current[k] != panel[k] for k in ("input_sha256", "periods"))
                or database_stamp(db_path) != db_stamp or snapshot_stamp(source_path) != stamp):
            raise ValueError("Evidence changed during reconstruction")
        atomic_json(path, snapshot)
    report["remaining"] = remaining - report["new"]
    if report["remaining"] and not (report.get("provider_paused") or report.get("collection_paused")):
        report["history_error"] = 1
    return report
