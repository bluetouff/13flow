"""Stock-page signals from reviewed Table I purchases. Independent of Confluence scoring."""
from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import stat
from typing import NamedTuple

from .annual_financials import ACCESSION, CIK, SYMBOL, calendar_day
from .forms4 import Form4Client


class Purchase(NamedTuple):
    day: str
    shares: int
    price: str
    after: int

    @property
    def amount(self):
        return Decimal(self.price) * self.shares


class Report(NamedTuple):
    owner: str
    name: str
    role: str
    filed: str
    accession: str
    document: str
    purchases: tuple[Purchase, ...]


class Holding(NamedTuple):
    shares: int
    filed: str
    accession: str
    amended: bool = False


CACHE_DIR = "issuer-form4"
MAX_SNAPSHOT_BYTES = 192_000
MAX_TRADES = 200


def read_json(path, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            data = stream.read(limit + 1)
        return json.loads(data) if len(data) <= limit else None
    except (OSError, ValueError, RecursionError):
        return None


def read_evidence(cache, symbol, today):
    if not SYMBOL.fullmatch(symbol):
        return None
    directory = Path(cache) / CACHE_DIR
    if directory.is_symlink():
        return None
    value = read_json(directory / f"{symbol}.json", MAX_SNAPSHOT_BYTES)
    if not isinstance(value, dict):
        return None
    try:
        if (value["version"] != 1 or value["symbol"] != symbol
                or not 0 <= (today - calendar_day(value["as_of"])).days <= 5
                or value["status"] not in {"available", "no_eligible_purchase", "identity_review", "history_review"}):
            return None
        if value["status"] == "available":
            value["reports"] = tuple(Report(*r[:-1], tuple(Purchase(*p) for p in r[-1]))
                                     for r in value["reports"])
        return value
    except (ValueError, KeyError, TypeError):
        return None


def _sec(cik, accession, document=None):
    if not CIK.fullmatch(cik) or not int(cik) or not ACCESSION.fullmatch(accession):
        raise ValueError("Invalid EDGAR identifier")
    if document is None:
        document = accession + "-index.html"
    else:
        Form4Client._ownership_filename(document)
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{document}"


def _qualifies(rows, kind):
    if kind == "cluster":
        return len({r.owner for r, p in rows}) >= 3
    return (len({p.day for r, p in rows}) >= 3
            and sum(p.amount for r, p in rows) >= Decimal("100000"))


def _window(rows, kind):
    """Pick a recent qualifying sequence, and date it by the first sufficient filings."""
    days = 14 if kind == "cluster" else 30
    for end in sorted({p.day for r, p in rows}, reverse=True):
        first = (calendar_day(end) - timedelta(days=days - 1)).isoformat()
        window = [(r, p) for r, p in rows if first <= p.day <= end]
        if _qualifies(window, kind):
            first_filed = next(d for d in sorted({r.filed for r, p in window})
                               if _qualifies([(r, p) for r, p in window if r.filed <= d], kind))
            return window, first_filed
    return None


def detect(reports, *, quarter, as_of, increases, decreases):
    """One issuer and one verified share class. Never add amounts across overlapping signals."""
    seen = {}
    cutoff = max(calendar_day(quarter) + timedelta(days=1), calendar_day(as_of) - timedelta(days=89))
    for report in reports:
        if calendar_day(report.filed) > calendar_day(as_of):
            continue
        if not CIK.fullmatch(report.owner) or not int(report.owner):
            raise ValueError("Missing reporting owner")
        if seen.setdefault(report.accession, report) != report:
            raise ValueError("Conflicting filing")
        for p in report.purchases:
            if (calendar_day(p.day) > calendar_day(report.filed) or p.shares <= 0
                    or not re.fullmatch(r"[0-9]{1,14}(?:[.][0-9]{1,12})?", p.price)
                    or Decimal(p.price) <= 0):
                raise ValueError("Invalid purchase")
    rows = sorted(((r, p) for r in seen.values() for p in r.purchases if p.day >= cutoff.isoformat()),
                  key=lambda item: (item[1].day, item[0].filed, item[0].accession))
    if not rows:
        return None
    cluster = _window(rows, "cluster")
    repeats = [_window([(r, p) for r, p in rows if r.owner == owner], "repeat")
               for owner in sorted({r.owner for r, p in rows})]
    repeat = max(filter(None, repeats), key=lambda hit: hit[0][-1][1].day, default=None)
    divergent = decreases > increases
    if not (cluster or repeat or divergent):
        return None
    # In a cluster the same officer can buy several times. The detail table
    # still shows every line, but each person counts only once.
    chosen, first_filed = cluster or repeat or (rows, min(r.filed for r, p in rows))
    return dict(cluster=bool(cluster), repeat=bool(repeat), divergent=divergent,
                rows=chosen, threshold=first_filed, last=max(r.filed for r, p in chosen),
                start=chosen[0][1].day, end=chosen[-1][1].day,
                people=len({r.owner for r, p in chosen}), days=len({p.day for r, p in chosen}),
                shares=sum(p.shares for r, p in chosen), amount=sum(p.amount for r, p in chosen))


def automatic_note(stock, evidence):
    """Render independent sequences over verified purchases and the current 13F pair."""
    try:
        if evidence["status"] != "available" or stock["ticker"] != evidence["symbol"]:
            return None
        if {h["cusip"] for h in stock["holders"]} != {evidence["cusip"]}:
            return None
        if not re.fullmatch(r"[A-Z0-9]{9}", evidence["cusip"]):
            return None
        as_of = calendar_day(evidence["as_of"])
        first = (as_of - timedelta(days=89)).isoformat()
        cik = evidence["cik"]
        rows, seen = [], set()
        for r in evidence["reports"]:
            if (r.accession in seen or calendar_day(r.filed) > as_of or not CIK.fullmatch(r.owner)
                    or not int(r.owner) or not 0 < len(r.name) <= 180):
                return None
            seen.add(r.accession)
            url = _sec(cik, r.accession, r.document)
            for p in r.purchases:
                if (not first <= calendar_day(p.day).isoformat() <= r.filed or type(p.shares) is not int
                        or not 0 < p.shares < 2**53 or not re.fullmatch(r"[0-9]{1,14}(?:[.][0-9]{1,12})?", p.price)
                        or Decimal(p.price) <= 0):
                    return None
                rows.append((r, p, url))
        if not 0 < len(rows) <= MAX_TRADES:
            return None
        rows.sort(key=lambda t: (t[1].day, t[0].filed, t[0].accession))
        by_trade = {(r.owner, p.day, p.price, p.shares, p.after) for r, p, _ in rows}
        if len(by_trade) != len(rows):
            return None
        pairs = [(r, p) for r, p, _ in rows]
        signals = []
        if cluster := _window(pairs, "cluster"):
            signals.append(("cluster", *cluster))
        repeats = [_window([(r, p) for r, p in pairs if r.owner == owner], "repeat")
                   for owner in sorted({r.owner for r, p in pairs})]
        if repeat := max(filter(None, repeats), key=lambda hit: hit[0][-1][1].day, default=None):
            signals.append(("repeat", *repeat))
        basis = stock.get("_form4_basis", ())
        quarter = stock["latest_13f_quarter"]
        positions = [(m, before, after) for m, before, after, cusip in basis
                     if cusip == evidence["cusip"] and before.filed <= evidence["as_of"]
                     and after.filed <= evidence["as_of"]]
        counts = Counter(m["move"] for m, _, _ in positions)
        up, down = counts["NEW"] + counts["ADD"], counts["TRIM"] + counts["EXIT"]
        # A vote must come from the same verified security and adjacent quarter
        # pair. Every linked filing must already have been public at detection.
        subsequent = [(r, p) for r, p in pairs if quarter and p.day > quarter]
        if subsequent and down > up:
            visible = max(min(r.filed for r, _ in subsequent), max(max(b.filed, a.filed) for _, b, a in positions))
            signals.append(("divergent", subsequent, visible))
        links = {r.accession: url for r, _, url in rows}
        blocks = [dict(kind=kind, threshold=known, start=hits[0][1].day, end=hits[-1][1].day,
                       people=len({r.owner for r, _ in hits}), days=len({p.day for _, p in hits}),
                       shares=sum(p.shares for _, p in hits), amount=sum(p.amount for _, p in hits),
                       trades=[(r, p, links[r.accession]) for r, p in hits])
                  for kind, hits, known in signals]
        sample = [(m["label"], m["move"], [(h, _sec(m["cik"], h.accession)) for h in (before, after)])
                  for m, before, after in positions[:12]]
        selected = {(r.accession, p) for b in blocks for r, p, _ in b["trades"]}
        if not blocks:
            return None
        return dict(blocks=blocks, as_of=evidence["as_of"], up=up, down=down,
                    trades=[(r, p, url) for r, p, url in rows if (r.accession, p) in selected],
                    positions=sample, position_count=len(positions),
                    quarters=(positions[0][0]["previous_quarter"], quarter) if positions else None)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def stock_note(stock):
    """Show a dated comparison while the public 13F evidence still matches."""
    from .form4_stock_notes import CASES, AS_OF, QUARTERS

    case = CASES.get(stock["ticker"])
    if not case or stock["latest_13f_quarter"] != QUARTERS[1]:
        return None
    if {h["cusip"] for h in stock["holders"]} != {case["cusip"]}:
        return None
    moves = [m for m in stock["movements"] if m["move"] != "HOLD"]
    by_manager = {m["cik"]: m for m in moves}
    if len(moves) != len(by_manager) or by_manager.keys() != case["positions"].keys():
        return None
    positions = []
    for cik, (before, after) in case["positions"].items():
        m = by_manager[cik]
        if (m["previous_quarter"], m["current_quarter"]) != QUARTERS:
            return None
        filing = m["filing"]
        expected_form = "13F-HR/A" if after.amended else "13F-HR"
        if (filing["form"] != expected_form or filing["composition_status"] != "complete"
                or filing["source_accessions"] != [after.accession]):
            return None
        if (before.shares != m["prev_shares"] or after.shares != m["curr_shares"]
                or after.accession != filing["accession"] or after.filed != filing["filing_date"]
                or not QUARTERS[0] <= before.filed <= AS_OF or not QUARTERS[1] <= after.filed <= AS_OF):
            return None
        positions.append((m["label"], m["move"], [(h, _sec(cik, h.accession)) for h in (before, after)]))
    counts = Counter(m["move"] for m in moves)
    up = counts["NEW"] + counts["ADD"]
    down = counts["EXIT"] + counts["TRIM"]
    signal = detect(case["reports"], quarter=QUARTERS[1], as_of=AS_OF, increases=up, decreases=down)
    if not signal:
        return None
    trades = [(r, p, _sec(case["cik"], r.accession, r.document)) for r, p in signal.pop("rows")]
    last_link = next(url for r, p, url in trades if r.filed == signal["last"])
    return dict(**signal, issuer=case["issuer"], as_of=AS_OF, quarters=QUARTERS, trades=trades,
                last_link=last_link,
                positions=positions, up=up, down=down, trims=counts["TRIM"], exits=counts["EXIT"])
