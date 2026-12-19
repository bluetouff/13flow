"""Dated SEC activity codes for the 13F cockpit. Only the CLI contacts the SEC."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import struct
import zlib
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .confluence_cache import read_cache, snapshot_stamp
from .watch_metrics import SYMBOL, quarters
from .watch_store import encode, state

FILE = "trump-sectors.json"
# SIC divisions, by two-digit major group. Funds are instruments, not industries.
DIVISIONS = {
    "A": ("Agriculture, forêts et pêche", "Agriculture, forestry and fishing", (1, 2, 7, 8, 9)),
    "B": ("Mines, pétrole et gaz", "Mining, oil and gas", (10, 12, 13, 14)),
    "C": ("Construction", "Construction", range(15, 18)),
    "D": ("Industrie manufacturière", "Manufacturing", range(20, 40)),
    "E": ("Transports, télécoms et réseaux", "Transportation, communications and utilities", range(40, 50)),
    "F": ("Commerce de gros", "Wholesale trade", (50, 51)),
    "G": ("Commerce de détail", "Retail trade", range(52, 60)),
    "H": ("Finance, assurance et immobilier", "Finance, insurance and real estate", range(60, 68)),
    "I": ("Services", "Services", (70, 72, 73, 75, 76, 78, 79, 80, 81, 82, 83, 84, 86, 87, 88, 89)),
    "J": ("Administration publique", "Public administration", range(91, 98)),
    "funds": ("Parts de fonds", "Fund shares", ()),
    "unknown": ("Non classés", "Unclassified", ()),
}
GROUPS = {n: key for key, (_, _, numbers) in DIVISIONS.items() for n in numbers}


def _submission_table(prefix):
    """Decode only sub.txt from a bounded ZIP prefix, without extracting any files."""
    if len(prefix) < 37:
        raise ValueError("Incomplete SEC archive header")
    header = struct.unpack_from("<4s5H3I2H", prefix)
    if (header[0] != b"PK\x03\x04" or header[2] not in (8, 0x808) or header[3] != 8
            or header[-2:] != (7, 0) or prefix[30:37] != b"sub.txt"):
        raise ValueError("Unexpected SEC archive layout")
    decoder = zlib.decompressobj(-15)
    data = decoder.decompress(prefix[37:], 12_000_000)
    if not decoder.eof or len(decoder.unused_data) < 16:
        raise ValueError("Incomplete SEC submissions")
    signature, crc, size, length = struct.unpack_from("<4sIII", decoder.unused_data)
    if (signature != b"PK\x07\x08" or crc != zlib.crc32(data) or length != len(data)
            or size != len(prefix) - 37 - len(decoder.unused_data)):
        raise ValueError("Inconsistent SEC submissions")
    return csv.DictReader(io.StringIO(data.decode("utf-8-sig")), delimiter="\t", quoting=csv.QUOTE_NONE)


def build(period, observed, fetch):
    dates = quarters(period)
    if period != dates[0] or observed.date().isoformat() < period:
        raise ValueError("Invalid sector quarter")
    companies = defaultdict(set)
    for row in json.loads(fetch("company_tickers.json")).values():
        symbol, cik, name = row["ticker"], row["cik_str"], row["title"]
        if (not SYMBOL.fullmatch(symbol) or type(cik) is not int or not 0 < cik < 10**10
                or not isinstance(name, str) or not name.strip() or len(name) > 256 or not name.isprintable()):
            raise ValueError("Invalid company index")
        companies[symbol].add((cik, name))
    funds = json.loads(fetch("company_tickers_mf.json"))
    if funds["fields"] != ["cik", "seriesId", "classId", "symbol"]:
        raise ValueError("Unexpected SEC fund index")
    shares = defaultdict(set)
    for cik, series, share, ticker in funds["data"]:
        if (type(cik) is not int or not 0 < cik < 10**10 or not re.fullmatch("S[0-9]{9}", series)
                or not re.fullmatch("C[0-9]{9}", share) or not isinstance(ticker, str)):
            raise ValueError("Invalid SEC fund class")
        if ticker and SYMBOL.fullmatch(ticker.upper()):
            shares[ticker.upper()].add((cik, series, share))

    # Use the most recent quarter with a code. Conflicting codes within that
    # quarter block the match, even if an earlier quarter was unambiguous.
    latest = {}
    for end, previous in zip(dates, dates[1:]):
        suffix = end[:4] + "q" + str(int(end[5:7]) // 3)
        codes = defaultdict(set)
        for doc in _submission_table(fetch(f"dera/data/financial-statement-data-sets/{suffix}.zip")):
            if (not re.fullmatch("[0-9]{8}", doc["filed"]) or doc["sic"] is None
                    or not previous < datetime.strptime(doc["filed"], "%Y%m%d").date().isoformat() <= end
                    or not re.fullmatch(r"[0-9]{1,10}", doc["cik"]) or not int(doc["cik"])):
                raise ValueError("Unexpected SEC reporting interval")
            if doc["sic"]:
                if not re.fullmatch("[0-9]{4}", doc["sic"]):
                    raise ValueError("Invalid SEC activity code")
                codes[int(doc["cik"])].add(doc["sic"])
        if not codes:
            raise ValueError("Missing SIC data")
        for cik, values in codes.items():
            latest.setdefault(cik, [next(iter(values)), end] if len(values) == 1 else None)

    issuers = {}
    for symbol, matches in companies.items():
        if len(matches) == 1 and symbol not in shares:
            (cik, name), = matches
            code = latest.get(cik)
            if code and int(code[0][:2]) in GROUPS:
                issuers[symbol] = [cik, *code, name]
    unique_funds = sorted(t for t, ids in shares.items() if len(ids) == 1 and t not in companies)
    doc = {"period": period, "observed": observed.isoformat(), "issuers": issuers, "funds": unique_funds}
    return {"data": doc, "sha256": hashlib.sha256(encode(doc).encode()).hexdigest()}


def validate(snapshot, period):
    doc = snapshot["data"]
    dates = quarters(period)
    observed = datetime.fromisoformat(doc["observed"])
    if (doc["period"] != period or observed.utcoffset() != timedelta(0)
            or observed.date().isoformat() < period or observed > datetime.now(timezone.utc)
            or hashlib.sha256(encode(doc).encode()).hexdigest() != snapshot["sha256"]
            or not doc["issuers"] or not isinstance(doc["funds"], list) or not doc["funds"]
            or doc["funds"] != sorted(set(doc["funds"]))):
        raise ValueError("Invalid sector snapshot")
    index = {}
    for ticker, (cik, sic, end, name) in doc["issuers"].items():
        if (not SYMBOL.fullmatch(ticker) or type(cik) is not int or not 0 < cik < 10**10
                or not re.fullmatch("[0-9]{4}", sic) or end not in dates[:4]
                or not isinstance(name, str) or not name.strip() or len(name) > 256 or not name.isprintable()):
            raise ValueError("Invalid sector record")
        index[ticker] = {"sector": GROUPS[int(sic[:2])], "sic": sic, "sic_period": end,
                         "issuer_cik": str(cik).zfill(10), "issuer_name": name}
    for ticker in doc["funds"]:
        if not SYMBOL.fullmatch(ticker) or ticker in index:
            raise ValueError("Invalid fund record")
        index[ticker] = {"sector": "funds"}
    return {"observed": doc["observed"], "index": index}


def reference(directory, period, cached):
    path = Path(directory) / FILE
    try:
        stamp = snapshot_stamp(path)
        return cached("trump_sectors", lambda: {**validate(read_cache(path, stamp=stamp), period), "revision": stamp},
                      version=(period, stamp), immutable_snapshot=True)
    except (OSError, KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        return None


def _fetcher():
    import requests
    from .edgar import RateLimiter

    ua = os.environ["SEC_UA"]
    rate = float(os.getenv("SMARTMONEY_EDGAR_RATE_PER_SEC", "1"))
    if (not ua.isprintable() or ua.count("@") != 1
            or not re.search(r"(?:^|[ <(])[^@\s<>()]+@(?:[a-z0-9-]+\.)+[a-z]{2,}(?=$|[ >)])", ua, re.ASCII | re.I)
            or re.search(r"[@.]example\.(com|org|net)\b", ua, re.I)
            or not math.isfinite(rate) or rate <= 0):
        raise ValueError("Configured SEC contact and positive rate required")
    limiter = RateLimiter(min(rate, 1.))

    def fetch(name):
        limit = 2_000_000 if name.endswith(".zip") else 8_000_000
        headers = {"User-Agent": ua, "Accept-Encoding": "identity"}
        if name.endswith(".zip"):
            headers["Range"] = f"bytes=0-{limit - 1}"
        limiter.wait()
        with requests.get("https://www.sec.gov/files/" + name, headers=headers, stream=True,
                          allow_redirects=False, timeout=25) as response:
            if response.status_code != (206 if "Range" in headers else 200):
                raise ValueError("SEC reference unavailable")
            raw = response.raw.read(limit + 1)
            if len(raw) > limit:
                raise ValueError("Oversized SEC reference")
            return raw
    return fetch


def main():
    from .confluence_checkpoint import ConfluenceCheckpoint, atomic_json

    directory = Path(os.environ["SMARTMONEY_CACHE_DIR"])
    root = Path(os.environ["SMARTMONEY_DB"]).resolve().parent
    with ConfluenceCheckpoint(root / "trump-sectors").locked():
        path = directory / "watch-v1.db"
        if path.is_symlink():
            raise ValueError("Invalid panel location")
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            period = state(db)["periods"][0]
        if reference(directory, period, lambda name, load, **kw: load()):
            print("Sector reference already available for", period)
            return
        snapshot = build(period, datetime.now(timezone.utc), _fetcher())
        validate(snapshot, period)
        atomic_json(directory / FILE, snapshot)
        print("Sector reference ready for", period)


if __name__ == "__main__":
    main()
