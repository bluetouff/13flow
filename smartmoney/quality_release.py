"""One-time quality rollout on the isolated activation candidate, never the served DB."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from . import filing_events
from .db import Store
from .edgar import Filing
from .filing_checks import refresh_units
from .quality import data_quality_report
from .registry import ARCHIVES, active_ciks, by_label
from .repair import RepairClient, match_stored, repair_pending, verified_portfolio

PARENT = "0002026053"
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


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    path = parser.parse_args(argv).db
    directory = os.environ.get("SMARTMONEY_CACHE_DIR")
    if (not directory or path.is_symlink() or not path.is_file()
            or path.resolve().parent != Path(directory).resolve()
            or path.resolve().parent == Path("/var/lib/13flow")
            or path.stat().st_nlink != 1):
        parser.error("Expected an isolated market candidate in the staging directory")
    client = RepairClient(os.environ["SEC_UA"])
    with Store(str(path)) as store:
        print(json.dumps(prepare(store, client)), flush=True)


if __name__ == "__main__":
    main()
