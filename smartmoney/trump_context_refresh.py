"""Build only auxiliary references. Existing ownership filings are strictly local."""
from __future__ import annotations

import json
import os
import re
from csv import Error as CSVError
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

from . import trump_context as context, trump_evidence as evidence, trump_obligations, trump_purchases as purchases
from .confluence_cache import database_stamp, snapshot_stamp
from .confluence_checkpoint import ConfluencePending, atomic_json
from .edgar import RateLimiter
from .trump import read_panel
from .trump_evidence_refresh import SOURCE_ERRORS, _cache_data, _read_existing_xml
from .watch_reference import _get


def _archive_flags(directory, wanted):
    flags = defaultdict(set)
    for path in directory.glob("*_form345.zip"):
        if not re.fullmatch(r"[0-9]{4}q[1-4]_form345\.zip", path.name):
            continue
        found = []
        try:
            if not 0 < snapshot_stamp(path)[2] <= 40_000_000:
                continue
            with ZipFile(path) as archive:
                cols = ("ISSUERCIK", "ACCESSION_NUMBER", "DOCUMENT_TYPE", "FILING_DATE")
                for row in purchases._tsv(archive, "SUBMISSION", cols):
                    key = (row["ISSUERCIK"].zfill(10), row["ACCESSION_NUMBER"])
                    if key not in wanted or row["DOCUMENT_TYPE"] != "4":
                        continue
                    if purchases.archive_date(row["FILING_DATE"]) != wanted[key][0]["filed"]:
                        continue
                    value = (row.get("AFF10B5ONE") or "").strip().lower()
                    if value in ("0", "1", "false", "true"):
                        found.append((key, value in ("1", "true")))
        except SOURCE_ERRORS + (CSVError, RuntimeError):
            continue  # An unreadable archive is not an unchecked box.
        for key, value in found:
            flags[key].add(value)
    return flags


def plans(directory, issuers):
    def trade(r):
        # Bulk line IDs and XML offsets differ. Match the actual trade instead.
        return r["date"], r["security"], Decimal(r["shares"]), r["ownership"]

    wanted = defaultdict(list)
    for issuer in issuers.values():
        for event in (issuer["purchases"] or {}).get("events", ()):
            wanted[issuer["cik"], event["accession"]].append(event)
    result = defaultdict(dict)
    if not wanted:
        return result
    flags = _archive_flags(directory, wanted)
    shared = _read_existing_xml(directory.parent / "form4-filings")
    for (number, acc), rows in wanted.items():
        filed = rows[0]["filed"]
        if any(row["filed"] != filed for row in rows):
            continue
        values = flags[number, acc]
        try:
            documents = [_cache_data(directory / f"{number}-{acc}.json", {}).get("xml")]
            if shared:
                documents.append(shared._read_filing_cache(shared._filing_cache_path(number, acc)))
            for xml in documents:
                if xml is None:
                    continue
                doc = purchases.xml_document(xml, number, acc, filed, "4")
                if (not doc or set(doc["owners"]) != {r["owner_cik"] for r in rows}
                        or not {trade(r) for r in rows} <= {trade(r) for r in doc["events"]}):
                    raise ValueError("Inconsistent ownership filing")
                if doc.get("plan") is not None:
                    values.add(doc["plan"])
        except SOURCE_ERRORS:
            continue
        if len(values) == 1:
            result[number][acc] = [filed, next(iter(values))]
    return result


def _annual_filing(number, cutoff, sec):
    """Anchor SEC-only amounts to an actual annual filing, not a comparative column."""
    data = json.loads(sec(f"https://data.sec.gov/submissions/CIK{number}.json", limit=4_000_000))
    if str(data["cik"]).zfill(10) != number:
        return None
    recent = data["filings"]["recent"]
    fields = [recent[k] for k in ("form", "reportDate", "filingDate", "accessionNumber")]
    if not all(isinstance(col, list) and len(col) == len(fields[0]) for col in fields):
        return None
    reports = []
    for form, end, filed, acc in zip(*fields):
        if form not in ("10-K", "10-K/A") or evidence.day(filed) > cutoff:
            continue
        if not end or evidence.day(end) > filed or not evidence.ACCESSION.fullmatch(acc):
            return None
        reports.append((end, filed, acc, form))
    if not reports:
        return None
    end, filed = max(r[:2] for r in reports)
    latest = {r for r in reports if r[:2] == (end, filed)}
    if len(latest) != 1 or (date.fromisoformat(cutoff) - date.fromisoformat(end)).days > 550:
        return None
    return latest.pop()


def _massive_annual(number, cutoff, massive):
    page = massive("/stocks/financials/v1/income-statements", {
        "cik": number, "timeframe": "annual", "filing_date.lte": cutoff, "sort": "period_end.desc", "limit": 1})
    if not page or not page.get("results"):
        return None
    row, = page["results"]
    value = row.get("revenue")
    if (row["cik"] != number or row["timeframe"] != "annual"
            or not evidence.day(row["period_end"]) <= evidence.day(row["filing_date"]) <= cutoff
            or type(value) not in (int, float) or not 0 < value <= 2**53 - 1 or int(value) != value
            or (date.fromisoformat(cutoff) - date.fromisoformat(row["period_end"])).days > 550):
        return None
    return row


def annual(number, cutoff, massive, sec, today):
    """Use the selected source explicitly. A Massive failure never switches modes."""
    evidence.cik(number)
    filing = None
    if massive is None:
        filing = _annual_filing(number, cutoff, sec)
        if not filing:
            return None
        end, filed, accession, form = filing
        provenance = {"source": "sec", "form": form}
    else:
        row = _massive_annual(number, cutoff, massive)
        if not row:
            return None
        end = row["period_end"]
        provenance = {"massive_filed": row["filing_date"]}
    raw = sec(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{number}.json", limit=24_000_000)
    facts = json.loads(raw, parse_float=Decimal)
    if str(facts["cik"]).zfill(10) != number:
        return None
    gaap = facts["facts"].get("us-gaap", {})
    candidates = []
    for tag in context.REVENUE_TAGS:
        for fact in gaap.get(tag, {}).get("units", {}).get("USD", []):
            if (fact.get("form") not in ("10-K", "10-K/A") or fact.get("fp") != "FY"
                    or not evidence.day(fact["end"]) <= evidence.day(fact["filed"]) <= cutoff
                    or not 350 <= (date.fromisoformat(fact["end"]) - date.fromisoformat(fact["start"])).days + 1 <= 380):
                continue
            candidates.append((tag, fact))
    if (filing and form == "10-K" and gaap and not any(f["end"] >= end for _, f in candidates)
            and not any(f.get("accn") == accession for item in gaap.values()
                        for unit in item["units"].values() for f in unit)):
        # A missing filing is different from a filing with conflicting or unusable facts.
        from .trump_revenue_xml import annual_facts
        candidates = annual_facts(number, end, filed, accession, sec)
        provenance["source"] = "sec-xbrl"
    if not candidates or max(f["end"] for _, f in candidates) != end:
        return None
    latest = max(f["filed"] for _, f in candidates if f["end"] == end)
    matches = [(tag, f) for tag, f in candidates if f["end"] == end and f["filed"] == latest]
    if len({(f["accn"], f["start"], f["form"]) for _, f in matches}) != 1:
        return None
    # FASB Revenue Guide, example 10. Customer contracts may be a component
    # of total Revenues. Never add those figures or pick the largest number.
    if filing and any(tag == "Revenues" for tag, _ in matches):
        matches = [(tag, f) for tag, f in matches if tag in ("Revenues", "SalesRevenueNet")]
    tag, fact = matches[0]
    value = fact["val"]
    if (any(type(f["val"]) not in (int, Decimal) or f["val"] != value for _, f in matches)
            or not 0 < value <= 2**53 - 1 or value != int(value)):
        return None
    if filing:
        if (latest, fact["accn"], fact["form"]) != (filed, accession, form):
            return None
    elif value != int(row["revenue"]):
        return None
    if not evidence.ACCESSION.fullmatch(fact["accn"]):
        return None
    return {"start": evidence.day(fact["start"]), "end": fact["end"], "filed": latest,
            "tag": tag, "accession": fact["accn"], "usd": str(int(value)),
            **provenance, "verified": today}


def refresh(directory, db_path, checkpoint, sec, today, *, sec_only=False):
    def uncached(name, build, **kw):
        return build()

    original_db = database_stamp(db_path)
    panel = read_panel(directory, str(db_path), uncached)
    if not panel:
        raise ValueError("Verified comparison required")
    evidence_path = Path(directory) / evidence.FILE
    stamp = snapshot_stamp(evidence_path)
    issuers = evidence.read_snapshot(directory, uncached, panel["input_sha256"], panel["periods"], today)
    if not issuers:
        raise ValueError("Verified evidence required")
    old, _ = context.references(directory, uncached, panel, today)
    histories, _ = trump_obligations.read(directory, uncached, issuers, panel, today, stamp)
    flags = plans(checkpoint.directory, issuers)
    records, pending = {}, set()
    for ticker, issuer in issuers.items():
        number = issuer["cik"]
        revenue = old["issuers"].get(number, {}).get("revenue")
        records[number] = {"plans": flags[number], "revenue": revenue}
        amounts = context.quarters(issuer["contracts"], panel["periods"], today, histories.get(ticker, {}))
        if amounts and revenue is None:
            # Before reconstruction the revised amount can guide reference collection only.
            amount = amounts[0]["close_usd"]
            if Decimal(amount if amount is not None else amounts[0]["revised_usd"]) > 0:
                pending.add(number)

    key = None if sec_only else os.environ.get("MASSIVE_API_KEY")
    rate = RateLimiter(1 / 13)
    notes = {}

    def massive(path, params):
        rate.wait()
        checkpoint.check_budget()
        try:
            return _get(path, params, key)
        except ValueError as exc:
            status = re.fullmatch(r"Massive HTTP ([1-5][0-9]{2})", str(exc))
            if status:
                notes["massive_http"] = int(status[1])
            raise

    if sec_only or key:
        for i, number in enumerate(sorted(pending), 1):
            if i == 1 or i % 5 == 0:
                print(f"Revenus annuels · {i}/{len(pending)} émetteurs", flush=True)
            try:
                records[number]["revenue"] = annual(number, panel["periods"][1], None if sec_only else massive, sec, today)
            except ConfluencePending:
                notes["context_paused"] = 1
                break
            except SOURCE_ERRORS:
                # Stop on the first provider error, keeping completed references for a later explicit run.
                notes["reference_error"] = 1
                break
    elif pending:
        notes["revenue_provider_unconfigured"] = len(pending)

    current = read_panel(directory, str(db_path), uncached)
    if (not current or database_stamp(db_path) != original_db or stamp != snapshot_stamp(evidence_path)
            or any(current[k] != panel[k] for k in ("input_sha256", "periods"))):
        raise ValueError("Inputs changed during scoring")
    snapshot = evidence.seal({"input_sha256": panel["input_sha256"], "periods": panel["periods"],
                              "as_of": today, "issuers": records})
    context.validate(snapshot, panel, today)
    if len(json.dumps(snapshot, allow_nan=False).encode()) > 32_000_000:
        raise ValueError("Oversized scoring references")
    atomic_json(Path(directory) / context.FILE, snapshot)
    return {"issuers": len(records), "verified_flags": sum(len(r["plans"]) for r in records.values()),
            "verified_revenue": sum(bool(r["revenue"]) for r in records.values()),
            "revenue_unavailable": sum(not records[n]["revenue"] for n in pending), **notes}
