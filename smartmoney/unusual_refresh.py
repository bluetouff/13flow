"""Independent, incremental read model for the bilingual activity pages.

Called under the issuer ingestion lock. Only this separate database is writable.
Quarterly books are reconciled on revision, ownership rows on receipt change.
"""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import re
import sqlite3

from defusedxml.common import DefusedXmlException

from .annual_financials import CIK, SYMBOL, calendar_day
from .confluence_cache import database_stamp, snapshot_stamp
from .form4_insights import CACHE_DIR, _sec, read_evidence
from .form4_reviewed import REVIEWED, current_binding, review_period
from .form4_transactions import common_class, reviewed_purchases
from .forms4 import _coding_code, _safe_xml, _value_of
from .relative_forms import Filings
from .relative_profiles import _digest, _historical, periods
from .stock_splits import split_between
from .unusual_activity import ownership, personal_activity, prior_activity, trajectory
from .validation_conviction import movement

FILE = "unusual-activity.sqlite"
# The schema is unchanged. Keep the current publication readable until the
# first reviewed receipts replace it in the existing transaction.
VERSION = 4
START = "2024-01-01"
DIRECTIONS = ("return", "faster", "exit_long", "first", "build", "short", "add", "trim", "exit")
BAD_ROW = (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError, OverflowError)


def _open(cache, *, write=False):
    path = Path(cache) / FILE
    if path.is_symlink() or Path(cache).is_symlink():
        raise ValueError("Invalid activity path")
    uri = path.resolve().as_uri() + ("?mode=rwc" if write else "?mode=ro")
    con = sqlite3.connect(uri, uri=True, timeout=5 if write else .15)
    con.execute("PRAGMA trusted_schema=OFF")
    if not write:
        con.execute("PRAGMA query_only=ON")
    return con


def _init(con):
    con.executescript("""
        CREATE TABLE IF NOT EXISTS metadata (id INTEGER PRIMARY KEY, version, market, revision, day, periods, profiles);
        CREATE TABLE IF NOT EXISTS companies (symbol TEXT PRIMARY KEY, name, cusip, stamp, checked, status, buyers);
        CREATE TABLE IF NOT EXISTS managers (cik TEXT PRIMARY KEY, name, docs);
        CREATE TABLE IF NOT EXISTS positions (symbol, cik, kind, strength REAL, series, PRIMARY KEY(symbol,cik));
        CREATE INDEX IF NOT EXISTS positions_k ON positions(symbol,kind,strength);
        CREATE TABLE IF NOT EXISTS highlights (symbol, view, kind, count, rank REAL, label, owner,
                                               PRIMARY KEY(symbol,view,kind));
        CREATE INDEX IF NOT EXISTS rank_k ON highlights(view,kind,rank);
        CREATE TABLE IF NOT EXISTS history (issuer, owner, accession, filed, body,
                                             PRIMARY KEY(issuer,owner,accession));
        CREATE TABLE IF NOT EXISTS coverage (identity TEXT PRIMARY KEY, through);
    """)


def _json(obj):
    return json.dumps(obj, separators=(",", ":"), allow_nan=False, default=str)


def seed_history(cache, quarters):
    """Import contiguous normalized SEC archives once. An incomplete batch rolls back."""
    with closing(_open(cache, write=True)) as con, con:
        _init(con)
        if con.execute("SELECT 1 FROM coverage").fetchone():
            raise ValueError("History already initialized")
        start = START
        for end, records in quarters:
            d = calendar_day(start)
            following = d.replace(month=d.month+3) if d.month < 10 else d.replace(year=d.year+1, month=1)
            expected = following - timedelta(days=1)
            if expected.isoformat() != end or not records:
                raise ValueError("Incomplete history")
            batch = []
            for acc, row in records.items():
                if row[4] != "4/A" and not row[8]:
                    continue
                if not start <= row[3] <= end:
                    raise ValueError("Outside archive")
                issuer = row[0]
                _sec(issuer, acc)
                for owner in {r[0] for r in row[7]}:
                    if not CIK.fullmatch(owner) or not int(owner):
                        continue
                    batch.append((issuer, owner, acc, row[3], _json(row)))
            if not batch:
                raise ValueError("Missing ownership data")
            # An earlier timer run may have buffered recent filings without a baseline.
            con.execute("DELETE FROM history WHERE filed BETWEEN ? AND ?", (start, end))
            con.executemany("INSERT INTO history VALUES(?,?,?,?,?)", batch)
            start = (expected + timedelta(days=1)).isoformat()
        if start == START:
            raise ValueError("Missing ownership history")
        con.execute("INSERT INTO coverage VALUES('archive',?)", (end,))
        con.execute("UPDATE companies SET stamp=NULL")


def _funds(con, market, cache, universe, profiles, today):
    latest = profiles["quarters"][-1]
    dates = periods(latest)
    relevant = {s: {x[0] for x in group} for s, group in universe.items()}
    codes = Counter(c for ids in relevant.values() for c in ids)
    ambiguous = {s for s, group in universe.items() if len({c for _, _, c in group if c}) > 1}
    unique = {next(iter(ids)): s for s, ids in relevant.items()
              if s not in ambiguous and len(ids) == 1 and codes[next(iter(ids))] == 1
              and re.fullmatch("[A-Z0-9]{9}", next(iter(ids)) or "") and "000000000" not in ids}
    names = {}
    for symbol, label in market.execute("""
        SELECT upper(ticker),issuer FROM holdings JOIN latest_filings USING(accession)
        WHERE report_date IN (?,?) AND ticker_confidence>=.95 AND put_call='' AND sh_prn_type='SH'
          AND issuer IS NOT NULL AND issuer!=''
        GROUP BY upper(ticker),issuer ORDER BY count(DISTINCT cik) DESC,issuer""", profiles["quarters"]):
        names.setdefault(symbol, " ".join(label.split()))
    if "BHVN" in universe:
        names.setdefault("BHVN", REVIEWED["BHVN"].name)
    con.execute("DELETE FROM companies")
    con.execute("DELETE FROM managers")
    con.execute("DELETE FROM positions")
    con.execute("DELETE FROM highlights")
    by_symbol = {s: c for c, s in unique.items()}
    con.executemany("INSERT INTO companies(symbol,name,cusip) VALUES(?,?,?)",
                    ((s, (names.get(s) or s)[:160], by_symbol.get(s)) for s in universe))
    labels = dict(market.execute("SELECT cik,label FROM funds"))
    directory = Path(cache) / "relative-90" / "history"
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("Unexpected history path")
    managers = profiles["managers"]

    def books(day):
        path = directory / (day + ".json")
        if not path.exists() and not profiles["sizes"][day]:
            return {}
        return _historical(market, path, day, managers, today)

    left, right = books(dates[-2]), books(dates[-1])
    selected = defaultdict(dict)
    refs = defaultdict(lambda: [None] * 6)
    for cik, profile in managers.items():
        a, b = left[cik], right[cik]
        if a[:4] != profile[0] or b[:4] != profile[1]:
            raise ValueError("Changed quarterly filing")
        refs[cik][-2:] = [a[:2], b[:2]]
        for code in a[4].keys() | b[4].keys():
            if code not in unique or split_between(code, dates[-2], latest):
                continue
            p, q = a[4].get(code), b[4].get(code)
            v = movement(p, q, a[2], b[2], prior_scale=a[3], current_scale=b[3])
            if not v or abs(v) < profile[2 if v > 0 else 3]:
                continue
            pairs = [None] * 4 + [(p or (0, 0), a[3]), (q or (0, 0), b[3])]
            selected[cik][code] = (abs(v) / profile[2 if v > 0 else 3], pairs)
    del left, right
    for i, d in enumerate(dates[:-2]):
        archive = books(d)
        for cik, changes in selected.items():
            if cik in archive:
                book = archive[cik]
                refs[cik][i] = book[:2]
                for code, (_, pairs) in changes.items():
                    pairs[i] = (book[4].get(code, (0, 0)), book[3])
        del archive

    for cik, changes in selected.items():
        con.execute("INSERT INTO managers VALUES(?,?,?)", (cik, labels[cik], _json(refs[cik])))
        for code, (strength, pairs) in changes.items():
            points = [(d, pair[0][0], pair[0][1] * pair[1], *doc) if pair else (d, None, None, None, None)
                      for d, pair, doc in zip(dates, pairs, refs[cik])]
            try:
                result = trajectory(code, cik, points)
            except BAD_ROW:
                continue
            if result["kind"] not in DIRECTIONS:
                continue
            shares = [p[1] for p in points]
            kind = result["kind"]
            con.execute("INSERT INTO positions VALUES(?,?,?,?,?)",
                        (unique[code], cik, kind, strength, _json(shares)))
    con.execute("""
        WITH ranked AS (
            SELECT p.symbol,p.kind,m.name,p.cik,p.strength,
                   count(*) OVER (PARTITION BY p.symbol,p.kind) AS n,
                   row_number() OVER (PARTITION BY p.symbol,p.kind
                                      ORDER BY p.strength DESC,p.cik) AS r
            FROM positions p JOIN managers m USING(cik)
        )
        INSERT INTO highlights SELECT symbol,'funds',kind,n,strength,name,cik FROM ranked WHERE r=1
    """)
    return dates


def history_coverage(cache):
    """Read the coverage and visible incomplete histories from the same publication."""
    try:
        with closing(_open(cache)) as con:
            con.execute("BEGIN")
            coverage = dict(con.execute("SELECT identity,through FROM coverage"))
            reviews = dict(con.execute("""
                SELECT symbol,checked FROM highlights JOIN companies USING(symbol)
                WHERE view='people' AND kind='history_review' AND status='checked'
            """))
            return coverage, reviews
    except (OSError, sqlite3.Error, ValueError):
        return {}, {}


def _archive(con, doc, activity, first):
    """Require contiguous filing dates for this issuer, symbol, CUSIP and share class."""
    cik, symbol, end = doc["cik"], doc["symbol"], doc["as_of"]
    cls = activity["class"]
    if not re.fullmatch("common|[a-z0-9]+", cls):
        raise ValueError("Invalid equity class")
    identity = "|".join((cik, symbol, doc["cusip"], cls))
    through = dict(con.execute("SELECT * FROM coverage WHERE identity IN ('archive',?)", (identity,)))
    last = max(through.values(), default="")
    missing = (calendar_day(last) + timedelta(days=1)).isoformat() if last else None
    continuous = bool(missing and missing >= first)
    history = activity.get("history")
    if (missing and not continuous and history and history["identity"] == identity
            and history["start"] == missing and history["stop"] == first):
        _store_forms(con, cik, symbol, cls, history["forms"], missing,
                     (calendar_day(first) - timedelta(days=1)).isoformat(), START)
        continuous = True
    _store_forms(con, cik, symbol, cls, activity["forms"], first, end, first, through.get("archive", ""))
    if continuous and end > last:
        con.execute("INSERT OR REPLACE INTO coverage VALUES(?,?)", (identity, end))
    return continuous


def _store_forms(con, cik, symbol, cls, forms, start, end, trade_start, archived=""):
    if not isinstance(forms, list):
        raise ValueError("Invalid ownership history")
    for f in forms:
        if (not CIK.fullmatch(f["owner"]) or not int(f["owner"]) or f["side"] not in {"P", "S"}
                or not f["lots"]):
            raise ValueError("Unverified historical transaction")
        if not start <= f["filed"] <= end or any(not trade_start <= row[0] <= f["filed"] for row in f["lots"]):
            raise ValueError("Out-of-window receipt")
        if f["indirect"] or f["plan"] or f["filed"] <= archived:
            continue
        _sec(cik, f["accession"])
        title = ("Class " + cls + " " if cls != "common" else "") + "Common Stock"
        rows = [[title, day, f["side"], "A" if f["side"] == "P" else "D", size, "", post, "D", []]
                for day, size, post, _ in f["lots"]]
        body = [cik, symbol, "", f["filed"], "4", "0", "", [[f["owner"]]], rows, {}]
        con.execute("INSERT OR REPLACE INTO history VALUES(?,?,?,?,?)",
                    (cik, f["owner"], f["accession"], f["filed"], _json(body)))


def _cached_activity(doc, archives):
    """Reuse only complete P/S receipts whose original XML reproduces the reviewed window."""
    relative = doc.get("relative", {})
    if not archives or relative.get("status") != "available":
        return None
    today = calendar_day(doc["as_of"])
    window = Filings(today, doc.get("review", {}).get("successor_from"))
    cik = doc["cik"]
    security = None
    for row in relative["forms"]:
        filed, accession, document = row[3:6]
        _sec(cik, accession, document)
        for cache in archives:
            xml = cache._read_filing_cache(cache._filing_cache_path(cik, accession))
            if xml is not None:
                break
        if xml is None:
            return None
        if security is None:
            classes = {common_class(_value_of(t, "securityTitle"))
                       for t in _safe_xml(xml).findall("./{*}nonDerivativeTable/{*}nonDerivativeTransaction")
                       if _coding_code(t) in {"P", "S"}}
            if len(classes) != 1 or None in classes:
                raise ValueError("Unresolved share class")
            security, = classes
        meta = (accession, filed, "4", document)
        reviewed_purchases([(meta, xml)], cik=cik, symbol=doc["symbol"], security_class=security,
                           as_of=today, relative=window)
    if not security or json.loads(_json(window.result())) != relative:
        raise ValueError("Ownership receipt does not match cached filings")
    return {"class": security, "forms": window.activity}


def _recent(con, doc, archives):
    sym, cik = doc["symbol"], doc["cik"]
    if doc["status"].endswith("_review") or doc.get("relative", {}).get("status") == "review":
        return "review", []
    activity = doc.get("activity") if "activity" in doc else _cached_activity(doc, archives)
    if not activity:
        return "pending", []
    first = (calendar_day(doc["as_of"]) - timedelta(days=90)).isoformat()
    match = [dict(cik=m) for m, in con.execute("SELECT cik FROM positions WHERE symbol=?", (sym,))]
    if not CIK.fullmatch(cik) or not int(cik):
        raise ValueError("Unknown issuer")
    groups = ownership(cik, activity["forms"], match)
    for group in groups:
        group["issuer"] = cik
    continuous = _archive(con, doc, activity, first)
    cases = defaultdict(list)
    for group in groups:
        owner = group["owner"]
        if group["direct"]:
            rows = con.execute("SELECT accession,body FROM history WHERE issuer=? AND owner=? AND filed>=? AND filed<?",
                               (cik, owner, START, first))
            prior = prior_activity(((a, json.loads(body)) for a, body in rows), issuer=cik, owner=owner,
                                   symbol=sym, security_class=activity["class"], start=START, stop=first)
            prior["review"] |= not continuous
            # Rebuild links on read, never trust cached URLs.
            for link in prior["links"]:
                link.pop("url")
            event = personal_activity(group, prior)
            group["personal"] = {k: event[k] for k in ("kind", "pct", "prior")}
            group["personal"]["accession"] = event["filing"]["accession"]
            kind = event["kind"]
            if kind != "review":
                cases["people", kind].append((float(event["pct"] or 0), group))
        if group["match"]:
            cases["owners", "match"].append((len(group["filings"]), group))
        if len(group["filings"]) > 1:
            cases["owners", "many"].append((len(group["filings"]), group))
        for kind in ("direct", "indirect"):
            if group[kind]:
                cases["owners", kind].append((len(group[kind]), group))
            del group[kind]
        if any(f["plan"] for f in group["filings"]):
            cases["owners", "plan"].append((len(group["filings"]), group))
        for f in group["filings"]:
            f.pop("url")
    for (view, kind), choices in cases.items():
        rank, g = max(choices, key=lambda x: (x[0], x[1]["owner"]))
        con.execute("INSERT INTO highlights VALUES(?,?,?,?,?,?,?)",
                    (sym, view, kind, len(choices), rank, g["name"], g["owner"]))
    return "checked", groups


def publish(cache, db, market, universe, profiles, today, *, archives=()):
    """One transaction, including all counts. A rejected issuer cannot abort the slice."""
    key = _digest(database_stamp(Path(db)))
    if not profiles or key != profiles["market"] or not universe:
        raise ValueError("Current share books required")
    if "BHVN" not in universe:
        biohaven = read_evidence(cache, "BHVN", today)
        if current_binding(biohaven, profiles, today) and not any(
                code == biohaven["cusip"] for entries in universe.values() for code, _, _ in entries):
            universe = {**universe, "BHVN": {(biohaven["cusip"], "", "")}}
    with closing(_open(cache, write=True)) as con, con:
        _init(con)
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT version,market,revision FROM metadata WHERE id=1").fetchone()
        rebuild = row != (VERSION, key, profiles["key"])
        if not rebuild:
            has_bhvn = con.execute("SELECT 1 FROM companies WHERE symbol='BHVN'").fetchone()
            rebuild = bool(has_bhvn) != ("BHVN" in universe)
        if rebuild:
            dates = _funds(con, market, cache, universe, profiles, today)
        else:
            dates = periods(profiles["quarters"][-1])
        changed = 0
        directory = Path(cache) / CACHE_DIR
        if directory.is_symlink():
            raise ValueError("Invalid receipt directory")
        for sym, code, old, as_of in con.execute("SELECT symbol,cusip,stamp,checked FROM companies").fetchall():
            if not code or not SYMBOL.fullmatch(sym):
                continue
            try:
                stamp = _json(snapshot_stamp(directory / (sym + ".json")))
                if sym in REVIEWED and not review_period(today):
                    stamp = "expired:" + stamp
            except (OSError, ValueError):
                stamp = None
            if stamp == old and (not as_of or 0 <= (today - calendar_day(as_of)).days <= 5):
                continue
            changed += 1
            con.execute("DELETE FROM highlights WHERE symbol=? AND view!='funds'", (sym,))
            doc = read_evidence(cache, sym, today)
            if (doc and isinstance(doc.get("review"), dict) and "binding" in doc["review"]
                    and not current_binding(doc, profiles, today)):
                doc = None
            groups, status, checked = [], "pending", None
            if doc and doc.get("cusip") == code:
                checked = doc["as_of"]
                con.execute("SAVEPOINT issuer")
                try:
                    status, groups = _recent(con, doc, archives)
                except BAD_ROW + (SyntaxError, DefusedXmlException, OSError):
                    con.execute("ROLLBACK TO issuer")
                    status = "review"
                con.execute("RELEASE issuer")
            con.execute("UPDATE companies SET stamp=?,checked=?,status=?,buyers=? WHERE symbol=?",
                        (stamp, checked, status, _json(groups), sym))
        if key != _digest(database_stamp(Path(db))):
            raise ValueError("Market changed during update")
        con.execute("INSERT OR REPLACE INTO metadata VALUES(1,?,?,?,?,?,?)",
                    (VERSION, key, profiles["key"], today.isoformat(), _json(dates), len(profiles["managers"])))
        return {"activity_scope": len(universe), "activity_updated": changed, "activity_rebuilt": int(rebuild)}
