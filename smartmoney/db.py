"""
Persistence layer (SQLite).

Turns isolated 13F snapshots into a queryable time series. SQLite keeps us
dependency-free for now; the SQL is kept portable so a Postgres swap later is
mechanical (window functions + a view, both supported there too).

Design notes:
  - A stored FILING is a portfolio snapshot, keyed by its accession number.
  - Amendments (13F-HR/A) share a (cik, report_date) with the original. The
    `latest_filings` selects the latest revision. Explicit RESTATEMENT and
    NEW HOLDINGS metadata compose portfolios through read-only views; raw
    filings remain intact. Unknown chains are excluded by the quality gate.
  - CUSIP is the reliable grouping key (that's its job); ticker is carried along as
    a display label via MAX(), so funds enriched at different times don't fragment.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone
from typing import Optional

from .edgar import Filing
from .portfolio import Portfolio, Position
from . import amendments, filing_checks, filing_events

SCHEMA = """
CREATE TABLE IF NOT EXISTS funds (
    cik      TEXT PRIMARY KEY,
    label    TEXT NOT NULL,
    manager  TEXT
);

CREATE TABLE IF NOT EXISTS filings (
    accession    TEXT PRIMARY KEY,
    cik          TEXT NOT NULL REFERENCES funds(cik),
    form         TEXT NOT NULL,
    filing_date  TEXT,
    report_date  TEXT NOT NULL,
    total_value  REAL,
    n_positions  INTEGER,
    fetched_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_filings_cik_period ON filings(cik, report_date);

CREATE TABLE IF NOT EXISTS holdings (
    accession      TEXT NOT NULL REFERENCES filings(accession) ON DELETE CASCADE,
    cusip          TEXT NOT NULL,
    put_call       TEXT NOT NULL DEFAULT '',
    issuer         TEXT,
    title_of_class TEXT,
    ticker         TEXT,
    figi_name      TEXT,
    ticker_source  TEXT,
    ticker_confidence REAL,
    value_usd      REAL NOT NULL,
    shares         REAL NOT NULL,
    weight         REAL NOT NULL,
    PRIMARY KEY (accession, cusip, put_call)
);
CREATE INDEX IF NOT EXISTS ix_holdings_cusip  ON holdings(cusip);
CREATE INDEX IF NOT EXISTS ix_holdings_ticker ON holdings(ticker);

-- Alert subscriptions: who watches which fund, on which channel.
CREATE TABLE IF NOT EXISTS subscriptions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     TEXT NOT NULL,
    cik         TEXT NOT NULL,
    channel     TEXT NOT NULL,             -- console | webhook | email
    target      TEXT NOT NULL DEFAULT '',  -- url / email address (empty for console)
    active      INTEGER NOT NULL DEFAULT 1,
    created_at  TEXT,
    UNIQUE(user_id, cik, channel, target)
);
CREATE INDEX IF NOT EXISTS ix_subs_cik ON subscriptions(cik, active);

-- Delivery log = idempotency boundary. One row per (subscription, accession).
CREATE TABLE IF NOT EXISTS deliveries (
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    accession       TEXT NOT NULL,
    status          TEXT NOT NULL,         -- sent | primed | failed
    error           TEXT,
    delivered_at    TEXT,
    PRIMARY KEY (subscription_id, accession)
);

"""


def _cik_filter(ciks: set[str] | None, column: str = "lf.cik") -> tuple[str, tuple[str, ...]]:
    if ciks is None:
        return "", ()
    if not ciks:
        return " AND 1=0", ()
    normalized = tuple(sorted(c.zfill(10) for c in ciks))
    placeholders = ",".join("?" for _ in normalized)
    return f" AND {column} IN ({placeholders})", normalized


def _contended(exc: sqlite3.OperationalError) -> bool:
    # Python 3.10 has no sqlite_errorcode. Do not retry I/O or schema errors.
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return str(exc) in ("database is locked", "database table is locked")
    return (code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def finish_snapshot(conn: sqlite3.Connection, *, timeout: float = 30.0) -> None:
    """Finish an already committed writer just before closing its connection."""
    if conn.in_transaction:
        raise RuntimeError("Cannot publish an uncommitted snapshot")
    if not conn.execute("PRAGMA database_list").fetchone()[2]:  # In-memory store.
        return

    # An idle WAL reader can prevent the switch even after a successful
    # checkpoint. SQLite can return BUSY immediately, ignoring busy_timeout.
    # Bound both steps together and never replay writes or network calls.
    deadline = time.monotonic() + timeout
    conn.execute("PRAGMA busy_timeout=0")
    delay = 0.05
    while True:
        try:
            busy, _, _ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if not busy:
                mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
                if mode == "delete":
                    return
                if mode != "wal":
                    raise RuntimeError("Unexpected SQLite snapshot journal mode")
        except sqlite3.OperationalError as exc:
            if not _contended(exc):
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise sqlite3.OperationalError("SQLite snapshot still busy after commit")
        time.sleep(min(delay, remaining))
        delay = min(delay * 2, 0.5)


class Store:
    def __init__(self, path: str = "smartmoney.db", read_only: bool = False):
        self.read_only = read_only
        if read_only:
            # Open-mode web workers connect read-only: the process physically cannot
            # write the database. No schema creation/migration (the file is a snapshot
            # produced offline by the ingest CLI; checkpoint its WAL after ingest).
            self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            self.conn.row_factory = sqlite3.Row
            if not self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='view' AND name='portfolio_filings'"
            ).fetchone():
                amendments.install_legacy_read_views(self.conn)
            if not self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='filing_unit_flags'"
            ).fetchone():
                self.conn.execute("""CREATE TEMP VIEW filing_unit_flags AS
                    SELECT NULL AS accession, NULL AS direction, NULL AS divergent,
                           NULL AS comparable WHERE 0""")
            if not self.conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='view' AND name='share_portfolio_holdings'"
            ).fetchone():
                self.conn.execute("CREATE TEMP VIEW share_portfolio_holdings AS SELECT * FROM portfolio_holdings")
            return
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA + filing_checks.SCHEMA)
        self._migrate()
        self.conn.executescript("BEGIN IMMEDIATE;\n" + amendments.SCHEMA + filing_events.SCHEMA + "\nCOMMIT;")
        self.conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after a DB was first created (idempotent)."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(holdings)")}
        for col, decl in (("ticker_source", "TEXT"), ("ticker_confidence", "REAL"),
                          ("sh_prn_type", "TEXT NOT NULL DEFAULT 'SH'")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE holdings ADD COLUMN {col} {decl}")
        if "source_issue" not in {r["name"] for r in self.conn.execute("PRAGMA table_info(filings)")}:
            self.conn.execute("ALTER TABLE filings ADD COLUMN source_issue TEXT")

    def close(self) -> None:
        try:
            if not self.read_only:
                self.conn.commit()
                finish_snapshot(self.conn)
        finally:
            self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # --- write -------------------------------------------------------------
    def upsert_fund(self, cik: str, label: str, manager: Optional[str] = None) -> None:
        with self.conn:
            self._write_fund(cik, label, manager)

    def _write_fund(self, cik: str, label: str, manager: Optional[str]) -> None:
        self.conn.execute(
            """INSERT INTO funds(cik, label, manager) VALUES (?,?,?)
               ON CONFLICT(cik) DO UPDATE SET label=excluded.label,
                                              manager=COALESCE(excluded.manager, funds.manager)""",
            (cik.zfill(10), label, manager),
        )

    def has_filing(self, accession: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM filings WHERE accession=?", (accession,))
        return cur.fetchone() is not None

    def stored_accessions(self, cik: str) -> set[str]:
        cur = self.conn.execute("SELECT accession FROM filings WHERE cik=?", (cik.zfill(10),))
        return {r["accession"] for r in cur.fetchall()}

    def unclassified_amendments(self, cik: str) -> set[str]:
        return {r["accession"] for r in self.conn.execute(
            """SELECT f.accession FROM filings f
               LEFT JOIN filing_revisions r ON r.accession=f.accession
               WHERE f.cik=? AND f.form='13F-HR/A' AND r.accession IS NULL""",
            (cik.zfill(10),),
        )}

    def save_portfolio(self, pf: Portfolio, filing: Filing, manager: Optional[str] = None) -> None:
        self.save_filings([(pf, filing)], manager)

    def save_filings(self, pairs: list[tuple[Portfolio, Filing]], manager: Optional[str] = None) -> None:
        """Publish one manager's revisions atomically, checking peers once per quarter."""
        if not pairs:
            return
        self.save_batch([(pairs, manager)])

    def save_batch(self, groups):
        """One commit per bounded batch, one peer check per affected period."""
        affected = set()
        for pairs, manager in groups:
            cik = pairs[0][1].cik.zfill(10)
            if any(f.cik.zfill(10) != cik or p.cik.zfill(10) != cik for p, f in pairs):
                raise ValueError("Mixed reporting managers")
            affected.update((cik, f.report_date) for _, f in pairs)
        with self.conn:
            for pairs, manager in groups:
                self._write_fund(pairs[0][1].cik.zfill(10), pairs[0][0].fund_label, manager)
            for cik, period in sorted(affected):
                filing_events.capture(self.conn, cik, period, baseline=True)
            for pairs, _ in groups:
                for pf, filing in pairs:
                    self._write_filing(pf, filing)
            for cik, period in sorted(affected):
                amendments.rebuild_quarter(self.conn, cik, period)
            filing_checks.refresh_units(self, {period for _, period in affected})
            for cik, period in sorted(affected):
                filing_events.capture(self.conn, cik, period)

    def _write_filing(self, pf: Portfolio, filing: Filing) -> None:
        """Write one accession inside the caller’s quarter transaction."""
        cik = filing.cik.zfill(10)
        prior = self.conn.execute("SELECT cik,report_date FROM filings WHERE accession=?",
                                  (filing.accession,)).fetchone()
        if prior and tuple(prior) != (cik, filing.report_date):
            raise ValueError("SEC accession already belongs to another manager or quarter")
        self.conn.execute(
            """INSERT INTO filings(accession, cik, form, filing_date, report_date,
                                   total_value, n_positions, fetched_at, source_issue)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(accession) DO UPDATE SET
                   form=excluded.form, filing_date=excluded.filing_date,
                   report_date=excluded.report_date, total_value=excluded.total_value,
                   n_positions=excluded.n_positions, fetched_at=excluded.fetched_at,
                   source_issue=excluded.source_issue""",
            (
                filing.accession, cik, filing.form, filing.filing_date,
                filing.report_date, pf.total_value if filing.declared_value_usd is None else filing.declared_value_usd,
                len(pf.positions), datetime.now(timezone.utc).isoformat(timespec="seconds"), filing.source_issue,
            ),
        )
        # Replace holdings for this accession (idempotent re-save).
        self.conn.execute("DELETE FROM holdings WHERE accession=?", (filing.accession,))
        self.conn.executemany(
            """INSERT INTO holdings(accession, cusip, put_call, issuer, title_of_class,
                                    ticker, figi_name, ticker_source, ticker_confidence,
                                    value_usd, shares, weight, sh_prn_type)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            [
                (filing.accession, p.cusip, p.put_call, p.issuer, p.title_of_class,
                 p.ticker, p.figi_name, p.ticker_source, p.ticker_confidence,
                 p.value_usd, p.shares, p.weight, p.sh_prn_type)
                for p in pf.positions.values()
            ],
        )
        self.conn.execute(
            """INSERT INTO filing_revisions(accession,amendment_type,amendment_number,status)
               VALUES (?,?,?,'pending') ON CONFLICT(accession) DO UPDATE SET
               amendment_type=excluded.amendment_type,
               amendment_number=excluded.amendment_number""",
            (filing.accession, filing.amendment_type, filing.amendment_number),
        )

    # --- read --------------------------------------------------------------
    def _fund_label(self, cik: str) -> str:
        r = self.conn.execute("SELECT label FROM funds WHERE cik=?", (cik,)).fetchone()
        return r["label"] if r else cik

    def quarters(self, cik: str) -> list[str]:
        cur = self.conn.execute(
            "SELECT DISTINCT report_date FROM filings WHERE cik=? ORDER BY report_date", (cik.zfill(10),)
        )
        return [r["report_date"] for r in cur.fetchall()]

    def previous_quarter(self, cik: str, report_date: str) -> Optional[str]:
        r = self.conn.execute(
            """SELECT MAX(report_date) AS prev FROM filings
               WHERE cik=? AND report_date < ?""",
            (cik.zfill(10), report_date),
        ).fetchone()
        return r["prev"] if r and r["prev"] else None

    def _accession_for(self, cik: str, report_date: Optional[str]) -> Optional[sqlite3.Row]:
        if report_date is None:
            return self.conn.execute(
                """SELECT lf.accession, lf.report_date FROM latest_filings lf
                   WHERE lf.cik=? ORDER BY lf.report_date DESC LIMIT 1""",
                (cik.zfill(10),),
            ).fetchone()
        return self.conn.execute(
            "SELECT accession, report_date FROM latest_filings WHERE cik=? AND report_date=?",
            (cik.zfill(10), report_date),
        ).fetchone()

    def load_portfolio(self, cik: str, report_date: Optional[str] = None) -> Optional[Portfolio]:
        cik = cik.zfill(10)
        row = self._accession_for(cik, report_date)
        if row is None:
            return None
        return self.load_filing_portfolio(row["accession"])

    def load_filing_portfolio(self, accession: str) -> Optional[Portfolio]:
        """Load the composition belonging to this exact filing, including older revisions."""
        finfo = self.conn.execute(
            """SELECT f.*, u.direction FROM portfolio_filings f
               LEFT JOIN filing_unit_flags u ON u.accession=f.accession WHERE f.accession=?""",
            (accession,)
        ).fetchone()
        if finfo is None:
            return None
        cik = finfo["cik"]
        pf = Portfolio(cik=cik, fund_label=self._fund_label(cik),
                       report_date=finfo["report_date"], form=finfo["form"],
                       composition_status=finfo["composition_status"],
                       unit_mismatch=finfo["direction"] is not None,
                       source_accessions=finfo["source_accessions"].split(","))
        # A single-source filing does not need the aggregate/window view.
        query = ("SELECT * FROM portfolio_holdings WHERE accession=?" if len(pf.source_accessions) > 1
                 else "SELECT * FROM holdings WHERE accession=?")
        for h in self.conn.execute(query, (accession,)):
            if h["cusip"] == "000000000":  # legacy placeholder; preserve the raw SQLite row
                continue
            pos = Position(
                cusip=h["cusip"], issuer=h["issuer"], title_of_class=h["title_of_class"],
                put_call=h["put_call"], value_usd=h["value_usd"], shares=h["shares"],
                sh_prn_type=h["sh_prn_type"] if "sh_prn_type" in h.keys() else "SH",
                weight=h["weight"], ticker=h["ticker"], figi_name=h["figi_name"],
                ticker_source=h["ticker_source"], ticker_confidence=h["ticker_confidence"],
            )
            pf.positions[pos.key] = pos
        return pf

    def latest_portfolios(self, cik: str, n: int = 2) -> list[Portfolio]:
        qs = self.quarters(cik)[-n:][::-1]  # newest first
        out = [self.load_portfolio(cik, q) for q in qs]
        return [p for p in out if p is not None]

    # --- SQL analytics -----------------------------------------------------
    def consensus_holdings(
        self,
        report_date: str,
        min_funds: int = 3,
        ciks: set[str] | None = None,
    ) -> list[dict]:
        """Stocks held by >= min_funds funds at a given quarter-end (long stock only)."""
        cik_sql, cik_args = _cik_filter(ciks)
        cur = self.conn.execute(
            f"""
            WITH selected AS MATERIALIZED (
                SELECT lf.accession, lf.cik
                FROM latest_filings lf
                JOIN portfolio_filings pf ON pf.accession = lf.accession
                WHERE lf.report_date = ? {cik_sql}
                  AND pf.composition_status = 'complete' AND pf.total_value > 0
                  AND NOT EXISTS (SELECT 1 FROM filing_unit_flags u WHERE u.accession=lf.accession)
            )
            SELECT h.cusip                         AS cusip,
                   MAX(h.ticker)                   AS ticker,
                   MAX(h.issuer)                   AS issuer,
                   COUNT(DISTINCT lf.cik)          AS n_funds,
                   SUM(h.value_usd)                AS total_value,
                   GROUP_CONCAT(DISTINCT fn.label) AS funds
            FROM selected lf
            JOIN share_portfolio_holdings h ON h.accession = lf.accession AND h.put_call = ''
            JOIN funds fn   ON fn.cik = lf.cik
            WHERE h.accession IN (SELECT accession FROM selected)
              AND h.cusip NOT IN ('','000000000') AND h.shares > 0 AND h.value_usd > 0
            GROUP BY h.cusip
            HAVING n_funds >= ?
            ORDER BY n_funds DESC, total_value DESC
            """,
            (report_date, *cik_args, min_funds),
        )
        return [dict(r) for r in cur.fetchall()]

    def conviction_timeline(self, cik: str, cusip: str) -> list[dict]:
        """One position's shares / value / weight across all stored quarters."""
        cur = self.conn.execute(
            """
            SELECT lf.report_date AS report_date, h.shares AS shares,
                   h.value_usd AS value_usd, h.weight AS weight
            FROM latest_filings lf
            JOIN share_portfolio_holdings h ON h.accession = lf.accession
            JOIN portfolio_filings p ON p.accession=lf.accession
            WHERE lf.cik = ? AND h.cusip = ? AND h.put_call = ''
              AND p.composition_status='complete' AND h.shares>0 AND h.value_usd>0
              AND lf.accession NOT IN (SELECT accession FROM filing_unit_flags)
            ORDER BY lf.report_date
            """,
            (cik.zfill(10), cusip.upper()),
        )
        return [dict(r) for r in cur.fetchall()]

    def holders(self, cusip: str, report_date: str) -> list[dict]:
        """Which funds held a CUSIP at a quarter-end, and how much."""
        cur = self.conn.execute(
            """
            SELECT fn.label AS fund, h.value_usd AS value_usd,
                   h.shares AS shares, h.weight AS weight
            FROM latest_filings lf
            JOIN share_portfolio_holdings h ON h.accession = lf.accession AND h.put_call = ''
            JOIN funds fn   ON fn.cik = lf.cik
            WHERE lf.report_date = ? AND h.cusip = ?
            ORDER BY h.value_usd DESC
            """,
            (report_date, cusip.upper()),
        )
        return [dict(r) for r in cur.fetchall()]

    # --- resolution coverage / long tail ----------------------------------
    def coverage(self, report_date: Optional[str] = None, ciks: set[str] | None = None) -> dict:
        """Ticker-resolution coverage by fund + overall (long stock only)."""
        conditions = []
        args: list[str] = []
        if report_date:
            conditions.append("lf.report_date = ?")
            args.append(report_date)
        if ciks is not None:
            if not ciks:
                conditions.append("1=0")
            else:
                placeholders = ",".join("?" for _ in ciks)
                conditions.append(f"lf.cik IN ({placeholders})")
                args.extend(sorted(c.zfill(10) for c in ciks))
        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        cur = self.conn.execute(
            f"""
            WITH selected AS (
                SELECT lf.cik, lf.report_date, lf.accession FROM latest_filings lf
                {where}
            )
            SELECT fn.label AS fund, lf.report_date AS report_date,
                   COUNT(*) AS n,
                   SUM(CASE WHEN h.ticker IS NOT NULL AND h.ticker<>'' THEN 1 ELSE 0 END) AS n_res,
                   SUM(h.value_usd) AS val,
                   SUM(CASE WHEN h.ticker IS NOT NULL AND h.ticker<>'' THEN h.value_usd ELSE 0 END) AS val_res
            FROM selected lf
            JOIN share_portfolio_holdings h ON h.accession = lf.accession AND h.put_call = ''
            JOIN funds fn   ON fn.cik = lf.cik
            WHERE h.accession IN (SELECT accession FROM selected)
            GROUP BY lf.cik
            ORDER BY (val - val_res) DESC
            """,
            tuple(args),
        )
        per_fund = [dict(r) for r in cur.fetchall()]
        tot = sum(r["val"] or 0 for r in per_fund) or 1.0
        tot_res = sum(r["val_res"] or 0 for r in per_fund)
        for r in per_fund:
            r["value_share"] = (r["val_res"] / r["val"]) if r["val"] else None
        return {"overall_value_share": tot_res / tot, "value_unresolved": tot - tot_res,
                "per_fund": per_fund}

    def unresolved_holdings(
        self,
        report_date: Optional[str] = None,
        ciks: set[str] | None = None,
    ) -> list[dict]:
        """The tail: unresolved CUSIPs aggregated across funds, biggest dollar first."""
        filters = []
        args: list[str] = []
        if report_date:
            filters.append("lf.report_date = ?")
            args.append(report_date)
        if ciks is not None:
            if not ciks:
                filters.append("1=0")
            else:
                placeholders = ",".join("?" for _ in ciks)
                filters.append(f"lf.cik IN ({placeholders})")
                args.extend(sorted(c.zfill(10) for c in ciks))
        where = f"AND {' AND '.join(filters)}" if filters else ""
        cur = self.conn.execute(
            f"""
            SELECT h.cusip AS cusip, MAX(h.issuer) AS issuer,
                   SUM(h.value_usd) AS value, COUNT(DISTINCT lf.cik) AS n_funds
            FROM latest_filings lf
            JOIN share_portfolio_holdings h ON h.accession = lf.accession AND h.put_call = ''
            WHERE (h.ticker IS NULL OR h.ticker = '') {where}
            GROUP BY h.cusip
            ORDER BY value DESC
            """,
            tuple(args),
        )
        return [dict(r) for r in cur.fetchall()]

    def apply_resolution(self, cusip: str, ticker: str, name: Optional[str],
                        source: str, confidence: float) -> int:
        """Back-fill a newly resolved CUSIP onto all currently-unresolved holdings rows."""
        with self.conn:
            cur = self.conn.execute(
                """UPDATE holdings
                   SET ticker=?, figi_name=COALESCE(?, figi_name),
                       ticker_source=?, ticker_confidence=?
                   WHERE cusip=? AND sh_prn_type='SH' AND (ticker IS NULL OR ticker='')""",
                (ticker, name, source, confidence, cusip.upper()),
            )
            return cur.rowcount

    def latest_filing_metadata(self, ciks: set[str]) -> list[sqlite3.Row]:
        """One latest revision per fund, including incomplete ones and late filing dates."""
        if not ciks:
            return []
        # These are exact keys from the snapshot, including legacy fund IDs.
        placeholders = ",".join("?" for _ in ciks)
        return self.conn.execute(
            f"""WITH periods AS (
                    SELECT cik, MAX(report_date) AS report_date, MAX(filing_date) AS data_as_of
                    FROM filings WHERE cik IN ({placeholders}) GROUP BY cik
                )
                SELECT lf.accession, lf.report_date, p.data_as_of,
                       {amendments.COMPOSITION_STATUS_SQL} AS composition_status
                FROM periods p JOIN latest_filings lf
                    ON lf.cik=p.cik AND lf.report_date=p.report_date
                JOIN filings f ON f.accession=lf.accession
                LEFT JOIN filing_revisions r ON r.accession=f.accession""",
            tuple(sorted(ciks)),
        ).fetchall()

    def fund_value_timelines(self, ciks: set[str]) -> dict[str, list[dict]]:
        """Read all requested 13F histories in one pass over the amendment views."""
        if not ciks:
            return {}
        cik_sql, cik_args = _cik_filter(ciks)
        cur = self.conn.execute(
            f"""SELECT lf.cik, lf.report_date,
                       CASE WHEN f.composition_status='complete' AND f.total_value>0
                            AND u.accession IS NULL THEN f.total_value END AS total_value,
                       CASE WHEN f.composition_status='complete' AND f.total_value>0
                            THEN f.n_positions END AS n_positions
                FROM latest_filings lf JOIN portfolio_filings f ON f.accession = lf.accession
                LEFT JOIN filing_unit_flags u ON u.accession=lf.accession
                WHERE 1=1 {cik_sql} ORDER BY lf.cik, lf.report_date""",
            cik_args,
        )
        histories = {cik: [] for cik in cik_args}
        for row in cur:
            histories[row["cik"]].append({
                "report_date": row["report_date"],
                "total_value": row["total_value"],
                "n_positions": row["n_positions"],
            })
        return {cik: histories[cik.zfill(10)] for cik in ciks}

    def fund_value_timeline(self, cik: str) -> list[dict]:
        return self.fund_value_timelines({cik})[cik]

    # --- filing lookups (for alerting) ------------------------------------
    def get_filing(self, accession: str) -> Optional[dict]:
        r = self.conn.execute("SELECT * FROM portfolio_filings WHERE accession=?", (accession,)).fetchone()
        return dict(r) if r else None

    def latest_filing_row(self, cik: str) -> Optional[dict]:
        r = self.conn.execute(
            "SELECT * FROM filings WHERE cik=? ORDER BY filing_date DESC, accession DESC LIMIT 1",
            (cik.zfill(10),),
        ).fetchone()
        return dict(r) if r else None

    def fund_row(self, cik: str) -> Optional[dict]:
        r = self.conn.execute("SELECT * FROM funds WHERE cik=?", (cik.zfill(10),)).fetchone()
        return dict(r) if r else None

    # --- subscriptions -----------------------------------------------------
    def add_subscription(self, user_id: str, cik: str, channel: str, target: str = "") -> int:
        cik = cik.zfill(10)
        with self.conn:
            self.conn.execute(
                """INSERT INTO subscriptions(user_id, cik, channel, target, active, created_at)
                   VALUES (?,?,?,?,1,?)
                   ON CONFLICT(user_id, cik, channel, target)
                   DO UPDATE SET active=1""",
                (user_id, cik, channel, target,
                 datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
        r = self.conn.execute(
            "SELECT id FROM subscriptions WHERE user_id=? AND cik=? AND channel=? AND target=?",
            (user_id, cik, channel, target),
        ).fetchone()
        return r["id"]

    def deactivate_subscription(self, sub_id: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE subscriptions SET active=0 WHERE id=?", (sub_id,))

    def active_subscriptions(self, cik: Optional[str] = None) -> list[dict]:
        if cik is None:
            cur = self.conn.execute("SELECT * FROM subscriptions WHERE active=1")
        else:
            cur = self.conn.execute(
                "SELECT * FROM subscriptions WHERE active=1 AND cik=?", (cik.zfill(10),)
            )
        return [dict(r) for r in cur.fetchall()]

    def subscribed_ciks(self) -> list[str]:
        cur = self.conn.execute("SELECT DISTINCT cik FROM subscriptions WHERE active=1")
        return [r["cik"] for r in cur.fetchall()]

    # --- delivery log (idempotency) ---------------------------------------
    def was_delivered(self, sub_id: int, accession: str) -> bool:
        r = self.conn.execute(
            "SELECT status FROM deliveries WHERE subscription_id=? AND accession=?",
            (sub_id, accession),
        ).fetchone()
        # 'failed' rows are allowed to retry; sent/primed are terminal.
        return r is not None and r["status"] in ("sent", "primed")

    def record_delivery(self, sub_id: int, accession: str, status: str,
                        error: Optional[str] = None) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO deliveries(subscription_id, accession, status, error, delivered_at)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(subscription_id, accession)
                   DO UPDATE SET status=excluded.status, error=excluded.error,
                                 delivered_at=excluded.delivered_at""",
                (sub_id, accession, status, error,
                 datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
