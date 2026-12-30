"""Rolling, read-only 13F comparison. Write only to the companion's own cache."""
from datetime import date
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

from .annual_financials import ACCESSION, CIK
from .confluence_cache import database_stamp, snapshot_stamp
from .confluence_checkpoint import atomic_json
from .form4_insights import read_json
from .stock_splits import comparison_revision, split_between
from .validation_conviction import History, movement, thresholds
from .validation_units import ShareBook, review_quarter
from .watch_metrics import quarters

DIRECTORY = "relative-90"
VERSION = 2
LIMIT = 2_000_000


def periods(latest):
    dates = quarters(latest)
    return list(reversed(dates + [quarters(dates[-1])[1]]))


def _quarter(conn, period, managers, today):
    """Single original filings only. Never reconstruct amended holdings by addition."""
    rows = {}
    for acc, cik, filed in conn.execute("""
        SELECT accession, cik, filing_date FROM filings
        WHERE report_date=? AND form='13F-HR' AND source_issue IS NULL
          AND cik NOT IN (SELECT cik FROM filings WHERE report_date=? GROUP BY cik HAVING COUNT(*)>1)
          AND accession NOT IN (SELECT accession FROM filing_components)
    """, (period, period)):
        if (cik in managers and CIK.fullmatch(cik) and ACCESSION.fullmatch(acc)
                and period < filed <= today.isoformat()):
            rows[acc] = ShareBook(cik, acc, date.fromisoformat(period), date.fromisoformat(filed),
                                  date.fromisoformat(filed), {})
    for acc, code, value, shares in conn.execute("""
        SELECT h.accession, cusip, value_usd, shares FROM holdings h JOIN filings f USING(accession)
        WHERE report_date=? AND put_call='' AND sh_prn_type='SH'
    """, (period,)):
        if acc not in rows:
            continue
        holdings = rows[acc].positions
        if not (code and re.fullmatch(r"[A-Z0-9]{9}", code) and code != "000000000" and code not in holdings
                and shares and 0 < shares < 2**53 and int(shares) == shares
                and value is not None and 0 <= value < 2**53 and int(value) == value):
            del rows[acc]
            continue
        holdings[code] = (int(shares), int(value))
    reviews = review_quarter(list(rows.values()), date.fromisoformat(period), today)
    return {book.cik: [acc, book.filed.isoformat(), reviews[acc].raw_value,
                       int(reviews[acc].adjustment * 1000), book.positions]
            for acc, book in rows.items() if reviews[acc].adjustment and reviews[acc].raw_value}


def _history(left, right, prior, current):
    result = {}
    for cik in left.keys() & right.keys():
        a, b = left[cik], right[cik]
        up, down = [], []
        for code in a[4].keys() | b[4].keys():
            if split_between(code, prior, current):
                continue
            v = movement(a[4].get(code), b[4].get(code), a[2], b[2], prior_scale=a[3], current_scale=b[3])
            if v:
                (up if v > 0 else down).append(abs(v))
        result[cik] = History(current, tuple(up), tuple(down))
    return result


def _profiles(history, left, right, current):
    result = {}
    for cik in sorted(left.keys() & right.keys()):
        series = [records.get(cik) for records in history]
        cutoff = thresholds(series, current)
        if cutoff:
            result[cik] = [left[cik][:4], right[cik][:4], *cutoff, sum(h is not None for h in series),
                           sum(len(h.increases) for h in series if h),
                           sum(len(h.decreases) for h in series if h)]
    return result


def _file_key(path):
    try:
        return snapshot_stamp(path)
    except FileNotFoundError:
        return None


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _historical(conn, path, period, comparable, today):
    """Keep the reconciled quarter intact when the market DB covers only part of it."""
    snapshot = read_json(path, 96_000_000)
    if (not isinstance(snapshot, dict) or snapshot["period"] != period
            or not period < snapshot["as_of"] <= today.isoformat()
            or not isinstance(snapshot["books"], dict)):
        raise ValueError("Mismatched historical book")
    # A missing local row is normal for managers added recently. An amendment,
    # conflict or unresolved filing, however, must veto the archived original.
    local = {}
    for cik, acc, filed, form, issue, composite in conn.execute("""
        SELECT cik, accession, filing_date, form, source_issue,
               EXISTS (SELECT 1 FROM filing_components fc WHERE fc.accession = f.accession)
        FROM filings f WHERE report_date=?
    """, (period,)):
        local[cik] = ((acc, filed) if cik not in local and form == '13F-HR'
                      and issue is None and not composite else None)
    books = snapshot["books"]
    result = {}
    for c, row in books.items():
        if (c in comparable and ACCESSION.fullmatch(row[0]) and period < row[1] <= snapshot["as_of"]
                and (c not in local or local[c] == (row[0], row[1]))
                and row[3] in (1, 1000, 1000000) and row[2] > 0
                and sum(v for n, v in row[4].values()) == row[2]):
            result[c] = row
    return result


def prepare(cache, db, conn, comparable, today):
    """Called under the ingestion lock. Reuse unchanged books on Form 4-only runs."""
    directory = Path(cache) / DIRECTORY
    history = directory / "history"
    if directory.is_symlink() or history.is_symlink():
        raise ValueError("Invalid history directory")
    history.mkdir(mode=0o750, parents=True, exist_ok=True)
    target = directory / "profiles.json"
    db_key = _digest(database_stamp(Path(db)))
    latest, = conn.execute("SELECT MAX(report_date) FROM latest_filings").fetchone()
    dates = periods(latest)
    if not 0 <= (today - date.fromisoformat(latest)).days <= 180:
        raise ValueError("Stale quarter")
    prior = read_json(target, LIMIT)
    def key():
        return _digest([VERSION, db_key, sorted(comparable), [
            (d, comparison_revision(d), _file_key(history / (d + ".json"))) for d in dates]])
    if (isinstance(prior, dict) and prior.get("key") == key() and prior["as_of"] <= today.isoformat()
            and isinstance(prior.get("managers"), dict)):
        return prior
    native = {d for d, in conn.execute("SELECT DISTINCT report_date FROM filings")}
    if not set(dates[-2:]) <= native:
        raise ValueError("Consecutive current 13F filings required")
    left = {}
    series = []
    sizes = {}
    for i, d in enumerate(dates):
        path = history / (d + ".json")
        if i < len(dates) - 2 and path.exists():
            right = _historical(conn, path, d, comparable, today)
        elif d in native:
            right = _quarter(conn, d, comparable, today)
            if not right:
                raise ValueError("No complete books in quarter")
            atomic_json(path, {"period": d, "as_of": today.isoformat(), "books": right})
        else:
            right = {}
        sizes[d] = len(right)
        if i == len(dates) - 1:
            break
        if i:
            series.append(_history(left, right, dates[i-1], d))
        # The last comparison uses only the prior filing metadata. Release the
        # positions before reconciling the current quarter in the collector.
        left = {c: row[:4] for c, row in right.items()} if i == len(dates) - 2 else right
        del right
    profiles = _profiles(series, left, right, latest)
    if db_key != _digest(database_stamp(Path(db))):
        raise ValueError("Market changed during preparation")
    result = dict(version=VERSION, key=key(), market=db_key, as_of=today.isoformat(), sizes=sizes,
                  quarters=dates[-2:], managers=profiles)
    atomic_json(target, result)
    return result


@lru_cache(maxsize=2)
def _read(path, stamp):
    data = read_json(path, LIMIT)
    return data if stamp == snapshot_stamp(path) else None


def read_profiles(cache, db, today):
    directory = Path(cache) / DIRECTORY
    if directory.is_symlink():
        return None
    try:
        path = directory / "profiles.json"
        data = _read(path, snapshot_stamp(path))
        if (data["version"] == VERSION and data["market"] == _digest(database_stamp(Path(db)))
                and data["as_of"] <= today.isoformat() and isinstance(data["managers"], dict)
                and 0 <= (today - date.fromisoformat(data["quarters"][1])).days <= 180):
            return data
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        pass
    return None
