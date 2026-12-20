"""Independent, transactional Watch projection. Only the ingest user writes here."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import filing_events
from .db import Store
from .quality import watch_quality
from .watch_metrics import ACCESSION, calculate, officers, portfolio, quarters

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (digest TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS portfolios (accession TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS current (ticker TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS weight_pairs (
    id INTEGER PRIMARY KEY CHECK(id=1), digest TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS weight_chunks (ticker TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observations (
    seq INTEGER PRIMARY KEY, ticker TEXT NOT NULL, observed TEXT NOT NULL,
    reasons TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_ticker ON observations(ticker,seq DESC);
"""


def encode(value):
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


def state(db):
    row = db.execute("SELECT payload FROM meta WHERE id=1").fetchone()
    return json.loads(row[0]) if row else {}


def _journal(conn, prior, active):
    cursor = prior.get("head", 0)
    page = filing_events.read(conn, after=cursor, limit=200, active_ciks=active)
    reset = (not prior or page["status"] != "ok" or page["head"] < cursor
             or page["stream_id"] != prior.get("stream"))
    dirty = set()
    if not reset:
        while True:
            dirty.update((e["fund"]["cik"], e["report_date"]) for e in page["events"])
            if not page["has_more"]:
                break
            page = filing_events.read(conn, after=page["next_cursor"], limit=200, active_ciks=active)
    return page, dirty, reset


def _panel(source, cache, prior, today):
    from .api import _public_active_ciks
    from .confluence_cache import input_sha256
    active = _public_active_ciks(source)
    journal, dirty, reset = _journal(source.conn, prior, active)
    if journal["status"] != "ok":
        raise ValueError("Missing filing journal")
    gate, bad = watch_quality(source, active)
    periods = quarters(gate["current_quarter"])
    if periods[0] > today or not gate["trusted_ciks"]:
        raise ValueError("No current trusted panel")
    digest = input_sha256(source, gate["trusted_ciks"], periods[0])
    # A change in the comparison pair with no new filing event can be a
    # re-resolution of an existing ticker. Do not retain obsolete positions.
    if not dirty and digest != prior.get("input_sha256"):
        reset = True
    if reset:
        cache.execute("DELETE FROM portfolios")
    available = {acc: json.loads(raw) for acc, raw in cache.execute("SELECT accession,payload FROM portfolios")}
    selected = {}
    for f in source.conn.execute("""
        SELECT p.*,fn.label FROM latest_filings lf JOIN portfolio_filings p ON lf.accession=p.accession
        JOIN funds fn ON p.cik=fn.cik WHERE p.report_date BETWEEN ? AND ?
        ORDER BY p.cik,p.report_date DESC""", (periods[-1], periods[0])):
        cik, period, acc = f["cik"], f["report_date"], f["accession"]
        if (cik not in gate["trusted_ciks"] or period not in periods or (cik, period) in bad
                or f["composition_status"] != "complete" or not ACCESSION.fullmatch(acc)
                or not re.fullmatch(r"[0-9]{10}", cik) or not int(cik)
                or not f["filing_date"] or not period <= f["filing_date"] <= today):
            continue
        try:
            if date.fromisoformat(f["filing_date"]).isoformat() != f["filing_date"]:
                continue
        except ValueError:
            continue
        selected[acc] = f
    # CUSIP resolution may fill an empty ticker without a new filing.
    # Re-read those portfolios only when their missing symbol becomes known.
    unresolved = {a for a in available.keys() & selected.keys() if any(not p[0] for p in available[a].values())}
    resolved = set()
    if unresolved:
        params = ",".join("?" for _ in unresolved)
        for h in source.conn.execute(f"""SELECT accession,cusip FROM share_portfolio_holdings
                WHERE accession IN ({params}) AND put_call='' AND ticker IS NOT NULL AND ticker<>''""",
                sorted(unresolved)):
            if not available[h["accession"]].get(h["cusip"], [None])[0]:
                resolved.add(h["accession"])
    missing = [a for a, f in selected.items()
               if a not in available or a in resolved or (f["cik"], f["report_date"]) in dirty]
    for offset in range(0, len(missing), 128):
        batch = missing[offset:offset+128]
        holdings = {a: [] for a in batch}
        params = ",".join("?" for _ in batch)
        for h in source.conn.execute(f"""SELECT accession,cusip,ticker,shares,value_usd,weight
            FROM share_portfolio_holdings WHERE accession IN ({params}) AND put_call=''""", batch):
            holdings[h["accession"]].append(h)
        for acc, rows in holdings.items():
            available[acc] = portfolio(rows)
            cache.execute("INSERT OR REPLACE INTO portfolios VALUES (?,?)", (acc, encode(available[acc])))
    cache.executemany("DELETE FROM portfolios WHERE accession=?", [(a,) for a in available.keys() - selected.keys()])
    panel = {}
    for acc, f in selected.items():
        panel.setdefault(f["cik"], {})[f["report_date"]] = {
            "accession": acc, "filed": f["filing_date"], "amended": f["form"] == "13F-HR/A",
            "name": f["label"], "positions": available[acc]}
    eligible = sorted(c for c, fs in panel.items() if all(q in fs for q in periods[:2]))
    if not eligible:
        raise ValueError("No comparable filings")
    return panel, {"stream": journal["stream_id"], "head": journal["head"], "periods": periods,
                   "input_sha256": digest,
                   "funds": eligible, "active": len(active)}, len(missing)


def _reasons(old, new):
    if not old:
        return ["baseline"]
    if not new:
        return ["unavailable"]
    changes = []
    if old["quarter"] != new["quarter"]:
        changes.append("quarter")
    if old["panel"] != new["panel"]:
        changes.append("coverage")
    old_by_id = {m["cik"]: m for m in old["managers"]}
    for m in new["managers"]:
        prev = old_by_id.pop(m["cik"], None)
        if prev == m:
            continue
        if not prev or m["accession"] != prev["accession"]:
            changes.append("amendment" if m["amended"] else "filing")
        elif m["shares"] != prev["shares"] or m["move"] != prev["move"]:
            changes.append("revision")
    if old_by_id:
        changes.append("coverage")
    if old["concentration"] != new["concentration"] or old["trend"] != new["trend"]:
        changes.append("concentration")
    if old.get("signal") != new.get("signal"):
        changes.append("confluence")
    if _stable(old).get("purchases") != _stable(new).get("purchases"):
        changes.append("officers")
    if new.get("expired"):
        changes.append("window_exit")
    return sorted(set(changes)) or ["revision"]


def _insiders(row, old, ticker, provider, signals, observed):
    from .api import _sec_issuer_symbol
    eligible = row["adds"] + row["entries"] > row["trims"] + row["exits"]
    if eligible:
        row["anchor"] = old.get("anchor") or observed
    if not provider:
        for key in ("signal", "purchases", "pDates"):
            if key in old and (key != "purchases" or row.get("anchor")):
                row[key] = old[key]
        return
    if ticker not in signals:
        return
    row["signal"] = signals[ticker]
    symbol = _sec_issuer_symbol(ticker, provider._issuer_ciks)
    issuer = provider._issuer_ciks.get(symbol)
    if not issuer or issuer not in provider._prepared_filings:
        return
    window, forms, checked, excluded = provider._prepared_filings[issuer]
    if window < 90:
        return
    cutoff = (provider._as_of or datetime.fromisoformat(observed).date()) - timedelta(days=90)
    recent = [f for f in forms if f.filing_date >= cutoff.isoformat()]
    row["pDates"] = sorted({f.filing_date for f in recent if f.open_market_buys})
    if any(day < cutoff.isoformat() for day in old.get("pDates", [])):
        row["expired"] = True
    if (eligible and datetime.fromisoformat(row["anchor"]) <= datetime.fromisoformat(checked)
            and row["anchor"][:10] >= cutoff.isoformat()):
        evidence = officers(recent, row["anchor"], checked, issuer)
        evidence["capped"] = len(forms) + len(excluded) >= 60
        row["purchases"] = evidence


def _stable(row):
    # A new source-check timestamp is not an investment event.
    if not row:
        return row
    stable = {k: v for k, v in row.items() if k != "expired"}
    if row.get("purchases"):
        stable["purchases"] = {k: v for k, v in row["purchases"].items() if k != "checkedAt"}
    return stable


PAGE_BYTES = 1_900_000
# Keep the Watch reader and the public smoke check in sync.
PAGE_LIMIT = 48
SYMBOL_LIMIT = 20_000
HISTORY_LIMIT = 10


class _Pages:
    def __init__(self, db):
        self.db = db
        self.digests = []
        self.parts = []
        self.size = 2

    def flush(self):
        if not self.parts:
            return
        if len(self.digests) >= PAGE_LIMIT:
            raise OverflowError("Watch page budget exhausted")
        payload = "{" + ",".join(self.parts) + "}"
        digest = hashlib.sha256(payload.encode()).hexdigest()
        self.db.execute("INSERT OR REPLACE INTO pages VALUES(?,?)", (digest, payload))
        self.digests.append(digest)
        self.parts.clear()
        self.size = 2

    def add(self, symbol, row):
        part = encode(symbol) + ":" + encode(row)
        if len(part) + 2 > PAGE_BYTES:
            raise ValueError("Oversized observation")
        if self.size + len(part) + bool(self.parts) > PAGE_BYTES:
            self.flush()
        self.size += len(part) + bool(self.parts)
        self.parts.append(part)


def _compact(public, directory):
    managers = []
    for m in public["managers"]:
        ref = (m["cik"], m["name"], m["filed"], m["accession"], m["amended"])
        managers.append([directory.setdefault(ref, len(directory)), m["move"], m["shares"],
                         m["streak"], m["held"]])
    return {**public, "managers": managers}


def expand_row(row, sources):
    managers = []
    for index, move, shares, streak, held in row["managers"]:
        if type(index) is not int or not 0 <= index < len(sources):
            raise ValueError("Invalid manager reference")
        cik, name, filed, accession, amended = sources[index]
        managers.append(dict(cik=cik, name=name, filed=filed, accession=accession, amended=amended,
                             move=move, shares=shares, streak=streak, held=held))
    return {**row, "managers": managers}


def _publish(db, rows, compact=None):
    """Build both formats in one transaction. Never publish a partial V1."""
    if not 0 < len(rows) <= SYMBOL_LIMIT:
        raise ValueError("Watch symbol budget exhausted")
    legacy, packed = _Pages(db), _Pages(db)
    directory = {}

    for symbol, row in sorted(rows.items()):
        history = []
        for at, reasons, raw in db.execute("""SELECT observed,reasons,payload FROM observations
                WHERE ticker=? ORDER BY seq DESC LIMIT ?""", (symbol, HISTORY_LIMIT)):
            event = json.loads(raw) or {}
            tags = json.loads(reasons)
            filings = sorted(event.get("managers", []),
                             key=lambda m: (m["amended"] and "amendment" in tags, m["filed"]), reverse=True)
            evidence = (event.get("purchases") or {}).get("proof", []) if "officers" in tags else []
            sources = [{key: item[key] for key in ("accession", "filed", "cik")}
                       for item in (evidence + filings)[:3]]
            history.append({"observed": at, "reasons": tags, "sources": sources,
                            "quarter": event.get("quarter"), "signal": event.get("signal"),
                            "net": event["adds"] - event["trims"] if event else None,
                            "entriesNet": event["entries"] - event["exits"] if event else None,
                            "officers": (event.get("purchases") or {}).get("count")})
            if "baseline" in tags:
                break
        public = {k: v for k, v in row.items() if k not in {"pDates", "panel", "expired"}}
        public["history"] = history
        if compact is not None:
            packed.add(symbol, _compact(public, directory))
        if legacy:
            try:
                legacy.add(symbol, public)
            except OverflowError as exc:
                if compact is None:
                    raise ValueError(str(exc)) from exc
                legacy = None
    if legacy:
        try:
            legacy.flush()
        except OverflowError as exc:
            if compact is None:
                raise ValueError(str(exc)) from exc
            legacy = None
    if compact is not None:
        packed.flush()
        compact.update(pages=packed.digests, sources=list(directory))
    manifest = legacy.digests if legacy else []
    keep = set(manifest + packed.digests)
    db.executemany("DELETE FROM pages WHERE digest=?",
                   [(key,) for key, in db.execute("SELECT digest FROM pages") if key not in keep])
    return manifest


def refresh(db_path, directory, *, provider=None, confluence=None, now=None):
    """Called under the existing ingest lock. Publish state, history and cursor together."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("Time zone required")
    now = now.astimezone(timezone.utc)
    observed = now.isoformat()
    path = Path(directory) / "watch-v1.db"
    if path.is_symlink() or path.resolve() == Path(db_path).resolve():
        raise ValueError("Invalid Watch destination")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o640)
    os.close(fd)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        prior = state(db)
        with Store(str(db_path), read_only=True) as source:
            source.conn.execute("BEGIN")
            panel, meta, loaded = _panel(source, db, prior, now.date().isoformat())
        if prior and (prior["stream"] != meta["stream"] or prior["head"] > meta["head"]):
            # Keep the prior audit trail. The new stream starts with fresh baselines.
            db.execute("DELETE FROM current")
        elif prior and datetime.fromisoformat(prior["observed"]) > now:
            raise ValueError("Observation precedes current snapshot")
        reference = Path(directory) / "watch-reference.json"
        facts = {}
        if reference.exists() and not reference.is_symlink():
            from .watch_reference import load_reference
            try:
                facts = load_reference(reference, meta["periods"])
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                logging.getLogger(__name__).warning("Watch reference unavailable, using unverified share counts")
        pairs = {}
        rows, segments = calculate(panel, meta["periods"], facts, weights=pairs)
        # Reuse the validated portfolios before releasing them. The optional
        # cockpit history never enters Watch pages, observations or metadata.
        history = None
        try:
            from . import trump_anomaly
            history = trump_anomaly.history(panel, meta, rows, facts)
        except Exception as exc:
            logging.getLogger(__name__).warning("Cockpit history skipped (%s)", type(exc).__name__)
        del panel
        if not rows:
            raise ValueError("No comparable symbols")
        old_rows = dict(db.execute("SELECT ticker,payload FROM current"))
        quarter = meta["periods"][0]
        cohort = hashlib.sha256(encode(meta["funds"]).encode()).hexdigest()[:16]
        signals = {}
        scope = (confluence or {}).get("metadata", {}).get("universe_coverage", {})
        if scope.get("report_date") == quarter and scope.get("input_sha256") == meta["input_sha256"]:
            signals = {s["ticker"]: [s["quadrant"], s["score"]] for s in confluence["signals"]}
        else:
            provider = None
        for ticker in sorted(set(old_rows) | set(rows)):
            old = json.loads(old_rows.get(ticker, "null"))
            new = rows.get(ticker)
            if new:
                new.update(quarter=quarter, panel=cohort)
                same = old and old["quarter"] == quarter and old["panel"] == cohort
                if same and old["managers"] != new["managers"]:
                    # Do not backdate an accumulation revised by an amended filing.
                    same = False
                previous = old if same else {}
                if not provider and prior.get("input_sha256") != meta["input_sha256"]:
                    # Preserve the observation date, never copy a score or
                    # coverage-dependent evidence from a different universe.
                    previous = {"anchor": previous.get("anchor")}
                _insiders(new, previous, ticker, provider, signals, observed)
            if _stable(old) != _stable(new):
                db.execute("INSERT INTO observations(ticker,observed,reasons,payload) VALUES(?,?,?,?)",
                           (ticker, observed, encode(_reasons(old, new)), encode(new)))
            if new:
                if new != old:
                    db.execute("INSERT OR REPLACE INTO current VALUES (?,?)", (ticker, encode(new)))
            else:
                db.execute("DELETE FROM current WHERE ticker=?", (ticker,))
        meta["compact"] = {}
        meta.update(observed=observed, cohort=cohort, segments=segments,
                    pages=_publish(db, rows, meta["compact"]))
        if len(encode({**meta, **meta["compact"], "compact": None})) > 490_000:
            raise ValueError("Oversized Watch directory")
        # Bind the optional UI projection to this exact panel, outside the public manifest.
        db.execute("DELETE FROM weight_chunks")
        # Bound each private read and bind every chunk to this manifest.
        index = {}
        for ticker, lines in pairs.items():
            part = encode(lines)
            if len(part) > PAGE_BYTES:
                raise ValueError("Oversized exposure")
            db.execute("INSERT INTO weight_chunks VALUES (?,?)", (ticker, part))
            index[ticker] = hashlib.sha256(part.encode()).hexdigest()
        payload = encode({"chunks": index})
        digest = hashlib.sha256((encode(meta) + payload).encode()).hexdigest()
        db.execute("INSERT OR REPLACE INTO weight_pairs VALUES (1,?,?)", (digest, payload))
        db.execute("INSERT OR REPLACE INTO meta VALUES (1,?)", (encode(meta),))
    if history is not None:
        try:
            trump_anomaly.publish(directory, meta, history)
        except Exception as exc:
            logging.getLogger(__name__).warning("Cockpit history not published (%s)", type(exc).__name__)
    from .public_projection import publish_optional
    publish_optional(db_path, directory)
    return {"symbols": len(rows), "loaded": loaded, "head": meta["head"]}


def refresh_optional(*args, **kwargs):
    # An auxiliary analytics failure must not invalidate published SEC files.
    try:
        logging.getLogger(__name__).info("Watch projection %s", refresh(*args, **kwargs))
    except Exception as exc:
        logging.getLogger(__name__).warning("Watch projection unavailable (%s)", type(exc).__name__)
