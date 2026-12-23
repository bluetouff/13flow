"""Read-only companion to the Trump cockpit's existing 13F ranking."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from bisect import bisect_left
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path

from .confluence_cache import current_inputs, database_stamp, read_cache, snapshot_stamp
from .trump import PAGE_SIZE
from .trump_anomaly import sequence
from .trump_identity import REVIEWED, confirmed
from .watch_metrics import ACCESSION, INDEX_SYMBOL

FILE = "trump-evidence-v1.json"
SINCE = "2025-01-20"
LIMIT = 100
CIK = re.compile(r"[0-9]{10}")
UEI = re.compile(r"[A-Z0-9]{12}")
AWARD = re.compile(r"CONT_AWD_[A-Z0-9_-]{1,180}")
SOURCES = ("contracts", "purchases")
TIMELINES = ("all", *SOURCES)
SORTS = ("rank", "ticker", "gap", "anomaly", "cross", *SOURCES)
NEARBY_DAYS = 7
TIMELINE_SIZE = 24
MAX_EVENTS = 100_000
FRESHNESS_DAYS = 7


def day(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError("Invalid source date")
    return value


def decimal(value, *, signed=False):
    pattern = r"-?[0-9]{1,20}(?:\.[0-9]{1,16})?" if signed else r"[0-9]{1,20}(?:\.[0-9]{1,16})?"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("Invalid source number")
    return Decimal(value)


def text(value, *, optional=False):
    if not isinstance(value, str) or len(value) > 250 or (not value and not optional) or (value and not value.isprintable()):
        raise ValueError("Invalid source label")
    return value


def cik(value):
    if not CIK.fullmatch(value) or not int(value):
        raise ValueError("Invalid SEC identifier")
    return value


def seal(body):
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return {"data": body, "sha256": digest}


def _validate_contract(event, roots):
    if (set(event) != {"id", "number", "date", "amount_usd", "agency", "recipient", "uei"}
            or not AWARD.fullmatch(event["id"]) or not UEI.fullmatch(event["uei"]) or not roots):
        raise ValueError("Invalid federal award")
    amount = decimal(event["amount_usd"], signed=True)
    if amount != amount.quantize(Decimal("0.01")):
        raise ValueError("Invalid obligation precision")
    for key in ("number", "agency", "recipient"):
        text(event[key], optional=key == "agency")
    return event["id"]


def _validate_purchase(event, through):
    if (set(event) != {"accession", "line", "date", "filed", "owner", "owner_cik", "title", "security",
                       "shares", "unit_price_usd", "ownership", "price_verified"}
            or not ACCESSION.fullmatch(event["accession"]) or type(event["line"]) is not int
            or event["line"] < 0 or not event["date"] <= day(event["filed"]) <= through
            or event["ownership"] not in ("D", "I") or type(event["price_verified"]) is not bool):
        raise ValueError("Invalid Form 4 purchase")
    cik(event["owner_cik"])
    for key in ("owner", "title", "security"):
        text(event[key], optional=key == "title")
    if decimal(event["shares"]) <= 0:
        raise ValueError("Invalid purchase quantity")
    if event["unit_price_usd"] is not None and (not event["price_verified"] or decimal(event["unit_price_usd"]) <= 0):
        raise ValueError("Invalid purchase price")
    return event["accession"], event["line"]


def _validate_review(doc, through):
    if (set(doc) != {"accession", "filed", "dates"} or not ACCESSION.fullmatch(doc["accession"])
            or not SINCE <= day(doc["filed"]) <= through or not isinstance(doc["dates"], list)
            or not all(SINCE <= day(d) <= doc["filed"] for d in doc["dates"])):
        raise ValueError("Invalid Form 4 review item")
    return doc["accession"]


def validate(snapshot, input_digest, periods, today):
    body = snapshot["data"]
    if (set(body) != {"input_sha256", "periods", "issuers"} or snapshot != seal(body)
            or body["input_sha256"] != input_digest or not re.fullmatch(r"[0-9a-f]{64}", input_digest)
            or body["periods"] != periods or not isinstance(body["issuers"], dict)
            or len(body["issuers"]) > LIMIT):
        raise ValueError("Invalid divergence snapshot")
    award_issuers = {}
    for ticker, issuer in body["issuers"].items():
        if (not INDEX_SYMBOL.fullmatch(ticker) or not isinstance(issuer, dict)
                or set(issuer) - {"contract_review"} != {"cik", "name", *SOURCES}
                or ("contract_review" in issuer and (issuer["contracts"] is not None
                    or issuer["contract_review"] not in ("recipient", "collection")))):
            raise ValueError("Invalid divergence issuer")
        cik(issuer["cik"])
        text(issuer["name"])
        for key in SOURCES:
            source = issuer[key]
            if source is None:
                continue
            fields = {"roots", "excluded_recipients"} if key == "contracts" else {"review"}
            if key == "contracts" and isinstance(source, dict):
                if "ledger" in source:
                    from . import trump_ledger
                    fields.add("ledger")
                    trump_ledger.validate(source, issuer["cik"])
                if "exhibit" in source:
                    from . import trump_exhibits
                    fields.add("exhibit")
                    trump_exhibits.validate(source, issuer["cik"])
            if (not isinstance(source, dict) or set(source) != {"as_of", "through", "events", *fields}
                    or not SINCE <= day(source["through"]) <= day(source["as_of"]) <= today
                    or not isinstance(source["events"], list) or len(source["events"]) > MAX_EVENTS):
                raise ValueError("Invalid source coverage")
            roots = source.get("roots", [])
            if key == "contracts":
                if (type(source["excluded_recipients"]) is not int or source["excluded_recipients"] < 0
                        or not isinstance(roots, list) or not 1 <= len(roots) <= 12
                        or roots != sorted(set(roots)) or not all(UEI.fullmatch(r) for r in roots)):
                    raise ValueError("Invalid award recipients")
            else:
                review = source["review"]
                if (not isinstance(review, list) or len(review) > 3_000 or
                        len({_validate_review(doc, source["through"]) for doc in review}) != len(review)):
                    raise ValueError("Invalid Form 4 review list")
            seen = set()
            for event in source["events"]:
                if not SINCE <= day(event["date"]) <= source["through"]:
                    raise ValueError("Event outside coverage")
                identifier = (_validate_contract(event, roots) if key == "contracts"
                              else _validate_purchase(event, source["through"]))
                if key == "contracts" and award_issuers.setdefault(identifier, issuer["cik"]) != issuer["cik"]:
                    raise ValueError("Award attributed to multiple issuers")
                if identifier in seen:
                    raise ValueError("Duplicate source event")
                seen.add(identifier)
    return body["issuers"]


def read_snapshot(directory, cached, input_digest, periods, today):
    return _read_view(directory, cached, input_digest, periods, today, writer=True)[0]


def _purchase_amount(row):
    price = row["unit_price_usd"]
    return decimal(row["shares"]) * decimal(price) if price is not None else None


def format_amount(value, fr, compact=False, *, rounded=False):
    number = Decimal(value)
    suffix = ""
    with localcontext() as context:
        context.prec = 100
        if rounded and abs(number) >= 1:
            number = number.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if compact:
            for exponent, label in ((9, "Md" if fr else "B"), (6, "M"), (3, "k" if fr else "K")):
                if abs(number) >= 10 ** exponent:
                    number = number.scaleb(-exponent).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
                    suffix = label
                    break
    grouped = format(abs(number), ",f")
    whole, dot, fraction = grouped.partition(".")
    fraction = fraction.rstrip("0")
    if fr:
        whole = whole.replace(",", "\u202f")
    number_text = whole + (("," if fr else ".") + fraction if dot and fraction else "")
    sign = "−" if number < 0 else ""
    french_suffix = f"{suffix}\u202f" if suffix else ""
    return f"{sign}{number_text}\u202f{french_suffix}$ US" if fr else f"{sign}${number_text}{suffix}"


def _summary(source, key, today):
    if source is None:
        return {"status": "unavailable", "amount_usd": None}
    rows = source["events"]
    with localcontext() as context:
        context.prec = 100
        amounts = (decimal(r["amount_usd"], signed=True) if key == "contracts" else _purchase_amount(r) for r in rows)
        total, priced = Decimal(0), 0
        for value in amounts:
            if value is not None:
                total += value
                priced += 1
        amount = format(total, "f") if priced else None
    stale = (date.fromisoformat(today) - date.fromisoformat(source["through"])).days > FRESHNESS_DAYS
    result = {"status": "checked", "stale": stale, "as_of": source["as_of"], "through": source["through"],
              "count": len(rows), "amount_usd": amount, "latest": max((r["date"] for r in rows), default=None)}
    if key == "purchases":
        return {**result, "officers": len({r["owner_cik"] for r in rows}), "unpriced": len(rows) - priced,
                "unverified_prices": sum(not r["price_verified"] for r in rows), "pending_review": len(source["review"])}
    if "ledger" in source:
        ledger = source["ledger"]
        with localcontext() as context:
            context.prec = 100
            total = sum(Decimal(value) for value in ledger["monthly"].values())
        result.update(count=sum(ledger["days"].values()), latest=max(ledger["days"]), amount_usd=format(total, "f"))
    if "exhibit" in source:
        result["exhibit"] = source["exhibit"]
    return {**result, "recipient_ueis": source["roots"], "excluded_recipients": source["excluded_recipients"]}


def _read_view(directory, cached, input_digest, periods, today, *, writer=False, market_path=None,
               ranked=None, history_only=False):
    # Keep a versioned pair so the web workers never re-sum every issuer on pagination.
    path = Path(directory) / FILE

    def build(stamp):
        snapshot = read_cache(path, stamp=stamp)
        origin = snapshot["data"]["input_sha256"]
        # Keep the original key for the linked Form 4, award and reference files.
        # A different 13F digest requires a new identity check for every issuer.
        issuers = validate(snapshot, origin if market_path else input_digest, periods, today)
        if origin != input_digest:
            if not market_path or current_inputs(market_path) != (periods[0], input_digest):
                raise ValueError("Current panel no longer matches the 13F database")
            if ranked is None:
                raise ValueError("Current ranking required")
            matched = confirmed(issuers, ranked[:LIMIT], periods, market_path,
                                retain_empty=writer and not history_only)
            # A history-only run neither uses nor rewrites issuers with no
            # federal source. Their absence cannot invalidate other awards.
            if writer and any(not history_only or issuers[t]["contracts"] is not None
                              for t in issuers.keys() - matched.keys()):
                raise ValueError("Issuer scope changed; keep the entire previous snapshot")
            issuers = matched
            if database_stamp(Path(market_path)) != market_stamp or snapshot_stamp(path) != stamp:
                raise ValueError("13F inputs changed during identity checks")
        summaries = {ticker: {key: _summary(record[key], key, today) for key in SOURCES}
                     for ticker, record in issuers.items()}
        for ticker, record in issuers.items():
            if "contract_review" in record:
                summaries[ticker]["contracts"]["review"] = record["contract_review"]
        return issuers, summaries, origin

    try:
        stamp = snapshot_stamp(path)
        market_stamp = database_stamp(Path(market_path)) if market_path else None
        scope = tuple((t, r.get("sector"), r.get("issuer_cik"))
                      for _, t, _, r in ranked[:LIMIT]) if ranked is not None else None
        key = stamp, input_digest, tuple(periods), today, market_stamp, scope, writer, history_only
        issuers, summaries, origin = cached("trump_evidence_view", lambda: build(stamp),
                                            version=key, immutable_snapshot=True)
        for ticker, issuer in issuers.items():
            ledger = (issuer["contracts"] or {}).get("ledger")
            if ledger:
                from . import trump_ledger
                try:
                    trump_ledger.open_read(directory, ledger).close()
                except (OSError, sqlite3.Error, ValueError):
                    if writer:
                        raise ValueError("Unverified award ledger") from None
                    # Keep unrelated evidence and Form 4 available. Never mutate the shared cache.
                    issuers = {**issuers, ticker: {**issuer, "contracts": None}}
                    summaries = {**summaries, ticker: {**summaries[ticker], "contracts": _summary(None, "contracts", today)}}
        return issuers, summaries, stamp, {"input_sha256": origin, "periods": periods}
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError, ArithmeticError, RecursionError):
        return {}, {}, None, {"input_sha256": input_digest, "periods": periods}


def writer_sources(directory, market_path, cached, panel, today, *, ranked=None, history_only=False):
    """Keep the source keys and require every issuer affected by a write."""
    if ranked is None:
        from .trump import build_comparison
        from .trump_sectors import reference

        lookup = reference(directory, panel["periods"][0], cached)
        _, ranked, _ = build_comparison({**panel, "weights": {}}, "others", lookup)
    issuers, _, _, source = _read_view(
        directory, cached, panel["input_sha256"], panel["periods"], today,
        writer=True, market_path=market_path, ranked=ranked, history_only=history_only)
    if not issuers:
        raise ValueError("Verified evidence required")
    return issuers, source


def _source_events(issuer, kind, nearby):
    if kind == "contracts" and nearby and (issuer.get(kind) or {}).get("ledger"):
        # The list only needs to know whether a date overlaps.
        events = [{"date": d} for d in issuer[kind]["ledger"]["days"]]
    else:
        events = (issuer.get(kind) or {}).get("events", ())
    if not nearby:
        return events
    other = "purchases" if kind == "contracts" else "contracts"
    counterparts = (issuer.get(other) or {}).get("events", ())
    if not events or not counterparts:
        return ()
    dates = sorted({date.fromisoformat(event["date"]).toordinal() for event in counterparts})

    def close(event):
        day = date.fromisoformat(event["date"]).toordinal()
        index = bisect_left(dates, day - NEARBY_DAYS)
        return index < len(dates) and dates[index] <= day + NEARBY_DAYS

    return filter(close, events)


def view(directory, cached, panel, prepared, query, page, today, *, timeline="all",
         sort="rank", direction="desc", nearby=False, scoring=None, contextual=False, purchase_day=None,
         market_path=None):
    header, ranked, _ = prepared
    method, scores = scoring if scoring is not None else (None, None)
    issuers, summaries, stamp, source_panel = _read_view(
        directory, cached, panel["input_sha256"], panel["periods"], today, market_path=market_path, ranked=ranked)
    # Apply the same issuer checks before totals, timelines and purchase-day ranking.
    scope = {t: item for _, t, _, item in ranked[:LIMIT] if item.get("sector") != "funds"}
    historical = REVIEWED.get(tuple(panel["periods"]), {})
    rejected = {t for t, issuer in issuers.items()
                if t not in scope or scope[t].get("issuer_cik") not in (None, issuer["cik"])
                or (t in historical and historical[t].cik != issuer["cik"])}
    if rejected:
        issuers = {t: r for t, r in issuers.items() if t not in rejected}
        summaries = {t: s for t, s in summaries.items() if t not in rejected}
    contextual = scores is not None and (contextual or sort == "cross")
    if contextual or (nearby and not query and sort == "rank"):
        from . import trump_obligations
        histories, history_stamp = trump_obligations.read(directory, cached, issuers, source_panel, today, stamp)
    if nearby and not query and sort == "rank":
        from . import trump_context, trump_nearby
        refs, ref_stamp = trump_context.references(directory, cached, source_panel, today)
        # A stale/mismatched identifier cannot transfer an officer's trades to another issuer.
        eligible = {t: r for t, r in issuers.items() if all(r[key] for key in SOURCES)}
        buyers = {t: len({e["date"] for e in r["purchases"]["events"]})
                  for t, r in issuers.items() if r["purchases"] and r["purchases"]["events"]}
        pending = sorted(buyers.keys() - eligible.keys(), key=lambda t: (-buyers[t], t))
        empty = sum(not summaries[t]["contracts"]["count"] and not r["contracts"]["excluded_recipients"]
                    for t, r in eligible.items())
        cases = cached("trump_nearby", lambda: trump_nearby.ranking(eligible, refs["issuers"], today, histories),
                       version=(stamp, ref_stamp, history_stamp, panel["input_sha256"], tuple(panel["periods"]), today,
                                tuple((t, v["cik"]) for t, v in eligible.items())), immutable_snapshot=True)
        pages = max(1, (len(cases) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, pages)
        return {"cases": cases[(page - 1) * PAGE_SIZE:page * PAGE_SIZE], "page": page, "pages": pages,
                "observed": header["observed"], "periods": panel["periods"], "since": SINCE,
                "selection_ciks": header["selection_ciks"],
                "total": min(LIMIT, len(ranked)), "covered": len(eligible), "count": len(cases),
                "in_scope": len(scope), "buyers": len(buyers), "empty": empty,
                "pending": [(t, buyers[t]) for t in pending],
                "matched": len({c["ticker"] for c in cases}), "priority": sum(c["tier"] == 0 for c in cases),
                "selected": header["selection_size"], "others": header["benchmark_size"]}
    if contextual:
        from . import trump_context
        refs, ref_stamp = trump_context.references(directory, cached, source_panel, today)
        # A ledger may disappear independently of the signed evidence snapshot.
        eligible = tuple(t for t, issuer in issuers.items() if issuer["contracts"])
        def build_context():
            return {t: trump_context.components(issuers[t], panel["periods"], today,
                                                refs["issuers"].get(issuers[t]["cik"], {}),
                                                histories.get(t, {})) for t in eligible}
        parts = cached("trump_components", build_context, immutable_snapshot=True,
                       version=(stamp, ref_stamp, history_stamp, panel["input_sha256"], tuple(panel["periods"]), today, eligible))

    # Compare dated events only for the visible page, never the entire ranking.
    matched = {}

    def with_sequence(row):
        if scores is None:
            return row
        record = matched.get(row["ticker"], {})
        actions = histories.get(row["ticker"], {}) if contextual else None
        return {**row, "sequence": sequence(record, panel["periods"], today, SINCE, FRESHNESS_DAYS,
                                            history=actions)}

    rows = []
    for rank, (_, ticker, _, item) in enumerate(ranked[:LIMIT], 1):
        source = issuers.get(ticker, {})
        status = "not_applicable" if item.get("sector") == "funds" else "unavailable"
        evidence = summaries.get(ticker) or {key: {"status": status, "amount_usd": None} for key in SOURCES}
        rows.append({"rank": rank, "ticker": ticker, "gap_pp": item["gap_pp"],
                     "sector": item.get("sector"), "issuer": source.get("name"), "issuer_cik": source.get("cik"),
                     **evidence})
        if scores is not None:
            if source and source["cik"] == item.get("issuer_cik"):
                matched[ticker] = source
            rows[-1]["anomaly"] = scores.get(ticker) if not source or ticker in matched else None
            if contextual:
                rows[-1]["cross"] = trump_context.combine(rows[-1]["anomaly"], parts.get(ticker))
    coverage = {key: {"checked": sum(r[key]["status"] == "checked" for r in rows),
                      "with_events": sum(r[key].get("count", 0) > 0 for r in rows)} for key in SOURCES}
    result = {"schema": "13flow/trump/divergences/v1", "since": SINCE, "periods": panel["periods"],
              "observed": header["observed"], "ranking": "absolute_net_filer_gap_pp_vs_others",
              "total": len(rows), "in_scope": len(scope), "coverage": coverage, "sources": {
                  "contracts": "https://www.usaspending.gov/federal-spending-guide",
                  "purchases": "https://www.sec.gov/files/form4.pdf",
              }}
    if scores is not None:
        result["anomaly_method"] = method
        result["scored"] = sum(r["anomaly"] is not None for r in rows)
    if contextual:
        values = [r["cross"] for r in rows if r["cross"]]
        result["cross_method"] = trump_context.METHOD
        result["history_coverage"] = {k: sum(x["history"][k] for x in values) for k in ("verified", "count")}
        result["cross_coverage"] = {"available": len(values), "exact": sum(x["score"] is not None for x in values),
                                    "revenue": sum(bool(x["revenue"]) for x in values), "as_of": refs["as_of"]}
    if query:
        match = next((r for r in rows if r["ticker"] == query), None)
        if not match:
            return {**result, "rows": [], "events": [], "page": 1, "pages": 1}
        issuer = issuers.get(query, {})
        if query in historical and issuer:
            result["sources"]["identity"] = "https://www.sec.gov/Archives/edgar/data/" + historical[query].filing
        if nearby and purchase_day:
            # Narrow the join on both sides without editing the shared source or the issuer totals.
            purchases = issuer.get("purchases") or {}
            selected = [e for e in purchases.get("events", ()) if e["date"] == purchase_day]
            issuer = {**issuer, "purchases": {**purchases, "events": selected}}
            result["purchase_day"] = purchase_day
        if (issuer.get("contracts") or {}).get("ledger"):
            from . import trump_ledger
            try:
                pages, page, events = trump_ledger.timeline(directory, issuer, timeline, nearby, page, NEARBY_DAYS)
            except (OSError, ValueError, sqlite3.Error, TypeError, KeyError, ArithmeticError):
                return None
        else:
            events = []
            for key in (SOURCES if timeline == "all" else (timeline,)):
                for row in _source_events(issuer, key, nearby):
                    events.append((row["date"], key, row.get("id") or row["accession"], row.get("line", 0), row))
            events.sort(key=lambda event: event[:4], reverse=True)
            pages = max(1, (len(events) + TIMELINE_SIZE - 1) // TIMELINE_SIZE)
            page = min(page, pages)
            events = events[(page - 1) * TIMELINE_SIZE:page * TIMELINE_SIZE]
        shown = []
        for _, key, identifier, _, row in events:
            event = {**row, "kind": key}
            if nearby and purchase_day:
                event["offset"] = (date.fromisoformat(row["date"]) - date.fromisoformat(purchase_day)).days
            if key == "purchases":
                if contextual:
                    ref = refs["issuers"].get(match["issuer_cik"], {}) if query in matched else {}
                    event["filing_plan_10b5_1"] = trump_context.plan_for(ref, event)
                with localcontext() as context:
                    context.prec = 100
                    amount = _purchase_amount(event)
                event["amount_usd"] = format(amount, "f") if amount is not None else None
                cik_number = int(match["issuer_cik"])
                event["source_url"] = (f"https://www.sec.gov/Archives/edgar/data/{cik_number}/"
                                       f"{identifier.replace('-', '')}/{identifier}-index.htm")
            else:
                event["source_url"] = f"https://www.usaspending.gov/award/{identifier}/"
                if contextual:
                    event["history"] = trump_obligations.detail(
                        event, histories.get(query, {}).get(identifier), issuer["contracts"]["through"],
                        purchase_day if nearby else None)
            shown.append(event)
        review = (issuer.get("purchases") or {}).get("review", [])
        return {**result, "rows": [with_sequence(match)], "page": page, "pages": pages, "events": shown, "timeline": timeline,
                "purchase_review": review[:24], "purchase_review_count": len(review)}
    if nearby:
        rows = [row for row in rows if any(_source_events(issuers.get(row["ticker"], {}), "contracts", True))]
        result["matched"] = len(rows)
    if sort == "cross" and contextual:
        ordered = sorted((r for r in rows if r["cross"]), key=lambda r: -r["cross"]["min"])
        result["leaders"] = [{k: r[k] for k in ("ticker", "sector", "gap_pp", "anomaly", "cross")}
                             for r in ordered[:3]]
    elif scores is not None:
        ordered = sorted((r for r in rows if r["anomaly"] and r["anomaly"]["score"] > 0),
                         key=lambda r: -r["anomaly"]["score"])
        result["leaders"] = [{k: r[k] for k in ("ticker", "sector", "gap_pp", "anomaly")} for r in ordered[:3]]
    # Apply the requested order to the original top 100 before taking a page.
    reverse = direction == "desc"
    if sort == "ticker":
        rows.sort(key=lambda row: row["ticker"], reverse=reverse)
    elif sort == "gap":
        gaps = {ticker: diff for _, ticker, diff, _ in ranked[:LIMIT]}
        rows.sort(key=lambda row: gaps[row["ticker"]], reverse=reverse)
    elif sort in ("anomaly", "cross"):
        known = [r for r in rows if r.get(sort)]
        field = "min" if sort == "cross" else "score"
        known.sort(key=lambda r: r[sort][field], reverse=reverse)
        rows = known + [r for r in rows if not r.get(sort)]
    elif sort in SOURCES:
        known = [row for row in rows if row[sort]["amount_usd"] is not None]
        known.sort(key=lambda row: Decimal(row[sort]["amount_usd"]), reverse=reverse)
        rows = known + [row for row in rows if row[sort]["amount_usd"] is None]
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    visible = rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]
    return {**result, "rows": [with_sequence(r) for r in visible], "page": page, "pages": pages}
