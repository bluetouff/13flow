"""Read consolidated USD facts from an annual EDGAR instance missing from Company Facts."""
from __future__ import annotations

from datetime import date
from io import BytesIO
import re

from defusedxml.ElementTree import iterparse

from . import trump_context as context, trump_exhibits
from .trump_evidence import ACCESSION, cik, day

X = "{http://www.xbrl.org/2003/instance}"
DEI = re.compile(r"\{http://xbrl\.sec\.gov/dei/[0-9]{4}\}(.+)")
GAAP = re.compile(r"\{http://fasb\.org/us-gaap/[0-9]{4}\}(.+)")


def annual_facts(number, end, filed, accession, sec):
    """Only follow a single extracted instance in this exact 10-K's filing index."""
    if not ACCESSION.fullmatch(accession):
        return []
    base = f"{trump_exhibits.ARCHIVE}{int(cik(number))}/{accession.replace('-', '')}/"
    index = sec(base + accession + "-index.htm", limit=2_000_000)
    names = {r[-3] for r in trump_exhibits._rows(index) if len(r) >= 4
             and r[-4] == "EXTRACTED XBRL INSTANCE DOCUMENT" and r[-2] == "XML"}
    if len(names) != 1:
        return []
    name = names.pop()
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,119}\.xml", name) or ".." in name:
        return []
    raw = sec(base + name, limit=6_000_000)
    parser = iterparse(BytesIO(raw), events=("start-ns", "start"), forbid_dtd=True)
    root = None
    currency = False
    for event, item in parser:
        if event == "start-ns" and item[0] == "iso4217":
            if root is not None or item[1] != "http://www.xbrl.org/2003/iso4217":
                return []
            currency = True
        elif event == "start" and root is None:
            root = item
    if not currency or root.tag != X + "xbrl":
        return []

    periods, dollars, identity = {}, set(), {}
    seen = set()
    for node in root:
        key = node.get("id")
        if node.tag in (X + "unit", X + "context"):
            if not key or key in seen:
                return []
            seen.add(key)
        if node.tag == X + "unit" and len(node) == 1 and node.findtext(X + "measure") == "iso4217:USD":
            dollars.add(key)
        elif node.tag == X + "context":
            # Explicit dimensions identify products, regions, subsidiaries, etc.
            entity = node.find(X + "entity")
            if len(node) != 2 or entity is None or len(entity) != 1 or entity[0].tag != X + "identifier":
                continue
            if entity[0].text != number or entity[0].get("scheme") != "http://www.sec.gov/CIK":
                continue
            period = node.find(X + "period")
            if period is None or len(period) != 2 or period.findtext(X + "endDate") != end:
                continue
            start = day(period.findtext(X + "startDate"))
            if 350 <= (date.fromisoformat(end) - date.fromisoformat(start)).days + 1 <= 380:
                periods[key] = start
        elif field := DEI.fullmatch(node.tag):
            identity.setdefault(field[1], set()).add((node.get("contextRef"), node.text))
    required = {"EntityCentralIndexKey": number, "DocumentPeriodEndDate": end,
                "DocumentFiscalPeriodFocus": "FY", "DocumentType": "10-K"}
    if any(not identity.get(k) or any(ref not in periods or text != v for ref, text in identity[k])
           for k, v in required.items()):
        return []
    facts = []
    for node in root:
        tag = GAAP.fullmatch(node.tag)
        ref = node.get("contextRef")
        if not tag or tag[1] not in (*context.REVENUE_TAGS, context.TAX_INCLUSIVE) or ref not in periods:
            continue
        if (len(node) or node.get("unitRef") not in dollars or not re.fullmatch(r"[0-9]{1,16}", node.text or "")
                or node.get("{http://www.w3.org/2001/XMLSchema-instance}nil") in ("true", "1")):
            return []
        facts.append((tag[1], {"accn": accession, "form": "10-K", "filed": filed,
                               "start": periods[ref], "end": end, "val": int(node.text)}))
    return facts
