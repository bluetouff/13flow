"""Derived checks on the latest composition, never edits to SEC values."""
from __future__ import annotations

from collections import defaultdict
from contextlib import nullcontext
from statistics import median

SCHEMA = """
CREATE TABLE IF NOT EXISTS filing_unit_flags (
    accession TEXT PRIMARY KEY REFERENCES filings(accession) ON DELETE CASCADE,
    direction TEXT NOT NULL,
    divergent INTEGER NOT NULL,
    comparable INTEGER NOT NULL
);
"""


def _outliers(rows):
    """Same CUSIP, same quarter, ordinary positions only, one observation per manager.

    Compare internal units, not security prices. Require three other filers
    in agreement and repeated evidence across the portfolio. No auto-rescaling.
    """
    groups = defaultdict(list)
    for accession, cusip, value, shares in rows:
        if shares > 0 and value > 0 and cusip != "000000000":
            groups[cusip].append((accession, value / shares))
    votes = defaultdict(list)
    for group in groups.values():
        if len(group) < 4:
            continue
        center = median(value for _, value in group)
        if not center or sum(0.95 <= v / center <= 1.05 for _, v in group) < 3:
            continue
        for accession, value in group:
            ratio = value / center
            votes[accession].append(1 if 800 <= ratio <= 1200 else
                                    -1 if 1 / 1200 <= ratio <= 1 / 800 else 0)
    for accession, checks in votes.items():
        for sign, direction in ((1, "higher"), (-1, "lower")):
            count = checks.count(sign)
            if count >= 3 and count >= 0.8 * len(checks):
                yield accession, direction, count, len(checks)


def refresh_units(store, quarters=None):
    """Re-evaluate peers together, including after a replacement or amendment."""
    from .registry import ARCHIVES, active_ciks

    conn = store.conn
    known = active_ciks() | set(ARCHIVES)
    if quarters is None:
        quarters = [r[0] for r in conn.execute("SELECT DISTINCT report_date FROM filings")]
    with nullcontext() if conn.in_transaction else conn:
        for quarter in sorted(set(quarters)):
            accessions = [
                a for a, cik in conn.execute(
                    """SELECT p.accession,p.cik FROM latest_filings lf
                       JOIN portfolio_filings p ON p.accession=lf.accession
                       WHERE lf.report_date=? AND p.composition_status='complete'
                       AND p.total_value > 0""", (quarter,))
                if cik in known and (cik not in ARCHIVES or quarter < ARCHIVES[cik]["since"])
            ]
            conn.execute("""DELETE FROM filing_unit_flags WHERE accession IN
                            (SELECT accession FROM filings WHERE report_date=?)""", (quarter,))
            if len(accessions) < 4:
                continue
            marks = ",".join("?" for _ in accessions)
            rows = conn.execute(
                f"""SELECT accession,cusip,value_usd,shares FROM share_portfolio_holdings
                    WHERE accession IN ({marks}) AND put_call=''""", accessions)
            conn.executemany("INSERT INTO filing_unit_flags VALUES (?,?,?,?)", _outliers(rows))
