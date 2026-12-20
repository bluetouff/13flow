"""Dated subsidiary disclosures from annual SEC reports and independent UEI checks."""
from __future__ import annotations

import re
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

from . import trump_contracts as federal
from .confluence_checkpoint import atomic_json
from .confluence_cache import read_cache
from .trump_evidence import SINCE, UEI, cik, day, text
from .trump_recipients import Group, Recipient
from .watch_metrics import ACCESSION

ARCHIVE = "https://www.sec.gov/Archives/edgar/data/"
FILE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,119}\.html?", re.I)
LEGAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ',.&()/-]{3,139}", re.ASCII)


class _Tables(HTMLParser):
    """Read table cells. No links, scripts, CSS or markup are reused."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.row = self.cell = None
        self.hidden = False
        self.table = 0
        self.starts = []
        self.blocks = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        elif tag == "table":
            self.table += 1
            self.starts.append(len(self.rows))
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_data(self, data):
        if self.cell is not None and not self.hidden:
            self.cell.append(data)
        elif not self.table and not self.hidden and len(self.blocks) < 5000:
            value = " ".join(data.split())
            if LEGAL.fullmatch(value):
                self.blocks.append(value)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False
        elif tag == "table":
            self.table = max(0, self.table - 1)
        elif tag in ("td", "th") and self.cell is not None and self.row is not None:
            value = " ".join("".join(self.cell).replace("\u200b", "").split())
            if value:
                self.row.append(value)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = self.cell = None


def _rows(raw):
    parser = _Tables()
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    return parser.rows


def _names(raw, *, embedded=False):
    parser = _Tables()
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    rows = parser.rows
    if embedded:
        # A 20-F may incorporate its list by reference. Never read arbitrary
        # company names, counterparties or issuer mentions from the report.
        selected = []
        bounds = sorted(set(parser.starts + [len(rows)]))
        for start, end in zip(bounds, bounds[1:]):
            if (end - start > 2 and rows[start] == ["Name", "Country/Region", "Ownership Interest"]
                    and rows[start+1] == ["(%)"]):
                selected.extend(row for row in rows[start+2:end] if len(row) == 3 and row[-1] == "100")
        rows = selected
    elif not rows:
        # Some exhibits use standalone paragraphs instead of a table.
        rows = [[name, ""] for name in parser.blocks]
    names = {}
    for row in rows:
        if len(row) >= 3 and re.fullmatch(r"[0-9]{1,4}[.]", row[0]):
            row = row[1:]
        if len(row) < 2:
            continue
        name = row[0].rstrip("*").strip()
        # Ownership is sometimes split across cells or given as a number
        # under a percentage heading. Do not retain partial or unclear stakes.
        values = row[1:]
        if len(values) >= 2 and values[-1] == "%":
            name = re.split(r", [^,]+, US(?:A)?(?: [(].*[)])?$", name)[0]
            values = [*values[:-2], values[-2] + "%"]
        if any(("%" in v or re.fullmatch(r"[0-9.]+", v)) and not re.fullmatch(r"100(?:[.]0+)?[ ]*%?", v)
               for v in values):
            continue
        if not LEGAL.fullmatch(name) or name.upper().startswith("SUBSIDIARIES OF "):
            continue
        key = federal._legal_name(name)
        if len(key) >= 2 and key[-1] in {"INC", "CORP", "LLC", "LP", "LTD", "PLC", "CO", "BANK"}:
            names[key] = name
    return names


def _filing(number, accession, fetch, work, form):
    if not ACCESSION.fullmatch(accession):
        raise ValueError("Invalid 10-K accession")
    base = f"{int(number)}/{accession.replace('-', '')}/"
    path = Path(work) / f"subs-v4-{number}-{accession}.json"
    try:
        stored = read_cache(path)
    except FileNotFoundError:
        index = fetch(ARCHIVE + base + accession + "-index.htm", limit=2_000_000)
        foreign = form.startswith("20-F")
        rows = [(r[-3].removesuffix(" iXBRL"), r[-2]) for r in _rows(index) if len(r) >= 4]
        pattern = r"EX-8(?:\.\d+)?" if foreign else r"EX-21(?:\.\d+)?"
        files = {filename for filename, kind in rows if re.fullmatch(pattern, kind, re.I)}
        embedded = foreign and not files
        if embedded:
            files = {filename for filename, kind in rows if kind == form}
        if len(files) != 1:
            return None
        filename, = files
        if not FILE.fullmatch(filename) or ".." in filename:
            return None
        names = _names(fetch(ARCHIVE + base + filename, limit=16_000_000 if embedded else 4_000_000),
                       embedded=embedded)
        stored = {"file": filename, "names": list(names.values())}
        atomic_json(path, stored)
    if (not FILE.fullmatch(stored["file"]) or ".." in stored["file"] or not isinstance(stored["names"], list)
            or not all(LEGAL.fullmatch(value) for value in stored["names"])):
        raise ValueError("Invalid Exhibit 21 checkpoint")
    return base + stored["file"], {federal._legal_name(n): n for n in stored["names"]}


def _reports(sec, fetch, work, today):
    number = cik(str(sec["cik"]).zfill(10))
    recent = sec.get("filings", {}).get("recent", {})
    reports = {}
    for i, form in enumerate(recent.get("form", [])):
        if form not in ("10-K", "10-K/A", "20-F", "20-F/A"):
            continue
        report = day(recent["reportDate"][i])
        filed = day(recent["filingDate"][i])
        if report <= filed <= today:
            reports.setdefault(report, []).append((filed, recent["accessionNumber"][i], form))
    for report in sorted(reports, reverse=True)[:2]:
        if (date.fromisoformat(today) - date.fromisoformat(report)).days > 850:
            break
        # An amendment may only update compensation and omit the original list.
        for filed, accession, form in sorted(reports[report], reverse=True)[:3]:
            document = _filing(number, accession, fetch, work, form)
            if document:
                break
        if not document:
            break
        info = {"period": report, "filed": filed, "path": document[0]}
        if form.startswith("20-F"):
            info["form"] = "20-F"
        yield info, document[1]


def _match(sec, names, get, today):
    # Discovery is bounded. Search hits never supply the amounts.
    possible = {}
    first = sec["name"].split()[0].upper()
    ordered = sorted(names, key=lambda key: (not names[key].upper().startswith(first), names[key]))
    terms = []
    if len(ordered) > 400:
        raise ValueError("Subsidiary list requires review")
    for key in ordered:
        terms.append(names[key])
        # Federal registrations often abbreviate or omit punctuation in legal suffixes.
        normalized = " ".join(key)
        if normalized != names[key].upper():
            terms.append(normalized)
    for offset in range(0, len(terms), 10):
        filters = federal.filters_for("", SINCE, today)
        filters["recipient_search_text"] = terms[offset:offset + 10]
        reply = get("search/spending_by_award/", {"filters": filters, "fields": federal.FIELDS + ["recipient_id"],
                    "limit": 100, "page": 1, "sort": "Award Amount", "order": "desc",
                    "spending_level": "awards", "subawards": False})
        if (reply["spending_level"] != "awards" or reply["page_metadata"]["page"] != 1
                or not isinstance(reply["results"], list) or len(reply["results"]) > 100):
            raise ValueError("Invalid subsidiary search")
        if reply["page_metadata"].get("hasNext") is not False:
            raise ValueError("Incomplete subsidiary search")
        for hit in reply["results"]:
            name = federal._legal_name(hit["Recipient Name"])
            uei, profile = hit["Recipient UEI"], hit["recipient_id"]
            if name in names and UEI.fullmatch(uei or "") and federal.PROFILE.fullmatch(profile or ""):
                if possible.setdefault(uei, (name, profile)) != (name, profile):
                    raise ValueError("Conflicting subsidiary identity")
    return _confirmed(sec, names, get, possible)


def _registered(sec, names, previous, get):
    """A registration without awards needs two disclosures and the issuer's US address."""
    office = federal.business_address(sec)
    if not office:
        return None
    parent = federal._legal_name(sec["name"])
    # Keep directory lookups bounded, even for large groups. A partial set of
    # verified UEIs only describes the recipients shown on the detail page.
    candidates = sorted(key for key in names.keys() & previous.keys() if key[:1] == parent[:1])
    possible = {}
    for key in candidates[:4]:
        reply = get("recipient/", {"keyword": " ".join(key), "award_type": "all", "page": 1,
                                   "limit": 100, "sort": "name", "order": "asc"})
        if (reply["page_metadata"]["hasNext"] is not False or not isinstance(reply["results"], list)
                or len(reply["results"]) > 100):
            raise ValueError("Incomplete subsidiary directory")
        for item in reply["results"]:
            uei, profile = item["uei"], item["id"]
            if (federal._legal_name(item["name"] or "") != key or not UEI.fullmatch(uei or "")
                    or not federal.PROFILE.fullmatch(profile or "") or not profile.endswith("-C")):
                continue
            if possible.setdefault(uei, (key, profile)) != (key, profile):
                raise ValueError("Competing subsidiary registrations")
    return _confirmed(sec, names, get, possible, office=office)


def _confirmed(sec, names, get, possible, *, office=None):
    if len(possible) > 12:
        raise ValueError("Subsidiary scope requires review")
    parent = federal._legal_name(sec["name"])
    accepted = []
    parent_ueis = set()
    for uei, (name, profile) in possible.items():
        doc = get(f"recipient/{profile}/")
        if (doc["recipient_id"] != profile or doc["uei"] != uei or federal._legal_name(doc["name"]) != name
                or not UEI.fullmatch(doc.get("parent_uei") or "") or doc["parent_uei"] == uei
                or federal._legal_name(doc.get("parent_name") or "") != parent):
            continue
        # A past, self-reported or competing parent alone cannot authorize an assignment.
        if not federal.sole_parent(doc, doc["parent_uei"], parent):
            continue
        if office and not federal.same_office(office, doc):
            continue
        parent_ueis.add(doc["parent_uei"])
        accepted.append(Recipient(names[name], uei, profile))
    if len(parent_ueis) > 1:
        raise ValueError("Ambiguous parent identity")
    if not parent_ueis:
        return None
    return accepted, parent_ueis.pop()


def discover(sec, fetch, work, today, get, load_page, *, reviewed=None):
    reports = list(_reports(sec, fetch, work, today))
    if not reports or (date.fromisoformat(today) - date.fromisoformat(reports[0][0]["period"])).days > 480:
        return None
    latest, names = reports[0]
    names.pop(federal._legal_name(sec["name"]), None)
    registered = reviewed is not None
    if reviewed:
        # The registry is a starting point only. Revalidate *every* entity.
        federal.roots(sec, get)
        entities = reviewed.recipients
        if any(federal._legal_name(r.name) not in names for r in entities):
            return None
        parent, = {r.parent_uei for r in entities}
    else:
        match = _match(sec, names, get, today)
        if not match and len(reports) == 2:
            match = _registered(sec, names, reports[1][1], get)
            registered = bool(match)
        if not match:
            return None
        entities, parent = match
    group = Group(sec["name"], latest["path"], tuple(entities))
    events, excluded = federal.awards(group.roots, today, get, load_page=load_page, group=group, direct=True)
    since = {r.uei: min(doc["period"] for doc, values in reports if federal._legal_name(r.name) in values)
             for r in entities}
    eligible = [e for e in events if e["date"] >= since[e["uei"]]]
    if not eligible and (events or excluded or not registered):
        return None
    evidence = {"reports": [r for r, _ in reports], "parent": parent,
                "entities": [{"name": r.name, "uei": r.uei, "profile": r.profile, "since": since[r.uei]}
                             for r in entities]}
    return {"as_of": today, "through": today, "roots": group.roots, "events": eligible, "exhibit": evidence,
            "excluded_recipients": excluded + len(events) - len(eligible)}


def validate(source, number):
    evidence = source["exhibit"]
    if (set(evidence) != {"reports", "parent", "entities"} or not UEI.fullmatch(evidence["parent"])
            or "ledger" in source or not 1 <= len(evidence["reports"]) <= 2):
        raise ValueError("Invalid Exhibit 21 provenance")
    periods = set()
    for r in evidence["reports"]:
        if (set(r) != ({"period", "filed", "path", "form"} if r.get("form") == "20-F" else {"period", "filed", "path"})
                or not day(r["period"]) <= day(r["filed"]) <= source["through"]
                or not re.fullmatch(str(int(number)) + r"/[0-9]{18}/[^/]+", r["path"])
                or not FILE.fullmatch(r["path"].split("/")[-1]) or ".." in r["path"]):
            raise ValueError("Invalid Exhibit 21 source")
        periods.add(r["period"])
    identities = {}
    for item in evidence["entities"]:
        if (set(item) != {"name", "uei", "profile", "since"} or not LEGAL.fullmatch(text(item["name"]))
                or not federal.PROFILE.fullmatch(item["profile"]) or item["since"] not in periods
                or item["uei"] in identities or item["uei"] == evidence["parent"]):
            raise ValueError("Invalid Exhibit 21 recipient")
        identities[item["uei"]] = item
    if sorted(identities) != source["roots"]:
        raise ValueError("Incomplete Exhibit 21 scope")
    for event in source["events"]:
        entity = identities[event["uei"]]
        if (event["date"] < entity["since"]
                or federal._legal_name(event["recipient"]) != federal._legal_name(entity["name"])):
            raise ValueError("Award outside Exhibit 21 scope")
