"""Reporting-owner Form 4 feed. Only the CLI talks to EDGAR, never the cockpit."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from xml.etree.ElementTree import ParseError

from .confluence_cache import read_cache, snapshot_stamp
from .forms4 import Form4Client, _safe_xml, _txt, _value_of
from .trump_people import OWNERS, PEOPLE
from .watch_metrics import ACCESSION

FILE = "trump-form4.json"
WINDOW = timedelta(days=364)  # inclusive of the observation date
ROLES = ("isDirector", "isOfficer", "isTenPercentOwner", "isOther")
TABLES = {"nonDerivativeTransaction": "I", "derivativeTransaction": "II"}


def _cik(text):
    if not re.fullmatch(r"[0-9]{1,10}", text) or int(text) == 0:
        raise ValueError("Invalid SEC identity")
    return text.zfill(10)


def _line(node, table):
    def value(key):
        return _value_of(node, key) or None

    return {"table": table, "title": value("securityTitle"), "date": value("transactionDate"),
            "code": _txt(node, "transactionCode") or None, "shares": value("transactionShares"),
            "price": value("transactionPricePerShare"), "direction": value("transactionAcquiredDisposedCode"),
            "ownership": value("directOrIndirectOwnership")}


def _validate(filing):
    if (set(filing) != {"accession", "filed", "form", "ticker", "issuer", "issuer_cik",
                        "owners", "roles", "plan_10b5_1", "declarants", "lines"}
            or not ACCESSION.fullmatch(filing["accession"]) or filing["form"] not in ("4", "4/A")
            or _cik(filing["issuer_cik"]) != filing["issuer_cik"]
            or not filing["owners"] or sorted(set(filing["owners"])) != filing["owners"]
            or not set(filing["owners"]) <= OWNERS.keys()
            or set(filing["roles"]) != set(filing["owners"])
            or any(not isinstance(tags, list) or not set(tags).issubset(ROLES) for tags in filing["roles"].values())
            or (filing["plan_10b5_1"] is not None and type(filing["plan_10b5_1"]) is not bool)
            or type(filing["declarants"]) is not int or len(filing["owners"]) > filing["declarants"]
            or not isinstance(filing["issuer"], str) or not 1 <= len(filing["issuer"]) <= 256
            or not isinstance(filing["ticker"], str) or len(filing["ticker"]) > 64
            or not isinstance(filing["lines"], list)):
        raise ValueError("Invalid Form 4")
    date.fromisoformat(filing["filed"])
    for line in filing["lines"]:
        if (set(line) != {"table", "title", "date", "code", "shares", "price", "direction", "ownership"}
                or line["table"] not in ("I", "II") or line["ownership"] not in ("I", "D", None)
                or line["direction"] not in ("A", "D", None)
                or line["title"] is not None and (not isinstance(line["title"], str) or len(line["title"]) > 512)
                or line["code"] is not None and not re.fullmatch("[A-Z]", line["code"])
                or any(x is not None and not re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,20})?", x)
                       for x in (line["shares"], line["price"]))):
            raise ValueError("Invalid Form 4 transaction")
        if line["date"] is not None:
            date.fromisoformat(line["date"])


def parse_owner(xml, cik, meta):
    root = _safe_xml(xml)
    people = {_cik(_txt(node, "rptOwnerCik")): node for node in root.findall("{*}reportingOwner")}
    roles = {c: [key for key in ROLES if _txt(node, key).lower() in ("true", "1")]
             for c, node in people.items() if c in OWNERS}
    plan = {"true": True, "1": True, "false": False, "0": False}.get(_txt(root, "aff10b5One").lower())
    issuer = root.find("{*}issuer")
    if (root.tag.rsplit("}", 1)[-1] != "ownershipDocument" or cik not in people
            or _txt(root, "documentType") != meta["form"]):
        raise ValueError("Form 4 does not match the requested reporting owner or form")
    filing = {"accession": meta["accession"], "filed": meta["filing_date"], "form": meta["form"],
              "ticker": _txt(issuer, "issuerTradingSymbol"), "issuer": _txt(issuer, "issuerName"),
              "issuer_cik": _cik(_txt(issuer, "issuerCik")), "owners": sorted(roles),
              "roles": roles, "plan_10b5_1": plan, "declarants": len(people), "lines": []}
    for node in root.iter():
        table = TABLES.get(node.tag.rsplit("}", 1)[-1])
        if table:
            filing["lines"].append(_line(node, table))
    _validate(filing)
    return filing


def _document(client, cik, meta):
    path = client._filing_cache_path(cik, meta["accession"])
    xml = client._read_filing_cache(path)
    if xml:
        try:
            return parse_owner(xml, cik, meta)
        except (ValueError, ParseError):
            pass
    xml = client.fetch_ownership_xml(meta["accession"], cik, primary_document=meta["primary_document"])
    filing = parse_owner(xml, cik, meta)
    client._write_filing_cache(path, xml)
    return filing


def _digest(data):
    body = {key: data[key] for key in ("since", "observed", "owners", "rows")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, allow_nan=False).encode()).hexdigest()


def refresh_owners(directory, client, observed):
    """Stop on any incomplete list or invalid XML. Keep previously validated XML for retries."""
    from .confluence_checkpoint import atomic_json

    if observed.utcoffset() != timedelta(0):
        raise ValueError("UTC observation time required")
    since = observed.date() - WINDOW
    docs = {}
    for cik in sorted(OWNERS):
        listings = client.list_form4_accessions(cik, since=since, limit=501, strict=True, reporting_owner=True)
        if len(listings) > 500:
            raise ValueError("Truncated Form 4 history")
        for meta in listings:
            client._check_budget()
            accession = meta["accession"]
            if accession not in docs:
                docs[accession] = _document(client, cik, meta)
            doc = docs[accession]
            if (cik not in doc["owners"] or meta["form"] != doc["form"] or meta["filing_date"] != doc["filed"]
                    or not since <= date.fromisoformat(doc["filed"]) <= observed.date()):
                raise ValueError("Conflicting Form 4 listing")
    rows = sorted(docs.values(), key=lambda d: (d["filed"], d["accession"]), reverse=True)
    snapshot = {"observed": observed.isoformat(), "since": since.isoformat(), "owners": sorted(OWNERS),
                "rows": rows}
    snapshot["digest"] = _digest(snapshot)
    if len(json.dumps(snapshot)) > 32_000_000:
        raise ValueError("Oversized Form 4 history")
    atomic_json(Path(directory) / FILE, snapshot)
    return len(rows)


def _snapshot(path, stamp):
    data = read_cache(path, stamp=stamp)
    since = date.fromisoformat(data["since"])
    observed = datetime.fromisoformat(data["observed"])
    if (data["owners"] != sorted(OWNERS) or observed.utcoffset() != timedelta(0)
            or since != observed.date() - WINDOW or not isinstance(data["rows"], list)
            or _digest(data) != data["digest"]):
        raise ValueError("Inconsistent Form 4 history")
    seen = set()
    for doc in data["rows"]:
        _validate(doc)
        if doc["accession"] in seen or not since <= date.fromisoformat(doc["filed"]) <= observed.date():
            raise ValueError("Inconsistent Form 4 history")
        seen.add(doc["accession"])
    return observed, data["rows"]


def people_activity(directory, cached, person="", fund="", kind="", query="", page=1):
    path = Path(directory) / FILE
    try:
        stamp = snapshot_stamp(path)
        observed, docs = cached("trump_people", lambda: _snapshot(path, stamp),
                                version=stamp, immutable_snapshot=True)
        if not timedelta() <= datetime.now(timezone.utc) - observed <= timedelta(hours=48):
            return None
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError):
        return None

    eligible = {c for c, p in OWNERS.items() if (not person or person == c) and (not fund or fund in p.funds)}
    rows = [d for d in docs if eligible.intersection(d["owners"]) and query in d["ticker"].upper()
            and (not kind or any(t["code"] == kind for t in d["lines"]))]
    counts = Counter(c for doc in rows for c in doc["owners"] if c in eligible)
    since = observed.date() - WINDOW
    months = dict.fromkeys(((since + timedelta(days=i)).isoformat()[:7] for i in range(365)), 0)
    for doc in rows:
        months[doc["filed"][:7]] += 1
    pages = max(1, (len(rows) + 11) // 12)
    page = min(page, pages)
    return {"schema": "13flow/trump/people/v1", "observed": observed.isoformat(), "since": since.isoformat(),
            "matched": len(rows), "months": months, "issuers": len({d["issuer_cik"] for d in rows}),
            "people": [{"name": p.name, "cik": p.cik, "funds": p.funds,
                        "filings": counts[p.cik] if p.cik in eligible else None} for p in PEOPLE],
            "checked": len(eligible), "active": len(counts), "page": page, "pages": pages,
            "rows": rows[(page - 1) * 12:page * 12]}


def main():
    from .confluence_checkpoint import ConfluenceCheckpoint
    from .edgar import EdgarClient

    directory = Path(os.environ["SMARTMONEY_CACHE_DIR"])
    db = os.environ.get("SMARTMONEY_DB")
    root = Path(db).resolve().parent if db else directory
    checkpoint = ConfluenceCheckpoint(root / "form4-owners", budget_seconds=900)
    with checkpoint.locked():
        ua = os.environ["SEC_UA"]
        rate = float(os.getenv("SMARTMONEY_EDGAR_RATE_PER_SEC", "1"))
        contact = re.search(r"(?:^|[ <(])[^@\s<>()]+@([a-z0-9.-]+)(?=$|[ >)])", ua, re.ASCII | re.I)
        labels = contact[1].lower().split(".") if contact else []
        if (not ua.isprintable() or ua.count("@") != 1 or len(labels) < 2 or not all(labels)
                or ".".join(labels[-2:]) in {"example.com", "example.net", "example.org"}
                or not math.isfinite(rate) or rate <= 0):
            raise ValueError("A configured SEC contact and a positive request rate are required")
        client = Form4Client(client=EdgarClient(ua, rate_per_sec=min(1., rate)), cache_dir=checkpoint.directory,
                             check_budget=checkpoint.check_budget)
        print("Form 4 filings:", refresh_owners(directory, client, datetime.now(timezone.utc)))


if __name__ == "__main__":
    main()
