"""Build the annual-financials read model offline from public SEC data."""

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from contextlib import ExitStack, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zipfile import BadZipFile

import requests

from .amendments import COMPOSITION_STATUS_SQL
from .annual_financials_archive import MissingCompanyFacts, archive_reader
from .annual_financials import (
    ACCESSION, CIK, DIRECTORY, MAX_BYTES, METRIC_GROUPS, SYMBOL, VERSION, as_note,
    calendar_day, filing_url, read_snapshot, snapshot_path,
)
from .confluence_checkpoint import ConfluenceCheckpoint, ConfluencePending, atomic_json
from .db import Store
from .edgar import RateLimiter, sec_issuer_symbol
from .registry import active_ciks
from .trump_evidence_refresh import _raw

SEC_DATA = "https://data.sec.gov"
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
MAX_SUBMISSIONS_BYTES = 8_000_000
MAX_SUBMISSION_SHARDS = 16
SUBMISSION_FILE = re.compile(r"CIK[0-9]{10}-submissions-[0-9]{3}\.json")
CUSIP = re.compile(r"[0-9A-Z]{9}")


def ticker_index(payload):
    by_symbol = defaultdict(set)
    for row in payload.values():
        ticker, number = row["ticker"], row["cik_str"]
        if SYMBOL.fullmatch(ticker) and type(number) is int and 0 < number < 10**10:
            by_symbol[ticker].add(f"{number:010d}")
    if not by_symbol:
        raise ValueError("Empty SEC issuer index")
    return {ticker: next(iter(ciks)) for ticker, ciks in by_symbol.items() if len(ciks) == 1}


def _annual_entries(block, today):
    fields = ("form", "reportDate", "filingDate", "accessionNumber", "primaryDocument")
    for form, end, filed, accession, document in zip(*(block[k] for k in fields), strict=True):
        if form not in ("10-K", "10-K/A") or not end:
            continue
        if not calendar_day(end) <= calendar_day(filed):
            raise ValueError("Annual filing dates are inconsistent")
        if calendar_day(filed) > today:
            continue
        yield form, {"end": end, "filed": filed, "accession": accession, "document": document}


def annual_pair(sec, symbol, cik, today):
    data = sec(f"{SEC_DATA}/submissions/CIK{cik}.json", limit=MAX_SUBMISSIONS_BYTES)
    if f"{int(data['cik']):010d}" != cik or symbol not in data["tickers"]:
        return "identity_unavailable", []
    filings = data["filings"]
    records = list(_annual_entries(filings["recent"], today))
    # A busy issuer can push a prior annual report into a submissions shard.
    lower_bound = today - timedelta(days=1100)
    shards = sorted((item for item in filings["files"] if calendar_day(item["filingTo"]) >= lower_bound),
                    key=lambda item: item["filingTo"], reverse=True)
    for shard in shards[:MAX_SUBMISSION_SHARDS]:
        if len({item["accession"] for form, item in records if form == "10-K"}) >= 2:
            break
        filename = shard["name"]
        if not SUBMISSION_FILE.fullmatch(filename) or not filename.startswith(f"CIK{cik}-"):
            raise ValueError("Invalid SEC submissions shard")
        older = sec(f"{SEC_DATA}/submissions/{filename}", limit=4_000_000)
        records.extend(_annual_entries(older, today))

    originals = {item["accession"]: item for form, item in records if form == "10-K"}
    latest = sorted(originals.values(), key=lambda item: item["end"], reverse=True)[:2]
    if len(latest) != 2:
        return ("history_budget" if len(shards) > MAX_SUBMISSION_SHARDS else "no_recent_pair"), []
    if (today - calendar_day(latest[0]["end"])).days > 550:
        return "no_recent_pair", []
    if any(form == "10-K/A" and item["end"] == latest[0]["end"] for form, item in records):
        return "amendment_review", []
    if not 350 <= (calendar_day(latest[0]["end"]) - calendar_day(latest[1]["end"])).days <= 380:
        return "incomparable_periods", []
    # Older SEC records may lack a primary document. Only require a valid
    # reference for the two filings that will be linked in the comparison.
    for filing in latest:
        filing_url(cik, filing)
    return "available", list(reversed(latest))


def financial_comparison(gaap, filings):
    previous, latest = filings
    ends = [calendar_day(filing["end"]) for filing in filings]
    result = {}
    for group in METRIC_GROUPS:
        for tag in group:
            data = gaap.get(tag, {}).get("units", {}).get("USD", [])
            periods = defaultdict(set)
            for item in data:
                if (item.get("accn") != latest["accession"] or item.get("filed") != latest["filed"]
                        or item.get("form") != "10-K" or item.get("fp") != "FY"
                        or item.get("end") not in (previous["end"], latest["end"]) or not item.get("start")):
                    continue
                start, end = calendar_day(item["start"]), calendar_day(item["end"])
                if 350 <= (end - start).days + 1 <= 380:
                    periods[end].add((start, item["val"]))
            if not periods:
                continue
            # A present but ambiguous/incomplete preferred tag cannot be replaced by a weaker one.
            if any(len(periods[end]) != 1 for end in ends):
                break
            (_, before), (start, after) = (next(iter(periods[end])) for end in ends)
            if start == ends[0] + timedelta(days=1) and all(type(value) is int and abs(value) < 10**16
                                                           for value in (before, after)):
                result[tag] = [before, after]
            break
    return result


def historical_positions(conn, ticker, cutoff, active):
    empty = ([], [])
    if conn is None:
        return empty
    floor = (calendar_day(cutoff) - timedelta(days=230)).isoformat()
    rows = conn.execute(f"""
        WITH quarters AS (
            SELECT DISTINCT report_date FROM filings
            WHERE report_date >= ? AND report_date <= filing_date AND filing_date < ?
              AND form IN ('13F-HR', '13F-HR/A') ORDER BY report_date DESC LIMIT 2
        )
        SELECT f.cik, funds.label, f.form, f.accession, f.filing_date, f.report_date, h.cusip, h.shares,
               (SELECT MIN(report_date) FROM quarters) AS previous,
               (SELECT MAX(report_date) FROM quarters) AS current
        FROM holdings h JOIN filings f ON f.accession=h.accession
        JOIN funds ON funds.cik=f.cik
        LEFT JOIN filing_revisions r ON r.accession=f.accession
        WHERE h.ticker=? AND h.put_call='' AND h.sh_prn_type='SH' AND h.ticker_confidence>=0.95
          AND f.report_date IN (SELECT report_date FROM quarters) AND f.filing_date>=f.report_date AND f.filing_date<?
          AND f.form IN ('13F-HR', '13F-HR/A') AND {COMPOSITION_STATUS_SQL}='complete'
          AND f.source_issue IS NULL
          AND NOT EXISTS (SELECT 1 FROM filing_components c WHERE c.accession=f.accession)
          AND NOT EXISTS (
              SELECT 1 FROM filings newer WHERE newer.cik=f.cik AND newer.report_date=f.report_date
                AND newer.accession<>f.accession AND newer.filing_date>=f.filing_date AND newer.filing_date<?
          )
        """, (floor, cutoff, ticker, cutoff, cutoff)).fetchall()
    if not rows:
        return empty
    quarters = [rows[0]["previous"], rows[0]["current"]]
    previous, current = (calendar_day(quarter) for quarter in quarters)
    if not 89 <= (current - previous).days <= 93 or not 0 < (calendar_day(cutoff) - current).days <= 135:
        return empty

    by_manager = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if (row["cik"] in active and CIK.fullmatch(row["cik"]) and ACCESSION.fullmatch(row["accession"])
                and CUSIP.fullmatch(row["cusip"]) and 0 < row["shares"] < 2**53
                and row["shares"] == int(row["shares"])):
            by_manager[row["cik"]][row["report_date"]].append(row)

    pairs = []
    for cik, periods in by_manager.items():
        before, after = (periods[quarter] for quarter in quarters)
        if len(before) != 1 or len(after) != 1 or before[0]["cusip"] != after[0]["cusip"]:
            continue
        pairs.append([after[0]["label"], cik, *(
            [int(row["shares"]), row["filing_date"], row["accession"], row["form"] == "13F-HR/A"]
            for row in (before[0], after[0])
        )])
    pairs.sort(key=lambda pair: (-pair[3][0], pair[1]))
    return (quarters, pairs[:3]) if pairs else empty


def refresh(directory, conn, symbols, *, today, sec, limit, refresh_days):
    statuses = Counter()
    saved = {symbol: read_snapshot(directory, symbol) for symbol in symbols}
    symbols = sorted(symbols, key=lambda symbol: ((saved[symbol] or {}).get("checked", ""), symbol))
    due = [
        symbol for symbol in symbols if not saved[symbol] or
        not 0 <= (today - calendar_day(saved[symbol]["checked"])).days < refresh_days
    ]
    statuses["recently_checked"] = len(symbols) - len(due)
    if not due:
        statuses["deferred"] = 0
        return statuses
    index = ticker_index(sec(SEC_TICKERS, limit=4_000_000))
    eligible = []
    for symbol in due:
        official_symbol = sec_issuer_symbol(symbol, index)
        if official_symbol is not None:
            eligible.append((symbol, official_symbol, index[official_symbol]))
    statuses["identity_unavailable"] = len(due) - len(eligible)
    statuses["deferred"] = max(0, len(eligible) - limit)
    active = active_ciks()
    for symbol, official_symbol, cik in eligible[:limit]:
        old = saved[symbol] or {}
        snapshot = {"version": VERSION, "ticker": symbol, "checked": today.isoformat()}
        try:
            status, filings = annual_pair(sec, official_symbol, cik, today)
            if status == "available":
                values = None
                if old.get("cik") == cik and old.get("filings") == filings and as_note(old, calendar_day(old["checked"])):
                    values = old["values"]
                if values is None:
                    facts = sec(f"{SEC_DATA}/api/xbrl/companyfacts/CIK{cik}.json", limit=24_000_000)
                    if f"{int(facts['cik']):010d}" != cik:
                        raise ValueError("SEC Company Facts identity mismatch")
                    values = financial_comparison(facts["facts"].get("us-gaap", {}), filings)
                if values:
                    quarters, managers = historical_positions(conn, symbol, filings[-1]["filed"], active)
                    snapshot.update(cik=cik, filings=filings, values=values, quarter_ends=quarters, managers=managers)
                else:
                    status = "no_comparable_facts"
            snapshot["status"] = status
            if status == "available" and not as_note(snapshot, today):
                raise ValueError("Invalid annual financial snapshot")
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError) as error:
            statuses["failed"] += 1
            code = error.response.status_code if isinstance(error, requests.HTTPError) and error.response is not None else None
            reason = f"HTTP {code}" if code else type(error).__name__
            print(f"{symbol}: {reason}", file=sys.stderr)
            if code in {403, 429, 503}:
                statuses["sec_paused"] += 1
                break
            continue
        except MissingCompanyFacts:
            statuses["facts_unavailable"] += 1
            continue
        path = snapshot_path(directory, symbol)
        if len(json.dumps(snapshot, allow_nan=False).encode()) > MAX_BYTES:
            raise ValueError("Annual financial snapshot exceeds size limit")
        atomic_json(path, snapshot)
        statuses[status] += 1
    return statuses


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="Read-only market DB for universe selection and historical 13F context")
    parser.add_argument("--tickers", nargs="+", help="Explicit ticker list, separate symbols with spaces")
    parser.add_argument("--cache-dir", type=Path, default=Path(os.environ.get("SMARTMONEY_CACHE_DIR", ".")))
    parser.add_argument("--limit", type=int, default=32,
                        help="Maximum number of issuers checked (1–200 online, up to 20000 from archives)")
    parser.add_argument("--refresh-days", type=int, default=7, help="Days before rechecking a symbol (0 forces a recheck)")
    parser.add_argument("--sec-archives", type=Path, help="Directory with the SEC submissions.zip, companyfacts.zip and company_tickers.json")
    args = parser.parse_args()
    max_limit = 20_000 if args.sec_archives else 200
    if ((not args.db and not args.tickers) or not 1 <= args.limit <= max_limit or not 0 <= args.refresh_days <= 30):
        parser.error("Provide --db or --tickers and use a valid batch limit and refresh interval.")
    ua = os.environ.get("SEC_UA", "")
    if not args.sec_archives and "@" not in ua:
        parser.error("Set SEC_UA to a descriptive User-Agent with a contact email.")
    directory = args.cache_dir / DIRECTORY
    if directory.is_symlink():
        parser.error("Annual filings directory must not be a symlink.")
    directory.mkdir(parents=True, exist_ok=True)
    checkpoint = ConfluenceCheckpoint(directory, budget_seconds=6000 if args.sec_archives else 900)
    with checkpoint.locked(skip_busy=True) as acquired, ExitStack() as scope:
        if not acquired:
            parser.exit(75 if args.sec_archives else 1, "SEC ingestion is already running.\n")
        store = scope.enter_context(Store(args.db, read_only=True)) if args.db else None
        conn = store.conn if store else None
        legacy = conn is not None and (
            "sh_prn_type" not in {r["name"] for r in conn.execute("PRAGMA table_info(holdings)")}
            or "source_issue" not in {r["name"] for r in conn.execute("PRAGMA table_info(filings)")}
        )
        if args.tickers:
            symbols = {ticker.upper() for ticker in args.tickers}
            for symbol in symbols:
                snapshot_path(args.cache_dir, symbol)
        elif legacy:
            parser.error("Pass --tickers explicitly for a legacy market snapshot.")
        else:
            symbols = {r[0] for r in conn.execute(
                """SELECT DISTINCT ticker FROM holdings
                   WHERE ticker IS NOT NULL AND ticker_confidence>=0.95 AND put_call='' AND sh_prn_type='SH'""")
                       if SYMBOL.fullmatch(r[0]) and any(c.isalnum() for c in r[0])}
        if not symbols:
            parser.error("No high-confidence stock symbols available. Pass --tickers explicitly.")

        if args.sec_archives:
            source = archive_reader(args.sec_archives)
        else:
            limiter = RateLimiter(2.0)
            session = scope.enter_context(requests.Session())
            session.headers["User-Agent"] = ua

            def sec(url, *, limit):
                return json.loads(_raw(session, limiter, url, limit=limit))

            source = nullcontext(sec)
        try:
            with source as read_sec:
                def read(url, *, limit):
                    checkpoint.check_budget()
                    return read_sec(url, limit=limit)

                statuses = refresh(args.cache_dir, None if legacy else conn, symbols, today=datetime.now(timezone.utc).date(),
                                   sec=read, limit=args.limit, refresh_days=args.refresh_days)
        except (requests.RequestException, ValueError, TypeError, KeyError, OSError, BadZipFile, ConfluencePending):
            parser.exit(1, "Annual filing refresh stopped. Completed snapshots remain available.\n")
        print(json.dumps({"scope": len(symbols), **statuses}, sort_keys=True))
    return int(bool(statuses["failed"] or statuses["sec_paused"]))


if __name__ == "__main__":
    raise SystemExit(main())
