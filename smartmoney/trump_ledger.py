"""Large direct-recipient awards. Private, resumable monthly work and immutable public reads."""
from __future__ import annotations

import calendar
import hashlib
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal, localcontext
from functools import lru_cache
from pathlib import Path

from . import trump_contracts as federal
from .confluence_cache import snapshot_stamp
from .trump_evidence import SINCE, TIMELINE_SIZE, _validate_contract, cik, day, decimal
from .trump_recipients import GROUPS, Group

LIMIT = 2_000_000


def months(start, end):
    current = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while current <= last:
        stop = min(current.replace(day=calendar.monthrange(current.year, current.month)[1]), last)
        yield current.isoformat(), stop.isoformat()
        current = stop + timedelta(days=1)


def _path(directory, digest):
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Invalid award ledger reference")
    return Path(directory) / f"trump-awards-{digest}.db"


@lru_cache(maxsize=6)
def _digest(path, stamp):
    sha = hashlib.sha256()
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    if snapshot_stamp(path) != stamp:
        raise ValueError("Changed award ledger")
    return sha.hexdigest()


def open_read(directory, ledger):
    digest = ledger["sha256"]
    path = _path(directory, digest)
    stamp = snapshot_stamp(path)
    if _digest(path, stamp) != digest:
        raise ValueError("Unverified award ledger")
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        if snapshot_stamp(path) != stamp:
            raise ValueError("Changed award ledger")
        return db
    except Exception:
        db.close()
        raise


def validate(source, number):
    ledger = source["ledger"]
    group = GROUPS.get(number)
    if (not group or not group.ledger or group.roots != source["roots"] or source["events"]
            or source["excluded_recipients"] or set(ledger) != {"sha256", "days", "monthly"}
            or not re.fullmatch("[0-9a-f]{64}", ledger["sha256"])
            or not isinstance(ledger["days"], dict) or not isinstance(ledger["monthly"], dict)):
        raise ValueError("Invalid award ledger")
    counts = Counter()
    for signed, n in ledger["days"].items():
        if not SINCE <= day(signed) <= source["through"] or type(n) is not int or n <= 0:
            raise ValueError("Invalid award day")
        counts[signed[:7]] += n
    if not 0 < sum(counts.values()) <= LIMIT or counts.keys() != ledger["monthly"].keys():
        raise ValueError("Invalid award months")
    for value in ledger["monthly"].values():
        amount = decimal(value, signed=True)
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("Invalid monthly obligation")


def _batch(db, entity, group, start, end, get, load_page, *, changes=False):
    # Only independently reviewed direct UEIs. Never extend the ledger to historical children.
    scope = Group(group.issuer, group.filing, (entity,))
    events, excluded = federal.awards([entity.uei], end, get, load_page=load_page, group=scope,
                                      direct=True, start=start, changes=changes)
    if excluded:
        raise ValueError("Unexpected recipient in large award series")
    with db:
        if not changes:
            db.execute("DELETE FROM awards WHERE uei=? AND signed BETWEEN ? AND ?", (entity.uei, start, end))
        for event in events:
            key = _validate_contract(event, scope.roots)
            if changes:
                db.execute("DELETE FROM awards WHERE id=? AND uei=?", (key, entity.uei))
                if not SINCE <= event["date"] <= end:
                    continue
            db.execute("INSERT INTO awards VALUES(?,?,?,?)",
                       (key, entity.uei, event["date"], json.dumps(event, separators=(",", ":"))))


def _summary(db, group, through, forbidden):
    days = Counter()
    monthly = defaultdict(Decimal)
    names = {r.uei: federal._legal_name(r.name) for r in group.recipients}
    with localcontext() as ctx:
        ctx.prec = 100
        for key, uei, signed, payload in db.execute("SELECT id,uei,signed,payload FROM awards"):
            event = json.loads(payload)
            if (not SINCE <= day(signed) <= through or event["date"] != signed or event["uei"] != uei
                    or key in forbidden or _validate_contract(event, names) != key
                    or federal._legal_name(event["recipient"]) != names[uei]):
                raise ValueError("Conflicting award in ledger")
            days[signed] += 1
            monthly[signed[:7]] += decimal(event["amount_usd"], signed=True)
    return dict(days), {k: format(v, "f") for k, v in sorted(monthly.items())}


def _publish(db, directory):
    # Finish a separate file before the small evidence manifest can reference it.
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".awards-", delete=False) as out:
        path = Path(out.name)
    try:
        with closing(sqlite3.connect(path)) as copy:
            db.backup(copy)
            if copy.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise ValueError("Invalid candidate ledger")
        os.chmod(path, 0o640)
        digest = _digest(path, snapshot_stamp(path))
        os.replace(path, _path(directory, digest))
        return digest
    finally:
        path.unlink(missing_ok=True)


def collect(directory, work, number, through, get, load_page, forbidden):
    group = GROUPS[cik(number)]
    if not group.ledger:
        raise ValueError("Unreviewed award ledger")
    identity = hashlib.sha256(json.dumps([number, group.roots, SINCE]).encode()).hexdigest()
    path = Path(work) / f"ledger-{identity}.db"
    if path.is_symlink():
        raise ValueError("Unsafe ledger checkpoint")
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS awards(id TEXT PRIMARY KEY, uei TEXT NOT NULL,
                signed TEXT NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS timeline ON awards(signed,id);
            CREATE INDEX IF NOT EXISTS recipient ON awards(uei,signed);
            CREATE TABLE IF NOT EXISTS progress(uei TEXT PRIMARY KEY, checked TEXT NOT NULL);
        """)
        total = 0
        for entity in group.recipients:
            uei = entity.uei
            last = db.execute("SELECT checked FROM progress WHERE uei=?", (uei,)).fetchone()
            # Recheck revisions to old awards too, including the boundary day.
            if last:
                if not SINCE <= day(last[0]) <= through:
                    raise ValueError("Invalid ledger checkpoint")
                begin = max(date.fromisoformat(SINCE), date.fromisoformat(last[0]) - timedelta(days=2))
                for start, end in months(begin.isoformat(), through):
                    _batch(db, entity, group, start, end, get, load_page, changes=True)
            else:
                # A first fill can span several days. Remember when to pick up revisions.
                with db:
                    db.execute("INSERT INTO progress VALUES(?,?)", (uei, through))
            for start, end in months(SINCE, through):
                count = federal.award_count(federal.filters_for(uei, start, end), get)
                total += count
                if count > federal.MAX_EVENTS or total > LIMIT:
                    raise federal.AwardLimit("Large contract series exceeds capacity")
                count_sql = "SELECT count(*) FROM awards WHERE uei=? AND signed BETWEEN ? AND ?"
                if count != db.execute(count_sql, (uei, start, end)).fetchone()[0]:
                    _batch(db, entity, group, start, end, get, load_page)
                    if count != db.execute(count_sql, (uei, start, end)).fetchone()[0]:
                        raise ValueError("Monthly award count changed")
                    print(f"USAspending {number} · {end[:7]} · {count} marchés vérifiés", flush=True)
            expected = federal.award_count(federal.filters_for(uei, SINCE, through), get)
            if expected != db.execute("SELECT count(*) FROM awards WHERE uei=?", (uei,)).fetchone()[0]:
                raise ValueError("Incomplete recipient ledger")
            with db:
                db.execute("INSERT OR REPLACE INTO progress VALUES(?,?)", (uei, through))
        days, monthly = _summary(db, group, through, forbidden)
        if not total or total != sum(days.values()):
            raise ValueError("Incomplete award ledger")
        digest = _publish(db, directory)
    return {"as_of": through, "through": through, "roots": group.roots, "excluded_recipients": 0,
            "events": [], "ledger": {"sha256": digest, "days": days, "monthly": monthly}}


def timeline(directory, issuer, timeline, nearby, page, distance):
    """Merge by day, fetching at most one page of large-series rows."""
    ledger = issuer["contracts"]["ledger"]
    days = ledger["days"]
    purchases = defaultdict(list)
    for row in (issuer.get("purchases") or {}).get("events", []):
        purchases[row["date"]].append(row)
    dates = sorted(days.keys() | purchases.keys(), reverse=True)
    if nearby:
        def close(d, others):
            return any((date.fromisoformat(d) + timedelta(days=i)).isoformat() in others
                       for i in range(-distance, distance + 1))
        dates = [d for d in dates if close(d, days) and close(d, purchases)]
    counts = {d: (0 if timeline == "purchases" else days.get(d, 0)) +
                 (0 if timeline == "contracts" else len(purchases.get(d, ()))) for d in dates}
    pages = max(1, (sum(counts.values()) + TIMELINE_SIZE - 1) // TIMELINE_SIZE)
    page = min(page, pages)
    offset = (page - 1) * TIMELINE_SIZE
    result = []
    with closing(open_read(directory, ledger)) as db:
        for d in dates:
            if offset >= counts[d]:
                offset -= counts[d]
                continue
            # Purchases sort before contracts on equal dates in the existing API.
            if timeline != "contracts":
                rows = sorted(purchases.get(d, ()), key=lambda r: (r["accession"], r["line"]), reverse=True)
                for r in rows[offset:offset + TIMELINE_SIZE - len(result)]:
                    result.append((d, "purchases", r["accession"], r["line"], r))
                offset = max(0, offset - len(rows))
            if timeline != "purchases" and len(result) < TIMELINE_SIZE and d in days:
                n = min(TIMELINE_SIZE - len(result), days[d] - offset)
                rows = db.execute("SELECT payload FROM awards WHERE signed=? ORDER BY id DESC LIMIT ? OFFSET ?",
                                  (d, n, offset)).fetchall()
                if len(rows) != n:
                    raise ValueError("Incomplete ledger page")
                for payload, in rows:
                    event = json.loads(payload)
                    result.append((d, "contracts", _validate_contract(event, issuer["contracts"]["roots"]), 0, event))
            if len(result) == TIMELINE_SIZE:
                break
            offset = 0
    return pages, page, result


def check_collisions(directory, records):
    # A previous ledger can still be active while a new one is in progress.
    for issuer in records.values():
        ledger = (issuer["contracts"] or {}).get("ledger")
        if not ledger:
            continue
        with closing(open_read(directory, ledger)) as db:
            for other in records.values():
                if other["cik"] == issuer["cik"]:
                    continue
                ids = [row["id"] for row in (other["contracts"] or {}).get("events", ())]
                for start in range(0, len(ids), 500):
                    chunk = ids[start:start + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    if db.execute(f"SELECT 1 FROM awards WHERE id IN ({placeholders}) LIMIT 1", chunk).fetchone():
                        raise ValueError("Award ID conflicts with another issuer")


def prune(directory, prior, records):
    """Keep both active and preceding generations. Only remove old collector files."""
    def versions(items):
        return {v["contracts"]["ledger"]["sha256"] for v in items.values()
                if (v["contracts"] or {}).get("ledger")}

    active, previous = versions(records), versions(prior)
    if not active or active == previous:
        return
    keep = active | previous
    for path in Path(directory).glob("trump-awards-*.db"):
        match = re.fullmatch(r"trump-awards-([0-9a-f]{64})\.db", path.name)
        if match and match[1] not in keep and not path.is_symlink() and path.is_file():
            try:
                path.unlink()
            except OSError:
                pass
