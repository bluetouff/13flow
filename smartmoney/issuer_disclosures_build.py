"""Build issuer disclosures from a local 13F database and cached SEC documents."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import ZipFile

from defusedxml.common import DefusedXmlException

from .annual_financials import ACCESSION, DOCUMENT, SYMBOL, calendar_day
from .annual_financials_archive import _member
from .confluence_checkpoint import atomic_json
from .db import Store
from .form4_insights import CACHE_DIR, read_json
from .forms4 import parse_form4
from .issuer_bindings import load_manifest, verify_database
from .issuer_disclosures import MAX_BYTES, checksum, validate


def _recent_filings(recent, today):
    annual, ownership = [], {}
    columns = ("form", "accessionNumber", "filingDate", "reportDate", "primaryDocument")
    for kind, accession, filed, period, document in zip(*(recent[k] for k in columns), strict=True):
        if kind not in {"10-K", "20-F", "4", "4/A"} or not ACCESSION.fullmatch(accession):
            continue
        try:
            end = calendar_day(filed)
        except (TypeError, ValueError):
            continue
        if end > today:
            continue
        if kind in {"4", "4/A"}:
            ownership[accession] = filed
        elif period:
            try:
                period_end = calendar_day(period)
            except (TypeError, ValueError):
                continue
            if period_end <= end and (today - period_end).days <= 550:
                annual.append({"form": kind, "accession": accession, "filed": filed, "period": period,
                               "document": document if isinstance(document, str)
                               and DOCUMENT.fullmatch(document) else None})
    return max(annual, default=None, key=lambda row: (row["period"], row["filed"], row["accession"])), ownership


def _filing_cache(cache_path, identity):
    row = read_json(cache_path, 9_004_096)
    if not isinstance(row, dict):
        return None
    xml = row.get("xml")
    if (row.get("version") == 1 and row.get("identity") == identity and isinstance(xml, str)
            and hashlib.sha256(xml.encode()).hexdigest() == row.get("sha256")):
        return xml
    return None


def _form4(cache, cik, ownership, today):
    base = cache / "form4-filings"
    listing = read_json(base / "listings" / f"issuer-{cik}.json", 65_536)
    if isinstance(listing, dict) and listing.get("cik") == cik:
        expected = listing.pop("sha256", None)
        raw = json.dumps(listing, sort_keys=True, allow_nan=False).encode()
        if listing.get("version") == 1 and hashlib.sha256(raw).hexdigest() == expected:
            for meta in listing["filings"]:
                accession, filed = meta["accession"], meta["filing_date"]
                try:
                    calendar_day(filed)
                except (TypeError, ValueError):
                    continue
                if ACCESSION.fullmatch(accession) and (accession not in ownership or filed == ownership[accession]):
                    ownership[accession] = filed
    results = []
    floor = today - timedelta(days=90)
    for accession, filed in sorted(ownership.items(), key=lambda item: (item[1], item[0]), reverse=True):
        if not floor <= calendar_day(filed) <= today:
            continue
        key = f"{cik}-{accession}"
        for directory in (base, cache / CACHE_DIR / "xml"):
            xml = _filing_cache(directory / (key + ".json"), key)
            if xml is None:
                continue
            try:
                filing = parse_form4(xml, accession=accession, filing_date=filed)
            except (ValueError, ParseError, DefusedXmlException):
                continue
            if filing.issuer_cik == cik:
                results.append({"form": "4/A" if filing.amended else "4", "accession": accession, "filed": filed})
                break
        if len(results) == 3:
            break
    return results


def _symbols(db, quarter, bindings, official):
    result = {}
    symbols = sorted(official)
    with Store(str(db), read_only=True) as store:
        store.conn.execute("BEGIN")
        for offset in range(0, len(symbols), 400):
            selection = symbols[offset:offset + 400]
            identifiers = defaultdict(set)
            for ticker, cusip in store.conn.execute(f"""
                SELECT DISTINCT upper(h.ticker), h.cusip
                FROM share_portfolio_holdings h JOIN latest_filings f USING(accession)
                WHERE f.report_date=? AND h.put_call=''
                  AND upper(h.ticker) IN ({','.join('?' for _ in selection)})
                """, (quarter, *selection)):
                identifiers[ticker].add(cusip)
            for ticker, codes in identifiers.items():
                ciks = {bindings.get(code) for code in codes}
                if len(ciks) == 1 and ciks == official[ticker]:
                    result[ticker] = [next(iter(ciks)), sorted(codes)]
    return dict(sorted(result.items()))


def build(manifest_path, database, cache, today):
    manifest = load_manifest(manifest_path)
    verify_database(database, manifest)
    bindings = manifest["bindings"]
    quarter = manifest["report_date"]
    issuers, official = {}, defaultdict(set)
    with ZipFile(cache / "annual-bulk" / "submissions.zip") as archive:
        for cik in sorted(set(bindings.values())):
            name, annual, ownership = f"CIK {int(cik)}", None, {}
            member = f"CIK{cik}.json"
            if member in archive.NameToInfo:
                row = _member(archive, member, 16_000_000, ValueError)
                if str(row["cik"]).zfill(10) != cik:
                    raise ValueError("Mismatched issuer archive member")
                if isinstance(row["name"], str) and row["name"].strip():
                    name = " ".join(row["name"].split())
                annual, ownership = _recent_filings(row["filings"]["recent"], today)
                for ticker in row.get("tickers") or ():
                    if isinstance(ticker, str) and SYMBOL.fullmatch(ticker):
                        official[ticker].add(cik)
            issuers[cik] = {"name": name, "annual": annual, "form4": _form4(cache, cik, ownership, today)}
    data = {"version": 1, "period": quarter, "as_of": today.isoformat(), "issuers": issuers,
            "tickers": _symbols(database, quarter, bindings, official)}
    document = {"data": data, "sha256": checksum(data)}
    validate(document)
    if len(json.dumps(document, ensure_ascii=True)) > MAX_BYTES:
        raise ValueError("Issuer projection too large")
    return document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--cache", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    document = build(args.manifest, args.db, args.cache, datetime.now(timezone.utc).date())
    atomic_json(args.out, document)
    data = document["data"]
    print(json.dumps({"issuers": len(data["issuers"]), "ticker_links": len(data["tickers"]),
                      "10k": sum(bool(row["annual"] and row["annual"]["form"] == "10-K") for row in data["issuers"].values()),
                      "20f": sum(bool(row["annual"] and row["annual"]["form"] == "20-F") for row in data["issuers"].values()),
                      "form4": sum(bool(row["form4"]) for row in data["issuers"].values())}))


if __name__ == "__main__":
    main()
