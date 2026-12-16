"""Explicit, resumable 13F/A reconstruction. No network or writes on a dry run."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
import xml.etree.ElementTree as ET

import requests

from . import amendments, filing_events
from .db import Store
from .edgar import DATA_HOST, WWW_HOST, EdgarClient, Filing
from .filing_checks import refresh_units
from .parser import _parse_xml, _strip_ns, parse_amendment_metadata, parse_info_table
from .portfolio import Portfolio, _value_multiplier, build_portfolio
from .registry import VERIFIED_CIKS


class RepairClient(EdgarClient):
    """Bound even paginated submissions and the decompressed bytes per request."""

    def __init__(self, user_agent: str):
        super().__init__(user_agent, rate_per_sec=0.5)
        self.remaining = 256

    def get_text(self, url: str) -> str:
        if not (re.fullmatch(re.escape(DATA_HOST) + r"/submissions/CIK[0-9]{10}(?:-submissions-[0-9]+)?\.json", url)
                or re.fullmatch(re.escape(WWW_HOST) + r"/Archives/edgar/data/[0-9]+/[0-9]{18}/[0-9]{10}-[0-9]{2}-[0-9]{6}\.txt", url)):
            raise ValueError("unexpected SEC path")
        if self.remaining <= 0:
            raise requests.RequestException("SEC repair request budget exhausted")
        self.remaining -= 1
        self._limiter.wait()
        deadline = time.monotonic() + 90
        with self._session.get(url, timeout=self._timeout, allow_redirects=False, stream=True) as response:
            # Stop the whole run on throttling; never retry inside a Retry-After window.
            response.raise_for_status()
            if response.status_code != 200:
                raise requests.HTTPError("unexpected SEC response", response=response)
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                if time.monotonic() > deadline:
                    raise requests.Timeout("SEC download budget exhausted")
                if len(body) + len(chunk) > 64 * 1024 * 1024:
                    raise ValueError("SEC document too large")
                body.extend(chunk)
            return body.decode("utf-8-sig")

    def get_json(self, url: str) -> dict:
        data = json.loads(self.get_text(url))
        if not isinstance(data, dict):
            raise ValueError("invalid SEC filing index")
        if "-submissions-" not in url:
            cik = str(data.get("cik", "")).zfill(10)
            if url != f"{DATA_HOST}/submissions/CIK{cik}.json":
                raise ValueError("unexpected SEC filer")
            for shard in data["filings"]["files"]:
                if not shard["name"].startswith(f"CIK{cik}-submissions-"):
                    raise ValueError("unexpected SEC index shard")
        return data


def _check_identity(cik: str | None, quarter: str | None) -> None:
    if cik is not None and (not re.fullmatch(r"[0-9]{10}", cik) or not int(cik)):
        raise ValueError("invalid CIK")
    if quarter is not None and (date.fromisoformat(quarter).isoformat() != quarter or quarter[5:] not in {
        "03-31", "06-30", "09-30", "12-31",
    }):
        raise ValueError("invalid 13F quarter")


def _xml_documents(text: str, filing: Filing) -> tuple[str, str]:
    # SEC full submission archives use SGML envelopes, not HTML. Require one
    # typed XML payload of each kind; do not infer a table from a filename.
    header, *parts = text.split("<DOCUMENT>")
    identifiers = {
        "ACCESSION NUMBER": filing.accession,
        "CENTRAL INDEX KEY": filing.cik,
        "CONFORMED SUBMISSION TYPE": filing.form,
        "CONFORMED PERIOD OF REPORT": filing.report_date.replace("-", ""),
        "FILED AS OF DATE": filing.filing_date.replace("-", ""),
    }
    for key, expected in identifiers.items():
        found = [line.partition(":")[2].strip() for line in header.splitlines()
                 if line.strip().startswith(key + ":")]
        if found != [expected]:
            raise ValueError("SEC header mismatch")
    docs = {}
    for part in parts:
        typ = part.strip().partition("\n")[0].strip()
        if typ not in ("<TYPE>" + filing.form, "<TYPE>INFORMATION TABLE"):
            continue
        if typ in docs or part.count("<XML>") != 1 or part.count("</XML>") != 1:
            raise ValueError("ambiguous SEC submission")
        docs[typ] = part.partition("<XML>")[2].partition("</XML>")[0].strip()
    if len(docs) != 2:
        raise ValueError("missing XML cover or holdings")
    return docs["<TYPE>" + filing.form], docs["<TYPE>INFORMATION TABLE"]


def _one(root: ET.Element, path: str) -> str:
    fields = root.findall(path)
    if len(fields) != 1 or not fields[0].text:
        raise ValueError("ambiguous SEC field")
    return fields[0].text.strip()


def verified_portfolio(client: EdgarClient, filing: Filing, label: str, *,
                       quarantine: bool = False) -> Portfolio:
    """Verify a full submission in one SEC request before trusting its metadata."""
    _check_identity(filing.cik, filing.report_date)
    if (filing.form not in {"13F-HR", "13F-HR/A"}
            or not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", filing.accession)
            or date.fromisoformat(filing.filing_date).isoformat() != filing.filing_date
            or filing.filing_date < filing.report_date):
        raise ValueError("invalid filing")
    base = f"{WWW_HOST}/Archives/edgar/data/{int(filing.cik)}/{filing.accession_nodash}"
    cover, table = _xml_documents(client.get_text(f"{base}/{filing.accession}.txt"), filing)
    root = _parse_xml(cover)
    _strip_ns(root)
    period = date.fromisoformat(filing.report_date).strftime("%m-%d-%Y")
    if (root.tag != "edgarSubmission"
            or _one(root, "headerData/submissionType") != filing.form
            or _one(root, "headerData/filerInfo/filer/credentials/cik").zfill(10) != filing.cik
            or _one(root, "headerData/filerInfo/periodOfReport") != period
            or _one(root, "formData/coverPage/reportCalendarOrQuarter") != period):
        raise ValueError("SEC cover mismatch")
    if len(root.findall(".//coverPage")) != 1:
        raise ValueError("ambiguous SEC cover")
    if filing.form == "13F-HR/A":
        _one(root, "formData/coverPage/isAmendment")
        kind, number = parse_amendment_metadata(cover)
        if not kind or not number:
            raise ValueError("ambiguous SEC amendment")
    else:
        kind, number = None, None
        if (root.find("formData/coverPage/amendmentInfo") is not None
                or root.findtext("formData/coverPage/isAmendment", "false").strip().lower() not in ("0", "false")):
            raise ValueError("unexpected SEC amendment")
    raw = parse_info_table(table)
    entries = _one(root, "formData/summaryPage/tableEntryTotal")
    total = _one(root, "formData/summaryPage/tableValueTotal")
    if not re.fullmatch(r"[0-9]{1,10}", entries) or not re.fullmatch(r"[0-9]{1,18}", total):
        raise ValueError("SEC table does not reconcile")
    issue = None
    if (int(entries) != len(raw) or int(total) <= 0 or sum(h.value for h in raw) != int(total)
            or any(not h.cusip or h.cusip == "000000000" or h.shares <= 0 for h in raw)):
        if not quarantine:
            raise ValueError("SEC table does not reconcile")
        issue = "unreconciled_table"
    if quarantine:
        omitted = root.findall("formData/summaryPage/isConfidentialOmitted")
        if len(omitted) > 1 or (omitted and (omitted[0].text or "").strip().lower() not in ("false", "0")):
            issue = "omitted_holdings"
        filing.declared_value_usd = int(total) * int(_value_multiplier(filing.report_date, filing.filing_date))
        filing.source_issue = issue
    filing.amendment_type, filing.amendment_number = kind, number
    portfolio = build_portfolio(filing.cik, label, filing.report_date, filing.form, raw,
                                filing_date=filing.filing_date)
    if issue:
        portfolio.composition_status = issue
    return portfolio


def _pending(store, cik, quarter):
    return store.conn.execute(
        """SELECT lf.cik, lf.report_date, lf.accession, p.composition_status, fn.label
           FROM latest_filings lf JOIN portfolio_filings p ON p.accession=lf.accession
           JOIN funds fn ON fn.cik=lf.cik
           WHERE p.form='13F-HR/A'
             AND p.composition_status IN ('unknown_amendment','missing_base','missing_amendment')
             AND (? IS NULL OR lf.cik=?) AND (? IS NULL OR lf.report_date=?)
           ORDER BY lf.report_date DESC, lf.cik""", (cik, cik, quarter, quarter)
    ).fetchall()


def match_stored(conn, filing: Filing, portfolio: Portfolio) -> bool:
    """Compare raw rows, not merged views. Never replace a mismatched filing."""
    row = conn.execute(
        "SELECT cik,report_date,filing_date,form,total_value,n_positions FROM filings WHERE accession=?",
        (filing.accession,),
    ).fetchone()
    if row is None:
        return False
    expected = (filing.cik, filing.report_date, filing.filing_date, filing.form,
                portfolio.total_value, len(portfolio.positions))
    if tuple(row) != expected:
        raise ValueError("stored filing mismatch")
    positions = {(r[0], r[1]): tuple(r[2:]) for r in conn.execute(
        "SELECT cusip,put_call,issuer,title_of_class,shares,value_usd FROM holdings WHERE accession=?",
        (filing.accession,),
    )}
    if positions != {k: (v.issuer, v.title_of_class, v.shares, v.value_usd)
                     for k, v in portfolio.positions.items()}:
        raise ValueError("stored holdings mismatch")
    return True


def _repair_quarter(store, client, row, filings):
    cik, quarter = row["cik"], row["report_date"]
    chain = sorted((f for f in filings if f.cik == cik and f.report_date == quarter),
                   key=lambda f: (f.filing_date, f.accession), reverse=True)
    known = {r[0] for r in store.conn.execute(
        "SELECT accession FROM filings WHERE cik=? AND report_date=?", (cik, quarter)
    )}
    accessions = {f.accession for f in chain}
    if (not chain or chain[0].accession != row["accession"] or chain[0].form != "13F-HR/A" or len(chain) > 100
            or not known.issubset(accessions) or len(accessions) != len(chain)
            or sum(f.form == "13F-HR" for f in chain) > 1):
        raise ValueError("SEC and local revision sets disagree")
    # Work backwards only to the authoritative base. A restatement stands
    # alone; older, superseded versions must not enter the composition.
    verified = []
    for filing in chain:
        pf = verified_portfolio(client, filing, row["label"], quarantine=cik in VERIFIED_CIKS)
        if filing.source_issue:
            raise ValueError("Incomplete SEC source")
        verified.append((filing, pf))
        if filing.form == "13F-HR" or filing.amendment_type == "RESTATEMENT":
            break
    else:
        raise ValueError("no SEC base found")

    conn = store.conn
    # No HTTP during a write transaction. Commit exactly one complete quarter,
    # including the before/after journal; rollback even a late chain failure.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        filing_events.capture(conn, cik, quarter, baseline=True)
        for filing, pf in reversed(verified):
            if not match_stored(conn, filing, pf):
                store._write_filing(pf, filing)
            elif filing.form == "13F-HR/A":
                previous = conn.execute(
                    "SELECT amendment_type,amendment_number FROM filing_revisions WHERE accession=?",
                    (filing.accession,),
                ).fetchone()
                if previous and (previous[0] not in (None, filing.amendment_type)
                                 or previous[1] not in (None, filing.amendment_number)):
                    raise ValueError("stored amendment metadata mismatch")
                conn.execute(
                    """INSERT INTO filing_revisions(accession,amendment_type,amendment_number,status)
                       VALUES (?,?,?,'pending') ON CONFLICT(accession) DO UPDATE SET
                       amendment_type=excluded.amendment_type, amendment_number=excluded.amendment_number""",
                    (filing.accession, filing.amendment_type, filing.amendment_number),
                )
        amendments.rebuild_quarter(conn, cik, quarter)
        current = store.load_portfolio(cik, quarter)
        if (not current or current.composition_status != "complete"
                or set(current.source_accessions) != {f.accession for f, _ in verified}
                or current.total_value != sum(pf.total_value for _, pf in verified)):
            raise ValueError("incomplete SEC amendment chain")
        refresh_units(store, {quarter})
        filing_events.capture(conn, cik, quarter)


def repair_pending(store, client, *, limit=100, cik=None, quarter=None, permitted_ciks=None):
    """Caller owns the ingestion lock and backup. A retry skips committed work."""
    if not 1 <= limit <= 100:
        raise ValueError("invalid batch size")
    pending = _pending(store, cik, quarter)
    if permitted_ciks is not None:
        pending = [row for row in pending if row["cik"] in permitted_ciks]
    selection = pending[:limit]
    batch = []
    for row in selection:
        try:
            _check_identity(row["cik"], row["report_date"])
        except (ValueError, TypeError):
            print("invalid historical CIK or quarter; skipped", flush=True)
            continue
        batch.append(row)
    repaired = 0
    indexes = {}
    for row in batch:
        manager, period = row["cik"], row["report_date"]
        try:
            if manager not in indexes:
                since = min(r["report_date"] for r in batch if r["cik"] == manager)
                indexes[manager] = client.list_13f_filings(manager, since=since)
            _repair_quarter(store, client, row, indexes[manager])
        except requests.HTTPError as error:
            if error.response is None or error.response.status_code != 404:
                raise
            indexes.setdefault(manager, [])
            status = "source_unavailable"
        except (ValueError, ET.ParseError):
            status = "unverified_chain"
        else:
            repaired += 1
            status = "repaired"
        print(f"{manager} {period} {status}", flush=True)
    return {"pending": len(pending), "repaired": repaired,
            "unresolved": len(selection) - repaired, "remaining": len(pending) - repaired}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--cik")
    parser.add_argument("--quarter")
    parser.add_argument("--apply", action="store_true", help="lock, back up, then contact EDGAR")
    args = parser.parse_args(argv)
    db = args.db
    if not db.is_file() or db.is_symlink() or any(c in str(db) for c in "?#"):
        parser.error("expected a local database file")
    if args.cik is not None:
        args.cik = args.cik.zfill(10)
    _check_identity(args.cik, args.quarter)
    if not 1 <= args.limit <= 100:
        parser.error("limit must be 1..100")
    if not args.apply:
        with Store(str(db), read_only=True) as store:
            rows = _pending(store, args.cik, args.quarter)
            print(json.dumps({"pending": len(rows), "targets": [
                {k: row[k] for k in ("cik", "report_date", "accession")} for row in rows[:args.limit]
            ]}))
        return

    import fcntl
    client = RepairClient(os.environ.get("SEC_UA", ""))
    lock = os.open(db.parent / "edgar-ingest.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise ValueError("invalid ingestion lock")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with Store(str(db), read_only=True) as source:
            if not _pending(source, args.cik, args.quarter):
                print('{"pending": 0}')
                return
            fd, backup = tempfile.mkstemp(prefix="before-13f-repair-", suffix=".db", dir=db.parent)
            os.close(fd)
            with closing(sqlite3.connect(backup)) as target:
                source.conn.backup(target)
                if target.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("backup verification failed")
            print(f"SQLite backup: {backup}", flush=True)
        with Store(str(db)) as store:
            print(json.dumps(repair_pending(store, client, limit=args.limit,
                                            cik=args.cik, quarter=args.quarter)))
    finally:
        os.close(lock)


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        raise SystemExit("Ingestion already running; no repair started.") from None
    except requests.RequestException:
        raise SystemExit("EDGAR unavailable or request limit reached. Resume later.") from None
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError):
        raise SystemExit("Repair stopped; check SEC_UA, source metadata, database and backup.") from None
