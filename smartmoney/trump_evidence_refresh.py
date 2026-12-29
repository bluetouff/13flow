"""Build the cockpit evidence cache without writing to 13F or Watch data."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import tempfile
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

import requests

from . import trump_contracts, trump_exhibits, trump_ledger, trump_purchases, trump_spending_pause
from .confluence_cache import database_stamp, read_cache, snapshot_stamp
from .confluence_checkpoint import ConfluenceCheckpoint, ConfluencePending, atomic_json
from .edgar import RateLimiter
from .forms4 import Form4Client
from .trump import build_comparison, read_panel
from .trump_evidence import FILE, LIMIT, cik, seal, text, validate, writer_sources
from .trump_identity import REVIEWED, issuer_key as _issuer_key, issuer_names as _issuer_names
from .trump_recipients import GROUPS
from .watch_metrics import ACCESSION, INDEX_SYMBOL

SEC_SUBMISSIONS = "https://data.sec.gov/submissions/"
SEC_WWW = "https://www.sec.gov"
SOURCE_ERRORS = (requests.RequestException, OSError, KeyError, TypeError, ValueError, AttributeError, IndexError,
                 sqlite3.Error,
                 ArithmeticError, RecursionError, ParseError, BadZipFile)


class ProviderPause(ConfluencePending):
    """A provider stopped responding normally. Only static labels reach the journal."""

    def __init__(self, source, status, retry_after=None, *, failure="network", operation=None):
        self.source = source
        self.status = status
        self.retry_after = retry_after
        reasons = {"timeout": "délai dépassé", "network": "erreur réseau", "invalid": "réponse illisible",
                   "size": "réponse trop volumineuse"}
        reason = reasons[failure] if status is None else f"HTTP {status}"
        stage = f" · {operation}" if operation else ""
        super().__init__(f"Pause {source} ({reason}){stage}. Aucune relance automatique.")


class ResponseTooLarge(ValueError):
    """The source exceeded its byte limit before decoding."""


class _QuarterLinks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = {}

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        url = urlsplit(dict(attrs).get("href") or "")
        matched = trump_purchases.ARCHIVE.fullmatch(url.path)
        if matched and (url.scheme, url.netloc) in (("", ""), ("https", "www.sec.gov")) and not url.query and not url.fragment:
            quarter = int(matched[1]), int(matched[2])
            if self.links.setdefault(quarter, url.path) != url.path:
                raise ValueError("Conflicting archive links from the SEC")


def archive_catalog(html, today):
    links = _QuarterLinks()
    links.feed(html)
    current = today.year, (today.month - 1) // 3 + 1
    available = {quarter: path for quarter, path in links.links.items() if (2025, 1) <= quarter < current}
    if not available:
        raise ValueError("SEC quarterly archive index is unavailable")
    last = max(available)
    expected = [(year, q) for year in range(2025, last[0] + 1) for q in range(1, 5) if (year, q) <= last]
    if set(expected) != available.keys():
        raise ValueError("Missing SEC quarterly archive")
    next_quarter = date(last[0] + 1, 1, 1) if last[1] == 4 else date(last[0], last[1] * 3 + 1, 1)
    return [available[q] for q in expected], next_quarter - timedelta(days=1)


def _raw(session, limiter, url, *, limit, payload=None):
    limiter.wait()
    options = {"stream": True, "allow_redirects": False, "timeout": (10, 30)}
    response = session.get(url, **options) if payload is None else session.post(url, json=payload, **options)
    with response:
        response.raise_for_status()
        if response.status_code != 200:
            raise requests.HTTPError("Unexpected source HTTP status", response=response)
        length = response.headers.get("Content-Length", "")
        if length.isdigit() and int(length) > limit:
            raise ResponseTooLarge("Source exceeds refresh byte budget")
        output = bytearray()
        for chunk in response.iter_content(chunk_size=65536):
            output.extend(chunk)
            if len(output) > limit:
                raise ResponseTooLarge("Source exceeds refresh byte budget")
    return bytes(output)


def _quarter_file(work, url, fetch):
    path = work / url.rsplit("/", 1)[-1]
    try:
        if 0 < snapshot_stamp(path)[2] <= 40_000_000:
            return path
    except FileNotFoundError:
        pass
    raw = fetch(SEC_WWW + url, limit=40_000_000)
    with tempfile.NamedTemporaryFile(dir=work, prefix=".sec-", delete=False) as pending:
        tmp = Path(pending.name)
        try:
            pending.write(raw)
            pending.close()
            with ZipFile(tmp) as archive:
                if not {"SUBMISSION.tsv", "REPORTINGOWNER.tsv", "NONDERIV_TRANS.tsv"} <= set(archive.namelist()):
                    raise ValueError("Invalid SEC ownership archive")
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return path


def _read_existing_xml(directory):
    # Share validated Confluence documents on reads. Keep this collector's writes
    # separate so a failed refresh cannot change the active scoring inputs.
    if not directory.is_dir() or directory.is_symlink():
        return None
    return Form4Client(user_agent=os.environ["SEC_UA"], cache_dir=directory)


def candidates(rows, names, sec_index, *, securities=None, periods=()):
    symbol_ids = defaultdict(set)
    for row in sec_index.values():
        token, number, name = row["ticker"], str(row["cik_str"]).zfill(10), row["title"]
        if INDEX_SYMBOL.fullmatch(token):
            symbol_ids[token.replace("/", "-").replace(".", "-")].add((cik(number), text(name)))
    result = {}
    historical = REVIEWED.get(tuple(periods), {})
    for row in rows:
        ticker = row["ticker"]
        if row.get("sector") == "funds":
            continue
        symbol = ticker.replace("/", "-").replace(".", "-")
        eligible = {entry for entry in symbol_ids.get(symbol, ()) if _issuer_key(entry[1]) in names.get(ticker, ())}
        share = historical.get(ticker)
        if share:
            # A position sold in full can be absent at the second quarter end.
            observed = (securities or {}).get(ticker)
            if (observed and observed.issubset({(d, share.cusip) for d in periods})
                    and names.get(ticker) and names[ticker].issubset(share.names)
                    and all(number == share.cik for number, _ in eligible)):
                result[ticker] = share.cik, share.issuer
        elif len(eligible) == 1:
            result[ticker], = eligible
    return result


def _cache_data(path, default):
    try:
        value = read_cache(path, stamp=snapshot_stamp(path))
        return value if isinstance(value, dict) else default
    except (OSError, ValueError, TypeError, RecursionError):
        return default


def _contracts_for(sec, get, today, *, load_page=None):
    roots = trump_contracts.roots(sec, get)
    number = str(sec["cik"]).zfill(10)
    group = GROUPS.get(number)
    if not roots and not group:
        # A vendor without recent awards may only appear in the wider directory.
        # It establishes identity only. Fetch prime contracts by UEI as usual.
        roots = trump_contracts.roots(sec, get, award_type="all")
    if not roots:
        return None
    # A historically related UEI can have the same legal name and a different parent.
    # Keep groups reviewed against a specific parent within their verified identifiers.
    direct = group is not None and any(r.parent_uei for r in group.recipients)
    standalone = not group and number not in trump_contracts.REVIEWED_ROOTS
    names = trump_contracts.issuer_names(sec, today) if standalone else None
    events, excluded = trump_contracts.awards(roots, today, get, load_page=load_page, group=group,
                                             direct=direct or standalone, names=names)
    if excluded and not events:
        return None
    return {"as_of": today, "through": today, "roots": roots, "events": events, "excluded_recipients": excluded}


def _recipient_evidence(doc, issuer, sec, work, today, federal, federal_page):
    group = GROUPS.get(issuer["cik"])
    if trump_contracts._legal_name(doc["name"]) != trump_contracts._legal_name(issuer["name"]):
        return None
    if group and group.verify_subsidiaries:
        return trump_exhibits.discover(doc, sec, work, today, federal, federal_page, reviewed=group)
    contracts = _contracts_for(doc, federal, today, load_page=federal_page)
    if contracts is None and not group and issuer["cik"] not in trump_contracts.REVIEWED_ROOTS:
        return trump_exhibits.discover(doc, sec, work, today, federal, federal_page)
    return contracts


def _checked_candidate(body, ticker, issuer, key, value, today):
    candidate = {**issuer, key: value}
    if key == "contracts":
        candidate.pop("contract_review", None)
    scoped = {**body, "issuers": {ticker: candidate}}
    validate(seal(scoped), body["input_sha256"], body["periods"], today)
    if key == "contracts":
        issuer.pop("contract_review", None)
    issuer[key] = value


def _priority(item, recent=()):
    issuer = item[1]
    if issuer.get("contract_review") == "collection" or issuer["cik"] in recent:
        # A refusal should not put this issuer first again after a restart.
        return 5, recent.index(issuer["cik"]) if issuer["cik"] in recent else -1
    days = {row["date"] for row in (issuer["purchases"] or {}).get("events", ())}
    group = GROUPS.get(issuer["cik"])
    if days and not issuer["contracts"]:
        if issuer.get("contract_review") == "recipient":
            return 1, -len(days)
        return 0, -len(days)
    return (4 if group and group.ledger else 2 if group else 3), 0


def _targets(prior, recent, retry, *, review=False):
    pending = [(t, r) for t, r in prior.items() if not r["contracts"] and (r["purchases"] or {}).get("events")]
    ordered = sorted(pending, key=lambda item: _priority(item, recent))
    if retry:
        # A previous refusal affects ordering, never the proof of affiliation.
        return [t for t, r in ordered if r.get("contract_review") == "collection"][:1]
    if review:
        return [t for t, r in ordered if r.get("contract_review") == "recipient"]
    return [t for t, r in ordered if not r.get("contract_review")]


def refresh(directory, db_path, checkpoint, sec, federal, *, sources, clock):
    from .trump_sectors import reference

    started = time.monotonic()

    def cached(name, build, **kw):
        return build()

    original_db = database_stamp(db_path)
    panel = read_panel(directory, str(db_path), cached)
    if not panel:
        raise ValueError("The current verified 13F comparison is unavailable")
    lookup = reference(directory, panel["periods"][0], cached)
    # Exposure data is for another ranking. It cannot change the raw net gap.
    _, ranked, _ = build_comparison({**panel, "weights": {}}, "others", lookup)
    # Avoid an additional universe-wide calculation or write to the panel.
    rows = [r[3] for r in ranked[:LIMIT]]
    names, securities = _issuer_names(db_path, [r["ticker"] for r in rows], panel["periods"])
    today = clock.date().isoformat()
    source_panel = {"periods": panel["periods"], "input_sha256": panel["input_sha256"]}
    prior = {}
    path = Path(directory) / FILE
    if path.exists():
        # A partial or interrupted refresh must not replace a verified cohort
        # with an empty one after an unrelated filing. Start a new pair only
        # on an explicit full refresh, never in contract-only mode.
        try:
            prior, source_panel = writer_sources(directory, db_path, cached, panel, today, ranked=ranked)
        except ValueError:
            if set(sources) != {"contracts", "purchases"}:
                raise ValueError("Existing evidence cannot be verified for this panel") from None
            saved = read_cache(path, stamp=snapshot_stamp(path))
            old = saved["data"]
            validate(saved, old["input_sha256"], old["periods"], today)
            if old["periods"] == panel["periods"]:
                raise
    body = {**source_panel, "issuers": {}}
    retry = sources == ("deferred",)
    review = sources == ("recipients",)
    targeted = sources == ("priority",) or retry or review
    if targeted:
        if not any(r["purchases"] for r in prior.values()):
            raise ValueError("Verified Form 4 records required for targeted collection")
        sources = ("contracts",)
    work = checkpoint.directory
    recent = []
    if "contracts" in sources:
        legacy = any(r.get("contract_review") == "collection" for r in prior.values())
        pause_state = trump_spending_pause.load(work, legacy_snapshot=Path(directory) / FILE if legacy else None)
        if clock.timestamp() < pause_state["until"]:
            print(trump_spending_pause.notice(pause_state["until"]), flush=True)
            return {"provider_paused": 1}
        recent = pause_state["recent"]
    company_status = work / "recipients.json"
    discovery = _cache_data(company_status, {})
    # Negative lookups from the old matcher must not hide a newly documented subsidiary.
    if discovery.get("date") != today or discovery.get("version") != 5 or not isinstance(discovery.get("matches"), dict):
        discovery = {"date": today, "version": 5, "matches": {}}
    if targeted:
        targets = _targets(prior, recent, retry, review=review)
        if review:
            targets = [t for t in targets if discovery["matches"].get(prior[t]["cik"]) is not False][:1]
        if not targets:
            print("Aucun dossier à traiter dans cette sélection. Aucun appel externe.", flush=True)
            return {"targeted": 0}
        print("Contrats à vérifier pour " + ", ".join(targets), flush=True)
    sec_index = json.loads(sec(SEC_WWW + "/files/company_tickers.json", limit=4_000_000))
    ids = candidates(rows, names, sec_index, securities=securities, periods=panel["periods"])
    if not ids:
        raise ValueError("No issuers matched both the SEC index and the disclosed 13F names")
    if any(ticker not in ids or ids[ticker][0] != issuer["cik"] for ticker, issuer in prior.items()
           if issuer["purchases"] or issuer["contracts"]):
        raise ValueError("SEC issuer scope changed; previous evidence retained")
    history = {}
    cutoff = None
    if "purchases" in sources:
        try:
            html = sec(trump_purchases.INDEX, limit=2_000_000).decode("utf-8")
            links, cutoff = archive_catalog(html, clock.date())
            paths = [_quarter_file(checkpoint.directory, link, sec) for link in links]
            history = trump_purchases.bulk(paths, {c for c, _ in ids.values()}, cutoff.isoformat())
        except SOURCE_ERRORS:
            if sources == ("purchases",):
                raise
            cutoff = None
    records = body["issuers"]
    notes = defaultdict(int)
    if "purchases" in sources and cutoff is None:
        notes["quarterly_archives_unavailable"] = 1
    existing_xml = _read_existing_xml(db_path.parent / "form4-filings") if cutoff else None
    pages = work / "federal"
    if "contracts" in sources:
        if pages.is_symlink():
            raise ValueError("Invalid federal checkpoint directory")
        pages.mkdir(mode=0o750, exist_ok=True)
        # A cursor belongs to one day. Keep only the current day's checkpoints.
        for path in pages.iterdir():
            if (re.fullmatch(r"[0-9-]{10}-[A-Z0-9]{12}-[a-f0-9]{64}\.json", path.name) and
                    not path.name.startswith(today + "-") and path.is_file() and not path.is_symlink()):
                path.unlink()

    def federal_page(root, payload):
        request = hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False).encode()).hexdigest()
        path = pages / f"{today}-{root}-{request}.json"
        stored = _cache_data(path, None)
        if isinstance(stored, dict):
            return stored
        result = federal("search/spending_by_award/", payload)
        fields = (*payload["fields"], "generated_internal_id")
        meta = {key: result["page_metadata"][key] for key in ("page", "hasNext", "last_record_unique_id", "last_record_sort_value")
                if key in result["page_metadata"]}
        cleaned = {"spending_level": result["spending_level"], "page_metadata": meta,
                   "results": [{k: row[k] for k in fields} for row in result["results"]]}
        for row in cleaned["results"]:
            if isinstance(row["Award Amount"], Decimal):
                row["Award Amount"] = format(row["Award Amount"], "f")
        if (cleaned["spending_level"] == "awards" and meta.get("page") == payload["page"]
                and type(meta.get("hasNext")) is bool and len(cleaned["results"]) <= trump_contracts.PAGE_SIZE):
            atomic_json(path, cleaned)
        return cleaned
    for ticker, (number, name) in ids.items():
        issuer = prior.get(ticker)
        if targeted and not issuer:
            continue
        records[ticker] = dict(issuer) if issuer and issuer["cik"] == number else {
            "cik": number, "name": name, "purchases": None, "contracts": None,
        }
        if cutoff and (not records[ticker]["purchases"] or records[ticker]["purchases"]["through"] < cutoff.isoformat()):
            try:
                archived = trump_purchases.summarize(list(history.get(number, {}).values()), today, cutoff.isoformat())
                _checked_candidate(body, ticker, records[ticker], "purchases", archived, today)
            except SOURCE_ERRORS:
                notes["quarterly_purchases_unavailable"] += 1

    @lru_cache(maxsize=LIMIT)
    def submissions(number):
        data = _submissions(f"CIK{number}.json")
        if str(data["cik"]).zfill(10) != number:
            raise ValueError("SEC issuer mismatch")
        return data

    def _submissions(filename):
        return json.loads(sec(SEC_SUBMISSIONS + filename, limit=4_000_000))

    def xml(number, accession, filed, form, document):
        if not ACCESSION.fullmatch(accession):
            raise ValueError("Invalid SEC accession")
        name = Form4Client._ownership_filename(document)
        path = work / f"{number}-{accession}.json"
        entry = _cache_data(path, {})
        cached_xml = entry.get("xml")
        if cached_xml is None and existing_xml:
            try:
                cached_xml = existing_xml._read_filing_cache(existing_xml._filing_cache_path(number, accession))
                if cached_xml:
                    return trump_purchases.xml_document(cached_xml, number, accession, filed, form)
            except SOURCE_ERRORS:
                cached_xml = None
        if cached_xml is None:
            url = f"{SEC_WWW}/Archives/edgar/data/{int(number)}/{accession.replace('-', '')}/{name}"
            cached_xml = sec(url, limit=2_000_000).decode("utf-8-sig")
            value = trump_purchases.xml_document(cached_xml, number, accession, filed, form)
            atomic_json(path, {"xml": cached_xml})
            return value
        return trump_purchases.xml_document(cached_xml, number, accession, filed, form)

    try:
        ordered = sorted(records.items(), key=lambda item: _priority(item, recent))
        for i, (ticker, issuer) in enumerate(ordered, 1):
            checkpoint.check_budget()
            number = issuer["cik"]
            doc = None
            existing = issuer["contracts"]
            if targeted and ticker not in targets:
                continue
            group = GROUPS.get(number)
            scope_changed = group is not None and existing is not None and existing["roots"] != group.roots
            contracts_due = ("contracts" in sources
                             and (retry or group is not None or discovery["matches"].get(number) is not False)
                             and (not existing or existing["as_of"] != today or scope_changed))
            purchases = issuer["purchases"]
            if not existing and "contracts" in sources and not contracts_due:
                issuer["contract_review"] = "recipient"
            purchases_due = cutoff is not None and (
                not purchases or purchases["through"] < today or any(not item["price_verified"] for item in purchases["events"])
            )
            if not (contracts_due or purchases_due):
                continue
            if retry:
                trump_spending_pause.remember(work, pause_state, number)
            try:
                doc = submissions(number)
            except SOURCE_ERRORS:
                if contracts_due and not existing:
                    issuer["contract_review"] = "collection"
                notes["submissions_unavailable"] += 1
            if doc and contracts_due:
                try:
                    if group and group.ledger:
                        trump_contracts.roots(doc, federal)
                        others = {e["id"] for r in records.values() if r["cik"] != number
                                  for e in (r["contracts"] or {}).get("events", ())}
                        contracts = trump_ledger.collect(directory, work, number, today, federal, federal_page, others)
                    else:
                        # Recheck the latest SEC index name, not a prior snapshot's display label.
                        identity = {"name": ids[ticker][1], "cik": number}
                        contracts = _recipient_evidence(doc, identity, sec, work, today, federal, federal_page)
                        if contracts and "exhibit" in contracts:
                            notes["exhibit_matches"] += 1
                    if contracts is not None:
                        if existing and existing.get("exhibit") and not set(existing["roots"]) <= set(contracts["roots"]):
                            raise ValueError("Exhibit scope narrowed, keeping prior evidence")
                        _checked_candidate(body, ticker, issuer, "contracts", contracts, today)
                    else:
                        if not existing:
                            issuer["contract_review"] = "recipient"
                        discovery["matches"][number] = False
                        atomic_json(company_status, discovery)
                except trump_contracts.AwardLimit:
                    if not existing:
                        issuer["contract_review"] = "collection"
                    notes["contracts_over_limit"] += 1
                except SOURCE_ERRORS:
                    if not existing:
                        issuer["contract_review"] = "collection"
                    notes["contracts_unavailable"] += 1
            if purchases_due:
                known = history.get(number, {})
                if doc:
                    try:
                        # The SEC may include filings after its closing cutoff in the next
                        # archive. Reconcile the entire cutoff day by accession.
                        archive_purchases = {a for a, filing in known.items() if filing["events"]}
                        newer = trump_purchases.recent(doc, cutoff.isoformat(), today, known, _submissions, xml,
                                                      verify=archive_purchases)
                        confirmed = {filing["accession"]: filing for filing in newer}
                        value = trump_purchases.summarize(list({**known, **confirmed}.values()), today, today)
                        _checked_candidate(body, ticker, issuer, "purchases", value, today)
                    except SOURCE_ERRORS:
                        notes["recent_purchases_unavailable"] += 1
            if i % 10 == 0:
                print(f"Divergences: {i}/{len(records)} issuer records checked", flush=True)
    except ProviderPause as pause:
        # Operator journal only. Never include request URLs, headers or response bodies.
        print(str(pause), flush=True)
        if contracts_due and not issuer["contracts"] and (pause.source == "USAspending"
                                                          or issuer.get("contract_review") != "recipient"):
            issuer["contract_review"] = "collection"
        if pause.source == "USAspending":
            now = math.ceil(clock.timestamp() + (time.monotonic() - started))
            until = trump_spending_pause.defer(work, pause_state, number, pause.status, pause.retry_after, now)
            print(f"{ticker} différé. " + trump_spending_pause.notice(until), flush=True)
        notes["provider_paused"] += 1
    except ConfluencePending:
        notes["collection_paused"] += 1
    if "contracts" in sources:
        _exclude_conflicts(records, notes)
        if targeted and any(old["contracts"] and records[ticker]["contracts"] != old["contracts"]
                            for ticker, old in prior.items()):
            raise ValueError("Conflicting recipient in targeted collection, previous evidence retained")
        # If all new awards were disputed, the issuer still needs an identity check.
        for ticker, record in records.items():
            source = record["contracts"]
            if (source and not source["events"] and "ledger" not in source and source["excluded_recipients"]
                    and not prior.get(ticker, {}).get("contracts")):
                record["contracts"] = None
                record["contract_review"] = "recipient"
        trump_ledger.check_collisions(directory, records)
    current_panel = read_panel(directory, str(db_path), cached)
    if (original_db != database_stamp(db_path) or not current_panel
            or any(current_panel[k] != panel[k] for k in ("input_sha256", "periods"))):
        raise ValueError("13F inputs changed during collection; previous evidence retained")
    if not targeted and not any(record[key] for record in records.values() for key in sources):
        if notes.get("collection_paused") or notes.get("provider_paused"):
            return dict(notes)
        raise ValueError("No verified records for the requested sources")
    snapshot = seal(body)
    validate(snapshot, body["input_sha256"], body["periods"], today)
    if len(json.dumps(snapshot, allow_nan=False).encode()) > 32_000_000:
        raise ValueError("Evidence cache exceeds publication budget")
    atomic_json(Path(directory) / FILE, snapshot)
    if "contracts" in sources:
        trump_ledger.prune(directory, prior, records)
    buyers = [r for r in records.values() if (r["purchases"] or {}).get("events")]
    return {"ranked": len(rows), "identified": len(records), "buyers": len(buyers),
            "buyers_with_contract_data": sum(bool(r["contracts"]) for r in buyers),
            **{key: sum(bool(r[key]) for r in records.values()) for key in sources},
            **notes}


def _exclude_conflicts(records, notes):
    # A UEI can appear as a root in one group and as a historical child
    # elsewhere. Different award IDs do not resolve that ambiguity.
    def identities(source):
        yield from source["roots"]
        if "exhibit" in source:
            yield source["exhibit"]["parent"]

    by_uei = defaultdict(set)
    company_by_award = {}
    disputed_awards = set()
    for issuer in records.values():
        if source := issuer["contracts"]:
            for uei in identities(source):
                by_uei[uei].add(issuer["cik"])
            for event in source["events"]:
                by_uei[event["uei"]].add(issuer["cik"])
                if company_by_award.setdefault(event["id"], issuer["cik"]) != issuer["cik"]:
                    disputed_awards.add(event["id"])
    conflicts = {uei for uei, companies in by_uei.items() if len(companies) > 1}
    if conflicts:
        for issuer in records.values():
            if issuer["contracts"] and conflicts.intersection(identities(issuer["contracts"])):
                issuer["contracts"] = None
                issuer["contract_review"] = "recipient"
                notes["recipient_identity_conflicts"] += 1
    if disputed_awards or conflicts:
        for issuer in records.values():
            if issuer["contracts"]:
                source = issuer["contracts"]
                events = [event for event in source["events"]
                          if event["id"] not in disputed_awards and event["uei"] not in conflicts]
                removed = len(source["events"]) - len(events)
                issuer["contracts"] = {**source, "events": events,
                                       "excluded_recipients": source["excluded_recipients"] + removed}
        notes["disputed_awards"] = len(disputed_awards)


def _refresh_capital(directory, work, federal, clock):
    from . import trump_capital as capital

    state = trump_spending_pause.load(work)
    if clock.timestamp() < state["until"]:
        print(trump_spending_pause.notice(state["until"]), flush=True)
        return {"provider_paused": 1}
    today = clock.date().isoformat()
    old = capital.read_snapshot(directory)
    capital.summarize(old, today)
    body = {"through": today, "awards": {}}
    try:
        for name, (uei, _) in capital.RECIPIENTS.items():
            rows, _ = trump_contracts.awards([uei], today, federal, direct=True, start=capital.START)
            if not {r["id"] for r in old["awards"][name]} <= {r["id"] for r in rows}:
                raise ValueError("Missing previously verified prime award")
            body["awards"][name] = rows
    except ProviderPause as error:
        until = trump_spending_pause.defer(work, state, None, error.status, error.retry_after, math.ceil(time.time()))
        print(trump_spending_pause.notice(until), flush=True)
        return {"provider_paused": 1}
    report = capital.summarize(body, today)
    snapshot = seal(body)
    if len(json.dumps(snapshot, allow_nan=False)) > capital.MAX_BYTES:
        raise ValueError("Oversized capital snapshot")
    atomic_json(Path(directory) / capital.FILE, snapshot)
    return {"capital_awards": report["count"], "through": today}


def collect(directory, db_path, ua, rate, sources, expected_sha=None, *, history_options=None):
    checkpoint = ConfluenceCheckpoint(db_path.parent / "trump-evidence", budget_seconds=900)
    with checkpoint.locked(skip_busy=True) as acquired, requests.Session() as edgar, requests.Session() as spending:
        if not acquired:
            raise SystemExit("Collecte SEC en cours. Relancer le rafraîchissement après sa fin.")
        if expected_sha and os.environ.get("SMARTMONEY_GIT_SHA") != expected_sha:
            raise SystemExit("Version du collecteur différente de la version demandée.")
        return _collect_locked(directory, db_path, checkpoint, edgar, spending, ua, rate, sources,
                               history_options=history_options)


def _collect_locked(directory, db_path, checkpoint, edgar, spending, ua, rate, sources, *, history_options=None):
    edgar.headers["User-Agent"] = ua
    spending.headers["User-Agent"] = "13FLOW (https://13flow.eu)"
    sec_rate, federal_rate = RateLimiter(min(rate, 1.0)), RateLimiter(1.0)
    discovery_rate = RateLimiter(0.25)

    def sec(url, *, limit):
        checkpoint.check_budget()
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc not in ("data.sec.gov", "www.sec.gov"):
            raise ValueError("Unapproved SEC origin")
        try:
            return _raw(edgar, sec_rate, url, limit=limit)
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code in {403, 429, 503}:
                raise ProviderPause("SEC", error.response.status_code) from None
            raise

    def federal(path, payload=None):
        checkpoint.check_budget()
        discovery = path == "search/spending_by_award/" and "recipient_id" in (payload or {}).get("fields", ())
        if discovery:
            terms = payload["filters"]["recipient_search_text"]
            if not 1 <= len(terms) <= trump_exhibits.SEARCH_TERMS:
                raise ValueError("Invalid subsidiary search size")
            operation = f"recherche de filiales ({len(terms)} termes)"
            discovery_rate.wait()
            checkpoint.check_budget()
        elif path.startswith("recipient/"):
            operation = "identification du bénéficiaire"
        elif path.startswith("search/spending_by_award"):
            operation = "vérification des contrats"
        else:
            operation = "historique des engagements"
        try:
            raw = _raw(spending, federal_rate, trump_contracts.API + path, limit=4_000_000, payload=payload)
            reply = json.loads(raw, parse_float=Decimal)
            if (not isinstance(reply, list if path.startswith("recipient/children/") else dict)
                    or (path in ("recipient/", "search/spending_by_award/", "transactions/",
                                 "search/spending_by_transaction/") and
                        (not isinstance(reply.get("results"), list) or not isinstance(reply.get("page_metadata"), dict)))):
                raise ProviderPause("USAspending", None, failure="invalid", operation=operation)
            return reply
        except requests.HTTPError as error:
            response = error.response
            if response is not None:
                status = response.status_code
                retry_after = response.headers.get("Retry-After")
                if status < 400 or status in {401, 403, 407, 408, 429, 451} or status >= 500 or retry_after is not None:
                    raise ProviderPause("USAspending", status, retry_after, operation=operation) from None
            raise
        except requests.Timeout:
            raise ProviderPause("USAspending", None, failure="timeout", operation=operation) from None
        except requests.ConnectionError as error:
            # Requests wraps a streaming read timeout in ConnectionError.
            cause = error.args[0] if error.args else None
            timeout = isinstance(cause, TimeoutError) or type(cause).__name__ == "ReadTimeoutError"
            raise ProviderPause("USAspending", None, failure="timeout" if timeout else "network",
                                operation=operation) from None
        except ResponseTooLarge:
            raise ProviderPause("USAspending", None, failure="size", operation=operation) from None
        except (requests.exceptions.ContentDecodingError, json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            raise ProviderPause("USAspending", None, failure="invalid", operation=operation) from None
        except requests.RequestException:
            raise ProviderPause("USAspending", None, failure="network", operation=operation) from None

    clock = datetime.now(timezone.utc)
    if sources == ("capital",):
        return _refresh_capital(directory, checkpoint.directory, federal, clock)
    if sources == ("history",):
        from .trump_obligations_refresh import refresh as reconstruct
        return reconstruct(directory, db_path, checkpoint, federal, clock, ProviderPause, **(history_options or {}))
    if sources in (("context",), ("context-sec",)):
        from .trump_context_refresh import refresh as refresh_context
        return refresh_context(directory, db_path, checkpoint, sec, clock.date().isoformat(),
                               sec_only=sources == ("context-sec",))
    return refresh(directory, db_path, checkpoint, sec, federal, sources=sources, clock=clock)


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=("all", "contracts", "priority", "deferred", "recipients",
                                             "purchases", "context", "context-sec", "history", "capital"), default="all")
    parser.add_argument("--slices", type=int, choices=(1, 2, 3, 12), default=1)
    parser.add_argument("--expected-sha")
    parser.add_argument("--min-reused-histories", type=int, default=0,
                        help="refuse une reprise sans ce nombre d’historiques déjà vérifiés")
    args = parser.parse_args()
    if args.slices > 3 and args.source not in ("contracts", "history"):
        parser.error("Extended collection is reserved for contracts.")
    if args.source in ("deferred", "recipients", "capital") and args.slices != 1:
        parser.error("Deferred, recipient and capital checks require a single manual work slice.")
    if args.expected_sha is not None and not re.fullmatch("[0-9a-f]{40}", args.expected_sha):
        parser.error("Expected a complete commit SHA")
    if args.min_reused_histories < 0 or (args.min_reused_histories and args.source != "history"):
        parser.error("Minimum reused histories requires history mode and a nonnegative count.")
    directory = Path(os.environ["SMARTMONEY_CACHE_DIR"])
    db_path = Path(os.environ["SMARTMONEY_DB"]).resolve()
    ua = os.environ["SEC_UA"]
    rate = float(os.getenv("SMARTMONEY_EDGAR_RATE_PER_SEC", "1"))
    if (not ua.isprintable() or ua.count("@") != 1
            or not re.search(r"(?:^|[ <(])[^@\s<>()]+@(?:[a-z0-9-]+\.)+[a-z]{2,}(?=$|[ >)])", ua, re.ASCII | re.I)
            or re.search(r"[@.]example\.(com|org|net)\b", ua, re.I) or not math.isfinite(rate) or rate <= 0):
        raise SystemExit("A configured SEC contact and positive request rate are required")
    sources = ("contracts", "purchases") if args.source == "all" else (args.source,)
    options = ({"history_options": {"excluded": set(), "min_reused": args.min_reused_histories}}
               if args.source == "history" else {})
    for attempt in range(args.slices):
        try:
            report = collect(directory, db_path, ua, rate, sources, args.expected_sha, **options)
        except ProviderPause as pause:
            raise SystemExit(str(pause)) from None
        except ConfluencePending:
            raise SystemExit("Collection paused; verified quarterly archives retained for retry") from None
        except SOURCE_ERRORS as error:
            raise SystemExit(f"Evidence refresh failed ({type(error).__name__}); previous snapshot retained") from None
        print(json.dumps(report, sort_keys=True), flush=True)
        if report.get("history_error"):
            raise SystemExit("Historique incomplet. Engagements vérifiés conservés, sans relance automatique.")
        if report.get("context_paused") or report.get("reference_error"):
            raise SystemExit("Vérification des revenus interrompue. Références validées conservées, sans relance automatique.")
        if report.get("provider_paused"):
            if args.source == "history":
                raise SystemExit("Vérification des engagements en pause. Relevés vérifiés conservés, sans relance automatique.")
            raise SystemExit("Pause demandée par la source. Relevés vérifiés conservés, sans relance automatique.")
        if not report.get("collection_paused"):
            return
        if attempt + 1 == args.slices:
            raise SystemExit("Collecte incomplète. Relancer le rafraîchissement pour reprendre sur le cache.")
        # Release the shared SEC lock between work slices. Scheduled jobs take priority.
        time.sleep(15)


if __name__ == "__main__":
    main()
