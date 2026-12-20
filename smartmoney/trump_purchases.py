"""Officer purchases from SEC Form 4, with quarterly backfill and recent XML."""
from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from datetime import date
from zipfile import ZipFile

from .forms4 import _safe_xml, _txt
from .trump_evidence import SINCE, cik, day, decimal, text
from .trump_form4 import _line
from .watch_metrics import ACCESSION

INDEX = "https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets"
ARCHIVE = re.compile(r"/files/(?:[a-z]+/)?data/insider-transactions-data-sets/([0-9]{4})q([1-4])_form345\.zip")
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
MAX_FILINGS = 3_000
FOREIGN_PRICE = re.compile(
    r"[€£¥]|(?:C|A|HK|SG|NZ|R)\$|\b(?:EUR|GBP|CAD|AUD|NZD|HKD|SGD|JPY|CHF|DKK|NOK|SEK|CNY|BRL|INR|"
    r"MXN|ZAR|euros?|sterling|yen|yuan|reais|kroner|krona|Swiss francs?|Canadian dollars?)\b", re.I,
)


def archive_date(value):
    d, m, y = value.split("-")
    return date(int(y), MONTHS.index(m) + 1, int(d)).isoformat()


def _tsv(archive, name, columns):
    info = archive.getinfo(name + ".tsv")
    if not 0 < info.file_size <= 100_000_000:
        raise ValueError("SEC table exceeds the data budget")
    with io.TextIOWrapper(archive.open(info), encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source, delimiter="\t", quoting=csv.QUOTE_NONE)
        if not reader.fieldnames or not set(columns) <= set(reader.fieldnames) or len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise ValueError("Unexpected SEC table columns")
        for row in reader:
            if None in row or any(row[k] is None for k in columns):
                raise ValueError("Malformed SEC table row")
            yield row


def _document(accession, filed, form, original, *, verified_price=False):
    if not ACCESSION.fullmatch(accession) or form not in {"4", "4/A"} or (original and day(original) > filed):
        raise ValueError("Invalid SEC ownership document")
    return {"accession": accession, "filed": day(filed), "form": form, "original": original,
            "verified_price": verified_price, "owners": {}, "events": []}


def _owner(owners, number, name, title, officer):
    number = cik(number.zfill(10))
    role = (text(name), text(title, optional=True), officer)
    if owners.setdefault(number, role) != role:
        raise ValueError("Conflicting reporting owner")


def _purchase(doc, index, txn):
    if txn["code"] != "P" or txn["direction"] != "A":
        return
    if not any(data[2] for data in doc["owners"].values()):
        return
    traded = day(txn["date"])
    if traded < SINCE:
        return
    if traded > doc["filed"]:
        raise ValueError("SEC purchase occurs after filing")
    shares = decimal(txn["shares"])
    price = txn["price"] or None
    if price and not decimal(price):
        price = None
    if shares <= 0 or txn["ownership"] not in ("D", "I") or not txn["title"]:
        raise ValueError("Invalid purchase line")
    doc["events"].append({"line": index, "date": traded, "security": text(txn["title"]), "shares": txn["shares"],
                          "unit_price_usd": price, "ownership": txn["ownership"]})


def bulk(files, issuers, cutoff):
    """Index just the eligible issuers' ownership filings from official archives."""
    result = defaultdict(dict)
    for path in files:
        with ZipFile(path) as archive:
            selected = {}
            columns = ("ISSUERCIK", "ACCESSION_NUMBER", "DOCUMENT_TYPE", "FILING_DATE", "DATE_OF_ORIG_SUB")
            for row in _tsv(archive, "SUBMISSION", columns):
                issuer, accession, form, filing_date, original = (row[k] for k in columns)
                issuer = issuer.zfill(10)
                if issuer not in issuers or form not in {"4", "4/A"}:
                    continue
                filed = archive_date(filing_date)
                if filed < SINCE or filed > cutoff:
                    continue
                if accession in result[issuer] or len(result[issuer]) >= MAX_FILINGS:
                    raise ValueError("Duplicate or oversized SEC issuer history")
                doc = _document(accession, filed, form, archive_date(original) if original else "")
                selected[accession] = result[issuer][accession] = doc
            columns = ("ACCESSION_NUMBER", "RPTOWNERCIK", "RPTOWNERNAME", "RPTOWNER_TITLE", "RPTOWNER_RELATIONSHIP")
            for row in _tsv(archive, "REPORTINGOWNER", columns):
                doc = selected.get(row["ACCESSION_NUMBER"])
                if doc is not None:
                    _owner(doc["owners"], row["RPTOWNERCIK"], row["RPTOWNERNAME"], row["RPTOWNER_TITLE"],
                           "officer" in row["RPTOWNER_RELATIONSHIP"].lower().split(","))
            columns = ("ACCESSION_NUMBER", "TRANS_CODE", "TRANS_ACQUIRED_DISP_CD", "TRANS_DATE", "TRANS_SHARES",
                       "TRANS_PRICEPERSHARE", "SECURITY_TITLE", "DIRECT_INDIRECT_OWNERSHIP", "NONDERIV_TRANS_SK")
            for row in _tsv(archive, "NONDERIV_TRANS", columns):
                doc = selected.get(row["ACCESSION_NUMBER"])
                if (doc is not None and row["TRANS_CODE"] == "P" and row["TRANS_ACQUIRED_DISP_CD"] == "A"
                        and any(data[2] for data in doc["owners"].values())):
                    _purchase(doc, int(row["NONDERIV_TRANS_SK"]), {"code": "P", "direction": "A",
                              "date": archive_date(row["TRANS_DATE"]), "title": row["SECURITY_TITLE"],
                              "shares": row["TRANS_SHARES"], "price": row["TRANS_PRICEPERSHARE"],
                              "ownership": row["DIRECT_INDIRECT_OWNERSHIP"]})
            if any(not doc["owners"] for doc in selected.values()):
                raise ValueError("Incomplete SEC reporting-owner data")
    return result


def xml_document(xml, issuer, accession, filed, form):
    root = _safe_xml(xml)
    if root.tag.rsplit("}", 1)[-1] != "ownershipDocument" or _txt(root, "documentType") != form:
        raise ValueError("SEC ownership form does not match listing")
    doc = _document(accession, filed, form, _txt(root, "dateOfOriginalSubmission"), verified_price=True)
    flags = root.findall("{*}aff10b5One")
    if len(flags) == 1:
        doc["plan"] = {"true": True, "1": True, "false": False, "0": False}.get(
            (flags[0].text or "").strip().lower())
    for person in root.findall("{*}reportingOwner"):
        _owner(doc["owners"], _txt(person, "rptOwnerCik"), _txt(person, "rptOwnerName"), _txt(person, "officerTitle"),
               _txt(person, "isOfficer").lower() in ("1", "true"))
    published_issuer = cik(_txt(root.find("{*}issuer"), "issuerCik").zfill(10))
    if published_issuer != issuer and issuer in doc["owners"]:
        return None  # The company filed as a reporting owner of a different company.
    if published_issuer != issuer or not doc["owners"]:
        raise ValueError("SEC ownership document does not match issuer")
    notes = {note.attrib.get("id"): " ".join(note.itertext()) for note in root.findall("{*}footnotes/{*}footnote")}
    non_usd_remark = FOREIGN_PRICE.search(_txt(root, "remarks")) is not None
    for index, node in enumerate(root.findall("{*}nonDerivativeTable/{*}nonDerivativeTransaction")):
        line = _line(node, "I")
        # Form 4 calls for USD. A price footnote can indicate another currency.
        price_notes = node.findall("{*}transactionAmounts/{*}transactionPricePerShare/{*}footnoteId")
        if non_usd_remark or any(FOREIGN_PRICE.search(notes.get(note.attrib.get("id"), "")) for note in price_notes):
            line["price"] = None
        _purchase(doc, index, line)
    return doc


def recent(sec, start, through, known, get_json, get_xml, *, verify=()):
    """Fetch newer EDGAR filings and original XML for archive purchases with rounded values."""
    issuer = cik(str(sec["cik"]).zfill(10))
    listing = sec["filings"]
    blocks = [listing["recent"]]
    earliest = min([start, *(known[a]["filed"] for a in verify)])
    for older in listing["files"]:
        if day(older["filingTo"]) < earliest or day(older["filingFrom"]) > through:
            continue
        name = older["name"]
        if not re.fullmatch(rf"CIK{issuer}-submissions-[0-9]{{3,6}}\.json", name) or len(blocks) > 10:
            raise ValueError("Invalid SEC older submissions list")
        blocks.append(get_json(name))
    result = {}
    for block in blocks:
        columns = [block[k] for k in ("accessionNumber", "form", "filingDate", "primaryDocument")]
        if not all(isinstance(c, list) for c in columns) or len({len(c) for c in columns}) != 1:
            raise ValueError("Incomplete SEC submissions list")
        for accession, form, filed, document in zip(*columns):
            if form not in {"4", "4/A"} or not earliest <= day(filed) <= through:
                continue
            if accession not in verify and (filed < start or accession in known):
                continue
            if accession in result or len(result) >= MAX_FILINGS:
                raise ValueError("Duplicate or oversized SEC issuer history")
            if accession in verify and known[accession]["filed"] != filed:
                raise ValueError("SEC original does not match the archive purchase")
            result[accession] = get_xml(issuer, accession, filed, form, document)
            if accession in verify and result[accession] is None:
                raise ValueError("SEC original does not match the archive purchase")
    return [doc for doc in result.values() if doc is not None]


def summarize(docs, as_of, through):
    """Treat unresolved amendments and potentially repeated beneficial ownership as review items."""
    review = set()
    superseded = set()
    originals = [doc for doc in docs if doc["form"] == "4"]
    for amendment in (doc for doc in docs if doc["form"] == "4/A"):
        owners = amendment["owners"].keys()
        matches = [doc for doc in originals if owners & doc["owners"].keys()
                   and (not amendment["original"] or amendment["original"] == doc["filed"])]
        # Form 4/A may include only corrected lines. Never add it to the original or
        # assume it replaces all purchases. A reader can inspect both filings.
        affected = {doc["accession"] for doc in matches if doc["events"]}
        if affected or amendment["events"]:
            review.update(affected | {amendment["accession"]})
            superseded.update(affected)
    grouped = defaultdict(list)
    for doc in originals:
        if not doc["events"] or doc["accession"] in superseded:
            continue
        if len(doc["owners"]) != 1:
            review.add(doc["accession"])
            continue
        (owner_cik, (owner, title, _)), = doc["owners"].items()
        for row in doc["events"]:
            key = row["date"], row["security"].upper(), decimal(row["shares"])
            grouped[key].append({**row, "accession": doc["accession"], "filed": doc["filed"], "owner_cik": owner_cik,
                                 "owner": owner, "title": title, "price_verified": doc["verified_price"],
                                 "unit_price_usd": row["unit_price_usd"] if doc["verified_price"] else None})
    events = []
    for group in grouped.values():
        accessions = {row["accession"] for row in group}
        if len(accessions) > 1 and (any(row["ownership"] == "I" for row in group)
                                   or len({row["owner_cik"] for row in group}) < len(accessions)):
            review.update(accessions)
        else:
            events.extend(group)
    pending = [{"accession": doc["accession"], "filed": doc["filed"],
                "dates": sorted({row["date"] for row in doc["events"]})}
               for doc in docs if doc["accession"] in review]
    return {"as_of": as_of, "through": through, "events": events,
            "review": sorted(pending, key=lambda doc: (doc["filed"], doc["accession"]), reverse=True)}
