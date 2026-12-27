"""Daily 13F discovery. The SEC cumulative index replaces per-CIK polling.

No document URLs from index data are dereferenced. SQLite accessions are the
resume cursor; withdrawals and changed identities require operator review.
"""
from __future__ import annotations

import gzip
import io
import logging
import re
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from requests import HTTPError, Timeout

from .db import Store
from .quality_release import import_issue
from .registry import ADDITIONAL_MANAGERS
from .edgar import WWW_HOST
from .tracker import Tracker
from .watch_metrics import ACCESSION, quarters


def quarter(day):
    return day.year, (day.month - 1) // 3 + 1


def previous(key):
    year, q = key
    return (year, q - 1) if q > 1 else (year - 1, 4)


def index_rows(content, key, today, ciks):
    """Check gzip CRC, coverage date and identity before selecting any managers."""
    with gzip.GzipFile(fileobj=io.BytesIO(content)) as packed:
        raw = packed.read(64_000_001)
    if len(raw) > 64_000_000 or not raw.endswith((b".txt", b".txt\n", b".txt\r\n")):
        raise ValueError("Invalid SEC index size")
    lines = iter(raw.decode("latin-1").split("\n"))
    header = next(lines)
    stamp = next(lines, "").strip()
    if "Master Index of EDGAR" not in header or not stamp.startswith("Last Data Received:"):
        raise ValueError("Invalid SEC index header")
    through = datetime.strptime(stamp.split(":", 1)[1].strip(), "%B %d, %Y").date()
    if quarter(through) != key or through > today:
        raise ValueError("Unexpected SEC index period")
    end = date(key[0]+1, 1, 1) if key[1] == 4 else date(key[0], key[1]*3+1, 1)
    if (min(today, end) - through).days > 4:
        raise ValueError("Stale SEC index")
    for line in lines:
        if line.strip() == "CIK|Company Name|Form Type|Date Filed|Filename":
            break
    if not re.fullmatch("-{5,}", next(lines, "").strip()):
        raise ValueError("Missing SEC index columns")
    found = {}
    count = 0
    for line in lines:
        if not line.strip():
            continue
        fields = line.rstrip("\r").rsplit("|", 3)
        if len(fields) != 4 or "|" not in fields[0]:
            raise ValueError("Invalid SEC index row")
        name, form, filed, path = fields
        cik = name.partition("|")[0]
        if not re.fullmatch("[0-9]{1,10}", cik):
            raise ValueError("Invalid SEC manager")
        count += 1
        if form not in ("13F-HR", "13F-HR/A") or cik.zfill(10) not in ciks:
            continue
        match = re.fullmatch(r"edgar/data/([0-9]{1,10})/([0-9]{10}-[0-9]{2}-[0-9]{6})\.txt", path)
        day = date.fromisoformat(filed)
        if (not match or int(match[1]) != int(cik) or day > through
                or quarter(day) != key or match[2] in found):
            raise ValueError("Inconsistent SEC filing")
        found[match[2]] = (cik.zfill(10), form, filed)
    if not count:
        raise ValueError("Empty SEC index")
    return through, found


def fetch_index(client, key):
    year, q = key
    url = f"{WWW_HOST}/Archives/edgar/full-index/{year}/QTR{q}/master.gz"
    client._limiter.wait()
    limit = time.monotonic() + 90
    with client._session.get(url, timeout=client._timeout, allow_redirects=False, stream=True) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Unexpected SEC index response")
        raw = bytearray()
        for block in response.iter_content(64 * 1024):
            if time.monotonic() > limit or len(raw) + len(block) > 16_000_000:
                raise ValueError("SEC index exceeded budget")
            raw.extend(block)
        return raw


def plan(store, funds, client, today, max_quarters=2):
    roster = {f.cik.zfill(10): f for f in funds if f.cik}
    if not roster or len(roster) != len(funds):
        raise ValueError("Invalid daily registry")
    stored = {}
    tracked = {}
    for acc, cik, form, filed, report in store.conn.execute(
            "SELECT accession,cik,form,filing_date,report_date FROM filings"):
        if cik in roster:
            stored[acc] = (cik, form, filed)
            tracked.setdefault(cik, set()).add(report)
    current = quarter(today - timedelta(days=1))
    # Reconcile the preceding quarter daily as well, including rollover.
    # Previous indexes contain withdrawals not reflected in the daily feed.
    periods = [current, previous(current)]
    if today.weekday() == 6:
        periods.extend([previous(periods[1]), previous(previous(periods[1]))])
    selected = {cik: {} for cik in roster.keys() - tracked.keys()}
    for key in periods:
        through, records = index_rows(fetch_index(client, key), key, today, roster)
        for acc, (cik, form, filed) in stored.items():
            if (form in ("13F-HR", "13F-HR/A") and filed and filed <= through.isoformat()
                    and quarter(date.fromisoformat(filed)) == key and records.get(acc) != stored[acc]):
                raise ValueError("SEC correction or withdrawal requires reconciliation")
        for acc, identity in records.items():
            if acc in stored:
                if stored[acc] != identity:
                    raise ValueError("SEC identity changed")
            else:
                cik, _, filed = identity
                history = tracked.get(cik, set())
                # A filing predating the earliest retained quarter cannot amend
                # any retained period. Do not relist it on every reconciliation.
                if len(history) >= max_quarters and filed < min(history):
                    continue
                selected.setdefault(cik, {})[acc] = identity
    # This legacy seed identifies Sequoia Fund Inc. (N-CEN), not its 13F
    # manager Ruane, Cunniff & Goldfarb L.P. (CIK 0001720792). Never substitute
    # a different filer or change the published registry during a daily poll.
    sequoia = "0000089043"
    if sequoia in selected and roster[sequoia].label == "Ruane Cunniff":
        if selected[sequoia] or sequoia in tracked:
            raise ValueError("Sequoia 13F identity requires reconciliation")
        logging.getLogger(__name__).warning("Sequoia Fund 0000089043 has no indexed 13F. Ruane entry deferred.")
        del selected[sequoia]
    return [(roster[cik], selected[cik]) for cik in sorted(selected)]


def _defer(cik, error):
    # Restriction and backoff responses propagate to stop the whole SEC job.
    reason, _ = import_issue(error)
    logging.getLogger(__name__).warning("New 13F manager %s deferred: %s", cik, reason)


def _pending(client, db_path, cik, expected, today, max_quarters):
    since = min([today - timedelta(days=93 * (max_quarters + 2)),
                 *(date.fromisoformat(v[2]) for v in expected.values())])
    filings = client.list_13f_filings(cik, since=since.isoformat())
    by_id = {f.accession: f for f in filings}
    for f in filings:
        if (not ACCESSION.fullmatch(f.accession) or f.form not in ("13F-HR", "13F-HR/A")
                or f.cik != cik or not f.report_date or quarters(f.report_date)[0] != f.report_date
                or not f.report_date <= date.fromisoformat(f.filing_date).isoformat() <= today.isoformat()):
            raise ValueError("Malformed SEC submission")
    if len(by_id) != len(filings) or any(
            a not in by_id or (by_id[a].cik, by_id[a].form, by_id[a].filing_date) != v
            for a, v in expected.items()):
        raise ValueError("SEC index and submissions disagree")
    periods = sorted({f.report_date for f in filings}, reverse=True)
    wanted = set(periods[:max_quarters])
    with Store(str(db_path), read_only=True) as store:
        known = store.stored_accessions(cik)
        tracked = set(store.quarters(cik))
    # Never backfill an unrelated historical portfolio on a routine poll.
    wanted.update(by_id[a].report_date for a in expected if by_id[a].report_date in tracked)
    pending = sorted((f for f in filings if f.report_date in wanted and f.accession not in known),
                     key=lambda f: (f.report_date, f.filing_date, f.accession))
    if not pending and not known:
        raise ValueError("No current filing for new manager")
    return pending


def sync(client, db_path, funds, *, resolver_factory, max_quarters=2, today=None):
    """Resume by accession. Never fetch the existing part of an amendment chain."""
    today = today or datetime.now(ZoneInfo("America/New_York")).date()
    if not Path(db_path).is_file() or max_quarters is None or not 1 <= max_quarters <= 12:
        raise ValueError("Daily discovery requires an initialized database and a bounded window")
    with Store(str(db_path), read_only=True) as store:
        jobs = plan(store, funds, client, today, max_quarters)
        # Managers absent after an incomplete expansion are retried by plan()
        # until their first complete chain can be saved as one transaction.
        additions = {f.cik.zfill(10) for f in ADDITIONAL_MANAGERS}
        additions.difference_update(row[0] for row in store.conn.execute(
            "SELECT cik FROM funds UNION SELECT cik FROM filings"))
    tracker = Tracker(client)
    total = positions = 0
    batch = []

    def commit():
        if batch:
            with Store(str(db_path)) as writer:
                writer.save_batch(batch)
            batch.clear()

    for fund, expected in jobs:
        cik = fund.cik.zfill(10)
        try:
            pending = _pending(client, db_path, cik, expected, today, max_quarters)
        except (HTTPError, Timeout, ValueError) as error:
            if cik not in additions:
                raise
            _defer(cik, error)
            continue
        if not pending:
            continue
        if resolver_factory is not None:
            tracker.resolver = resolver_factory()
            resolver_factory = None
        try:
            pairs = [(tracker.portfolio_for_filing(fund, f), f) for f in pending]
        except (HTTPError, Timeout, ValueError) as error:
            if cik not in additions:
                raise
            _defer(cik, error)
            continue
        batch.append((pairs, fund.manager))
        positions += sum(len(pf.positions) for pf, _ in pairs)
        total += len(pairs)
        if len(batch) >= 32 or positions >= 50_000:
            commit()
            positions = 0
    commit()
    return total
