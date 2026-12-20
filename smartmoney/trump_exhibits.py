"""Conservative Exhibit 21 fallback for public companies without a verified UEI."""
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

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_data(self, data):
        if self.cell is not None and not self.hidden:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False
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


def _names(raw):
    names = {}
    for row in _rows(raw):
        if len(row) < 2 or not LEGAL.fullmatch(row[0]):
            continue
        key = federal._legal_name(row[0])
        if len(key) >= 2 and key[-1] in {"INC", "CORP", "LLC", "LP", "LTD", "PLC", "CO"}:
            names[key] = row[0]
    return names


def _filing(number, accession, fetch, work):
    if not ACCESSION.fullmatch(accession):
        raise ValueError("Invalid 10-K accession")
    base = f"{int(number)}/{accession.replace('-', '')}/"
    path = Path(work) / f"ex21-{number}-{accession}.json"
    try:
        stored = read_cache(path)
    except FileNotFoundError:
        index = fetch(ARCHIVE + base + accession + "-index.htm", limit=2_000_000)
        files = {row[-3] for row in _rows(index)
                 if len(row) >= 4 and re.fullmatch(r"EX-21(?:\.\d+)?", row[-2], re.I)
                 and FILE.fullmatch(row[-3]) and ".." not in row[-3]}
        if len(files) != 1:
            return None
        filename, = files
        names = _names(fetch(ARCHIVE + base + filename, limit=4_000_000))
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
        if form not in ("10-K", "10-K/A"):
            continue
        report = day(recent["reportDate"][i])
        filed = day(recent["filingDate"][i])
        if report <= filed <= today:
            reports[report] = max(reports.get(report, ("", "")), (filed, recent["accessionNumber"][i]))
    for report in sorted(reports, reverse=True)[:2]:
        if (date.fromisoformat(today) - date.fromisoformat(report)).days > 850:
            break
        filed, accession = reports[report]
        document = _filing(number, accession, fetch, work)
        if not document:
            break
        yield {"period": report, "filed": filed, "path": document[0]}, document[1]


def _match(sec, names, get, today):
    # Discovery is bounded. Search hits never supply the amounts.
    possible = {}
    first = sec["name"].split()[0].upper()
    ordered = sorted(names, key=lambda key: (not names[key].upper().startswith(first), names[key]))
    terms = []
    for key in ordered[:60]:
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
        for hit in reply["results"]:
            name = federal._legal_name(hit["Recipient Name"])
            uei, profile = hit["Recipient UEI"], hit["recipient_id"]
            if name in names and UEI.fullmatch(uei or "") and federal.PROFILE.fullmatch(profile or ""):
                if possible.setdefault(uei, (name, profile)) != (name, profile):
                    raise ValueError("Conflicting subsidiary identity")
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
        parents = {(r.get("parent_uei"), federal._legal_name(r.get("parent_name") or "")) for r in doc["parents"]}
        if parents != {(doc["parent_uei"], parent)}:
            continue
        parent_ueis.add(doc["parent_uei"])
        accepted.append(Recipient(names[name], uei, profile))
    if len(parent_ueis) != 1:
        return None
    return accepted, parent_ueis.pop()


def discover(sec, fetch, work, today, get, load_page):
    reports = list(_reports(sec, fetch, work, today))
    if not reports or (date.fromisoformat(today) - date.fromisoformat(reports[0][0]["period"])).days > 480:
        return None
    latest, names = reports[0]
    match = _match(sec, names, get, today)
    if not match:
        return None
    entities, parent = match
    group = Group(sec["name"], latest["path"], tuple(entities))
    events, excluded = federal.awards(group.roots, today, get, load_page=load_page, group=group, direct=True)
    since = {r.uei: min(doc["period"] for doc, values in reports if federal._legal_name(r.name) in values)
             for r in entities}
    eligible = [e for e in events if e["date"] >= since[e["uei"]]]
    if not eligible:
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
        if (set(r) != {"period", "filed", "path"} or not day(r["period"]) <= day(r["filed"]) <= source["through"]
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
