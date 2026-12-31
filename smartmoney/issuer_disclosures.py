"""Offline-backed public SEC references for audited issuer identities."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path

from .annual_financials import ACCESSION, CIK, DOCUMENT, SYMBOL, calendar_day
from .confluence_cache import read_cache, snapshot_stamp
from .issuer_bindings import _cusip

FILE = "issuer-disclosures.json"
MAX_BYTES = 1_000_000


def checksum(data):
    raw = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(raw).hexdigest()


def filing_link(cik, accession, document=None):
    if not CIK.fullmatch(cik) or not int(cik) or not ACCESSION.fullmatch(accession):
        raise ValueError("Invalid issuer filing identity")
    if document is not None and not DOCUMENT.fullmatch(document):
        raise ValueError("Invalid issuer filing document")
    return (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/"
            + (document or accession + "-index.htm"))


def _reference(cik, record, compiled, annual):
    filed = calendar_day(record["filed"])
    if filed > compiled:
        raise ValueError("Issuer filing postdates the snapshot")
    kind = record["form"]
    if annual:
        period = calendar_day(record["period"])
        if kind not in {"10-K", "20-F"} or not period <= filed or (compiled - period).days > 550:
            raise ValueError("Invalid annual issuer filing")
    elif kind not in {"4", "4/A"} or (compiled - filed).days > 90:
        raise ValueError("Invalid ownership filing")
    public = {"form": kind, "filed": record["filed"],
              "url": filing_link(cik, record["accession"], record.get("document"))}
    if annual:
        public["period"] = record["period"]
    return public


def validate(doc):
    data = doc["data"]
    if data["version"] != 1 or checksum(data) != doc["sha256"]:
        raise ValueError("Invalid issuer projection checksum")
    period = calendar_day(data["period"])
    built = calendar_day(data["as_of"])
    if built < period or not 1 <= len(data["issuers"]) <= 4000:
        raise ValueError("Invalid coverage scope")
    issuers = {}
    for cik, item in data["issuers"].items():
        if not CIK.fullmatch(cik) or not int(cik):
            raise ValueError("Invalid issuer CIK")
        name = item["name"]
        if not isinstance(name, str) or not name.strip() or len(name) > 250 or not name.isprintable():
            raise ValueError("Invalid SEC issuer name")
        reports = item["annual"]
        forms = item["form4"]
        if (not isinstance(forms, list) or len(forms) > 3
                or len({row["accession"] for row in forms}) != len(forms)):
            raise ValueError("Invalid issuer ownership references")
        issuers[cik] = {
            "cik": cik, "name": name, "period": data["period"], "as_of": data["as_of"],
            "annual": _reference(cik, reports, built, True) if reports else None,
            "form4": [_reference(cik, row, built, False) for row in forms], "tickers": [],
        }
    symbols = {}
    for ticker, link in data["tickers"].items():
        cik, codes = link
        if (not SYMBOL.fullmatch(ticker) or cik not in issuers or not isinstance(codes, list)
                or not codes or not all(_cusip(code) for code in codes)):
            raise ValueError("Invalid issuer stock link")
        symbols[ticker] = (issuers[cik], frozenset(codes))
        issuers[cik]["tickers"].append(ticker)
    ordered = tuple(sorted(issuers.values(), key=lambda row: (row["name"].casefold(), row["cik"])))
    return {"period": data["period"], "as_of": data["as_of"], "issuers": issuers,
            "tickers": symbols, "ordered": ordered}


@lru_cache(maxsize=3)
def _load(path, stamp):
    try:
        # The small bound keeps cold reads predictable on stock routes.
        if stamp[2] > MAX_BYTES:
            return None
        return validate(read_cache(path, stamp=stamp))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def read(directory):
    path = Path(directory) / FILE
    try:
        return _load(path, snapshot_stamp(path))
    except (OSError, ValueError):
        return None


def for_stock(link, stock):
    if link is None:
        return None
    issuer, codes = link
    holders = stock["holders"]
    if (issuer["period"] == stock["latest_13f_quarter"] and holders
            and all(row["cusip"] in codes for row in holders)):
        return issuer
    return None
