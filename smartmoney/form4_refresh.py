"""Refresh supplemental issuer Form 4 evidence in resumable SEC work slices."""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import re
import stat
import sqlite3
from zoneinfo import ZoneInfo

import requests
from defusedxml.common import DefusedXmlException

from .annual_financials import ACCESSION, CIK, SYMBOL, calendar_day
from .annual_financials_refresh import SEC_DATA, SEC_TICKERS, SUBMISSION_FILE, ticker_index
from .confluence_checkpoint import ConfluenceCheckpoint, ConfluencePending, atomic_json
from .db import Store
from .edgar import RateLimiter
from .form4_identity import (
    SYSCO_CIK, SYSCO_CLOSE, SYSCO_CUSIP, schedule_proof, share_support, sysco_successor,
)
from .form4_insights import CACHE_DIR, MAX_SNAPSHOT_BYTES, MAX_TRADES, _sec, read_json
from .form4_reviewed import QUARTER, REVIEWED, reviewed_books, reviewed_issuer
from .form4_stock_notes import CASES
from .form4_transactions import reviewed_purchases
from .relative_forms import Filings
from .relative_profiles import prepare as prepare_relative
from .forms4 import Form4Client, _MAX_XML_BYTES
from .quality import quality_gate_report
from .registry import active_ciks
from .trump_evidence_refresh import _raw
from .trump_identity import issuer_key


_RECHECK = timedelta(days=2)
_RETRY = timedelta(hours=12)
_COOLDOWN = timedelta(hours=1)
_SHARDS = 8
_FILINGS = 400
_FIELDS = ("accessionNumber", "filingDate", "form", "primaryDocument")
_13F_CLASS = re.compile(r"(?:COM(?:MON)?(?: STOCK)? |CAP STK )?CL(?:ASS)? ([A-Z0-9])(?: COM| NEW)?")


def _universe(conn):
    """Track equity symbols from the two latest 13F quarters, regardless of buying activity."""
    groups = defaultdict(set)
    for symbol, cusip, name, title in conn.execute("""
        SELECT DISTINCT UPPER(h.ticker), h.cusip, h.issuer, h.title_of_class
        FROM holdings h JOIN latest_filings f USING(accession)
        WHERE f.report_date IN (SELECT DISTINCT report_date FROM latest_filings
                                ORDER BY report_date DESC LIMIT 2)
          AND h.ticker_confidence >= .95 AND h.put_call = '' AND h.sh_prn_type = 'SH'
    """):
        if isinstance(symbol, str) and SYMBOL.fullmatch(symbol) and any(c.isalnum() for c in symbol):
            class_match = _13F_CLASS.fullmatch(" ".join(title.upper().split())) if isinstance(title, str) else None
            groups[symbol].add((cusip, issuer_key(name) if isinstance(name, str) else "",
                                class_match[1].lower() if class_match else ""))
    return groups


def _entries(block, first, today):
    columns = [block[name] for name in _FIELDS]
    if not all(isinstance(column, list) for column in columns):
        raise ValueError("Invalid ownership submissions")
    for accession, filed, form, doc in zip(*columns, strict=True):
        if form in {"4", "4/A"} and first <= calendar_day(filed) <= today:
            if not ACCESSION.fullmatch(accession):
                raise ValueError("Invalid ownership accession")
            Form4Client._ownership_filename(doc)
            yield accession, filed, form, doc


def _issuer(sec, symbol, cik, cusip, names, share_class, today, *, support=None, own=None, audit=None,
            relative=False, reviews=None, listing=None):
    first = today - timedelta(days=90 if relative else 89)
    base = SEC_DATA + "/submissions/"
    data = sec(f"{base}CIK{cik}.json", limit=8_000_000)
    if str(data["cik"]).zfill(10) != cik or not isinstance(data["tickers"], list):
        raise ValueError("Unverified ownership issuer")
    known = CASES.get(symbol)
    if symbol == "SYY" and cik == SYSCO_CIK and sysco_successor(data, cusip, today):
        if audit is None:
            return "identity_review", ()
        audit.update(successor_from=SYSCO_CLOSE, succession="0001104659-26-137625",
                     security="0001140361-26-048879")
        share_class = "common"
    elif symbol not in data["tickers"] or (symbol == "SYY" and cik == SYSCO_CIK and cusip != SYSCO_CUSIP):
        return "identity_review", ()
    elif reviews is not None and symbol in REVIEWED:
        # A name match must not override a disputed class, identifier or dated proof.
        binding = reviewed_issuer(symbol, cik, cusip, data, today, sec, own, reviews.get(symbol))
        if not binding or audit is None:
            return "identity_review", ()
        audit.update(binding=binding, multiple_listings=set(data["tickers"]) != {symbol})
        share_class = "common"
    elif known and (known["cik"], known["cusip"]) == (cik, cusip):
        share_class = known["security_class"]
    elif issuer_key(data["name"]) in names and (share_class or set(data["tickers"]) == {symbol}):
        share_class = share_class or "common"
    else:
        if (support is None or support.cusip != cusip or own is None or audit is None
                or (share_class and support.label != share_class)):
            return "identity_review", ()
        proof = schedule_proof(data["filings"]["recent"], cik, support, today, sec, own)
        if not proof:
            return "identity_review", ()
        audit.update(schedule=proof, multiple_listings=set(data["tickers"]) != {symbol})
        share_class = support.label
    filings = data["filings"]
    older = [part["name"] for part in filings["files"] if calendar_day(part["filingTo"]) >= first]
    if len(older) > _SHARDS:
        return "history_review", ()
    blocks = [filings["recent"]]
    for name in older:
        if not SUBMISSION_FILE.fullmatch(name) or not name.startswith(f"CIK{cik}-"):
            raise ValueError("Invalid ownership submissions shard")
        blocks.append(sec(base + name, limit=8_000_000))
    if listing is not None:
        listing.update(blocks=blocks, files=filings["files"])
    entries = {}
    for block in blocks:
        for row in _entries(block, first, today):
            if entries.setdefault(row[0], row) != row:
                raise ValueError("Conflicting ownership filing metadata")
    if len(entries) > _FILINGS:
        return "history_review", ()
    return share_class, tuple(sorted(entries.values(), key=lambda row: (row[1], row[0]), reverse=True))


def _xml(cik, entry, sec, shared, own):
    accession, _, _, doc = entry
    own_path = own._filing_cache_path(cik, accession)
    if (xml := own._read_filing_cache(own_path)) is not None:
        return xml, None
    if (xml := shared._read_filing_cache(shared._filing_cache_path(cik, accession))) is not None:
        return xml, None
    xml = sec(_sec(cik, accession, Form4Client._ownership_filename(doc)), limit=_MAX_XML_BYTES, raw=True)
    return xml, own_path


def _gap(coverage, snapshot, first):
    identity = "|".join((snapshot["cik"], snapshot["symbol"], snapshot["cusip"], snapshot["activity"]["class"]))
    last = max(coverage.get("archive", ""), coverage.get(identity, ""))
    if not last or (start := calendar_day(last) + timedelta(days=1)) >= first:
        return None
    return identity, start


def _history_priority(directory, coverage, incomplete, eligible, attempted):
    """Revisit a published gap once, without accelerating other review cases."""
    priority = {}
    for symbol in incomplete.keys() & eligible.keys():
        old = read_json(directory / f"{symbol}.json", MAX_SNAPSHOT_BYTES)
        try:
            if (not old or old["symbol"] != symbol or old["as_of"] != incomplete[symbol]
                    or (old["cik"], old["cusip"]) != eligible[symbol][:2]):
                continue
            gap = _gap(coverage, old, calendar_day(old["as_of"]) - timedelta(days=90))
            if gap and attempted.get(symbol) != gap[1].isoformat():
                priority[symbol] = gap[1].isoformat()
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
    return priority


def _history(gap, listing, snapshot, first, meta, sec, documents, save):
    """Reconcile the missing filing interval without extending any live signal window."""
    from .unusual_refresh import START

    identity, start = gap
    cik, symbol = snapshot["cik"], snapshot["symbol"]
    cls = snapshot["activity"]["class"]
    files = listing["files"]
    blocks = list(listing["blocks"])
    if not isinstance(files, list):
        raise ValueError("Incomplete ownership history index")
    for part in files:
        if start <= calendar_day(part["filingTo"]) < first:
            name = part["name"]
            if len(blocks) > _SHARDS or not SUBMISSION_FILE.fullmatch(name) or not name.startswith(f"CIK{cik}-"):
                raise ValueError("Unresolved ownership history shard")
            blocks.append(sec(SEC_DATA + "/submissions/" + name, limit=8_000_000))
    recent = {row[0] for row in meta}
    entries = {}
    end = first - timedelta(days=1)
    for block in blocks:
        if not block["form"] or not all(isinstance(s, str) and s and s == s.strip() for s in block["form"]):
            raise ValueError("Incomplete ownership form index")
        for row in _entries(block, start, end):
            if (row[2] != "4" or row[0] in recent or entries.setdefault(row[0], row) != row
                    or len(entries) + len(recent) > _FILINGS):
                raise ValueError("Unresolved ownership history")
    # A trade can precede its filing (including the last day of the SEC archive).
    prior = Filings(end, snapshot.get("review", {}).get("successor_from"))
    prior.first = calendar_day(START)
    reviewed_purchases(documents(entries.values()), cik=cik, symbol=symbol, security_class=cls,
                       as_of=end, save=save, relative=prior, historical=True)
    if prior.result()["status"] == "review" or any(f["review"] for f in prior.activity):
        raise ValueError("Ambiguous ownership history")
    return dict(identity=identity, start=start.isoformat(), stop=first.isoformat(), forms=prior.activity)


def _receipt(reports):
    return [[*r[:-1], [list(p) for p in r.purchases]] for r in reports]


def _pause(error, now):
    if error.response is None or error.response.status_code not in {403, 429, 503}:
        return None
    requested = error.response.headers.get("Retry-After", "")
    earliest = now + _COOLDOWN
    try:
        stop = now + timedelta(seconds=int(requested)) if requested.isdigit() else parsedate_to_datetime(requested)
        return max(earliest, stop).astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        return earliest.isoformat()


def _prune_xml(directory, now):
    """Keep enough history for a complete ownership window, including retries."""
    cutoff = (now - timedelta(days=120)).timestamp()
    removed = 0
    with os.scandir(directory) as entries:
        for item in entries:
            if re.fullmatch(r"[0-9]{10}-[0-9]{10}-[0-9]{2}-[0-9]{6}\.json", item.name):
                info = item.stat(follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                    os.unlink(item.path)
                    removed += 1
                    if removed >= 1000:
                        break
    return removed


def refresh(directory, universe, *, now, sec, shared, own, limit, support=None, relative=False, reviews=None):
    today = now.astimezone(ZoneInfo("America/New_York")).date()
    state_path = directory / "_queue.json"
    state = read_json(state_path, 2_000_000)
    if not isinstance(state, dict):
        state = {}
    attempts = state.get("attempts", {})
    if not isinstance(attempts, dict):
        attempts = {}
    paused = state.get("pause_until", "")
    if isinstance(paused, str) and paused > now.isoformat():
        return Counter(provider_paused=1, scope=len(universe))
    if state.get("index_day") == today.isoformat() and isinstance(state.get("index"), dict):
        index = state["index"]
    else:
        try:
            index = ticker_index(sec(SEC_TICKERS, limit=4_000_000))
        except requests.HTTPError as error:
            if pause_until := _pause(error, now):
                atomic_json(state_path, {**state, "pause_until": pause_until})
                return Counter(provider_paused=1, scope=len(universe))
            raise
        state.update(index_day=today.isoformat(), index=index)
    support = support or {}
    supported_classes = Counter((index[s], item.label) for s, item in support.items() if s in index)
    eligible = {}
    class_count = Counter()
    for symbol, securities in universe.items():
        ids = {cusip for cusip, _, _ in securities}
        if symbol in index and len(ids) == 1:
            cusip, = ids
            if isinstance(cusip, str) and re.fullmatch(r"[A-Z0-9]{9}", cusip):
                classes = {label for _, _, label in securities if label}
                class_count.update((index[symbol], label) for label in classes)
                eligible[symbol] = index[symbol], cusip, {name for _, name, _ in securities if name}, classes
    attempts = {symbol: when for symbol, when in attempts.items() if symbol in eligible and isinstance(when, str)}
    # A new documentary review gets one turn ahead of the normal two-day
    # rotation. Keep the slice limit, provider pauses and subsequent retries.
    seen = state.get("reviewed_schedules")
    if not isinstance(seen, dict):
        seen = {}
    priority = set()
    for symbol in eligible.keys() & (reviews or {}).keys() & REVIEWED.keys():
        if seen.get(symbol) == REVIEWED[symbol].schedule:
            continue
        if attempts.get(symbol, "") > now.isoformat():
            old = read_json(directory / f"{symbol}.json", MAX_SNAPSHOT_BYTES)
            if (not isinstance(old, dict) or old.get("symbol") != symbol
                    or old.get("status") not in {"identity_review", "available", "no_eligible_purchase"}):
                continue
        priority.add(symbol)
    attempted = state.get("history_attempts")
    if not isinstance(attempted, dict):
        attempted = {}
    coverage, gaps = {}, {}
    if relative:
        from .unusual_refresh import history_coverage
        coverage, incomplete = history_coverage(directory.parent)
        if coverage:
            gaps = _history_priority(directory, coverage, incomplete, eligible, attempted)
    urgent = priority | gaps.keys()
    due = sorted((s for s in eligible if s in urgent or attempts.get(s, "") <= now.isoformat()),
                 key=lambda s: (s not in urgent, attempts.get(s, ""), s not in CASES, s))
    counts = Counter(scope=len(universe), eligible=len(eligible), queued=len(due))

    def save_queue():
        atomic_json(state_path, {**state, "attempts": attempts, "reviewed_schedules": seen,
                                 "history_attempts": attempted})

    for symbol in due[:limit]:
        cik, cusip, names, classes = eligible[symbol]
        try:
            if not CIK.fullmatch(cik) or not int(cik):
                raise ValueError("Invalid ownership issuer index")
            label = next(iter(classes)) if len(classes) == 1 else ""
            if class_count[cik, label] != 1:
                label = ""
            known = CASES.get(symbol, {})
            audit = {}
            listing = {}
            share = support.get(symbol)
            if share and (supported_classes[cik, share.label] != 1 or (classes and classes != {share.label})):
                share = None
            if reviews is not None and symbol in REVIEWED and (classes or supported_classes[cik, "common"] > 1):
                share_class, meta = "identity_review", ()
            elif len(classes) > 1 and (known.get("cik"), known.get("cusip")) != (cik, cusip):
                share_class, meta = "identity_review", ()
            else:
                share_class, meta = _issuer(sec, symbol, cik, cusip, names, label, today,
                                            support=share, own=own, audit=audit, relative=relative, reviews=reviews,
                                            listing=listing if coverage else None)
                if audit.get("successor_from"):
                    cusip = SYSCO_CUSIP
            status, reports = share_class, ()
            window = Filings(today, audit.get("successor_from")) if relative else None
            if not share_class.endswith("_review"):
                pending = {}
                def documents(entries):
                    for entry in entries:
                        xml, path = _xml(cik, entry, sec, shared, own)
                        if path is not None:
                            pending[entry[0]] = path
                        yield entry, xml
                def save(accession, xml):
                    if path := pending.pop(accession, None):
                        own._write_filing_cache(path, xml)
                reports = reviewed_purchases(documents(meta), cik=cik, symbol=symbol,
                                             security_class=share_class, as_of=today, save=save,
                                             audit=audit, after_day=audit.get("successor_from"), relative=window)
                status = "available" if reports else "no_eligible_purchase"
                if (audit.get("multiple_listings") or audit.get("binding")) and not audit.get("class_witness"):
                    status, reports = "identity_review", ()
                if sum(len(r.purchases) for r in reports) > MAX_TRADES:
                    status, reports = "history_review", ()
            snapshot = dict(version=1, symbol=symbol, cik=cik, cusip=cusip, as_of=today.isoformat(),
                            status=status, reports=_receipt(reports))
            if audit:
                snapshot["review"] = audit
            if window is not None and not status.endswith("_review"):
                snapshot["relative"] = window.result()
                if len(json.dumps(snapshot, ensure_ascii=True).encode()) > MAX_SNAPSHOT_BYTES:
                    snapshot["relative"] = {"status": "review"}
                elif snapshot["relative"]["status"] != "review":
                    snapshot["activity"] = {"class": share_class, "forms": window.activity}
                    if len(json.dumps(snapshot, ensure_ascii=True).encode()) > MAX_SNAPSHOT_BYTES:
                        del snapshot["activity"]
            if len(json.dumps(snapshot, ensure_ascii=True).encode()) > MAX_SNAPSHOT_BYTES:
                raise ValueError("Ownership snapshot exceeds size limit")
            # An optional backfill must never discard a validated current window.
            if coverage and "activity" in snapshot:
                try:
                    if gap := _gap(coverage, snapshot, window.first):
                        attempted[symbol] = gap[1].isoformat()
                        history = _history(gap, listing, snapshot, window.first, meta, sec, documents, save)
                        snapshot["activity"]["history"] = history
                        if len(json.dumps(snapshot, ensure_ascii=True).encode()) > MAX_SNAPSHOT_BYTES:
                            del snapshot["activity"]["history"]
                            counts["history_incomplete"] += 1
                        else:
                            counts["history_reconciled"] += 1
                except ConfluencePending:
                    attempted.pop(symbol, None)
                    atomic_json(directory / f"{symbol}.json", snapshot)
                    raise
                except requests.HTTPError as error:
                    counts["history_incomplete"] += 1
                    if pause_until := _pause(error, now):
                        state["pause_until"] = pause_until
                        counts["provider_paused"] += 1
                except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError,
                        ArithmeticError, SyntaxError, DefusedXmlException, OSError):
                    counts["history_incomplete"] += 1
            atomic_json(directory / f"{symbol}.json", snapshot)
            attempts[symbol] = (now + _RECHECK).isoformat()
            counts[status] += 1
            if counts["provider_paused"]:
                break
        except ConfluencePending:
            counts["slice_complete"] += 1
            break
        except requests.HTTPError as error:
            if pause_until := _pause(error, now):
                state["pause_until"] = pause_until
                counts["provider_paused"] += 1
                break
            attempts[symbol] = (now + _RETRY).isoformat()
            counts["failed"] += 1
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError,
                SyntaxError, DefusedXmlException, OSError):
            attempts[symbol] = (now + _RETRY).isoformat()
            counts["failed"] += 1
        if symbol in priority:
            seen[symbol] = REVIEWED[symbol].schedule
        if symbol in gaps:
            attempted[symbol] = gaps[symbol]
    if state.get("pruned_day") != today.isoformat():
        counts["pruned"] = _prune_xml(directory / "xml", now) if (directory / "xml").is_dir() else 0
        state["pruned_day"] = today.isoformat()
    save_queue()
    return counts


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--limit", type=int, default=150)
    parser.add_argument("--budget-seconds", type=int, default=360)
    args = parser.parse_args(argv)
    agent = os.environ.get("SEC_UA", "")
    if not 1 <= args.limit <= 200 or not 1 <= args.budget_seconds <= 600 or "@" not in agent or "you@example.com" in agent:
        parser.error("Provide a configured SEC contact and bounded work slice.")
    cache = args.cache_dir or Path(os.environ.get("SMARTMONEY_CACHE_DIR", args.db.parent))
    directory = cache / CACHE_DIR
    if directory.is_symlink() or cache.resolve() != args.db.resolve().parent:
        parser.error("Use a regular cache directory next to the database.")
    directory.mkdir(exist_ok=True, mode=0o750)
    checkpoint = ConfluenceCheckpoint(directory, budget_seconds=args.budget_seconds)
    with checkpoint.locked(skip_busy=True) as acquired:
        if not acquired:
            print('{"ingest_busy": 1}')
            return 0
        with Store(str(args.db), read_only=True) as store:
            store.conn.execute("BEGIN")
            universe = _universe(store.conn)
            now = datetime.now(timezone.utc)
            today = now.astimezone(ZoneInfo("America/New_York")).date()
            comparable = quality_gate_report(store, active_ciks=active_ciks())["comparable_ciks"]
            support = share_support(store.conn, today, set(comparable))
            try:
                profiles = prepare_relative(cache, args.db, store.conn, set(comparable), today)
            except (OSError, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
                # Missing or damaged companion data must not prevent issuer refresh.
                profiles = None
            reviews = None
            if store.conn.execute("SELECT MAX(report_date) FROM latest_filings").fetchone()[0] == QUARTER:
                try:
                    reviews = reviewed_books(store.conn, cache, profiles, today)
                except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError):
                    reviews = {}
        if not universe:
            parser.exit(1, "No tracked share symbols in the selected database.\n")
        # Read original Confluence cache entries without modifying them.
        shared_dir = cache / "form4-filings"
        shared = Form4Client(user_agent=agent, cache_dir=shared_dir if shared_dir.is_dir() else None)
        own = Form4Client(user_agent=agent, cache_dir=directory / "xml")
        with requests.Session() as session:
            session.headers["User-Agent"] = agent
            limiter = RateLimiter(1)
            def sec(url, *, limit, raw=False):
                checkpoint.check_budget()
                data = _raw(session, limiter, url, limit=limit)
                return data.decode("utf-8") if raw else json.loads(data)
            candidates = dict(universe)
            if reviews and "BHVN" in reviews and "BHVN" not in universe:
                # Only request evidence here. No admission to the public universe yet.
                candidates["BHVN"] = {(REVIEWED["BHVN"].cusip, "", "")}
            stats = refresh(directory, candidates, now=now, sec=sec, support=support, reviews=reviews,
                            shared=shared, own=own, limit=args.limit, relative=True)
            if profiles is None:
                stats["relative_profiles_unavailable"] = 1
            else:
                stats["relative_managers"] = len(profiles["managers"])
                # Keep the supplemental publication independent of both scoring and ingestion.
                from .unusual_refresh import publish
                try:
                    with Store(str(args.db), read_only=True) as store:
                        store.conn.execute("BEGIN")
                        stats.update(publish(cache, args.db, store.conn, universe, profiles, today,
                                             archives=(own, shared)))
                except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, ArithmeticError):
                    stats["activity_unavailable"] = 1
    print(json.dumps(stats, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
