"""Stage registry additions and any initial migration on the isolated candidate."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from time import sleep

from requests import HTTPError, RequestException, Timeout

from . import filing_events
from .confluence_checkpoint import atomic_json
from .db import Store
from .edgar import Filing
from .filing_checks import refresh_units
from .portfolio import Portfolio
from .quality import data_quality_report, quality_gate_report
from .registry import (ADDITIONAL_MANAGERS, ARCHIVES, TRUMP_CIKS, VERIFIED_CIKS,
                       VERIFIED_MANAGERS, Fund, active_ciks, by_label)
from .repair import RepairClient, match_stored, repair_pending, verified_portfolio
from .tracker import Tracker

PARENT = "0002026053"
ADDITION_ATTEMPTS = 3
REPORTS = (
    ("0001172661-26-003790", "13F-HR", "2026-08-14", "2026-06-30"),
    ("0001172661-26-005426", "13F-HR/A", "2026-11-16", "2026-06-30"),
    ("0001172661-26-005427", "13F-HR", "2026-11-16", "2026-09-30"),
)


def import_parent(store, client):
    """Keep distinct CIKs; compare only two full periods reported by the parent."""
    fund = by_label("Pershing Square Inc.")
    if not fund or fund.cik.zfill(10) != PARENT:
        raise ValueError("Unexpected registry")
    filings = [Filing(PARENT, *row, "primary_doc.xml") for row in REPORTS]
    reports = [verified_portfolio(client, filing, fund.label) for filing in filings]
    if (filings[1].amendment_type, filings[1].amendment_number) != ("NEW HOLDINGS", 1):
        raise ValueError("Unexpected comparison revision")
    for filing, portfolio in zip(filings, reports):
        if match_stored(store.conn, filing, portfolio):
            continue
        # Only reuse a unanimous exact security mapping in the same quarter.
        for p in portfolio.positions.values():
            rows = store.conn.execute(
                """SELECT DISTINCT h.ticker FROM holdings h JOIN latest_filings lf
                   ON lf.accession=h.accession WHERE lf.report_date=? AND h.cusip=?
                   AND h.put_call=? AND h.ticker IS NOT NULL AND h.ticker!=''
                   AND h.ticker_source IN ('manual','openfigi') AND h.ticker_confidence>=0.9""",
                (filing.report_date, p.cusip, p.put_call),
            ).fetchall()
            if len(rows) == 1:
                p.ticker, p.ticker_source, p.ticker_confidence = rows[0][0], "same_cusip", 0.9
        store.save_portfolio(portfolio, filing, manager=fund.manager)
    for period in {f.report_date for f in filings}:
        current = store.load_portfolio(PARENT, period)
        expected = [i for i, f in enumerate(filings) if f.report_date == period]
        if (not current or current.availability != "available"
                or set(current.source_accessions) != {filings[i].accession for i in expected}
                or current.total_value != sum(reports[i].total_value for i in expected)):
            raise ValueError("Parent portfolio does not reconcile with SEC sources")


def prepare(store, client):
    import_parent(store, client)
    result = repair_pending(store, client, limit=100, permitted_ciks=active_ciks() | set(ARCHIVES))
    refresh_units(store)
    filing_events.capture_baselines(store.conn, active_ciks())
    report = data_quality_report(store, active_ciks=active_ciks(), include_gate=True)
    gate = report["quality_gate"]
    blocked = {(fund["cik"], reason["code"]) for fund in gate["funds"]
               for reason in fund["reasons"] if reason.get("report_date") == "2026-09-30"}
    if (gate["current_quarter"] != "2026-09-30"
            or PARENT not in gate["comparable_ciks"]
            or set(ARCHIVES).intersection(gate["trusted_ciks"])
            or not {("0001107310", "no_usable_holdings"),
                    ("0001061768", "unit_mismatch"), ("0001536411", "unit_mismatch")} <= blocked):
        raise ValueError("Unexpected reporting perimeter; review the candidate")
    if store.conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("Candidate database integrity check failed")
    return {"amendments": result, "gate": gate["summary"], "quality": report["summary"],
            "excluded": gate["excluded_ciks"]}


def _resolve_managers(store, targets, donors):
    # Reuse only unanimous, high-confidence mappings in the same quarter.
    # Never infer a ticker from another class or send the universe to OpenFIGI.
    ids = sorted(targets)
    marks = ",".join("?" for _ in ids)
    donor_marks = ",".join("?" for _ in donors)
    with store.conn:
        store.conn.execute(f"""
            WITH known AS MATERIALIZED (
                SELECT lf.report_date, h.cusip, MIN(h.ticker) AS ticker
                FROM latest_filings lf JOIN holdings h ON h.accession=lf.accession
                WHERE lf.cik IN ({donor_marks}) AND h.put_call='' AND h.sh_prn_type='SH'
                  AND lf.report_date IN (SELECT DISTINCT report_date FROM filings WHERE cik IN ({marks}))
                  AND h.ticker_source IN ('manual','openfigi') AND h.ticker_confidence>=0.9
                  AND h.ticker IS NOT NULL AND h.ticker!=''
                GROUP BY lf.report_date, h.cusip HAVING COUNT(DISTINCT h.ticker)=1
            )
            UPDATE holdings AS h SET ticker=k.ticker, ticker_source='same_cusip', ticker_confidence=0.9
            FROM known k JOIN filings f ON f.report_date=k.report_date
            WHERE f.cik IN ({marks}) AND f.accession=h.accession AND h.cusip=k.cusip
              AND h.put_call='' AND h.sh_prn_type='SH' AND COALESCE(h.ticker,'')=''
        """, donors + ids + ids)


@dataclass
class _ManagerImport:
    fund: Fund
    pending: list[Filing] | None = None
    verified: list[tuple[Portfolio, Filing]] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)


def import_issue(error: RequestException | ValueError) -> tuple[str, bool]:
    """Distinguish source-file failures from a stop signal for the entire job."""
    if isinstance(error, Timeout):
        return "SEC timeout", True
    if isinstance(error, ValueError):
        return str(error), False
    if not isinstance(error, HTTPError):
        raise error
    response = error.response
    if response is not None and "Retry-After" not in response.headers:
        status = response.status_code
        if status in (500, 502, 503, 504):
            return f"SEC HTTP {status}", True
        if status in (404, 410):
            return f"SEC HTTP {status}", False
    # Access restrictions, rate limits and provider backoff apply to all requests.
    raise error


def _import_additions(store, tracker, funds):
    queue = [_ManagerImport(fund) for fund in funds]
    failures = {}
    batch = []
    positions = 0

    def commit():
        nonlocal positions
        if batch:
            store.save_batch(batch)
            for pairs, _ in batch:
                print(f"{pairs[0][0].fund_label}: {len(pairs)} new filings", flush=True)
            batch.clear()
            positions = 0

    for attempt in range(1, ADDITION_ATTEMPTS + 1):
        if attempt > 1:
            print(f"13F: retrying deferred requests for {len(queue)} managers "
                  f"(pass {attempt}/{ADDITION_ATTEMPTS}).", flush=True)
            sleep(5 * (attempt - 1))
        deferred = []
        for job in queue:
            fund = job.fund
            cik = fund.cik.zfill(10)
            if job.pending is None:
                try:
                    job.pending = tracker.pending_filings(store, fund, max_quarters=2,
                                                           force=False, report_date=None)
                except (RequestException, ValueError) as error:
                    commit()
                    reason, retry = import_issue(error)
                    if retry and attempt < ADDITION_ATTEMPTS:
                        print(f"{fund.label}: submissions index deferred ({reason})", flush=True)
                        deferred.append(job)
                    else:
                        failures[cik] = f"{fund.label} (submissions index: {reason})"
                    continue
                if not job.pending:
                    failures[cik] = f"No 13F filings found for {fund.label}"
                    continue

            pending = []
            for filing in job.pending:
                try:
                    portfolio = tracker.portfolio_for_filing(fund, filing)
                except (RequestException, ValueError) as error:
                    commit()
                    reason, retry = import_issue(error)
                    issue = f"{filing.accession}: {reason}"
                    if retry and attempt < ADDITION_ATTEMPTS:
                        print(f"{fund.label}: deferred {issue}", flush=True)
                        pending.append(filing)
                    else:
                        job.rejected.append(issue)
                else:
                    job.verified.append((portfolio, filing))

            if job.rejected:
                failures[cik] = f"{fund.label} ({'; '.join(job.rejected)})"
            elif pending:
                job.pending = pending
                deferred.append(job)
            else:
                # As in the daily sync, check peers once per bounded batch.
                # Never split a manager or keep a write lock during SEC reads.
                batch.append((job.verified, fund.manager))
                positions += sum(len(pf.positions) for pf, _ in job.verified)
                job.verified = []
                if len(batch) >= 32 or positions >= 50_000:
                    commit()
        commit()
        if not deferred:
            break
        queue = deferred
    if len(failures) == len(funds):
        raise ValueError("No complete 13F imports: " + "; ".join(failures.values()))
    for cik, issue in failures.items():
        print(f"13F deferred {cik}: {issue}", flush=True)
    return set(failures)


def expand_registry(store, client, *, add_funds=False):
    """Keep the original repair path separate from incremental registry releases."""
    targets = VERIFIED_CIKS
    if add_funds:
        # A missing historical manager is not an invitation to backfill it.
        # Limit the importer to the release roster, even on an incomplete copy.
        roster = {fund.cik.zfill(10) for fund in ADDITIONAL_MANAGERS}
        if len(roster) != len(ADDITIONAL_MANAGERS) or not roster <= VERIFIED_CIKS:
            raise ValueError("Invalid manager addition roster")
        present = {row[0].zfill(10) for row in store.conn.execute(
            "SELECT cik FROM funds UNION SELECT cik FROM filings")}
        targets = roster - present
        if not targets:
            raise ValueError("No new verified managers in this release")
        # Allow one submissions index and two filings per new manager for
        # up to 500 additions, plus headroom for amendments and index shards.
        # This is a per-run cap. RepairClient still spaces requests by two seconds.
        client.remaining = min(1600, 3 * len(targets) + 100)
        print(f"13F: {len(targets)} new managers, {len(VERIFIED_CIKS & present)} already stored.", flush=True)
    previous = quality_gate_report(store, active_ciks=active_ciks() - targets)
    if not previous["trusted_ciks"]:
        raise ValueError("Missing previous trusted universe")
    tracker = Tracker(client)
    funds = [fund for fund in VERIFIED_MANAGERS if fund.cik.zfill(10) in targets]
    deferred = set()
    if add_funds:
        deferred = _import_additions(store, tracker, funds)
    else:
        for fund in funds:
            saved = tracker.sync_fund(store, fund, max_quarters=2)
            print(f"{fund.label}: {saved} new filings", flush=True)

    imported = targets - deferred
    _resolve_managers(store, imported, previous["trusted_ciks"])
    filing_events.capture_baselines(store.conn, imported)
    gate = quality_gate_report(store, active_ciks=active_ciks())
    if (gate["current_quarter"] != previous["current_quarter"]
            or not set(previous["trusted_ciks"]).issubset(gate["trusted_ciks"])
            or not set(previous["excluded_ciks"]).issubset(gate["excluded_ciks"])
            or not set(previous["comparable_ciks"]).issubset(gate["comparable_ciks"])
            or not imported.issubset({f["cik"] for f in gate["funds"]})
            or (not add_funds and not targets.intersection(gate["comparable_ciks"]))):
        raise ValueError("Unexpected change to the reporting universe")
    pending = targets - set(gate["comparable_ciks"])
    if add_funds and pending:
        detail = ", ".join(
            f"{fund['label']} ({'/'.join(reason['code'] for reason in fund['reasons'])})"
            for fund in gate["funds"] if fund["cik"] in pending
        )
        if pending == targets or pending.intersection(gate["trusted_ciks"]):
            raise ValueError(f"{len(pending)} new managers are not comparable: {detail}")
        if detail:
            print(f"13F excluded by quality checks: {detail}", flush=True)
    if store.conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("Candidate database integrity check failed")
    return {"gate": gate["summary"], "excluded": gate["excluded_ciks"],
            "new_comparable": len(targets.intersection(gate["comparable_ciks"])),
            "new_pending": len(pending), "pending_ciks": sorted(pending)}


def check_watch_expansion(store, directory):
    """Preview Watch without advancing its cursor or writing observations."""
    from .watch_metrics import calculate
    from .watch_reference import check_expansion, load_reference
    from .watch_store import _panel, state

    path = directory / "watch-v1.db"
    reference = directory / "watch-reference.json"
    if path.is_symlink() or not path.is_file() or reference.is_symlink():
        raise ValueError("Missing or unsafe Watch snapshot")
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN")
        prior = state(db)
        old = {row[0] for row in db.execute("SELECT ticker FROM current")}
        panel, meta, _ = _panel(store, db, prior, datetime.now(timezone.utc).date().isoformat())
        db.rollback()
    periods = meta["periods"]
    if (not old or prior["periods"] != periods or prior["stream"] != meta["stream"]
            or not set(prior["funds"]).issubset(meta["funds"])):
        raise ValueError("Watch comparison perimeter changed")
    facts = load_reference(reference, periods) if reference.exists() else {}
    rows, _ = calculate(panel, periods, facts)
    missing = old - rows.keys()
    if not missing:
        return
    check_expansion(reference, periods, missing, old | rows.keys())
    facts = load_reference(reference, periods)
    rows, _ = calculate(panel, periods, facts)
    lost = old - rows.keys()
    if any(not any(periods[1] < day <= periods[0] for day in facts[t]["splits"]) for t in lost):
        raise ValueError("Unexplained Watch symbol loss")
    print(f"Watch: {len(missing) - len(lost)} restored, {len(lost)} confirmed splits excluded.", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--add-funds", action="store_true", help="require new managers and skip historical repairs")
    args = parser.parse_args(argv)
    path = args.db
    directory = os.environ.get("SMARTMONEY_CACHE_DIR")
    if (not directory or path.is_symlink() or not path.is_file()
            or path.resolve().parent != Path(directory).resolve()
            or path.resolve().parent == Path("/var/lib/13flow")
            or path.stat().st_nlink != 1):
        parser.error("Expected an isolated market candidate in the staging directory")
    if args.add_funds and not os.environ.get("MASSIVE_API_KEY"):
        raise ValueError("Missing Massive reference access. No import started.")
    client = RepairClient(os.environ["SEC_UA"])
    with Store(str(path)) as store:
        # Already migrated snapshots must not repeat the historical repairs.
        if not store.stored_accessions(PARENT):
            if args.add_funds:
                raise ValueError("Missing previous 13F migration, registry addition cancelled")
            prepare(store, client)
        report = expand_registry(store, client, add_funds=args.add_funds)
        print(json.dumps(report), flush=True)
        if args.add_funds:
            # A quarantined filing remains reviewable. A failed transfer must
            # stop staging before the expensive Confluence rebuild.
            profiles = TRUMP_CIKS.intersection(f.cik.zfill(10) for f in ADDITIONAL_MANAGERS)
            if any(not store.stored_accessions(cik) for cik in profiles):
                raise ValueError("Missing 13F filings for a new cockpit profile")
            check_watch_expansion(store, path.parent)
            atomic_json(path.parent / ".pending-13f.json", report["pending_ciks"])


if __name__ == "__main__":
    main()
