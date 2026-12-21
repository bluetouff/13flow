"""Dated SEC subsidiary disclosures and independent federal recipient checks."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

from . import trump_contracts as federal
from .confluence_checkpoint import atomic_json
from .confluence_cache import read_cache, snapshot_stamp
from .trump_evidence import SINCE, UEI, cik, day, text
from .trump_recipients import Group, Recipient
from .watch_metrics import ACCESSION

ARCHIVE = "https://www.sec.gov/Archives/edgar/data/"
FILE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,119}\.html?", re.I)
LEGAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ',.&()/-]{3,139}", re.ASCII)
SEARCH_TERMS = 4
SEARCH_REQUESTS = 40


class _Tables(HTMLParser):
    """Read table cells. No links, scripts, CSS or markup are reused."""
    def __init__(self, *, parallel=False):
        super().__init__(convert_charrefs=True)
        self.parallel = parallel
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
            self.cell = [[]]
        elif tag == "p" and self.parallel and self.cell is not None:
            self.cell.append([])
        elif tag == "br" and self.cell is not None:
            self.cell[-1].append(" ")

    def handle_data(self, data):
        if self.cell is not None and not self.hidden:
            self.cell[-1].append(data)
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
            lines = [" ".join("".join(part).replace("\u200b", "").split()) for part in self.cell]
            while lines and not lines[-1]:
                lines.pop()
            if lines and not lines[0]:
                lines = lines[1:]
            if lines:
                self.row.append(lines)
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                # Some Exhibit 21 tables stack multiple entities and their
                # jurisdictions in parallel paragraphs. Never guess alignment.
                width = len(self.row[0])
                if all(len(column) == width and all(column) for column in self.row):
                    self.rows.extend(map(list, zip(*self.row)))
            self.row = self.cell = None


def _rows(raw):
    parser = _Tables()
    parser.feed(raw.decode("utf-8-sig"))
    parser.close()
    return parser.rows


def _names(raw, *, embedded=False):
    parser = _Tables(parallel=not embedded)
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
    elif not rows and not parser.starts:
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
        # A former name or trade name is not a second legal entity or an
        # alias for matching awards. Search only the current legal name.
        name = re.sub(r" \(f/k/a [^()]{1,140}\)$|, dba [A-Za-z0-9 .&'-]{1,80}$", "", name, flags=re.I)
        if (not LEGAL.fullmatch(name) or name.upper().startswith("SUBSIDIARIES OF ")
                or re.search(r"\b(?:f/k/a|d/b/a|dba|formerly known as)\b", name, re.I)):
            continue
        key = federal._legal_name(name)
        if len(key) >= 2 and key[-1] in {"INC", "CORP", "LLC", "LP", "LTD", "PLC", "CO", "BANK"}:
            names[key] = name
    return names


def _filing(number, accession, fetch, work, form):
    if not ACCESSION.fullmatch(accession):
        raise ValueError("Invalid SEC accession")
    base = f"{int(number)}/{accession.replace('-', '')}/"
    path = Path(work) / f"subs-v5-{number}-{accession}.json"
    try:
        stored = read_cache(path)
    except FileNotFoundError:
        index = fetch(ARCHIVE + base + accession + "-index.htm", limit=2_000_000)
        foreign = form.startswith("20-F")
        rows = [(r[-3].removesuffix(" iXBRL"), r[-2]) for r in _rows(index) if len(r) >= 4]
        pattern = r"EX-8(?:\.\d+)?" if foreign else r"EX-21(?:\.\d+)?"
        files = {filename for filename, kind in rows if re.fullmatch(pattern, kind, re.I)}
        if form.startswith("S-1"):
            if not any(kind == form for _, kind in rows) or len(files) > 1:
                raise ValueError("Ambiguous registration index")
            if files and any(not FILE.fullmatch(f) or ".." in f for f in files):
                raise ValueError("Invalid registration exhibit path")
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


def _registration(number, recent, fetch, work, today):
    """Before the first annual report, require a completed US registration."""
    forms = recent.get("form", [])
    filings = {}
    for i, form in enumerate(forms):
        if form not in ("S-1", "S-1/A", "RW", "EFFECT", "424B4"):
            continue
        filed = day(recent["filingDate"][i])
        file_no = recent["fileNumber"][i]
        if filed <= today and re.fullmatch(r"333-[0-9]{5,8}", file_no or ""):
            filings.setdefault(file_no, []).append((filed, recent["accessionNumber"][i], form))
    if len(filings) != 1:
        return
    records, = filings.values()
    initial = [d for d, _, f in records if f == "S-1"]
    effective = [d for d, _, f in records if f == "EFFECT"]
    finals = [(d, a) for d, a, f in records if f == "424B4"]
    if (len(initial) != 1 or len(effective) != 1 or len(finals) != 1
            or any(f == "RW" for _, _, f in records)):
        return
    prospectus, accession = finals[0]
    amendments = sorted((d, a, f) for d, a, f in records if f in ("S-1", "S-1/A"))
    if (len(amendments) > 4 or amendments[0][2] != "S-1" or not ACCESSION.fullmatch(accession)
            or not amendments[-1][0] <= effective[0] <= prospectus
            or (date.fromisoformat(today) - date.fromisoformat(initial[0])).days > 365):
        return
    for filed, candidate, form in reversed(amendments):
        document = _filing(number, candidate, fetch, work, form)
        if document:
            # The exhibit may describe the intended structure at IPO. Do
            # not backdate the affiliation to the registration statement.
            yield {"period": filed, "filed": filed, "path": document[0], "form": form,
                   "prospectus": prospectus, "accession": accession}, document[1]
            return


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
    if not reports:
        yield from _registration(number, recent, fetch, work, today)
        return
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


def _resume(path, signature, names, batches):
    """Only reuse whole searches with the same day, SEC terms and filters."""
    try:
        stamp = snapshot_stamp(path)
    except FileNotFoundError:
        return 0, {}
    if stamp[2] > 32768:
        raise ValueError("Oversized subsidiary checkpoint")
    saved = read_cache(path, stamp=stamp)
    if not isinstance(saved, dict) or set(saved) != {"signature", "completed", "hits"}:
        raise ValueError("Invalid subsidiary checkpoint")
    if saved["signature"] != signature:
        return 0, {}
    count, hits = saved["completed"], saved["hits"]
    if (type(count) is not int or not 1 <= count <= batches
            or not isinstance(hits, dict) or len(hits) > 12):
        raise ValueError("Invalid subsidiary progress")
    possible = {}
    for uei, pair in hits.items():
        if (not UEI.fullmatch(uei) or not isinstance(pair, list) or len(pair) != 2
                or not isinstance(pair[0], list) or not all(isinstance(s, str) for s in pair[0])
                or tuple(pair[0]) not in names or not isinstance(pair[1], str)
                or not federal.PROFILE.fullmatch(pair[1])):
            raise ValueError("Invalid subsidiary candidate")
        possible[uei] = (tuple(pair[0]), pair[1])
    return count, possible


def _match(sec, names, get, today, *, work=None):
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
    batches = [terms[i:i + SEARCH_TERMS] for i in range(0, len(terms), SEARCH_TERMS)]
    start = 0
    if work is not None and batches:
        number = cik(str(sec["cik"]).zfill(10))
        path = Path(work) / f"subs-search-v1-{number}.json"
        scope = [number, today, federal.filters_for("", SINCE, today), batches]
        signature = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
        start, possible = _resume(path, signature, names, len(batches))
    for index in range(start, len(batches)):
        if index - start >= SEARCH_REQUESTS:
            raise ValueError("Subsidiary discovery budget reached")
        filters = federal.filters_for("", SINCE, today)
        filters["recipient_search_text"] = batches[index]
        reply = get("search/spending_by_award/", {"filters": filters, "fields": federal.FIELDS + ["recipient_id"],
                    "limit": 100, "page": 1, "sort": "Award Amount", "order": "desc",
                    "spending_level": "awards", "subawards": False})
        if (reply["spending_level"] != "awards" or type(reply["page_metadata"]["page"]) is not int
                or reply["page_metadata"]["page"] != 1
                or not isinstance(reply["results"], list) or len(reply["results"]) > 100):
            raise ValueError("Invalid subsidiary search")
        meta = reply["page_metadata"]
        if (meta.get("hasNext") is not False or meta.get("hasPrevious", False) is not False
                or meta.get("next") is not None):
            raise ValueError("Incomplete subsidiary search")
        for hit in reply["results"]:
            name = federal._legal_name(hit["Recipient Name"])
            uei, profile = hit["Recipient UEI"], hit["recipient_id"]
            if name in names:
                if not UEI.fullmatch(uei or "") or not federal.PROFILE.fullmatch(profile or ""):
                    raise ValueError("Unverifiable subsidiary hit")
                if possible.setdefault(uei, (name, profile)) != (name, profile):
                    raise ValueError("Conflicting subsidiary identity")
        if len(possible) > 12:
            raise ValueError("Subsidiary scope requires review")
        if work is not None:
            atomic_json(path, {"signature": signature, "completed": index + 1, "hits": possible})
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
        match = _match(sec, names, get, today, work=work)
        if not match and len(reports) == 2:
            match = _registered(sec, names, reports[1][1], get)
            registered = bool(match)
        if not match:
            return None
        entities, parent = match
    group = Group(sec["name"], latest["path"], tuple(entities))
    events, excluded = federal.awards(group.roots, today, get, load_page=load_page, group=group, direct=True)
    since = {r.uei: min(doc.get("prospectus", doc["period"]) for doc, values in reports if federal._legal_name(r.name) in values)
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
        fields = {"period", "filed", "path"}
        if r.get("form") in ("S-1", "S-1/A"):
            fields.update(("form", "prospectus", "accession"))
            if (len(evidence["reports"]) != 1 or r["period"] != r["filed"]
                    or not day(r["filed"]) <= day(r["prospectus"]) <= source["through"]
                    or not ACCESSION.fullmatch(r["accession"]) or not source["events"]):
                raise ValueError("Invalid registration provenance")
        elif r.get("form") == "20-F":
            fields.add("form")
        if (set(r) != fields
                or not day(r["period"]) <= day(r["filed"]) <= source["through"]
                or not re.fullmatch(str(int(number)) + r"/[0-9]{18}/[^/]+", r["path"])
                or not FILE.fullmatch(r["path"].split("/")[-1]) or ".." in r["path"]):
            raise ValueError("Invalid Exhibit 21 source")
        periods.add(r.get("prospectus", r["period"]))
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
