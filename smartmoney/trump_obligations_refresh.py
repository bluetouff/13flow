"""Bounded USAspending-only reconstruction from the current verified award list."""
from __future__ import annotations

import json
import math
import re
import time
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

import requests

from . import trump_evidence as evidence, trump_obligations as history, trump_spending_pause as pause
from .confluence_cache import database_stamp, read_cache, snapshot_stamp
from .confluence_checkpoint import ConfluencePending, atomic_json
from .trump import read_panel
from .trump_anomaly import WEEKS
from .trump_obligations import Reason, Rejected

BATCH = 40
DEFERRED = "obligations-deferred-v1.json"
REJECTIONS = "obligations-rejections-v1.json"
MAX_EMPTY_PAGES = 3
MAX_EXACT_LOOKUPS = 2
MAX_SPLIT_CHECKS = 2
# DFARS PGI 204.606 assigns 14 to FMS and 16 to non-FMS on split DoD awards.
DOD = "9700"
DOD_SPLIT_TRANSACTIONS = {"14", "16"}
RECIPIENT_CHECKS = {Reason.RECIPIENT.name, Reason.RECIPIENT_MISSING.name, Reason.RECIPIENT_UNCONFIRMED.name}
FIELDS = ["Award ID", "Mod", "Action Date", "Transaction Amount", "Recipient UEI"]
AWARD_NUMBER = re.compile(r"[A-Z0-9-]{1,60}")


def _action(day, mod, value):
    if not isinstance(mod, str) or not history.MOD.fullmatch(mod):
        raise Rejected(Reason.MODIFICATION)
    try:
        evidence.day(day)
    except ValueError:
        raise Rejected(Reason.DATE) from None
    try:
        if isinstance(value, str):
            value = evidence.decimal(value, signed=True)
    except ValueError:
        raise Rejected(Reason.AMOUNT) from None
    if (type(value) not in (int, Decimal) or not Decimal(value).is_finite()
            or not -16 <= Decimal(value).as_tuple().exponent <= 20):
        raise Rejected(Reason.AMOUNT)
    return [day, mod, format(Decimal(value), "f")]


class InvalidPage(ValueError):
    """A source-level failure, distinct from an individual award rejection."""


class UnattributablePage(InvalidPage):
    """A transaction has no usable full award ID."""


def _page(doc, limit):
    meta, rows = doc.get("page_metadata"), doc.get("results")
    if (not isinstance(meta, dict) or type(meta.get("page")) is not int or meta["page"] != 1
            or type(meta.get("hasNext")) is not bool
            or meta.get("hasPrevious", False) is not False or (not meta["hasNext"] and meta.get("next") is not None)
            or not isinstance(rows, list) or len(rows) > limit or (meta["hasNext"] and len(rows) != limit)):
        raise InvalidPage("Invalid federal transaction page")
    return rows, meta["hasNext"]


def _action_order(action):
    day, mod, _ = action
    return day, bool(mod.strip("0")), mod


def _split_actions(award, through, records):
    """Reconstruct only the split expressly described by DFARS PGI 204.606."""
    parts = defaultdict(dict)
    with localcontext() as ctx:
        ctx.prec = 60
        for (day, mod, value), transaction in records:
            if transaction not in DOD_SPLIT_TRANSACTIONS or transaction in parts[day, mod]:
                raise Rejected(Reason.MULTIPLE_ORIGINALS)
            try:
                usd = evidence.decimal(value, signed=True)
            except ValueError:
                raise Rejected(Reason.AMOUNT) from None
            if usd != usd.quantize(Decimal("0.01")):
                raise Rejected(Reason.PRECISION)
            parts[day, mod][transaction] = usd
        bases = [(day, amounts) for (day, mod), amounts in parts.items() if not mod.strip("0")]
        if (len(bases) != 1 or bases[0][0] != award["date"]
                or set(bases[0][1]) != DOD_SPLIT_TRANSACTIONS):
            raise Rejected(Reason.MULTIPLE_ORIGINALS)
        actions = [[day, mod, format(sum(amounts.values()), "f")] for (day, mod), amounts in parts.items()]
    return history.verify(award, through, sorted(actions, key=_action_order))


def single(federal, award, through, *, confirm_split=False):
    try:
        _, _, number, agency, parent, parent_agency = award["id"].split("_")
    except ValueError:
        raise Rejected(Reason.AWARD_ID) from None
    if award["number"] != number:
        raise Rejected(Reason.NUMBER_MISMATCH)
    limit = history.MAX_ACTIONS
    result = federal("transactions/", {"award_id": award["id"], "page": 1, "limit": limit})
    rows, more = _page(result, limit)
    if more:
        raise Rejected(Reason.TOO_MANY)
    records = []
    for row in rows:
        if not isinstance(row, dict):
            raise Rejected(Reason.ROW)
        day, mod, usd = _action(row.get("action_date"), row.get("modification_number"),
                                row.get("federal_action_obligation"))
        prefix = f"CONT_TX_{agency}_{parent_agency}_{number}_{mod}_{parent}_"
        key = row.get("id")
        if not isinstance(key, str) or not key.startswith(prefix) or not re.fullmatch(r"[0-9]+", key[len(prefix):]):
            raise Rejected(Reason.TRANSACTION_ID)
        records.append(([day, mod, usd], key[len(prefix):]))
    actions = sorted((action for action, _ in records), key=_action_order)
    try:
        verified = history.verify(award, through, actions)
    except Rejected as error:
        if not (confirm_split and agency == DOD and error.reason is Reason.MULTIPLE_ORIGINALS):
            raise
        verified = _split_actions(award, through, records)
    if not confirm_split:
        return verified
    # The exact-ID endpoint has transaction IDs but no UEIs. The search must
    # return all the same rows, bound to the full award ID and expected UEI.
    grouped, invalid, more, _ = _search(federal, [award], through, exact=True)
    if award["id"] in invalid:
        raise Rejected(invalid[award["id"]])
    matched = grouped[award["id"]]
    if more or _action_counts(actions) != _action_counts(matched):
        raise Rejected(Reason.SPLIT_UNCONFIRMED)
    return verified


def _action_counts(actions):
    return Counter((day, mod, Decimal(usd)) for day, mod, usd in actions)


def _search(federal, awards, through, *, exact=False):
    wanted = {e["id"]: e for e in awards}
    numbers = {e["number"] for e in awards}
    payload = {"filters": {"award_type_codes": ["A", "B", "C", "D"],
                           "award_ids": sorted(f'"{number}"' if exact else number for number in numbers),
                           "time_period": [{"start_date": min(e["date"] for e in awards), "end_date": through}]},
               "fields": FIELDS, "page": 1, "limit": 100, "sort": "Action Date", "order": "asc"}
    rows, more = _page(federal("search/spending_by_transaction/", payload), 100)
    grouped = defaultdict(list)
    invalid = {}
    for row in rows:
        key = row.get("generated_internal_id") if isinstance(row, dict) else None
        if not isinstance(key, str) or not evidence.AWARD.fullmatch(key):
            raise UnattributablePage("Unattributable award transaction")
        if key not in wanted:  # A PIID alone need not uniquely identify the award.
            continue
        try:
            if row.get("Award ID") in (None, ""):
                raise Rejected(Reason.NUMBER_MISSING)
            if row.get("Award ID") != wanted[key]["number"]:
                raise Rejected(Reason.NUMBER_MISMATCH)
            if row.get("Recipient UEI") in (None, ""):
                raise Rejected(Reason.RECIPIENT_MISSING)
            if row.get("Recipient UEI") != wanted[key]["uei"]:
                raise Rejected(Reason.RECIPIENT)
            grouped[key].append(_action(row.get("Action Date"), row.get("Mod"), row.get("Transaction Amount")))
        except Rejected as error:
            # A matching amount on the other rows cannot validate a partial or misattributed history.
            invalid.setdefault(key, error.reason)
    return grouped, invalid, more, bool(rows)


def _pages(federal, awards, through, *, allow_fallback=True, confirm_split=False, recipient_checks=frozenset()):
    # Keep each query to one complete page. Never stitch together ambiguous date ties.
    if len(awards) == 1 and awards[0]["id"] not in recipient_checks:
        try:
            result = single(federal, awards[0], through, confirm_split=confirm_split)
        except Rejected as error:
            result = error.reason
        yield {awards[0]["id"]: result}
        return
    grouped, invalid, more, has_rows = _search(federal, awards, through, exact=len(awards) == 1)
    if more:
        # A later split must not erase a mismatch already seen for this exact ID.
        if invalid:
            yield invalid
        if len(awards) == 1:
            if not invalid:
                yield {awards[0]["id"]: Reason.RECIPIENT_UNCONFIRMED}
            return
        middle = len(awards) // 2
        for half in (awards[:middle], awards[middle:]):
            clean = [e for e in half if e["id"] not in invalid]
            if clean:
                yield from _pages(federal, clean, through, allow_fallback=len(half) <= MAX_EXACT_LOOKUPS,
                                  recipient_checks=recipient_checks)
        return
    if allow_fallback and not grouped and not invalid and 1 < len(awards) <= MAX_EXACT_LOOKUPS:
        # Keep the exact-ID fallback for small searches only. Never turn
        # an empty 40-award search into 40 individual requests.
        yield {}
        for award in awards:
            yield from _pages(federal, [award], through, recipient_checks=recipient_checks)
        return
    results = {}
    for award in awards:
        key = award["id"]
        try:
            if key in invalid:
                results[key] = invalid[key]
            elif key not in grouped:
                if key in recipient_checks:
                    results[key] = Reason.RECIPIENT_UNCONFIRMED
                else:
                    results[key] = Reason.NO_MATCH if has_rows else Reason.EMPTY_SEARCH
            else:
                results[key] = history.verify(award, through, sorted(grouped[key], key=_action_order))
        except Rejected as error:
            results[key] = error.reason
    yield results


def _batch(federal, awards, through, *, check_page=None, reasons=None, confirm_split=False,
           recipient_checks=frozenset()):
    if reasons is None:
        reasons = {}
    valid = []
    for award in awards:
        if AWARD_NUMBER.fullmatch(award["number"]):
            valid.append(award)
        else:
            reasons[award["id"]] = Reason.AWARD_NUMBER
            yield award["id"], None
    if not valid:
        return
    for page in _pages(federal, valid, through, confirm_split=confirm_split, recipient_checks=recipient_checks):
        checked = {}
        for key, result in page.items():
            if isinstance(result, Reason):
                reasons[key] = result
                result = None
            checked[key] = result
            yield key, result
        if check_page is not None:
            check_page(checked)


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


def _deferred(path, now):
    """Private retry deadlines only. This file can never supply an amount."""
    try:
        stamp = snapshot_stamp(path)
    except FileNotFoundError:
        return {}
    doc = read_cache(path, stamp=stamp)
    entries = doc["data"]
    if (not isinstance(entries, dict) or doc != evidence.seal(entries)
            or not all(re.fullmatch(r"[a-f0-9]{64}", key) and type(until) is int
                       and 0 <= until <= pause.LAST_SECOND for key, until in entries.items())):
        raise ValueError("Invalid history retry checkpoint")
    return {key: until for key, until in entries.items() if until > now}


def _retry_key(issuer, event):
    return evidence.seal([issuer["cik"], issuer["contracts"]["through"], event])["sha256"]


def _rejections(path):
    """Last observed reason by exact retry key. Never a source of retry deadlines."""
    try:
        stamp = snapshot_stamp(path)
    except FileNotFoundError:
        return {}
    doc = read_cache(path, stamp=stamp)
    entries = doc["data"]
    if not isinstance(entries, dict) or doc != evidence.seal(entries):
        raise ValueError("Invalid history diagnostics")
    for key, entry in entries.items():
        if (not re.fullmatch(r"[a-f0-9]{64}", key) or not isinstance(entry, list) or len(entry) != 2
                or type(entry[0]) is not int or not 0 < entry[0] <= pause.LAST_SECOND
                or not isinstance(entry[1], str) or entry[1] not in Reason.__members__):
            raise ValueError("Invalid history diagnostic entry")
    return entries


def _record_rejections(path, tasks, issuers, histories, deferred, rejected):
    previous = _rejections(path)
    if not previous and not rejected:
        return
    records = {}
    for (_, ticker), events in tasks:
        for event in events:
            if event["id"] in histories.get(ticker, {}):
                continue
            key = _retry_key(issuers[ticker], event)
            if key in rejected:
                records[key] = [deferred[key], rejected[key].name]
            elif key in previous:
                records[key] = previous[key]
    if records != previous:
        atomic_json(path, evidence.seal(records))


def _prioritize_split_checks(pending, issuers, previous, deadlines, now):
    """Reserve at most two targeted confirmations from the last recorded rejections."""
    split_checks, regular = [], []
    for tail, ticker, events, size in pending:
        ordinary = []
        for event in events:
            parts = event["id"].split("_")
            if len(split_checks) < MAX_SPLIT_CHECKS and len(parts) == 6 and parts[3] == DOD:
                key = _retry_key(issuers[ticker], event)
                record = previous.get(key)
                if (record and record[0] <= now and deadlines.get(key, record[0]) == record[0]
                        and record[1] == Reason.MULTIPLE_ORIGINALS.name):
                    split_checks.append((tail, ticker, [event], 1, True))
                    continue
            ordinary.append(event)
        regular.append((tail, ticker, ordinary, size, False))
    return split_checks + regular


def refresh(directory, db_path, checkpoint, federal, clock, provider_pause, *, excluded=None, min_reused=0):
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
    issuers, source_panel = evidence.writer_sources(directory, db_path, local, panel, day, history_only=True)
    saved = snapshot_stamp(path) if path.exists() else None
    # On a revalidated panel the source cohort did not roll over. A mismatch
    # here is not a request to rebuild the archive under the new 13F digest.
    revalidated = source_panel["input_sha256"] != panel["input_sha256"]
    histories = history.load(path, saved, issuers, source_panel, day, preserve=revalidated) if saved else {}
    tasks = _targets(issuers, panel)
    total = sum(len(events) for _, events in tasks)
    # Process-local exclusions survive slice boundaries. A separate private
    # deadline also protects restarts with the same issuer, cutoff and award.
    deadlines = _deferred(work / DEFERRED, -1)
    deferred = {key: until for key, until in deadlines.items() if until > clock.timestamp()}
    newly_rejected = {}
    skipped = 0
    if excluded is None:
        excluded = set()
    scope = stamp, panel["input_sha256"], tuple(panel["periods"])
    pending = []
    reused = rejected = 0
    for (priority, ticker), events in tasks:
        todo = []
        for event in events:
            key = event["id"]
            if key in histories.get(ticker, {}):
                reused += 1
            elif (scope, ticker, key) in excluded:
                rejected += 1
            elif deferred and _retry_key(issuers[ticker], event) in deferred:
                skipped += 1
            else:
                todo.append(event)
        # Keep purchase windows first. On resume, work through larger outstanding
        # cohorts before the small tails of previously processed cohorts.
        tail = priority != 0 and len(todo) <= BATCH < len(events)
        pending.append((tail, ticker, todo, BATCH if len(events) > BATCH else 1))
    pending.sort(key=lambda item: item[0])
    if reused < min_reused:
        raise SystemExit(f"Reprise refusée : {reused} historiques réutilisables sur {min_reused} exigés. Aucun appel fournisseur.")
    if min_reused:
        print(f"Reprise · {reused} historiques vérifiés réutilisés, sans nouvel appel pour ces contrats.", flush=True)
    remaining = total - reused
    report = {"target": total, "reused": reused, "new": 0,
              "ledgers": sum("ledger" in (r["contracts"] or {}) for r in issuers.values())}
    if skipped:
        report["deferred"] = skipped
    if not remaining:
        return report
    legacy = any(r.get("contract_review") == "collection" for r in issuers.values())
    state = pause.load(work, legacy_snapshot=source_path if legacy else None)
    if clock.timestamp() < state["until"]:
        print(pause.notice(state["until"]), flush=True)
        return {**report, "provider_paused": 1}
    try:
        previous = _rejections(work / REJECTIONS)
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        previous = {}
    if previous:
        pending = _prioritize_split_checks(pending, issuers, previous, deadlines, clock.timestamp())
    else:
        pending = [(*item, False) for item in pending]
    empty_pages = 0

    def check_page(page):
        nonlocal empty_pages
        empty_pages = 0 if any(page.values()) else empty_pages + 1
        if empty_pages >= MAX_EMPTY_PAGES:
            raise InvalidPage("Repeated unusable transaction pages")

    size_estimate = len(json.dumps(histories))
    try:
        for _, ticker, events, size, confirm_split in pending:
            if not events:
                continue
            issuer = issuers[ticker]
            through = issuer["contracts"]["through"]
            print(f"{ticker} · {len(events)} historiques à vérifier", flush=True)
            before = rejected
            for i in range(0, len(events), size):
                batch = events[i:i + size]
                by_id = {e["id"]: e for e in batch}
                reasons = {}
                recipient_checks = set()
                if previous:
                    for event in batch:
                        record = previous.get(_retry_key(issuer, event))
                        if record and record[1] in RECIPIENT_CHECKS:
                            recipient_checks.add(event["id"])
                for key, actions in _batch(federal, batch, through, check_page=check_page,
                                           reasons=reasons, confirm_split=confirm_split,
                                           recipient_checks=recipient_checks):
                    if actions is None:
                        newly_rejected[_retry_key(issuer, by_id[key])] = reasons[key]
                        excluded.add((scope, ticker, key))
                        rejected += 1
                        continue
                    size_estimate += len(json.dumps({key: actions}))
                    if size_estimate > 31_950_000:
                        raise ValueError("Oversized history snapshot")
                    histories.setdefault(ticker, {})[key] = actions
                    report["new"] += 1
            if rejected > before:
                print(f"{ticker} · {rejected - before} historiques isolés (non vérifiés)", flush=True)
    except (provider_pause, InvalidPage) as error:
        if isinstance(error, InvalidPage):
            status = retry_after = None
            if isinstance(error, UnattributablePage):
                reason = "Transaction sans identifiant de contrat exploitable."
            elif empty_pages >= MAX_EMPTY_PAGES:
                reason = "Réponses successives sans historique vérifiable."
            else:
                reason = "Pagination des transactions incohérente."
            message = f"Pause locale · {reason}"
        else:
            status, retry_after, message = error.status, error.retry_after, str(error)
        now = math.ceil(clock.timestamp() + time.monotonic() - started)
        until = pause.defer(work, state, issuer["cik"], status, retry_after, now)
        print(message, pause.notice(until), flush=True)
        report["provider_paused"] = 1
    except ConfluencePending:
        report["collection_paused"] = 1
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError, requests.RequestException) as error:
        print(f"{ticker} · historique non vérifié ({type(error).__name__})", flush=True)
        report["history_error"] = 1
    if rejected:
        report["unreconciled"] = rejected
    if newly_rejected:
        report["rejection_reasons"] = dict(Counter(reason.name for reason in newly_rejected.values()))
        until = math.ceil(clock.timestamp() + time.monotonic() - started) + pause.DAY
        deferred.update(dict.fromkeys(newly_rejected, until))
        atomic_json(work / DEFERRED, evidence.seal(deferred))
        print(f"Historiques écartés pour 24 h · {len(newly_rejected)}", flush=True)
    if report["new"]:
        body = {**source_panel, "as_of": day,
                "issuers": {t: {"source": history.source_key(issuers[t]), "awards": awards}
                            for t, awards in histories.items()}}
        snapshot = evidence.seal(body)
        if len(json.dumps(snapshot, allow_nan=False)) > 32_000_000:
            raise ValueError("Oversized history snapshot")
        current = read_panel(directory, str(db_path), local)
        if (not current or any(current[k] != panel[k] for k in ("input_sha256", "periods"))
                or database_stamp(db_path) != db_stamp or snapshot_stamp(source_path) != stamp
                or (snapshot_stamp(path) if path.exists() else None) != saved):
            raise ValueError("Evidence changed during reconstruction")
        atomic_json(path, snapshot)
    if newly_rejected or report["new"]:
        # A damaged diagnostic file cannot disable backoff or discard verified work.
        try:
            _record_rejections(work / REJECTIONS, tasks, issuers, histories, deferred, newly_rejected)
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            report["diagnostic_error"] = 1
            print("Motifs de rejet non enregistrés. Vérifier le fichier privé.", flush=True)
    report["remaining"] = remaining - report["new"]
    if report["remaining"] and not (report.get("provider_paused") or report.get("collection_paused")):
        report["history_error"] = 1
    return report
