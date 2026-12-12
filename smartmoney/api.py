"""
Read-only JSON API over the Store, plus static proof pages and the research app.

Endpoints (all under /api):
  GET /funds                          -> fund cards (AUM series, latest quarter)
  GET /fund/<cik>?basis=&value=1      -> holdings + quarter moves + conviction (+ valuation)
  GET /consensus/holdings?date=&min_funds=
  GET /consensus/buys?date=&min_funds=
  GET /compare?ciks=a,b&date=
  GET /data-quality?threshold=&limit=
  GET /pro/v1/status                  -> Pro API key status (API key)
  GET /pro/v1/funds                   -> Pro fund series + quality summary (API key)
  GET /pro/v1/fund/<cik>?basis=       -> Pro fund detail + moves + quality (API key)
  GET /pro/v1/data-quality            -> Pro data-quality report (API key)
  GET /pro/v1/workspace/export        -> Pro workspace export JSON/CSV (API key)
  GET /pro/v1/workspace/report        -> Pro workspace readable report (API key)
  GET /pro/v1/openapi.json            -> Pro API OpenAPI document
GET /      -> static public proof home
GET /app   -> dashboard.html research app

Core endpoints work fully offline (reported, quarter-end figures). Valuation (value=1)
needs a price provider and hits the network at request time, so it's opt-in.
"""

from __future__ import annotations

import csv
import base64
import binascii
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import struct
import threading
import time
from datetime import date, datetime, timedelta, timezone
from html import escape as html_escape
from typing import Optional

import functools
import secrets
from flask import (
    Flask, Response, abort, jsonify, make_response, redirect, request, send_from_directory,
    session, url_for,
)
from werkzeug.exceptions import HTTPException

from .analytics import consensus_moves
from .registry import Fund, active_ciks
from .db import Store
from .diff import Move, diff_portfolios
from .netsec import AddressError, validate_email_recipient
from .workspace_changes import signal_delta, observation_metadata
from .portfolio import Portfolio
from .pro import APIKeyError, APIRateLimited, ProAPIStore, WorkspaceQuotaExceeded
from .quality import data_quality_report, quality_gate_report
from .valuation import value_portfolio

HERE = os.path.dirname(os.path.abspath(__file__))
APP_ROOT = os.path.dirname(HERE)
DASHBOARD = os.path.join(APP_ROOT, "dashboard.html")

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _placeholders(values) -> str:
    return ",".join("?" for _ in values)


def _public_active_ciks(store: Store) -> set[str]:
    """Current product universe, falling back to DB rows in tiny test DBs.

    Historical/stale CIKs may remain in SQLite for auditability. Public surfaces
    should count only the registry-backed universe when that registry intersects
    the loaded DB. Offline tests often use synthetic CIKs, so no intersection
    means "use what the test DB contains."
    """
    rows = store.conn.execute("SELECT cik FROM funds").fetchall()
    db_ciks = {r["cik"] for r in rows}
    active = active_ciks() & db_ciks
    return active if active else db_ciks


def _fund_rows(store: Store, ciks: set[str] | None = None) -> list[dict]:
    if ciks:
        values = tuple(sorted(ciks))
        rows = store.conn.execute(
            f"SELECT cik,label,manager FROM funds WHERE cik IN ({_placeholders(values)}) "
            "ORDER BY label",
            values,
        ).fetchall()
    else:
        rows = store.conn.execute("SELECT cik,label,manager FROM funds ORDER BY label").fetchall()
    return [dict(r) for r in rows]


def _latest_filings_count(store: Store, ciks: set[str] | None = None) -> int:
    if not ciks:
        return store.conn.execute("SELECT COUNT(*) c FROM latest_filings").fetchone()["c"] or 0
    values = tuple(sorted(ciks))
    return store.conn.execute(
        f"SELECT COUNT(*) c FROM latest_filings WHERE cik IN ({_placeholders(values)})",
        values,
    ).fetchone()["c"] or 0


def _latest_filings_date(store: Store, fn: str, ciks: set[str] | None = None):
    if not ciks:
        return store.conn.execute(f"SELECT {fn}(report_date) d FROM latest_filings").fetchone()["d"]
    values = tuple(sorted(ciks))
    return store.conn.execute(
        f"SELECT {fn}(report_date) d FROM latest_filings WHERE cik IN ({_placeholders(values)})",
        values,
    ).fetchone()["d"]


def _trusted_active_ciks(store: Store) -> tuple[set[str], dict]:
    active = _public_active_ciks(store)
    gate = quality_gate_report(store, active_ciks=active)
    trusted = set(gate.get("trusted_ciks") or [])
    return trusted, gate


def _git_sha() -> str:
    env_sha = os.environ.get("SMARTMONEY_GIT_SHA", "").strip()
    if env_sha:
        return env_sha

    git_dir = os.path.join(APP_ROOT, ".git")
    head_path = os.path.join(git_dir, "HEAD")
    try:
        with open(head_path, "r", encoding="utf-8") as fh:
            head = fh.read().strip()
        if head.startswith("ref:"):
            ref = head.split(":", 1)[1].strip()
            ref_path = os.path.join(git_dir, *ref.split("/"))
            with open(ref_path, "r", encoding="utf-8") as fh:
                return fh.read().strip()
        return head
    except OSError:
        return "unknown"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _iso_due(value: Optional[str]) -> bool:
    if not value:
        return False
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed <= datetime.now(timezone.utc)


def _sec_issuer_symbol(ticker: str, index: dict) -> str | None:
    """Resolve exact SEC symbols, then confirmed share-class delimiter aliases."""
    symbol = ticker.upper().strip()
    if symbol in index:
        return symbol
    match = re.fullmatch(r"([A-Z]{1,6})[/.]([A-Z]{1,2})", symbol)
    if match:
        alias = f"{match[1]}-{match[2]}"
        if alias in index:
            return alias
    return None


class _StoreConfluence:
    """Live Confluence provider: institutional side from the 13F store, insider side from
    Form 4s via EDGAR. Issuer ticker->CIK comes from SEC's company_tickers.json. Any failure
    raises a structured 503 instead of falling back to sample data."""

    def __init__(self, db_path: str, user_agent: str, *, precompute: bool = False,
                 filing_cache_dir=None, progress=None, checkpoint=None):
        self._db_path = db_path
        self._ua = user_agent
        self._issuer_ciks = None    # lazy {TICKER: zero-padded CIK}
        self._edgar_refresh = threading.local()
        # Only a single CLI refresh reuses these snapshots; HTTP providers stay live.
        self._precompute = precompute
        self._prepared_institutional = None
        self._prepared_filings = {}
        self._filing_cache_dir = filing_cache_dir
        self._progress = progress or (lambda message: None)
        self._checkpoint = checkpoint if precompute else None
        self._as_of = datetime.now(timezone.utc).date() if checkpoint else None

    def _issuer_index(self):
        if self._issuer_ciks is None:
            import requests
            self._issuer_ciks = {}
            try:
                r = requests.get("https://www.sec.gov/files/company_tickers.json",
                                 headers={"User-Agent": self._ua}, timeout=30)
                r.raise_for_status()
                rows = r.json()
                if not isinstance(rows, dict) or not rows:
                    raise ValueError("Invalid SEC company index")
                index = {}
                for row in rows.values():
                    t = row["ticker"].strip().upper()
                    cik = str(row["cik_str"])
                    if not t or not re.fullmatch(r"[0-9]{1,10}", cik) or int(cik) == 0:
                        raise ValueError("Invalid SEC company entry")
                    if t in index and index[t] != cik.zfill(10):
                        raise ValueError("Ambiguous SEC company symbol")
                    index[t] = cik.zfill(10)
                # A malformed response must not leave a partially accepted index.
                self._issuer_ciks = index
            except Exception as e:   # pragma: no cover - network
                app_logger = __import__("logging").getLogger("smartmoney.api")
                app_logger.warning("SEC issuer index fetch failed: %s", e)
        return self._issuer_ciks

    def _institutional(self, issuer_index: dict | None = None):
        from .crosssignal import InstitutionalSignal
        s = Store(self._db_path, read_only=True)
        try:
            s.conn.execute("BEGIN")
            row = s.conn.execute("SELECT MAX(report_date) d FROM filings").fetchone()
            rd = row["d"] if row else None
            if not rd:
                return {}
            trusted, _gate = _trusted_active_ciks(s)
            ciks = sorted(trusted)
            # Only scan Form 4s for tickers with meaningful institutional accumulation.
            # min_funds=1 means "any single fund bought" -> ~1000 tickers -> hours of Form 4
            # fetches. The conviction quadrant needs multiple funds anyway, so gate here.
            import os as _os
            _scan_min = int(_os.environ.get("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "3"))
            adds = consensus_moves(s, ciks, rd, kinds=(Move.NEW, Move.ADD), min_funds=_scan_min)
            # trims still computed at min_funds=1 (cheap, DB-only, no network)
            trims = consensus_moves(s, ciks, rd, kinds=(Move.EXIT, Move.TRIM), min_funds=1)
            trim_by_ticker = {m.ticker.upper(): m.n_funds for m in trims if m.ticker}
            out = {}
            excluded = {}
            aliases = {}
            candidate_tickers = {m.ticker.upper() for m in adds if m.ticker}
            eligible = []
            for m in adds:
                if not m.ticker:
                    continue
                t = m.ticker.upper()
                if issuer_index is not None:
                    symbol = _sec_issuer_symbol(t, issuer_index)
                    if symbol is None:
                        excluded[t] = {"ticker": t, "reason": "not_mapped_to_sec_company_index"}
                        continue
                    if symbol != t:
                        aliases[t] = symbol
                eligible.append(m)
            # Materialize the composed holdings once, rather than rebuilding the
            # portfolio view for every ticker. Keep the same per-fund calculation.
            labels = sorted({label for m in eligible for label in m.funds})
            holdings_by_ticker = {}
            if labels:
                rows = s.conn.execute(
                    f"""SELECT fn.label, UPPER(h.ticker) AS ticker, h.value_usd, h.weight
                        FROM latest_filings lf
                        JOIN portfolio_holdings h ON h.accession=lf.accession AND h.put_call=''
                        JOIN funds fn ON fn.cik=lf.cik
                        WHERE lf.report_date=? AND fn.label IN ({_placeholders(labels)})""",
                    (rd, *labels),
                )
                eligible_tickers = {m.ticker.upper() for m in eligible}
                for row in rows:
                    if row["ticker"] in eligible_tickers:
                        holdings_by_ticker.setdefault(row["ticker"], []).append(row)
            for m in eligible:
                t = m.ticker.upper()
                enrich = self._institutional_enrichment(
                    holdings_by_ticker.get(t, ()), tuple(m.funds), tuple(m.moves))
                out[t] = InstitutionalSignal(
                    ticker=t,
                    funds_accumulating=m.n_funds,
                    funds_trimming=trim_by_ticker.get(t, 0),
                    total_value_usd=enrich["total_value_usd"],
                    fund_labels=tuple(m.funds),
                    conviction_funds=enrich["conviction_funds"],
                    avg_weight_pct=enrich["avg_weight_pct"],
                    quarters_ago=0,
                )
            if issuer_index is not None:
                self._edgar_refresh.scope = {
                    "report_date": rd,
                    "candidate_tickers": len(candidate_tickers),
                    "eligible_tickers": len(out),
                    "excluded_tickers": sorted(excluded.values(), key=lambda item: item["ticker"]),
                    "ticker_aliases": aliases,
                    "exclusion_boundary": "No matching SEC company symbol; security type is not inferred.",
                }
            return out
        finally:
            s.close()

    def _institutional_enrichment(self, holdings, fund_labels: tuple[str, ...],
                                  moves: tuple[str, ...]) -> dict:
        labels = set(fund_labels)
        rows = [row for row in holdings if row["label"] in labels]
        total_value = sum((r["value_usd"] or 0.0) for r in rows)
        weights = [(r["weight"] or 0.0) for r in rows]
        avg_weight_pct = (sum(weights) / len(weights) * 100.0) if weights else 0.0
        move_by_fund = {label: (moves[i] if i < len(moves) else "")
                        for i, label in enumerate(fund_labels)}
        conviction = 0
        for r in rows:
            move = move_by_fund.get(r["label"], "")
            if move == Move.NEW.value or (r["weight"] or 0.0) >= 0.05:
                conviction += 1
        return {
            "total_value_usd": float(total_value),
            "avg_weight_pct": float(avg_weight_pct),
            "conviction_funds": int(conviction),
        }

    def confluence_metadata(self) -> dict:
        import os as _os
        scan_min = int(_os.environ.get("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "3"))
        refresh = getattr(self._edgar_refresh, "result", None)
        return {
            "provider": "live_store_confluence",
            "collection_policy": {
                "scan_min_funds": scan_min,
                "sec_rate_per_sec": float(_os.environ.get("SMARTMONEY_EDGAR_RATE_PER_SEC", "2.0")),
            },
            "generated_at": (refresh or {}).get("completed_at"),
            "edgar_refresh_verified": bool(
                refresh
                and refresh["issuers_checked"] > 0
                and refresh["issuers_checked"] == refresh["issuers_requested"]
                and refresh["issuer_failures"] == 0
            ),
            "edgar_refresh": refresh,
            "universe_coverage": getattr(self._edgar_refresh, "scope", None),
            "effective_universe": (
                "Form 4 scans are limited to tickers with at least "
                f"{scan_min} tracked fund(s) opening or adding in the latest 13F quarter. "
                "Only tickers mapped to the SEC company index enter the score; unmatched "
                "securities are disclosed in universe_coverage and receive no insider score. "
                "At most 60 recent Form 4/4A filings are checked per issuer. "
                "Filings for another issuer are excluded only when the requested company is "
                "identified as a reporting owner in the XML; these exclusions are disclosed "
                "in edgar_refresh.non_issuer_filings. "
                "An unfinished CLI refresh can resume verified issuer lists for up to 24 hours; "
                "edgar_refresh.oldest_source_checked_at records their actual oldest check. "
                "A completed refresh starts new SEC listing checks next time. Validated filing XML "
                "may be reused by accession, with its original retrieval date retained on disk. "
                "Trim/exits are computed across the broader tracked universe, but insider-only, "
                "distribution, and divergent categories are not exhaustive in this production path."
            ),
            "institutional_enrichment": {
                "total_value_usd": "sum of latest-quarter reported 13F value across accumulating funds",
                "avg_weight_pct": "average latest-quarter portfolio weight across accumulating funds",
                "conviction_funds": "NEW positions plus positions at or above 5% portfolio weight",
                "quarters_ago": "0 for the latest 13F quarter used by the live provider",
            },
        }

    def confluence(self, window_days: int):
        from .crosssignal import aggregate_insider_activity, build_confluence
        from .forms4 import Form4Client
        from .api_signals import ConfluenceUnavailable
        from .confluence_checkpoint import ConfluencePending
        self._edgar_refresh.result = None
        self._edgar_refresh.scope = None
        refresh_started_at = datetime.now(timezone.utc).isoformat()
        self._progress(f"Confluence {window_days}d: loading SEC index and 13F universe.")
        idx = self._issuer_index()
        if not idx:
            raise ConfluenceUnavailable("SEC issuer index is unavailable; cannot map tickers to issuer CIKs.")
        try:
            if self._precompute and self._prepared_institutional is not None:
                inst, scope = self._prepared_institutional
                self._edgar_refresh.scope = scope
            else:
                inst = self._institutional(issuer_index=idx)
                if self._precompute:
                    self._prepared_institutional = (inst, getattr(self._edgar_refresh, "scope", None))
        except Exception as exc:
            __import__("logging").getLogger("smartmoney.api").warning(
                "institutional Confluence build failed (%s)", type(exc).__name__
            )
            raise ConfluenceUnavailable("Institutional Confluence build failed.") from exc
        if not inst:
            raise ConfluenceUnavailable("No SEC-mapped institutional accumulation candidates for Confluence.")
        if self._checkpoint and self._checkpoint.state is None:
            from dataclasses import asdict
            from .research import current_git_sha, confluence_v1_spec
            code_hash = hashlib.sha256()
            for name in ("api.py", "forms4.py", "crosssignal.py", "confluence_checkpoint.py", "research.py"):
                with open(os.path.join(HERE, name), "rb") as source:
                    code_hash.update(source.read())
            self._checkpoint.prepare({
                "version": 1, "db": os.path.realpath(self._db_path),
                "code_sha256": code_hash.hexdigest(),
                "methodology": confluence_v1_spec(current_git_sha()), "window": window_days,
                "institutional": {t: asdict(value) for t, value in inst.items()},
                "mapping": {t: idx.get(_sec_issuer_symbol(t, idx)) for t in inst},
                "scope": getattr(self._edgar_refresh, "scope", None),
            })
        client_options = {"check_budget": self._checkpoint.check_budget} if self._checkpoint else {}
        f4 = Form4Client(user_agent=self._ua, cache_dir=self._filing_cache_dir,
                        progress=self._progress, **client_options)
        refresh = {
            "started_at": refresh_started_at,
            "completed_at": None,
            "issuers_requested": len(inst),
            "issuers_checked": 0,
            "issuer_failures": 0,
            "issuers_reused": 0,
            "filings_downloaded": 0,
            "filings_cached": 0,
            "non_issuer_filings": [],
            "oldest_source_checked_at": refresh_started_at,
            "as_of_date": (self._as_of or date.today()).isoformat(),
        }
        scope = getattr(self._edgar_refresh, "scope", None) or {}
        self._progress(f"Confluence {window_days}d: {len(inst)} eligible tickers, "
                       f"{len(scope.get('excluded_tickers', []))} unmapped tickers excluded.")
        insiders = {}
        non_issuer_filings = {}
        for number, ticker in enumerate(inst, 1):
            self._progress(f"Confluence {window_days}d: issuer {number}/{len(inst)} {ticker!r}.")
            symbol = _sec_issuer_symbol(ticker, idx)
            cik = idx.get(symbol) if symbol else None
            if not cik:
                refresh["issuer_failures"] += 1
                __import__("logging").getLogger("smartmoney.api").warning(
                    "SEC issuer mapping unavailable for %s", ticker)
                self._edgar_refresh.result = refresh
                raise ConfluenceUnavailable("SEC issuer mapping changed; no Confluence calculation published.")
            try:
                if self._checkpoint:
                    self._checkpoint.check_budget()
                cached = self._prepared_filings.get(cik) if self._precompute else None
                if cached and cached[0] >= window_days:
                    since = (self._as_of or date.today()) - timedelta(days=window_days)
                    forms = [form for form in cached[1] if date.fromisoformat(form.filing_date) >= since]
                    excluded = [entry for entry in cached[3] if date.fromisoformat(entry["filing_date"]) >= since]
                    checked_at = cached[2]
                    refresh["issuers_reused"] += 1
                else:
                    resumed = self._checkpoint.load(cik, f4, window_days, self._as_of) if self._checkpoint else None
                    if resumed is not None:
                        forms, checked_at = resumed
                        refresh["issuers_reused"] += 1
                        self._progress(f"  SEC issuer {cik}: resumed completed checkpoint ({checked_at}).")
                    else:
                        options = {"as_of": self._as_of} if self._checkpoint else {}
                        forms = f4.insider_filings(cik, window_days=window_days, strict=True, **options)
                        checked_at = (getattr(f4, "last_listing", None) or {}).get("checked_at", refresh_started_at)
                        if self._checkpoint:
                            self._checkpoint.save(cik, f4.last_listing)
                    excluded = [entry for entry in getattr(f4, "non_issuer_filings", [])
                                if entry["requested_cik"] == cik]
                    if self._precompute:
                        # A valid filing date is needed to derive the narrower windows.
                        for form in forms:
                            date.fromisoformat(form.filing_date)
                        self._prepared_filings[cik] = (window_days, forms, checked_at, excluded)
                refresh["started_at"] = min(refresh["started_at"], checked_at)
                refresh["oldest_source_checked_at"] = min(refresh["oldest_source_checked_at"], checked_at)
                for entry in excluded:
                    non_issuer_filings[(entry["requested_cik"], entry["accession"])] = entry
                refresh["non_issuer_filings"] = list(non_issuer_filings.values())
                aggregation_options = {"as_of": self._as_of} if self._checkpoint else {}
                insiders[ticker] = aggregate_insider_activity(ticker, forms, window_days=window_days, **aggregation_options)
                refresh["issuers_checked"] += 1
                refresh["filings_downloaded"] = getattr(f4, "filings_downloaded", 0)
                refresh["filings_cached"] = getattr(f4, "filings_cached", 0)
            except ConfluencePending:
                raise
            except Exception as exc:   # pragma: no cover - network
                refresh["issuer_failures"] += 1
                self._edgar_refresh.result = refresh
                status = getattr(getattr(exc, "response", None), "status_code", None)
                failure = f"HTTP {status}" if isinstance(status, int) else type(exc).__name__
                __import__("logging").getLogger("smartmoney.api").warning(
                    "Form 4 fetch failed for %r (%s)", ticker, failure)
                # Continuing after an upstream failure cannot produce a publishable
                # result, and can waste hours or compound SEC throttling.
                raise ConfluenceUnavailable(
                    f"EDGAR check failed for {ticker!r} ({failure}); previous caches preserved."
                ) from exc
        signals = build_confluence(inst, insiders)
        refresh["completed_at"] = datetime.now(timezone.utc).isoformat()
        oldest = datetime.fromisoformat(refresh["oldest_source_checked_at"])
        if not 0 <= (datetime.now(timezone.utc) - oldest).total_seconds() <= 26 * 3600:
            raise ConfluenceUnavailable("SEC issuer checks expired during calculation; previous caches preserved.")
        self._edgar_refresh.result = refresh
        self._progress(f"Confluence {window_days}d complete: {len(signals)} signals; "
                       f"{refresh['filings_downloaded']} filings downloaded, "
                       f"{refresh['filings_cached']} reused from disk.")
        return signals


def _enrich_confluence_cache_payload(db_path: str, payload: dict) -> dict:
    """Repair institutional fields in precomputed Confluence caches from the SQLite store.

    This is intentionally DB-only: it never touches EDGAR or price providers. It lets an
    older Form 4 cache inherit current institutional enrichment semantics without a risky
    SEC refetch.
    """
    out = dict(payload or {})
    signals = list(out.get("signals") or [])
    if not signals:
        return out

    store = Store(db_path, read_only=True)
    enriched = 0
    try:
        # Keep the latest and previous portfolios in one read snapshot. Reading
        # portfolio_holdings per ticker used to rebuild the composed view hundreds
        # of times, exceeding the web worker's timeout even with a cached response.
        store.conn.execute("BEGIN")
        row = store.conn.execute("SELECT MAX(report_date) d FROM filings").fetchone()
        report_date = row["d"] if row else None
        if not report_date:
            return out

        labels = sorted({str(label) for sig in signals if isinstance(sig, dict)
                         for label in ((sig.get("institutional") or {}).get("fund_labels") or [])
                         if str(label).strip()})
        portfolios = {}
        if labels:
            placeholders = ",".join("?" for _ in labels)
            filings = store.conn.execute(
                f"""SELECT lf.cik, fn.label, lf.report_date, lf.accession
                    FROM latest_filings lf JOIN funds fn ON fn.cik=lf.cik
                    WHERE lf.report_date<=? AND fn.label IN ({placeholders})
                    ORDER BY lf.cik, lf.report_date DESC""",
                (report_date, *labels),
            ).fetchall()
            selected_per_fund = {}
            for filing in filings:
                cik = filing["cik"]
                selected = selected_per_fund.get(cik, 0)
                if selected == 0 and filing["report_date"] != report_date:
                    continue
                if selected < 2:
                    portfolios[filing["accession"]] = (cik, filing["label"], selected == 0)
                    selected_per_fund[cik] = selected + 1

        current_by_ticker = {}
        previous_holdings = set()
        if portfolios:
            placeholders = ",".join("?" for _ in portfolios)
            # A signal detail page needs one ticker, not every holding of its funds.
            params = tuple(portfolios)
            ticker_filter = ""
            if len(signals) == 1 and isinstance(signals[0], dict):
                ticker_filter = " AND UPPER(ticker)=?"
                params += (str(signals[0].get("ticker") or "").upper(),)
            rows = store.conn.execute(
                f"""SELECT accession, UPPER(ticker) AS ticker, value_usd, weight
                    FROM portfolio_holdings
                    WHERE accession IN ({placeholders}) AND put_call=''{ticker_filter}""",
                params,
            )
            for holding in rows:
                cik, label, current = portfolios[holding["accession"]]
                ticker = holding["ticker"]
                if current:
                    current_by_ticker.setdefault(ticker, []).append({
                        "cik": cik, "label": label,
                        "value_usd": holding["value_usd"], "weight": holding["weight"],
                    })
                else:
                    previous_holdings.add((cik, ticker))

        for sig in signals:
            if not isinstance(sig, dict):
                continue
            ticker = str(sig.get("ticker") or "").upper()
            inst = dict(sig.get("institutional") or {})
            labels = {str(x) for x in (inst.get("fund_labels") or []) if str(x).strip()}
            if not ticker or not labels:
                continue

            rows = [r for r in current_by_ticker.get(ticker, []) if r["label"] in labels]
            rows.sort(key=lambda r: r["cik"])
            if not rows:
                continue

            total_value = sum((r["value_usd"] or 0.0) for r in rows)
            weights = [(r["weight"] or 0.0) for r in rows]
            conviction = 0
            for r in rows:
                is_large_weight = (r["weight"] or 0.0) >= 0.05
                was_held = (r["cik"], ticker) in previous_holdings
                if is_large_weight or not was_held:
                    conviction += 1

            inst.update({
                "total_value_usd": float(total_value),
                "avg_weight_pct": float(sum(weights) / len(weights) * 100.0) if weights else 0.0,
                "conviction_funds": int(conviction),
                "quarters_ago": 0,
            })
            sig["institutional"] = inst
            enriched += 1

        out["signals"] = signals
        meta = dict(out.get("metadata") or {})
        meta["cache_institutional_enrichment"] = {
            "source": "sqlite_latest_holdings",
            "report_date": report_date,
            "signals_enriched": enriched,
        }
        out["metadata"] = meta
        return out
    finally:
        store.close()


def create_app(db_path: str = "smartmoney.db", provider=None,
               dashboard_path: Optional[str] = None, secure_cookies: bool = True,
               open_mode: bool = False) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 256 * 1024   # this API takes no large bodies
    app.config["SESSION_COOKIE_NAME"] = "13flow_admin_session"
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Strict"
    app.config["SESSION_COOKIE_SECURE"] = bool(secure_cookies)
    dash = dashboard_path or DASHBOARD
    _truthy = lambda v: str(v or "").strip().lower() in ("1", "true", "yes", "on")
    def _env_int(name: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(os.environ.get(name, "") or default)
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, value))
    demo_mode = _truthy(os.environ.get("SMARTMONEY_DEMO"))
    # Core V1 has no browser account or payment build. The argument is kept for
    # compatibility, but the Flask app always registers the controlled-pilot
    # public/Pro surface only.
    open_mode = True
    read_only = demo_mode or _truthy(os.environ.get("SMARTMONEY_DB_READONLY"))
    pro_enabled = _truthy(os.environ.get("SMARTMONEY_PRO_API"))
    pro_db_path = os.environ.get("SMARTMONEY_PRO_DB") or os.path.join(APP_ROOT, "13flow-pro.db")
    pro_workspace_max_watchlists = _env_int("SMARTMONEY_PRO_MAX_WATCHLISTS_PER_KEY", 50, 1, 500)
    admin_session_secret = os.environ.get("SMARTMONEY_ADMIN_SESSION_SECRET", "").strip()
    if admin_session_secret:
        app.secret_key = admin_session_secret
    admin_login_failures: dict[str, list[int]] = {}
    public_payload_cache: dict[str, tuple[float, dict]] = {}
    sandbox_rate: dict[str, dict[str, int]] = {}

    def _cached_public_payload(name: str, factory):
        ttl = _env_int("SMARTMONEY_PUBLIC_PAYLOAD_CACHE_SECONDS", 30, 0, 300)
        now = time.time()
        if ttl > 0:
            cached = public_payload_cache.get(name)
            if cached and now - cached[0] <= ttl:
                return cached[1]
        payload = factory()
        if ttl > 0:
            public_payload_cache[name] = (now, payload)
        return payload

    # Confluence (13F × Form 4) signals endpoint. Resolution order at request time:
    #   1) a precomputed cache file in SMARTMONEY_CACHE_DIR (run.py --confluence) — instant, no network
    #   2) live provider if SMARTMONEY_CONFLUENCE_LIVE=1 + SEC_UA (fetches Form 4 from EDGAR per request)
    #   3) explicit demo provider only when SMARTMONEY_CONFLUENCE_DEMO=1
    # Without cache/live/demo the endpoint returns a 503 JSON error. No silent samples.
    from .api_signals import (
        make_signals_blueprint,
        SampleConfluenceProvider,
        UnconfiguredConfluenceProvider,
    )
    if _truthy(os.environ.get("SMARTMONEY_CONFLUENCE_LIVE")) and os.environ.get("SEC_UA"):
        confluence_provider = _StoreConfluence(db_path, os.environ["SEC_UA"])
    elif demo_mode or _truthy(os.environ.get("SMARTMONEY_CONFLUENCE_DEMO")):
        confluence_provider = SampleConfluenceProvider()
    else:
        confluence_provider = UnconfiguredConfluenceProvider()
    _cache_dir = os.environ.get("SMARTMONEY_CACHE_DIR") or "."
    app.register_blueprint(make_signals_blueprint(
        confluence_provider,
        cache_dir=_cache_dir,
        cache_enricher=lambda payload: _enrich_confluence_cache_payload(db_path, payload),
    ))

    def store() -> Store:
        return Store(db_path, read_only=read_only)

    def clean_cik(raw: str) -> str:
        """CIKs are numeric; reject anything else before it touches a query/URL."""
        c = (raw or "").strip().lstrip("0") or "0"
        if not c.isdigit() or len(c) > 12:
            from werkzeug.exceptions import BadRequest
            raise BadRequest("invalid CIK")
        return raw.strip().zfill(10)

    def clean_int(raw, default: int, lo: int, hi: int) -> int:
        """Coerce a query param to a bounded int; reject garbage with 400 instead of 500."""
        if raw is None:
            return default
        try:
            v = int(raw)
        except (TypeError, ValueError):
            from werkzeug.exceptions import BadRequest
            raise BadRequest("invalid integer parameter")
        return max(lo, min(hi, v))

    def clean_float(raw, default: float, lo: float, hi: float) -> float:
        if raw is None:
            return default
        try:
            v = float(raw)
        except (TypeError, ValueError):
            from werkzeug.exceptions import BadRequest
            raise BadRequest("invalid float parameter")
        return max(lo, min(hi, v))

    def redact_public_secret_like_text(raw) -> tuple[str, bool]:
        text = str(raw or "")[:500]
        redacted = False
        for pattern in (
            r"13flow_live_[A-Za-z0-9_\-]+",
            r"sk" + r"-[A-Za-z0-9_\-]+",
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
        ):
            cleaned = re.sub(pattern, "[redacted-secret-like-value]", text)
            if cleaned != text:
                redacted = True
            text = cleaned
        return text.strip(), redacted

    def clean_bool(raw, default: bool = False) -> bool:
        if raw is None:
            return default
        v = str(raw).strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
        from werkzeug.exceptions import BadRequest
        raise BadRequest("invalid boolean parameter")

    def clean_date(raw: str | None) -> str | None:
        if raw is None or raw == "":
            return None
        if not DATE_RE.match(raw):
            from werkzeug.exceptions import BadRequest
            raise BadRequest("invalid date parameter")
        return raw

    def pro_methodology(threshold: float = 100.0) -> dict:
        return {
            "source": "SEC EDGAR 13F-HR information tables",
            "unit_normalization": (
                "13F value fields are normalized to USD using filing_date: filings before "
                "2023-01-03 report values in thousands; later filings report whole dollars."
            ),
            "latest_filing_rule": (
                "For each CIK/report_date, select the latest revision. Explicit RESTATEMENT "
                "replaces prior holdings; NEW HOLDINGS supplements the preceding complete "
                "chain. Unclassified or incomplete amendments are excluded from signals."
            ),
            "move_classification": (
                "Quarter-over-quarter moves are classified by share count, not value, with "
                "a 0.5% hold epsilon to absorb rounding noise."
            ),
            "quality_policy": (
                "Warnings are read-only review signals. They are not automatic corrections."
            ),
            "aum_jump_threshold": threshold,
        }

    def filing_row_for(s: Store, cik: str, report_date: str | None = None) -> Optional[dict]:
        args = [cik.zfill(10)]
        where = "WHERE lf.cik=?"
        if report_date:
            where += " AND lf.report_date=?"
            args.append(report_date)
        row = s.conn.execute(
            f"""SELECT f.* FROM latest_filings lf
                JOIN portfolio_filings f ON f.accession=lf.accession
                {where}
                ORDER BY lf.report_date DESC LIMIT 1""",
            tuple(args),
        ).fetchone()
        return dict(row) if row else None

    def filing_payload(row: Optional[dict]) -> Optional[dict]:
        if not row:
            return None
        return {
            "accession": row["accession"],
            "form": row["form"],
            "filing_date": row["filing_date"],
            "report_date": row["report_date"],
            "total_value": row["total_value"],
            "n_positions": row["n_positions"],
            "amendment_type": row.get("amendment_type"),
            "composition_status": row.get("composition_status", "complete"),
            "source_accessions": str(row.get("source_accessions") or row["accession"]).split(","),
        }

    def position_payload(p) -> dict:
        return {
            "cusip": p.cusip,
            "ticker": p.ticker,
            "issuer": p.issuer,
            "title_of_class": p.title_of_class,
            "put_call": p.put_call,
            "shares": p.shares,
            "value_usd": p.value_usd,
            "weight": p.weight,
            "ticker_source": p.ticker_source,
            "ticker_confidence": p.ticker_confidence,
        }

    def change_payload(c) -> dict:
        return {
            "move": c.move.value,
            "cusip": c.cusip,
            "ticker": c.ticker,
            "issuer": c.issuer,
            "put_call": c.put_call,
            "prev_shares": c.prev_shares,
            "curr_shares": c.curr_shares,
            "prev_value_usd": c.prev_value,
            "curr_value_usd": c.curr_value,
            "curr_weight": c.curr_weight,
            "share_change_pct": c.share_change_pct,
        }

    def sec_accession_url(cik: str, accession: str) -> str:
        cik_i = str(int(cik)) if str(cik).strip().isdigit() else str(cik).lstrip("0")
        return (
            "https://www.sec.gov/Archives/edgar/data/"
            f"{cik_i}/{str(accession).replace('-', '')}/"
        )

    def public_openapi_doc() -> dict:
        return {
            "openapi": "3.1.0",
            "info": {
                "title": "13FLOW Public API",
                "version": "v1",
                "description": (
                    "Read-only public API over SEC EDGAR-derived 13F data, live-status, "
                    "data-quality review signals, Confluence methodology, and append-only "
                    "signal history."
                ),
            },
            "servers": [{"url": "https://13flow.eu"}],
            "paths": {
                "/api/version": {"get": {"summary": "Runtime version and public state",
                                          "responses": {"200": {"description": "Version metadata"}}}},
                "/api/live-status": {"get": {"summary": "Verifiable live/demo/degraded data state",
                                             "responses": {"200": {"description": "Live status"}}}},
                "/api/product-status": {"get": {"summary": "Go-to-market readiness and proof boundary",
                                                "responses": {"200": {"description": "Product status"}}}},
                "/api/research-readiness": {"get": {"summary": "Research readiness checklist and evidence boundary",
                                                   "responses": {"200": {"description": "Research readiness"}}}},
                "/api/security-posture": {"get": {"summary": "Controlled-pilot security posture and evidence links",
                                                   "responses": {"200": {"description": "Security posture"}}}},
                "/api/agent-stats": {"get": {"summary": "Privacy-safe aggregate MCP usage statistics",
                                               "responses": {"200": {"description": "UTC daily agent statistics"},
                                                             "503": {"description": "MCP statistics unavailable"}}}},
                "/api/pilot-intake": {"get": {"summary": "Controlled-pilot intake checklist and operator note template",
                                               "responses": {"200": {"description": "Pilot intake pack"}}}},
                "/api/pilot-intake.md": {"get": {"summary": "Controlled-pilot intake checklist in Markdown",
                                                  "responses": {"200": {"description": "Markdown pilot intake pack"}}}},
                "/api/pilot-request-assist": {"get": {"summary": "Public no-submit pilot request assistant contract",
                                                       "responses": {"200": {"description": "Pilot request assistant"}}}},
                "/api/buyer-pack": {"get": {"summary": "Shareable buyer review pack",
                                             "responses": {"200": {"description": "Buyer review pack"}}}},
                "/api/buyer-pack.md": {"get": {"summary": "Shareable buyer review pack in Markdown",
                                                "responses": {"200": {"description": "Markdown buyer review pack"}}}},
                "/api/i18n": {"get": {"summary": "Public bilingual route manifest and copy completeness",
                                         "responses": {"200": {"description": "i18n manifest"}}}},
                "/api/sandbox/key": {"get": {"summary": "Instant sandbox-only public demo key",
                                                "responses": {"200": {"description": "Sandbox key"}}}},
                "/api/sandbox/v1/status": {"get": {"summary": "Sandbox status demo endpoint",
                                                      "responses": {"200": {"description": "Sandbox status"},
                                                                    "401": {"description": "Sandbox key required"}}}},
                "/api/sandbox/v1/funds": {"get": {"summary": "Sandbox fund sample endpoint",
                                                     "responses": {"200": {"description": "Sandbox funds"},
                                                                   "401": {"description": "Sandbox key required"}}}},
                "/api/sandbox/v1/mcp-minimum": {"get": {"summary": "Minimal public MCP inclusion boundary",
                                                           "responses": {"200": {"description": "MCP minimum"},
                                                                         "401": {"description": "Sandbox key required"}}}},
                "/api/trust-artifact": {"get": {"summary": "Broad trust-layer evidence artifact",
                                                  "responses": {"200": {"description": "Trust artifact"}}}},
                "/api/funds": {"get": {"summary": "List tracked funds with AUM series",
                                        "responses": {"200": {"description": "Fund list"}}}},
                "/api/events/filings": {"get": {
                    "summary": "Observed 13F revisions with immutable before/after evidence",
                    "description": "Read-only journal. Existing holdings start as baselines, never backdated observations. Publication dates are not trade dates.",
                    "parameters": [
                        {"name": "after", "in": "query", "schema": {"type": "integer", "minimum": 0}},
                        {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 100}},
                        {"name": "cik", "in": "query", "schema": {"type": "string", "pattern": "^[0-9]{1,10}$"}},
                    ],
                    "responses": {"200": {"description": "Cursor page; not_initialized until the ingest writer has created the journal"}},
                }},
                "/api/fund/{cik}": {
                    "get": {
                        "summary": "Fund portfolio, moves and filing metadata",
                        "parameters": [{"name": "cik", "in": "path", "required": True,
                                        "schema": {"type": "string", "pattern": "^[0-9]{1,12}$"}}],
                        "responses": {"200": {"description": "Fund detail"},
                                      "404": {"description": "Fund not found"}},
                    }
                },
                "/api/stocks/{ticker}": {
                    "get": {
                        "summary": "Ticker flow intelligence with holders, moves, score and data confidence",
                        "parameters": [{"name": "ticker", "in": "path", "required": True,
                                        "schema": {"type": "string", "pattern": "^[A-Z0-9.\\-]{1,12}$"}}],
                        "responses": {"200": {"description": "Ticker flow detail"},
                                      "400": {"description": "Invalid ticker"}},
                    }
                },
                "/api/watchlist/preview": {
                    "get": {
                        "summary": "Stateless watchlist trigger preview from trusted ticker flow",
                        "parameters": [{"name": "tickers", "in": "query", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Watchlist trigger feed"},
                                      "400": {"description": "Invalid ticker list"}},
                    }
                },
                "/api/watchlist/discover": {
                    "get": {
                        "summary": "Automatic trusted 13F watchlist discovery feed",
                        "parameters": [
                            {"name": "limit", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 50,
                                        "default": 25}},
                            {"name": "action", "in": "query", "required": False,
                             "schema": {"type": "string", "description": "Comma-separated alert, watch, monitor, blocked"}},
                            {"name": "min_score", "in": "query", "required": False,
                             "schema": {"type": "number", "minimum": 0, "maximum": 100}},
                            {"name": "move", "in": "query", "required": False,
                             "schema": {"type": "string", "description": "Comma-separated NEW, ADD, TRIM, EXIT"}},
                            {"name": "min_holders", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100}},
                            {"name": "min_buyers", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100}},
                            {"name": "max_13f_value_usd", "in": "query", "required": False,
                             "schema": {"type": "number", "minimum": 0}},
                            {"name": "exclude_mega_cap", "in": "query", "required": False,
                             "schema": {"type": "boolean", "description": "Uses aggregated latest 13F value as a proxy, not market cap"}},
                        ],
                        "responses": {"200": {"description": "Ranked discovery watchlist"}},
                    }
                },
                "/api/consensus/holdings": {"get": {"summary": "Consensus holdings by quarter",
                                                     "responses": {"200": {"description": "Holdings"}}}},
                "/api/consensus/buys": {"get": {"summary": "Consensus buys/openings by quarter",
                                                 "responses": {"200": {"description": "Moves"}}}},
                "/api/compare": {"get": {"summary": "Compare fund holdings overlap",
                                          "responses": {"200": {"description": "Overlap matrix"}}}},
                "/api/coverage": {"get": {"summary": "Ticker-resolution coverage",
                                           "responses": {"200": {"description": "Coverage report"}}}},
                "/api/data-quality": {"get": {"summary": "Read-only data-quality warnings",
                                               "responses": {"200": {"description": "Quality report"}}}},
                "/api/signals/confluence": {"get": {"summary": "Confluence signal screen",
                                                     "responses": {"200": {"description": "Signals"},
                                                                   "503": {"description": "Unavailable"}}}},
                "/api/signals/confluence/history": {
                    "get": {"summary": "Append-only Confluence signal revisions",
                            "responses": {"200": {"description": "Signal history"}}}
                },
                "/api/methodology/confluence-v1": {
                    "get": {"summary": "Frozen Confluence v1 research contract",
                            "responses": {"200": {"description": "Methodology contract"}}}
                },
                "/api/methodology/app": {
                    "get": {"summary": "Application data methodology and proof boundary",
                            "responses": {"200": {"description": "App methodology"}}}
                },
                "/api/methodology/mcp": {
                    "get": {"summary": "MCP tool methodology, auth and fail-closed contract",
                            "responses": {"200": {"description": "MCP methodology"}}}
                },
                "/api/mcp": {"post": {"summary": "Read-only MCP JSON-RPC endpoint",
                                       "responses": {"200": {"description": "MCP response"}}}},
            },
        }

    def pro_openapi_doc() -> dict:
        security = [{"bearerAuth": []}, {"apiKeyHeader": []}]
        return {
            "openapi": "3.1.0",
            "info": {
                "title": "13FLOW Pro API",
                "version": "v1",
                "description": "Versioned institutional API over SEC EDGAR-derived 13F datasets.",
            },
            "servers": [{"url": "https://13flow.eu"}],
            "components": {
                "securitySchemes": {
                    "bearerAuth": {"type": "http", "scheme": "bearer"},
                    "apiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-13FLOW-Key"},
                }
            },
            "paths": {
                "/api/pro/v1/status": {
                    "get": {"security": security, "summary": "Validate an API key",
                            "responses": {"200": {"description": "API key metadata"}}}
                },
                "/api/pro/v1/usage": {
                    "get": {
                        "security": security,
                        "summary": "Customer-safe usage, quota and recent request telemetry",
                        "parameters": [
                            {"name": "recent_limit", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100,
                                        "default": 25}},
                            {"name": "route_limit", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 50,
                                        "default": 15}},
                        ],
                        "responses": {"200": {"description": "Usage and quota report"}},
                    }
                },
                "/api/pro/v1/onboarding": {
                    "get": {"security": security, "summary": "Authenticated Pro integration self-diagnostic",
                            "responses": {"200": {"description": "Pro onboarding checklist"}}}
                },
                "/api/pro/v1/funds": {
                    "get": {"security": security, "summary": "List funds with AUM series and quality flags",
                            "responses": {"200": {"description": "Fund list"}}}
                },
                "/api/pro/v1/fund/{cik}": {
                    "get": {
                        "security": security,
                        "summary": "Get a fund portfolio, filing metadata, moves, and quality flags",
                        "parameters": [
                            {"name": "cik", "in": "path", "required": True,
                             "schema": {"type": "string", "pattern": "^[0-9]{1,12}$"}},
                            {"name": "basis", "in": "query", "required": False,
                             "schema": {"type": "string", "format": "date"}},
                            {"name": "include_holds", "in": "query", "required": False,
                             "schema": {"type": "boolean", "default": True}},
                            {"name": "limit_positions", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 1000}},
                            {"name": "limit_moves", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 2000}},
                        ],
                        "responses": {"200": {"description": "Fund detail"}, "404": {"description": "Fund not found"}},
                    }
                },
                "/api/pro/v1/data-quality": {
                    "get": {
                        "security": security,
                        "summary": "Get the data-quality report",
                        "parameters": [
                            {"name": "threshold", "in": "query", "schema": {"type": "number", "default": 100}},
                            {"name": "limit", "in": "query", "schema": {"type": "integer", "default": 100}},
                        ],
                        "responses": {"200": {"description": "Quality report"}},
                    }
                },
                "/api/pro/v1/watchlist": {
                    "get": {
                        "security": security,
                        "summary": "Stateless watchlist trigger feed from trusted ticker flow",
                        "parameters": [
                            {"name": "tickers", "in": "query", "required": True,
                             "schema": {"type": "string"}},
                        ],
                        "responses": {"200": {"description": "Watchlist trigger feed"}},
                    }
                },
                "/api/pro/v1/watchlist/discover": {
                    "get": {
                        "security": security,
                        "summary": "Automatic trusted 13F watchlist discovery feed",
                        "parameters": [
                            {"name": "limit", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100,
                                        "default": 50}},
                            {"name": "action", "in": "query", "required": False,
                             "schema": {"type": "string", "description": "Comma-separated alert, watch, monitor, blocked"}},
                            {"name": "min_score", "in": "query", "required": False,
                             "schema": {"type": "number", "minimum": 0, "maximum": 100}},
                            {"name": "move", "in": "query", "required": False,
                             "schema": {"type": "string", "description": "Comma-separated NEW, ADD, TRIM, EXIT"}},
                            {"name": "min_holders", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100}},
                            {"name": "min_buyers", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100}},
                            {"name": "max_13f_value_usd", "in": "query", "required": False,
                             "schema": {"type": "number", "minimum": 0}},
                            {"name": "exclude_mega_cap", "in": "query", "required": False,
                             "schema": {"type": "boolean", "description": "Uses aggregated latest 13F value as a proxy, not market cap"}},
                        ],
                        "responses": {"200": {"description": "Ranked discovery watchlist"}},
                    }
                },
                "/api/pro/v1/workspace/overview": {
                    "get": {
                        "security": security,
                        "summary": "Workspace dashboard summary for the authenticated API key",
                        "responses": {"200": {"description": "Workspace overview"}},
                    },
                },
                "/api/pro/v1/workspace/export": {
                    "get": {
                        "security": security,
                        "summary": "Export bounded workspace watchlists, alerts and latest snapshots",
                        "parameters": [
                            {"name": "format", "in": "query", "required": False,
                             "schema": {"type": "string", "enum": ["json", "csv"], "default": "json"}},
                            {"name": "include_signals", "in": "query", "required": False,
                             "schema": {"type": "boolean", "default": False}},
                        ],
                        "responses": {
                            "200": {"description": "Workspace export"},
                            "400": {"description": "Invalid export format"},
                        },
                    },
                },
                "/api/pro/v1/workspace/report": {
                    "get": {
                        "security": security,
                        "summary": "Human-readable deterministic workspace report",
                        "parameters": [
                            {"name": "watchlist_id", "in": "query", "required": False,
                             "schema": {"type": "string"}},
                        ],
                        "responses": {
                            "200": {"description": "Workspace report"},
                            "404": {"description": "Watchlist not found"},
                        },
                    },
                },
                "/api/pro/v1/workspace/activity": {
                    "get": {
                        "security": security,
                        "summary": "List bounded workspace activity events",
                        "parameters": [
                            {"name": "limit", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100,
                                        "default": 50}},
                            {"name": "event_type", "in": "query", "required": False,
                             "schema": {"type": "string"}},
                            {"name": "entity_type", "in": "query", "required": False,
                             "schema": {"type": "string"}},
                        ],
                        "responses": {"200": {"description": "Workspace activity feed"}},
                    },
                },
                "/api/pro/v1/workspace/alerts": {
                    "get": {
                        "security": security,
                        "summary": "List saved workspace alerts",
                        "parameters": [
                            {"name": "status", "in": "query", "required": False,
                             "schema": {"type": "string", "enum": ["open", "acknowledged", "dismissed", "resolved", "invalidated", "all"],
                                        "default": "open"}},
                            {"name": "limit", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100,
                                        "default": 50}},
                            {"name": "watchlist_id", "in": "query", "required": False,
                             "schema": {"type": "string"}},
                        ],
                        "responses": {"200": {"description": "Workspace alert inbox"}},
                    },
                },
                "/api/pro/v1/workspace/alerts/{alert_id}": {
                    "patch": {
                        "security": security,
                        "summary": "Update a workspace alert status",
                        "parameters": [{"name": "alert_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Workspace alert updated"},
                                      "409": {"description": "Inactive signal; take a new snapshot to reassess"},
                                      "404": {"description": "Not found"}},
                    },
                },
                "/api/pro/v1/workspace/watchlists": {
                    "get": {
                        "security": security,
                        "summary": "List saved workspace watchlists",
                        "responses": {"200": {"description": "Saved watchlists"}},
                    },
                    "post": {
                        "security": security,
                        "summary": "Create a saved workspace watchlist",
                        "responses": {"201": {"description": "Saved watchlist created"},
                                      "400": {"description": "Invalid watchlist payload"}},
                    },
                },
                "/api/pro/v1/workspace/watchlists/{watchlist_id}": {
                    "get": {
                        "security": security,
                        "summary": "Get a saved workspace watchlist",
                        "parameters": [{"name": "watchlist_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Saved watchlist"},
                                      "404": {"description": "Not found"}},
                    },
                    "put": {
                        "security": security,
                        "summary": "Replace a saved workspace watchlist",
                        "parameters": [{"name": "watchlist_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Saved watchlist updated"},
                                      "404": {"description": "Not found"}},
                    },
                    "delete": {
                        "security": security,
                        "summary": "Delete a saved workspace watchlist",
                        "parameters": [{"name": "watchlist_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Saved watchlist deleted"},
                                      "404": {"description": "Not found"}},
                    },
                },
                "/api/pro/v1/workspace/watchlists/{watchlist_id}/delete": {
                    "post": {
                        "security": security,
                        "summary": "Delete a saved workspace watchlist using POST for strict edge proxies",
                        "parameters": [{"name": "watchlist_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Saved watchlist deleted"},
                                      "404": {"description": "Not found"}},
                    },
                },
                "/api/pro/v1/workspace/watchlists/{watchlist_id}/preview": {
                    "get": {
                        "security": security,
                        "summary": "Preview ticker-flow triggers for a saved workspace watchlist",
                        "parameters": [{"name": "watchlist_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Saved watchlist trigger preview"},
                                      "404": {"description": "Not found"}},
                    },
                },
                "/api/pro/v1/workspace/watchlists/{watchlist_id}/signals": {
                    "get": {
                        "security": security,
                        "summary": "Apply saved filters to a saved workspace watchlist",
                        "parameters": [{"name": "watchlist_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Filtered saved watchlist signals"},
                                      "404": {"description": "Not found"}},
                    },
                },
                "/api/pro/v1/workspace/watchlists/{watchlist_id}/signals/snapshot": {
                    "post": {
                        "security": security,
                        "summary": "Persist a point-in-time saved watchlist signal snapshot",
                        "parameters": [{"name": "watchlist_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"201": {"description": "Saved watchlist signal snapshot"},
                                      "404": {"description": "Not found"}},
                    },
                },
                "/api/pro/v1/workspace/watchlists/{watchlist_id}/signals/history": {
                    "get": {
                        "security": security,
                        "summary": "List bounded saved watchlist signal snapshots",
                        "parameters": [
                            {"name": "watchlist_id", "in": "path", "required": True,
                             "schema": {"type": "string"}},
                            {"name": "limit", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 100,
                                        "default": 20}},
                            {"name": "include_signals", "in": "query", "required": False,
                             "schema": {"type": "boolean", "default": False}},
                        ],
                        "responses": {"200": {"description": "Saved watchlist signal history"},
                                      "404": {"description": "Not found"}},
                    },
                },
                "/api/pro/v1/admin/health": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only Pro control-plane health and usage summary",
                        "responses": {"200": {"description": "Pro admin health"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                },
                "/api/pro/v1/admin/keys": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only Pro API key list without token material",
                        "responses": {"200": {"description": "Pro key list"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                    "post": {
                        "security": security,
                        "summary": "Create a scoped non-admin Pro API key; token is returned once",
                        "responses": {"201": {"description": "Created Pro key"},
                                      "400": {"description": "Invalid key request"},
                                      "403": {"description": "Requires admin:write"}},
                    },
                },
                "/api/pro/v1/admin/keys/{key_id}/revoke": {
                    "post": {
                        "security": security,
                        "summary": "Revoke a Pro API key while preserving audit history",
                        "parameters": [{"name": "key_id", "in": "path", "required": True,
                                        "schema": {"type": "string"}}],
                        "responses": {"200": {"description": "Revoked Pro key"},
                                      "400": {"description": "Invalid revoke request"},
                                      "403": {"description": "Requires admin:write"},
                                      "404": {"description": "Not found or already revoked"}},
                    },
                },
                "/api/pro/v1/admin/ops": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only read-only commercial ops readiness monitor",
                        "responses": {"200": {"description": "Pro ops readiness report"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                },
                "/api/pro/v1/admin/pilot-fulfillment": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only pilot key issuance checklist and CLI runbook",
                        "responses": {"200": {"description": "Pilot fulfillment runbook"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                },
                "/api/pro/v1/admin/buyer-handoff": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only customer handoff pack without token material",
                        "responses": {"200": {"description": "Buyer handoff pack"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                },
                "/api/pro/v1/admin/release-readiness": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only go/no-go pack for controlled pilot release",
                        "parameters": [
                            {"name": "key_id", "in": "query", "required": False,
                             "schema": {"type": "string"}},
                            {"name": "days", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 30,
                                        "default": 7}},
                        ],
                        "responses": {"200": {"description": "Release readiness decision pack"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                },
                "/api/pro/v1/admin/pilot-closeout": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only bounded pilot closeout report",
                        "parameters": [
                            {"name": "key_id", "in": "query", "required": False,
                             "schema": {"type": "string"}},
                            {"name": "days", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 30,
                                        "default": 7}},
                        ],
                        "responses": {"200": {"description": "Pilot closeout report"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                },
                "/api/pro/v1/admin/pilot-renewal": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only pilot renewal or expansion recommendation",
                        "parameters": [
                            {"name": "key_id", "in": "query", "required": False,
                             "schema": {"type": "string"}},
                            {"name": "days", "in": "query", "required": False,
                             "schema": {"type": "integer", "minimum": 1, "maximum": 30,
                                        "default": 7}},
                        ],
                        "responses": {"200": {"description": "Pilot renewal recommendation"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                },
                "/api/pro/v1/admin/pilot-request-assist": {
                    "get": {
                        "security": security,
                        "summary": "Admin-only stateless pilot request assistant template",
                        "responses": {"200": {"description": "Pilot request assistant template"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                    "post": {
                        "security": security,
                        "summary": "Transform a pilot request note into an operator checklist without storing it",
                        "responses": {"200": {"description": "Pilot request operator checklist"},
                                      "403": {"description": "Insufficient scope"}},
                    },
                },
                "/api/pro/v1/openapi.json": {
                    "get": {"summary": "OpenAPI document for the Pro API",
                            "responses": {"200": {"description": "OpenAPI JSON"}}}
                },
            },
        }

    def client_ip() -> str:
        xff = request.headers.get("X-Forwarded-For", "")
        if xff:
            # Apache is the trusted reverse proxy; use the last hop it appends,
            # not the first client-supplied value.
            return xff.split(",")[-1].strip() or "?"
        return request.remote_addr or "?"

    def bearer_token() -> str:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth.split(" ", 1)[1].strip()
        return request.headers.get("X-13FLOW-Key", "").strip()

    def _admin_pbkdf2_hash() -> str:
        return os.environ.get("SMARTMONEY_ADMIN_PASSWORD_PBKDF2", "").strip()

    def _admin_auth_user() -> str:
        return os.environ.get("SMARTMONEY_ADMIN_PANEL_USER", "admin").strip() or "admin"

    def _admin_session_seconds() -> int:
        return _env_int("SMARTMONEY_ADMIN_SESSION_SECONDS", 1800, 300, 43200)

    def _admin_auth_configured() -> bool:
        return bool(admin_session_secret and _admin_pbkdf2_hash())

    def _admin_verify_pbkdf2(password: str, encoded: str) -> bool:
        try:
            algo, iterations_s, salt_hex, digest_hex = str(encoded).split("$", 3)
            if algo != "pbkdf2-sha256":
                return False
            iterations = int(iterations_s)
            if iterations < 200_000 or iterations > 2_000_000:
                return False
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(digest_hex)
            if len(salt) < 16 or len(expected) != hashlib.sha256().digest_size:
                return False
        except (TypeError, ValueError):
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
        return hmac.compare_digest(actual, expected)

    def _admin_verify_password(password: str) -> bool:
        pbkdf2_hash = _admin_pbkdf2_hash()
        return bool(pbkdf2_hash and _admin_verify_pbkdf2(password or "", pbkdf2_hash))

    def _admin_totp_secret() -> str:
        return os.environ.get("SMARTMONEY_ADMIN_TOTP_SECRET", "").strip().replace(" ", "")

    def _admin_totp_required() -> bool:
        return _truthy(os.environ.get("SMARTMONEY_ADMIN_TOTP_REQUIRED"))

    def _admin_totp_code(secret: str, for_time: Optional[int] = None) -> str:
        padded = secret.upper() + "=" * ((8 - len(secret) % 8) % 8)
        key = base64.b32decode(padded, casefold=True)
        counter = int((for_time if for_time is not None else time.time()) // 30)
        msg = struct.pack(">Q", counter)
        digest = hmac.new(key, msg, hashlib.sha1).digest()
        offset = digest[-1] & 0x0F
        code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
        return str(code % 1_000_000).zfill(6)

    def _admin_verify_totp(code: str) -> bool:
        if not _admin_totp_required():
            return True
        secret = _admin_totp_secret()
        if not secret or not re.fullmatch(r"\d{6}", str(code or "").strip()):
            return False
        value = str(code or "").strip()
        now = int(time.time())
        try:
            return any(hmac.compare_digest(value, _admin_totp_code(secret, now + (step * 30)))
                       for step in (-1, 0, 1))
        except (binascii.Error, ValueError):
            return False

    def _admin_session_active() -> bool:
        if not _admin_auth_configured():
            return False
        user = session.get("admin_user")
        last_seen = int(session.get("admin_last_seen") or 0)
        if user != _admin_auth_user() or not last_seen:
            return False
        if int(time.time()) - last_seen > _admin_session_seconds():
            session.clear()
            return False
        session["admin_last_seen"] = int(time.time())
        session.modified = True
        return True

    def _admin_csrf_token() -> str:
        token = session.get("admin_csrf")
        if not token:
            token = secrets.token_urlsafe(32)
            session["admin_csrf"] = token
        return token

    def _admin_login_required_response():
        resp = redirect(url_for("static_pro_admin_login"))
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def _admin_login_blocked(ip: str) -> bool:
        now = int(time.time())
        failures = [ts for ts in admin_login_failures.get(ip, []) if now - ts <= 600]
        admin_login_failures[ip] = failures
        return len(failures) >= 5

    def _admin_record_login_failure(ip: str) -> None:
        now = int(time.time())
        failures = [ts for ts in admin_login_failures.get(ip, []) if now - ts <= 600]
        failures.append(now)
        admin_login_failures[ip] = failures[-10:]

    def _admin_clear_login_failures(ip: str) -> None:
        admin_login_failures.pop(ip, None)

    def admin_panel_required(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            if not _admin_auth_configured():
                abort(404)
            if not _admin_session_active():
                return _admin_login_required_response()
            return fn(*args, **kwargs)
        return wrapper

    def pro_required(scope: str):
        def deco(fn):
            @functools.wraps(fn)
            def wrapper(*args, **kwargs):
                ps = ProAPIStore(pro_db_path)
                key_id = None
                status = 500
                try:
                    key = ps.authenticate(bearer_token(), scope)
                    key_id = key.key_id
                    request.pro_api_key = key
                    resp = make_response(fn(*args, **kwargs))
                    status = resp.status_code
                    return resp
                except APIRateLimited as e:
                    status = e.status_code
                    resp = jsonify({"error": e.code})
                    resp.status_code = e.status_code
                    resp.headers["Retry-After"] = str(e.retry_after)
                    return resp
                except APIKeyError as e:
                    status = e.status_code
                    resp = jsonify({"error": e.code})
                    resp.status_code = e.status_code
                    if e.status_code == 401:
                        resp.headers["WWW-Authenticate"] = 'Bearer realm="13flow-pro"'
                    return resp
                finally:
                    try:
                        ps.audit(key_id, request.method, request.path, status,
                                 client_ip(), request.headers.get("User-Agent", ""))
                    finally:
                        ps.close()
            return wrapper
        return deco

    @app.after_request
    def _security_headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers.setdefault("Cache-Control", "no-store")
        if request.path.startswith("/api/pro/v1/"):
            resp.headers["Cache-Control"] = "private, no-store, max-age=0"
            resp.headers["Pragma"] = "no-cache"
            resp.headers["Expires"] = "0"
            resp.vary.add("Authorization")
            resp.vary.add("X-13FLOW-Key")
        # Strict default CSP for non-HTML (JSON/errors). HTML routes set their own nonce policy.
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        return resp

    @app.errorhandler(HTTPException)
    def _json_http_error(e):
        # Uniform JSON errors; never leak internals or HTML error pages.
        return jsonify({"error": (e.name or "error").lower().replace(" ", "_")}), e.code

    @app.errorhandler(Exception)
    def _json_unhandled(e):
        app.logger.exception("unhandled error")
        return jsonify({"error": "internal_error"}), 500

    # ---- fund cards -----------------------------------------------------
    @app.get("/api/funds")
    def funds():
        s = store()
        try:
            active = _public_active_ciks(s)
            rows = _fund_rows(s, active)
            timelines = s.fund_value_timelines(active)
            out = []
            for r in rows:
                cik = r["cik"]
                series = timelines[cik]
                latest = series[-1] if series else None
                out.append({
                    "cik": cik, "label": r["label"], "manager": r["manager"],
                    "latest_quarter": latest["report_date"] if latest else None,
                    "n_quarters": len(series),
                    "aum": latest["total_value"] if latest else None,
                    "n_positions": latest["n_positions"] if latest else None,
                    "aum_series": [{"q": x["report_date"], "aum": x["total_value"]} for x in series],
                })
            return jsonify(out)
        finally:
            s.close()

    @app.get("/api/events/filings")
    def filing_events_ep():
        from .filing_events import read
        after = clean_int(request.args.get("after"), 0, 0, 2**63 - 1)
        limit = clean_int(request.args.get("limit"), 100, 1, 200)
        cik = clean_cik(request.args["cik"]) if "cik" in request.args else None
        if cik is not None and (not re.fullmatch(r"[0-9]{10}", cik) or int(cik) == 0):
            from werkzeug.exceptions import BadRequest
            raise BadRequest("invalid CIK")
        # This route must never initialize or append the journal on a GET.
        with Store(db_path, read_only=True) as s:
            payload = read(s.conn, after=after, limit=limit, cik=cik,
                           active_ciks=_public_active_ciks(s))
        payload["generated_at"] = _now_iso()
        payload["producer_revision"] = _git_sha()
        return jsonify(payload)

    # ---- fund detail ----------------------------------------------------
    @app.get("/api/fund/<cik>")
    def fund(cik):
        cik = clean_cik(cik)
        basis = request.args.get("basis") or None
        do_value = request.args.get("value") in ("1", "true", "yes")
        s = store()
        try:
            pf = s.load_portfolio(cik, basis)
            if pf is None:
                return jsonify({"error": "not found"}), 404
            frow = s.fund_row(cik) or {}
            prev_q = s.previous_quarter(cik, pf.report_date)
            prev = s.load_portfolio(cik, prev_q) if prev_q else Portfolio(
                cik=cik, fund_label=pf.fund_label, report_date="", form="")
            rep = diff_portfolios(prev, pf)

            positions = sorted(pf.positions.values(), key=lambda p: p.value_usd, reverse=True)
            pos_json = [{
                "cusip": p.cusip, "ticker": p.ticker, "issuer": p.issuer,
                "put_call": p.put_call, "shares": p.shares,
                "value": p.value_usd, "weight": p.weight,
            } for p in positions]

            moves = {}
            for mv in (Move.NEW, Move.EXIT, Move.ADD, Move.TRIM):
                moves[mv.value] = [{
                    "ticker": c.ticker, "issuer": c.issuer, "put_call": c.put_call,
                    "value": (c.curr_value if mv != Move.EXIT else c.prev_value),
                    "pct": c.share_change_pct,
                } for c in rep.by_move(mv)[:50]]

            conviction = {}
            for p in positions[:8]:
                if p.put_call:
                    continue
                tl = s.conviction_timeline(cik, p.cusip)
                if len(tl) > 1:
                    conviction[p.cusip] = {
                        "ticker": p.ticker, "issuer": p.issuer,
                        "series": [{"q": t["report_date"], "weight": t["weight"],
                                    "value": t["value_usd"]} for t in tl],
                    }

            payload = {
                "cik": cik, "label": pf.fund_label, "manager": frow.get("manager"),
                "report_date": pf.report_date, "prev_report_date": prev_q,
                "form": pf.form, "aum": pf.total_value, "n_positions": len(pf.positions),
                "quarters": s.quarters(cik),
                "positions": pos_json, "moves": moves, "conviction": conviction,
                "moves_status": rep.status,
                "composition_status": pf.composition_status,
                "source_accessions": pf.source_accessions,
            }

            if do_value and provider is not None:
                vp = value_portfolio(pf, provider)
                vmap = {(p.cusip, p.put_call): p for p in vp.positions}
                for pj in pos_json:
                    vpos = vmap.get((pj["cusip"], pj["put_call"]))
                    if vpos:
                        pj["current_value"] = vpos.current_value
                        pj["current_weight"] = vpos.current_weight
                        pj["pnl_pct"] = vpos.pnl_pct
                        pj["reconcile"] = vpos.reconcile_ratio
                        pj["status"] = vpos.status
                payload["valuation"] = {
                    "basis_date": vp.basis_date, "current_total": vp.current_total,
                    "pnl_abs": vp.pnl_abs, "pnl_pct": vp.pnl_pct,
                }
            return jsonify(payload)
        finally:
            s.close()

    # ---- consensus ------------------------------------------------------
    @app.get("/api/consensus/holdings")
    def consensus_holdings():
        date = request.args.get("date")
        min_funds = clean_int(request.args.get("min_funds"), 3, 1, 50)
        s = store()
        try:
            trusted, gate = _trusted_active_ciks(s)
            date = date or gate["current_quarter"]
            return jsonify({
                "date": date,
                "rows": s.consensus_holdings(date, min_funds, trusted),
            })
        finally:
            s.close()

    @app.get("/api/consensus/buys")
    def consensus_buys():
        date = request.args.get("date")
        min_funds = clean_int(request.args.get("min_funds"), 3, 1, 50)
        s = store()
        try:
            trusted, gate = _trusted_active_ciks(s)
            date = date or gate["current_quarter"]
            ciks = list(trusted)
            rows = consensus_moves(s, ciks, date, min_funds=min_funds)
            return jsonify({"date": date, "rows": [{
                "cusip": m.cusip, "ticker": m.ticker, "issuer": m.issuer,
                "n_funds": m.n_funds, "funds": m.funds, "moves": m.moves,
            } for m in rows]})
        finally:
            s.close()

    # ---- compare --------------------------------------------------------
    @app.get("/api/compare")
    def compare():
        raw = [c for c in (request.args.get("ciks", "").split(",")) if c][:12]  # cap fan-out
        try:
            ciks = [clean_cik(c) for c in raw]
        except Exception:
            from werkzeug.exceptions import BadRequest
            raise BadRequest("invalid CIK in list")
        date = request.args.get("date") or None
        s = store()
        try:
            funds_meta, totals = [], {}
            pfs = {}
            for cik in ciks:
                pf = s.load_portfolio(cik, date)
                if pf is None:
                    continue
                pfs[cik] = pf
                funds_meta.append({"cik": cik, "label": pf.fund_label,
                                   "report_date": pf.report_date})
                for p in pf.positions.values():
                    if p.put_call:
                        continue
                    totals[p.cusip] = totals.get(p.cusip, 0.0) + p.value_usd
            top = sorted(totals, key=totals.get, reverse=True)[:40]
            rows = []
            for cusip in top:
                ref = None
                cells = {}
                for cik, pf in pfs.items():
                    pos = pf.positions.get((cusip, ""))
                    if pos:
                        ref = ref or pos
                        cells[cik] = {"weight": pos.weight, "value": pos.value_usd}
                rows.append({"cusip": cusip, "ticker": ref.ticker if ref else None,
                             "issuer": ref.issuer if ref else cusip,
                             "n_funds": len(cells), "cells": cells})
            rows.sort(key=lambda r: (r["n_funds"], len(r["cells"])), reverse=True)
            return jsonify({"funds": funds_meta, "rows": rows})
        finally:
            s.close()

    # These features are user-scoped/mutating and only exist in the full build.
    @app.get("/api/coverage")
    def coverage_ep():
        date = request.args.get("date") or None
        s = store()
        try:
            active = _public_active_ciks(s)
            return jsonify({"coverage": s.coverage(date, active),
                            "tail": s.unresolved_holdings(date, active)[:25]})
        finally:
            s.close()

    @app.get("/api/data-quality")
    def data_quality_ep():
        threshold = clean_float(request.args.get("threshold"), 100.0, 2.0, 10000.0)
        limit = clean_int(request.args.get("limit"), 100, 1, 500)
        s = store()
        try:
            report = data_quality_report(
                s, aum_jump_threshold=threshold, limit=limit,
                active_ciks=_public_active_ciks(s), include_gate=True,
            )
            return jsonify(report)
        finally:
            s.close()

    @app.get("/api/openapi.json")
    def public_openapi_ep():
        return jsonify(public_openapi_doc())

    @app.get("/api/agent-stats")
    def agent_stats_ep():
        """Bounded loopback proxy for local/dev runs; Apache bypasses it in production."""
        connection = http.client.HTTPConnection("127.0.0.1", 8849, timeout=2)
        try:
            connection.request("GET", "/stats", headers={"Host": "localhost", "Accept": "application/json"})
            upstream = connection.getresponse()
            content_type = str(upstream.getheader("Content-Type") or "").lower()
            declared = upstream.getheader("Content-Length")
            if declared and (not declared.isdigit() or int(declared) > 1024 * 1024):
                raise ValueError("invalid MCP statistics length")
            raw = upstream.read(1024 * 1024 + 1)
            if upstream.status != 200 or len(raw) > 1024 * 1024 or "application/json" not in content_type:
                raise ValueError("invalid MCP statistics response")
            payload = json.loads(raw)
            privacy = payload.get("privacy") if isinstance(payload, dict) else None
            if (
                not isinstance(payload, dict)
                or payload.get("schema_version") != "agent_stats_v1"
                or not isinstance(payload.get("daily"), list)
                or not isinstance(payload.get("windows"), dict)
                or not isinstance(payload.get("server"), dict)
                or not isinstance(payload.get("retention_days"), int)
                or isinstance(payload.get("retention_days"), bool)
                or not 7 <= payload.get("retention_days") <= 90
                or not isinstance(privacy, dict)
                or privacy.get("aggregate_only") is not True
                or privacy.get("stores_ip_addresses") is not False
                or privacy.get("stores_user_agents") is not False
                or privacy.get("stores_client_versions") is not False
                or privacy.get("stores_arguments_prompts_or_responses") is not False
                or privacy.get("initializations_are_not_unique_users") is not True
            ):
                raise ValueError("invalid MCP statistics privacy contract")
            response = jsonify(payload)
            response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=300"
            return response
        except (OSError, TimeoutError, ValueError, json.JSONDecodeError, http.client.HTTPException):
            return jsonify({
                "error": "agent statistics unavailable",
                "source": "13flow-mcp-loopback",
            }), 503
        finally:
            connection.close()

    def _mcp_tools() -> list[dict]:
        return [
            {
                "name": "funds.list",
                "description": "List tracked funds with latest quarter and AUM.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "product.status",
                "description": "Return go-to-market readiness, offer boundary and validation proof state.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "pro.offer",
                "description": "Return Pro API packaging, limits and onboarding runbook.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "funds.get",
                "description": "Get one fund portfolio by CIK.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"cik": {"type": "string"}},
                    "required": ["cik"],
                },
            },
            {
                "name": "stocks.get",
                "description": "Get ticker flow intelligence: latest holders, quarter moves, score and data confidence.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"ticker": {"type": "string"}},
                    "required": ["ticker"],
                },
            },
            {
                "name": "watchlist.preview",
                "description": "Preview automatic watchlist triggers from trusted ticker flow for up to 25 tickers.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"tickers": {"type": "array", "items": {"type": "string"}}},
                    "required": ["tickers"],
                },
            },
            {
                "name": "watchlist.discover",
                "description": "Discover ranked watchlist candidates from the latest trusted 13F universe.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                        "action": {"type": "string", "description": "Comma-separated alert, watch, monitor, blocked"},
                        "min_score": {"type": "number", "minimum": 0, "maximum": 100},
                        "move": {"type": "string", "description": "Comma-separated NEW, ADD, TRIM, EXIT"},
                        "min_holders": {"type": "integer", "minimum": 1, "maximum": 100},
                        "min_buyers": {"type": "integer", "minimum": 1, "maximum": 100},
                        "max_13f_value_usd": {"type": "number", "minimum": 0},
                        "exclude_mega_cap": {"type": "boolean"},
                    },
                },
            },
            {
                "name": "signals.history",
                "description": "Read append-only Confluence signal revisions.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "ticker": {"type": "string"},
                        "window": {"type": "integer", "minimum": 7, "maximum": 365},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                    },
                },
            },
            {
                "name": "methodology.confluence_v1",
                "description": "Return the frozen Confluence v1 methodology contract.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "data_quality.get",
                "description": "Return read-only data-quality summary and warnings.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "threshold": {"type": "number", "default": 100},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 500},
                    },
                },
            },
        ]

    def _stock_positions(s: Store, tickers: list[str], gate: dict):
        """Read just the requested ordinary shares, including exits and amendments."""
        latest = gate["current_quarter"]
        trusted = gate["trusted_ciks"]
        current, previous, positions = {}, {}, {}
        holders = {ticker: [] for ticker in tickers}
        if not trusted or not latest:
            return current, previous, positions, holders

        # Select filings independently of the ticker: an exit still needs its
        # current filing, and a fund may have skipped the preceding quarter.
        filings = {}
        for row in s.conn.execute(
            f"""SELECT f.*, fn.label FROM latest_filings lf
                JOIN portfolio_filings f ON f.accession=lf.accession
                JOIN funds fn ON fn.cik=lf.cik
                WHERE lf.cik IN ({_placeholders(trusted)})
                  AND (lf.report_date=? OR lf.report_date=(
                      SELECT MAX(report_date) FROM filings
                      WHERE cik=lf.cik AND report_date<?))""",
            (*trusted, latest, latest),
        ):
            filing = dict(row)
            filings[row["accession"]] = filing
            period = current if row["report_date"] == latest else previous
            period[row["cik"]] = filing
        if filings:
            for row in s.conn.execute(
                f"""SELECT accession, cusip, ticker, issuer, title_of_class,
                           value_usd, shares, weight
                    FROM portfolio_holdings
                    WHERE accession IN ({_placeholders(filings)}) AND put_call=''
                      AND UPPER(ticker) IN ({_placeholders(tickers)})
                    ORDER BY accession, cusip""",
                (*filings, *tickers),
            ):
                ticker = row["ticker"].upper()
                filing = filings[row["accession"]]
                # All CUSIPs count as holders. As in load_portfolio, the first
                # matching ordinary-share position drives each fund's move.
                positions.setdefault((row["accession"], ticker), row)
                if filing["report_date"] == latest:
                    holders[ticker].append({
                        **{k: filing[k] for k in ("label", "cik", "report_date", "filing_date",
                                                 "form", "n_positions", "composition_status")},
                        **row,
                    })
        for rows in holders.values():
            rows.sort(key=lambda r: (-r["value_usd"], r["cik"], r["cusip"]))
        return current, previous, positions, holders

    def _stock_move(prev_pos, curr_pos) -> str:
        if curr_pos is not None and prev_pos is None:
            return Move.NEW.value
        if curr_pos is None and prev_pos is not None:
            return Move.EXIT.value
        if curr_pos is None or prev_pos is None:
            return "NONE"
        prev_shares = float(prev_pos["shares"] or 0)
        curr_shares = float(curr_pos["shares"] or 0)
        if prev_shares <= 0:
            return Move.NEW.value if curr_shares > 0 else Move.HOLD.value
        change = (curr_shares - prev_shares) / prev_shares
        if change > 0.005:
            return Move.ADD.value
        if change < -0.005:
            return Move.TRIM.value
        return Move.HOLD.value

    def _stock_confidence_status(holders: list[dict], movements: list[dict],
                                 quality_flags: list[dict]) -> dict:
        reasons: list[str] = []
        status = "ok"
        if not holders:
            status = "thin"
            reasons.append("No active-registry holder in the latest selected 13F quarter.")
        if quality_flags:
            status = "review"
            reasons.append("At least one involved fund has an active data-quality warning.")
        partials = [h for h in holders if h.get("composition_status", "complete") != "complete"]
        if partials:
            status = "review"
            reasons.append("One or more holder rows have an incomplete amendment chain.")
        if not reasons:
            reasons.append("Latest holders come from active-registry 13F rows with no ticker-level quality warning.")
        return {
            "status": status,
            "reasons": reasons,
            "quality_flag_count": len(quality_flags),
            "movement_count": len([m for m in movements if m["move"] != "NONE"]),
        }

    def _stock_score(summary: dict, confidence: dict) -> dict:
        holders = int(summary.get("holder_count") or 0)
        buyers = int(summary.get("buyers_count") or 0)
        new_positions = int(summary.get("new_positions") or 0)
        conviction = int(summary.get("conviction_funds") or 0)
        avg_weight = float(summary.get("avg_weight_pct") or 0.0)
        raw = (
            min(holders, 8) * 6
            + min(buyers, 5) * 10
            + min(new_positions, 4) * 8
            + min(conviction, 5) * 7
            + min(avg_weight, 8.0) * 2.0
        )
        penalty = 15 if confidence["status"] == "review" else (6 if confidence["status"] == "thin" else 0)
        score = max(0.0, min(100.0, raw - penalty))
        return {
            "score": round(score, 1),
            "version": "ticker_flow_v1",
            "interpretation": "ordinal research screen, not a probability or price target",
            "components": {
                "holders": holders,
                "buyers": buyers,
                "new_positions": new_positions,
                "conviction_funds": conviction,
                "avg_weight_pct": round(avg_weight, 4),
                "data_quality_penalty": penalty,
            },
        }

    def _stock_payload(ticker: str) -> dict:
        t = (ticker or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9.\-]{1,12}", t):
            from werkzeug.exceptions import BadRequest
            raise BadRequest("invalid ticker")
        return _stock_payloads([t])[0]

    def _stock_payloads(tickers: list[str]) -> list[dict]:
        # One snapshot and one quality decision for the entire validated watchlist.
        with store() as s:
            s.conn.execute("BEGIN")
            active = _public_active_ciks(s)
            quality = data_quality_report(s, limit=500, active_ciks=active, include_gate=True)
            gate = quality["quality_gate"]
            latest = gate["current_quarter"]
            current, previous, positions, holders = _stock_positions(s, tickers, gate)
            # Excluded holders affect confidence, never values or movements. The
            # exclusion window uses the dataset's prior date, not each fund's.
            excluded = gate["excluded_ciks"]
            affected_by_ticker = {t: set() for t in tickers}
            if excluded:
                for row in s.conn.execute(
                    f"""WITH selected AS (
                            SELECT cik, accession FROM latest_filings
                            WHERE cik IN ({_placeholders(excluded)})
                              AND report_date IN (?, (SELECT MAX(report_date) FROM filings WHERE report_date<?))
                        )
                        SELECT DISTINCT lf.cik, UPPER(h.ticker) AS ticker FROM selected lf
                        JOIN portfolio_holdings h ON h.accession=lf.accession
                        WHERE h.accession IN (SELECT accession FROM selected)
                          AND UPPER(h.ticker) IN ({_placeholders(tickers)}) AND h.put_call=''""",
                    (*excluded, latest, latest, *tickers),
                ):
                    affected_by_ticker[row["ticker"]].add(row["cik"])

        excluded_funds = [d for d in gate["funds"] if not d["signal_eligible"]]
        trusted = sorted(gate["trusted_ciks"])
        results = []
        for t in tickers:
            rows = holders[t]
            movements: list[dict] = []
            for cik in trusted:
                filing = current.get(cik)
                prev = previous.get(cik)
                curr_pos = positions.get((filing["accession"], t)) if filing else None
                prev_pos = positions.get((prev["accession"], t)) if prev else None
                if curr_pos is None and prev_pos is None:
                    continue
                move = _stock_move(prev_pos, curr_pos)
                movements.append({
                    "cik": cik,
                    "label": (filing or prev)["label"],
                    "move": move,
                    "previous_quarter": prev["report_date"] if prev else None,
                    "current_quarter": latest,
                    "prev_value_usd": prev_pos["value_usd"] if prev_pos is not None else 0.0,
                    "curr_value_usd": curr_pos["value_usd"] if curr_pos is not None else 0.0,
                    "prev_shares": prev_pos["shares"] if prev_pos is not None else 0.0,
                    "curr_shares": curr_pos["shares"] if curr_pos is not None else 0.0,
                    "curr_weight": curr_pos["weight"] if curr_pos is not None else 0.0,
                    "filing": filing_payload(filing),
                    "sec_filing_url": (
                        sec_accession_url(cik, filing["accession"])
                        if filing and filing.get("accession") else None
                    ),
                })
            movements.sort(
                key=lambda m: (
                    m["move"] not in (Move.NEW.value, Move.ADD.value),
                    -float(m["curr_value_usd"] or m["prev_value_usd"] or 0),
                    m["label"],
                )
            )

            affected = affected_by_ticker[t]
            involved_ciks = {m["cik"] for m in movements} | affected
            quality_flags: list[dict] = []
            for decision in gate.get("funds", []):
                if decision["cik"] in affected:
                    quality_flags.append({"type": "excluded_holder", "fund": {
                        "cik": decision["cik"], "label": decision["label"]},
                        "reasons": decision["reasons"]})
            for bucket in ("warnings", "freshness_warnings", "amendment_warnings"):
                for w in quality.get(bucket, []):
                    if w.get("affects_current_quarter") is False:
                        continue
                    if (w.get("fund") or {}).get("cik") in involved_ciks:
                        quality_flags.append(w)
            for w in quality.get("duplicate_label_warnings", []):
                if any(f.get("cik") in involved_ciks for f in w.get("funds", [])):
                    quality_flags.append(w)

            buyers = [m for m in movements if m["move"] in (Move.NEW.value, Move.ADD.value)]
            sellers = [m for m in movements if m["move"] in (Move.TRIM.value, Move.EXIT.value)]
            conviction_funds = [
                m for m in movements
                if m["move"] == Move.NEW.value or float(m.get("curr_weight") or 0.0) >= 0.05
            ]
            holder_weights = [float(r["weight"] or 0.0) for r in rows]
            summary = {
                "holder_count": len(rows),
                "buyers_count": len(buyers),
                "sellers_count": len(sellers),
                "new_positions": len([m for m in movements if m["move"] == Move.NEW.value]),
                "exits": len([m for m in movements if m["move"] == Move.EXIT.value]),
                "conviction_funds": len(conviction_funds),
                "avg_weight_pct": (sum(holder_weights) / len(holder_weights) * 100.0) if holder_weights else 0.0,
                "total_value_usd": sum(r["value_usd"] or 0 for r in rows),
            }
            confidence = _stock_confidence_status(rows, movements, quality_flags)
            score = _stock_score(summary, confidence)
            results.append({
                "ticker": t,
                "latest_13f_quarter": latest,
                "holders": rows,
                "holder_count": summary["holder_count"],
                "total_value_usd": summary["total_value_usd"],
                "movement_summary": summary,
                "movements": movements,
                "confidence": confidence,
                "score": score,
                "quality_gate": {
                    "summary": gate["summary"],
                    "policy": gate["policy"],
                    "excluded_funds": excluded_funds[:25],
                },
                "quality_flags": quality_flags[:25],
                "sec_company_search": f"https://www.sec.gov/edgar/search/#/q={t}",
            })
        return results

    def _clean_watchlist_tickers(raw, limit: int = 25) -> list[str]:
        from werkzeug.exceptions import BadRequest
        if isinstance(raw, str):
            parts = re.split(r"[\s,;]+", raw.strip())
        elif isinstance(raw, (list, tuple)):
            parts = [str(x).strip() for x in raw]
        else:
            parts = []
        out: list[str] = []
        seen: set[str] = set()
        for part in parts:
            ticker = part.upper()
            if not ticker:
                continue
            if not re.fullmatch(r"[A-Z0-9.\-]{1,12}", ticker):
                raise BadRequest("invalid ticker")
            if ticker in seen:
                continue
            seen.add(ticker)
            out.append(ticker)
            if len(out) > limit:
                raise BadRequest(f"watchlist is limited to {limit} tickers")
        if not out:
            raise BadRequest("tickers required")
        return out

    def _watchlist_triggers(stock: dict) -> list[dict]:
        summary = stock.get("movement_summary") or {}
        confidence = stock.get("confidence") or {}
        score = float((stock.get("score") or {}).get("score") or 0.0)
        buyers = int(summary.get("buyers_count") or 0)
        sellers = int(summary.get("sellers_count") or 0)
        new_positions = int(summary.get("new_positions") or 0)
        exits = int(summary.get("exits") or 0)
        conviction = int(summary.get("conviction_funds") or 0)
        confidence_status = confidence.get("status") or "unknown"
        triggers: list[dict] = []

        def add(code: str, severity: str, detail: str) -> None:
            triggers.append({"code": code, "severity": severity, "detail": detail})

        if confidence_status == "review":
            add("blocked_by_quality_gate", "blocked", "Ticker has active data-quality review flags.")
            return triggers
        if score >= 80:
            add("high_score", "high", f"Ticker Flow Score is {score:.1f}.")
        elif score >= 65:
            add("elevated_score", "medium", f"Ticker Flow Score is {score:.1f}.")
        if new_positions:
            add("new_position", "high" if new_positions >= 2 else "medium",
                f"{new_positions} trusted fund(s) opened a position.")
        if buyers >= 2:
            add("accumulation", "high", f"{buyers} trusted fund(s) opened or added.")
        elif buyers == 1:
            add("single_buyer", "medium", "One trusted fund opened or added.")
        if exits:
            add("exit", "medium", f"{exits} trusted fund(s) exited.")
        if sellers > buyers and sellers:
            add("distribution", "medium", f"{sellers} trusted fund(s) trimmed or exited versus {buyers} buyer(s).")
        if conviction >= 2:
            add("multi_fund_conviction", "high", f"{conviction} trusted conviction fund(s).")
        if confidence_status == "thin" and not triggers:
            add("thin_signal", "low", "No latest-quarter trusted holder; keep as monitoring-only.")
        return triggers

    def _watchlist_action(triggers: list[dict]) -> str:
        severities = {t.get("severity") for t in triggers}
        if "blocked" in severities:
            return "blocked"
        if "high" in severities:
            return "alert"
        if "medium" in severities:
            return "watch"
        return "monitor"

    def _watchlist_rank_basis() -> list[str]:
        return [
            "action severity",
            "ticker flow score",
            "buyers count",
            "new positions",
            "conviction funds",
            "holder count",
            "trusted 13F reported value",
            "ticker",
        ]

    def _watchlist_rank_key(item: dict) -> tuple:
        summary = item.get("movement_summary") or {}
        rank = {"alert": 0, "watch": 1, "monitor": 2, "blocked": 3}
        return (
            rank.get(item.get("action"), 9),
            -float((item.get("score") or {}).get("score") or 0.0),
            -int(summary.get("buyers_count") or 0),
            -int(summary.get("new_positions") or 0),
            -int(summary.get("conviction_funds") or 0),
            -int(summary.get("holder_count") or 0),
            -float(summary.get("total_value_usd") or 0.0),
            item.get("ticker") or "",
        )

    def _watchlist_payload(raw_tickers, limit: int = 25) -> dict:
        tickers = _clean_watchlist_tickers(raw_tickers, limit=limit)
        items = []
        for stock in _stock_payloads(tickers):
            ticker = stock["ticker"]
            triggers = _watchlist_triggers(stock)
            action = _watchlist_action(triggers)
            summary = stock.get("movement_summary") or {}
            movement_codes = sorted({m["move"] for m in stock.get("movements", [])})
            items.append({
                "ticker": ticker,
                "action": action,
                "triggers": triggers,
                "movement_codes": movement_codes,
                "score": stock.get("score"),
                "confidence": stock.get("confidence"),
                "latest_13f_quarter": stock.get("latest_13f_quarter"),
                "movement_summary": summary,
                "quality_gate": stock.get("quality_gate"),
                "top_movements": stock.get("movements", [])[:8],
                "links": {
                    "api": f"/api/stocks/{ticker}",
                    "page": f"/stocks/{ticker}",
                    "sec_company_search": stock.get("sec_company_search"),
                },
            })
        items.sort(key=_watchlist_rank_key)
        return {
            "metadata": {
                "version": "watchlist_preview_v1",
                "input_count": len(tickers),
                "human_review_required_for_routine_publication": False,
                "source": "trusted_ticker_flow",
                "rank_basis": _watchlist_rank_basis(),
            },
            "summary": {
                "alerts": len([i for i in items if i["action"] == "alert"]),
                "watch": len([i for i in items if i["action"] == "watch"]),
                "monitor": len([i for i in items if i["action"] == "monitor"]),
                "blocked": len([i for i in items if i["action"] == "blocked"]),
            },
            "items": items,
        }

    def _discover_watchlist_tickers(candidate_limit: int) -> tuple[list[dict], str | None, dict]:
        s = store()
        try:
            trusted, gate = _trusted_active_ciks(s)
            if not trusted:
                return [], None, gate
            latest = _latest_filings_date(s, "MAX", trusted)
            if not latest:
                return [], None, gate
            values = tuple(sorted(trusted))
            rows = s.conn.execute(
                f"""
                WITH selected AS (
                    SELECT cik, accession FROM latest_filings
                    WHERE report_date=? AND cik IN ({_placeholders(values)})
                )
                SELECT UPPER(TRIM(h.ticker)) AS ticker,
                       MAX(h.issuer) AS issuer,
                       COUNT(DISTINCT lf.cik) AS holder_count,
                       SUM(h.value_usd) AS total_value_usd
                FROM selected lf
                JOIN portfolio_holdings h ON h.accession = lf.accession AND h.put_call = ''
                WHERE h.accession IN (SELECT accession FROM selected)
                  AND h.ticker IS NOT NULL
                  AND TRIM(h.ticker) != ''
                GROUP BY UPPER(TRIM(h.ticker))
                ORDER BY holder_count DESC, total_value_usd DESC, ticker ASC
                LIMIT ?
                """,
                (latest, *values, candidate_limit),
            ).fetchall()
            candidates = []
            seen: set[str] = set()
            for row in rows:
                ticker = (row["ticker"] or "").upper()
                if ticker in seen or not re.fullmatch(r"[A-Z0-9.\-]{1,12}", ticker):
                    continue
                seen.add(ticker)
                candidates.append({
                    "ticker": ticker,
                    "issuer": row["issuer"],
                    "holder_count": row["holder_count"],
                    "total_value_usd": row["total_value_usd"],
                })
            return candidates, latest, gate
        finally:
            s.close()

    def _split_filter_values(raw, allowed: set[str], label: str, upper: bool = False) -> set[str]:
        from werkzeug.exceptions import BadRequest
        if raw is None or raw == "":
            return set()
        if isinstance(raw, str):
            parts = re.split(r"[\s,;]+", raw.strip())
        elif isinstance(raw, (list, tuple, set)):
            parts = [str(x).strip() for x in raw]
        else:
            parts = [str(raw).strip()]
        values = {(p.upper() if upper else p.lower()) for p in parts if p}
        invalid = sorted(values - allowed)
        if invalid:
            raise BadRequest(f"invalid {label}: {', '.join(invalid)}")
        return values

    def _watchlist_discovery_filters(args) -> dict:
        actions = _split_filter_values(
            args.get("action"), {"alert", "watch", "monitor", "blocked"}, "action"
        )
        moves = _split_filter_values(
            args.get("move"), {m.value for m in Move}, "move", upper=True
        )
        min_score = (
            clean_float(args.get("min_score"), 0.0, 0.0, 100.0)
            if args.get("min_score") is not None else None
        )
        min_holders = (
            clean_int(args.get("min_holders"), 1, 1, 100)
            if args.get("min_holders") is not None else None
        )
        min_buyers = (
            clean_int(args.get("min_buyers"), 1, 1, 100)
            if args.get("min_buyers") is not None else None
        )
        exclude_mega_cap = clean_bool(args.get("exclude_mega_cap"), False)
        max_13f_value = (
            clean_float(args.get("max_13f_value_usd"), 0.0, 0.0, 10_000_000_000_000.0)
            if args.get("max_13f_value_usd") is not None else None
        )
        if exclude_mega_cap and max_13f_value is None:
            max_13f_value = 50_000_000_000.0
        return {
            "actions": actions,
            "moves": moves,
            "min_score": min_score,
            "min_holders": min_holders,
            "min_buyers": min_buyers,
            "max_13f_value_usd": max_13f_value,
            "exclude_mega_cap": exclude_mega_cap,
        }

    def _discovery_filters_payload(filters: dict) -> dict:
        return {
            "action": sorted(filters.get("actions") or []),
            "move": sorted(filters.get("moves") or []),
            "min_score": filters.get("min_score"),
            "min_holders": filters.get("min_holders"),
            "min_buyers": filters.get("min_buyers"),
            "max_13f_value_usd": filters.get("max_13f_value_usd"),
            "exclude_mega_cap": bool(filters.get("exclude_mega_cap")),
            "exclude_mega_cap_basis": (
                "aggregated latest-quarter trusted 13F reported value, not issuer market capitalization"
                if filters.get("exclude_mega_cap") else None
            ),
        }

    def _discovery_filter_active(filters: dict) -> bool:
        return bool(
            filters.get("actions") or filters.get("moves")
            or filters.get("min_score") is not None
            or filters.get("min_holders") is not None
            or filters.get("min_buyers") is not None
            or filters.get("max_13f_value_usd") is not None
            or filters.get("exclude_mega_cap")
        )

    def _discovery_item_matches_filters(item: dict, filters: dict) -> bool:
        summary = item.get("movement_summary") or {}
        discovery = item.get("discovery") or {}
        score = float((item.get("score") or {}).get("score") or 0.0)
        if filters.get("actions") and item.get("action") not in filters["actions"]:
            return False
        if filters.get("moves") and not (set(item.get("movement_codes") or []) & filters["moves"]):
            return False
        if filters.get("min_score") is not None and score < float(filters["min_score"]):
            return False
        if filters.get("min_holders") is not None and int(summary.get("holder_count") or 0) < int(filters["min_holders"]):
            return False
        if filters.get("min_buyers") is not None and int(summary.get("buyers_count") or 0) < int(filters["min_buyers"]):
            return False
        if filters.get("max_13f_value_usd") is not None:
            value = float(discovery.get("total_value_usd") or summary.get("total_value_usd") or 0.0)
            if value > float(filters["max_13f_value_usd"]):
                return False
        return True

    def _watchlist_discovery_payload(limit: int = 25, filters: dict | None = None) -> dict:
        filters = filters or _watchlist_discovery_filters({})
        safe_limit = max(1, min(100, int(limit or 25)))
        candidate_limit = 200 if _discovery_filter_active(filters) else max(safe_limit, min(200, safe_limit * 3))
        candidates, latest, gate = _discover_watchlist_tickers(candidate_limit)
        if not candidates:
            return {
                "metadata": {
                    "version": "watchlist_discovery_v1",
                    "source": "trusted_ticker_flow",
                    "selection": "latest trusted 13F holdings ranked by fund count, value and ticker flow score",
                    "human_review_required_for_routine_publication": False,
                    "latest_13f_quarter": latest,
                    "candidate_count": 0,
                    "candidate_scan_limit": candidate_limit,
                    "returned_count": 0,
                    "filtered_count": 0,
                    "filters": _discovery_filters_payload(filters),
                    "rank_basis": _watchlist_rank_basis(),
                    "quality_gate": gate.get("summary", {}),
                    "quality_gate_detail": {
                        "policy": gate.get("policy", {}),
                        "excluded_funds": [
                            d for d in gate.get("funds", [])
                            if not d.get("signal_eligible")
                        ][:25],
                    },
                },
                "summary": {"alerts": 0, "watch": 0, "monitor": 0, "blocked": 0},
                "items": [],
            }
        candidate_by_ticker = {c["ticker"]: c for c in candidates}
        tickers = tuple(candidate_by_ticker)
        trusted = tuple(sorted(set(gate.get("trusted_ciks") or [])))
        current_rows: list[dict] = []
        previous_rows: list[dict] = []
        if trusted and tickers and latest:
            s = store()
            try:
                current_rows = [dict(r) for r in s.conn.execute(
                    f"""
                    WITH selected AS (
                        SELECT cik, report_date, accession FROM latest_filings
                        WHERE report_date=? AND cik IN ({_placeholders(trusted)})
                    )
                    SELECT fn.label, lf.cik, lf.report_date, f.accession, f.filing_date,
                           f.form, f.total_value, f.n_positions,
                           h.cusip, UPPER(TRIM(h.ticker)) AS ticker, h.issuer,
                           h.title_of_class, h.value_usd, h.shares, h.weight
                    FROM selected lf
                    JOIN portfolio_filings f ON f.accession = lf.accession
                    JOIN portfolio_holdings h ON h.accession = lf.accession AND h.put_call = ''
                    JOIN funds fn ON fn.cik = lf.cik
                    WHERE h.accession IN (SELECT accession FROM selected)
                      AND UPPER(TRIM(h.ticker)) IN ({_placeholders(tickers)})
                    """,
                    (latest, *trusted, *tickers),
                ).fetchall()]
                previous_rows = [dict(r) for r in s.conn.execute(
                    f"""
                    WITH previous_latest AS (
                        SELECT cik, MAX(report_date) AS report_date
                        FROM latest_filings
                        WHERE report_date < ?
                          AND cik IN ({_placeholders(trusted)})
                        GROUP BY cik
                    ), selected AS (
                        SELECT lf.cik, lf.report_date, lf.accession FROM previous_latest pl
                        JOIN latest_filings lf ON lf.cik = pl.cik AND lf.report_date = pl.report_date
                    )
                    SELECT fn.label, lf.cik, lf.report_date, f.accession, f.filing_date,
                           f.form, f.total_value, f.n_positions,
                           h.cusip, UPPER(TRIM(h.ticker)) AS ticker, h.issuer,
                           h.title_of_class, h.value_usd, h.shares, h.weight
                    FROM selected lf
                    JOIN portfolio_filings f ON f.accession = lf.accession
                    JOIN portfolio_holdings h ON h.accession = lf.accession AND h.put_call = ''
                    JOIN funds fn ON fn.cik = lf.cik
                    WHERE h.accession IN (SELECT accession FROM selected)
                      AND UPPER(TRIM(h.ticker)) IN ({_placeholders(tickers)})
                    """,
                    (latest, *trusted, *tickers),
                ).fetchall()]
            finally:
                s.close()

        current_by_ticker: dict[str, list[dict]] = {}
        current_by_fund = {ticker: {} for ticker in tickers}
        previous_by_fund = {ticker: {} for ticker in tickers}
        for row in current_rows:
            ticker = row["ticker"]
            current_by_ticker.setdefault(ticker, []).append(row)
            current_by_fund[ticker][row["cik"]] = row
        for row in previous_rows:
            previous_by_fund[row["ticker"]][row["cik"]] = row

        excluded_funds = [d for d in gate.get("funds", []) if not d.get("signal_eligible")]
        gate_summary = gate.get("summary", {})
        item_gate = {
            "status": gate_summary.get("status"),
            "trusted_funds": gate_summary.get("trusted_funds"),
            "signal_eligible_funds": gate_summary.get("signal_eligible_funds"),
            "excluded_funds_count": len(excluded_funds),
        }
        items = []
        for ticker, candidate in candidate_by_ticker.items():
            holders = current_by_ticker.get(ticker, [])
            movements = []
            current = current_by_fund[ticker]
            previous = previous_by_fund[ticker]
            for cik in sorted(current.keys() | previous.keys()):
                curr = current.get(cik)
                prev = previous.get(cik)
                move = _stock_move(prev, curr)
                if move == "NONE":
                    continue
                filing = filing_payload(curr) if curr else None
                movements.append({
                    "cik": cik,
                    "label": (curr or prev or {}).get("label") or cik,
                    "move": move,
                    "previous_quarter": (prev or {}).get("report_date"),
                    "current_quarter": latest,
                    "prev_value_usd": (prev or {}).get("value_usd") or 0.0,
                    "curr_value_usd": (curr or {}).get("value_usd") or 0.0,
                    "prev_shares": (prev or {}).get("shares") or 0.0,
                    "curr_shares": (curr or {}).get("shares") or 0.0,
                    "curr_weight": (curr or {}).get("weight") or 0.0,
                    "filing": filing,
                    "sec_filing_url": (
                        sec_accession_url(cik, curr["accession"])
                        if curr and curr.get("accession") else None
                    ),
                })
            movements.sort(
                key=lambda m: (
                    m["move"] not in (Move.NEW.value, Move.ADD.value),
                    -float(m["curr_value_usd"] or m["prev_value_usd"] or 0),
                    m["label"],
                )
            )
            buyers = [m for m in movements if m["move"] in (Move.NEW.value, Move.ADD.value)]
            sellers = [m for m in movements if m["move"] in (Move.TRIM.value, Move.EXIT.value)]
            conviction_funds = [
                m for m in movements
                if m["move"] == Move.NEW.value or float(m.get("curr_weight") or 0.0) >= 0.05
            ]
            holder_weights = [float(r["weight"] or 0.0) for r in holders]
            summary = {
                "holder_count": len(holders),
                "buyers_count": len(buyers),
                "sellers_count": len(sellers),
                "new_positions": len([m for m in movements if m["move"] == Move.NEW.value]),
                "exits": len([m for m in movements if m["move"] == Move.EXIT.value]),
                "conviction_funds": len(conviction_funds),
                "avg_weight_pct": (sum(holder_weights) / len(holder_weights) * 100.0) if holder_weights else 0.0,
                "total_value_usd": sum(r["value_usd"] or 0 for r in holders),
            }
            confidence = _stock_confidence_status(holders, movements, [])
            score = _stock_score(summary, confidence)
            stock = {"movement_summary": summary, "confidence": confidence, "score": score}
            triggers = _watchlist_triggers(stock)
            action = _watchlist_action(triggers)
            movement_codes = sorted({m["move"] for m in movements})
            items.append({
                "ticker": ticker,
                "action": action,
                "triggers": triggers,
                "movement_codes": movement_codes,
                "score": score,
                "confidence": confidence,
                "latest_13f_quarter": latest,
                "movement_summary": summary,
                "quality_gate": item_gate,
                "top_movements": movements[:8],
                "links": {
                    "api": f"/api/stocks/{ticker}",
                    "page": f"/stocks/{ticker}",
                    "sec_company_search": f"https://www.sec.gov/edgar/search/#/q={ticker}",
                },
                "discovery": candidate,
            })

        if _discovery_filter_active(filters):
            items = [item for item in items if _discovery_item_matches_filters(item, filters)]
        items.sort(key=_watchlist_rank_key)
        filtered_count = len(items)
        items = items[:safe_limit]
        return {
            "metadata": {
                "version": "watchlist_discovery_v1",
                "source": "trusted_ticker_flow",
                "selection": "latest trusted 13F holdings ranked by fund count, value and ticker flow score",
                "human_review_required_for_routine_publication": False,
                "latest_13f_quarter": latest,
                "candidate_count": len(candidates),
                "candidate_scan_limit": candidate_limit,
                "returned_count": len(items),
                "filtered_count": filtered_count,
                "filters": _discovery_filters_payload(filters),
                "rank_basis": _watchlist_rank_basis(),
                "quality_gate": gate_summary,
                "quality_gate_detail": {
                    "policy": gate.get("policy", {}),
                    "excluded_funds": excluded_funds[:25],
                },
            },
            "summary": {
                "alerts": len([i for i in items if i["action"] == "alert"]),
                "watch": len([i for i in items if i["action"] == "watch"]),
                "monitor": len([i for i in items if i["action"] == "monitor"]),
                "blocked": len([i for i in items if i["action"] == "blocked"]),
            },
            "items": items,
        }

    @app.get("/api/stocks/<ticker>")
    def stock_ep(ticker):
        return jsonify(_stock_payload(ticker))

    @app.get("/api/watchlist/preview")
    def watchlist_preview_ep():
        return jsonify(_watchlist_payload(request.args.get("tickers") or "", limit=25))

    @app.get("/api/watchlist/discover")
    def watchlist_discover_ep():
        return jsonify(_watchlist_discovery_payload(
            clean_int(request.args.get("limit"), 25, 1, 50),
            _watchlist_discovery_filters(request.args),
        ))

    def _clean_watchlist_name(raw) -> str:
        from werkzeug.exceptions import BadRequest
        name = str(raw or "").strip()
        if not name:
            raise BadRequest("watchlist name required")
        if len(name) > 80:
            raise BadRequest("watchlist name is limited to 80 characters")
        return name

    def _clean_watchlist_notes(raw) -> str:
        from werkzeug.exceptions import BadRequest
        notes = str(raw or "").strip()
        if len(notes) > 1000:
            raise BadRequest("watchlist notes are limited to 1000 characters")
        return notes

    def _clean_alert_policy(raw) -> dict:
        from werkzeug.exceptions import BadRequest
        if raw in (None, ""):
            return {}
        if not isinstance(raw, dict):
            raise BadRequest("alert_policy must be an object")
        frequency = str(raw.get("frequency") or "manual").strip().lower()
        if frequency not in {"manual", "daily", "weekly"}:
            raise BadRequest("invalid alert_policy.frequency")
        return {
            "frequency": frequency,
            "enabled": bool(raw.get("enabled", False)),
        }

    def _clean_saved_watchlist_payload(raw: dict) -> dict:
        from werkzeug.exceptions import BadRequest
        if not isinstance(raw, dict):
            raise BadRequest("JSON object required")
        tickers = _clean_watchlist_tickers(raw.get("tickers") or [], limit=50)
        filters = _discovery_filters_payload(_watchlist_discovery_filters(raw.get("filters") or {}))
        return {
            "name": _clean_watchlist_name(raw.get("name")),
            "tickers": tickers,
            "filters": filters,
            "alert_policy": _clean_alert_policy(raw.get("alert_policy") or {}),
            "notes": _clean_watchlist_notes(raw.get("notes")),
        }

    def _saved_watchlist_signals_payload(item: dict) -> dict:
        filters = _watchlist_discovery_filters(item.get("filters") or {})
        base = _watchlist_payload(item.get("tickers") or [], limit=50)
        items = base["items"]
        if _discovery_filter_active(filters):
            items = [i for i in items if _discovery_item_matches_filters(i, filters)]
        items.sort(key=_watchlist_rank_key)
        filtered_count = len(items)
        return {
            "metadata": {
                "version": "saved_watchlist_signals_v1",
                **observation_metadata(base["items"], item.get("tickers") or []),
                "source": "saved_workspace_watchlist",
                "saved_watchlist_id": item["id"],
                "saved_watchlist_name": item["name"],
                "input_count": len(item.get("tickers") or []),
                "returned_count": len(items),
                "filtered_count": filtered_count,
                "filters": _discovery_filters_payload(filters),
                "rank_basis": _watchlist_rank_basis(),
                "human_review_required_for_routine_publication": False,
            },
            "summary": {
                "alerts": len([i for i in items if i["action"] == "alert"]),
                "watch": len([i for i in items if i["action"] == "watch"]),
                "monitor": len([i for i in items if i["action"] == "monitor"]),
                "blocked": len([i for i in items if i["action"] == "blocked"]),
            },
            "items": items,
        }

    def _workspace_export_payload(ps: ProAPIStore, key_id: str, *, include_signals: bool) -> dict:
        watchlists = ps.list_watchlists(key_id)[:50]
        alerts = ps.list_workspace_alerts(key_id, status=None, limit=100)
        alerts_by_watchlist: dict[str, list[dict]] = {}
        for alert in alerts:
            alerts_by_watchlist.setdefault(alert["watchlist_id"], []).append(alert)
        exported = []
        for item in watchlists:
            latest_rows = ps.list_signal_snapshots(
                key_id, item["id"], limit=1, include_signals=include_signals,
            )
            latest = latest_rows[0] if latest_rows else None
            exported.append({
                "watchlist": item,
                "latest_snapshot": latest,
                "alerts": alerts_by_watchlist.get(item["id"], []),
            })
        return {
            "meta": {
                "api": "13flow-pro",
                "version": "v1",
                "git_sha": _git_sha(),
                "generated_at": _now_iso(),
                "workspace_scope": "api_key",
                "format": "json",
                "include_signals": include_signals,
                "limits": {
                    "watchlists": 50,
                    "alerts": 100,
                    "latest_snapshots_per_watchlist": 1,
                },
            },
            "summary": ps.workspace_summary(key_id),
            "watchlists": exported,
        }

    def _workspace_export_csv(payload: dict) -> str:
        out = io.StringIO()
        fields = [
            "watchlist_id", "watchlist_name", "tickers", "filters", "alert_frequency",
            "alert_enabled", "snapshot_id", "snapshot_created_at", "snapshot_tickers",
            "alert_id", "alert_ticker", "alert_action", "alert_status", "alert_severity",
            "alert_score", "alert_confidence", "alert_last_seen_at",
        ]
        writer = csv.DictWriter(out, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for entry in payload.get("watchlists") or []:
            watchlist = entry.get("watchlist") or {}
            snapshot = entry.get("latest_snapshot") or {}
            policy = watchlist.get("alert_policy") or {}
            base = {
                "watchlist_id": watchlist.get("id") or "",
                "watchlist_name": watchlist.get("name") or "",
                "tickers": ",".join(watchlist.get("tickers") or []),
                "filters": json.dumps(
                    watchlist.get("filters") or {}, sort_keys=True, separators=(",", ":"),
                ),
                "alert_frequency": policy.get("frequency") or "manual",
                "alert_enabled": bool(policy.get("enabled")),
                "snapshot_id": snapshot.get("id") or "",
                "snapshot_created_at": snapshot.get("created_at") or "",
                "snapshot_tickers": ",".join(snapshot.get("tickers") or []),
            }
            alerts = entry.get("alerts") or []
            if not alerts:
                writer.writerow(base)
                continue
            for alert in alerts:
                reason = alert.get("reason") or {}
                writer.writerow({
                    **base,
                    "alert_id": alert.get("id") or "",
                    "alert_ticker": alert.get("ticker") or "",
                    "alert_action": alert.get("action") or "",
                    "alert_status": alert.get("status") or "",
                    "alert_severity": alert.get("severity") or 0,
                    "alert_score": reason.get("score") if reason.get("score") is not None else "",
                    "alert_confidence": reason.get("confidence") or "",
                    "alert_last_seen_at": alert.get("last_seen_at") or "",
                })
        return out.getvalue()

    def _alert_score_value(alert: dict) -> float:
        raw = (alert.get("reason") or {}).get("score")
        try:
            return float(raw)
        except (TypeError, ValueError):
            return -1.0

    def _alert_status_counts(alerts: list[dict]) -> dict:
        return {
            "open": len([a for a in alerts if a.get("status") == "open"]),
            "acknowledged": len([a for a in alerts if a.get("status") == "acknowledged"]),
            "dismissed": len([a for a in alerts if a.get("status") == "dismissed"]),
            "resolved": len([a for a in alerts if a.get("status") == "resolved"]),
            "invalidated": len([a for a in alerts if a.get("status") == "invalidated"]),
            "total": len(alerts),
        }

    def _workspace_signal_digest(snapshot: dict | None, limit: int = 5) -> list[dict]:
        items = list(((snapshot or {}).get("signals") or {}).get("items") or [])
        digest = []
        for item in items[:max(1, min(10, int(limit or 5)))]:
            digest.append({
                "ticker": item.get("ticker"),
                "action": item.get("action"),
                "score": (item.get("score") or {}).get("score"),
                "movement_codes": list(item.get("movement_codes") or [])[:5],
                "trigger_codes": [
                    t.get("code") or t.get("severity")
                    for t in list(item.get("triggers") or [])[:3]
                ],
            })
        return digest

    def _snapshot_without_signals(snapshot: dict | None) -> dict | None:
        if not snapshot:
            return None
        out = dict(snapshot)
        out.pop("signals", None)
        return out

    def _workspace_report_payload(
        ps: ProAPIStore,
        key_id: str,
        *,
        watchlist_id: str | None = None,
    ) -> dict | None:
        if watchlist_id:
            item = ps.get_watchlist(key_id, watchlist_id)
            if item is None:
                return None
            watchlists = [item]
        else:
            watchlists = ps.list_watchlists(key_id)[:50]
        alerts = ps.list_workspace_alerts(
            key_id, status=None, limit=100, watchlist_id=watchlist_id,
        )
        alerts_by_watchlist: dict[str, list[dict]] = {}
        for alert in alerts:
            alerts_by_watchlist.setdefault(alert["watchlist_id"], []).append(alert)
        reports = []
        for item in watchlists:
            history = ps.list_signal_snapshots(
                key_id, item["id"], limit=2, include_signals=True,
            )
            latest = history[0] if history else None
            previous = history[1] if len(history) > 1 else None
            delta = signal_delta((latest or {}).get("signals") or {}, previous) if latest else {
                "baseline_snapshot_id": None,
                "previous_count": 0,
                "current_count": 0,
                "added_tickers": [],
                "removed_tickers": [],
                "changed_actions": [],
                "changed_scores": [],
            }
            watch_alerts = sorted(
                alerts_by_watchlist.get(item["id"], []),
                key=lambda a: (-int(a.get("severity") or 0), -_alert_score_value(a),
                               str(a.get("last_seen_at") or ""), str(a.get("ticker") or "")),
            )
            status_counts = _alert_status_counts(watch_alerts)
            active_alerts = [a for a in watch_alerts if a["status"] in {"open", "acknowledged"}]
            top_alert = active_alerts[0] if active_alerts else None
            sentences = []
            if latest:
                sentences.append(
                    f"{item['name']}: {delta['current_count']} ticker(s) in latest snapshot; "
                    f"{len(delta['added_tickers'])} added, {len(delta['removed_tickers'])} removed, "
                    f"{len(delta['changed_actions'])} action change(s)."
                )
            else:
                sentences.append(f"{item['name']}: no saved signal snapshot yet.")
            if top_alert:
                score = _alert_score_value(top_alert)
                score_label = f"{score:g}" if score >= 0 else "n/a"
                sentences.append(
                    f"Top alert: {top_alert['ticker']} is {top_alert['action']} "
                    f"with priority {top_alert['severity']} and score {score_label}."
                )
            else:
                sentences.append("No saved alert for this watchlist.")
            reports.append({
                "watchlist": item,
                "latest_snapshot": _snapshot_without_signals(latest),
                "previous_snapshot": _snapshot_without_signals(previous),
                "delta": delta,
                "alert_counts": status_counts,
                "top_alerts": active_alerts[:5],
                "top_signals": _workspace_signal_digest(latest, limit=5),
                "summary_lines": sentences,
            })
        summary = ps.workspace_summary(key_id)
        top_open_alerts = sorted(
            [a for a in alerts if a.get("status") == "open"],
            key=lambda a: (-int(a.get("severity") or 0), -_alert_score_value(a),
                           str(a.get("last_seen_at") or ""), str(a.get("ticker") or "")),
        )[:5]
        lines = [
            f"{summary['watchlists']} watchlist(s), "
            f"{summary['alerts']['by_status'].get('open', 0)} open alert(s), "
            f"{summary['signal_snapshots']} saved snapshot(s)."
        ]
        if top_open_alerts:
            lines.append(
                "Highest-priority open alert: "
                f"{top_open_alerts[0]['ticker']} on {top_open_alerts[0]['action']}."
            )
        else:
            lines.append("No open alert in the current workspace scope.")
        return {
            "meta": {
                "api": "13flow-pro",
                "version": "v1",
                "git_sha": _git_sha(),
                "generated_at": _now_iso(),
                "workspace_scope": "api_key",
                "watchlist_id": watchlist_id,
                "deterministic": True,
                "limits": {
                    "watchlists": 50,
                    "alerts": 100,
                    "snapshots_per_watchlist": 2,
                    "top_alerts_per_watchlist": 5,
                    "top_signals_per_watchlist": 5,
                },
            },
            "executive_summary": lines,
            "summary": summary,
            "top_open_alerts": top_open_alerts,
            "watchlists": reports,
        }

    def _clean_workspace_alert_status(raw, *, allow_all: bool = False) -> str | None:
        from werkzeug.exceptions import BadRequest
        value = str(raw or "open").strip().lower()
        allowed = {"open", "acknowledged", "dismissed"}
        if allow_all:
            allowed |= {"resolved", "invalidated"}
        if allow_all and value == "all":
            return None
        if value not in allowed:
            raise BadRequest("invalid alert status")
        return value

    def _clean_workspace_activity_filter(raw) -> str | None:
        from werkzeug.exceptions import BadRequest
        value = str(raw or "").strip().lower()
        if not value:
            return None
        if not re.fullmatch(r"[a-z0-9_.-]{1,80}", value):
            raise BadRequest("invalid activity filter")
        return value

    def _clean_workspace_id(raw) -> str:
        from werkzeug.exceptions import BadRequest
        value = str(raw or "").strip()
        if not re.fullmatch(r"[a-f0-9]{16}", value):
            raise BadRequest("invalid workspace id")
        return value

    def _pro_workspace_limits_payload() -> dict:
        return {
            "max_watchlists_per_key": pro_workspace_max_watchlists,
            "max_tickers_per_watchlist": 50,
            "max_snapshots_per_watchlist": 100,
            "max_history_returned": 100,
            "max_alerts_returned": 100,
            "max_activity_returned": 100,
            "max_request_bytes": app.config.get("MAX_CONTENT_LENGTH"),
        }

    def _pro_store_call(fn):
        ps = ProAPIStore(pro_db_path)
        try:
            return fn(ps)
        finally:
            ps.close()

    def _pro_admin_ops_payload(live: dict, health: dict, automation: dict) -> dict:
        quality = live.get("quality_summary") or {}
        counts = live.get("counts") or {}
        keys = health.get("keys") or {}
        audit = health.get("audit") or {}
        critical: list[str] = []
        warnings: list[str] = []
        notices: list[str] = []
        actions: list[str] = []
        quality_gate_status = quality.get("quality_gate_status")
        trusted_funds = int(quality.get("trusted_funds") or 0)
        signal_eligible_funds = int(quality.get("signal_eligible_funds") or 0)
        degraded_funds = int(quality.get("degraded_funds") or 0)
        quarantined_funds = int(quality.get("quarantined_funds") or 0)

        if live.get("public_state") != "LIVE":
            critical.append("public_state is not LIVE")
        if live.get("uses_synthetic_data"):
            critical.append("synthetic data is enabled")
        if int(counts.get("funds") or 0) <= 0:
            critical.append("no public fund coverage")
        if trusted_funds <= 0:
            critical.append("no trusted funds available for signals")
        if int(keys.get("active") or 0) <= 0:
            critical.append("no active Pro API key")

        stale_only_fail_closed = (
            quality_gate_status == "gated"
            and trusted_funds > 0
            and signal_eligible_funds > 0
            and degraded_funds == 0
            and quarantined_funds == 0
        )
        if quality_gate_status not in {None, "ok"}:
            if stale_only_fail_closed:
                notices.append("quality gate is gated because stale funds are excluded fail-closed")
            else:
                warnings.append(f"quality gate status is {quality_gate_status}")
        if degraded_funds > 0:
            warnings.append("one or more funds are degraded by the quality gate")
        if quarantined_funds > 0:
            warnings.append("one or more funds are quarantined by the quality gate")
        if int(audit.get("server_errors") or 0) > 0:
            warnings.append("Pro API audit contains server errors")
        if int(audit.get("rate_limited") or 0) > 0:
            warnings.append("Pro API audit contains rate-limited requests")
        if int(keys.get("rotation_due") or 0) > 0:
            warnings.append("one or more active Pro keys are due for rotation")
        if int(automation.get("invalid_policy") or 0) > 0:
            warnings.append("one or more scheduled watchlists have invalid alert policy")

        if critical:
            status = "critical"
        elif warnings or (health.get("status") == "warn"):
            status = "warn"
        else:
            status = "ok"

        if status == "critical":
            actions.append("Hold private onboarding until critical ops checks are cleared.")
        if warnings:
            actions.append("Review warning reasons before promising production onboarding windows.")
        if int(keys.get("rotation_due") or 0) > 0:
            actions.append("Rotate due Pro API keys and confirm replacement tokens with customers.")
        if int(audit.get("server_errors") or 0) > 0:
            actions.append("Inspect recent Pro 5xx routes before expanding customer traffic.")
        if quality_gate_status not in {None, "ok"}:
            actions.append("Check /api/data-quality and keep quality disclosures visible.")
        actions.extend([
            "Run deploy/smoke-public.sh after each public deploy.",
            "Run deploy/smoke-pro-workspace.sh with a workspace-capable Pro key after each Pro deploy.",
            "Verify systemd timers and encrypted Pro DB backup restore outside the web worker.",
        ])

        return {
            "status": status,
            "generated_at": _now_iso(),
            "verdict": {
                "status": status,
                "critical": critical,
                "warnings": warnings,
                "notices": notices,
                "operator_actions": actions,
            },
            "public_data": {
                "public_state": live.get("public_state"),
                "uses_synthetic_data": live.get("uses_synthetic_data"),
                "latest_13f_quarter": live.get("latest_13f_quarter"),
                "data_as_of": live.get("data_as_of"),
                "counts": counts,
                "quality_summary": quality,
            },
            "pro_control_plane": health,
            "workspace_automation": automation,
            "service_contracts": {
                "git_sha": _git_sha(),
                "expected_public_state": "LIVE",
                "read_only_web_worker_shell_checks": False,
                "admin_scope": "admin:read",
                "public_smoke": "deploy/smoke-public.sh",
                "pro_workspace_smoke": "deploy/smoke-pro-workspace.sh",
            },
            "backup": {
                "encrypted_backup_expected": True,
                "restore_verify_by_web_process": False,
                "operator_verify_command": "deploy/verify-pro-db-backup.sh",
                "reason": "backup files, private keys and systemd timer state stay outside the Flask worker",
            },
            "privacy": {
                "tokens_exposed": False,
                "key_hashes_exposed": False,
                "audit_ips_exposed": False,
                "audit_user_agents_exposed": False,
                "payloads_logged": False,
            },
        }

    def _pro_admin_pilot_fulfillment_payload(live: dict, health: dict, ops: dict) -> dict:
        intake = pilot_intake_payload()
        security = security_posture_payload()
        offer = pro_offer_payload()
        defaults = offer.get("default_limits") or {}
        workspace_limits = _pro_workspace_limits_payload()
        verdict = ops.get("verdict") or {}
        critical = list(verdict.get("critical") or [])
        security_ready = security.get("status") == "controlled_pilot_security_ready"
        ready = not critical and security_ready and intake.get("status") == "operator_review_required"
        customer_scopes = ["funds:read", "quality:read", "workspace:write"]
        return {
            "status": "ready_to_issue_bounded_pilot" if ready else "hold_key_issuance",
            "generated_at": _now_iso(),
            "read_only": True,
            "web_worker_creates_tokens": False,
            "tokens_exposed": False,
            "secrets_exposed": False,
            "scope": "admin:read",
            "decision_inputs": {
                "ops_status": ops.get("status"),
                "critical": critical,
                "warnings": verdict.get("warnings") or [],
                "security_status": security.get("status"),
                "public_state": live.get("public_state"),
                "latest_13f_quarter": live.get("latest_13f_quarter"),
                "active_keys": (health.get("keys") or {}).get("active"),
            },
            "intake_boundary": {
                "public_form_submission": intake.get("public_form_submission"),
                "server_side_pii_storage": (intake.get("privacy") or {}).get("server_side_pii_storage"),
                "token_collection": (intake.get("privacy") or {}).get("token_collection"),
                "required_fields": [f.get("id") for f in (intake.get("required_fields") or [])],
                "operator_note_template": intake.get("operator_note_template") or [],
            },
            "operator_events": (health.get("operator_events") or {}),
            "least_privilege_policy": {
                "customer_allowed_scopes": customer_scopes,
                "customer_forbidden_scopes": ["admin:read"],
                "default_customer_scopes": customer_scopes,
                "admin_key_policy": "admin:read is operator-only and must never be issued to customers",
            },
            "default_limits": {
                "rate_per_min": int(defaults.get("rate_per_min") or 120),
                "rate_per_day": int(defaults.get("rate_per_day") or 10000),
                "max_watchlists_per_key": workspace_limits["max_watchlists_per_key"],
                "max_tickers_per_watchlist": workspace_limits["max_tickers_per_watchlist"],
                "max_request_bytes": workspace_limits["max_request_bytes"],
                "expires_days": 30,
                "rotation_days": 21,
            },
            "operator_commands": {
                "create_bounded_pilot_key": (
                    "sudo -u flowpro /opt/13flow/.venv/bin/python /opt/13flow/run.py "
                    "--pro-db /var/lib/13flow-pro/13flow-pro.db "
                    "--create-api-key \"<org> pilot\" "
                    "--api-key-scopes funds:read,quality:read,workspace:write "
                    "--api-key-rate-per-min 120 --api-key-rate-per-day 10000 "
                    "--api-key-expires-days 30 --api-key-rotation-days 21"
                ),
                "list_keys_after_issue": (
                    "sudo -u flowpro /opt/13flow/.venv/bin/python /opt/13flow/run.py "
                    "--pro-db /var/lib/13flow-pro/13flow-pro.db --list-api-keys"
                ),
                "verify_issued_key_status": (
                    "curl -fsS https://13flow.eu/api/pro/v1/status "
                    "-H \"Authorization: Bearer <issued_token>\""
                ),
                "verify_usage_audit": (
                    "curl -fsS \"https://13flow.eu/api/pro/v1/usage?recent_limit=5&route_limit=5\" "
                    "-H \"Authorization: Bearer <issued_token>\""
                ),
                "list_operator_events": (
                    "sudo -u flowpro /opt/13flow/.venv/bin/python /opt/13flow/run.py "
                    "--pro-db /var/lib/13flow-pro/13flow-pro.db --list-operator-events --operator-events-limit 20"
                ),
                "run_public_smoke": "sudo EXPECTED_SHA=$SHA /opt/13flow/deploy/smoke-public.sh",
                "run_pro_workspace_smoke": (
                    "sudo EXPECTED_SHA=$SHA PRO_TOKEN=\"<workspace_capable_token>\" "
                    "/opt/13flow/deploy/smoke-pro-workspace.sh"
                ),
                "run_key_lifecycle_smoke": (
                    "sudo EXPECTED_SHA=$SHA /opt/13flow/deploy/smoke-pro-key-lifecycle.sh"
                ),
                "revoke_if_needed": (
                    "sudo -u flowpro /opt/13flow/.venv/bin/python /opt/13flow/run.py "
                    "--pro-db /var/lib/13flow-pro/13flow-pro.db --revoke-api-key <key_id>"
                ),
            },
            "checklist": {
                "before_issue": [
                    "Archive the completed pilot intake operator note outside the public site.",
                    "Run public smoke and Pro workspace smoke on the deployed SHA.",
                    "Run Pro key lifecycle smoke before issuing the first real buyer key.",
                    "Confirm /api/security-posture is controlled_pilot_security_ready.",
                    "Confirm requested scopes are least-privilege and do not include admin:read.",
                    "Set expiry and rotation_due_at before token delivery.",
                ],
                "issue": [
                    "Run the create_bounded_pilot_key command as flowpro.",
                    "Copy the token once into the selected secure delivery channel.",
                    "Record key id, label, scopes, expiry and rotation_due_at in the operator note.",
                    "Run list_operator_events and confirm api_key.created was recorded without token material.",
                ],
                "after_issue": [
                    "Ask the buyer to call /api/pro/v1/status and confirm the key id.",
                    "Confirm first successful call appears in usage/audit without exposing token, IP or user-agent in customer payloads.",
                    "Schedule rotation follow-up before rotation_due_at.",
                ],
                "hold_or_decline": [
                    "Ops status is critical.",
                    "Security posture is not controlled_pilot_security_ready.",
                    "Buyer requests admin:read or broad redistribution without a custom agreement.",
                    "Buyer will not acknowledge research-screen and no-investment-advice boundaries.",
                ],
            },
            "evidence_links": [
                {"label": "Pilot intake", "href": "/pilot"},
                {"label": "Pilot intake JSON", "href": "/api/pilot-intake"},
                {"label": "Security posture", "href": "/api/security-posture"},
                {"label": "Admin ops", "href": "/api/pro/v1/admin/ops"},
                {"label": "Pro status", "href": "/api/pro/v1/status"},
                {"label": "Pro usage", "href": "/api/pro/v1/usage"},
            ],
        }

    def _pro_admin_buyer_handoff_payload(live: dict, health: dict, ops: dict) -> dict:
        fulfillment = _pro_admin_pilot_fulfillment_payload(live, health, ops)
        limits = fulfillment.get("default_limits") or {}
        scopes = list((fulfillment.get("least_privilege_policy") or {}).get("default_customer_scopes") or [])
        return {
            "status": "ready" if fulfillment.get("status") == "ready_to_issue_bounded_pilot" else "hold",
            "generated_at": _now_iso(),
            "read_only": True,
            "scope": "admin:read",
            "tokens_included": False,
            "secrets_included": False,
            "token_delivery": {
                "web_worker_delivers_token": False,
                "operator_delivery_required": True,
                "allowed_channels": ["customer-approved secret manager", "encrypted one-time channel"],
                "forbidden_channels": ["URL query strings", "browser localStorage", "email thread archives", "admin web payloads"],
            },
            "customer_pack": {
                "title": "13FLOW Pro controlled pilot handoff",
                "audience": ["research desk", "family office", "asset manager", "data team", "agent workflow"],
                "positioning": "SEC EDGAR-derived research screen with quality-gated 13F signals and saved watchlists.",
                "not_investment_advice": True,
                "not_claimed": ["validated alpha", "complete shorts", "real-time holdings", "brokerage execution"],
                "evidence_links": [
                    "/api/version",
                    "/api/live-status",
                    "/api/data-quality",
                    "/api/pro/v1/openapi.json",
                    "/pro/onboarding",
                    "/legal/pro-api",
                ],
            },
            "issued_key_summary_template": {
                "key_id": "<issued_key_id>",
                "label": "<org> pilot",
                "tier": "pro",
                "scopes": scopes,
                "expires_at": "<expires_at>",
                "rotation_due_at": "<rotation_due_at>",
                "rate_per_min": int(limits.get("rate_per_min") or 120),
                "rate_per_day": int(limits.get("rate_per_day") or 10000),
                "max_watchlists_per_key": int(limits.get("max_watchlists_per_key") or 50),
                "max_tickers_per_watchlist": int(limits.get("max_tickers_per_watchlist") or 50),
                "max_request_bytes": int(limits.get("max_request_bytes") or 262144),
            },
            "customer_commands": {
                "status": "curl -fsS https://13flow.eu/api/pro/v1/status -H 'Authorization: Bearer $PRO_TOKEN'",
                "onboarding": "curl -fsS https://13flow.eu/api/pro/v1/onboarding -H 'Authorization: Bearer $PRO_TOKEN'",
                "usage": "curl -fsS 'https://13flow.eu/api/pro/v1/usage?recent_limit=5&route_limit=5' -H 'Authorization: Bearer $PRO_TOKEN'",
                "workspace_overview": "curl -fsS https://13flow.eu/api/pro/v1/workspace/overview -H 'Authorization: Bearer $PRO_TOKEN'",
            },
            "operator_checklist": [
                "Run public, Pro workspace and Pro key lifecycle smokes on the deployed SHA.",
                "Issue the key with least-privilege customer scopes only.",
                "Copy the token once into the customer-approved secure channel.",
                "Send only this handoff pack plus key id, expiry and rotation metadata through normal channels.",
                "Confirm the customer ran /status and /onboarding without sharing the token back.",
                "Record the operator event ids and schedule rotation before rotation_due_at.",
            ],
            "privacy": {
                "tokens_echoed": False,
                "token_hashes_exposed": False,
                "audit_ips_exposed": False,
                "audit_user_agents_exposed": False,
                "payloads_logged": False,
            },
            "production_state": {
                "public_state": live.get("public_state"),
                "latest_13f_quarter": live.get("latest_13f_quarter"),
                "ops_status": ops.get("status"),
                "pilot_fulfillment_status": fulfillment.get("status"),
                "operator_events": health.get("operator_events") or {},
            },
        }

    def _pro_admin_pilot_renewal_payload(closeout: dict, fulfillment: dict) -> dict:
        limits = fulfillment.get("default_limits") or {}
        scopes = list((fulfillment.get("least_privilege_policy") or {}).get("default_customer_scopes") or [])
        verdict = closeout.get("verdict") or {}
        summary = closeout.get("summary") or {}
        verdict_status = verdict.get("status")
        if verdict_status == "hold":
            decision = "pause"
            status = "hold"
            rationale = "Pilot should not be expanded until usage, lifecycle or error issues are resolved."
            rate_per_min = int(limits.get("rate_per_min") or 120)
            rate_per_day = int(limits.get("rate_per_day") or 10000)
            renewal_days = 0
            rotation_days = 0
        elif verdict_status == "expand_candidate":
            decision = "expand"
            status = "ready"
            rationale = "Pilot shows enough repeated product usage to justify a bounded expansion discussion."
            rate_per_min = min(240, max(120, int(limits.get("rate_per_min") or 120) * 2))
            rate_per_day = min(20000, max(10000, int(limits.get("rate_per_day") or 10000) * 2))
            renewal_days = 30
            rotation_days = 21
        else:
            decision = "renew"
            status = "ready"
            rationale = "Pilot is healthy enough to renew at the existing controlled-pilot boundary."
            rate_per_min = int(limits.get("rate_per_min") or 120)
            rate_per_day = int(limits.get("rate_per_day") or 10000)
            renewal_days = 30
            rotation_days = 21
        recommended_terms = {
            "decision": decision,
            "scopes": scopes,
            "rate_per_min": rate_per_min,
            "rate_per_day": rate_per_day,
            "expires_days": renewal_days,
            "rotation_days": rotation_days,
            "max_watchlists_per_key": int(limits.get("max_watchlists_per_key") or 50),
            "max_tickers_per_watchlist": int(limits.get("max_tickers_per_watchlist") or 50),
            "max_request_bytes": int(limits.get("max_request_bytes") or 262144),
        }
        subject = {
            "expand": "13FLOW private pilot expansion recommendation",
            "renew": "13FLOW private pilot renewal recommendation",
            "pause": "13FLOW private pilot pause recommendation",
        }[decision]
        body_lines = [
            f"Recommendation: {decision}.",
            rationale,
            (
                "Observed pilot window: "
                f"{int(summary.get('requests') or 0)} requests, "
                f"{int(summary.get('watchlists') or 0)} watchlists, "
                f"{int(summary.get('snapshots') or 0)} snapshots, "
                f"{int(summary.get('alerts') or 0)} alerts."
            ),
            (
                "Recommended private API terms: "
                f"scopes {', '.join(scopes)}, "
                f"{rate_per_min}/min, {rate_per_day}/day, "
                f"expiry {renewal_days} days, rotation {rotation_days} days."
            ),
            "13FLOW remains a research screen based on public filings and is not investment advice.",
        ]
        return {
            "status": status,
            "generated_at": _now_iso(),
            "read_only": True,
            "scope": "admin:read",
            "tokens_included": False,
            "secrets_included": False,
            "decision": decision,
            "rationale": rationale,
            "source_verdict": verdict,
            "source_summary": summary,
            "recommended_terms": recommended_terms,
            "customer_message": {
                "subject": subject,
                "body_lines": body_lines,
                "requires_operator_review": True,
                "token_included": False,
            },
            "operator_commands": {
                "create_recommended_key": (
                    "sudo -u flowpro /opt/13flow/.venv/bin/python /opt/13flow/run.py "
                    "--pro-db /var/lib/13flow-pro/13flow-pro.db "
                    "--create-api-key \"<org> renewal\" "
                    f"--api-key-scopes {','.join(scopes)} "
                    f"--api-key-rate-per-min {rate_per_min} --api-key-rate-per-day {rate_per_day} "
                    f"--api-key-expires-days {renewal_days} --api-key-rotation-days {rotation_days}"
                ) if decision != "pause" else "Do not issue a renewal key until the hold reasons are resolved.",
                "list_operator_events": (
                    "sudo -u flowpro /opt/13flow/.venv/bin/python /opt/13flow/run.py "
                    "--pro-db /var/lib/13flow-pro/13flow-pro.db --list-operator-events --operator-events-limit 20"
                ),
                "run_key_lifecycle_smoke": "sudo EXPECTED_SHA=$SHA /opt/13flow/deploy/smoke-pro-key-lifecycle.sh",
            },
            "commercial_boundary": {
                "not_investment_advice": True,
                "not_claimed": ["validated alpha", "investment recommendation", "performance guarantee"],
                "operator_review_required_for_production_key": True,
            },
            "privacy": {
                "tokens_echoed": False,
                "token_hashes_exposed": False,
                "audit_ips_exposed": False,
                "audit_user_agents_exposed": False,
                "payloads_logged": False,
            },
        }

    def _pro_admin_release_readiness_payload(
        ops: dict,
        fulfillment: dict,
        handoff: dict,
        closeout: dict,
        renewal: dict,
    ) -> dict:
        ops_verdict = ops.get("verdict") or {}
        closeout_verdict = closeout.get("verdict") or {}
        renewal_terms = renewal.get("recommended_terms") or {}
        blockers: list[str] = []
        notices: list[str] = []

        blockers.extend(list(ops_verdict.get("critical") or []))
        if fulfillment.get("status") != "ready_to_issue_bounded_pilot":
            blockers.append("pilot key issuance is not ready")
        if handoff.get("status") != "ready":
            blockers.append("buyer handoff is not ready")
        if not (handoff.get("token_delivery") or {}).get("operator_delivery_required"):
            blockers.append("token delivery boundary is not operator-controlled")

        if ops_verdict.get("warnings"):
            notices.extend(list(ops_verdict.get("warnings") or []))
        if ops_verdict.get("notices"):
            notices.extend(list(ops_verdict.get("notices") or []))
        if closeout_verdict.get("status") == "hold":
            notices.append("pilot closeout context is hold; use this as operator context, not an automated stop")
        if renewal.get("decision") == "pause":
            notices.append("renewal recommendation is pause for the selected pilot context")

        status = "hold" if blockers else "ready_for_controlled_pilot"
        before_issue = (fulfillment.get("checklist") or {}).get("before_issue") or []
        handoff_checklist = handoff.get("operator_checklist") or []
        commands = fulfillment.get("operator_commands") or {}
        return {
            "status": status,
            "generated_at": _now_iso(),
            "read_only": True,
            "scope": "admin:read",
            "decision": {
                "go": not blockers,
                "blockers": blockers,
                "notices": notices,
                "can_issue_pilot_key": not blockers,
                "can_send_buyer_handoff": not blockers,
                "renewal_decision": renewal.get("decision"),
            },
            "source_statuses": {
                "ops": ops.get("status"),
                "pilot_fulfillment": fulfillment.get("status"),
                "buyer_handoff": handoff.get("status"),
                "pilot_closeout": closeout_verdict.get("status"),
                "pilot_renewal": renewal.get("status"),
            },
            "release_boundary": {
                "controlled_pilot_only": True,
                "browser_auth_self_serve": False,
                "self_serve_payment": False,
                "web_worker_creates_tokens": False,
                "operator_issued_keys": True,
                "operator_delivery_required": True,
                "customer_forbidden_scopes": ["admin:read"],
                "not_investment_advice": True,
            },
            "required_smokes": {
                "public": commands.get("run_public_smoke"),
                "pro_workspace": commands.get("run_pro_workspace_smoke"),
                "pro_key_lifecycle": commands.get("run_key_lifecycle_smoke"),
            },
            "minimum_operator_checklist": list(dict.fromkeys(
                before_issue[:6] + handoff_checklist[:4] + [
                    "Record the final go/no-go decision outside the web worker.",
                    "Do not issue admin:read to customers.",
                ]
            )),
            "commercial_context": {
                "closeout_summary": closeout.get("summary") or {},
                "renewal_terms": renewal_terms,
                "customer_message_token_included": (
                    (renewal.get("customer_message") or {}).get("token_included")
                ),
                "not_claimed": ["validated alpha", "investment recommendation", "performance guarantee"],
            },
            "privacy": {
                "tokens_included": False,
                "secrets_included": False,
                "tokens_echoed": False,
                "token_hashes_exposed": False,
                "audit_ips_exposed": False,
                "audit_user_agents_exposed": False,
                "payloads_logged": False,
            },
            "operator_next_actions": (
                ["Hold pilot release until blockers are cleared."]
                if blockers else [
                    "Run the required smokes on the deployed SHA.",
                    "Issue a least-privilege, expiring pilot key only through the operator CLI.",
                    "Send the buyer handoff without token material in normal channels.",
                    "Schedule rotation before rotation_due_at.",
                ]
            ),
        }

    def _mcp_call_tool(name: str, args: dict) -> dict:
        if name == "product.status":
            return product_status_payload()
        if name == "pro.offer":
            return pro_offer_payload()
        if name == "funds.list":
            s = store()
            try:
                rows = _fund_rows(s, _public_active_ciks(s))
                return {"funds": rows}
            finally:
                s.close()
        if name == "funds.get":
            cik = clean_cik(args.get("cik"))
            s = store()
            try:
                pf = s.load_portfolio(cik)
                if pf is None:
                    return {"error": "not_found"}
                frow = filing_row_for(s, cik, pf.report_date)
                return {
                    "fund": {"cik": cik, "label": pf.fund_label},
                    "filing": filing_payload(frow),
                    "positions": [position_payload(p) for p in pf.positions.values()],
                }
            finally:
                s.close()
        if name == "stocks.get":
            return _stock_payload(str(args.get("ticker") or ""))
        if name == "watchlist.preview":
            return _watchlist_payload(args.get("tickers") or [], limit=25)
        if name == "watchlist.discover":
            return _watchlist_discovery_payload(
                clean_int(args.get("limit"), 25, 1, 50),
                _watchlist_discovery_filters(args),
            )
        if name == "signals.history":
            from .research import HISTORY_FILENAME, read_signal_history
            rows = read_signal_history(
                os.path.join(_cache_dir, HISTORY_FILENAME),
                limit=int(args.get("limit") or 100),
                ticker=args.get("ticker"),
                window_days=args.get("window"),
            )
            return {"history": rows, "count": len(rows)}
        if name == "methodology.confluence_v1":
            from .research import confluence_v1_spec
            return confluence_v1_spec(_git_sha())
        if name == "data_quality.get":
            threshold = float(args.get("threshold") or 100.0)
            limit = int(args.get("limit") or 100)
            s = store()
            try:
                active = _public_active_ciks(s)
                return data_quality_report(
                    s, aum_jump_threshold=threshold, limit=limit,
                    active_ciks=active, include_gate=True,
                )
            finally:
                s.close()
        return {"error": "unknown_tool"}

    @app.post("/api/mcp")
    def mcp_ep():
        req = request.get_json(silent=True) or {}
        mid = req.get("id")
        method = req.get("method")
        try:
            if method == "initialize":
                result = {
                    "protocolVersion": "2024-11-05",
                    "serverInfo": {"name": "13flow-readonly", "version": _git_sha()},
                    "capabilities": {"tools": {}},
                }
            elif method == "tools/list":
                result = {"tools": _mcp_tools()}
            elif method == "tools/call":
                params = req.get("params") or {}
                payload = _mcp_call_tool(params.get("name", ""), params.get("arguments") or {})
                result = {
                    "content": [{"type": "text", "text": jsonify(payload).get_data(as_text=True)}],
                    "structuredContent": payload,
                    "isError": bool(isinstance(payload, dict) and payload.get("error")),
                }
            else:
                return jsonify({"jsonrpc": "2.0", "id": mid,
                                "error": {"code": -32601, "message": "method not found"}})
            return jsonify({"jsonrpc": "2.0", "id": mid, "result": result})
        except Exception as exc:  # noqa: BLE001
            app.logger.error("MCP request failed (%s)", type(exc).__name__)
            return jsonify({"jsonrpc": "2.0", "id": mid,
                            "error": {"code": -32603, "message": "internal error"}}), 500

    if pro_enabled:
        @app.get("/api/pro/v1/status")
        @pro_required("funds:read")
        def pro_status_ep():
            key = request.pro_api_key
            return jsonify({
                "api": "13flow-pro",
                "version": "v1",
                "key": {
                    "id": key.key_id,
                    "label": key.label,
                    "tier": key.tier,
                    "scopes": list(key.scopes),
                    "rate_per_min": key.rate_per_min,
                    "rate_per_day": key.rate_per_day,
                    "created_at": key.created_at,
                    "expires_at": key.expires_at,
                    "rotation_due_at": key.rotation_due_at,
                },
                "key_lifecycle": {
                    "expires_at": key.expires_at,
                    "rotation_due_at": key.rotation_due_at,
                    "rotation_required": _iso_due(key.rotation_due_at),
                    "rotation_policy": "default reminder is 90 days from issue unless the operator overrides it",
                },
                "workspace_limits": _pro_workspace_limits_payload(),
            })

        @app.get("/api/pro/v1/usage")
        @pro_required("funds:read")
        def pro_usage_ep():
            key = request.pro_api_key
            recent_limit = clean_int(request.args.get("recent_limit"), 25, 1, 100)
            route_limit = clean_int(request.args.get("route_limit"), 15, 1, 50)
            with ProAPIStore(pro_db_path) as ps:
                report = ps.usage_report(
                    key.key_id,
                    recent_limit=recent_limit,
                    route_limit=route_limit,
                )
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "request": {
                        "recent_limit": recent_limit,
                        "route_limit": route_limit,
                    },
                },
                "usage": report,
            })

        @app.get("/api/pro/v1/onboarding")
        @pro_required("funds:read")
        def pro_onboarding_ep():
            key = request.pro_api_key
            scopes = set(key.scopes)
            workspace_enabled = "workspace:write" in scopes
            quality_enabled = "quality:read" in scopes
            base_url = request.url_root.rstrip("/") + "/api/pro/v1"
            endpoint_checks = [
                {
                    "id": "status",
                    "method": "GET",
                    "path": "/status",
                    "available": True,
                    "required_scope": "funds:read",
                },
                {
                    "id": "funds",
                    "method": "GET",
                    "path": "/funds",
                    "available": True,
                    "required_scope": "funds:read",
                },
                {
                    "id": "usage",
                    "method": "GET",
                    "path": "/usage",
                    "available": True,
                    "required_scope": "funds:read",
                },
                {
                    "id": "data_quality",
                    "method": "GET",
                    "path": "/data-quality",
                    "available": quality_enabled,
                    "required_scope": "quality:read",
                },
                {
                    "id": "workspace_overview",
                    "method": "GET",
                    "path": "/workspace/overview",
                    "available": workspace_enabled,
                    "required_scope": "workspace:write",
                },
                {
                    "id": "workspace_report",
                    "method": "GET",
                    "path": "/workspace/report",
                    "available": workspace_enabled,
                    "required_scope": "workspace:write",
                },
                {
                    "id": "workspace_export",
                    "method": "GET",
                    "path": "/workspace/export",
                    "available": workspace_enabled,
                    "required_scope": "workspace:write",
                },
            ]
            next_actions = [
                "Store the token server-side or in a secret manager; never place it in a URL.",
                "Run the status check and confirm the returned key id matches your onboarding note.",
                "Start with bounded read calls before enabling scheduled workspace snapshots.",
                "Keep the validation boundary visible: 13FLOW does not claim validated alpha.",
            ]
            if workspace_enabled:
                next_actions.append("Create a first workspace watchlist and snapshot it manually before scheduling alerts.")
            else:
                next_actions.append("Ask the operator to add workspace:write before using saved watchlists, reports or exports.")
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "generated_at": _now_iso(),
                    "workspace_scope": "api_key",
                },
                "key": {
                    "id": key.key_id,
                    "label": key.label,
                    "tier": key.tier,
                    "scopes": list(key.scopes),
                    "rate_per_min": key.rate_per_min,
                    "rate_per_day": key.rate_per_day,
                    "created_at": key.created_at,
                    "expires_at": key.expires_at,
                    "rotation_due_at": key.rotation_due_at,
                },
                "diagnostic": {
                    "status": "ready",
                    "token_echoed": False,
                    "workspace_enabled": workspace_enabled,
                    "quality_enabled": quality_enabled,
                    "self_serve_checkout": False,
                    "human_review_required_for_routine_publication": False,
                },
                "key_lifecycle": {
                    "expires_at": key.expires_at,
                    "rotation_due_at": key.rotation_due_at,
                    "rotation_required": _iso_due(key.rotation_due_at),
                    "expired_keys_fail_closed": True,
                },
                "limits": _pro_workspace_limits_payload(),
                "endpoints": {
                    "base_url": base_url,
                    "openapi": f"{base_url}/openapi.json",
                    "checks": endpoint_checks,
                },
                "quick_checks": [
                    f"curl -fsS {base_url}/status -H 'Authorization: Bearer $PRO_TOKEN'",
                    f"curl -fsS {base_url}/usage -H 'Authorization: Bearer $PRO_TOKEN'",
                    f"curl -fsS {base_url}/funds -H 'Authorization: Bearer $PRO_TOKEN'",
                    f"curl -fsS {base_url}/workspace/overview -H 'Authorization: Bearer $PRO_TOKEN'",
                ],
                "next_actions": next_actions,
                "security": {
                    "credential_headers": ["Authorization: Bearer <token>", "X-13FLOW-Key: <token>"],
                    "token_in_url_allowed": False,
                    "browser_storage": "sessionStorage only for the optional cockpit UI; server integrations should use secret storage",
                    "audit": "accepted, denied and rate-limited private API requests create audit rows",
                },
                "truth_boundary": {
                    "source": "SEC EDGAR-derived filings",
                    "not_investment_advice": True,
                    "not_claimed": ["validated alpha", "complete shorts", "real-time holdings"],
                },
            })

        @app.get("/api/pro/v1/funds")
        @pro_required("funds:read")
        def pro_funds_ep():
            s = store()
            try:
                active = _public_active_ciks(s)
                rows = _fund_rows(s, active)
                quality = data_quality_report(s, limit=500, active_ciks=active, include_gate=True)
                gate = quality["quality_gate"]
                warnings_by_cik = {}
                for w in quality["warnings"]:
                    warnings_by_cik.setdefault(w["fund"]["cik"], []).append(w)
                for w in quality.get("freshness_warnings", []):
                    warnings_by_cik.setdefault(w["fund"]["cik"], []).append(w)
                for w in quality.get("duplicate_label_warnings", []):
                    for f in w.get("funds", []):
                        warnings_by_cik.setdefault(f["cik"], []).append(w)
                timelines = s.fund_value_timelines(active)
                out = []
                for r in rows:
                    cik = r["cik"]
                    series = timelines[cik]
                    latest = series[-1] if series else None
                    out.append({
                        "cik": cik,
                        "label": r["label"],
                        "manager": r["manager"],
                        "latest_quarter": latest["report_date"] if latest else None,
                        "n_quarters": len(series),
                        "aum": latest["total_value"] if latest else None,
                        "n_positions": latest["n_positions"] if latest else None,
                        "aum_series": [{"q": x["report_date"], "aum": x["total_value"],
                                        "n_positions": x["n_positions"]} for x in series],
                        "quality_warnings": warnings_by_cik.get(cik, []),
                    })
                return jsonify({
                    "meta": {
                        "api": "13flow-pro",
                        "version": "v1",
                        "git_sha": _git_sha(),
                        "methodology": pro_methodology(quality["parameters"]["aum_jump_threshold"]),
                    },
                    "quality_summary": quality["summary"],
                    "quality_gate": gate["summary"],
                    "funds": out,
                })
            finally:
                s.close()

        @app.get("/api/pro/v1/fund/<cik>")
        @pro_required("funds:read")
        def pro_fund_ep(cik):
            cik = clean_cik(cik)
            basis = clean_date(request.args.get("basis"))
            include_holds = clean_bool(request.args.get("include_holds"), True)
            limit_positions = clean_int(request.args.get("limit_positions"), 1000, 1, 1000)
            limit_moves = clean_int(request.args.get("limit_moves"), 2000, 1, 2000)
            s = store()
            try:
                pf = s.load_portfolio(cik, basis)
                if pf is None:
                    return jsonify({"error": "not_found"}), 404
                current_filing = filing_row_for(s, cik, pf.report_date)
                prev_q = s.previous_quarter(cik, pf.report_date)
                prev = s.load_portfolio(cik, prev_q) if prev_q else Portfolio(
                    cik=cik, fund_label=pf.fund_label, report_date="", form="")
                prev_filing = filing_row_for(s, cik, prev_q) if prev_q else None
                diff = diff_portfolios(prev, pf)
                active = _public_active_ciks(s)
                quality = data_quality_report(s, limit=500, active_ciks=active)
                fund_warnings = [
                    w for w in quality["warnings"] if w["fund"]["cik"] == cik
                ]
                fund_warnings.extend(
                    w for w in quality.get("amendment_warnings", []) if w["fund"]["cik"] == cik
                )
                fund_warnings.extend(
                    w for w in quality.get("freshness_warnings", [])
                    if w["fund"]["cik"] == cik
                )
                fund_warnings.extend(
                    w for w in quality.get("duplicate_label_warnings", [])
                    if any(f["cik"] == cik for f in w.get("funds", []))
                )
                frow = s.fund_row(cik) or {}
                positions = sorted(pf.positions.values(), key=lambda p: p.value_usd, reverse=True)
                changes = sorted(
                    diff.changes,
                    key=lambda c: (c.move.value == Move.HOLD.value,
                                   -max(c.curr_value, c.prev_value)),
                )
                if not include_holds:
                    changes = [c for c in changes if c.move != Move.HOLD]
                counts = {m.value: len(diff.by_move(m)) for m in Move}
                return jsonify({
                    "meta": {
                        "api": "13flow-pro",
                        "version": "v1",
                        "git_sha": _git_sha(),
                        "methodology": pro_methodology(quality["parameters"]["aum_jump_threshold"]),
                        "request": {
                            "basis": basis,
                            "include_holds": include_holds,
                            "limit_positions": limit_positions,
                            "limit_moves": limit_moves,
                        },
                    },
                    "fund": {
                        "cik": cik,
                        "label": pf.fund_label,
                        "manager": frow.get("manager"),
                    },
                    "filing": filing_payload(current_filing),
                    "previous_filing": filing_payload(prev_filing),
                    "portfolio": {
                        "report_date": pf.report_date,
                        "form": pf.form,
                        "aum": pf.total_value,
                        "n_positions": len(pf.positions),
                        "positions_total": len(positions),
                        "positions_returned": min(len(positions), limit_positions),
                        "positions": [position_payload(p) for p in positions[:limit_positions]],
                    },
                    "moves": {
                        "status": diff.status,
                        "previous_report_date": prev_q,
                        "current_report_date": pf.report_date,
                        "counts": counts,
                        "changes_total": len(changes),
                        "changes_returned": min(len(changes), limit_moves),
                        "changes": [change_payload(c) for c in changes[:limit_moves]],
                    },
                    "quality": {
                        "summary": {
                            "fund_warnings": len(fund_warnings),
                            "global_aum_jump_warnings": quality["summary"]["aum_jump_warnings"],
                            "global_stale_funds": quality["summary"]["stale_funds"],
                            "global_duplicate_labels": quality["summary"]["duplicate_labels"],
                            "global_unit_scale_candidates": quality["summary"]["unit_scale_candidates"],
                        },
                        "warnings": fund_warnings,
                    },
                })
            finally:
                s.close()

        @app.get("/api/pro/v1/data-quality")
        @pro_required("quality:read")
        def pro_data_quality_ep():
            threshold = clean_float(request.args.get("threshold"), 100.0, 2.0, 10000.0)
            limit = clean_int(request.args.get("limit"), 100, 1, 500)
            s = store()
            try:
                active = _public_active_ciks(s)
                report = data_quality_report(
                    s, aum_jump_threshold=threshold, limit=limit,
                    active_ciks=active, include_gate=True,
                )
                return jsonify({
                    "meta": {"api": "13flow-pro", "version": "v1", "git_sha": _git_sha()},
                    "report": report,
                })
            finally:
                s.close()

        @app.get("/api/pro/v1/watchlist")
        @pro_required("funds:read")
        def pro_watchlist_ep():
            payload = _watchlist_payload(request.args.get("tickers") or "", limit=50)
            return jsonify({
                "meta": {"api": "13flow-pro", "version": "v1", "git_sha": _git_sha()},
                "watchlist": payload,
            })

        @app.get("/api/pro/v1/watchlist/discover")
        @pro_required("funds:read")
        def pro_watchlist_discover_ep():
            payload = _watchlist_discovery_payload(
                clean_int(request.args.get("limit"), 50, 1, 100),
                _watchlist_discovery_filters(request.args),
            )
            return jsonify({
                "meta": {"api": "13flow-pro", "version": "v1", "git_sha": _git_sha()},
                "watchlist": payload,
            })

        @app.get("/api/pro/v1/workspace/overview")
        @pro_required("workspace:write")
        def pro_workspace_overview_ep():
            key = request.pro_api_key
            with ProAPIStore(pro_db_path) as ps:
                summary = ps.workspace_summary(key.key_id)
                recent_alerts = ps.list_workspace_alerts(key.key_id, status="open", limit=10)
                recent_activity = ps.list_workspace_activity(key.key_id, limit=10)
                watchlists = ps.list_watchlists(key.key_id)
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "workspace_scope": "api_key",
                    "ui_exposed": False,
                    "automation": "manual_snapshot_only",
                    "workspace_limits": _pro_workspace_limits_payload(),
                },
                "summary": summary,
                "recent_alerts": recent_alerts,
                "recent_activity": recent_activity,
                "watchlists": watchlists[:50],
            })

        @app.get("/api/pro/v1/workspace/export")
        @pro_required("workspace:write")
        def pro_workspace_export_ep():
            from werkzeug.exceptions import BadRequest
            key = request.pro_api_key
            fmt = str(request.args.get("format") or "json").strip().lower()
            if fmt not in {"json", "csv"}:
                raise BadRequest("format must be json or csv")
            include_signals = clean_bool(request.args.get("include_signals"), False)
            with ProAPIStore(pro_db_path) as ps:
                payload = _workspace_export_payload(ps, key.key_id, include_signals=include_signals)
            payload["meta"]["format"] = fmt
            if fmt == "json":
                return jsonify(payload)
            csv_body = _workspace_export_csv(payload)
            filename = "13flow-workspace-export.csv"
            return Response(
                csv_body,
                mimetype="text/csv",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )

        @app.get("/api/pro/v1/workspace/report")
        @pro_required("workspace:write")
        def pro_workspace_report_ep():
            key = request.pro_api_key
            watchlist_id = (
                _clean_workspace_id(request.args.get("watchlist_id"))
                if request.args.get("watchlist_id") else None
            )
            with ProAPIStore(pro_db_path) as ps:
                payload = _workspace_report_payload(
                    ps, key.key_id, watchlist_id=watchlist_id,
                )
            if payload is None:
                return jsonify({"error": "not_found"}), 404
            return jsonify(payload)

        @app.get("/api/pro/v1/workspace/activity")
        @pro_required("workspace:write")
        def pro_workspace_activity_ep():
            key = request.pro_api_key
            limit = clean_int(request.args.get("limit"), 50, 1, 100)
            event_type = _clean_workspace_activity_filter(request.args.get("event_type"))
            entity_type = _clean_workspace_activity_filter(request.args.get("entity_type"))
            with ProAPIStore(pro_db_path) as ps:
                activity = ps.list_workspace_activity(
                    key.key_id, limit=limit, event_type=event_type, entity_type=entity_type,
                )
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "limit": limit,
                    "event_type": event_type,
                    "entity_type": entity_type,
                },
                "activity": activity,
            })

        @app.get("/api/pro/v1/workspace/alerts")
        @pro_required("workspace:write")
        def pro_workspace_alerts_ep():
            key = request.pro_api_key
            status = _clean_workspace_alert_status(request.args.get("status"), allow_all=True)
            limit = clean_int(request.args.get("limit"), 50, 1, 100)
            watchlist_id = (
                _clean_workspace_id(request.args.get("watchlist_id"))
                if request.args.get("watchlist_id") else None
            )
            with ProAPIStore(pro_db_path) as ps:
                alerts = ps.list_workspace_alerts(
                    key.key_id, status=status, limit=limit, watchlist_id=watchlist_id,
                )
                summary = ps.workspace_alert_summary(key.key_id)
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "status": status or "all",
                    "limit": limit,
                },
                "summary": summary,
                "alerts": alerts,
            })

        @app.patch("/api/pro/v1/workspace/alerts/<alert_id>")
        @pro_required("workspace:write")
        def pro_workspace_alert_update_ep(alert_id):
            key = request.pro_api_key
            alert_id = _clean_workspace_id(alert_id)
            payload = request.get_json(silent=True) or {}
            status = _clean_workspace_alert_status(payload.get("status"))
            with ProAPIStore(pro_db_path) as ps:
                try:
                    alert = ps.update_workspace_alert_status(key.key_id, alert_id, status)
                except ValueError:
                    return jsonify({
                        "error": "inactive_alert",
                        "detail": "inactive signal; create a fresh snapshot to reassess it",
                    }), 409
                if alert is not None:
                    event_type = "alert.reopened" if status == "open" else f"alert.{status}"
                    ps.record_workspace_activity(
                        key.key_id,
                        event_type,
                        "alert",
                        alert["id"],
                        f"Alert {status}: {alert['ticker']}",
                        detail={
                            "ticker": alert["ticker"],
                            "action": alert["action"],
                            "status": status,
                            "watchlist_id": alert["watchlist_id"],
                            "snapshot_id": alert["snapshot_id"],
                        },
                    )
            if alert is None:
                return jsonify({"error": "not_found"}), 404
            return jsonify({
                "meta": {"api": "13flow-pro", "version": "v1", "git_sha": _git_sha()},
                "alert": alert,
            })

        @app.get("/api/pro/v1/workspace/watchlists")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_list_ep():
            key = request.pro_api_key
            items = _pro_store_call(lambda ps: ps.list_watchlists(key.key_id))
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "workspace_scope": "api_key",
                    "ui_exposed": False,
                    "workspace_limits": _pro_workspace_limits_payload(),
                },
                "watchlists": items,
            })

        @app.post("/api/pro/v1/workspace/watchlists")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_create_ep():
            key = request.pro_api_key
            payload = _clean_saved_watchlist_payload(request.get_json(silent=True) or {})
            with ProAPIStore(pro_db_path) as ps:
                try:
                    item = ps.create_watchlist(
                        key.key_id,
                        payload["name"],
                        payload["tickers"],
                        filters=payload["filters"],
                        alert_policy=payload["alert_policy"],
                        notes=payload["notes"],
                        max_watchlists=pro_workspace_max_watchlists,
                    )
                except WorkspaceQuotaExceeded:
                    return jsonify({
                        "error": "workspace_quota_exceeded",
                        "detail": "saved watchlist limit reached",
                        "workspace_limits": _pro_workspace_limits_payload(),
                    }), 409
                ps.record_workspace_activity(
                    key.key_id,
                    "watchlist.created",
                    "watchlist",
                    item["id"],
                    f"Watchlist created: {item['name']}",
                    detail={
                        "name": item["name"],
                        "tickers": item["tickers"],
                        "filters": item["filters"],
                    },
                )
            return jsonify({
                "meta": {"api": "13flow-pro", "version": "v1", "git_sha": _git_sha()},
                "watchlist": item,
            }), 201

        @app.get("/api/pro/v1/workspace/watchlists/<watchlist_id>")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_get_ep(watchlist_id):
            key = request.pro_api_key
            watchlist_id = _clean_workspace_id(watchlist_id)
            item = _pro_store_call(lambda ps: ps.get_watchlist(key.key_id, watchlist_id))
            if item is None:
                return jsonify({"error": "not_found"}), 404
            return jsonify({
                "meta": {"api": "13flow-pro", "version": "v1", "git_sha": _git_sha()},
                "watchlist": item,
            })

        @app.put("/api/pro/v1/workspace/watchlists/<watchlist_id>")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_put_ep(watchlist_id):
            key = request.pro_api_key
            watchlist_id = _clean_workspace_id(watchlist_id)
            payload = _clean_saved_watchlist_payload(request.get_json(silent=True) or {})
            with ProAPIStore(pro_db_path) as ps:
                item = ps.update_watchlist(
                    key.key_id,
                    watchlist_id,
                    payload["name"],
                    payload["tickers"],
                    filters=payload["filters"],
                    alert_policy=payload["alert_policy"],
                    notes=payload["notes"],
                )
                if item is not None:
                    ps.record_workspace_activity(
                        key.key_id,
                        "watchlist.updated",
                        "watchlist",
                        watchlist_id,
                        f"Watchlist updated: {item['name']}",
                        detail={
                            "name": item["name"],
                            "tickers": item["tickers"],
                            "filters": item["filters"],
                        },
                    )
            if item is None:
                return jsonify({"error": "not_found"}), 404
            return jsonify({
                "meta": {"api": "13flow-pro", "version": "v1", "git_sha": _git_sha()},
                "watchlist": item,
            })

        def _delete_saved_watchlist_response(watchlist_id):
            key = request.pro_api_key
            watchlist_id = _clean_workspace_id(watchlist_id)
            with ProAPIStore(pro_db_path) as ps:
                item = ps.get_watchlist(key.key_id, watchlist_id)
                if item is None:
                    return jsonify({"error": "not_found"}), 404
                deleted = ps.delete_watchlist(key.key_id, watchlist_id)
                if deleted:
                    ps.record_workspace_activity(
                        key.key_id,
                        "watchlist.deleted",
                        "watchlist",
                        watchlist_id,
                        f"Watchlist deleted: {item['name']}",
                        detail={
                            "name": item["name"],
                            "tickers": item["tickers"],
                        },
                    )
            return jsonify({
                "meta": {"api": "13flow-pro", "version": "v1", "git_sha": _git_sha()},
                "deleted": True,
                "id": watchlist_id,
            })

        @app.delete("/api/pro/v1/workspace/watchlists/<watchlist_id>")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_delete_ep(watchlist_id):
            return _delete_saved_watchlist_response(watchlist_id)

        @app.post("/api/pro/v1/workspace/watchlists/<watchlist_id>/delete")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_post_delete_ep(watchlist_id):
            return _delete_saved_watchlist_response(watchlist_id)

        @app.get("/api/pro/v1/workspace/watchlists/<watchlist_id>/preview")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_preview_ep(watchlist_id):
            key = request.pro_api_key
            watchlist_id = _clean_workspace_id(watchlist_id)
            item = _pro_store_call(lambda ps: ps.get_watchlist(key.key_id, watchlist_id))
            if item is None:
                return jsonify({"error": "not_found"}), 404
            payload = _watchlist_payload(item["tickers"], limit=50)
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "saved_watchlist_id": watchlist_id,
                    "saved_watchlist_name": item["name"],
                },
                "watchlist": payload,
            })

        @app.get("/api/pro/v1/workspace/watchlists/<watchlist_id>/signals")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_signals_ep(watchlist_id):
            key = request.pro_api_key
            watchlist_id = _clean_workspace_id(watchlist_id)
            item = _pro_store_call(lambda ps: ps.get_watchlist(key.key_id, watchlist_id))
            if item is None:
                return jsonify({"error": "not_found"}), 404
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "saved_watchlist_id": watchlist_id,
                    "saved_watchlist_name": item["name"],
                },
                "signals": _saved_watchlist_signals_payload(item),
            })

        @app.post("/api/pro/v1/workspace/watchlists/<watchlist_id>/signals/snapshot")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_signals_snapshot_ep(watchlist_id):
            key = request.pro_api_key
            watchlist_id = _clean_workspace_id(watchlist_id)
            with ProAPIStore(pro_db_path) as ps:
                item = ps.get_watchlist(key.key_id, watchlist_id)
                if item is None:
                    return jsonify({"error": "not_found"}), 404
                previous_rows = ps.list_signal_snapshots(
                    key.key_id, watchlist_id, limit=1, include_signals=True,
                )
                previous = previous_rows[0] if previous_rows else None
                signals = _saved_watchlist_signals_payload(item)
                snapshot = ps.create_signal_snapshot(
                    key.key_id, watchlist_id, signals, max_snapshots=100,
                )
                alerts = ps.upsert_workspace_alerts(
                    key.key_id, watchlist_id, snapshot["id"], signals,
                )
                delta = signal_delta(signals, previous)
                ps.record_workspace_activity(
                    key.key_id,
                    "signals.snapshot",
                    "watchlist",
                    watchlist_id,
                    f"Signal snapshot: {item['name']}",
                    detail={
                        "snapshot_id": snapshot["id"],
                        "signal_count": len(snapshot["tickers"]),
                        "alerts": alerts,
                        "delta": {
                            "added": len(delta["added_tickers"]),
                            "removed": len(delta["removed_tickers"]),
                            "changed_actions": len(delta["changed_actions"]),
                            "changed_scores": len(delta["changed_scores"]),
                        },
                    },
                )
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "saved_watchlist_id": watchlist_id,
                    "saved_watchlist_name": item["name"],
                    "history_retention_snapshots": 100,
                },
                "snapshot": snapshot,
                "delta": delta,
                "alerts": alerts,
            }), 201

        @app.get("/api/pro/v1/workspace/watchlists/<watchlist_id>/signals/history")
        @pro_required("workspace:write")
        def pro_workspace_watchlists_signals_history_ep(watchlist_id):
            key = request.pro_api_key
            watchlist_id = _clean_workspace_id(watchlist_id)
            limit = clean_int(request.args.get("limit"), 20, 1, 100)
            include_signals = clean_bool(request.args.get("include_signals"), False)
            with ProAPIStore(pro_db_path) as ps:
                item = ps.get_watchlist(key.key_id, watchlist_id)
                if item is None:
                    return jsonify({"error": "not_found"}), 404
                history = ps.list_signal_snapshots(
                    key.key_id, watchlist_id, limit=limit, include_signals=include_signals,
                )
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "saved_watchlist_id": watchlist_id,
                    "saved_watchlist_name": item["name"],
                    "include_signals": include_signals,
                    "limit": limit,
                },
                "history": history,
            })

        def _admin_key_public_row(row: dict) -> dict:
            return {
                "id": row.get("key_id") or row.get("id"),
                "label": row.get("label") or "",
                "contact_email": row.get("contact_email") or "",
                "scopes": str(row.get("scopes") or "").split(),
                "tier": row.get("tier") or "pro",
                "rate_per_min": int(row.get("rate_per_min") or 0),
                "rate_per_day": int(row.get("rate_per_day") or 0),
                "created_at": row.get("created_at"),
                "expires_at": row.get("expires_at"),
                "rotation_due_at": row.get("rotation_due_at"),
                "revoked_at": row.get("revoked_at"),
                "last_used_at": row.get("last_used_at"),
                "revoked": bool(row.get("revoked_at")),
            }

        def _admin_keys_payload(ps: ProAPIStore) -> dict:
            return {
                "keys": [_admin_key_public_row(row) for row in ps.list_keys()],
                "privacy": {
                    "tokens_included": False,
                    "token_hashes_exposed": False,
                    "payloads_logged": False,
                },
            }

        @app.get("/api/pro/v1/admin/health")
        @pro_required("admin:read")
        def pro_admin_health_ep():
            key = request.pro_api_key
            with ProAPIStore(pro_db_path) as ps:
                health = ps.admin_health()
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                },
                "health": health,
            })

        @app.get("/api/pro/v1/admin/keys")
        @pro_required("admin:read")
        def pro_admin_keys_ep():
            key = request.pro_api_key
            with ProAPIStore(pro_db_path) as ps:
                keys = _admin_keys_payload(ps)
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                    "read_only": True,
                },
                "key_management": keys,
            })

        @app.post("/api/pro/v1/admin/keys")
        @pro_required("admin:write")
        def pro_admin_create_key_ep():
            key = request.pro_api_key
            payload = request.get_json(silent=True) or {}
            label = str(payload.get("label") or "").strip()[:120]
            contact_email = str(payload.get("contact_email") or "").strip()[:200]
            scopes_raw = payload.get("scopes") or ["funds:read", "quality:read", "workspace:write"]
            if isinstance(scopes_raw, str):
                scopes = [s.strip() for s in scopes_raw.split(",") if s.strip()]
            else:
                scopes = [str(s).strip() for s in scopes_raw if str(s).strip()]
            allowed_scopes = {"funds:read", "quality:read", "workspace:write"}
            scopes = list(dict.fromkeys(scopes or ["funds:read", "quality:read"]))
            if not label:
                return jsonify({"error": "label_required"}), 400
            try:
                validate_email_recipient(contact_email)
            except AddressError:
                return jsonify({"error": "valid_contact_email_required"}), 400
            if any(scope not in allowed_scopes for scope in scopes):
                return jsonify({"error": "invalid_scope", "allowed_scopes": sorted(allowed_scopes)}), 400
            rate_per_min = clean_int(payload.get("rate_per_min"), 120, 1, 1000)
            rate_per_day = clean_int(payload.get("rate_per_day"), 10000, 1, 1000000)
            expires_days = clean_int(payload.get("expires_days"), 30, 1, 365)
            rotation_days = clean_int(payload.get("rotation_days"), 21, 1, 365)
            with ProAPIStore(pro_db_path) as ps:
                token, created = ps.create_key(
                    label=label,
                    contact_email=contact_email,
                    scopes=scopes,
                    rate_per_min=rate_per_min,
                    rate_per_day=rate_per_day,
                    expires_days=expires_days,
                    rotation_days=rotation_days,
                    actor="admin_web",
                )
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:write",
                    "read_only": False,
                },
                "created_key": {
                    "id": created.key_id,
                    "label": created.label,
                    "contact_email": contact_email,
                    "scopes": list(created.scopes),
                    "rate_per_min": created.rate_per_min,
                    "rate_per_day": created.rate_per_day,
                    "expires_at": created.expires_at,
                    "rotation_due_at": created.rotation_due_at,
                    "token": token,
                    "token_shown_once": True,
                    "token_stored": False,
                },
            }), 201

        @app.post("/api/pro/v1/admin/keys/<key_id>/revoke")
        @pro_required("admin:write")
        def pro_admin_revoke_key_ep(key_id):
            key = request.pro_api_key
            safe_key_id = str(key_id or "").strip()
            if safe_key_id == key.key_id:
                return jsonify({"error": "cannot_revoke_current_admin_key"}), 400
            with ProAPIStore(pro_db_path) as ps:
                revoked = ps.revoke_key(safe_key_id, actor="admin_web")
                keys = _admin_keys_payload(ps)
            if not revoked:
                return jsonify({"error": "key_not_found_or_already_revoked"}), 404
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:write",
                    "read_only": False,
                },
                "revoked_key_id": safe_key_id,
                "key_management": keys,
            })

        @app.get("/api/pro/v1/admin/ops")
        @pro_required("admin:read")
        def pro_admin_ops_ep():
            key = request.pro_api_key
            live = live_status_payload()
            with ProAPIStore(pro_db_path) as ps:
                health = ps.admin_health()
                automation = ps.workspace_automation_summary(max_due=25)
            ops = _pro_admin_ops_payload(live, health, automation)
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                    "read_only": True,
                },
                "ops": ops,
            })

        @app.get("/api/pro/v1/admin/pilot-fulfillment")
        @pro_required("admin:read")
        def pro_admin_pilot_fulfillment_ep():
            key = request.pro_api_key
            live = live_status_payload()
            with ProAPIStore(pro_db_path) as ps:
                health = ps.admin_health()
                automation = ps.workspace_automation_summary(max_due=25)
            ops = _pro_admin_ops_payload(live, health, automation)
            fulfillment = _pro_admin_pilot_fulfillment_payload(live, health, ops)
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                    "read_only": True,
                },
                "pilot_fulfillment": fulfillment,
            })

        @app.get("/api/pro/v1/admin/buyer-handoff")
        @pro_required("admin:read")
        def pro_admin_buyer_handoff_ep():
            key = request.pro_api_key
            live = live_status_payload()
            with ProAPIStore(pro_db_path) as ps:
                health = ps.admin_health()
                automation = ps.workspace_automation_summary(max_due=25)
            ops = _pro_admin_ops_payload(live, health, automation)
            handoff = _pro_admin_buyer_handoff_payload(live, health, ops)
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                    "read_only": True,
                },
                "buyer_handoff": handoff,
            })

        @app.get("/api/pro/v1/admin/release-readiness")
        @pro_required("admin:read")
        def pro_admin_release_readiness_ep():
            key = request.pro_api_key
            key_id = str(request.args.get("key_id") or "").strip() or None
            days = clean_int(request.args.get("days"), 7, 1, 30)
            include = str(request.args.get("include") or "").strip().lower()
            live = live_status_payload()
            with ProAPIStore(pro_db_path) as ps:
                health = ps.admin_health()
                automation = ps.workspace_automation_summary(max_due=25)
                closeout = ps.pilot_closeout_report(key_id=key_id, days=days, key_limit=10)
            ops = _pro_admin_ops_payload(live, health, automation)
            fulfillment = _pro_admin_pilot_fulfillment_payload(live, health, ops)
            handoff = _pro_admin_buyer_handoff_payload(live, health, ops)
            closeout["public_context"] = {
                "public_state": live.get("public_state"),
                "latest_13f_quarter": live.get("latest_13f_quarter"),
                "ops_status": ops.get("status"),
                "quality_status": ((ops.get("public_data") or {}).get("quality_summary") or {}).get("status"),
                "trusted_funds": ((ops.get("public_data") or {}).get("quality_summary") or {}).get("trusted_funds"),
            }
            renewal = _pro_admin_pilot_renewal_payload(closeout, fulfillment)
            release = _pro_admin_release_readiness_payload(ops, fulfillment, handoff, closeout, renewal)
            payload = {
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                    "read_only": True,
                },
                "release_readiness": release,
            }
            if include in {"surface", "all"}:
                closeout["operator_next_actions"] = [
                    "Share only the closeout summary and issued key metadata, never the token.",
                    "Use expand_candidate as a sales follow-up signal, not as investment-performance evidence.",
                    "If verdict is hold, resolve lifecycle, errors or missing usage before expanding the pilot.",
                    "Keep data-quality and legal evidence links visible in renewal notes.",
                ]
                payload.update({
                    "ops": ops,
                    "pilot_fulfillment": fulfillment,
                    "buyer_handoff": handoff,
                    "pilot_closeout": closeout,
                    "pilot_renewal": renewal,
                    "pilot_request_assist": pilot_request_assist_payload(None),
                })
            return jsonify(payload)

        @app.get("/api/pro/v1/admin/pilot-closeout")
        @pro_required("admin:read")
        def pro_admin_pilot_closeout_ep():
            key = request.pro_api_key
            key_id = str(request.args.get("key_id") or "").strip() or None
            days = clean_int(request.args.get("days"), 7, 1, 30)
            live = live_status_payload()
            with ProAPIStore(pro_db_path) as ps:
                health = ps.admin_health()
                automation = ps.workspace_automation_summary(max_due=25)
                closeout = ps.pilot_closeout_report(key_id=key_id, days=days, key_limit=10)
            ops = _pro_admin_ops_payload(live, health, automation)
            closeout["public_context"] = {
                "public_state": live.get("public_state"),
                "latest_13f_quarter": live.get("latest_13f_quarter"),
                "ops_status": ops.get("status"),
                "quality_status": ((ops.get("public_data") or {}).get("quality_summary") or {}).get("status"),
                "trusted_funds": ((ops.get("public_data") or {}).get("quality_summary") or {}).get("trusted_funds"),
            }
            closeout["operator_next_actions"] = [
                "Share only the closeout summary and issued key metadata, never the token.",
                "Use expand_candidate as a sales follow-up signal, not as investment-performance evidence.",
                "If verdict is hold, resolve lifecycle, errors or missing usage before expanding the pilot.",
                "Keep data-quality and legal evidence links visible in renewal notes.",
            ]
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                    "read_only": True,
                },
                "pilot_closeout": closeout,
            })

        @app.get("/api/pro/v1/admin/pilot-renewal")
        @pro_required("admin:read")
        def pro_admin_pilot_renewal_ep():
            key = request.pro_api_key
            key_id = str(request.args.get("key_id") or "").strip() or None
            days = clean_int(request.args.get("days"), 7, 1, 30)
            live = live_status_payload()
            with ProAPIStore(pro_db_path) as ps:
                health = ps.admin_health()
                automation = ps.workspace_automation_summary(max_due=25)
                closeout = ps.pilot_closeout_report(key_id=key_id, days=days, key_limit=10)
            ops = _pro_admin_ops_payload(live, health, automation)
            fulfillment = _pro_admin_pilot_fulfillment_payload(live, health, ops)
            renewal = _pro_admin_pilot_renewal_payload(closeout, fulfillment)
            renewal["public_context"] = {
                "public_state": live.get("public_state"),
                "latest_13f_quarter": live.get("latest_13f_quarter"),
                "ops_status": ops.get("status"),
                "quality_status": ((ops.get("public_data") or {}).get("quality_summary") or {}).get("status"),
                "trusted_funds": ((ops.get("public_data") or {}).get("quality_summary") or {}).get("trusted_funds"),
            }
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                    "read_only": True,
                },
                "pilot_renewal": renewal,
            })

        @app.route("/api/pro/v1/admin/pilot-request-assist", methods=["GET", "POST"])
        @pro_required("admin:read")
        def pro_admin_pilot_request_assist_ep():
            key = request.pro_api_key
            note = request.get_json(silent=True) if request.method == "POST" else None
            assist = pilot_request_assist_payload(note if isinstance(note, dict) else None)
            return jsonify({
                "meta": {
                    "api": "13flow-pro",
                    "version": "v1",
                    "git_sha": _git_sha(),
                    "admin_key_id": key.key_id,
                    "scope": "admin:read",
                    "read_only": True,
                    "request_persisted": False,
                },
                "pilot_request_assist": assist,
            })

        @app.get("/api/pro/v1/openapi.json")
        def pro_openapi_ep():
            return jsonify(pro_openapi_doc())

    @app.get("/api/config")
    def config_ep():
        # Lets the single-page dashboard adapt to the build it is served by.
        return jsonify({"open": open_mode,
                        "demo": demo_mode,
                        "public_state": "DEMO" if demo_mode else "LIVE",
                        "features": {"auth": not open_mode,
                                     "alerts": not open_mode,
                                     "billing": not open_mode,
                                     "pro_api": pro_enabled}})

    @app.get("/api/version")
    @app.get("/healthz")
    def version_ep():
        return jsonify({
            "app": "13flow",
            "git_sha": _git_sha(),
            "commit": _git_sha(),
            "generated_at": _now_iso(),
            "open": open_mode,
            "demo": demo_mode,
            "public_state": "DEMO" if demo_mode else "LIVE",
        })

    @app.get("/api/methodology/confluence-v1")
    def confluence_v1_methodology_ep():
        from .research import confluence_v1_spec
        return jsonify(confluence_v1_spec(_git_sha()))

    @app.get("/api/signals/confluence/history")
    def confluence_history_ep():
        from .research import HISTORY_FILENAME, read_signal_history
        limit = clean_int(request.args.get("limit"), 100, 1, 1000)
        ticker = (request.args.get("ticker") or "").strip().upper() or None
        window = request.args.get("window")
        window_days = clean_int(window, 0, 7, 365) if window else None
        history_path = os.path.join(_cache_dir, HISTORY_FILENAME)
        rows = read_signal_history(
            history_path,
            limit=limit,
            ticker=ticker,
            window_days=window_days,
        )
        return jsonify({
            "metadata": {
                "append_only": True,
                "source": "confluence-history.jsonl",
                "score_version": "confluence_v1",
                "history_path_configured": bool(_cache_dir),
                "public_state": "DEMO" if demo_mode else "LIVE",
            },
            "count": len(rows),
            "history": rows,
        })

    def live_status_payload() -> dict:
        return _cached_public_payload("live_status", _live_status_payload)

    def _live_status_payload() -> dict:
        generated_at = _now_iso()
        s = store()
        try:
            active = _public_active_ciks(s)
            active_values = tuple(sorted(active))
            funds = len(active)
            if active_values:
                placeholders = _placeholders(active_values)
                filings = s.conn.execute(
                    f"SELECT COUNT(*) c FROM filings WHERE cik IN ({placeholders})",
                    active_values,
                ).fetchone()["c"] or 0
                latest_filing_date = s.conn.execute(
                    f"SELECT MAX(filing_date) d FROM filings WHERE cik IN ({placeholders})",
                    active_values,
                ).fetchone()["d"]
                accession_filter = f"WHERE f.cik IN ({placeholders})"
                accession_args = active_values
            else:
                filings = s.conn.execute("SELECT COUNT(*) c FROM filings").fetchone()["c"] or 0
                latest_filing_date = s.conn.execute("SELECT MAX(filing_date) d FROM filings").fetchone()["d"]
                accession_filter = ""
                accession_args = ()
            latest_rows = _latest_filings_count(s, active)
            latest = _latest_filings_date(s, "MAX", active)
            earliest = _latest_filings_date(s, "MIN", active)
            accession_rows = s.conn.execute(
                f"""SELECT f.accession, f.cik, fn.label, f.form, f.report_date, f.filing_date
                   FROM latest_filings lf
                   JOIN portfolio_filings f ON f.accession=lf.accession
                   LEFT JOIN funds fn ON fn.cik=f.cik
                   {accession_filter}
                   ORDER BY f.report_date DESC, f.filing_date DESC, f.accession DESC
                   LIMIT 12""",
                accession_args,
            ).fetchall()
            coverage = s.coverage(latest, active) if latest else {
                "overall_value_share": None,
                "value_unresolved": None,
                "per_fund": [],
            }
            quality_report = data_quality_report(s, limit=1, active_ciks=active, include_gate=True)
            quality = quality_report["summary"]
            gate = quality_report["quality_gate"]
        finally:
            s.close()
        ready = bool(funds and filings and latest_rows)
        data_mode = "demo" if demo_mode else ("live_edgar" if ready else "degraded")
        source = "DEMO SAMPLE" if demo_mode else "SEC EDGAR"
        return {
            "app": "13flow",
            "generated_at": generated_at,
            "data_mode": data_mode,
            "public_state": "DEMO" if demo_mode else ("LIVE" if ready else "DEGRADED"),
            "source": source,
            "uses_synthetic_data": bool(demo_mode),
            "git_sha": _git_sha(),
            "commit": _git_sha(),
            "open": open_mode,
            "auth_enabled": not open_mode,
            "checkout_enabled": (not open_mode),
            "latest_13f_quarter": latest,
            "data_as_of": latest_filing_date,
            "period_13f": {
                "from": earliest,
                "to": latest,
            },
            "coverage": {
                "overall_value_share": coverage.get("overall_value_share"),
                "value_unresolved": coverage.get("value_unresolved"),
                "funds_reported": len(coverage.get("per_fund") or []),
            },
            "accessions": {
                "latest_count": latest_rows,
                "sample": [dict(r) for r in accession_rows],
            },
            "counts": {
                "funds": funds,
                "filings": filings,
                "latest_filings": latest_rows,
            },
            "quality_summary": {
                "status": quality["status"],
                "current_status": quality["current_status"],
                "current_quarter": quality["current_quarter"],
                "aum_jump_warnings": quality["aum_jump_warnings"],
                "current_aum_jump_warnings": quality["current_aum_jump_warnings"],
                "historical_aum_jump_warnings": quality["historical_aum_jump_warnings"],
                "stale_funds": quality["stale_funds"],
                "duplicate_labels": quality["duplicate_labels"],
                "unit_scale_candidates": quality["unit_scale_candidates"],
                "current_unit_scale_candidates": quality["current_unit_scale_candidates"],
                "historical_unit_scale_candidates": quality["historical_unit_scale_candidates"],
                "current_review_items": quality["current_review_items"],
                "historical_review_items": quality["historical_review_items"],
                "outside_current_quarter_review_items": quality["outside_current_quarter_review_items"],
                "review_items": quality["review_items"],
                "quality_gate_status": gate["summary"]["status"],
                "trusted_funds": gate["summary"]["trusted_funds"],
                "signal_eligible_funds": gate["summary"]["signal_eligible_funds"],
                "degraded_funds": gate["summary"]["degraded_funds"],
                "quarantined_funds": gate["summary"]["quarantined_funds"],
            },
            "public_endpoints": ["/api/live-status", "/api/version", "/api/funds", "/api/data-quality"],
        }

    @app.get("/api/live-status")
    def live_status_ep():
        return jsonify(live_status_payload())

    def product_status_payload() -> dict:
        return _cached_public_payload("product_status", _product_status_payload)

    def _product_status_payload() -> dict:
        live = live_status_payload()
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "public_state": live["public_state"],
            "data": {
                "source": live["source"],
                "uses_synthetic_data": live["uses_synthetic_data"],
                "latest_13f_quarter": live["latest_13f_quarter"],
                "data_as_of": live.get("data_as_of"),
                "period_13f": live["period_13f"],
                "counts": live["counts"],
                "coverage": live["coverage"],
                "quality_summary": live["quality_summary"],
                "coverage_boundary": {
                    "form_13f": (
                        "Delayed long US reportable securities. It is not a complete "
                        "portfolio: no shorts, most non-US holdings, bonds, full derivative "
                        "books, intra-quarter trading or confidential-treatment omissions."
                    ),
                    "form_4": (
                        "Current Confluence/validation rails use normalized Table I Form 4 "
                        "transactions. Table II derivatives, 10b5-1 plan flags, multi-owner "
                        "attribution and weighted-average price footnotes are not fully "
                        "modeled in the live score yet."
                    ),
                    "insider_universe": (
                        "Production Confluence scans Form 4 for a bounded issuer universe "
                        "driven by tracked 13F activity; insider-only and distribution "
                        "quadrants are not exhaustive."
                    ),
                },
            },
            "research_readiness": {
                "public_site": "live" if live["public_state"] == "LIVE" else "not_live",
                "public_api": "live_read_only",
                "pro_api": (
                    "enabled_in_this_service"
                    if pro_enabled
                    else "separate_service_expected_on_/api/pro/v1_with_api_key"
                ),
                "mcp": "available_read_only",
                "x402": "not_enabled",
                "alerts": "implemented_operator_runbook_required",
            },
            "validation": {
                "status": "mechanical_evidence_ready_for_review_metrics_unreviewed",
                "score_claim": "ordinal_heuristic_not_probability_not_expected_return",
                "current_artifact": {
                    "scope": "25-ticker mature 13F + Form 4 joined validation artifact",
                    "path": "/var/lib/13flow/confluence_features_liquid25_v2_mature.csv",
                    "feature_scope": "13f_form4_joined",
                    "features_sha256": "3ab0cebaf893520580d5dc9ae338dbcb5c8344efdb6aeb990dc4af7936f456b9",
                    "dataset_sha256": "3ab0cebaf893520580d5dc9ae338dbcb5c8344efdb6aeb990dc4af7936f456b9",
                    "prices_sha256": "not_embedded_in_status_payload",
                    "price_source": "local_csv:validation_prices_liquid25_massive.csv",
                    "form4_source": "local_csv:validation_form4_liquid25_v2.csv",
                    "schema_status": "valid_minimum_schema",
                    "metrics_status": "minimum_schema_valid_metrics_unreviewed",
                    "evidence_review_status": "mechanical_evidence_ready_for_review",
                    "date_range": {"from": "2024-11-13", "to": "2025-12-29"},
                    "row_count": 125,
                    "ticker_count": 25,
                    "row_error_count": 0,
                    "forward_return_coverage": {
                        "forward_return_20d": 1.0,
                        "forward_return_60d": 1.0,
                        "forward_return_120d": 1.0,
                    },
                    "rows_with_form4_accessions": 101,
                    "rows_with_open_market_buyers": 14,
                    "tickers_with_open_market_buyers": 9,
                    "metrics_reviewed": False,
                    "public_validation_claim": False,
                    "publishable_as_full_validation": False,
                },
                "metrics_snapshot": {
                    "horizon_days": 60,
                    "split": "test",
                    "model": "full_score",
                    "n": 113,
                    "rank_ic": -0.003655,
                    "rank_ic_permutation_p": 0.964072,
                    "top_bottom_spread": 0.026515,
                    "top_bottom_spread_ci95": [-0.078722, 0.110038],
                    "hit_rate": 0.5,
                    "mean_forward_return": 0.004804,
                    "interpretation": (
                        "weak_or_neutral_descriptive_metrics; this is not a validated "
                        "alpha, forecast, probability or expected-return claim"
                    ),
                },
                "blocked_by": (
                    "A 25-ticker mature 13F + Form 4 joined artifact is mechanically "
                    "schema-valid and ready for human review, but metrics remain "
                    "unreviewed and are not a public alpha or validation claim."
                ),
                "required_next_artifact": (
                    "broader/full-universe adjusted-price and normalized Form 4 artifacts "
                    "with reviewed price source, delisting treatment, costs, liquidity and "
                    "no-lookahead controls"
                ),
            },
            "offer_boundary": {
                "sell_now": [
                    "verifiable SEC EDGAR-derived 13F data",
                    "read-only public API",
                    "scoped Pro API keys with audit and rate limits",
                    "MCP public read-only integration; private tools disabled on the public Registry server",
                    "data-quality warnings and methodology contracts",
                    "25-ticker mature Form 4 joined mechanical evidence pack ready for human review",
                ],
                "do_not_claim_yet": [
                    "validated alpha",
                    "probabilistic score",
                    "expected-return model",
                    "complete insider-only/distribution universe",
                    "x402 settlement in production",
                ],
            },
            "operator_policy": {
                "external_api_safety": (
                    "Small samples first, explicit sleeps/backoff, resumable exports, "
                    "and no repeated failed provider loops from production."
                ),
                "deployment_gate": "deploy smoke must pass before claiming live state",
            },
        }

    @app.get("/api/product-status")
    def product_status_ep():
        return jsonify(product_status_payload())

    def core_v1_boundary_payload() -> dict:
        return {
            "status": "controlled_pilot_core_v1",
            "source": "docs/CORE_V1_BOUNDARY.md",
            "sales_motion": "controlled_pilot_only",
            "change_rule": "prefer extending existing contracts over adding new surfaces",
            "operator_review_required": True,
            "public_open_build": {
                "read_only": True,
                "browser_accounts": False,
                "self_serve_checkout": False,
                "public_submission_endpoint": False,
                "token_collection": False,
                "sandbox_only_key": True,
                "public_offer_usd_per_month": 19,
            },
            "pro_boundary": {
                "operator_issued_keys": True,
                "web_worker_creates_tokens": False,
                "tokens_included_in_payloads": False,
                "default_customer_scopes": ["funds:read", "quality:read", "workspace:write"],
                "forbidden_customer_scopes": ["admin:read"],
            },
            "routine_publication": {
                "mode": "automated_fail_closed",
                "manual_13f_review_required": False,
                "signal_rule": "only trusted funds are eligible for scores, consensus and watchlist signals",
            },
            "keep_out": [
                "public account or payment collection",
                "public prospect PII persistence",
                "automated billing or CRM workflow",
                "production x402 settlement",
                "validated alpha, expected-return or probability claims",
                "new dashboards when existing admin, buyer, onboarding or workspace surfaces can carry the need",
            ],
            "required_gates": [
                "pytest offline suite",
                "public smoke",
                "Pro workspace smoke",
                "Pro key lifecycle smoke",
                "encrypted Pro DB backup restore verification",
            ],
        }

    def commercial_readiness_payload() -> dict:
        return _cached_public_payload("commercial_readiness", _commercial_readiness_payload)

    def _commercial_readiness_payload() -> dict:
        live = live_status_payload()
        product = product_status_payload()
        quality = live.get("quality_summary") or {}
        validation = product.get("validation") or {}
        artifact = validation.get("current_artifact") or {}
        readiness = product.get("research_readiness") or product.get("commercial_readiness") or {}
        hard_blocks = []
        if live.get("public_state") != "LIVE" or live.get("uses_synthetic_data"):
            hard_blocks.append("public data surface is not LIVE SEC EDGAR")
        if int((live.get("counts") or {}).get("funds") or 0) <= 0:
            hard_blocks.append("no tracked fund is available")
        if int(quality.get("trusted_funds") or 0) <= 0:
            hard_blocks.append("no trusted fund is eligible for signal surfaces")
        if artifact.get("public_validation_claim") is not False:
            hard_blocks.append("validation boundary is not explicit enough")
        soft_blocks = []
        if validation.get("status") != "mechanical_evidence_ready_for_review_metrics_unreviewed":
            soft_blocks.append("validation artifact state changed and should be reviewed")
        if readiness.get("x402") != "not_enabled":
            soft_blocks.append("x402 status changed; settlement requires a fresh security check")
        if int(quality.get("current_review_items") or 0) > 0:
            soft_blocks.append("current-quarter data-quality review items remain visible and must stay disclosed")
        status = "controlled_pilot_ready" if not hard_blocks else "not_ready"
        if status == "controlled_pilot_ready" and soft_blocks:
            status = "controlled_pilot_ready_with_disclosures"
        public_checks = [
            {
                "id": "public_live_data",
                "status": "pass" if live.get("public_state") == "LIVE" and not live.get("uses_synthetic_data") else "fail",
                "evidence": "/api/live-status",
                "summary": f"public_state={live.get('public_state')} uses_synthetic_data={live.get('uses_synthetic_data')}",
            },
            {
                "id": "data_quality_gate",
                "status": "pass" if int(quality.get("trusted_funds") or 0) > 0 else "fail",
                "evidence": "/api/data-quality",
                "summary": (
                    f"trusted={quality.get('trusted_funds')} quarantined={quality.get('quarantined_funds')} "
                    f"current_review_items={quality.get('current_review_items')} "
                    f"historical_review_items={quality.get('historical_review_items')}"
                ),
            },
            {
                "id": "validation_boundary",
                "status": "pass" if artifact.get("public_validation_claim") is False and artifact.get("publishable_as_full_validation") is False else "fail",
                "evidence": "/validation",
                "summary": validation.get("status"),
            },
            {
                "id": "pro_surface",
                "status": "pass",
                "evidence": "/api/pro/v1/openapi.json",
                "summary": readiness.get("pro_api"),
            },
            {
                "id": "workspace_surface",
                "status": "pass",
                "evidence": "/pro/workspace",
                "summary": "watchlists, snapshots, alerts, reports and exports are implemented behind Pro key scopes",
            },
            {
                "id": "admin_health_surface",
                "status": "pass",
                "evidence": "/api/pro/v1/admin/health",
                "summary": "admin health requires admin:read; the web panel is hidden unless server-side admin auth is configured",
            },
        ]
        external_checks = [
            {
                "id": "public_smoke",
                "status": "external_required",
                "command": "sudo EXPECTED_SHA=$SHA /opt/13flow/deploy/smoke-public.sh",
            },
            {
                "id": "pro_workspace_smoke",
                "status": "external_required",
                "command": "sudo EXPECTED_SHA=$SHA PRO_TOKEN=\"$PRO_TOKEN\" /opt/13flow/deploy/smoke-pro-workspace.sh",
            },
            {
                "id": "encrypted_backup_restore",
                "status": "external_required",
                "command": "/opt/13flow/deploy/prepare-pro-backup-restore-check.sh and deploy/verify-pro-db-backup.sh on restore host",
            },
            {
                "id": "snapshot_timer",
                "status": "external_required",
                "command": "systemctl list-timers | grep 13flow-pro-workspace-snapshot",
            },
        ]
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "status": status,
            "sales_motion": "open_research_first",
            "self_serve_checkout": False,
            "public_quote_ready": False,
            "public_access_status": {
                "label": "Commercial layer paused",
                "public_price_displayed": False,
                "checkout_enabled": False,
                "private_offer_candidate_ready": True,
                "reason": "public work is focused on data quality, validation and research usefulness",
                "mcp_boundary": "minimal public MCP tools/list and status demo included; no standalone MCP offer",
            },
            "core_v1_boundary": core_v1_boundary_payload(),
            "hard_blocks": hard_blocks,
            "soft_blocks": soft_blocks,
            "public_checks": public_checks,
            "external_checks": external_checks,
            "snapshot": {
                "public_state": live.get("public_state"),
                "data_as_of": live.get("data_as_of"),
                "latest_13f_quarter": live.get("latest_13f_quarter"),
                "counts": live.get("counts"),
                "quality_gate": {
                    "status": quality.get("quality_gate_status"),
                    "trusted_funds": quality.get("trusted_funds"),
                    "signal_eligible_funds": quality.get("signal_eligible_funds"),
                    "quarantined_funds": quality.get("quarantined_funds"),
                    "current_review_items": quality.get("current_review_items"),
                    "historical_review_items": quality.get("historical_review_items"),
                    "review_items": quality.get("review_items"),
                    "human_review_required_for_routine_publication": False,
                },
                "pro_api": readiness.get("pro_api"),
                "mcp": readiness.get("mcp"),
                "x402": readiness.get("x402"),
                "validation_status": validation.get("status"),
            },
            "sell_now": product["offer_boundary"]["sell_now"],
            "do_not_claim_yet": product["offer_boundary"]["do_not_claim_yet"],
            "runbook": {
                "before_demo": [
                    "Confirm /api/version SHA matches deployed commit.",
                    "Run public smoke.",
                    "Run Pro workspace smoke with a scoped QA key.",
                    "Open /readiness and confirm admin health with protected admin credentials.",
                    "Keep validation and quality disclosures visible in buyer material.",
                ],
                "operator_boundary": (
                    "This endpoint does not execute systemctl, read backup files or certify smokes. "
                    "External checks must be run by the operator."
                ),
            },
        }

    @app.get("/api/research-readiness")
    def research_readiness_ep():
        return jsonify(commercial_readiness_payload())

    @app.get("/api/commercial-readiness")
    def commercial_readiness_ep():
        return jsonify(commercial_readiness_payload())

    def security_posture_payload() -> dict:
        return _cached_public_payload("security_posture", _security_posture_payload)

    def _security_posture_payload() -> dict:
        live = live_status_payload()
        readiness = commercial_readiness_payload()
        quality = (readiness.get("snapshot") or {}).get("quality_gate") or {}
        workspace_limits = _pro_workspace_limits_payload()
        hard_blocks = list(readiness.get("hard_blocks") or [])
        status = "controlled_pilot_security_ready" if not hard_blocks else "security_review_required"
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "status": status,
            "core_v1_boundary": core_v1_boundary_payload(),
            "scope": (
                "Security posture for a controlled technical pilot. This is an operator "
                "evidence pack, not a third-party penetration test, SOC 2 report, "
                "investment-advice review or managed-service SLA."
            ),
            "public_surface": {
                "mode": "read_only_open_build",
                "synthetic_data": bool(live.get("uses_synthetic_data")),
                "auth_billing_accounts": "not registered in open mode",
                "mutation_policy": "public endpoints are GET-oriented; Pro writes live only behind the separate Pro service",
                "headers": [
                    "nosniff baseline",
                    "DENY frame policy",
                    "no-referrer baseline",
                    "per-response CSP with no third-party scripts",
                ],
                "evidence": ["/api/version", "/api/config", "/api/live-status", "/api/openapi.json"],
            },
            "pro_surface": {
                "service_boundary": "separate /api/pro/v1 service with scoped API keys",
                "credential_headers": ["Authorization: Bearer <token>", "X-13FLOW-Key: <token>"],
                "token_in_url_allowed": False,
                "browser_storage": "diagnostic/cockpit pages use sessionStorage only; not localStorage",
                "cache_policy": "private no-store for authenticated Pro responses",
                "audit": "accepted, denied and rate-limited Pro requests create audit rows without storing plaintext tokens",
                "rate_limits": "persistent per-key minute/day quotas",
                "workspace_limits": workspace_limits,
                "evidence": ["/api/pro/v1/status", "/api/pro/v1/usage", "/api/pro/v1/onboarding", "/pro/onboarding"],
            },
            "mcp_surface": {
                "transport": "streamable-http",
                "public_path": "/api/mcp",
                "host_origin_policy": "MCP server enforces Host/Origin validation and a bounded request body",
                "rate_limit": "per-client rate limit in MCP process",
                "pro_tool_boundary": "Private tools are absent from the default public MCP profile",
                "evidence": ["/methodology/mcp", "/developers"],
            },
            "data_quality": {
                "mode": "automated_fail_closed",
                "manual_13f_review_required_for_routine_publication": False,
                "signal_rule": "only trusted funds are eligible for scores, consensus and watchlist signals",
                "trusted_funds": quality.get("trusted_funds"),
                "signal_eligible_funds": quality.get("signal_eligible_funds"),
                "quarantined_funds": quality.get("quarantined_funds"),
                "review_items": quality.get("review_items"),
                "evidence": ["/coverage", "/api/data-quality"],
            },
            "operations": {
                "deploy_gate": "public smoke and private workspace checks must pass after each deploy",
                "backup": "private DB backup is encrypted and restore verification is performed off-host with the private key",
                "external_checks_required": readiness.get("external_checks") or [],
                "operator_boundary": (
                    "This endpoint does not read systemd, Apache configs, journal logs, "
                    "backup files or secrets. Those remain operator-side checks."
                ),
            },
            "privacy": {
                "public_accounts": False,
                "self_serve_checkout": False,
                "tokens_echoed": False,
                "secrets_in_payloads": False,
                "payload_policy": "security posture exposes controls and evidence links, never keys, hashes, IPs, user agents or request bodies",
            },
            "non_claims": [
                "third-party penetration test",
                "SOC 2, ISO 27001 or regulated outsourcing certification",
                "public self-serve account flow",
                "managed-service SLA",
                "validated alpha or investment advice",
                "complete coverage of non-13F assets, shorts or intra-quarter trades",
            ],
            "buyer_security_questions": [
                "Who owns token custody and rotation on the buyer side?",
                "Which scopes are needed for the pilot and which are deliberately excluded?",
                "What request volume and burst profile should be configured before go-live?",
                "Does the buyer require IP allow-listing, contractual DPA clauses or a custom retention policy?",
                "Which evidence links must be archived before recurring access begins?",
            ],
            "evidence_links": [
                {"label": "Research readiness", "href": "/api/research-readiness"},
                {"label": "Security posture", "href": "/api/security-posture"},
                {"label": "Coverage and quality", "href": "/coverage"},
                {"label": "Validation boundary", "href": "/validation"},
                {"label": "Public OpenAPI", "href": "/api/openapi.json"},
            ],
        }

    @app.get("/api/security-posture")
    def security_posture_ep():
        return jsonify(security_posture_payload())

    def pilot_intake_payload() -> dict:
        return _cached_public_payload("pilot_intake", _pilot_intake_payload)

    def _pilot_intake_payload() -> dict:
        readiness = commercial_readiness_payload()
        security = security_posture_payload()
        offer = pro_offer_payload()
        defaults = offer.get("default_limits") or {}
        package_names = [p.get("name") for p in (offer.get("plans") or []) if p.get("name")]
        required_fields = [
            {
                "id": "organization",
                "label": "Organization name",
                "required": True,
                "sensitive": False,
                "purpose": "research context and operator record",
            },
            {
                "id": "billing_contact",
                "label": "Billing/security contact",
                "required": True,
                "sensitive": "business_contact",
                "purpose": "manual pilot coordination, token delivery and rotation planning",
            },
            {
                "id": "workflow",
                "label": "Intended workflow",
                "required": True,
                "allowed_values": ["research desk", "data pipeline", "MCP agent", "monitoring", "internal dashboard"],
                "purpose": "scope the pilot and avoid unused permissions",
            },
            {
                "id": "requested_scopes",
                "label": "Requested scopes",
                "required": True,
                "allowed_values": ["funds:read", "quality:read", "workspace:write", "admin:read"],
                "purpose": "least-privilege key issuance",
            },
            {
                "id": "expected_volume",
                "label": "Expected request volume",
                "required": True,
                "default_limits": defaults,
                "purpose": "quota sizing before any recurring access",
            },
            {
                "id": "token_custody",
                "label": "Token custody owner",
                "required": True,
                "purpose": "rotation, revocation and incident response",
            },
            {
                "id": "legal_acknowledgement",
                "label": "Research-screen acknowledgement",
                "required": True,
                "must_acknowledge": "13FLOW is a research screen, not investment advice, not a performance claim; private keys remain operator-reviewed and the public surface stays read-only.",
            },
        ]
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "status": "operator_review_required",
            "sales_motion": readiness.get("sales_motion"),
            "self_serve_checkout": False,
            "public_submission_endpoint": None,
            "public_form_submission": False,
            "core_v1_boundary": core_v1_boundary_payload(),
            "privacy": {
                "server_side_pii_storage": False,
                "browser_storage": "none required; the public page renders a copyable template only",
                "token_collection": False,
                "secret_collection": False,
                "recommended_channel": "operator-selected secure channel outside the public site",
                "retention_note": "archive only the final operator note needed for pilot administration and legal evidence",
            },
            "pilot_packages": package_names,
            "default_limits": defaults,
            "required_fields": required_fields,
            "operator_note_schema": {
                "package": " | ".join(package_names),
                "organization": "required",
                "billing_contact": "required business contact",
                "workflow": "research desk | data pipeline | MCP agent | monitoring | internal dashboard",
                "requested_scopes": "least privilege; no admin:read for customers",
                "expected_volume": "requests per minute, requests per day, burst profile",
                "token_delivery_channel": "secure channel selected by operator",
                "rotation_due_at": "set before key delivery",
                "security_requirements": "IP allow-listing, DPA, retention or custom terms if needed",
                "boundary_ack": "research screen; no investment advice; no public account or SLA",
            },
            "operator_note_template": [
                "13FLOW PILOT INTAKE",
                "package: <Open Research Surface>",
                "organization: <legal or operating name>",
                "billing_contact: <business contact>",
                "security_contact: <optional business contact>",
                "workflow: <agent | notebook | dashboard | research_ops | internal pipeline>",
                "requested_scopes: <funds:read quality:read workspace:write>",
                "expected_volume: <per minute / per day / burst profile>",
                "token_delivery_channel: <secure channel>",
                "rotation_due_at: <YYYY-MM-DD>",
                "security_requirements: <IP allow-listing / DPA / retention / none>",
                "boundary_ack: research screen; not investment advice; no public account or SLA",
                "operator_decision: <decline | issue bounded pilot key | request more info>",
            ],
            "pre_issue_checks": [
                "Run public smoke and Pro workspace smoke on the deployed SHA.",
                "Confirm /api/security-posture status is controlled_pilot_security_ready.",
                "Confirm requested scopes are least-privilege and exclude admin:read for customers.",
                "Set expiry and rotation_due_at before token delivery.",
                "Record key id after the first successful /api/pro/v1/status call.",
            ],
            "evidence_links": [
                {"label": "Sandbox", "href": "/sandbox"},
                {"label": "Pilot intake page", "href": "/pilot"},
                {"label": "Pilot intake Markdown", "href": "/api/pilot-intake.md"},
                {"label": "Research pack", "href": "/buyer-pack"},
                {"label": "Security posture", "href": "/security"},
                {"label": "Research readiness", "href": "/readiness"},

            ],
        }

    @app.get("/api/pilot-intake")
    def pilot_intake_ep():
        return jsonify(pilot_intake_payload())

    def pilot_intake_markdown(payload: dict) -> str:
        def bullets(items) -> str:
            return "\n".join(f"- {str(item)}" for item in (items or [])) or "- None"
        field_lines = []
        for field in payload.get("required_fields") or []:
            req = "required" if field.get("required") else "optional"
            sensitive = field.get("sensitive")
            suffix = f"; sensitive={sensitive}" if sensitive else ""
            field_lines.append(f"- {field.get('id')}: {field.get('label')} ({req}{suffix})")
        link_lines = [
            f"- [{item.get('label')}]({item.get('href')})"
            for item in (payload.get("evidence_links") or [])
        ]
        return "\n".join([
            "# 13FLOW Pilot Intake",
            "",
            f"Generated: {payload.get('generated_at')}",
            f"Git SHA: {payload.get('git_sha')}",
            f"Status: {payload.get('status')}",
            "Read-only surface: true",
            f"Public account creation: {str(payload.get('self_serve_checkout')).lower()}",
            f"Public form submission: {str(payload.get('public_form_submission')).lower()}",
            "",
            "## Privacy Boundary",
            "",
            f"- Server-side PII storage: {str((payload.get('privacy') or {}).get('server_side_pii_storage')).lower()}",
            f"- Token collection: {str((payload.get('privacy') or {}).get('token_collection')).lower()}",
            f"- Secret collection: {str((payload.get('privacy') or {}).get('secret_collection')).lower()}",
            f"- Recommended channel: {(payload.get('privacy') or {}).get('recommended_channel')}",
            "",
            "## Required Fields",
            "",
            "\n".join(field_lines) or "- None",
            "",
            "## Operator Note Template",
            "",
            "```text",
            "\n".join(str(x) for x in (payload.get("operator_note_template") or [])),
            "```",
            "",
            "## Pre-Issue Checks",
            "",
            bullets(payload.get("pre_issue_checks")),
            "",
            "## Evidence Links",
            "",
            "\n".join(link_lines) or "- None",
            "",
        ])

    def pilot_request_assist_payload(request_note: Optional[dict] = None) -> dict:
        intake = pilot_intake_payload()
        allowed_scopes = ["funds:read", "quality:read", "workspace:write"]
        allowed_workflows = ["research desk", "data pipeline", "MCP agent", "monitoring", "internal dashboard"]
        note = request_note if isinstance(request_note, dict) else {}
        sanitized = {}
        redacted_fields = []
        for key in (
            "organization",
            "billing_contact",
            "security_contact",
            "workflow",
            "package",
            "requested_scopes",
            "expected_volume",
            "token_delivery_channel",
            "security_requirements",
            "boundary_ack",
        ):
            value, redacted = redact_public_secret_like_text(note.get(key))
            sanitized[key] = value
            if redacted:
                redacted_fields.append(key)
        requested_scopes = [
            s.strip()
            for s in re.split(r"[\s,;]+", sanitized.get("requested_scopes") or "")
            if s.strip()
        ]
        invalid_scopes = sorted({s for s in requested_scopes if s not in allowed_scopes})
        recommended_scopes = [s for s in allowed_scopes if s in requested_scopes] or allowed_scopes
        required = ["organization", "billing_contact", "workflow", "requested_scopes", "expected_volume", "boundary_ack"]
        missing = [key for key in required if not sanitized.get(key)]
        risk_flags = []
        if invalid_scopes:
            risk_flags.append("requested scopes include values outside the customer allow-list")
        if "admin:read" in requested_scopes:
            risk_flags.append("admin:read must never be issued to customers")
        if sanitized.get("workflow") and sanitized["workflow"] not in allowed_workflows:
            risk_flags.append("workflow needs operator normalization")
        if redacted_fields:
            risk_flags.append("secret-like material was redacted from the request note")
        if "not investment advice" not in sanitized.get("boundary_ack", "").lower():
            risk_flags.append("research-screen acknowledgement is incomplete")
        status = "ready_for_operator_review" if not missing and not invalid_scopes and not redacted_fields else "needs_more_info"
        operator_note = [
            "13FLOW ASSISTED PILOT REQUEST",
            f"organization: {sanitized.get('organization') or '<missing>'}",
            f"billing_contact: {sanitized.get('billing_contact') or '<missing>'}",
            f"security_contact: {sanitized.get('security_contact') or '<optional>'}",
            f"workflow: {sanitized.get('workflow') or '<missing>'}",
            f"package: {sanitized.get('package') or '<operator selects package>'}",
            f"requested_scopes: {','.join(recommended_scopes)}",
            f"expected_volume: {sanitized.get('expected_volume') or '<missing>'}",
            f"token_delivery_channel: {sanitized.get('token_delivery_channel') or '<secure channel selected by operator>'}",
            f"security_requirements: {sanitized.get('security_requirements') or '<none provided>'}",
            f"boundary_ack: {sanitized.get('boundary_ack') or '<missing>'}",
            "operator_decision: <decline | issue bounded pilot key | request more info>",
        ]
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "status": status,
            "read_only": True,
            "public_page": "/pilot/request",
            "public_submission_endpoint": None,
            "server_side_pii_storage": False,
            "request_persisted": False,
            "web_worker_creates_tokens": False,
            "tokens_collected": False,
            "secrets_collected": False,
            "input_schema": {
                "required": required,
                "optional": ["security_contact", "package", "token_delivery_channel", "security_requirements"],
                "allowed_workflows": allowed_workflows,
                "allowed_customer_scopes": allowed_scopes,
                "forbidden_customer_scopes": ["admin:read"],
            },
            "sample_request": {
                "organization": "Example Capital",
                "billing_contact": "ops@example.invalid",
                "security_contact": "security@example.invalid",
                "workflow": "agent",
                "package": (intake.get("pilot_packages") or ["Open Research Surface"])[0],
                "requested_scopes": "funds:read,quality:read,workspace:write",
                "expected_volume": "60/min, 5000/day, no burst automation before approval",
                "token_delivery_channel": "operator-approved secure channel",
                "security_requirements": "no custom requirement for pilot",
                "boundary_ack": "13FLOW is a trust layer, not investment advice; production keys remain operator-reviewed.",
            },
            "sanitized_request": sanitized,
            "missing_fields": missing,
            "invalid_scopes": invalid_scopes,
            "redacted_fields": redacted_fields,
            "risk_flags": risk_flags,
            "recommended_scopes": recommended_scopes,
            "operator_note": operator_note,
            "operator_checklist": [
                "Confirm the requester is a business buyer and the contact channel is acceptable.",
                "Confirm the requested workflow maps to a bounded private review scope.",
                "Reject or normalize any scope outside funds:read, quality:read and workspace:write.",
                "Run public smoke, Pro workspace smoke and Pro key lifecycle smoke on the deployed SHA.",
                "Use admin pilot fulfillment to create a bounded key only after operator review.",
                "Deliver the token once through the selected secure channel; never paste it into the public site.",
            ],
            "admin_transform": {
                "endpoint": "/api/pro/v1/admin/pilot-request-assist",
                "method": "POST",
                "stores_request": False,
                "requires_scope": "admin:read",
            },
            "privacy": {
                "browser_storage": "none; public assistant renders a copyable note in the page only",
                "server_side_pii_storage": False,
                "tokens_echoed": False,
                "token_hashes_exposed": False,
                "payloads_logged": False,
            },
        }

    @app.get("/api/pilot-request-assist")
    def pilot_request_assist_ep():
        return jsonify(pilot_request_assist_payload())

    @app.get("/api/pilot-intake.md")
    def pilot_intake_markdown_ep():
        body = pilot_intake_markdown(pilot_intake_payload())
        return Response(
            body,
            content_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'inline; filename="13flow-pilot-intake.md"'},
        )

    def buyer_pack_payload() -> dict:
        return _cached_public_payload("buyer_pack", _buyer_pack_payload)

    def _buyer_pack_payload() -> dict:
        product = product_status_payload()
        readiness = commercial_readiness_payload()
        security = security_posture_payload()
        intake = pilot_intake_payload()
        offer = pro_offer_payload()
        snapshot = readiness.get("snapshot") or {}
        quality = snapshot.get("quality_gate") or {}
        validation = product.get("validation") or {}
        artifact = validation.get("current_artifact") or {}
        commercial = offer.get("commercial_model") or {}
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "title": "13FLOW research review pack",
            "status": readiness.get("status"),
            "sales_motion": readiness.get("sales_motion"),
            "public_quote_ready": readiness.get("public_quote_ready"),
            "self_serve_checkout": readiness.get("self_serve_checkout"),
            "core_v1_boundary": core_v1_boundary_payload(),
            "one_liner": (
                "Source-linked SEC EDGAR-derived 13F trust surfaces, sandbox demos "
                "and explicit validation boundaries for "
                "agent builders and research operations."
            ),
            "audience": offer["offer"]["audience"],
            "proof_points": [
                "LIVE public EDGAR-derived data surface with synthetic mode disabled.",
                "Trusted-fund quality gate and quarantined-fund exclusion are machine-readable.",
                "Private keys are scoped, rate-limited, audited and no-store.",
                "Workspace-style artifacts remain private/operator-scoped until they are mature enough to open.",
                "MCP minimum is included as public discovery/status; private MCP tools remain gated and fail-closed.",
                "Security posture separates implemented controls from external operator checks and non-claims.",
                "Validation page separates mechanical evidence from alpha claims.",
            ],
            "snapshot": {
                "public_state": snapshot.get("public_state"),
                "data_as_of": snapshot.get("data_as_of"),
                "latest_13f_quarter": snapshot.get("latest_13f_quarter"),
                "funds": (snapshot.get("counts") or {}).get("funds"),
                "trusted_funds": quality.get("trusted_funds"),
                "signal_eligible_funds": quality.get("signal_eligible_funds"),
                "quarantined_funds": quality.get("quarantined_funds"),
                "review_items": quality.get("review_items"),
                "validation_status": snapshot.get("validation_status"),
                "artifact_rows": artifact.get("row_count"),
                "artifact_tickers": artifact.get("ticker_count"),
            },
            "pilot_packages": commercial.get("recommended_packages") or [],
            "buyer_checklist": offer["buyer_checklist"],
            "qualification_questions": offer["sales_packet"]["qualification_questions"],
            "pilot_handoff": offer["sales_packet"]["pilot_handoff"],
            "evidence_links": [
                {"label": "Sandbox", "href": "/sandbox"},
                {"label": "Alternatives", "href": "/alternatives"},
                {"label": "Trust artifact", "href": "/trust-artifact"},
                {"label": "Research readiness", "href": "/api/research-readiness"},
                {"label": "Pilot intake", "href": "/pilot"},
                {"label": "Security posture", "href": "/security"},
                {"label": "Product status", "href": "/api/product-status"},
                {"label": "Coverage and quality", "href": "/coverage"},
                {"label": "Validation boundary", "href": "/validation"},
                {"label": "Public status", "href": "/status"},
            ],
            "sell_now": readiness.get("sell_now") or [],
            "do_not_claim_yet": readiness.get("do_not_claim_yet") or [],
            "next_steps": [
                "Review the evidence links and current validation boundary.",
                "Complete the pilot intake operator note before issuing any key.",
                "Answer the qualification questions and confirm expected request volume.",
                "Run the public readiness and OpenAPI checks.",
                "Use operator-side probes before wiring production code.",
                "Start with the sandbox and trust-layer boundary before any private integration discussion.",
            ],
            "terms_boundary": {
                "public_offer": commercial.get("status"),
                "redistribution": "not included without a custom agreement",
                "investment_advice": False,
                "managed_service_sla": False,
                "operator_review_required": True,
            },
            "security_boundary": {
                "status": security.get("status"),
                "scope": security.get("scope"),
                "non_claims": security.get("non_claims"),
            },
            "pilot_intake": {
                "status": intake.get("status"),
                "public_form_submission": intake.get("public_form_submission"),
                "server_side_pii_storage": (intake.get("privacy") or {}).get("server_side_pii_storage"),
                "required_fields": [f.get("id") for f in (intake.get("required_fields") or [])],
            },
        }

    @app.get("/api/buyer-pack")
    def buyer_pack_ep():
        return jsonify(buyer_pack_payload())

    def buyer_pack_markdown(payload: dict) -> str:
        snapshot = payload.get("snapshot") or {}
        terms = payload.get("terms_boundary") or {}
        def bullets(items) -> str:
            return "\n".join(f"- {str(item)}" for item in (items or [])) or "- None"
        def link_bullets(items) -> str:
            return "\n".join(
                f"- [{item.get('label')}]({item.get('href')})"
                for item in (items or [])
            ) or "- None"
        packages = []
        for pkg in payload.get("pilot_packages") or []:
            packages.append(
                f"- {pkg.get('name')}: {pkg.get('term')}; "
                f"public_validation_claim=false; "
                f"review_trigger={pkg.get('sell_when')}"
            )
        return "\n".join([
            "# 13FLOW Research Review Pack",
            "",
            f"Generated: {payload.get('generated_at')}",
            f"Git SHA: {payload.get('git_sha')}",
            f"Status: {payload.get('status')}",
            "Read-only surface: true",
            "Public validation claim: false",
            "Public account creation: false",
            "",
            "## Summary",
            "",
            str(payload.get("one_liner") or ""),
            "",
            "## Current Snapshot",
            "",
            f"- Public state: {snapshot.get('public_state')}",
            f"- Data as of: {snapshot.get('data_as_of')}",
            f"- Latest 13F quarter: {snapshot.get('latest_13f_quarter')}",
            f"- Funds: {snapshot.get('funds')}",
            f"- Trusted funds: {snapshot.get('trusted_funds')}",
            f"- Signal eligible funds: {snapshot.get('signal_eligible_funds')}",
            f"- Quarantined funds: {snapshot.get('quarantined_funds')}",
            f"- Validation status: {snapshot.get('validation_status')}",
            f"- Validation rows: {snapshot.get('artifact_rows')}",
            f"- Validation tickers: {snapshot.get('artifact_tickers')}",
            "",
            "## Proof Points",
            "",
            bullets(payload.get("proof_points")),
            "",
            "## Review Scope",
            "",
            "\n".join(packages) or "- No separate public package",
            "",
            "## Research Checklist",
            "",
            bullets(payload.get("buyer_checklist")),
            "",
            "## Research Questions",
            "",
            bullets(payload.get("qualification_questions")),
            "",
            "## Integration Boundary",
            "",
            bullets(payload.get("pilot_handoff")),
            "",
            "## Evidence Links",
            "",
            link_bullets(payload.get("evidence_links")),
            "",
            "## Do Not Claim Yet",
            "",
            bullets(payload.get("do_not_claim_yet")),
            "",
            "## Terms Boundary",
            "",
            f"- Public offer: {terms.get('public_offer')}",
            f"- Redistribution: {terms.get('redistribution')}",
            f"- Investment advice: {str(terms.get('investment_advice')).lower()}",
            f"- Managed-service SLA: {str(terms.get('managed_service_sla')).lower()}",
            f"- Private integration review required: {str(terms.get('operator_review_required')).lower()}",
            "",
            "This pack is not investment advice, not a performance claim and not a solicitation.",
            "",
        ])

    @app.get("/api/buyer-pack.md")
    def buyer_pack_markdown_ep():
        body = buyer_pack_markdown(buyer_pack_payload())
        return Response(
            body,
            content_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'inline; filename="13flow-buyer-pack.md"'},
        )

    def coverage_quality_payload() -> dict:
        return _cached_public_payload("coverage_quality", _coverage_quality_payload)

    def _coverage_quality_payload() -> dict:
        live = live_status_payload()
        s = store()
        try:
            active = _public_active_ciks(s)
            report = data_quality_report(s, limit=500, active_ciks=active, include_gate=True)
            gate = report["quality_gate"]
        finally:
            s.close()
        excluded = [f for f in gate.get("funds", []) if not f.get("signal_eligible")]
        trusted = [f for f in gate.get("funds", []) if f.get("signal_eligible")]
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "public_state": live.get("public_state"),
            "data_as_of": live.get("data_as_of"),
            "latest_13f_quarter": live.get("latest_13f_quarter"),
            "counts": live.get("counts") or {},
            "summary": gate.get("summary") or {},
            "policy": gate.get("policy") or {},
            "excluded_funds": excluded,
            "trusted_sample": trusted[:12],
            "quality_report_summary": report.get("summary") or {},
            "source_links": {
                "data_quality_api": "/api/data-quality",
                "funds_api": "/api/funds",
                "methodology": "/methodology",
                "live_status": "/api/live-status",
            },
            "commercial_boundary": {
                "signals_use_trusted_funds_only": True,
                "human_review_required_for_routine_publication": False,
                "fail_closed": True,
                "not_a_performance_claim": True,
            },
        }

    @app.get("/coverage")
    def coverage_page():
        payload = coverage_quality_payload()
        summary = payload["summary"]
        policy = payload["policy"]
        excluded = payload["excluded_funds"]
        trusted = payload["trusted_sample"]
        counts = payload["counts"]
        metrics = [
            ("Active funds", summary.get("active_funds")),
            ("Trusted funds", summary.get("trusted_funds")),
            ("Signal eligible", summary.get("signal_eligible_funds")),
            ("Excluded", len(excluded)),
            ("Stale", summary.get("stale_funds")),
            ("Degraded", summary.get("degraded_funds")),
            ("Quarantined", summary.get("quarantined_funds")),
            ("Latest 13F", payload.get("latest_13f_quarter")),
        ]
        metrics_html = "".join(
            f"<div class=\"doc-metric\"><b>{html_escape(str(value if value is not None else '-'))}</b>"
            f"<span>{html_escape(label)}</span></div>"
            for label, value in metrics
        )
        def reason_text(item: dict) -> str:
            reasons = []
            for reason in item.get("reasons") or []:
                code = reason.get("code") or "unknown"
                detail = {
                    k: v for k, v in reason.items()
                    if k != "code" and v is not None
                }
                if detail:
                    reasons.append(f"{code}: " + ", ".join(f"{k}={v}" for k, v in detail.items()))
                else:
                    reasons.append(code)
            return "; ".join(reasons) or "excluded by automated quality gate"
        excluded_rows = "".join(
            "<tr>"
            f"<td>{html_escape(f.get('label') or '-')}<br><span class=\"meta\">CIK {html_escape(f.get('cik') or '-')}</span></td>"
            f"<td><span class=\"pill\">{html_escape(f.get('status') or '-')}</span></td>"
            f"<td>{html_escape(((f.get('latest_filing') or {}).get('report_date')) or '-')}</td>"
            f"<td>{html_escape(reason_text(f))}</td>"
            "</tr>"
            for f in excluded
        ) or "<tr><td colspan=\"4\">No excluded fund in the current quality gate.</td></tr>"
        trusted_rows = "".join(
            "<tr>"
            f"<td>{html_escape(f.get('label') or '-')}<br><span class=\"meta\">CIK {html_escape(f.get('cik') or '-')}</span></td>"
            f"<td>{html_escape(((f.get('latest_filing') or {}).get('report_date')) or '-')}</td>"
            f"<td>{html_escape(str(f.get('series_points') or 0))}</td>"
            "</tr>"
            for f in trusted
        )
        source_links = payload["source_links"]
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Coverage & quality</div>"
            "<h1>Trusted Fund Coverage</h1>"
            "<p class=\"doc-lede\">13FLOW publishes current signals only from funds that pass an automated fail-closed quality gate. "
            "Stale, degraded or quarantined funds remain visible for audit, but they are excluded from product scores, consensus screens and watchlists.</p></div>"
            "<aside class=\"doc-panel\"><h3>Commercial boundary</h3>"
            "<p>This is not a performance claim. It is an operating disclosure: the signal universe is deliberately narrower than the raw database when a fund is stale or fails quality checks.</p>"
            f"<p><span class=\"pill\">status:{html_escape(str(summary.get('status') or '-'))}</span>"
            f"<span class=\"pill\">mode:{html_escape(str(policy.get('mode') or '-'))}</span>"
            f"<span class=\"pill\">human_review:false</span></p></aside></section>"
            f"<section class=\"doc-metrics\">{metrics_html}</section>"
            "<section class=\"doc-section\"><h2>Signal Eligibility Rule</h2>"
            f"<p>{html_escape(policy.get('signal_rule') or 'Only trusted funds are eligible for product signals.')}</p>"
            "<div class=\"mini-list\">"
            "<div><b>Trusted</b> eligible for product signals.</div>"
            "<div><b>Stale</b> visible for audit/history, excluded from current signals.</div>"
            "<div><b>Degraded</b> visible for audit, excluded from product signals.</div>"
            "<div><b>Quarantined</b> retained in DB, excluded from product signals.</div>"
            "</div></section>"
            "<section class=\"doc-section\"><h2>Excluded Funds</h2>"
            "<p>These funds are not used in current scores, consensus screens or watchlist discovery until they pass the gate again.</p>"
            "<table><thead><tr><th>Fund</th><th>Status</th><th>Latest fund quarter</th><th>Reason</th></tr></thead>"
            f"<tbody>{excluded_rows}</tbody></table></section>"
            "<section class=\"doc-section\"><h2>Trusted Sample</h2>"
            "<p>Sample of funds currently eligible for product signals. The full machine-readable list is exposed in the data-quality API.</p>"
            "<table><thead><tr><th>Fund</th><th>Latest fund quarter</th><th>Series points</th></tr></thead>"
            f"<tbody>{trusted_rows}</tbody></table></section>"
            "<section class=\"doc-section\"><h2>Audit Links</h2>"
            "<p>"
            f"<a class=\"pill\" href=\"{html_escape(source_links['data_quality_api'])}\">Data-quality JSON</a>"
            f"<a class=\"pill\" href=\"{html_escape(source_links['funds_api'])}\">Funds JSON</a>"
            f"<a class=\"pill\" href=\"{html_escape(source_links['live_status'])}\">Live status</a>"
            f"<a class=\"pill\" href=\"{html_escape(source_links['methodology'])}\">Methodology</a>"
            "</p>"
            f"<p class=\"meta\">public_state={html_escape(str(payload.get('public_state') or '-'))}; "
            f"data_as_of={html_escape(str(payload.get('data_as_of') or '-'))}; "
            f"funds={html_escape(str(counts.get('funds') or 0))}; generated_at={html_escape(payload['generated_at'])}</p>"
            "</section>"
        )
        return _html_response("Coverage & Quality", body)

    @app.get("/status")
    def status_page():
        live = live_status_payload()
        product = product_status_payload()
        validation = product["validation"]
        artifact = validation["current_artifact"]
        boundary = product["offer_boundary"]
        counts = live["counts"]
        quality = live["quality_summary"]
        period = live["period_13f"]
        status_class = "pill"
        rows = [
            ("Runtime state", live["public_state"]),
            ("Source", live["source"]),
            ("Git SHA", live["git_sha"]),
            ("Generated at", live["generated_at"]),
            ("Data as of", live.get("data_as_of") or "unknown"),
            ("13F period", f"{period.get('from') or 'unknown'} -> {period.get('to') or 'unknown'}"),
            ("Funds", str(counts.get("funds") or 0)),
            ("Filings", str(counts.get("filings") or 0)),
            ("Latest filing rows", str(counts.get("latest_filings") or 0)),
            ("Current-quarter quality", quality.get("current_status") or "unknown"),
            ("Current-quarter review items", str(quality.get("current_review_items") or 0)),
            ("Historical review items", str(quality.get("historical_review_items") or 0)),
        ]
        rows_html = "".join(
            f"<tr><td>{html_escape(k)}</td><td><code>{html_escape(v)}</code></td></tr>"
            for k, v in rows
        )
        endpoints = [
            ("/api/version", "deployed SHA and open/demo flags"),
            ("/api/live-status", "current SEC EDGAR data state and counts"),
            ("/api/agent-stats", "privacy-safe aggregate MCP usage"),
            ("/api/product-status", "research readiness and validation boundary"),
            ("/api/data-quality", "operator-visible data-quality warnings"),
            ("/api/openapi.json", "public API contract"),
            ("/api/methodology/confluence-v1", "frozen Confluence v1 method contract"),
        ]
        endpoint_rows = "".join(
            f"<tr><td><a href=\"{html_escape(path)}\"><code>{html_escape(path)}</code></a></td>"
            f"<td>{html_escape(desc)}</td></tr>"
            for path, desc in endpoints
        )
        sell_now = "".join(f"<li>{html_escape(item)}</li>" for item in boundary["sell_now"])
        do_not_claim = "".join(f"<li>{html_escape(item)}</li>" for item in boundary["do_not_claim_yet"])
        coverage = live.get("coverage") or {}
        cov = coverage.get("overall_value_share")
        cov_s = "-" if cov is None else f"{float(cov) * 100:.1f}%"
        smoke = (
            "curl -fsS https://13flow.eu/api/version\n"
            "curl -fsS https://13flow.eu/api/live-status\n"
            "curl -fsS https://13flow.eu/app >/dev/null\n"
            "curl -fsS https://13flow.eu/pro >/dev/null"
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Production trust console</div>"
            "<h1>Status</h1>"
            "<p class=\"doc-lede\">Human-readable evidence page for the currently served 13FLOW build. "
            "Use this page to distinguish deployed production state from stale local audits or screenshots, "
            "then follow the smoke checks before claiming a release is live.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/live-status\">Live JSON</a>"
            "<a class=\"pill\" href=\"/api/product-status\">Product contract</a>"
            "<a class=\"pill\" href=\"/validation\">Validation</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Evidence status</h3>"
            f"<p><span class=\"{status_class}\">{html_escape(live['public_state'])}</span></p>"
            f"<p class=\"meta\">uses_synthetic_data={str(live['uses_synthetic_data']).lower()}</p>"
            f"<p class=\"meta\">commit={html_escape(live['git_sha'])}</p>"
            f"<p class=\"meta\">generated={html_escape(live['generated_at'])}</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(counts.get('funds') or 0))}</b><span>tracked funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(counts.get('filings') or 0))}</b><span>SEC filings</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(cov_s)}</b><span>value coverage</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(live.get('latest_13f_quarter') or 'unknown')}</b><span>latest 13F quarter</span></div>"
            "</section>"
            "<section class=\"runbook\">"
            "<div class=\"runstep\"><b>01</b><span>Confirm SHA from /api/version after deploy.</span></div>"
            "<div class=\"runstep\"><b>02</b><span>Check /api/live-status for LIVE and no synthetic data.</span></div>"
            "<div class=\"runstep\"><b>03</b><span>Open app, Pro and docs pages through Apache.</span></div>"
            "<div class=\"runstep\"><b>04</b><span>Only then call the release verified.</span></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>Runtime proof</h2>"
            f"<table><thead><tr><th>Field</th><th>Current value</th></tr></thead><tbody>{rows_html}</tbody></table>"
            "</section>"
            "<section class=\"doc-section\"><h2>Operator smoke commands</h2>"
            f"<pre><code>{html_escape(smoke)}</code></pre>"
            f"<p class=\"meta\">{html_escape(product['operator_policy']['deployment_gate'])}</p></section>"
            "<section class=\"doc-section\"><h2>Verification endpoints</h2>"
            f"<table><thead><tr><th>Endpoint</th><th>Use</th></tr></thead><tbody>{endpoint_rows}</tbody></table>"
            "</section>"
            "<section class=\"doc-section\"><h2>Validation artifact</h2>"
            f"<p class=\"callout\"><strong>Boundary:</strong> {html_escape(validation['blocked_by'])}</p>"
            f"<p class=\"meta\">scope={html_escape(artifact['scope'])}</p>"
            f"<p class=\"meta\">path={html_escape(str(artifact.get('path') or ''))}</p>"
            f"<p class=\"meta\">schema_status={html_escape(str(artifact.get('schema_status') or 'unknown'))}</p>"
            f"<p class=\"meta\">evidence_review_status={html_escape(str(artifact.get('evidence_review_status') or 'unknown'))}</p>"
            f"<p class=\"meta\">metrics_status={html_escape(str(artifact.get('metrics_status') or 'unknown'))}</p>"
            f"<p class=\"meta\">rows={html_escape(str(artifact.get('row_count') or 'unknown'))}; "
            f"tickers={html_escape(str(artifact.get('ticker_count') or 'unknown'))}; "
            f"row_errors={html_escape(str(artifact.get('row_error_count') if artifact.get('row_error_count') is not None else 'unknown'))}</p>"
            f"<p><code>features_sha256={html_escape(artifact['features_sha256'])}</code></p>"
            f"<p><code>prices_sha256={html_escape(artifact['prices_sha256'])}</code></p>"
            f"<p>Publishable as full validation: <code>{str(artifact['publishable_as_full_validation']).lower()}</code></p>"
            f"<p>Public validation claim: <code>{str(artifact.get('public_validation_claim')).lower()}</code></p>"
            "</section>"
            "<section class=\"split\">"
            "<div class=\"doc-section\"><h2>Ready evidence</h2><ul>" + sell_now + "</ul></div>"
            "<div class=\"doc-section\"><h2>Do not claim yet</h2><ul>" + do_not_claim + "</ul></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>Operational policy</h2>"
            f"<p>{html_escape(product['operator_policy']['external_api_safety'])}</p>"
            "<p><a class=\"pill\" href=\"/developers\">Developer docs</a> "
            "<a class=\"pill\" href=\"/methodology/app\">Application methodology</a> "
            "<a class=\"pill\" href=\"/methodology/mcp\">MCP methodology</a></p></section>"
        )
        return _html_response("Status", body)

    @app.get("/readiness")
    def readiness_page():
        payload = commercial_readiness_payload()
        snapshot = payload["snapshot"]
        quality = snapshot["quality_gate"]
        public_rows = "".join(
            f"<tr><td>{html_escape(item['id'])}</td>"
            f"<td><span class=\"pill\">{html_escape(item['status'])}</span></td>"
            f"<td>{html_escape(item.get('summary') or '')}</td>"
            f"<td><a href=\"{html_escape(item['evidence'])}\">{html_escape(item['evidence'])}</a></td></tr>"
            for item in payload["public_checks"]
        )
        external_rows = "".join(
            f"<tr><td>{html_escape(item['id'])}</td>"
            f"<td><span class=\"pill\">{html_escape(item['status'])}</span></td>"
            f"<td><code>{html_escape(item['command'])}</code></td></tr>"
            for item in payload["external_checks"]
        )
        sell_now = "".join(f"<li>{html_escape(item)}</li>" for item in payload["sell_now"])
        do_not = "".join(f"<li>{html_escape(item)}</li>" for item in payload["do_not_claim_yet"])
        hard = "".join(f"<li>{html_escape(item)}</li>" for item in payload["hard_blocks"]) or "<li>None for controlled pilot readiness.</li>"
        soft = "".join(f"<li>{html_escape(item)}</li>" for item in payload["soft_blocks"]) or "<li>No current disclosure warning beyond standard product boundaries.</li>"
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Research readiness</div>"
            "<h1>Readiness Checklist</h1>"
            "<p class=\"doc-lede\">Operator-facing summary for deciding whether 13FLOW is useful enough as an open research surface today.</p></div>"
            f"<aside class=\"doc-panel\"><h3>Status</h3><p><span class=\"pill\">{html_escape(payload['status'])}</span></p>"
            f"<p class=\"meta\">read_only=true · public_validation_claim=false</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str((snapshot.get('counts') or {}).get('funds') or 0))}</b><span>tracked funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(quality.get('trusted_funds') or 0))}</b><span>trusted funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(quality.get('quarantined_funds') or 0))}</b><span>quarantined funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(snapshot.get('latest_13f_quarter') or '-')}</b><span>latest 13F</span></div>"
            "</section>"
            "<div class=\"split\"><section class=\"panel\"><h2>Hard Blocks</h2><ul>" + hard + "</ul></section>"
            "<section class=\"panel\"><h2>Disclosures</h2><ul>" + soft + "</ul></section></div>"
            "<h2>Public Checks</h2>"
            f"<table><thead><tr><th>Check</th><th>Status</th><th>Summary</th><th>Evidence</th></tr></thead><tbody>{public_rows}</tbody></table>"
            "<h2>External Operator Checks</h2>"
            f"<table><thead><tr><th>Check</th><th>Status</th><th>Command</th></tr></thead><tbody>{external_rows}</tbody></table>"
            "<div class=\"split\"><section class=\"panel\"><h2>Ready Evidence</h2><ul>" + sell_now + "</ul></section>"
            "<section class=\"panel\"><h2>Do Not Claim Yet</h2><ul>" + do_not + "</ul></section></div>"
            "<p class=\"lede\"><a class=\"pill\" href=\"/api/research-readiness\">Machine-readable readiness</a> "
            "<a class=\"pill\" href=\"/api/product-status\">Product status</a> "
            "<a class=\"pill\" href=\"/security\">Security posture</a> "
            "<a class=\"pill\" href=\"/validation\">Validation boundary</a></p>"
        )
        return _html_response("Research Readiness", body)

    @app.get("/security")
    def security_page():
        payload = security_posture_payload()
        public = payload["public_surface"]
        pro = payload["pro_surface"]
        mcp = payload["mcp_surface"]
        quality = payload["data_quality"]
        ops = payload["operations"]
        privacy = payload["privacy"]
        public_controls = "".join(f"<li>{html_escape(item)}</li>" for item in public.get("headers") or [])
        non_claims = "".join(f"<li>{html_escape(item)}</li>" for item in payload.get("non_claims") or [])
        questions = "".join(f"<li>{html_escape(item)}</li>" for item in payload.get("buyer_security_questions") or [])
        evidence = "".join(
            f"<li><a href=\"{html_escape(item['href'], quote=True)}\">{html_escape(item['label'])}</a></li>"
            for item in payload.get("evidence_links") or []
        )
        external = "".join(
            f"<tr><td>{html_escape(item.get('id') or '-')}</td>"
            f"<td><span class=\"pill\">{html_escape(item.get('status') or '-')}</span></td>"
            f"<td><code>{html_escape(item.get('command') or '-')}</code></td></tr>"
            for item in ops.get("external_checks_required") or []
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Security posture</div>"
            "<h1>Research Surface Security</h1>"
            "<p class=\"doc-lede\">Evidence pack for the open research surface: implemented controls, operator-side checks and explicit non-claims. "
            "It is designed for security review without exposing secrets, tokens, hashes, IPs, user agents or request bodies.</p></div>"
            f"<aside class=\"doc-panel\"><h3>Status</h3><p><span class=\"pill\">{html_escape(payload['status'])}</span></p>"
            f"<p class=\"meta\">generated={html_escape(payload['generated_at'])}</p>"
            f"<p class=\"meta\">sha={html_escape(payload['git_sha'])}</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{str(public.get('synthetic_data')).lower()}</b><span>synthetic data</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(quality.get('trusted_funds') or 0))}</b><span>trusted funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(pro['workspace_limits']['max_watchlists_per_key']))}</b><span>watchlists/key</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(pro['workspace_limits']['max_request_bytes']))}</b><span>max request bytes</span></div>"
            "</section>"
            "<div class=\"split\"><section class=\"panel\"><h2>Public Surface</h2>"
            f"<p><span class=\"pill\">{html_escape(public['mode'])}</span><span class=\"pill\">auth:{html_escape(public['auth_billing_accounts'])}</span></p>"
            f"<p>{html_escape(public['mutation_policy'])}</p><ul>{public_controls}</ul></section>"
            "<section class=\"panel\"><h2>Private Surface</h2>"
            f"<p><span class=\"pill\">token_in_url:{str(pro['token_in_url_allowed']).lower()}</span><span class=\"pill\">storage:sessionStorage</span></p>"
            f"<p>{html_escape(pro['service_boundary'])}</p><p class=\"meta\">{html_escape(pro['audit'])}</p></section></div>"
            "<div class=\"split\"><section class=\"panel\"><h2>MCP Boundary</h2>"
            f"<p>{html_escape(mcp['host_origin_policy'])}</p><p>{html_escape(mcp['pro_tool_boundary'])}</p></section>"
            "<section class=\"panel\"><h2>Data Quality Gate</h2>"
            f"<p><span class=\"pill\">mode:{html_escape(quality['mode'])}</span><span class=\"pill\">human_review:{str(quality['manual_13f_review_required_for_routine_publication']).lower()}</span></p>"
            f"<p>{html_escape(quality['signal_rule'])}</p></section></div>"
            "<section class=\"doc-section\"><h2>Operator Checks</h2>"
            f"<p>{html_escape(ops['operator_boundary'])}</p>"
            f"<table><thead><tr><th>Check</th><th>Status</th><th>Command</th></tr></thead><tbody>{external}</tbody></table></section>"
            "<div class=\"split\"><section class=\"panel\"><h2>Privacy</h2>"
            f"<p><span class=\"pill\">tokens_echoed:{str(privacy['tokens_echoed']).lower()}</span>"
            f"<span class=\"pill\">secrets_in_payloads:{str(privacy['secrets_in_payloads']).lower()}</span></p>"
            f"<p>{html_escape(privacy['payload_policy'])}</p></section>"
            "<section class=\"panel\"><h2>Non-Claims</h2><ul>" + non_claims + "</ul></section></div>"
            "<div class=\"split\" style=\"margin-top:18px\"><section class=\"panel\"><h2>Buyer Security Questions</h2><ul>" + questions + "</ul></section>"
            "<section class=\"panel\"><h2>Evidence Links</h2><ul>" + evidence + "</ul></section></div>"
            "<p class=\"lede\"><a class=\"pill\" href=\"/api/security-posture\">Machine-readable security posture</a> "
            "<a class=\"pill\" href=\"/readiness\">Research readiness</a></p>"
        )
        return _html_response("Security Posture", body)

    @app.get("/pilot")
    def pilot_intake_page():
        payload = pilot_intake_payload()
        privacy = payload["privacy"]
        fields = "".join(
            "<tr>"
            f"<td><code>{html_escape(field.get('id') or '-')}</code></td>"
            f"<td>{html_escape(field.get('label') or '-')}</td>"
            f"<td><span class=\"pill\">required:{str(field.get('required')).lower()}</span></td>"
            f"<td>{html_escape(str(field.get('purpose') or field.get('must_acknowledge') or '-'))}</td>"
            "</tr>"
            for field in payload.get("required_fields") or []
        )
        checks = "".join(f"<li>{html_escape(item)}</li>" for item in payload.get("pre_issue_checks") or [])
        links = "".join(
            f"<li><a href=\"{html_escape(item['href'], quote=True)}\">{html_escape(item['label'])}</a></li>"
            for item in payload.get("evidence_links") or []
        )
        note = "\n".join(str(x) for x in payload.get("operator_note_template") or [])
        packages = "".join(
            f"<span class=\"pill\">{html_escape(str(pkg))}</span>"
            for pkg in payload.get("pilot_packages") or []
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Pilot intake</div>"
            "<h1>Operator Review Intake</h1>"
            "<p class=\"doc-lede\">Operator-side checklist for issuing a bounded private key. "
            "The public site does not submit this data, store visitor PII, collect tokens or create accounts.</p></div>"
            f"<aside class=\"doc-panel\"><h3>Status</h3><p><span class=\"pill\">{html_escape(payload['status'])}</span></p>"
            f"<p class=\"meta\">public_form_submission={str(payload['public_form_submission']).lower()}</p>"
            f"<p class=\"meta\">server_side_pii_storage={str(privacy['server_side_pii_storage']).lower()}</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{str(payload['self_serve_checkout']).lower()}</b><span>public accounts</span></div>"
            f"<div class=\"doc-metric\"><b>{str(payload['public_form_submission']).lower()}</b><span>public submit</span></div>"
            f"<div class=\"doc-metric\"><b>{str(privacy['token_collection']).lower()}</b><span>token collection</span></div>"
            f"<div class=\"doc-metric\"><b>{str(privacy['secret_collection']).lower()}</b><span>secret collection</span></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>Review Scope</h2><p>" + packages + "</p></section>"
            "<section class=\"doc-section\"><h2>Required Fields</h2>"
            f"<table><thead><tr><th>ID</th><th>Field</th><th>Required</th><th>Purpose</th></tr></thead><tbody>{fields}</tbody></table></section>"
            "<div class=\"split\"><section class=\"panel\"><h2>Pre-Issue Checks</h2><ul>" + checks + "</ul></section>"
            "<section class=\"panel\"><h2>Privacy Boundary</h2>"
            f"<p><span class=\"pill\">storage:{html_escape(str(privacy['browser_storage']))}</span></p>"
            f"<p>{html_escape(privacy['retention_note'])}</p>"
            f"<p class=\"meta\">recommended_channel={html_escape(privacy['recommended_channel'])}</p></section></div>"
            "<section class=\"doc-section\"><h2>Operator Note Template</h2>"
            f"<pre><code>{html_escape(note)}</code></pre></section>"
            "<div class=\"split\"><section class=\"panel\"><h2>Evidence Links</h2><ul>" + links + "</ul></section>"
            "<section class=\"panel\"><h2>Boundary</h2>"
            "<p>The sandbox key is instant. Operator review is required before any production key is issued. This page is not a contract and not investment advice.</p></section></div>"
            "<p class=\"lede\"><a class=\"pill\" href=\"/api/pilot-intake\">Machine-readable pilot intake</a> "
            "<a class=\"pill\" href=\"/api/pilot-intake.md\">Markdown export</a> "
            "<a class=\"pill\" href=\"/trust-artifact\">Trust artifact</a> "
            "<a class=\"pill\" href=\"/security\">Security posture</a></p>"
        )
        return _html_response("Pilot Intake", body)

    @app.get("/pilot/request")
    def pilot_request_page():
        body = """
<style>
.request-app{display:grid;gap:14px}
.request-grid{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:14px;align-items:start}
.request-panel{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px;min-width:0}
.request-panel h2,.request-panel h3{font-size:18px;margin:0 0 10px}
.request-form{display:grid;gap:10px}
.request-form label{display:grid;gap:5px;color:var(--faint);font-family:var(--mono);font-size:11px;text-transform:uppercase;letter-spacing:.08em}
.request-form input,.request-form select,.request-form textarea{width:100%;border:1px solid var(--line);border-radius:8px;background:var(--panel-2);color:var(--text);font:inherit;padding:10px 11px;letter-spacing:0}
.request-form textarea{min-height:76px;resize:vertical}
.request-actions{display:flex;gap:8px;flex-wrap:wrap}
.request-button{border:1px solid var(--line);border-radius:8px;background:var(--panel-2);color:var(--text);font-weight:800;padding:10px 12px;min-height:42px;cursor:pointer}
.request-button.primary{background:var(--accent);border-color:var(--accent);color:#06140f}
.request-status{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);color:var(--muted);padding:10px 12px;font-family:var(--mono);font-size:12px;overflow-wrap:anywhere}
.request-output{white-space:pre-wrap;overflow:auto;max-height:520px;border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:12px;font-family:var(--mono);font-size:12px;color:var(--muted)}
@media(max-width:900px){.request-grid{grid-template-columns:1fr}}
</style>
<section class="doc-hero"><div class="doc-copy"><div class="kicker">Operator request</div>
<h1>Assisted Operator Request</h1>
<p class="doc-lede">Client-side request builder for a private operator review. The form does not submit to 13FLOW, store visitor PII, collect tokens or create keys.</p></div>
<aside class="doc-panel"><h3>Boundary</h3><p><span class="pill">server_side_pii_storage:false</span><span class="pill">public_submission_endpoint:none</span><span class="pill">tokens_collected:false</span></p></aside></section>
<main class="request-app" data-pilot-request-app>
  <section class="request-grid">
    <section class="request-panel">
      <h2>Request Details</h2>
      <form id="pilotRequestForm" class="request-form">
        <label>Organization <input name="organization" autocomplete="organization" maxlength="160" required></label>
        <label>Business contact <input name="billing_contact" autocomplete="email" maxlength="200" required></label>
        <label>Security contact <input name="security_contact" autocomplete="email" maxlength="200"></label>
        <label>Workflow <select name="workflow"><option>research desk</option><option>data pipeline</option><option>MCP agent</option><option>monitoring</option><option>internal dashboard</option></select></label>
        <label>Package <select name="package" id="pilotPackageSelect"></select></label>
        <label>Requested scopes <input name="requested_scopes" value="funds:read,quality:read,workspace:write" maxlength="200" required></label>
        <label>Expected volume <input name="expected_volume" placeholder="60/min, 5000/day, no burst automation before approval" maxlength="220" required></label>
        <label>Secure delivery channel <input name="token_delivery_channel" placeholder="operator-approved secure channel" maxlength="220"></label>
        <label>Security requirements <textarea name="security_requirements" placeholder="IP allow-listing, DPA, retention, custom terms, or none"></textarea></label>
        <label>Boundary acknowledgement <textarea name="boundary_ack" required>13FLOW is a research screen, not investment advice.</textarea></label>
        <div class="request-actions"><button class="request-button primary" type="submit">Generate note</button><button id="pilotCopyNote" class="request-button" type="button">Copy note</button></div>
      </form>
    </section>
    <section class="request-panel">
      <h2>Operator Note</h2>
      <div id="pilotRequestStatus" class="request-status">No note generated.</div>
      <pre id="pilotRequestOutput" class="request-output">Fill the form to generate a copyable operator note.</pre>
    </section>
  </section>
  <section class="request-panel"><h2>Privacy</h2><p><span class="pill">no browser storage</span><span class="pill">no public submit</span><span class="pill">admin review required</span></p><p>This page is a formatter. Send the generated note only through the operator-selected channel.</p></section>
</main>
"""
        script = r"""
(() => {
  const app = document.querySelector("[data-pilot-request-app]");
  if (!app) return;
  const $ = (id) => document.getElementById(id);
  const escText = (value) => String(value || "").trim();
  let latestNote = "";
  function setStatus(message, bad=false) {
    const node = $("pilotRequestStatus");
    node.textContent = message;
    node.style.borderColor = bad ? "rgba(239,106,82,.55)" : "var(--line-soft)";
  }
  function formPayload(form) {
    const data = new FormData(form);
    return Object.fromEntries(Array.from(data.entries()).map(([k, v]) => [k, escText(v)]));
  }
  function renderLocalNote(payload) {
    const scopes = payload.requested_scopes || "funds:read,quality:read,workspace:write";
    return [
      "13FLOW ASSISTED PILOT REQUEST",
      `organization: ${payload.organization || "<missing>"}`,
      `billing_contact: ${payload.billing_contact || "<missing>"}`,
      `security_contact: ${payload.security_contact || "<optional>"}`,
      `workflow: ${payload.workflow || "<missing>"}`,
      `package: ${payload.package || "<operator selects package>"}`,
      `requested_scopes: ${scopes}`,
      `expected_volume: ${payload.expected_volume || "<missing>"}`,
      `token_delivery_channel: ${payload.token_delivery_channel || "<secure channel selected by operator>"}`,
      `security_requirements: ${payload.security_requirements || "<none provided>"}`,
      `boundary_ack: ${payload.boundary_ack || "<missing>"}`,
      "operator_decision: <decline | issue bounded pilot key | request more info>",
    ].join("\n");
  }
  async function loadContract() {
    const res = await fetch("/api/pilot-request-assist", {headers: {"Accept": "application/json"}});
    const data = await res.json();
    const select = $("pilotPackageSelect");
    const packages = ((data.input_schema || {}).packages || data.pilot_packages || []);
    const samplePackage = ((data.sample_request || {}).package || "Open Research Surface");
    const values = packages.length ? packages : [samplePackage];
    select.innerHTML = values.map((x) => `<option>${String(x).replace(/[&<>"]/g, "")}</option>`).join("");
  }
  $("pilotRequestForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const payload = formPayload(event.currentTarget);
    latestNote = renderLocalNote(payload);
    $("pilotRequestOutput").textContent = latestNote;
    setStatus("Generated locally. Nothing was submitted to 13FLOW.");
  });
  $("pilotCopyNote").addEventListener("click", async () => {
    if (!latestNote) latestNote = $("pilotRequestOutput").textContent;
    try {
      await navigator.clipboard.writeText(latestNote);
      setStatus("Operator note copied.");
    } catch (_) {
      setStatus("Copy unavailable in this browser; select the note manually.", true);
    }
  });
  loadContract().catch(() => setStatus("Assistant contract unavailable; local form still works.", true));
})();
"""
        return _html_response("Pilot Request", body, script=script)

    @app.get("/buyer-pack")
    def buyer_pack_page():
        payload = buyer_pack_payload()
        snapshot = payload["snapshot"]
        terms = payload["terms_boundary"]
        proof_points = "".join(f"<li>{html_escape(item)}</li>" for item in payload["proof_points"])
        checklist = "".join(f"<li>{html_escape(item)}</li>" for item in payload["buyer_checklist"])
        questions = "".join(f"<li>{html_escape(item)}</li>" for item in payload["qualification_questions"])
        handoff = "".join(f"<li>{html_escape(item)}</li>" for item in payload["pilot_handoff"])
        next_steps = "".join(f"<li>{html_escape(item)}</li>" for item in payload["next_steps"])
        do_not = "".join(f"<li>{html_escape(item)}</li>" for item in payload["do_not_claim_yet"])
        evidence = "".join(
            f"<li><a href=\"{html_escape(item['href'], quote=True)}\">{html_escape(item['label'])}</a></li>"
            for item in payload["evidence_links"]
        )
        packages = "".join(
            "<article class=\"card\">"
            f"<h3>{html_escape(pkg.get('name') or 'Pilot')}</h3>"
            f"<p>{html_escape(pkg.get('term') or 'bounded evaluation')}</p>"
            f"<p><span class=\"pill\">public access open</span></p>"
            f"<p class=\"meta\">{html_escape(pkg.get('sell_when') or '')}</p>"
            "</article>"
            for pkg in payload["pilot_packages"]
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Research pack</div>"
            "<h1>13FLOW Research Review Pack</h1>"
            f"<p class=\"doc-lede\">{html_escape(payload['one_liner'])}</p></div>"
            f"<aside class=\"doc-panel\"><h3>Status</h3><p><span class=\"pill\">{html_escape(payload['status'])}</span></p>"
            f"<p class=\"meta\">read_only=true · public_validation_claim=false</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('funds') or 0))}</b><span>tracked funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('trusted_funds') or 0))}</b><span>trusted funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('latest_13f_quarter') or '-'))}</b><span>latest 13F</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('artifact_tickers') or 0))}</b><span>validation tickers</span></div>"
            "</section>"
            "<div class=\"split\"><section class=\"panel\"><h2>Proof Points</h2><ul>" + proof_points + "</ul></section>"
            "<section class=\"panel\"><h2>Do Not Claim Yet</h2><ul>" + do_not + "</ul></section></div>"
            "<div class=\"panel\" style=\"margin-top:18px\"><h2>Review Scope</h2><div class=\"grid\">" + packages + "</div></div>"
            "<div class=\"split\" style=\"margin-top:18px\"><section class=\"panel\"><h2>Research Checklist</h2><ul>" + checklist + "</ul></section>"
            "<section class=\"panel\"><h2>Research Questions</h2><ul>" + questions + "</ul></section></div>"
            "<div class=\"split\" style=\"margin-top:18px\"><section class=\"panel\"><h2>Integration Boundary</h2><ul>" + handoff + "</ul></section>"
            "<section class=\"panel\"><h2>Next Checks</h2><ul>" + next_steps + "</ul></section></div>"
            "<div class=\"split\" style=\"margin-top:18px\"><section class=\"panel\"><h2>Evidence Links</h2><ul>" + evidence + "</ul></section>"
            "<section class=\"panel\"><h2>Terms Boundary</h2>"
            f"<p><span class=\"pill\">public_offer:{html_escape(str(terms.get('public_offer')))}</span></p>"
            f"<p><span class=\"pill\">redistribution:{html_escape(str(terms.get('redistribution')))}</span></p>"
            f"<p><span class=\"pill\">production_key_review:{str(terms.get('operator_review_required')).lower()}</span></p>"
            "<p class=\"meta\">This pack is not investment advice, not a performance claim and not a solicitation.</p></section></div>"
            "<p class=\"lede action-row\"><a class=\"pill\" href=\"/api/buyer-pack\">Machine-readable research pack</a> "
            "<a class=\"pill\" href=\"/api/buyer-pack.md\">Markdown export</a> "
            "<a class=\"pill\" href=\"/buyer-pack/print\">Printable pack</a> "
            "<a class=\"pill\" href=\"/security\">Security posture</a> "
            ""
            "<a class=\"pill\" href=\"/readiness\">Research readiness</a></p>"
        )
        return _html_response("Research Review Pack", body)

    @app.get("/buyer-pack/print")
    def buyer_pack_print_page():
        payload = buyer_pack_payload()
        snapshot = payload["snapshot"]
        terms = payload["terms_boundary"]
        def list_items(items) -> str:
            return "".join(f"<li>{html_escape(str(item))}</li>" for item in (items or []))
        evidence = "".join(
            f"<li>{html_escape(item['label'])}: <code>{html_escape(item['href'])}</code></li>"
            for item in payload.get("evidence_links") or []
        )
        packages = "".join(
            "<tr>"
            f"<td>{html_escape(pkg.get('name') or '-')}</td>"
            f"<td>{html_escape(pkg.get('term') or '-')}</td>"
            "<td>not a public offer</td>"
            f"<td>{html_escape(pkg.get('sell_when') or '-')}</td>"
            "</tr>"
            for pkg in payload.get("pilot_packages") or []
        )
        body = (
            "<style>@media print{.topnav,.site-footer,.print-actions{display:none!important}.wrap{max-width:none;padding:0}body{background:#fff;color:#111}.doc-section,.doc-panel,.panel{break-inside:avoid;border-color:#bbb;background:#fff;color:#111}.doc-section p,.panel p,.doc-lede,li{color:#222}.pill{border-color:#777;color:#111}.doc-copy h1{font-size:38px}.doc-metrics{grid-template-columns:repeat(4,1fr)}}"
            ".print-cover{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:24px;margin-bottom:14px}.print-cover h1{font-size:46px;margin-bottom:10px}.print-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:14px}</style>"
            "<section class=\"print-cover\"><div class=\"kicker\">Shareable research pack</div>"
            "<h1>13FLOW Research Review Pack</h1>"
            f"<p class=\"doc-lede\">{html_escape(payload['one_liner'])}</p>"
            f"<p class=\"meta\">generated={html_escape(payload['generated_at'])}; git_sha={html_escape(payload['git_sha'])}</p>"
            "<p class=\"print-actions\"><span class=\"pill cta\">PDF-ready printable view</span>"
            "<a class=\"pill\" href=\"/api/buyer-pack.md\">Markdown export</a>"
            "<a class=\"pill\" href=\"/api/buyer-pack\">JSON contract</a></p></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('funds') or 0))}</b><span>tracked funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('trusted_funds') or 0))}</b><span>trusted funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('latest_13f_quarter') or '-'))}</b><span>latest 13F</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('artifact_tickers') or 0))}</b><span>validation tickers</span></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>Proof Points</h2><ul>"
            + list_items(payload.get("proof_points")) + "</ul></section>"
            "<section class=\"doc-section\"><h2>Review Scope</h2>"
            "<table><thead><tr><th>Name</th><th>Scope</th><th>Boundary</th><th>Review trigger</th></tr></thead>"
            f"<tbody>{packages}</tbody></table></section>"
            "<div class=\"split\"><section class=\"doc-section\"><h2>Research Checklist</h2><ul>"
            + list_items(payload.get("buyer_checklist")) + "</ul></section>"
            "<section class=\"doc-section\"><h2>Research Questions</h2><ul>"
            + list_items(payload.get("qualification_questions")) + "</ul></section></div>"
            "<div class=\"split\"><section class=\"doc-section\"><h2>Integration Boundary</h2><ul>"
            + list_items(payload.get("pilot_handoff")) + "</ul></section>"
            "<section class=\"doc-section\"><h2>Do Not Claim Yet</h2><ul>"
            + list_items(payload.get("do_not_claim_yet")) + "</ul></section></div>"
            "<section class=\"doc-section\"><h2>Evidence Links</h2><ul>"
            f"{evidence}</ul></section>"
            "<section class=\"doc-section\"><h2>Terms Boundary</h2>"
            f"<p><span class=\"pill\">public_offer:{html_escape(str(terms.get('public_offer')))}</span>"
            f"<span class=\"pill\">redistribution:{html_escape(str(terms.get('redistribution')))}</span>"
            f"<span class=\"pill\">investment_advice:{str(terms.get('investment_advice')).lower()}</span>"
            f"<span class=\"pill\">sla:{str(terms.get('managed_service_sla')).lower()}</span></p>"
            "<p class=\"callout\"><strong>Boundary:</strong> This pack is not investment advice, not a performance claim and not a solicitation.</p>"
            "</section>"
        )
        return _html_response("Printable Research Pack", body)

    @app.get("/validation")
    def validation_page():
        product = product_status_payload()
        validation = product["validation"]
        artifact = validation["current_artifact"]
        metrics = validation["metrics_snapshot"]

        def pct(value: object) -> str:
            try:
                return f"{float(value) * 100:.1f}%"
            except (TypeError, ValueError):
                return "-"

        proof_rows = [
            ("Artifact status", artifact["schema_status"]),
            ("Evidence review", artifact["evidence_review_status"]),
            ("Metrics status", artifact["metrics_status"]),
            ("Feature scope", artifact["feature_scope"]),
            ("Rows", str(artifact["row_count"])),
            ("Tickers", str(artifact["ticker_count"])),
            ("Row errors", str(artifact["row_error_count"])),
            ("Rows with Form 4 accessions", str(artifact["rows_with_form4_accessions"])),
            ("Rows with open-market buyers", str(artifact["rows_with_open_market_buyers"])),
            ("Tickers with open-market buyers", str(artifact["tickers_with_open_market_buyers"])),
            ("20d forward-return coverage", pct(artifact["forward_return_coverage"]["forward_return_20d"])),
            ("60d forward-return coverage", pct(artifact["forward_return_coverage"]["forward_return_60d"])),
            ("120d forward-return coverage", pct(artifact["forward_return_coverage"]["forward_return_120d"])),
        ]
        proof_html = "".join(
            f"<tr><td>{html_escape(k)}</td><td><code>{html_escape(v)}</code></td></tr>"
            for k, v in proof_rows
        )

        metric_rows = [
            ("Split", metrics["split"]),
            ("Model", metrics["model"]),
            ("Horizon", f"{metrics['horizon_days']} trading days"),
            ("n", str(metrics["n"])),
            ("Rank IC", str(metrics["rank_ic"])),
            ("Permutation p-value", str(metrics["rank_ic_permutation_p"])),
            ("Top-bottom spread", str(metrics["top_bottom_spread"])),
            ("Top-bottom spread CI95", f"{metrics['top_bottom_spread_ci95'][0]} -> {metrics['top_bottom_spread_ci95'][1]}"),
            ("Hit rate", pct(metrics["hit_rate"])),
            ("Mean forward return", pct(metrics["mean_forward_return"])),
        ]
        metrics_html = "".join(
            f"<tr><td>{html_escape(k)}</td><td><code>{html_escape(v)}</code></td></tr>"
            for k, v in metric_rows
        )

        proves = [
            "The local feature table is mechanically schema-valid.",
            "The 25-ticker artifact joins 13F and reviewed Form 4 accessions.",
            "Forward returns are complete for the 20d, 60d and 120d horizons on the mature window.",
            "The artifact is ready for human methodology review.",
        ]
        does_not = [
            "It does not prove validated alpha.",
            "It does not provide a probability, price target or expected-return model.",
            "It does not cover the full historical universe.",
            "It does not complete price-source, delisting, liquidity, costs or no-lookahead review.",
        ]
        proves_html = "".join(f"<li>{html_escape(item)}</li>" for item in proves)
        does_not_html = "".join(f"<li>{html_escape(item)}</li>" for item in does_not)
        sources = [
            ("/api/product-status", "Machine-readable validation boundary"),
            ("/api/methodology/app", "Application methodology contract"),
            ("/api/methodology/confluence-v1", "Frozen Confluence v1 contract"),
            ("/status", "Deployment and runtime proof"),
            ("/pro", "Commercial access boundary"),
        ]
        source_html = "".join(
            f"<tr><td><a href=\"{html_escape(path)}\"><code>{html_escape(path)}</code></a></td>"
            f"<td>{html_escape(desc)}</td></tr>"
            for path, desc in sources
        )

        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Evidence, not hype</div>"
            "<h1>Validation</h1>"
            "<p class=\"doc-lede\">Current Confluence evidence pack for 13FLOW. "
            "This page is intentionally conservative: it separates mechanical dataset readiness "
            "from any alpha or investment-performance claim, so a reviewer can see exactly what is ready "
            "and what still needs review.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/product-status\">Product status JSON</a>"
            "<a class=\"pill\" href=\"/api/methodology/confluence-v1\">Confluence v1 contract</a>"
            "<a class=\"pill\" href=\"/methodology/app\">Methodology</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Current status</h3>"
            f"<p><span class=\"pill\">{html_escape(validation['status'])}</span></p>"
            f"<p>{html_escape(validation['blocked_by'])}</p>"
            f"<p>Public validation claim: <code>{str(artifact['public_validation_claim']).lower()}</code></p>"
            f"<p>Publishable as full validation: <code>{str(artifact['publishable_as_full_validation']).lower()}</code></p>"
            f"<p class=\"meta\">score_claim={html_escape(validation['score_claim'])}</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(artifact['row_count']))}</b><span>feature rows</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(artifact['ticker_count']))}</b><span>tickers</span></div>"
            f"<div class=\"doc-metric\"><b>{pct(artifact['forward_return_coverage']['forward_return_60d'])}</b><span>60d return coverage</span></div>"
            f"<div class=\"doc-metric\"><b>{pct(metrics['hit_rate'])}</b><span>60d hit rate</span></div>"
            "</section>"
            "<section class=\"runbook\">"
            "<div class=\"runstep\"><b>01 · Scope</b><span>25 liquid tickers with mature 13F plus Form 4 evidence.</span></div>"
            "<div class=\"runstep\"><b>02 · Gate</b><span>Schema and row checks pass before any public claim.</span></div>"
            "<div class=\"runstep\"><b>03 · Metrics</b><span>Descriptive results are weak or neutral, not promotional.</span></div>"
            "<div class=\"runstep\"><b>04 · Next</b><span>Full-universe adjusted-price review remains the required artifact.</span></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>Mechanical Evidence</h2>"
            "<p class=\"callout\"><strong>Readable takeaway:</strong> the evidence pack is structurally ready for review, "
            "but it is not yet a published validation study.</p>"
            f"<table><thead><tr><th>Field</th><th>Value</th></tr></thead><tbody>{proof_html}</tbody></table></section>"
            "<section class=\"doc-section\"><h2>Descriptive Metrics</h2>"
            "<p class=\"lede\">These 60-day metrics are weak or neutral. They are useful as a "
            "review checkpoint, not as a performance promise.</p>"
            f"<table><thead><tr><th>Metric</th><th>Value</th></tr></thead><tbody>{metrics_html}</tbody></table>"
            f"<p class=\"meta\">{html_escape(metrics['interpretation'])}</p></section>"
            "<section class=\"split\">"
            "<div class=\"doc-section\"><h2>What this proves</h2><ul>" + proves_html + "</ul></div>"
            "<div class=\"doc-section\"><h2>What this does not prove</h2><ul>" + does_not_html + "</ul></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>How to use this page</h2>"
            "<div class=\"mini-list\">"
            "<div><b>For analysts:</b> use the validation boundary to decide how much weight to give a Confluence signal before reading the filings.</div>"
            "<div><b>For reviewers:</b> use the status, artifact hashes and source links as due-diligence evidence before relying on the data.</div>"
            "<div><b>For operators:</b> do not market output as validated alpha until the next artifact covers broader history, adjusted prices and no-lookahead controls.</div>"
            "</div></section>"
            "<section class=\"doc-section\"><h2>Verification Links</h2>"
            f"<table><thead><tr><th>Surface</th><th>Use</th></tr></thead><tbody>{source_html}</tbody></table></section>"
        )
        return _html_response("Validation", body)

    def pro_offer_payload() -> dict:
        return _cached_public_payload("pro_offer", _pro_offer_payload)

    def _pro_offer_payload() -> dict:
        status = product_status_payload()
        live = live_status_payload()
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "status": "public_offer_retired",
            "compatibility_note": "This endpoint is kept for older clients but the public commercial layer is paused.",
            "core_v1_boundary": core_v1_boundary_payload(),
            "offer": {
                "name": "13FLOW Open Research Surface",
                "audience": ["agent builders", "research operations", "analysts reading source-linked filings"],
                "self_serve_checkout": False,
                "public_sandbox": {
                    "instant_key_url": "/api/sandbox/key",
                    "docs": "/sandbox",
                    "scope": "sandbox-only public demo token",
                    "default_limits": {"per_min": 20, "per_day": 200},
                },
            },
            "public_surface": {
                "name": "13FLOW Open Research Surface",
                "positioning": (
                    "Open, source-linked SEC filing research surfaces with explicit quality, "
                    "methodology and validation boundaries."
                ),
                "audience": ["agent builders", "research operations", "analysts reading source-linked filings"],
                "access_model": "open_public_research",
                "payment_flow": False,
                "browser_account": False,
                "public_sandbox": {
                    "instant_key_url": "/api/sandbox/key",
                    "docs": "/sandbox",
                    "scope": "sandbox-only public demo token",
                    "default_limits": {"per_min": 20, "per_day": 200},
                },
                "mcp_public_demo": {
                    "included": True,
                    "scope": "public tools/list plus read-only product/status demo",
                    "docs": "/developers",
                },
            },
            "plans": [],
            "buyer_checklist": [],
            "commercial_model": {
                "status": "paused",
                "public_price_displayed": False,
                "recommended_packages": [],
                "market_context": [
                    {
                        "provider": "SEC EDGAR",
                        "source_url": "https://www.sec.gov/search-filings/edgar-application-programming-interfaces",
                        "observed_offer": "official EDGAR JSON APIs and nightly bulk files",
                        "risk_if_competing_directly": "free official source makes raw filing resale indefensible",
                        "thirteenflow_response": "Use official filings as source truth; 13FLOW adds workflow structure, quality boundaries and source-linked review."
                    },
                    {
                        "provider": "sec-api",
                        "source_url": "https://sec-api.io/",
                        "observed_offer": "broad SEC filing API suite for developers",
                        "risk_if_competing_directly": "a generic SEC API comparison turns 13FLOW into a commodity endpoint",
                        "thirteenflow_response": "13FLOW is narrower: a filing trust layer and research workflow surface, not a broad SEC API catalogue."
                    },
                    {
                        "provider": "Financial Datasets",
                        "source_url": "https://www.financialdatasets.ai/",
                        "observed_offer": "developer-oriented financial data APIs beyond SEC filing workflow",
                        "risk_if_competing_directly": "broad financial API catalogues are not the current 13FLOW wedge",
                        "thirteenflow_response": "13FLOW focuses on SEC filing evidence, not a broad market-data catalogue."
                    },
                    {
                        "provider": "Dataroma",
                        "source_url": "https://www.dataroma.com/",
                        "observed_offer": "free curated superinvestor portfolio browsing",
                        "risk_if_competing_directly": "free curation absorbs casual retail interest",
                        "thirteenflow_response": "13FLOW keeps machine-readable source links and quality warnings visible for workflows."
                    },
                ],
                "evidence_pack": ["/sandbox", "/alternatives", "/trust-artifact", "/validation", "/status", "/api/openapi.json"],
            },
            "sales_packet": {
                "qualification_questions": [],
                "lead_reply_template": "The public research surface is open. Use /sandbox, /developers and /trust-artifact.",
                "pilot_handoff": [],
                "operator_note_schema": {},
            },
            "included": [
                {
                    "capability": "Open research API",
                    "details": ["public status", "funds", "stocks", "quality", "validation", "methodology"],
                },
                {
                    "capability": "Sandbox demo",
                    "details": ["instant public token", "bounded status/funds probes", "minimal MCP shape"],
                },
            ],
            "not_included_yet": status["offer_boundary"]["do_not_claim_yet"],
            "default_limits": {
                "sandbox_rate_per_min": 20,
                "sandbox_rate_per_day": 200,
                "max_positions_per_fund_detail": 1000,
                "max_moves_per_fund_detail": 2000,
            },
            "onboarding": [
                "Open /sandbox and run the public probes.",
                "Use /trust-artifact and /validation to inspect evidence boundaries.",
                "Use /developers for public API and MCP examples.",
            ],
            "client_probes": {
                "sandbox_key": "curl -fsS https://13flow.eu/api/sandbox/key",
                "sandbox_status": "curl -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/status",
                "sandbox_funds": "curl -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/funds",
                "mcp_minimum": "curl -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/mcp-minimum",
            },
            "security": {
                "sandbox_key_storage": "sandbox token is deterministic, public and non-production",
                "private_surface_boundary": "sandbox tokens cannot authenticate private operator/admin endpoints",
                "tokens_echoed": False,
            },
            "truth_boundary": status["validation"],
        }

    def _sandbox_token() -> str:
        seed = f"13flow-sandbox:{_git_sha()}:{os.path.abspath(db_path)}"
        return "13flow_sandbox_" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]

    def _sandbox_key_payload() -> dict:
        offer = pro_offer_payload()
        limits = offer["offer"]["public_sandbox"]["default_limits"]
        token = _sandbox_token()
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "token": token,
            "token_type": "Bearer",
            "scope": "sandbox_only",
            "production_access": False,
            "security_boundary": "This token is public, deterministic and cannot authenticate private operator/admin endpoints or create credentials.",
            "limits": limits,
            "expires": "rotates when the deployed build or database path changes",
            "headers": {
                "authorization": f"Authorization: Bearer {token}",
                "x_13flow_sandbox_key": token,
            },
            "quickstart": [
                "curl -fsS https://13flow.eu/api/sandbox/key",
                "curl -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/status",
                "curl -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/funds",
                "curl -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/mcp-minimum",
            ],
        }

    def _sandbox_auth_error(status: int, message: str):
        return jsonify({
            "error": message,
            "scope": "sandbox_only",
            "docs": "/sandbox",
            "production_access": False,
        }), status

    def _require_sandbox_key():
        auth = request.headers.get("Authorization", "")
        token = ""
        if auth.lower().startswith("bearer "):
            token = auth.split(None, 1)[1].strip()
        token = token or request.headers.get("X-13FLOW-Sandbox-Key", "").strip()
        if token != _sandbox_token():
            return None, _sandbox_auth_error(401, "sandbox_key_required")
        now = int(time.time())
        day = now // 86400
        minute = now // 60
        key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]
        state = sandbox_rate.setdefault(key, {"day": day, "day_count": 0, "minute": minute, "minute_count": 0})
        if state.get("day") != day:
            state.update({"day": day, "day_count": 0})
        if state.get("minute") != minute:
            state.update({"minute": minute, "minute_count": 0})
        limits = pro_offer_payload()["offer"]["public_sandbox"]["default_limits"]
        if state.get("minute_count", 0) >= int(limits["per_min"]):
            return None, _sandbox_auth_error(429, "sandbox_rate_limited_per_minute")
        if state.get("day_count", 0) >= int(limits["per_day"]):
            return None, _sandbox_auth_error(429, "sandbox_rate_limited_per_day")
        state["minute_count"] = int(state.get("minute_count", 0)) + 1
        state["day_count"] = int(state.get("day_count", 0)) + 1
        return {"token_hash": key, "limits": limits, "remaining_day": max(0, int(limits["per_day"]) - state["day_count"])}, None

    def trust_artifact_payload() -> dict:
        def factory():
            live = live_status_payload()
            rows = []
            s = store()
            try:
                active = _public_active_ciks(s)
                if active:
                    placeholders = ",".join("?" for _ in active)
                    sql = f"""
                        WITH latest AS (
                            SELECT cik, MAX(report_date) AS report_date
                            FROM filings
                            WHERE cik IN ({placeholders})
                            GROUP BY cik
                        )
                        SELECT COALESCE(NULLIF(h.ticker, ''), h.cusip) AS symbol,
                               COUNT(DISTINCT f.cik) AS fund_count,
                               SUM(COALESCE(h.value_usd, 0)) AS value_usd,
                               COUNT(*) AS position_count
                        FROM latest_filings lf
                        JOIN portfolio_holdings h ON h.accession = lf.accession
                        JOIN portfolio_filings f ON f.accession = lf.accession
                        JOIN latest l ON l.cik = f.cik AND l.report_date = f.report_date
                        WHERE f.composition_status = 'complete'
                          AND COALESCE(NULLIF(h.ticker, ''), h.cusip) IS NOT NULL
                        GROUP BY symbol
                        ORDER BY value_usd DESC, fund_count DESC, symbol ASC
                        LIMIT 250
                    """
                    cur = s.conn.execute(sql, tuple(active))
                    rows = [dict(r) for r in cur.fetchall()]
            finally:
                s.close()
            return {
                "app": "13flow",
                "generated_at": _now_iso(),
                "git_sha": _git_sha(),
                "artifact_type": "trust_layer_not_alpha",
                "scope": "latest complete public 13F portfolios aggregated by symbol across tracked active funds",
                "ticker_count": len(rows),
                "sample_limit": 250,
                "larger_than_legacy_25_ticker_validation_sample": len(rows) > 25,
                "legacy_validation_sample_tickers": 25,
                "public_validation_claim": False,
                "alpha_claim": False,
                "value_claim": "trust layer: source-linked coverage, quality boundary and machine-readable evidence; not signal alpha",
                "data_as_of": live.get("data_as_of"),
                "latest_13f_quarter": live.get("latest_13f_quarter"),
                "rows": rows,
            }
        return _cached_public_payload("trust_artifact", factory)

    @app.get("/api/sandbox/key")
    def sandbox_key_ep():
        return jsonify(_sandbox_key_payload())

    @app.get("/api/sandbox/v1/status")
    def sandbox_status_ep():
        ctx, err = _require_sandbox_key()
        if err:
            return err
        live = live_status_payload()
        return jsonify({
            "app": "13flow",
            "mode": "sandbox",
            "production_access": False,
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "public_state": live.get("public_state"),
            "latest_13f_quarter": live.get("latest_13f_quarter"),
            "counts": live.get("counts"),
            "rate_limit": ctx,
            "boundary": "sandbox key proves integration shape only; private operator/admin endpoints remain unavailable",
        })

    @app.get("/api/sandbox/v1/funds")
    def sandbox_funds_ep():
        ctx, err = _require_sandbox_key()
        if err:
            return err
        funds = funds_payload().get("funds", [])[:3]
        return jsonify({
            "app": "13flow",
            "mode": "sandbox",
            "production_access": False,
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "limit": 3,
            "funds": funds,
            "rate_limit": ctx,
            "boundary": "sample public rows only; not a bulk export",
        })

    @app.get("/api/sandbox/v1/mcp-minimum")
    def sandbox_mcp_minimum_ep():
        ctx, err = _require_sandbox_key()
        if err:
            return err
        return jsonify({
            "app": "13flow",
            "mode": "sandbox",
            "production_access": False,
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "public_demo_included": True,
            "standalone_mcp_product": False,
            "mcp_endpoint": "/api/mcp",
            "minimum": [
                {"method": "tools/list", "purpose": "discover public and gated tools"},
                {"tool": "get_product_status", "purpose": "read product and validation boundary"},
                {"tool": "get_live_status", "purpose": "read public dataset state"},
            ],
            "not_included": ["standalone MCP product", "private operator/admin access", "SLA"],
            "rate_limit": ctx,
        })

    @app.get("/api/trust-artifact")
    def trust_artifact_ep():
        return jsonify(trust_artifact_payload())

    @app.get("/api/pro-offer")
    def pro_offer_ep():
        return jsonify(pro_offer_payload())

    # ---- dashboard ------------------------------------------------------
    def _dashboard_live_status() -> dict[str, str]:
        status = live_status_payload()
        counts = status["counts"]
        quality = status["quality_summary"]
        latest_s = status["latest_13f_quarter"] or "n/a"
        coverage = status.get("coverage") or {}
        cov = coverage.get("overall_value_share")
        cov_s = f"{cov * 100:.1f}%" if isinstance(cov, (int, float)) else "n/a"
        if status["public_state"] == "LIVE":
            src_text = "LIVE · EDGAR"
            prefix = "Live data status: LIVE EDGAR."
        elif status["public_state"] == "DEMO":
            src_text = "DEMO SAMPLE"
            prefix = "Live data status: DEMO SAMPLE."
        else:
            src_text = "DEGRADED"
            prefix = "Live data status: DEGRADED."
        detail = (
            f"State: {status['public_state']} · Source: {status['source']} · "
            f"{counts['funds']} funds · {counts['filings']} filings · "
            f"{counts['latest_filings']} latest rows · latest 13F {latest_s} · "
            f"coverage {cov_s} · commit {status['git_sha'][:12]}"
        )
        crawler = (
            f"{prefix} /api/version SHA {status['git_sha']}; generated_at={status['generated_at']}; "
            f"data_as_of={status.get('data_as_of') or 'n/a'}; "
            f"period_13f={status['period_13f']['from']}..{status['period_13f']['to']}; "
            f"uses_synthetic_data={str(status['uses_synthetic_data']).lower()}; "
            f"coverage={cov_s}; latest_accessions={status['accessions']['latest_count']}; "
            f"/api/funds serves {counts['funds']} funds; latest 13F quarter {latest_s}; "
            f"data quality has {quality['current_review_items']} current-quarter review items and "
            f"{quality['historical_review_items']} historical review items."
        )
        return {
            "src_text": src_text,
            "src_detail": detail,
            "crawler": crawler,
        }

    def _inject_dashboard_live_status(markup: str) -> str:
        try:
            status = _dashboard_live_status()
            is_live = True
        except Exception as e:  # noqa: BLE001
            app.logger.warning("dashboard live-status injection failed: %s", e)
            is_live = False
            status = {
                "src_text": "VERIFYING DATA",
                "src_detail": "Source: SEC EDGAR · public API verification pending",
                "crawler": (
                    "Live data status pending. Public verification endpoints: "
                    "/api/version, /api/funds, /api/data-quality."
                ),
            }
        if is_live:
            markup = markup.replace(
                'id="srcBadge" class="badge"',
                'id="srcBadge" class="badge live"',
            )
        markup = markup.replace(
            '<span id="srcText">VERIFYING DATA</span>',
            f'<span id="srcText">{html_escape(status["src_text"])}</span>',
        )
        markup = markup.replace(
            '<div id="srcDetail" style="margin-top:10px">Source: SEC EDGAR · public API verification pending</div>',
            f'<div id="srcDetail" style="margin-top:10px">{html_escape(status["src_detail"])}</div>',
        )
        markup = markup.replace(
            '<div id="crawlerState" class="crawler-state">Live data status pending. Public verification endpoints: /api/version, /api/funds, /api/data-quality.</div>',
            f'<div id="crawlerState" class="crawler-state">{html_escape(status["crawler"])}</div>',
        )
        if open_mode:
            markup = _strip_open_build_dashboard(markup)
        return markup

    def _strip_open_build_dashboard(markup: str) -> str:
        """Keep crawler-visible open builds free of auth, checkout, and alert upsell UI."""
        markup = re.sub(
            r'\s*<div class="nav-item" data-view="alerts"><span class="ico">!</span> Alerts</div>',
            "",
            markup,
        )
        markup = re.sub(
            r'\s*<div class="modal" id="authModal">.*?</div>\s*<div class="modal" id="upgradeModal">',
            '\n<div class="modal" id="upgradeModal">',
            markup,
            flags=re.S,
        )
        markup = re.sub(
            r'\s*<div class="modal" id="upgradeModal">.*?</div>\s*<div id="toast"',
            '\n<div id="toast"',
            markup,
            flags=re.S,
        )
        for old, new in (
            ('data-view="alerts"', 'data-view="open-disabled"'),
            ("Sign in", "Open build"),
            ("Upgrade to Pro", "API access"),
            ("Continue to checkout", "Checkout disabled"),
            ("€12", "API"),
        ):
            markup = markup.replace(old, new)
        return markup

    def _serve_html(path):
        # Serve a local HTML file with a strict, per-request nonce CSP. The page's single
        # inline <script> gets the nonce; inline event-handler attributes are NOT used, so
        # script-src needs no 'unsafe-inline'. (Inline style attributes remain, hence
        # style-src 'unsafe-inline' — a far weaker allowance than for scripts.)
        if not os.path.exists(path):
            return Response("not found", status=404)
        nonce = secrets.token_urlsafe(16)
        with open(path, "r", encoding="utf-8") as fh:
            html = fh.read()
        if os.path.abspath(path) == os.path.abspath(dash):
            html = _inject_dashboard_live_status(html)
        html = html.replace("<script>", f'<script nonce="{nonce}">')
        resp = Response(html, mimetype="text/html; charset=utf-8")
        resp.headers["Content-Security-Policy"] = (
            "default-src 'none'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            "style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        )
        return resp

    I18N_LANGUAGES = ("en", "fr")
    I18N_ROUTE_PAIRS = [
        {"id": "home", "en": "/", "fr": "/fr", "en_label": "Home", "fr_label": "Accueil"},
        {"id": "sandbox", "en": "/sandbox", "fr": "/fr/sandbox", "en_label": "Sandbox", "fr_label": "Sandbox"},
        {"id": "developers", "en": "/developers", "fr": "/fr/developers", "en_label": "Developers", "fr_label": "Développeurs"},
        {"id": "agents", "en": "/agents", "fr": "/fr/agents", "en_label": "Agent statistics", "fr_label": "Statistiques agents"},
        {"id": "alternatives", "en": "/alternatives", "fr": "/fr/alternatives", "en_label": "Alternatives", "fr_label": "Alternatives"},
        {"id": "trust_artifact", "en": "/trust-artifact", "fr": "/fr/trust-artifact", "en_label": "Trust artifact", "fr_label": "Preuve de confiance"},
        {"id": "status", "en": "/status", "fr": "/fr/status", "en_label": "Status", "fr_label": "Statut"},
        {"id": "coverage", "en": "/coverage", "fr": "/fr/coverage", "en_label": "Coverage", "fr_label": "Couverture"},
        {"id": "validation", "en": "/validation", "fr": "/fr/validation", "en_label": "Validation", "fr_label": "Validation"},
        {"id": "security", "en": "/security", "fr": "/fr/security", "en_label": "Security", "fr_label": "Sécurité"},
        {"id": "methodology", "en": "/methodology", "fr": "/fr/methodology", "en_label": "Methodology", "fr_label": "Méthodologie"},
        {"id": "methodology_app", "en": "/methodology/app", "fr": "/fr/methodology/app", "en_label": "Application method", "fr_label": "Méthode app"},
        {"id": "methodology_mcp", "en": "/methodology/mcp", "fr": "/fr/methodology/mcp", "en_label": "MCP method", "fr_label": "Méthode MCP"},
        {"id": "buyer_pack", "en": "/buyer-pack", "fr": "/fr/buyer-pack", "en_label": "Research pack", "fr_label": "Pack recherche"},
        {"id": "about", "en": "/about", "fr": "/fr/about", "en_label": "About", "fr_label": "À propos"},
        {"id": "faq", "en": "/faq", "fr": "/fr/faq", "en_label": "FAQ", "fr_label": "FAQ"},
        {"id": "legal", "en": "/legal", "fr": "/fr/legal", "en_label": "Legal", "fr_label": "Mentions légales"},
    ]
    I18N_EN_TO_FR = {item["en"]: item["fr"] for item in I18N_ROUTE_PAIRS}
    I18N_FR_TO_EN = {item["fr"]: item["en"] for item in I18N_ROUTE_PAIRS}

    I18N_COPY = {
        "public_sandbox": {"en": "Public sandbox", "fr": "Sandbox public"},
        "mcp_minimum": {"en": "MCP minimum public demo", "fr": "Démo publique MCP minimale"},
        "sandbox_only_key": {"en": "Sandbox-only key", "fr": "Clé limitée au sandbox"},
        "not_investment_advice": {"en": "Not investment advice", "fr": "Pas un conseil en investissement"},
    }

    def _i18n_payload() -> dict:
        missing_copy = sorted(
            key for key, values in I18N_COPY.items()
            if any(not values.get(lang) for lang in I18N_LANGUAGES)
        )
        return {
            "languages": list(I18N_LANGUAGES),
            "default_language": "en",
            "strategy": "paired_public_routes_shared_product_contracts",
            "contract": "Any public documentation update must update both EN and FR routes, plus this manifest and tests.",
            "routes": [dict(item) for item in I18N_ROUTE_PAIRS],
            "copy_keys": sorted(I18N_COPY),
            "copy_complete": not missing_copy,
            "missing_copy_keys": missing_copy,
        }

    def _i18n_paths(path: str | None) -> dict:
        clean = path or "/"
        if clean in I18N_FR_TO_EN:
            en_path = I18N_FR_TO_EN[clean]
            return {"en": en_path, "fr": clean}
        if clean in I18N_EN_TO_FR:
            return {"en": clean, "fr": I18N_EN_TO_FR[clean]}
        if clean.startswith("/fr/"):
            return {"en": clean[3:] or "/", "fr": clean}
        if clean == "/fr":
            return {"en": "/", "fr": "/fr"}
        return {"en": clean, "fr": I18N_EN_TO_FR.get(clean, clean)}

    def _language_switcher(path: str | None, lang: str) -> str:
        paths = _i18n_paths(path)
        current = lang if lang in I18N_LANGUAGES else "en"
        return (
            '<div class="langlinks" aria-label="Language switcher">'
            f'<a class="{("active" if current == "en" else "")}" href="{html_escape(paths["en"], quote=True)}" hreflang="en">EN</a>'
            f'<a class="{("active" if current == "fr" else "")}" href="{html_escape(paths["fr"], quote=True)}" hreflang="fr">FR</a>'
            '</div>'
        )

    def _alternate_link_tags(path: str | None) -> str:
        paths = _i18n_paths(path)
        return (
            f'<link rel="alternate" hreflang="en" href="{html_escape(paths["en"], quote=True)}">'
            f'<link rel="alternate" hreflang="fr" href="{html_escape(paths["fr"], quote=True)}">'
            f'<link rel="alternate" hreflang="x-default" href="{html_escape(paths["en"], quote=True)}">'
        )

    def _html_response(title: str, body: str, script: str = "", *, lang: str = "en", canonical_path: str | None = None) -> Response:
        nonce = secrets.token_urlsafe(16)
        page_path = canonical_path or request.path
        lang = lang if lang in I18N_LANGUAGES else "en"
        language_switcher = _language_switcher(page_path, lang)
        alternates = _alternate_link_tags(page_path)
        def local_path(path: str) -> str:
            if lang == "fr":
                return I18N_EN_TO_FR.get(path, path)
            if path.startswith("/fr/") or path == "/fr":
                return I18N_FR_TO_EN.get(path, path[3:] or "/")
            return path

        def nav_label(en: str, fr: str) -> str:
            return fr if lang == "fr" else en

        nav = (
            f'<nav class="topnav"><a class="brand" href="{html_escape(local_path("/"), quote=True)}"><svg width="34" height="34" viewBox="0 0 64 64" fill="none" aria-hidden="true">'
            '<path d="M7 15 C 22 15, 22 32, 37 32" stroke="#19c187" stroke-width="7.5" stroke-linecap="round"/>'
            '<path d="M7 49 C 22 49, 22 32, 37 32" stroke="#e0a534" stroke-width="7.5" stroke-linecap="round"/>'
            '<path d="M34 32 L 57 32" stroke="#19c187" stroke-width="8.5" stroke-linecap="round"/>'
            '<circle cx="35" cy="32" r="6.4" fill="#0c1611"/><circle cx="35" cy="32" r="2.7" fill="#fff"/></svg>'
            '<span class="wm">13<span>FL</span><b>OW</b></span></a>'
            '<div class="navlinks"><a class="primary" href="/app">Cockpit</a>'
            f'<a href="/signals">{html_escape(nav_label("Signals", "Signaux"))}</a>'
            f'<a href="/funds">{html_escape(nav_label("Funds", "Fonds"))}</a>'
            f'<a href="/stocks">{html_escape(nav_label("Stocks", "Titres"))}</a>'
            f'<a href="{html_escape(local_path("/agents"), quote=True)}">Agents</a>'
            f'<a href="{html_escape(local_path("/developers"), quote=True)}">API</a></div>{language_switcher}</nav>'
        )
        def _foot_icon(path: str) -> str:
            return (
                '<svg class="foot-ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
                f"{path}</svg>"
            )

        def _foot_link(href: str, label: str, icon: str) -> str:
            return f'<a class="foot-link" href="{html_escape(local_path(href), quote=True)}">{icon}<span>{html_escape(label)}</span></a>'

        icon_brand = _foot_icon('<path d="M4 7c0-1.7 3.6-3 8-3s8 1.3 8 3-3.6 3-8 3-8-1.3-8-3z"/><path d="M4 7v5c0 1.7 3.6 3 8 3s8-1.3 8-3V7"/><path d="M4 12v5c0 1.7 3.6 3 8 3s8-1.3 8-3v-5"/>')
        icon_app = _foot_icon('<rect x="4" y="4" width="7" height="7" rx="1.4"/><rect x="13" y="4" width="7" height="7" rx="1.4"/><rect x="4" y="13" width="7" height="7" rx="1.4"/><rect x="13" y="13" width="7" height="7" rx="1.4"/>')
        icon_signal = _foot_icon('<path d="M4 19h16"/><path d="M7 15l3-4 3 2 4-6"/><path d="M15.5 7H18v2.5"/>')
        icon_fund = _foot_icon('<path d="M4 19h16"/><path d="M7 16V9"/><path d="M12 16V5"/><path d="M17 16v-4"/>')
        icon_stock = _foot_icon('<path d="M5 4h14v16H5z"/><path d="M8 9h8M8 13h5M8 17h8"/>')
        icon_api = _foot_icon('<rect x="4" y="5" width="16" height="14" rx="2"/><path d="M8 10l3 2-3 2"/><path d="M13 15h3"/>')
        icon_pro = _foot_icon('<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/><path d="M12 12v9M20 7.5L12 12 4 7.5"/>')
        icon_status = _foot_icon('<circle cx="12" cy="12" r="9"/><path d="M8 12l2.4 2.4L16.5 8"/>')
        icon_coverage = _foot_icon('<path d="M4 5h16v14H4z"/><path d="M8 9h8M8 13h6M8 17h4"/>')
        icon_security = _foot_icon('<path d="M12 3l7 3v5c0 4.2-2.8 8-7 10-4.2-2-7-5.8-7-10V6z"/><path d="M9.5 12l1.7 1.7 3.7-4"/>')
        icon_method = _foot_icon('<path d="M9 3h6"/><path d="M10 3v6l-5.2 9.1A1 1 0 0 0 5.7 20h12.6a1 1 0 0 0 .9-1.9L14 9V3"/>')
        icon_company = _foot_icon('<circle cx="12" cy="12" r="9"/><line x1="12" y1="11" x2="12" y2="16"/><circle cx="12" cy="8" r="0.7" fill="currentColor" stroke="none"/>')
        icon_doc = _foot_icon('<path d="M5 4h10l4 4v12H5z"/><path d="M15 4v4h4"/><path d="M8 12h8M8 16h6"/>')
        icon_legal = _foot_icon('<path d="M12 3v18"/><path d="M5 7h14"/><path d="M7 7l-3 6h6z"/><path d="M17 7l-3 6h6z"/><path d="M8 21h8"/>')
        if lang == "fr":
            footer_intro = "Surfaces de recherche 13F et Form 4 issues de SEC EDGAR pour builders agents, research ops et workflows sourcés."
            product_title = "Produit"
            trust_title = "Confiance"
            project_title = "Projet"
            footer_fine_left = "Recherche sur filings publics. Pas un conseil en investissement."
            footer_fine_right = 'Construit par <a href="https://l0g.fr/" rel="noopener">l0g</a> · Source : SEC EDGAR · état LIVE exposé sur /api/live-status'
            footer_labels = {
                "signals": "Signaux",
                "funds": "Fonds",
                "stocks": "Titres",
                "api_docs": "Docs API",
                "agents": "Statistiques agents",
                "status": "Statut",
                "coverage": "Couverture",
                "security": "Sécurité",
                "methodology": "Méthodologie",
                "app_method": "Méthode app",
                "mcp_method": "Méthode MCP",
                "alternatives": "Alternatives",
                "trust_artifact": "Preuve de confiance",
                "about": "À propos",
                "legal": "Mentions légales",
            }
        else:
            footer_intro = "SEC EDGAR-derived 13F and Form 4 research surfaces for agent builders, research ops and source-linked filing workflows."
            product_title = "Product"
            trust_title = "Trust"
            project_title = "Project"
            footer_fine_left = "Public filings research. Not investment advice."
            footer_fine_right = 'Built by <a href="https://l0g.fr/" rel="noopener">l0g</a> · Source: SEC EDGAR · LIVE state exposed at /api/live-status'
            footer_labels = {
                "signals": "Signals",
                "funds": "Funds",
                "stocks": "Stocks",
                "api_docs": "API docs",
                "agents": "Agent statistics",
                "status": "Status",
                "coverage": "Coverage",
                "security": "Security",
                "methodology": "Methodology",
                "app_method": "Application method",
                "mcp_method": "MCP method",
                "alternatives": "Alternatives",
                "trust_artifact": "Trust artifact",
                "about": "About",
                "legal": "Legal",
            }

        footer = (
            '<footer class="site-footer"><div class="foot-grid">'
            f'<div><h4>{icon_brand}<span>13FLOW</span></h4><p>{html_escape(footer_intro)}</p></div>'
            f'<div><h4>{icon_app}<span>{html_escape(product_title)}</span></h4>{_foot_link("/app", "Cockpit", icon_app)}'
            f'{_foot_link("/signals", footer_labels["signals"], icon_signal)}{_foot_link("/funds", footer_labels["funds"], icon_fund)}'
            f'{_foot_link("/stocks", footer_labels["stocks"], icon_stock)}{_foot_link("/sandbox", "Sandbox", icon_api)}'
            f'{_foot_link("/agents", footer_labels["agents"], icon_signal)}'
            f'{_foot_link("/developers", footer_labels["api_docs"], icon_api)}</div>'
            f'<div><h4>{icon_security}<span>{html_escape(trust_title)}</span></h4>{_foot_link("/status", footer_labels["status"], icon_status)}'
            f'{_foot_link("/coverage", footer_labels["coverage"], icon_coverage)}{_foot_link("/validation", "Validation", icon_signal)}'
            f'{_foot_link("/security", footer_labels["security"], icon_security)}{_foot_link("/methodology", footer_labels["methodology"], icon_method)}'
            f'{_foot_link("/methodology/app", footer_labels["app_method"], icon_doc)}'
            f'{_foot_link("/methodology/mcp", footer_labels["mcp_method"], icon_api)}</div>'
            f'<div><h4>{icon_company}<span>{html_escape(project_title)}</span></h4>{_foot_link("/alternatives", footer_labels["alternatives"], icon_doc)}'
            f'{_foot_link("/trust-artifact", footer_labels["trust_artifact"], icon_doc)}{_foot_link("/about", footer_labels["about"], icon_company)}'
            f'{_foot_link("/faq", "FAQ", icon_status)}{_foot_link("/legal", footer_labels["legal"], icon_legal)}</div>'
            f'</div><div class="fine"><span>{html_escape(footer_fine_left)}</span>'
            f'<span>{footer_fine_right}</span></div></footer>'
        )
        script_tag = (
            f'<script nonce="{nonce}">{script}</script>'
            if script
            else f'<script nonce="{nonce}"></script>'
        )
        html = f"""<!doctype html>
<html lang="{html_escape(lang)}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html_escape(title)} · 13FLOW</title>{alternates}<link href="/assets/fonts/13flow-fonts.css" rel="stylesheet">
<style>
:root{{--bg:#0c1611;--panel:#13241c;--panel-2:#16291f;--panel-3:#101f18;--line:#1f3329;--line-soft:#182a20;--text:#eaf5ef;--muted:#a9c4b7;--faint:#6f897d;--accent:#19c187;--amber:#e0a534;--danger:#ef6a52;--sans:'Hanken Grotesk',system-ui,sans-serif;--display:'Bricolage Grotesque',system-ui,sans-serif;--mono:'Geist Mono',ui-monospace,monospace}}
*{{box-sizing:border-box}}body{{margin:0;background:var(--bg);color:var(--text);font-family:var(--sans);line-height:1.55;letter-spacing:0;background-image:linear-gradient(180deg,rgba(255,255,255,.025),transparent 420px)}}a{{color:var(--accent);text-decoration:none}}
.wrap{{max-width:1180px;margin:0 auto;padding:22px 24px 0}}.topnav{{position:sticky;top:0;z-index:10;display:flex;gap:18px;align-items:center;margin:0 -24px 34px;padding:14px 24px;border-bottom:1px solid var(--line);background:rgba(12,22,17,.92);backdrop-filter:blur(14px)}}.navlinks{{display:flex;gap:5px;align-items:center;flex-wrap:wrap;margin-left:auto}}.navlinks a{{color:var(--muted);font-weight:650;font-size:13px;padding:7px 10px;border-radius:8px}}.navlinks a:hover{{color:var(--text);background:var(--panel-2)}}.navlinks a.primary{{color:#06140f;background:var(--accent)}}.langlinks{{display:flex;gap:4px;align-items:center;border:1px solid var(--line);border-radius:999px;padding:3px;background:rgba(255,255,255,.025)}}.langlinks a{{font-family:var(--mono);font-size:10px;color:var(--muted);border-radius:999px;padding:5px 7px;line-height:1}}.langlinks a.active{{background:var(--text);color:#07130e;font-weight:800}}.brand{{font-family:var(--display);font-size:24px;font-weight:800;color:var(--text);margin-right:auto;letter-spacing:0}}.brand span{{color:var(--accent)}}.brand b{{color:var(--amber)}}h1{{font-family:var(--display);font-size:44px;line-height:1.02;margin:0 0 10px;letter-spacing:0}}h2,h3{{font-family:var(--display);letter-spacing:0}}.lede{{color:var(--muted);max-width:780px;margin:0 0 24px;font-size:16px}}.hero{{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(300px,.65fr);gap:18px;align-items:stretch;margin-bottom:18px}}.hero .panel{{min-height:100%}}.kicker{{font-family:var(--mono);font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--accent);margin-bottom:12px}}.actions{{display:flex;gap:8px;flex-wrap:wrap;margin-top:20px}}.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}}.card,.panel{{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:18px}}.card{{display:block;color:var(--text)}}.card:hover{{border-color:var(--accent);background:var(--panel-2)}}.card h2,.card h3{{margin:0 0 6px}}.card p,.panel p,.panel li{{color:var(--muted)}}.card a,.panel a,code{{overflow-wrap:anywhere}}.panel,.meta{{overflow-wrap:anywhere;word-break:break-word}}.meta,.num{{font-family:var(--mono)}}.meta{{font-size:12px;color:var(--faint)}}.num{{font-size:13px}}pre{{white-space:pre-wrap;background:var(--panel-2);border:1px solid var(--line);border-radius:8px;padding:14px;overflow:auto}}code{{font-family:var(--mono)}}table{{width:100%;border-collapse:collapse;background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden}}th,td{{padding:11px 13px;border-bottom:1px solid var(--line);text-align:right;vertical-align:top}}th:first-child,td:first-child{{text-align:left}}th{{font-family:var(--mono);font-size:11px;color:var(--faint);text-transform:uppercase;letter-spacing:.08em}}td{{font-size:14px}}.pill{{display:inline-block;max-width:100%;border:1px solid var(--line);border-radius:8px;padding:5px 9px;font-family:var(--mono);font-size:11px;color:var(--muted);margin:2px 5px 2px 0;overflow-wrap:anywhere;word-break:break-word;white-space:normal}}a.pill,.pill.cta{{color:#06140f;background:var(--accent);border-color:var(--accent);font-weight:700}}.sec{{font-family:var(--mono);font-size:11px}}.status-strip{{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:18px}}.status-strip div{{border:1px solid var(--line);border-radius:8px;background:var(--panel-2);padding:12px}}.home-hero{{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(360px,.95fr);gap:26px;align-items:center;margin:8px 0 20px;min-height:520px}}.home-copy{{padding:20px 0 28px}}.home-eyebrow{{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:18px}}.home-eyebrow span{{font-family:var(--mono);font-size:11px;color:var(--muted);border:1px solid var(--line);background:var(--panel-2);border-radius:8px;padding:6px 9px}}.home-copy h1,.home-title{{font-family:var(--display);font-size:72px;line-height:.92;margin:0 0 18px;letter-spacing:0;max-width:760px;overflow-wrap:anywhere}}.home-title .mark{{color:var(--accent)}}.home-lede{{font-size:20px;line-height:1.48;color:var(--muted);max-width:660px;margin:0}}.home-proof{{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:26px;max-width:720px}}.proof-item{{border-top:1px solid var(--line);padding-top:11px}}.proof-item b{{display:block;font-family:var(--mono);font-size:22px;line-height:1.1;color:var(--text)}}.proof-item span{{display:block;font-size:12px;color:var(--faint);margin-top:4px}}.home-actions{{display:flex;flex-wrap:wrap;gap:10px;margin-top:28px}}.home-actions .button{{display:inline-flex;align-items:center;justify-content:center;min-height:40px;border-radius:8px;padding:10px 14px;font-weight:800;color:#06140f;background:var(--accent);border:1px solid var(--accent)}}.home-actions .button.secondary{{background:transparent;color:var(--text);border-color:var(--line)}}.home-actions .button.secondary:hover{{border-color:var(--accent);color:var(--accent)}}.cockpit-shot{{border:1px solid var(--line);border-radius:8px;background:linear-gradient(180deg,var(--panel),var(--panel-3));box-shadow:0 28px 70px -34px rgba(0,0,0,.85);overflow:hidden}}.shot-top{{display:flex;justify-content:space-between;gap:12px;align-items:center;border-bottom:1px solid var(--line);padding:14px 16px}}.shot-title{{font-family:var(--display);font-weight:800;font-size:17px}}.shot-live{{font-family:var(--mono);font-size:10px;color:var(--accent);border:1px solid rgba(25,193,135,.32);border-radius:8px;padding:5px 8px;background:rgba(25,193,135,.08)}}.shot-grid{{display:grid;grid-template-columns:1.1fr .9fr;gap:1px;background:var(--line)}}.quadrant{{background:var(--panel);padding:18px;min-height:284px;position:relative}}.axis{{position:absolute;font-family:var(--mono);font-size:10px;color:var(--faint)}}.axis.x{{bottom:12px;left:18px;right:18px;display:flex;justify-content:space-between}}.axis.y{{top:18px;right:16px}}.bubble{{position:absolute;width:54px;height:54px;border-radius:50%;display:grid;place-items:center;font-family:var(--mono);font-size:11px;font-weight:800;color:#06140f;background:var(--accent);box-shadow:0 0 0 8px rgba(25,193,135,.08)}}.bubble.b2{{width:42px;height:42px;left:54%;top:24%;background:var(--amber)}}.bubble.b1{{left:66%;top:44%}}.bubble.b3{{width:36px;height:36px;left:31%;top:54%;background:#7fb89d;color:#081310}}.watchlist{{background:var(--panel);padding:16px}}.watch-row{{display:grid;grid-template-columns:52px 1fr auto;gap:10px;align-items:center;border-bottom:1px solid var(--line-soft);padding:10px 0}}.watch-row:last-child{{border-bottom:0}}.watch-row b{{font-family:var(--mono);font-size:12px;color:var(--accent)}}.watch-row span{{font-size:12px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}.watch-row i{{font-family:var(--mono);font-style:normal;font-size:11px;color:var(--faint)}}.trust-band{{display:grid;grid-template-columns:1.1fr repeat(3,.8fr);gap:10px;margin:18px 0 26px}}.trust-band div{{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px}}.trust-band b{{display:block;font-family:var(--mono);font-size:13px;color:var(--text)}}.trust-band span{{display:block;color:var(--muted);font-size:12px;margin-top:5px}}.section-head{{display:flex;justify-content:space-between;gap:18px;align-items:end;margin:34px 0 14px}}.section-head h2{{font-size:28px;line-height:1.05;margin:0}}.section-head p{{margin:0;color:var(--muted);max-width:520px}}.journey{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}}.journey .step{{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:18px;display:block;color:var(--text)}}.journey .step:hover{{border-color:var(--accent);background:var(--panel-2)}}.step .n{{font-family:var(--mono);font-size:11px;color:var(--accent);margin-bottom:10px}}.step h3{{font-size:19px;margin:0 0 8px}}.step p{{margin:0;color:var(--muted)}}.boundary{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}}.boundary .panel h3{{margin-top:0}}.boundary ul{{padding-left:18px;margin:0}}.doc-hero{{display:grid;grid-template-columns:minmax(0,1.1fr) minmax(300px,.9fr);gap:18px;align-items:stretch;margin:8px 0 18px}}.doc-hero>*,.doc-copy,.doc-panel,.doc-section,.doc-card,.runstep{{min-width:0}}.doc-copy{{padding:18px 0}}.doc-copy h1{{font-size:58px;line-height:.96;margin-bottom:14px;overflow-wrap:anywhere}}.doc-lede{{font-size:19px;line-height:1.5;color:var(--muted);max-width:720px;margin:0}}.doc-panel{{border:1px solid var(--line);border-radius:8px;background:linear-gradient(180deg,var(--panel),var(--panel-3));padding:18px;box-shadow:0 24px 58px -36px rgba(0,0,0,.75);overflow-wrap:anywhere}}.doc-panel h3{{margin:0 0 12px;font-size:18px}}.doc-metrics{{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:18px 0 24px}}.doc-metric{{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px;min-width:0}}.doc-metric b{{display:block;font-family:var(--mono);font-size:21px;color:var(--text);line-height:1.1;overflow-wrap:anywhere}}.doc-metric span{{display:block;color:var(--faint);font-size:12px;margin-top:6px}}.doc-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:16px}}.doc-card{{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:18px;display:block;color:var(--text)}}.doc-card:hover{{border-color:var(--accent);background:var(--panel-2)}}.doc-card h3{{margin:0 0 8px;font-size:19px}}.doc-card p{{margin:0;color:var(--muted)}}.doc-section{{margin-top:18px;border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:20px;overflow-wrap:anywhere}}.doc-section h2{{font-size:24px;margin:0 0 10px}}.doc-section p{{color:var(--muted)}}.doc-section ul{{margin:10px 0 0;padding-left:19px}}.doc-section li{{margin:7px 0}}.runbook{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px}}.runstep{{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:14px}}.runstep b{{display:block;font-family:var(--mono);font-size:11px;color:var(--accent);margin-bottom:8px}}.runstep span{{display:block;color:var(--muted);font-size:13px}}.callout{{border-left:3px solid var(--accent);background:var(--panel-2);border-radius:8px;padding:14px 16px;color:var(--muted)}}.callout strong{{color:var(--text)}}.split{{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px}}.mini-list{{display:grid;gap:8px;margin-top:12px}}.mini-list div{{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:11px 12px;color:var(--muted)}}.mini-list b{{color:var(--text)}}.site-footer{{margin-top:46px;border-top:1px solid var(--line);padding:28px 0 34px;color:var(--muted)}}.foot-grid{{display:grid;grid-template-columns:1.4fr repeat(3,1fr);gap:26px}}.site-footer h4{{font-family:var(--mono);font-size:10px;letter-spacing:.14em;text-transform:uppercase;color:var(--faint);margin:0 0 10px}}.site-footer p{{margin:0;color:var(--muted);font-size:13px;line-height:1.55;max-width:38ch}}.site-footer a{{display:block;color:var(--text);font-weight:600;font-size:13px;margin:7px 0}}.site-footer a:hover{{color:var(--accent)}}.fine{{border-top:1px solid var(--line-soft);margin-top:24px;padding-top:16px;display:flex;justify-content:space-between;gap:14px;flex-wrap:wrap;font-family:var(--mono);font-size:11px;color:var(--faint)}}@media(max-width:980px){{.home-hero,.doc-hero{{grid-template-columns:minmax(0,1fr);min-height:0}}.trust-band,.doc-metrics{{grid-template-columns:1fr 1fr}}.journey,.doc-grid{{grid-template-columns:1fr}}.boundary,.split{{grid-template-columns:1fr}}.runbook{{grid-template-columns:1fr 1fr}}}}@media(max-width:860px){{.hero{{grid-template-columns:1fr}}.status-strip{{grid-template-columns:1fr}}.home-proof{{grid-template-columns:1fr 1fr}}.shot-grid{{grid-template-columns:1fr}}.quadrant{{min-height:240px}}}}@media(max-width:760px){{.wrap{{padding:0 16px}}.topnav{{position:relative;display:block;margin:0 -16px 22px;padding:12px 16px}}.brand{{display:block;margin:0 0 10px}}.navlinks{{margin-left:0;display:flex;flex-wrap:nowrap;overflow-x:auto;gap:6px;padding-bottom:4px}}.langlinks{{display:inline-flex;margin-top:8px}}.navlinks a{{white-space:nowrap;flex:0 0 auto}}.foot-grid{{grid-template-columns:1fr}}h1{{font-size:34px}}.home-copy{{padding:4px 0 20px}}.home-copy h1,.home-title,.doc-copy h1{{font-size:48px}}.home-lede,.doc-lede{{font-size:17px;line-height:1.42}}.home-proof{{grid-template-columns:1fr 1fr;margin-top:20px}}.trust-band,.doc-metrics{{grid-template-columns:1fr}}.home-actions{{margin-top:20px}}.home-actions .button{{flex:1 1 155px}}.cockpit-shot{{margin-top:4px}}.runbook{{grid-template-columns:1fr}}table{{display:block;overflow-x:auto}}}}
.topnav{{box-shadow:0 16px 44px -34px rgba(0,0,0,.9)}}.brand{{font-size:26px}}.home-hero{{grid-template-columns:minmax(0,1fr) minmax(390px,.92fr);gap:30px;align-items:stretch;min-height:560px;margin-top:4px}}.home-copy{{display:flex;flex-direction:column;justify-content:center;border:1px solid var(--line);border-radius:8px;background:linear-gradient(180deg,rgba(255,255,255,.035),rgba(255,255,255,.008));padding:34px}}.home-copy h1{{font-size:78px;line-height:.9}}.home-lede{{max-width:710px;color:#c3d4cc}}.proof-item b{{font-size:20px;white-space:nowrap}}.home-actions .button{{box-shadow:0 14px 34px -24px rgba(25,193,135,.75)}}.home-actions .button.secondary{{box-shadow:none;background:rgba(255,255,255,.025)}}.cockpit-shot{{height:100%;display:flex;flex-direction:column}}.shot-grid{{flex:1}}.quadrant{{min-height:330px}}.watch-row{{grid-template-columns:74px minmax(0,1fr) auto;align-items:start}}.watch-row span{{white-space:normal;overflow:visible;text-overflow:clip;line-height:1.25}}.trust-band div:first-child{{background:linear-gradient(180deg,rgba(25,193,135,.11),var(--panel));border-color:rgba(25,193,135,.28)}}.purchase-hero{{display:grid;grid-template-columns:minmax(0,1fr) minmax(360px,.76fr);gap:18px;margin:4px 0 18px;align-items:stretch}}.purchase-copy{{border:1px solid var(--line);border-radius:8px;background:linear-gradient(180deg,rgba(255,255,255,.04),rgba(255,255,255,.01));padding:30px;min-width:0}}.purchase-copy h1{{font-size:62px;line-height:.96;max-width:720px}}.purchase-copy .lede{{font-size:18px;max-width:760px;color:#c3d4cc}}.purchase-actions{{display:flex;gap:10px;flex-wrap:wrap;margin-top:22px}}.purchase-actions a{{display:inline-flex;min-height:40px;align-items:center;justify-content:center;border-radius:8px;padding:10px 14px;font-weight:800;border:1px solid var(--line);color:var(--text)}}.purchase-actions a:first-child{{background:var(--accent);border-color:var(--accent);color:#06140f}}.purchase-panel{{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:20px;display:grid;gap:12px;align-content:start}}.purchase-panel h3{{margin:0;font-size:20px}}.proof-line{{display:grid;grid-template-columns:108px 1fr;gap:12px;align-items:start;border-top:1px solid var(--line-soft);padding-top:12px}}.proof-line:first-of-type{{border-top:0;padding-top:0}}.proof-line b{{font-family:var(--mono);font-size:12px;color:var(--accent)}}.proof-line span{{color:var(--muted);font-size:13px}}.buyer-strip{{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:18px 0}}.buyer-strip div{{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px}}.buyer-strip b{{display:block;font-family:var(--mono);font-size:12px;color:var(--text)}}.buyer-strip span{{display:block;color:var(--muted);font-size:12px;margin-top:5px}}.decision-grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-top:14px}}.decision-grid .card{{min-height:100%}}.section-band{{border:1px solid var(--line);border-radius:8px;background:rgba(255,255,255,.02);padding:20px;margin-top:18px}}.section-band h2{{margin-top:0}}@media(max-width:980px){{.home-hero,.purchase-hero{{grid-template-columns:1fr;min-height:0}}.buyer-strip,.decision-grid{{grid-template-columns:1fr 1fr}}.home-copy{{padding:24px}}}}@media(max-width:760px){{.home-copy h1,.purchase-copy h1{{font-size:46px}}.home-copy,.purchase-copy{{padding:20px}}.buyer-strip,.decision-grid{{grid-template-columns:1fr}}}}
.wrap{{max-width:1120px}}body{{background-image:radial-gradient(50rem 34rem at 82% -6%,rgba(25,193,135,.11),transparent 60%),radial-gradient(46rem 32rem at 4% 4%,rgba(224,165,52,.075),transparent 58%),linear-gradient(180deg,rgba(255,255,255,.025),transparent 420px);background-attachment:fixed}}.topnav{{top:12px;margin:0 0 42px;padding:12px 14px;border:1px solid rgba(45,70,58,.74);border-radius:999px;background:linear-gradient(180deg,rgba(18,36,27,.96),rgba(10,22,16,.91));box-shadow:0 16px 46px -30px rgba(0,0,0,.92),inset 0 1px 0 rgba(255,255,255,.045);backdrop-filter:blur(18px) saturate(1.08);isolation:isolate}}.brand{{display:flex;align-items:center;gap:11px;letter-spacing:0;font-size:25px}}.brand .wm{{display:inline;font-family:var(--display);font-weight:800;letter-spacing:0}}.brand svg{{filter:drop-shadow(0 2px 9px rgba(25,193,135,.28));flex:0 0 auto}}.navlinks a{{border-radius:999px;padding:8px 14px;font-size:13.5px}}.navlinks a.primary{{border-radius:999px}}.home-hero{{grid-template-columns:minmax(0,1fr) minmax(430px,.9fr);gap:36px;min-height:520px;align-items:center}}.home-copy{{border:0;background:transparent;padding:18px 0;display:block}}.home-copy h1{{font-size:82px;line-height:.88;letter-spacing:0;margin-bottom:20px}}.home-lede{{font-size:21px;line-height:1.5;max-width:670px;color:#c8d8d0}}.home-eyebrow span{{border-radius:999px;background:rgba(19,36,28,.82);border-color:var(--line)}}.home-proof{{max-width:640px;margin-top:30px}}.proof-item{{border-top-color:#274033}}.home-actions .button{{border-radius:999px;min-height:48px;padding:12px 20px;font-size:15px}}.home-actions .button.secondary{{border-radius:999px}}.cockpit-shot{{border-radius:18px;box-shadow:0 1px 2px rgba(0,0,0,.35),0 22px 54px -28px rgba(0,0,0,.85)}}.shot-top{{padding:18px 20px}}.shot-title{{font-size:20px}}.shot-grid{{grid-template-columns:1fr 1fr}}.quadrant{{min-height:314px}}.watch-row{{grid-template-columns:70px minmax(0,1fr)}}.watch-row i{{display:none}}.trust-band{{margin-top:30px}}.trust-band div,.buyer-strip div,.journey .step,.purchase-panel,.purchase-copy,.section-band,.card,.panel,.doc-section,.doc-panel,.doc-card{{border-radius:16px}}.buyer-strip div,.journey .step,.trust-band div{{position:relative;overflow:hidden}}.buyer-strip div:before,.journey .step:before{{content:"";position:absolute;inset:0 0 auto;height:3px;background:linear-gradient(90deg,var(--accent),transparent)}}.buyer-strip div:nth-child(2):before,.journey .step:nth-child(2):before{{background:linear-gradient(90deg,var(--amber),transparent)}}.buyer-strip div:nth-child(3):before,.journey .step:nth-child(3):before{{background:linear-gradient(90deg,var(--accent),var(--amber))}}.section-head{{margin-top:42px}}.section-head h2{{font-size:34px;line-height:1}}.purchase-copy{{background:transparent;border:0;padding:18px 0}}.purchase-copy h1{{font-size:68px;line-height:.95}}.purchase-panel{{padding:24px}}.purchase-actions a{{border-radius:999px;min-height:46px;padding:11px 18px}}@media(max-width:980px){{.home-hero{{grid-template-columns:1fr;min-height:0}}.topnav{{margin-bottom:24px}}}}@media(max-width:760px){{.home-copy h1,.purchase-copy h1{{font-size:52px}}.home-lede{{font-size:18px}}.topnav{{background:linear-gradient(180deg,rgba(18,36,27,.97),rgba(10,22,16,.93));border-radius:22px;border:1px solid rgba(45,70,58,.7)}}.brand{{font-size:23px}}.brand svg{{width:30px;height:30px}}.navlinks{{flex-wrap:wrap;overflow-x:visible}}.navlinks a{{white-space:normal}}.watch-row{{grid-template-columns:1fr;gap:4px}}}}
.home-copy h1{{display:inline-block;font-size:70px;background:linear-gradient(90deg,var(--text) 0%,var(--accent) 54%,var(--amber) 100%);-webkit-background-clip:text;background-clip:text;color:transparent}}@media(max-width:760px){{.home-copy h1{{font-size:44px}}}}
.doc-hero{{gap:32px;margin:12px 0 24px;align-items:center}}.doc-copy h1,.topnav+h1{{display:inline-block;font-size:58px;line-height:.98;margin-bottom:14px;background:linear-gradient(90deg,var(--text) 0%,var(--accent) 58%,var(--amber) 100%);-webkit-background-clip:text;background-clip:text;color:transparent}}.topnav+h1{{font-size:54px;margin-top:8px}}.topnav+h1+.lede{{font-size:18px;color:#c8d8d0;max-width:760px}}.doc-lede{{color:#c8d8d0}}.doc-panel,.doc-section,.panel,.card,.doc-card,.doc-metric,pre,table{{box-shadow:0 1px 2px rgba(0,0,0,.30),0 18px 42px -32px rgba(0,0,0,.86)}}.doc-panel,.doc-section,.panel,.card,.doc-card,.doc-metric{{position:relative;overflow:hidden;background:linear-gradient(180deg,rgba(255,255,255,.035),rgba(255,255,255,.006)),var(--panel)}}.doc-panel:before,.doc-section:before,.panel:before,.card:before,.doc-card:before,.doc-metric:before{{content:"";position:absolute;inset:0 0 auto;height:3px;background:linear-gradient(90deg,var(--accent),rgba(224,165,52,.42),transparent)}}.doc-panel h3,.doc-section h2,.panel h2,.panel h3,.card h2,.card h3,.doc-card h3{{position:relative}}.doc-metrics{{gap:12px;margin:22px 0 28px}}.doc-metric{{padding:16px}}.doc-metric b{{font-size:22px;color:var(--text)}}.doc-metric span{{color:var(--muted)}}.doc-section,.panel{{padding:22px}}.doc-grid,.grid{{gap:14px}}table{{border-color:#274033;background:rgba(19,36,28,.82)}}th{{background:rgba(22,41,31,.96);color:var(--muted)}}td{{background:rgba(19,36,28,.45)}}tr:hover td{{background:rgba(25,193,135,.06)}}.pill{{border-radius:999px}}a.pill,.pill.cta{{box-shadow:0 12px 32px -24px rgba(25,193,135,.8)}}.runstep,.mini-list div{{border-radius:14px}}@media(max-width:760px){{.doc-copy h1,.topnav+h1{{font-size:40px}}.doc-section,.panel{{padding:18px}}}}
.request-panel,.workspace-panel,.admin-panel,.workspace-kpi,.admin-kpi{{position:relative;overflow:hidden;border-radius:16px;background:linear-gradient(180deg,rgba(255,255,255,.035),rgba(255,255,255,.006)),var(--panel);box-shadow:0 1px 2px rgba(0,0,0,.30),0 18px 42px -32px rgba(0,0,0,.86)}}.request-panel:before,.workspace-panel:before,.admin-panel:before,.workspace-kpi:before,.admin-kpi:before{{content:"";position:absolute;inset:0 0 auto;height:3px;background:linear-gradient(90deg,var(--accent),rgba(224,165,52,.42),transparent)}}.request-button,.workspace-button,.admin-button{{border-radius:999px}}.request-form input,.request-form select,.request-form textarea,.workspace-bar input,.workspace-form input,.workspace-form select,.workspace-form textarea,.admin-bar input,.admin-form input,.admin-form select,.admin-form textarea{{border-radius:12px}}
.action-row{{display:flex;flex-wrap:wrap;gap:10px 12px;max-width:none;margin:30px 0 34px}}.action-row .pill{{margin:0}}
.site-footer h4{{display:flex;align-items:center;gap:8px;color:#c8d8d0}}.site-footer h4 .foot-ico{{color:var(--accent);opacity:.92}}.site-footer a.foot-link{{display:flex;align-items:center;gap:8px;margin:8px 0;color:var(--muted)}}.site-footer a.foot-link:hover{{color:var(--text)}}.site-footer a.foot-link:hover .foot-ico{{color:var(--accent);transform:translateX(1px)}}.foot-ico{{width:16px;height:16px;flex:0 0 16px;color:var(--faint);transition:color .16s ease,transform .16s ease}}.site-footer p{{padding-left:24px}}@media(max-width:760px){{.site-footer p{{padding-left:0}}}}
.fine a{{display:inline;margin:0;font-size:inherit;color:var(--muted)}}
</style></head><body><div class="wrap">{nav}{body}{footer}</div>{script_tag}</body></html>"""
        resp = Response(html, mimetype="text/html; charset=utf-8")
        resp.headers["Content-Security-Policy"] = (
            "default-src 'none'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            "style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        )
        return resp

    @app.get("/api/i18n")
    def i18n_manifest():
        return jsonify(_i18n_payload())

    def _fmt_usd_html(x) -> str:
        try:
            v = float(x or 0)
        except (TypeError, ValueError):
            return "-"
        av = abs(v)
        if av >= 1e9:
            return f"${v / 1e9:,.1f}B"
        if av >= 1e6:
            return f"${v / 1e6:,.1f}M"
        if av >= 1e3:
            return f"${v / 1e3:,.0f}K"
        return f"${v:,.0f}"

    def _page_signals(ticker: str | None = None) -> list[dict]:
        path = os.path.join(_cache_dir, "confluence-90.json")
        try:
            with open(path, "r", encoding="utf-8") as fh:
                signals = json.load(fh).get("signals") or []
            # The list renders only the original score, issuer and rationale.
            if ticker is None:
                return signals
            for signal in signals:
                if str(signal.get("ticker") or "").upper() == ticker:
                    return _enrich_confluence_cache_payload(db_path, {"signals": [signal]})["signals"]
        except (OSError, ValueError):
            return []
        return []

    @app.get("/funds")
    def static_funds():
        s = store()
        try:
            active = _public_active_ciks(s)
            rows = _fund_rows(s, active)
            timelines = s.fund_value_timelines(active)
            cards = []
            for r in rows:
                series = timelines[r["cik"]]
                latest = series[-1] if series else {}
                cards.append(
                    f'<a class="card" href="/funds/{html_escape(r["cik"])}">'
                    f'<h2>{html_escape(r["label"])}</h2>'
                    f'<div class="meta">{html_escape(r["manager"] or "")}</div>'
                    f'<p class="num">{html_escape(str(latest.get("report_date") or "-"))} · '
                    f'{_fmt_usd_html(latest.get("total_value"))} · '
                    f'{html_escape(str(latest.get("n_positions") or 0))} positions</p></a>'
                )
        finally:
            s.close()
        return _html_response("Funds", "<h1>Funds</h1><p class=\"lede\">Tracked 13F managers, latest filings and SEC source links.</p><div class=\"grid\">" + "".join(cards) + "</div>")

    @app.get("/funds/<cik>")
    def static_fund_detail(cik):
        cik = clean_cik(cik)
        s = store()
        try:
            pf = s.load_portfolio(cik)
            if pf is None:
                abort(404)
            frow = filing_row_for(s, cik, pf.report_date)
            positions = sorted(pf.positions.values(), key=lambda p: p.value_usd, reverse=True)
        finally:
            s.close()
        sec = sec_accession_url(cik, frow["accession"]) if frow else "#"
        rows = "".join(
            f"<tr><td><a href=\"/stocks/{html_escape(p.ticker or p.cusip)}\">{html_escape(p.ticker or '-')}</a>"
            f"<div class=\"meta\">{html_escape(p.cusip)}</div></td>"
            f"<td>{html_escape(p.issuer or '')}</td><td class=\"num\">{p.weight * 100:.2f}%</td>"
            f"<td class=\"num\">{_fmt_usd_html(p.value_usd)}</td></tr>"
            for p in positions[:80]
        )
        body = (
            f"<h1>{html_escape(pf.fund_label)}</h1>"
            f"<p class=\"lede\">Latest 13F portfolio for {html_escape(pf.report_date)}. "
            f"<a class=\"sec\" href=\"{html_escape(sec)}\" rel=\"noopener\" target=\"_blank\">SEC filing {html_escape(frow['accession'] if frow else '')}</a></p>"
            f"<table><thead><tr><th>Ticker</th><th>Issuer</th><th>Weight</th><th>Value</th></tr></thead><tbody>{rows}</tbody></table>"
        )
        return _html_response(pf.fund_label, body)

    @app.get("/stocks")
    def static_stocks():
        s = store()
        try:
            trusted, gate = _trusted_active_ciks(s)
            latest = gate["current_quarter"]
            active_values = tuple(sorted(trusted))
            active_sql = ""
            active_args: tuple[str, ...] = ()
            if active_values:
                active_sql = f" AND lf.cik IN ({_placeholders(active_values)})"
                active_args = active_values
            else:
                active_sql = " AND 1=0"
            rows = [dict(r) for r in s.conn.execute(
                f"""WITH selected AS (
                       SELECT lf.cik, lf.accession FROM latest_filings lf
                       WHERE lf.report_date=? {active_sql}
                   )
                   SELECT UPPER(h.ticker) ticker, MAX(h.issuer) issuer,
                          COUNT(DISTINCT lf.cik) holders, SUM(h.value_usd) value_usd
                   FROM selected lf
                   JOIN portfolio_holdings h ON h.accession=lf.accession AND h.put_call=''
                   WHERE h.accession IN (SELECT accession FROM selected)
                     AND h.ticker IS NOT NULL AND h.ticker<>''
                   GROUP BY UPPER(h.ticker)
                   ORDER BY value_usd DESC LIMIT 300""",
                (latest, *active_args),
            )]
        finally:
            s.close()
        table = "".join(
            f"<tr><td><a href=\"/stocks/{html_escape(r['ticker'])}\">{html_escape(r['ticker'])}</a>"
            f"<div class=\"meta\">{html_escape(r['issuer'] or '')}</div></td>"
            f"<td class=\"num\">{r['holders']}</td><td class=\"num\">{_fmt_usd_html(r['value_usd'])}</td>"
            f"<td><a class=\"sec\" href=\"https://www.sec.gov/edgar/search/#/q={html_escape(r['ticker'])}\" rel=\"noopener\" target=\"_blank\">SEC search</a></td></tr>"
            for r in rows
        )
        return _html_response("Stocks", f"<h1>Stocks</h1><p class=\"lede\">Latest-quarter holdings by ticker across tracked funds.</p><table><thead><tr><th>Ticker</th><th>Funds</th><th>Value</th><th>SEC</th></tr></thead><tbody>{table}</tbody></table>")

    @app.get("/stocks/<ticker>")
    def static_stock_detail(ticker):
        payload = _stock_payload(ticker)
        score = payload.get("score") or {}
        confidence = payload.get("confidence") or {}
        summary = payload.get("movement_summary") or {}
        holder_rows = "".join(
            f"<tr><td><a href=\"/funds/{html_escape(r['cik'])}\">{html_escape(r['label'])}</a></td>"
            f"<td class=\"num\">{r['weight'] * 100:.2f}%</td><td class=\"num\">{_fmt_usd_html(r['value_usd'])}</td>"
            f"<td><a class=\"sec\" href=\"{html_escape(sec_accession_url(r['cik'], r['accession']))}\" rel=\"noopener\" target=\"_blank\">{html_escape(r['accession'])}</a></td></tr>"
            for r in payload["holders"]
        )

        def movement_sec_link(row):
            url = row.get("sec_filing_url")
            if not url:
                return "-"
            return f"<a class=\"sec\" href=\"{html_escape(url)}\" rel=\"noopener\" target=\"_blank\">SEC</a>"

        movement_rows = "".join(
            f"<tr><td><a href=\"/funds/{html_escape(m['cik'])}\">{html_escape(m['label'])}</a>"
            f"<div class=\"meta\">prev {html_escape(str(m.get('previous_quarter') or '-'))}</div></td>"
            f"<td><span class=\"pill\">{html_escape(m['move'])}</span></td>"
            f"<td class=\"num\">{_fmt_usd_html(m.get('prev_value_usd'))}</td>"
            f"<td class=\"num\">{_fmt_usd_html(m.get('curr_value_usd'))}</td>"
            f"<td class=\"num\">{float(m.get('curr_weight') or 0) * 100:.2f}%</td>"
            f"<td>{movement_sec_link(m)}</td></tr>"
            for m in payload.get("movements", [])[:40]
        )
        quality_pills = "".join(
            f"<span class=\"pill\">{html_escape(str(w.get('type') or 'quality'))}: "
            f"{html_escape(str((w.get('fund') or {}).get('label') or w.get('label') or 'review'))}</span>"
            for w in payload.get("quality_flags", [])[:8]
        ) or '<span class="pill">no active ticker-level quality warning</span>'
        reasons = "".join(
            f"<li>{html_escape(str(reason))}</li>"
            for reason in confidence.get("reasons", [])
        )
        body = (
            f"<h1>{html_escape(payload['ticker'])}</h1>"
            f"<p class=\"lede\">Ticker intelligence from active-registry 13F rows at {html_escape(payload['latest_13f_quarter'] or '-')}. "
            f"<a href=\"{html_escape(payload['sec_company_search'])}\" rel=\"noopener\" target=\"_blank\">SEC company search</a></p>"
            f"<div class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(score.get('score', 0)))}</b><span>Ticker Flow Score</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(payload['holder_count']))}</b><span>latest holders</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(summary.get('buyers_count') or 0))}</b><span>buyers/adders</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(confidence.get('status') or 'unknown')}</b><span>data confidence</span></div>"
            f"</div>"
            f"<div class=\"split\"><section class=\"panel\"><h2>Signal Components</h2>"
            f"<p>{html_escape(score.get('interpretation') or '')}</p>"
            f"<p><span class=\"pill\">new={html_escape(str(summary.get('new_positions') or 0))}</span>"
            f"<span class=\"pill\">trims/exits={html_escape(str(summary.get('sellers_count') or 0))}</span>"
            f"<span class=\"pill\">conviction funds={html_escape(str(summary.get('conviction_funds') or 0))}</span>"
            f"<span class=\"pill\">avg weight={float(summary.get('avg_weight_pct') or 0):.2f}%</span></p></section>"
            f"<section class=\"panel\"><h2>Data Confidence</h2><ul>{reasons}</ul><p>{quality_pills}</p></section></div>"
            f"<h2>Quarter Moves</h2>"
            f"<table><thead><tr><th>Fund</th><th>Move</th><th>Previous value</th><th>Current value</th><th>Weight</th><th>Source</th></tr></thead><tbody>{movement_rows}</tbody></table>"
            f"<h2>Latest Holders</h2>"
            f"<table><thead><tr><th>Fund</th><th>Weight</th><th>Value</th><th>SEC filing</th></tr></thead><tbody>{holder_rows}</tbody></table>"
        )
        return _html_response(payload["ticker"], body)

    @app.get("/signals")
    def static_signals():
        rows = "".join(
            f"<tr><td><a href=\"/signals/{html_escape(str(sig.get('ticker') or ''))}\">{html_escape(sig.get('ticker') or '')}</a>"
            f"<div class=\"meta\">{html_escape(sig.get('issuer_name') or '')}</div></td>"
            f"<td class=\"num\">{html_escape(str(sig.get('score') or 0))}</td>"
            f"<td><span class=\"pill\">{html_escape(sig.get('quadrant') or '')}</span></td>"
            f"<td>{html_escape(sig.get('rationale') or '')}</td></tr>"
            for sig in _page_signals()
        )
        return _html_response("Signals", f"<h1>Signals</h1><p class=\"lede\">Confluence v1 cached signals. The score is an ordinal research screen, not a probability or expected return.</p><table><thead><tr><th>Ticker</th><th>Score</th><th>Quadrant</th><th>Rationale</th></tr></thead><tbody>{rows}</tbody></table>")

    @app.get("/signals/<ticker>")
    def static_signal_detail(ticker):
        t = (ticker or "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9.\-]{1,12}", t):
            abort(404)
        signals = _page_signals(t)
        if not signals:
            abort(404)
        sig = signals[0]
        inst = sig.get("institutional") or {}
        ins = sig.get("insider") or {}
        body = (
            f"<h1>{html_escape(t)}</h1><p class=\"lede\">{html_escape(sig.get('rationale') or '')}</p>"
            f"<div class=\"grid\"><div class=\"card\"><h3>Score</h3><p class=\"num\">{html_escape(str(sig.get('score')))} / 100</p><p><span class=\"pill\">{html_escape(sig.get('quadrant') or '')}</span></p></div>"
            f"<div class=\"card\"><h3>Institutional</h3><p>{html_escape(str(inst.get('funds_accumulating', 0)))} accumulating, {html_escape(str(inst.get('funds_trimming', 0)))} trimming</p><p class=\"num\">{_fmt_usd_html(inst.get('total_value_usd'))}</p></div>"
            f"<div class=\"card\"><h3>Insiders</h3><p>{html_escape(str(ins.get('n_buyers', 0)))} buyers · {html_escape(str(ins.get('n_c_suite_buyers', 0)))} C-suite</p><p class=\"num\">{_fmt_usd_html(ins.get('buy_value_usd'))}</p></div></div>"
            f"<p class=\"lede\"><a href=\"/stocks/{html_escape(t)}\">Latest 13F holders</a> · <a href=\"https://www.sec.gov/edgar/search/#/q={html_escape(t)}\" rel=\"noopener\" target=\"_blank\">SEC search</a></p>"
        )
        return _html_response(f"{t} signal", body)

    def app_methodology_payload() -> dict:
        status = product_status_payload()
        live = live_status_payload()
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "title": "13FLOW application methodology",
            "scope": (
                "Public read-only research interface over SEC EDGAR-derived Form 13F holdings, "
                "quality warnings, source links and Confluence v1 research screens."
            ),
            "primary_sources": [
                {
                    "name": "SEC EDGAR filing and data APIs",
                    "url": "https://www.sec.gov/search-filings/edgar-application-programming-interfaces",
                    "role": "official public filing source and API documentation",
                },
                {
                    "name": "SEC developer resources",
                    "url": "https://www.sec.gov/about/developer-resources",
                    "role": "official programmatic access and developer context",
                },
                {
                    "name": "13FLOW live status",
                    "url": "/api/live-status",
                    "role": "current dataset state, counts, latest quarter and quality summary",
                },
                {
                    "name": "13FLOW Confluence v1 contract",
                    "url": "/api/methodology/confluence-v1",
                    "role": "frozen research-screen methodology contract",
                },
            ],
            "pipeline": [
                "Ingest tracked Form 13F filings and source accession metadata from SEC EDGAR.",
                "Normalize CIKs, accessions, issuers, CUSIPs, tickers, reported values and share counts.",
                "Publish the market DB as a read-only artifact for public web/API use.",
                "Expose source links so users can inspect the underlying SEC filing.",
                "Emit data-quality warnings instead of silently correcting suspect jumps or unit-scale issues.",
                "Serve Confluence v1 as an ordinal screen only; it is not a forecast, probability or expected-return model.",
            ],
            "current_state": {
                "public_state": live.get("public_state"),
                "data_as_of": live.get("data_as_of"),
                "latest_13f": live.get("latest_13f_quarter"),
                "counts": live.get("counts"),
                "quality_summary": live.get("quality_summary"),
            },
            "truth_boundary": status["validation"],
            "verified_now": [
                "tracked Form 13F holdings are served from a local SEC EDGAR-derived database",
                "public runtime state exposes deployed SHA, LIVE/DEMO/DEGRADED state and dataset counts",
                "source accessions and SEC filing links remain inspectable from fund and stock pages",
                "data-quality warnings are surfaced instead of silently corrected away",
                "open public build has no browser account, retail checkout or alert upsell chrome",
                "a 25-ticker mature 13F + Form 4 joined validation artifact is mechanically schema-valid and ready for human review",
            ],
            "not_verified_yet": [
                "Confluence v1 is not validated as alpha, probability or expected-return model",
                "current Confluence validation metrics remain unreviewed and are not a public validation claim",
                "full point-in-time Form 4 plus adjusted-price validation is not yet published",
                "x402 settlement is not part of the open public surface",
                "complete insider-only/distribution universe is not claimed",
                "institutional deployment requires explicit written terms for support and redistribution",
            ],
            "sellable_now": status["offer_boundary"]["sell_now"],
            "not_claimed": status["offer_boundary"]["do_not_claim_yet"],
            "user_interpretation": [
                "13F filings are delayed regulatory disclosures, not real-time portfolios.",
                "Reported holdings may omit non-reportable positions, shorts, derivatives or intra-quarter changes.",
                "Ticker resolution and CUSIP mapping are operational conveniences and must keep quality metadata visible.",
                "Screens can prioritize review, but they do not replace fundamental analysis or risk management.",
            ],
        }

    def mcp_methodology_payload() -> dict:
        return {
            "app": "13flow",
            "generated_at": _now_iso(),
            "git_sha": _git_sha(),
            "title": "13FLOW MCP methodology",
            "scope": (
                "Read-only Model Context Protocol access to public 13FLOW resources. Private "
                "and payment tools are absent from the default public Registry profile."
            ),
            "surfaces": [
                {
                    "name": "public MCP",
                    "url": "/api/mcp",
                    "tools": [
                        "get_live_status", "get_product_status", "get_research_readiness",
                        "list_funds", "get_fund", "get_stock", "preview_watchlist",
                        "discover_watchlist", "get_confluence_signals", "get_signal_history",
                        "get_confluence_methodology", "get_data_quality", "get_agent_stats",
                    ],
                    "auth": "none for public read-only tools",
                },
                {
                    "name": "Optional private MCP profile",
                    "url": "/api/mcp",
                    "tools": ["pro.list_funds", "pro.get_fund", "pro.get_data_quality"],
                    "auth": "disabled by default; when isolated and enabled, X-13FLOW-Key only",
                },
            ],
            "contract": [
                "Public tools must not require browser auth, cookies or checkout.",
                "Private tools must be absent from the default public MCP profile.",
                "MCP responses must expose product status, validation boundary and data-quality warnings.",
                "Tool output must not claim validated alpha, probabilities or expected returns.",
                "Agent statistics must remain aggregate-only and must never retain IP addresses, User-Agents, client versions, arguments, prompts, responses or keys.",
                "Private MCP tools call the isolated private API service rather than reading the private DB directly.",
            ],
            "security": {
                "credential_headers": ["X-13FLOW-Key: <token>"],
                "authorization_passthrough": False,
                "cache_policy": "Private API responses are private/no-store and vary by credential header",
                "audit": "accepted, denied and rate-limited private API requests create audit rows",
                "x402": "implemented but disabled until production payment details are configured",
            },
            "operator_checks": [
                "Run public smoke after deployment.",
                "Verify MCP tools/list public contract.",
                "Verify private and payment MCP tools are absent from tools/list.",
                "If a separate private profile is enabled, test its dedicated X-13FLOW-Key path.",
                "Record key id, scopes, limits and rotation date in the operator note.",
            ],
            "references": [
                {"name": "Product status", "url": "/api/product-status"},
                {"name": "Agent statistics", "url": "/api/agent-stats"},
                {"name": "Public OpenAPI", "url": "/api/openapi.json"},
            ],
        }

    @app.get("/api/methodology/app")
    def app_methodology_ep():
        return jsonify(app_methodology_payload())

    @app.get("/api/methodology/mcp")
    def mcp_methodology_ep():
        return jsonify(mcp_methodology_payload())

    def _methodology_page(title: str, payload: dict, api_path: str) -> Response:
        sources = "".join(
            f"<li><a href=\"{html_escape(src['url'])}\">{html_escape(src['name'])}</a>"
            f"<div class=\"meta\">{html_escape(src.get('role') or '')}</div></li>"
            for src in payload.get("primary_sources", payload.get("references", []))
        )
        main_items = payload.get("pipeline") or payload.get("contract") or []
        bullets = "".join(f"<li>{html_escape(item)}</li>" for item in main_items)
        caveats = "".join(
            f"<li>{html_escape(item)}</li>" for item in payload.get("user_interpretation", payload.get("operator_checks", []))
        )
        boundary = payload.get("truth_boundary") or {}
        artifact = boundary.get("current_artifact") or {}
        verified = "".join(
            f"<li>{html_escape(item)}</li>" for item in payload.get("verified_now", [])
        )
        not_verified = "".join(
            f"<li>{html_escape(item)}</li>" for item in payload.get("not_verified_yet", [])
        )
        sellable = "".join(
            f"<li>{html_escape(item)}</li>" for item in payload.get("sellable_now", [])
        )
        not_claimed = "".join(
            f"<li>{html_escape(item)}</li>" for item in payload.get("not_claimed", [])
        )
        proof_panels = ""
        if verified or not_verified or sellable or not_claimed:
            proof_panels = (
                "<div class=\"grid\" style=\"margin-top:18px\">"
                "<div class=\"card\"><h3>What is verified</h3><ul>" + verified + "</ul></div>"
                "<div class=\"card\"><h3>What is not verified yet</h3><ul>" + not_verified + "</ul></div>"
                "<div class=\"card\"><h3>Sellable now</h3><ul>" + sellable + "</ul></div>"
                "<div class=\"card\"><h3>Do not claim</h3><ul>" + not_claimed + "</ul></div>"
                "</div>"
            )
        artifact_panel = ""
        if artifact:
            artifact_panel = (
                "<div class=\"panel\" style=\"margin-top:18px\"><h2>Current validation artifact</h2>"
                f"<p class=\"meta\">scope={html_escape(str(artifact.get('scope') or 'unknown'))}</p>"
                f"<p class=\"meta\">schema_status={html_escape(str(artifact.get('schema_status') or 'unknown'))}</p>"
                f"<p class=\"meta\">evidence_review_status={html_escape(str(artifact.get('evidence_review_status') or 'unknown'))}</p>"
                f"<p class=\"meta\">metrics_status={html_escape(str(artifact.get('metrics_status') or 'unknown'))}</p>"
                f"<p class=\"meta\">rows={html_escape(str(artifact.get('row_count') or 'unknown'))}; "
                f"tickers={html_escape(str(artifact.get('ticker_count') or 'unknown'))}; "
                f"row_errors={html_escape(str(artifact.get('row_error_count') if artifact.get('row_error_count') is not None else 'unknown'))}</p>"
                f"<p>Publishable as full validation: <code>{str(artifact.get('publishable_as_full_validation')).lower()}</code></p>"
                f"<p>Public validation claim: <code>{str(artifact.get('public_validation_claim')).lower()}</code></p>"
                f"<p class=\"meta\">features_sha256={html_escape(str(artifact.get('features_sha256') or ''))}</p>"
                f"<p class=\"meta\">prices_sha256={html_escape(str(artifact.get('prices_sha256') or ''))}</p></div>"
            )
        state = payload.get("current_state") or {}
        counts = state.get("counts") or {}
        quality = state.get("quality_summary") or {}
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Methodology and operating model</div>"
            f"<h1>{html_escape(title)}</h1>"
            f"<p class=\"doc-lede\">{html_escape(payload['scope'])}</p>"
            "<div class=\"actions\">"
            f"<a class=\"pill cta\" href=\"{html_escape(api_path)}\">Machine-readable contract</a>"
            "<a class=\"pill\" href=\"/validation\">Validation boundary</a>"
            "<a class=\"pill\" href=\"/developers\">Developer docs</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Use this page for</h3>"
            "<div class=\"mini-list\">"
            "<div><b>Analyst onboarding:</b> understand what the signal can and cannot say.</div>"
            "<div><b>Reviewer diligence:</b> inspect sources, claims and quality gates before relying on the data.</div>"
            "<div><b>Agent grounding:</b> link tools to explicit contracts instead of free-form assumptions.</div>"
            "</div></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(counts.get('funds') or 'public'))}</b><span>tracked funds</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(counts.get('filings') or 'MCP'))}</b><span>filings or tools</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(quality.get('status') or 'fail-closed'))}</b><span>quality posture</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(payload['git_sha'][:12])}</b><span>served SHA</span></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>Method</h2>"
            f"<ul>{bullets}</ul></section>"
            "<section class=\"doc-section\"><h2>How to read 13FLOW output</h2>"
            "<div class=\"runbook\">"
            "<div class=\"runstep\"><b>01</b><span>Start from the live/status surface and confirm the data quarter.</span></div>"
            "<div class=\"runstep\"><b>02</b><span>Use fund, stock and signal pages to inspect source-linked evidence.</span></div>"
            "<div class=\"runstep\"><b>03</b><span>Read validation status before treating a score as decision support.</span></div>"
            "<div class=\"runstep\"><b>04</b><span>Keep 13F delay, Form 4 scope and quality warnings in the note.</span></div>"
            "</div></section>"
            + proof_panels +
            artifact_panel +
            "<section class=\"doc-section\"><h2>Sources and contracts</h2>"
            f"<ul>{sources}</ul></section>"
            "<section class=\"doc-section\"><h2>Interpretation boundary</h2>"
            f"<ul>{caveats}</ul>"
            f"<p class=\"meta\">Validation status: {html_escape(str(boundary.get('status') or 'see API contract'))}</p></section>"
        )
        return _html_response(title, body)

    @app.get("/methodology")
    def methodology_hub():
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Read before you trust a signal</div>"
            "<h1>Methodology</h1>"
            "<p class=\"doc-lede\">How 13FLOW turns public SEC filings into read-only research surfaces, "
            "how the validation boundary constrains claims, and how the MCP layer exposes that context to agents.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/methodology/app\">Application methodology</a>"
            "<a class=\"pill\" href=\"/methodology/mcp\">MCP methodology</a>"
            "<a class=\"pill\" href=\"/api/methodology/confluence-v1\">Confluence v1 JSON</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Core doctrine</h3>"
            "<p class=\"callout\"><strong>13FLOW is a filing evidence system.</strong> It can prioritize review, expose sources and structure workflows. It does not replace fundamental analysis, risk management or legal review.</p>"
            "</aside></section>"
            "<section class=\"doc-grid\">"
            "<a class=\"doc-card\" href=\"/methodology/app\"><h3>Application methodology</h3>"
            "<p>Data pipeline, 13F caveats, quality warnings, Confluence scope and validation boundary.</p></a>"
            "<a class=\"doc-card\" href=\"/methodology/mcp\"><h3>MCP methodology</h3>"
            "<p>Tool contract, Pro gating, fail-closed behavior, x402 readiness and agent safety.</p></a>"
            "<a class=\"doc-card\" href=\"/validation\"><h3>Validation pack</h3>"
            "<p>Mechanical evidence, descriptive metrics, current artifact hashes and explicit non-claims.</p></a>"
            "</section>"
            "<section class=\"doc-section\"><h2>How to use the tool</h2>"
            "<div class=\"runbook\">"
            "<div class=\"runstep\"><b>01 · Confirm</b><span>Open Status and verify LIVE, commit SHA and latest 13F quarter.</span></div>"
            "<div class=\"runstep\"><b>02 · Screen</b><span>Use Cockpit, Signals, Funds and Stocks to build a research queue.</span></div>"
            "<div class=\"runstep\"><b>03 · Inspect</b><span>Follow SEC accessions, manager context, Form 4 overlap and quality warnings.</span></div>"
            "<div class=\"runstep\"><b>04 · Decide</b><span>Take decisions outside 13FLOW, with your own model, risk limits and source review.</span></div>"
            "</div></section>"
            "<section class=\"split\">"
            "<div class=\"doc-section\"><h2>What 13FLOW is good at</h2><ul>"
            "<li>Making delayed SEC 13F disclosures navigable.</li>"
            "<li>Joining institutional movement with Form 4 evidence where available.</li>"
            "<li>Surfacing methodology, source links and data-quality warnings beside the signal.</li>"
            "<li>Giving humans and agents the same public contracts.</li></ul></div>"
            "<div class=\"doc-section\"><h2>What users must remember</h2><ul>"
            "<li>13F filings are delayed regulatory disclosures, not live books.</li>"
            "<li>Scores are ordinal research screens, not probabilities or expected returns.</li>"
            "<li>Validation is mechanical and conservative until broader reviewed artifacts are published.</li>"
            "<li>Redistribution and production Pro use require operator approval.</li></ul></div>"
            "</section>"
        )
        return _html_response("Methodology", body)

    @app.get("/methodology/app")
    def app_methodology_page():
        return _methodology_page("Application methodology", app_methodology_payload(), "/api/methodology/app")

    @app.get("/methodology/mcp")
    def mcp_methodology_page():
        return _methodology_page("MCP methodology", mcp_methodology_payload(), "/api/methodology/mcp")

    @app.get("/developers")
    def developers_page():
        limits = pro_offer_payload()["public_surface"]["public_sandbox"]["default_limits"]
        tools = [
            ("get_live_status", "Public dataset state, counts, latest 13F quarter and quality summary."),
            ("get_product_status", "Research readiness, validation boundary and disabled-claim list."),
            ("list_funds", "Public tracked fund list."),
            ("get_trust_artifact", "Machine-readable trust-layer artifact for source-linked workflows."),
            ("get_agent_stats", "Aggregate 7/30-day MCP activity with an explicit no-identifiers privacy contract."),
        ]
        tool_rows = "".join(
            f"<tr><td><code>{html_escape(name)}</code></td><td>{html_escape(desc)}</td></tr>"
            for name, desc in tools
        )
        curl_status = (
            "TOKEN=$(curl -fsS https://13flow.eu/api/sandbox/key | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"token\"])')\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/status\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/funds\n"
            "curl -fsS https://13flow.eu/api/product-status\n"
            "curl -fsS https://13flow.eu/api/trust-artifact\n"
            "curl -fsS https://13flow.eu/api/agent-stats"
        )
        curl_mcp = (
            "curl -fsS https://13flow.eu/api/mcp \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -H 'Accept: application/json, text/event-stream' \\\n"
            "  --data '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\",\"params\":{}}'"
        )
        body = (
            "<h1>Developers</h1>"
            "<p class=\"lede\">Public read-only API and minimal MCP entry points for source-linked SEC 13F context. "
            "The public surface is open: no browser account, no public profile flow, and no sales onboarding.</p>"
            "<div class=\"grid\">"
            "<div class=\"card\"><h3>Status</h3><p><a href=\"/status\">/status</a></p>"
            "<p class=\"meta\">Human-readable deployed SHA, live state and validation boundary.</p></div>"
            "<div class=\"card\"><h3>Public API</h3><p><a href=\"/api/openapi.json\">/api/openapi.json</a></p>"
            "<p class=\"meta\">Open read-only endpoints for funds, stocks, status, quality and methodology.</p></div>"
            "<div class=\"card\"><h3>Sandbox</h3><p><a href=\"/sandbox\">/sandbox</a></p>"
            f"<p class=\"meta\">Instant limited key: {limits['per_min']} / min, {limits['per_day']} / day.</p></div>"
            "<div class=\"card\"><h3>MCP</h3><p><a href=\"/api/mcp\">/api/mcp</a></p>"
            "<p class=\"meta\">Streamable HTTP public discovery and read-only status/product context.</p></div>"
            "<div class=\"card\"><h3>Agent statistics</h3><p><a href=\"/agents\">/agents</a></p>"
            "<p class=\"meta\">Privacy-safe daily MCP aggregates; no unique-user claim.</p></div>"
            "</div>"
            "<div class=\"panel\" style=\"margin-top:18px\"><h2>Quick checks</h2>"
            f"<pre><code>{html_escape(curl_status)}</code></pre></div>"
            "<div class=\"panel\" style=\"margin-top:18px\"><h2>MCP tools/list</h2>"
            f"<pre><code>{html_escape(curl_mcp)}</code></pre></div>"
            "<div class=\"panel\" style=\"margin-top:18px\"><h2>Tool boundary</h2>"
            f"<table><thead><tr><th>Tool</th><th>Contract</th></tr></thead><tbody>{tool_rows}</tbody></table>"
            "<p class=\"meta\">Public tools are deliberately read-only and keep source, method and quality boundaries visible.</p></div>"
            "<div class=\"panel\" style=\"margin-top:18px\"><h2>Use policy</h2>"
            "<ul><li>13FLOW is a research screen, not investment advice.</li>"
            "<li>13F filings are delayed regulatory disclosures and are not real-time portfolios.</li>"
            "<li>Do not market tool output as validated alpha, expected return or trading recommendation.</li></ul>"
            "<p><a class=\"pill\" href=\"/methodology/mcp\">MCP methodology</a> "
            "<a class=\"pill\" href=\"/sandbox\">Sandbox</a> "
            "<a class=\"pill\" href=\"/alternatives\">Alternatives</a> "
            "<a class=\"pill\" href=\"/trust-artifact\">Trust artifact</a></p></div>"
        )
        return _html_response("Developers", body)

    def _agent_stats_page(lang: str = "en"):
        fr = lang == "fr"
        copy = {
            "loading": "Chargement des agrégats MCP…" if fr else "Loading MCP aggregates…",
            "loaded": "Agrégats chargés" if fr else "Aggregates loaded",
            "unavailable": "Statistiques temporairement indisponibles" if fr else "Statistics temporarily unavailable",
            "handshakes": "initialisations" if fr else "initializations",
            "tool_calls": "appels de tools" if fr else "tool calls",
            "success_rate": "succès des tools" if fr else "tool success",
            "avg_latency": "latence moyenne" if fr else "average latency",
            "no_activity": "Aucune activité sur cette période" if fr else "No activity in this period",
            "other": "Autres clients MCP" if fr else "Other MCP clients",
            "calls": "Appels" if fr else "Calls",
            "success": "Succès" if fr else "Success",
            "latency": "Latence moy." if fr else "Avg latency",
            "client": "Famille déclarée" if fr else "Declared family",
            "tool": "Tool",
            "date": "Date",
            "initializations": "Initialisations" if fr else "Initializations",
            "updated": "Mis à jour" if fr else "Updated",
            "version": "Version MCP" if fr else "MCP version",
            "period7": "7 jours" if fr else "7 days",
            "period30": "30 jours" if fr else "30 days",
            "chart_label": "Activité MCP quotidienne" if fr else "Daily MCP activity",
        }
        title = "Statistiques agents" if fr else "Agent statistics"
        kicker = "Usage MCP public et agrégé" if fr else "Public aggregate MCP usage"
        lede = (
            "Activité réelle du serveur MCP 13FLOW, agrégée par jour UTC. Les initialisations mesurent des handshakes, "
            "pas des personnes, utilisateurs actifs ou installations uniques."
            if fr else
            "Real activity from the 13FLOW MCP server, aggregated by UTC day. Initializations measure handshakes, "
            "not people, active users or unique installations."
        )
        privacy_title = "Confidentialité par construction" if fr else "Privacy by construction"
        privacy_copy = (
            "Le compteur ne conserve ni adresse IP, ni User-Agent, ni version client, ni arguments, prompts, réponses ou clés. "
            "Le nom client autodéclaré est immédiatement réduit à une famille fixe."
            if fr else
            "The counter stores no IP address, User-Agent, client version, arguments, prompts, responses or keys. "
            "The self-declared client name is immediately reduced to a fixed family."
        )
        body = f"""
<style>
.agent-toolbar{{display:flex;align-items:center;justify-content:space-between;gap:14px;flex-wrap:wrap;margin:18px 0}}
.agent-periods{{display:flex;gap:6px;padding:4px;border:1px solid var(--line);border-radius:999px;background:var(--panel)}}
.agent-period{{border:0;border-radius:999px;background:transparent;color:var(--muted);font:700 12px var(--mono);padding:8px 12px;cursor:pointer}}
.agent-period[aria-pressed="true"]{{background:var(--accent);color:#06140f}}
.agent-status{{font:12px var(--mono);color:var(--faint)}}
.agent-status[data-state="error"]{{color:var(--danger)}}
.agent-chart{{width:100%;min-height:280px;display:block;border:1px solid var(--line-soft);border-radius:14px;background:var(--panel-2)}}
.agent-legend{{display:flex;gap:18px;flex-wrap:wrap;margin:10px 0 0;color:var(--muted);font-size:12px}}
.agent-legend span::before{{content:"";display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;background:var(--accent)}}
.agent-legend span:last-child::before{{background:var(--amber);border-radius:50%}}
.agent-table-wrap{{overflow-x:auto}}
.agent-empty{{color:var(--faint);text-align:left!important}}
@media(max-width:760px){{.agent-chart{{min-height:220px}}.agent-toolbar{{align-items:flex-start;flex-direction:column}}}}
</style>
<section class="doc-hero"><div class="doc-copy"><div class="kicker">{html_escape(kicker)}</div>
<h1>{html_escape(title)}</h1><p class="doc-lede">{html_escape(lede)}</p>
<div class="actions"><a class="pill cta" href="/api/agent-stats">JSON</a>
<a class="pill" href="{'/fr/methodology/mcp' if fr else '/methodology/mcp'}">{'Méthode MCP' if fr else 'MCP methodology'}</a>
<a class="pill" href="{'/fr/developers' if fr else '/developers'}">{'Développeurs' if fr else 'Developers'}</a></div></div>
<aside class="doc-panel"><h3>{html_escape(privacy_title)}</h3><p>{html_escape(privacy_copy)}</p>
<p><span class="pill">aggregate_only:true</span><span id="agentRetention" class="pill">retention:–</span></p></aside></section>
<div class="agent-toolbar"><div class="agent-periods" aria-label="{'Fenêtre statistique' if fr else 'Statistics window'}">
<button class="agent-period" type="button" data-days="7" aria-pressed="true">{html_escape(copy['period7'])}</button>
<button class="agent-period" type="button" data-days="30" aria-pressed="false">{html_escape(copy['period30'])}</button></div>
<div id="agentStatus" class="agent-status" role="status" aria-live="polite">{html_escape(copy['loading'])}</div></div>
<section class="doc-metrics" aria-label="{'Indicateurs MCP' if fr else 'MCP indicators'}">
<div class="doc-metric"><b id="agentInitializations">–</b><span>{html_escape(copy['handshakes'])}</span></div>
<div class="doc-metric"><b id="agentToolCalls">–</b><span>{html_escape(copy['tool_calls'])}</span></div>
<div class="doc-metric"><b id="agentSuccessRate">–</b><span>{html_escape(copy['success_rate'])}</span></div>
<div class="doc-metric"><b id="agentLatency">–</b><span>{html_escape(copy['avg_latency'])}</span></div></section>
<section class="doc-section"><h2>{'Activité quotidienne' if fr else 'Daily activity'}</h2>
<svg id="agentChart" class="agent-chart" viewBox="0 0 900 280" role="img" aria-label="{html_escape(copy['chart_label'])}"></svg>
<div class="agent-legend"><span>{html_escape(copy['tool_calls'])}</span><span>{html_escape(copy['handshakes'])}</span></div></section>
<section class="split"><div class="doc-section"><h2>{'Clients déclarés' if fr else 'Declared clients'}</h2>
<p>{'Familles issues de <code>clientInfo.name</code>, sans identifiant brut. Ce ne sont pas des utilisateurs uniques.' if fr else 'Families derived from <code>clientInfo.name</code>, without raw identifiers. These are not unique users.'}</p>
<div class="agent-table-wrap"><table><thead><tr><th>{html_escape(copy['client'])}</th><th>{html_escape(copy['initializations'])}</th></tr></thead><tbody id="agentClients"><tr><td colspan="2">–</td></tr></tbody></table></div></div>
<div class="doc-section"><h2>{'Fiabilité des tools' if fr else 'Tool reliability'}</h2>
<p>{'Résultats des handlers instrumentés, sans arguments ni réponses.' if fr else 'Instrumented handler outcomes, without arguments or responses.'}</p>
<div class="agent-table-wrap"><table><thead><tr><th>{html_escape(copy['tool'])}</th><th>{html_escape(copy['calls'])}</th><th>{html_escape(copy['success'])}</th><th>{html_escape(copy['latency'])}</th></tr></thead><tbody id="agentTools"><tr><td colspan="4">–</td></tr></tbody></table></div></div></section>
<section class="doc-section"><h2>{'Détail journalier UTC' if fr else 'UTC daily detail'}</h2>
<div class="agent-table-wrap"><table><thead><tr><th>{html_escape(copy['date'])}</th><th>{html_escape(copy['initializations'])}</th><th>{html_escape(copy['calls'])}</th><th>{html_escape(copy['success'])}</th><th>{html_escape(copy['latency'])}</th></tr></thead><tbody id="agentDaily"><tr><td colspan="5">–</td></tr></tbody></table></div></section>
<section class="doc-section"><h2>{'Définitions et source' if fr else 'Definitions and source'}</h2>
<div class="mini-list"><div><b>{'Initialisation' if fr else 'Initialization'}:</b> {'handshake MCP accepté; une reconnexion est un nouveau handshake.' if fr else 'accepted MCP handshake; a reconnect is another handshake.'}</div>
<div><b>{'Succès' if fr else 'Success'}:</b> {'exécution du handler sans erreur MCP; ce n’est pas une mesure de qualité du résultat de recherche.' if fr else 'handler execution without an MCP error; it is not a measure of research-result quality.'}</div>
<div><b>{'Temps' if fr else 'Time'}:</b> {'jours calendaires UTC; la source déclare la rétention des détails et conserve des compteurs de durée de vie séparés.' if fr else 'UTC calendar days; the source reports detailed retention and keeps separate lifetime counters.'}</div>
<div><b>Source:</b> <a href="/api/agent-stats"><code>/api/agent-stats</code></a> · <code>13flow://agent-stats</code> · <code>get_agent_stats</code></div></div>
<p id="agentFreshness" class="meta">–</p></section>
"""
        script = "const AGENT_COPY = " + json.dumps(copy, ensure_ascii=False) + ";\n" + r"""
(() => {
  const $ = (id) => document.getElementById(id);
  const ns = "http://www.w3.org/2000/svg";
  const lang = document.documentElement.lang === "fr" ? "fr-FR" : "en-US";
  const numberFormat = new Intl.NumberFormat(lang);
  const dateFormat = new Intl.DateTimeFormat(lang, {day: "2-digit", month: "short"});
  const state = {days: 7, payload: null};
  const safeNumber = (value) => {
    const number = Number(value);
    return Number.isFinite(number) && number >= 0 ? number : 0;
  };
  const setText = (id, value) => { const node = $(id); if (node) node.textContent = String(value); };
  const dateKey = (date) => date.toISOString().slice(0, 10);
  const periodKeys = (endKey, count) => {
    const end = new Date(endKey + "T00:00:00Z");
    if (Number.isNaN(end.getTime())) throw new Error("invalid generated date");
    const keys = [];
    for (let offset = count - 1; offset >= 0; offset -= 1) {
      const current = new Date(end.getTime());
      current.setUTCDate(current.getUTCDate() - offset);
      keys.push(dateKey(current));
    }
    return keys;
  };
  const emptyDay = (date) => ({date, initializations: 0, tool_calls: 0, tool_successes: 0, tool_errors: 0, total_tool_duration_ms: 0, clients: {}, tools: []});
  const rowsForPeriod = () => {
    const payload = state.payload;
    const endKey = String(payload.generated_at).slice(0, 10);
    const byDate = new Map(payload.daily.filter((row) => /^\d{4}-\d{2}-\d{2}$/.test(String(row.date))).map((row) => [row.date, row]));
    return periodKeys(endKey, state.days).map((key) => byDate.get(key) || emptyDay(key));
  };
  const aggregateRows = (rows) => {
    const summary = {initializations: 0, tool_calls: 0, tool_successes: 0, tool_errors: 0, total_tool_duration_ms: 0, clients: new Map(), tools: new Map()};
    rows.forEach((row) => {
      ["initializations", "tool_calls", "tool_successes", "tool_errors", "total_tool_duration_ms"].forEach((key) => { summary[key] += safeNumber(row[key]); });
      Object.entries(row.clients || {}).forEach(([family, count]) => summary.clients.set(family, (summary.clients.get(family) || 0) + safeNumber(count)));
      (Array.isArray(row.tools) ? row.tools : []).forEach((tool) => {
        const name = String(tool.name || "");
        if (!name || name.length > 64) return;
        const current = summary.tools.get(name) || {name, tool_calls: 0, tool_successes: 0, tool_errors: 0, total_tool_duration_ms: 0};
        ["tool_calls", "tool_successes", "tool_errors", "total_tool_duration_ms"].forEach((key) => { current[key] += safeNumber(tool[key]); });
        summary.tools.set(name, current);
      });
    });
    return summary;
  };
  const tableRow = (values) => {
    const tr = document.createElement("tr");
    values.forEach((value) => { const td = document.createElement("td"); td.textContent = String(value); tr.appendChild(td); });
    return tr;
  };
  const emptyTable = (columns) => {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = columns;
    td.className = "agent-empty";
    td.textContent = AGENT_COPY.no_activity;
    tr.appendChild(td);
    return tr;
  };
  const pct = (successes, calls) => calls ? new Intl.NumberFormat(lang, {style: "percent", maximumFractionDigits: 1}).format(successes / calls) : "–";
  const latency = (duration, calls) => calls ? numberFormat.format(Math.round(duration / calls)) + " ms" : "–";
  const svgNode = (name, attrs = {}) => {
    const node = document.createElementNS(ns, name);
    Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, String(value)));
    return node;
  };
  const renderChart = (rows) => {
    const svg = $("agentChart");
    svg.replaceChildren();
    const width = 900, height = 280, left = 48, right = 18, top = 22, bottom = 42;
    const plotWidth = width - left - right, plotHeight = height - top - bottom;
    const maximum = Math.max(0, ...rows.flatMap((row) => [safeNumber(row.tool_calls), safeNumber(row.initializations)]));
    [0, .5, 1].forEach((ratio) => {
      const y = top + plotHeight * (1 - ratio);
      svg.appendChild(svgNode("line", {x1: left, y1: y, x2: width - right, y2: y, stroke: "#294236", "stroke-width": 1}));
      const label = svgNode("text", {x: left - 8, y: y + 4, fill: "#6f897d", "font-size": 11, "text-anchor": "end"});
      label.textContent = numberFormat.format(Math.round(maximum * ratio));
      svg.appendChild(label);
    });
    if (!maximum) {
      const label = svgNode("text", {x: width / 2, y: height / 2, fill: "#a9c4b7", "font-size": 14, "text-anchor": "middle"});
      label.textContent = AGENT_COPY.no_activity;
      svg.appendChild(label);
      return;
    }
    const step = plotWidth / rows.length;
    const barWidth = Math.max(4, Math.min(20, step * .58));
    const points = [];
    rows.forEach((row, index) => {
      const x = left + step * index + step / 2;
      const calls = safeNumber(row.tool_calls);
      const barHeight = calls / maximum * plotHeight;
      const rect = svgNode("rect", {x: x - barWidth / 2, y: top + plotHeight - barHeight, width: barWidth, height: Math.max(1, barHeight), rx: 3, fill: "#19c187", opacity: .82});
      const title = svgNode("title"); title.textContent = row.date + ": " + numberFormat.format(calls) + " " + AGENT_COPY.tool_calls; rect.appendChild(title); svg.appendChild(rect);
      const initY = top + plotHeight - safeNumber(row.initializations) / maximum * plotHeight;
      points.push(x + "," + initY);
      if (index === 0 || index === rows.length - 1 || index % Math.max(1, Math.ceil(rows.length / 6)) === 0) {
        const label = svgNode("text", {x, y: height - 15, fill: "#6f897d", "font-size": 10, "text-anchor": "middle"});
        label.textContent = dateFormat.format(new Date(row.date + "T00:00:00Z"));
        svg.appendChild(label);
      }
    });
    svg.appendChild(svgNode("polyline", {points: points.join(" "), fill: "none", stroke: "#e0a534", "stroke-width": 2, "stroke-linejoin": "round", "stroke-linecap": "round"}));
    rows.forEach((row, index) => {
      const x = left + step * index + step / 2;
      const y = top + plotHeight - safeNumber(row.initializations) / maximum * plotHeight;
      const dot = svgNode("circle", {cx: x, cy: y, r: 3, fill: "#e0a534"});
      const title = svgNode("title"); title.textContent = row.date + ": " + numberFormat.format(safeNumber(row.initializations)) + " " + AGENT_COPY.initializations; dot.appendChild(title); svg.appendChild(dot);
    });
  };
  const render = () => {
    const rows = rowsForPeriod();
    const summary = aggregateRows(rows);
    setText("agentInitializations", numberFormat.format(summary.initializations));
    setText("agentToolCalls", numberFormat.format(summary.tool_calls));
    setText("agentSuccessRate", pct(summary.tool_successes, summary.tool_calls));
    setText("agentLatency", latency(summary.total_tool_duration_ms, summary.tool_calls));
    setText("agentRetention", "retention:" + state.payload.retention_days + "d");
    const clients = Array.from(summary.clients.entries()).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    $("agentClients").replaceChildren(...(clients.length ? clients.map(([family, count]) => tableRow([family || AGENT_COPY.other, numberFormat.format(count)])) : [emptyTable(2)]));
    const tools = Array.from(summary.tools.values()).sort((a, b) => b.tool_calls - a.tool_calls || a.name.localeCompare(b.name));
    $("agentTools").replaceChildren(...(tools.length ? tools.map((tool) => tableRow([tool.name, numberFormat.format(tool.tool_calls), pct(tool.tool_successes, tool.tool_calls), latency(tool.total_tool_duration_ms, tool.tool_calls)])) : [emptyTable(4)]));
    $("agentDaily").replaceChildren(...rows.slice().reverse().map((row) => tableRow([row.date, numberFormat.format(safeNumber(row.initializations)), numberFormat.format(safeNumber(row.tool_calls)), pct(safeNumber(row.tool_successes), safeNumber(row.tool_calls)), latency(safeNumber(row.total_tool_duration_ms), safeNumber(row.tool_calls))])));
    renderChart(rows);
    const status = $("agentStatus");
    status.dataset.state = "ready";
    status.textContent = AGENT_COPY.loaded + " · " + AGENT_COPY.updated + " " + new Date(state.payload.updated_at).toLocaleString(lang);
    setText("agentFreshness", AGENT_COPY.version + " " + state.payload.server.version + " · SHA " + state.payload.server.git_sha + " · " + AGENT_COPY.updated + " " + state.payload.updated_at);
  };
  const validate = (payload) => {
    if (!payload || payload.schema_version !== "agent_stats_v1" || !Array.isArray(payload.daily) || !payload.server || !payload.privacy || !Number.isInteger(payload.retention_days) || payload.retention_days < 7 || payload.retention_days > 90) throw new Error("invalid schema");
    if (payload.privacy.aggregate_only !== true || payload.privacy.stores_ip_addresses !== false || payload.privacy.stores_user_agents !== false || payload.privacy.stores_arguments_prompts_or_responses !== false) throw new Error("privacy contract mismatch");
    if (!/^\d{4}-\d{2}-\d{2}T/.test(String(payload.generated_at)) || !/^\d{4}-\d{2}-\d{2}T/.test(String(payload.updated_at))) throw new Error("invalid timestamps");
    return payload;
  };
  document.querySelectorAll(".agent-period").forEach((button) => button.addEventListener("click", () => {
    state.days = button.dataset.days === "30" ? 30 : 7;
    document.querySelectorAll(".agent-period").forEach((candidate) => candidate.setAttribute("aria-pressed", String(candidate === button)));
    if (state.payload) render();
  }));
  fetch("/api/agent-stats", {headers: {Accept: "application/json"}, credentials: "omit", redirect: "error"})
    .then((response) => {
      const length = Number(response.headers.get("content-length") || 0);
      if (!response.ok || (length && length > 1048576) || !String(response.headers.get("content-type") || "").includes("application/json")) throw new Error("unexpected response");
      return response.json();
    })
    .then((payload) => { state.payload = validate(payload); render(); })
    .catch(() => { const status = $("agentStatus"); status.dataset.state = "error"; status.textContent = AGENT_COPY.unavailable; });
})();
"""
        return _html_response(title, body, script, lang=lang, canonical_path="/agents")

    @app.get("/agents")
    def agent_stats_page():
        return _agent_stats_page("en")

    @app.get("/fr/agents")
    def agent_stats_page_fr():
        return _agent_stats_page("fr")

    @app.get("/legal/pro-api")
    def pro_api_terms_page():
        return redirect("/legal", code=302)

    @app.get("/pro/onboarding")
    def static_pro_onboarding():
        body = """
<style>
.onboarding-app{display:grid;gap:14px}
.onboarding-bar{display:grid;grid-template-columns:minmax(220px,1fr) auto auto;gap:8px;align-items:end;border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px}
.onboarding-bar label{display:grid;gap:5px;color:var(--faint);font-family:var(--mono);font-size:11px;text-transform:uppercase;letter-spacing:.08em}
.onboarding-bar input{width:100%;border:1px solid var(--line);border-radius:8px;background:var(--panel-2);color:var(--text);font:inherit;padding:10px 11px;letter-spacing:0}
.onboarding-button{border:1px solid var(--line);border-radius:8px;background:var(--panel-2);color:var(--text);font-weight:800;padding:10px 12px;min-height:42px;cursor:pointer}
.onboarding-button.primary{background:var(--accent);border-color:var(--accent);color:#06140f}
.onboarding-status{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);color:var(--muted);padding:10px 12px;font-family:var(--mono);font-size:12px;overflow-wrap:anywhere}
.onboarding-kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.onboarding-kpi{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:10px;min-width:0}
.onboarding-kpi b{display:block;font-family:var(--mono);font-size:18px;line-height:1.1}
.onboarding-kpi span{display:block;color:var(--faint);font-size:11px;margin-top:4px}
.onboarding-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;align-items:start}
.onboarding-panel{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px;min-width:0}
.onboarding-panel h2,.onboarding-panel h3{font-size:18px;margin:0 0 10px}
.onboarding-list{display:grid;gap:8px}
.onboarding-row{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:10px;display:grid;gap:7px}
.onboarding-row h3{font-size:15px;margin:0;overflow-wrap:anywhere}
.onboarding-row p{margin:0;color:var(--muted);font-size:13px;overflow-wrap:anywhere}
.onboarding-mini{font-family:var(--mono);font-size:11px;color:var(--faint)}
.onboarding-empty{color:var(--faint);font-size:13px;margin:0}
@media(max-width:900px){.onboarding-bar,.onboarding-grid{grid-template-columns:1fr}.onboarding-kpis{grid-template-columns:1fr 1fr}}
@media(max-width:640px){.onboarding-kpis{grid-template-columns:1fr}}
</style>
<section class="doc-hero"><div class="doc-copy"><div class="kicker">Pro onboarding</div>
<h1>Integration Diagnostic</h1>
<p class="doc-lede">Validate a scoped Pro API key, inspect available capabilities and copy safe first-call checks before wiring a client workflow.</p></div>
<aside class="doc-panel"><h3>Credential boundary</h3><p>The token stays in tab session storage and is sent only as an Authorization header. It is never echoed by the diagnostic API.</p>
<p class="meta">Required base scope: funds:read</p></aside></section>
<main class="onboarding-app" data-pro-onboarding-app>
  <section class="onboarding-bar" aria-label="Pro onboarding access">
    <label>Pro API key <input id="onboardingToken" type="password" autocomplete="off" spellcheck="false" placeholder="13flow_live_..."></label>
    <button id="onboardingConnect" class="onboarding-button primary" type="button">Connect</button>
    <button id="onboardingForget" class="onboarding-button" type="button">Forget</button>
  </section>
  <div id="onboardingStatus" class="onboarding-status">Disconnected</div>
  <section class="onboarding-kpis" id="onboardingKpis">
    <div class="onboarding-kpi"><b>-</b><span>Key</span></div>
    <div class="onboarding-kpi"><b>-</b><span>Scopes</span></div>
    <div class="onboarding-kpi"><b>-</b><span>Per minute</span></div>
    <div class="onboarding-kpi"><b>-</b><span>Workspace</span></div>
  </section>
  <section class="onboarding-grid">
    <section class="onboarding-panel"><h2>Endpoint Checks</h2><div id="onboardingChecks" class="onboarding-list"><p class="onboarding-empty">No diagnostic loaded.</p></div></section>
    <section class="onboarding-panel"><h2>Next Actions</h2><div id="onboardingActions" class="onboarding-list"><p class="onboarding-empty">No diagnostic loaded.</p></div></section>
    <section class="onboarding-panel"><h2>Quick Checks</h2><div id="onboardingQuick" class="onboarding-list"><p class="onboarding-empty">No diagnostic loaded.</p></div></section>
    <section class="onboarding-panel"><h2>Security Boundary</h2><div id="onboardingSecurity" class="onboarding-list"><p class="onboarding-empty">No diagnostic loaded.</p></div></section>
  </section>
</main>
"""
        script = r"""
(() => {
  const TOKEN_KEY = "13flow.pro.onboarding.token";
  const $ = (id) => document.getElementById(id);
  const app = document.querySelector("[data-pro-onboarding-app]");
  if (!app) return;
  const state = {token: sessionStorage.getItem(TOKEN_KEY) || ""};
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const number = (v) => Number.isFinite(Number(v)) ? String(Number(v)) : "-";
  const setStatus = (msg, bad=false) => {
    const node = $("onboardingStatus");
    node.textContent = msg;
    node.style.borderColor = bad ? "rgba(239,106,82,.55)" : "var(--line-soft)";
  };
  async function onboardingApi() {
    if (!state.token) throw new Error("Pro API key required");
    const res = await fetch("/api/pro/v1/onboarding", {headers: {"Authorization": "Bearer " + state.token}});
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || ("HTTP " + res.status));
    return data;
  }
  function renderDiagnostic(payload={}) {
    const key = payload.key || {};
    const diag = payload.diagnostic || {};
    const endpoints = payload.endpoints || {};
    const checks = endpoints.checks || [];
    const security = payload.security || {};
    const truth = payload.truth_boundary || {};
    $("onboardingKpis").innerHTML = [
      ["Key", key.id || "-"],
      ["Scopes", (key.scopes || []).length],
      ["Per minute", key.rate_per_min],
      ["Workspace", diag.workspace_enabled ? "enabled" : "off"],
    ].map(([label, value]) => `<div class="onboarding-kpi"><b>${esc(number(value) === "-" ? value : number(value))}</b><span>${esc(label)}</span></div>`).join("");
    $("onboardingChecks").innerHTML = checks.length ? checks.map((item) => `<article class="onboarding-row">
      <h3>${esc(item.id)}</h3><p><span class="pill">${esc(item.method)}</span><span class="pill">${esc(item.available ? "available" : "missing scope")}</span><span class="pill">${esc(item.required_scope)}</span></p><p class="onboarding-mini">${esc(item.path)}</p>
    </article>`).join("") : '<p class="onboarding-empty">No endpoint checks.</p>';
    $("onboardingActions").innerHTML = (payload.next_actions || []).length ? (payload.next_actions || []).map((item) => `<article class="onboarding-row"><p>${esc(item)}</p></article>`).join("") : '<p class="onboarding-empty">No next action.</p>';
    $("onboardingQuick").innerHTML = (payload.quick_checks || []).length ? (payload.quick_checks || []).map((item) => `<article class="onboarding-row"><p><code>${esc(item)}</code></p></article>`).join("") : '<p class="onboarding-empty">No quick check.</p>';
    $("onboardingSecurity").innerHTML = `<article class="onboarding-row"><h3>Credential policy</h3><p><span class="pill">token_echoed:${esc(String(diag.token_echoed))}</span><span class="pill">url_token:${esc(String(security.token_in_url_allowed))}</span></p><p>${esc(security.browser_storage || "")}</p></article>
      <article class="onboarding-row"><h3>Truth boundary</h3><p>${(truth.not_claimed || []).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p><p>${esc(security.audit || "")}</p></article>`;
    setStatus(`Connected: key ${key.id || "-"} · scopes ${(key.scopes || []).join(", ")} · generated ${(payload.meta || {}).generated_at || "-"}`);
  }
  async function refresh() {
    setStatus("Loading onboarding diagnostic...");
    renderDiagnostic(await onboardingApi());
  }
  $("onboardingToken").value = state.token;
  $("onboardingConnect").addEventListener("click", async () => {
    state.token = $("onboardingToken").value.trim();
    sessionStorage.setItem(TOKEN_KEY, state.token);
    try { await refresh(); } catch (e) { setStatus(e.message, true); }
  });
  $("onboardingForget").addEventListener("click", () => {
    state.token = "";
    sessionStorage.removeItem(TOKEN_KEY);
    $("onboardingToken").value = "";
    renderDiagnostic({});
    setStatus("Disconnected");
  });
  if (state.token) refresh().catch(() => setStatus("Stored tab key could not authenticate.", true));
})();
"""
        return _html_response("Pro Onboarding", body, script=script)

    @app.get("/pro/workspace")
    def static_pro_workspace():
        body = """
<style>
.workspace-app{display:grid;gap:14px}
.workspace-bar{display:grid;grid-template-columns:minmax(220px,1fr) auto auto;gap:8px;align-items:end;border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px}
.workspace-bar label,.workspace-form label{display:grid;gap:5px;color:var(--faint);font-family:var(--mono);font-size:11px;text-transform:uppercase;letter-spacing:.08em}
.workspace-bar input,.workspace-form input,.workspace-form select,.workspace-form textarea{width:100%;border:1px solid var(--line);border-radius:8px;background:var(--panel-2);color:var(--text);font:inherit;padding:10px 11px;letter-spacing:0}
.workspace-form textarea{min-height:72px;resize:vertical}
.workspace-button{border:1px solid var(--line);border-radius:8px;background:var(--panel-2);color:var(--text);font-weight:800;padding:10px 12px;min-height:42px;cursor:pointer}
.workspace-button.primary{background:var(--accent);border-color:var(--accent);color:#06140f}
.workspace-button.warn{border-color:rgba(239,106,82,.45);color:#ffd4cc}
.workspace-button:disabled{opacity:.55;cursor:not-allowed}
.workspace-status{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);color:var(--muted);padding:10px 12px;font-family:var(--mono);font-size:12px;overflow-wrap:anywhere}
.workspace-grid{display:grid;grid-template-columns:minmax(260px,.82fr) minmax(0,1.18fr);gap:12px;align-items:start}
.workspace-stack{display:grid;gap:12px}
.workspace-panel{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:14px;min-width:0}
.workspace-panel h2,.workspace-panel h3{font-size:18px;margin:0 0 10px}
.workspace-kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.workspace-kpi{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:10px;min-width:0}
.workspace-kpi b{display:block;font-family:var(--mono);font-size:18px;line-height:1.1}
.workspace-kpi span{display:block;color:var(--faint);font-size:11px;margin-top:4px}
.workspace-list{display:grid;gap:8px}
.workspace-row{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:10px;display:grid;gap:7px}
.workspace-row.active{border-color:var(--accent)}
.workspace-row-top{display:flex;align-items:center;justify-content:space-between;gap:10px}
.workspace-row h3{font-size:15px;margin:0;overflow-wrap:anywhere}
.workspace-row p{margin:0;color:var(--muted);font-size:13px}
.workspace-actions,.workspace-toolbar{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.workspace-toolbar{justify-content:space-between;margin-bottom:10px}
.workspace-toolbar select,.workspace-toolbar input{border:1px solid var(--line);border-radius:8px;background:var(--panel-2);color:var(--text);font:inherit;padding:10px 11px}
.workspace-toolbar input{width:120px}
.workspace-mini{font-family:var(--mono);font-size:11px;color:var(--faint)}
.workspace-table{display:block;overflow:auto;border-radius:8px}
.workspace-table table{min-width:760px}
.workspace-empty{color:var(--faint);font-size:13px;margin:0}
.workspace-form{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.workspace-form .wide{grid-column:1/-1}
.workspace-form .actions{grid-column:1/-1;margin:0}
.workspace-form-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}
.workspace-form-head h2{margin:0}
.workspace-toggle{display:flex!important;align-items:center;gap:8px;text-transform:none!important;letter-spacing:0!important;font-family:var(--sans)!important;font-size:13px!important;color:var(--muted)!important}
.workspace-toggle input{width:auto!important}
.workspace-detail-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-bottom:10px}
.workspace-detail-grid div{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:10px;min-width:0}
.workspace-detail-grid b{display:block;font-family:var(--mono);font-size:16px;line-height:1.1}
.workspace-detail-grid span{display:block;color:var(--faint);font-size:11px;margin-top:4px}
@media(max-width:980px){.workspace-grid,.workspace-bar{grid-template-columns:1fr}.workspace-kpis{grid-template-columns:1fr 1fr}.workspace-form{grid-template-columns:1fr}}
@media(max-width:700px){.workspace-kpis,.workspace-detail-grid{grid-template-columns:1fr}}
</style>
<section class="doc-hero"><div class="doc-copy"><div class="kicker">Pro workspace</div>
<h1>Workspace Cockpit</h1>
<p class="doc-lede">Saved watchlists, ticker-flow alerts, signal snapshots and recent activity for a scoped Pro API key.</p></div>
<aside class="doc-panel"><h3>Access boundary</h3><p>Browser data loads only after a valid Pro key is entered. The key is kept in tab session storage and is never sent in the URL.</p>
<p class="meta">Required scopes: funds:read workspace:write</p></aside></section>
<main class="workspace-app" data-pro-workspace-app>
  <section class="workspace-bar" aria-label="Pro workspace access">
    <label>API key <input id="workspaceToken" type="password" autocomplete="off" spellcheck="false" placeholder="13flow_live_..."></label>
    <button id="workspaceConnect" class="workspace-button primary" type="button">Connect</button>
    <button id="workspaceForget" class="workspace-button" type="button">Forget</button>
  </section>
  <div id="workspaceStatus" class="workspace-status">Disconnected</div>
  <section class="workspace-kpis" id="workspaceKpis">
    <div class="workspace-kpi"><b>-</b><span>Watchlists</span></div>
    <div class="workspace-kpi"><b>-</b><span>Open alerts</span></div>
    <div class="workspace-kpi"><b>-</b><span>Snapshots</span></div>
    <div class="workspace-kpi"><b>-</b><span>Activity events</span></div>
  </section>
  <section class="workspace-grid">
    <div class="workspace-stack">
      <section class="workspace-panel">
        <h2>Watchlists</h2>
        <div id="workspaceWatchlists" class="workspace-list"><p class="workspace-empty">No data loaded.</p></div>
      </section>
      <section class="workspace-panel">
        <div class="workspace-form-head"><h2 id="workspaceFormTitle">Create Watchlist</h2>
          <button id="workspaceCancelEdit" class="workspace-button" type="button" hidden>New</button>
        </div>
        <form id="workspaceCreate" class="workspace-form">
          <label>Name <input name="name" maxlength="80" required placeholder="Core tech monitor"></label>
          <label>Tickers <input name="tickers" required placeholder="AAPL, MSFT, NVDA"></label>
          <label>Action <select name="action"><option value="">Any</option><option value="alert">Alert</option><option value="watch">Watch</option><option value="monitor">Monitor</option></select></label>
          <label>Min score <input name="min_score" inputmode="decimal" min="0" max="100" placeholder="30"></label>
          <label class="wide">Move filters <input name="move" placeholder="NEW, ADD"></label>
          <label class="workspace-toggle wide"><input name="alert_enabled" type="checkbox" value="1"> Scheduled alerts</label>
          <label class="wide">Alert frequency <select name="alert_frequency"><option value="manual">Manual</option><option value="daily">Daily</option><option value="weekly">Weekly</option></select></label>
          <label class="wide">Notes <textarea name="notes" maxlength="1000"></textarea></label>
          <div class="actions"><button id="workspaceSave" class="workspace-button primary" type="submit">Create</button></div>
        </form>
      </section>
    </div>
    <div class="workspace-stack">
      <section class="workspace-panel">
        <div class="workspace-row-top"><h2 id="workspaceSelectedTitle">Signals</h2><div class="workspace-actions">
          <button id="workspaceSnapshot" class="workspace-button primary" type="button" disabled>Snapshot</button>
          <button id="workspaceReportRefresh" class="workspace-button" type="button">Report</button>
          <button id="workspaceExportJson" class="workspace-button" type="button">Export JSON</button>
          <button id="workspaceExportCsv" class="workspace-button" type="button">Export CSV</button>
          <button id="workspaceRefresh" class="workspace-button" type="button">Refresh</button>
        </div></div>
        <div id="workspaceSignals" class="workspace-table"><p class="workspace-empty">Select a watchlist.</p></div>
      </section>
      <section class="workspace-panel">
        <h2>Changes between snapshots</h2>
        <div id="workspaceReport" class="workspace-list"><p class="workspace-empty">No report loaded.</p></div>
      </section>
      <section class="workspace-panel">
        <div class="workspace-toolbar"><h2>Alerts</h2><div class="workspace-actions">
          <select id="workspaceAlertStatus" aria-label="Alert status"><option value="open">Open</option><option value="acknowledged">Ack</option><option value="dismissed">Dismissed</option><option value="resolved">Resolved</option><option value="invalidated">Invalidated</option><option value="all">All</option></select>
          <input id="workspaceAlertTicker" type="search" inputmode="search" maxlength="12" placeholder="Ticker" aria-label="Ticker filter">
          <input id="workspaceAlertMinSeverity" type="number" inputmode="numeric" min="0" max="100" placeholder="Priority" aria-label="Minimum priority">
          <input id="workspaceAlertMinScore" type="number" inputmode="decimal" min="0" max="100" placeholder="Score" aria-label="Minimum score">
          <select id="workspaceAlertSort" aria-label="Alert sort"><option value="severity">Priority</option><option value="score">Score</option><option value="seen">Seen</option><option value="ticker">Ticker</option></select>
          <button id="workspaceAckAll" class="workspace-button" type="button">Ack visible</button>
          <button id="workspaceDismissAll" class="workspace-button warn" type="button">Dismiss visible</button>
        </div></div>
        <div id="workspaceAlerts" class="workspace-table"><p class="workspace-empty">No alerts loaded.</p></div>
      </section>
      <section class="workspace-panel">
        <h2>Alert Details</h2>
        <div id="workspaceAlertDetail" class="workspace-list"><p class="workspace-empty">Select an alert.</p></div>
      </section>
      <section class="workspace-panel">
        <h2>History</h2>
        <div id="workspaceHistory" class="workspace-table"><p class="workspace-empty">No history loaded.</p></div>
      </section>
      <section class="workspace-panel">
        <h2>Activity</h2>
        <div id="workspaceActivity" class="workspace-list"><p class="workspace-empty">No activity loaded.</p></div>
      </section>
    </div>
  </section>
</main>
"""
        script = r"""
(() => {
  const TOKEN_KEY = "13flow.pro.workspace.token";
  const $ = (id) => document.getElementById(id);
  const app = document.querySelector("[data-pro-workspace-app]");
  if (!app) return;
  const state = {token: sessionStorage.getItem(TOKEN_KEY) || "", selectedId: "", editingId: "", selectedAlertId: "", watchlists: [], alerts: [], allAlerts: [], alertSummary: {}, alertStatus: "open", alertTicker: "", alertMinSeverity: "", alertMinScore: "", alertSort: "severity"};
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const setStatus = (msg, bad=false) => {
    const node = $("workspaceStatus");
    node.textContent = msg;
    node.style.borderColor = bad ? "rgba(239,106,82,.55)" : "var(--line-soft)";
  };
  const number = (v) => Number.isFinite(Number(v)) ? String(Number(v)) : "-";
  async function api(path, options={}) {
    if (!state.token) throw new Error("API key required");
    const headers = Object.assign({"Authorization": "Bearer " + state.token}, options.headers || {});
    if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    const res = await fetch("/api/pro/v1" + path, Object.assign({}, options, {headers}));
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || ("HTTP " + res.status));
    return data;
  }
  function renderKpis(summary={}) {
    const alerts = (summary.alerts || {}).by_status || {};
    $("workspaceKpis").innerHTML = [
      ["Watchlists", summary.watchlists],
      ["Open alerts", alerts.open],
      ["Snapshots", summary.signal_snapshots],
      ["Activity events", summary.activity_events],
    ].map(([label, value]) => `<div class="workspace-kpi"><b>${esc(number(value))}</b><span>${esc(label)}</span></div>`).join("");
  }
  function renderWatchlists(items=[]) {
    state.watchlists = items;
    if (!items.length) {
      state.selectedId = "";
      $("workspaceWatchlists").innerHTML = '<p class="workspace-empty">No saved watchlist.</p>';
      $("workspaceSnapshot").disabled = true;
      if (state.editingId) resetForm();
      return;
    }
    if (!items.some((w) => w.id === state.selectedId)) state.selectedId = items[0].id;
    if (state.editingId && !items.some((w) => w.id === state.editingId)) resetForm();
    $("workspaceSnapshot").disabled = !state.selectedId;
    $("workspaceWatchlists").innerHTML = items.map((w) => {
      const active = w.id === state.selectedId ? " active" : "";
      const filters = w.filters || {};
      const chips = []
        .concat((filters.action || []).map((x) => "action:" + x))
        .concat((filters.move || []).map((x) => "move:" + x));
      if (filters.min_score !== null && filters.min_score !== undefined) chips.push("score>=" + filters.min_score);
      const policy = w.alert_policy || {};
      chips.push(policy.enabled ? ("alerts:" + (policy.frequency || "daily")) : "alerts:manual");
      return `<article class="workspace-row${active}" data-watchlist-id="${esc(w.id)}">
        <div class="workspace-row-top"><h3>${esc(w.name)}</h3><span class="workspace-mini">${esc(w.tickers.length)} tickers</span></div>
        <p>${esc(w.tickers.join(", "))}</p>
        <p>${chips.length ? chips.map((x) => `<span class="pill">${esc(x)}</span>`).join("") : '<span class="pill">no filters</span>'}</p>
        <div class="workspace-actions">
          <button class="workspace-button" type="button" data-action="select" data-id="${esc(w.id)}">Open</button>
          <button class="workspace-button" type="button" data-action="edit" data-id="${esc(w.id)}">Edit</button>
          <button class="workspace-button primary" type="button" data-action="snapshot" data-id="${esc(w.id)}">Snapshot</button>
          <button class="workspace-button warn" type="button" data-action="delete" data-id="${esc(w.id)}">Delete</button>
        </div>
      </article>`;
    }).join("");
  }
  function renderSignals(payload) {
    const signals = payload || {};
    const items = signals.items || [];
    const meta = signals.metadata || {};
    const selected = state.watchlists.find((w) => w.id === state.selectedId);
    $("workspaceSelectedTitle").textContent = selected ? "Signals · " + selected.name : "Signals";
    if (!items.length) {
      $("workspaceSignals").innerHTML = '<p class="workspace-empty">No matching signal.</p>';
      return;
    }
    $("workspaceSignals").innerHTML = `<table><thead><tr><th>Ticker</th><th>Action</th><th>Score</th><th>Move</th><th>Triggers</th></tr></thead><tbody>${items.map((item) => {
      const triggers = (item.triggers || []).slice(0, 3).map((t) => t.code || t.detail).join(", ");
      const moves = (item.movement_codes || []).join(", ");
      const score = ((item.score || {}).score ?? "-");
      return `<tr><td><a href="/stocks/${esc(item.ticker)}">${esc(item.ticker)}</a></td><td><span class="pill">${esc(item.action)}</span></td><td class="num">${esc(score)}</td><td>${esc(moves)}</td><td>${esc(triggers)}</td></tr>`;
    }).join("")}</tbody></table><p class="workspace-mini">returned=${esc(meta.returned_count || items.length)} filtered=${esc(meta.filtered_count || items.length)}</p>`;
  }
  function alertScore(alert) {
    const score = (alert.reason || {}).score;
    return Number.isFinite(Number(score)) ? Number(score) : -1;
  }
  function alertScoreLabel(alert) {
    const score = (alert.reason || {}).score;
    return Number.isFinite(Number(score)) ? String(Number(score)) : "-";
  }
  function alertSeverity(alert) {
    return Number.isFinite(Number(alert.severity)) ? Number(alert.severity) : -1;
  }
  function visibleAlerts(items=[]) {
    const ticker = state.alertTicker.trim().toUpperCase();
    const minSeverity = state.alertMinSeverity === "" ? null : Number(state.alertMinSeverity);
    const minScore = state.alertMinScore === "" ? null : Number(state.alertMinScore);
    const filtered = items.filter((alert) => {
      if (ticker && !String(alert.ticker || "").toUpperCase().includes(ticker)) return false;
      if (minSeverity !== null && alertSeverity(alert) < minSeverity) return false;
      if (minScore !== null && alertScore(alert) < minScore) return false;
      return true;
    });
    return filtered.sort((a, b) => {
      if (state.alertSort === "score") return alertScore(b) - alertScore(a) || alertSeverity(b) - alertSeverity(a);
      if (state.alertSort === "seen") return String(b.last_seen_at || "").localeCompare(String(a.last_seen_at || ""));
      if (state.alertSort === "ticker") return String(a.ticker || "").localeCompare(String(b.ticker || ""));
      return alertSeverity(b) - alertSeverity(a) || alertScore(b) - alertScore(a);
    });
  }
  function renderAlerts(items=[], summary={}) {
    state.allAlerts = items;
    state.alertSummary = summary || {};
    const visible = visibleAlerts(items);
    state.alerts = visible;
    if (!visible.some((a) => a.id === state.selectedAlertId)) state.selectedAlertId = visible[0]?.id || "";
    const byStatus = summary.by_status || {};
    if (!visible.length) {
      $("workspaceAlerts").innerHTML = `<p class="workspace-empty">No ${esc(state.alertStatus)} alert matches the current filters.</p>`;
      renderAlertDetail(null);
      return;
    }
    $("workspaceAlerts").innerHTML = `<p class="workspace-mini">showing=${esc(number(visible.length))}/${esc(number(items.length))} open=${esc(number(byStatus.open))} ack=${esc(number(byStatus.acknowledged))} dismissed=${esc(number(byStatus.dismissed))}</p>
      <table><thead><tr><th>Ticker</th><th>Priority</th><th>Score</th><th>Status</th><th>Action</th><th>Seen</th><th></th></tr></thead><tbody>${visible.map((a) => `<tr>
      <td><a href="/stocks/${esc(a.ticker)}">${esc(a.ticker)}</a></td><td class="num">${esc(a.severity)}</td><td class="num">${esc(alertScoreLabel(a))}</td><td><span class="pill">${esc(a.status)}</span></td><td>${esc(a.action)}</td><td class="workspace-mini">${esc(a.last_seen_at)}</td>
      <td><div class="workspace-actions">
        <button class="workspace-button primary" type="button" data-alert-detail="${esc(a.id)}">Details</button>
        ${["resolved", "invalidated"].includes(a.status) ? "" : `
        <button class="workspace-button" type="button" data-alert="${esc(a.id)}" data-status="acknowledged">Ack</button>
        <button class="workspace-button warn" type="button" data-alert="${esc(a.id)}" data-status="dismissed">Dismiss</button>
        <button class="workspace-button" type="button" data-alert="${esc(a.id)}" data-status="open">Reopen</button>`}
      </div></td>
    </tr>`).join("")}</tbody></table>`;
    renderAlertDetail(state.alerts.find((a) => a.id === state.selectedAlertId) || visible[0]);
  }
  function renderAlertDetail(alert) {
    if (!alert) {
      $("workspaceAlertDetail").innerHTML = '<p class="workspace-empty">Select an alert.</p>';
      return;
    }
    const reason = alert.reason || {};
    const lifecycle = reason.lifecycle || {};
    const summary = reason.movement_summary || {};
    const triggers = reason.triggers || [];
    const moves = reason.movement_codes || [];
    $("workspaceAlertDetail").innerHTML = `<div class="workspace-detail-grid">
      <div><b>${esc(alert.ticker)}</b><span>Ticker</span></div>
      <div><b>${esc(reason.score ?? "-")}</b><span>Score</span></div>
      <div><b>${esc(alert.severity)}</b><span>Priority</span></div>
      <div><b>${esc(reason.confidence || "-")}</b><span>Confidence</span></div>
    </div>
    <p><span class="pill">${esc(lifecycle.state || "active")}</span> ${esc(lifecycle.detail || "")}</p>
    ${lifecycle.changed_at ? `<p class="workspace-mini">Updated ${esc(lifecycle.changed_at)}</p>` : ""}
    <p>${sourceLinks(reason.sources || [])}</p>
    <p>${moves.map((x) => `<span class="pill">${esc(x)}</span>`).join("") || '<span class="pill">no move code</span>'}</p>
    <p class="workspace-mini">holders=${esc(number(summary.holder_count))} buyers=${esc(number(summary.buyers_count))} sellers=${esc(number(summary.sellers_count))} new=${esc(number(summary.new_positions))} exits=${esc(number(summary.exits))}</p>
    <div class="workspace-list">${triggers.length ? triggers.map((t) => `<article class="workspace-row"><h3>${esc(t.code || t.severity || "trigger")}</h3><p>${esc(t.detail || "")}</p><p><span class="pill">${esc(t.severity || "-")}</span></p></article>`).join("") : '<p class="workspace-empty">No trigger detail.</p>'}</div>
    <p class="workspace-mini">watchlist=${esc(alert.watchlist_id)} snapshot=${esc(alert.snapshot_id)} latest_13f=${esc(reason.latest_13f_quarter || "-")}</p>`;
  }
  function renderActivity(items=[]) {
    $("workspaceActivity").innerHTML = items.length ? items.map((e) => `<article class="workspace-row">
      <div class="workspace-row-top"><h3>${esc(e.title)}</h3><span class="workspace-mini">${esc(e.created_at)}</span></div>
      <p><span class="pill">${esc(e.event_type)}</span> ${esc(e.entity_type)} ${esc(e.entity_id)}</p>
    </article>`).join("") : '<p class="workspace-empty">No recent activity.</p>';
  }
  function renderHistory(items=[]) {
    if (!items.length) {
      $("workspaceHistory").innerHTML = '<p class="workspace-empty">No snapshot history.</p>';
      return;
    }
    $("workspaceHistory").innerHTML = `<table><thead><tr><th>Created</th><th>Tickers</th><th>Alerts</th><th>Watch</th></tr></thead><tbody>${items.map((s) => {
      const summary = s.summary || {};
      return `<tr><td class="workspace-mini">${esc(s.created_at)}</td><td>${esc((s.tickers || []).join(", "))}</td><td class="num">${esc(number(summary.alerts))}</td><td class="num">${esc(number(summary.watch))}</td></tr>`;
    }).join("")}</tbody></table>`;
  }
  function sourceLinks(sources=[]) {
    return sources.filter((source) => /^[0-9]{1,10}$/.test(String(source.cik || "")) && /^[0-9]{10}-[0-9]{2}-[0-9]{6}$/.test(String(source.accession || ""))).map((source) => {
      const url = `https://www.sec.gov/Archives/edgar/data/${Number(source.cik)}/${source.accession.replaceAll("-", "")}/`;
      return `<a href="${url}" target="_blank" rel="noopener noreferrer">SEC ${esc(source.accession)}</a>`;
    }).join(" · ");
  }
  function snapshotTime(value) {
    const date = new Date(value);
    if (!value || !Number.isFinite(date.getTime())) return "Unavailable";
    const label = date.toLocaleString(undefined, {year:"numeric", month:"short", day:"numeric", hour:"2-digit", minute:"2-digit", timeZoneName:"short"});
    return `<time datetime="${esc(value)}" title="${esc(value)}">${esc(label)}</time>`;
  }
  function renderWorkspaceReport(payload={}) {
    const reports = payload.watchlists || [];
    if (!reports.length) {
      $("workspaceReport").innerHTML = '<p class="workspace-empty">No report available.</p>';
      return;
    }
    const summary = (payload.executive_summary || []).map((line) => `<p>${esc(line)}</p>`).join("");
    const sections = reports.slice(0, 5).map((entry) => {
      const watchlist = entry.watchlist || {};
      const delta = entry.delta || {};
      const lines = (entry.summary_lines || []).map((line) => `<p>${esc(line)}</p>`).join("");
      const alerts = (entry.top_alerts || []).slice(0, 3).map((a) => `<span class="pill">${esc(a.ticker)} ${esc(a.action)} p${esc(a.severity)}</span>`).join("") || '<span class="pill">no alert</span>';
      const signals = (entry.top_signals || []).slice(0, 5).map((s) => `<span class="pill">${esc(s.ticker)} ${esc(s.action)} ${esc(s.score ?? "-")}</span>`).join("") || '<span class="pill">no signal</span>';
      const events = delta.events || [];
      const changes = events.map((event) => {
        const before = event.before;
        const after = event.after;
        const describe = (value) => value ? `${esc(value.action || "Unavailable")} · score ${esc(value.score ?? "Unavailable")}` : (event.state === "baseline" ? "No earlier snapshot" : event.state === "unavailable" ? "No comparable observation" : "Outside filtered list");
        return `<article class="workspace-row">
          <h4>${esc(event.ticker)} <span class="pill">${esc(event.state)}</span></h4>
          <p>${describe(before)} → ${describe(after)}</p>
          ${(event.reasons || []).map((reason) => `<p>${esc(reason)}</p>`).join("")}
          ${(event.sources_before || []).length ? `<p class="workspace-mini">Previous sources: ${sourceLinks(event.sources_before)}</p>` : ""}
          ${(event.sources_after || []).length ? `<p class="workspace-mini">Current sources: ${sourceLinks(event.sources_after)}</p>` : ""}
        </article>`;
      }).join("");
      return `<article class="workspace-row">
        <div class="workspace-row-top"><h3>${esc(watchlist.name || "Watchlist")}</h3><span class="workspace-mini">${esc((watchlist.tickers || []).length)} tickers</span></div>
        ${lines}
        <p class="workspace-mini">${delta.baseline_created_at ? `Compared with ${snapshotTime(delta.baseline_created_at)}` : "First snapshot establishes the baseline"}${entry.latest_snapshot ? ` · latest ${snapshotTime(entry.latest_snapshot.created_at)}` : ""}</p>
        ${changes ? `<details open><summary>${esc(events.length)} observed change(s)</summary>${changes}</details>` : `<p>${entry.previous_snapshot ? "No observed change between the saved snapshots." : "Save two snapshots to compare changes."}</p>`}
        <p><span class="pill">added:${esc((delta.added_tickers || []).length)}</span><span class="pill">removed:${esc((delta.removed_tickers || []).length)}</span><span class="pill">action changes:${esc((delta.changed_actions || []).length)}</span></p>
        <p>${alerts}</p>
        <p>${signals}</p>
      </article>`;
    }).join("");
    $("workspaceReport").innerHTML = `<article class="workspace-row"><h3>Executive Summary</h3>${summary}</article>${sections}`;
  }
  async function loadWorkspaceReport() {
    const path = state.selectedId ? `/workspace/report?watchlist_id=${encodeURIComponent(state.selectedId)}` : "/workspace/report";
    const report = await api(path);
    renderWorkspaceReport(report);
  }
  async function loadSelected() {
    if (!state.selectedId) {
      renderSignals({items: []});
      renderHistory([]);
      await loadWorkspaceReport();
      return;
    }
    const signals = await api(`/workspace/watchlists/${state.selectedId}/signals`);
    renderSignals(signals.signals);
    const history = await api(`/workspace/watchlists/${state.selectedId}/signals/history?limit=10`);
    renderHistory(history.history || []);
    await loadWorkspaceReport();
  }
  async function refreshAll() {
    setStatus("Loading workspace...");
    const status = await api("/status");
    const overview = await api("/workspace/overview");
    const alerts = await api(`/workspace/alerts?status=${encodeURIComponent(state.alertStatus)}&limit=50`);
    renderKpis(overview.summary || {});
    renderWatchlists(overview.watchlists || []);
    renderAlerts(alerts.alerts || [], alerts.summary || {});
    renderActivity(overview.recent_activity || []);
    await loadSelected();
    const limits = status.workspace_limits || {};
    setStatus(`Connected: key ${status.key.id} · ${status.key.tier} · watchlists ${overview.summary.watchlists || 0}/${limits.max_watchlists_per_key || "-"}`);
  }
  async function snapshot(id) {
    state.selectedId = id || state.selectedId;
    if (!state.selectedId) return;
    setStatus("Creating snapshot...");
    await api(`/workspace/watchlists/${state.selectedId}/signals/snapshot`, {method: "POST"});
    await refreshAll();
  }
  async function downloadWorkspaceExport(format) {
    if (!state.token) throw new Error("API key required");
    const safeFormat = format === "csv" ? "csv" : "json";
    const res = await fetch(`/api/pro/v1/workspace/export?format=${safeFormat}`, {
      headers: {"Authorization": "Bearer " + state.token},
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.error || data.detail || ("HTTP " + res.status));
    }
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `13flow-workspace-export.${safeFormat}`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    setStatus(`Workspace export downloaded: ${safeFormat.toUpperCase()}`);
  }
  async function deleteWatchlist(id) {
    const item = state.watchlists.find((w) => w.id === id);
    if (item && !window.confirm(`Delete watchlist "${item.name}"?`)) return;
    await api(`/workspace/watchlists/${id}/delete`, {method: "POST"});
    if (state.selectedId === id) state.selectedId = "";
    if (state.editingId === id) resetForm();
    await refreshAll();
  }
  function resetForm() {
    state.editingId = "";
    $("workspaceCreate").reset();
    $("workspaceFormTitle").textContent = "Create Watchlist";
    $("workspaceSave").textContent = "Create";
    $("workspaceCancelEdit").hidden = true;
  }
  function splitValues(raw) {
    return String(raw || "").split(/[\s,;]+/).map((x) => x.trim()).filter(Boolean);
  }
  function field(form, name) {
    return form.elements.namedItem(name);
  }
  function watchlistPayloadFromForm(form) {
    const data = new FormData(form);
    const filters = {};
    const action = String(data.get("action") || "").trim();
    const minScoreRaw = String(data.get("min_score") || "").trim();
    const move = splitValues(data.get("move"));
    if (action) filters.action = [action];
    if (minScoreRaw) {
      const minScore = Number(minScoreRaw);
      if (!Number.isFinite(minScore) || minScore < 0 || minScore > 100) {
        throw new Error("Min score must be between 0 and 100");
      }
      filters.min_score = minScore;
    }
    if (move.length) filters.move = move;
    const alertEnabled = Boolean(data.get("alert_enabled"));
    const alertFrequency = String(data.get("alert_frequency") || "manual").trim().toLowerCase();
    if (alertEnabled && !["daily", "weekly"].includes(alertFrequency)) {
      throw new Error("Scheduled alerts require daily or weekly frequency");
    }
    return {
      name: String(data.get("name") || "").trim(),
      tickers: splitValues(data.get("tickers")),
      filters,
      alert_policy: {enabled: alertEnabled, frequency: alertEnabled ? alertFrequency : "manual"},
      notes: String(data.get("notes") || "").trim(),
    };
  }
  function editWatchlist(id) {
    const item = state.watchlists.find((w) => w.id === id);
    if (!item) return;
    const form = $("workspaceCreate");
    const filters = item.filters || {};
    const policy = item.alert_policy || {};
    state.editingId = id;
    field(form, "name").value = item.name || "";
    field(form, "tickers").value = (item.tickers || []).join(", ");
    field(form, "action").value = (filters.action || [])[0] || "";
    field(form, "min_score").value = filters.min_score ?? "";
    field(form, "move").value = (filters.move || []).join(", ");
    field(form, "alert_enabled").checked = Boolean(policy.enabled);
    field(form, "alert_frequency").value = policy.frequency || "manual";
    field(form, "notes").value = item.notes || "";
    $("workspaceFormTitle").textContent = "Edit Watchlist";
    $("workspaceSave").textContent = "Save changes";
    $("workspaceCancelEdit").hidden = false;
    setStatus(`Editing: ${item.name}`);
  }
  $("workspaceToken").value = state.token;
  $("workspaceConnect").addEventListener("click", async () => {
    state.token = $("workspaceToken").value.trim();
    sessionStorage.setItem(TOKEN_KEY, state.token);
    try { await refreshAll(); } catch (e) { setStatus(e.message, true); }
  });
  $("workspaceForget").addEventListener("click", () => {
    state.token = "";
    state.selectedId = "";
    sessionStorage.removeItem(TOKEN_KEY);
    $("workspaceToken").value = "";
    resetForm();
    renderKpis({});
    renderWatchlists([]);
    renderSignals({items: []});
    renderAlerts([]);
    renderAlertDetail(null);
    renderWorkspaceReport({});
    renderActivity([]);
    renderHistory([]);
    setStatus("Disconnected");
  });
  $("workspaceRefresh").addEventListener("click", () => refreshAll().catch((e) => setStatus(e.message, true)));
  $("workspaceSnapshot").addEventListener("click", () => snapshot().catch((e) => setStatus(e.message, true)));
  $("workspaceReportRefresh").addEventListener("click", () => loadWorkspaceReport().catch((e) => setStatus(e.message, true)));
  $("workspaceExportJson").addEventListener("click", () => downloadWorkspaceExport("json").catch((e) => setStatus(e.message, true)));
  $("workspaceExportCsv").addEventListener("click", () => downloadWorkspaceExport("csv").catch((e) => setStatus(e.message, true)));
  $("workspaceCancelEdit").addEventListener("click", resetForm);
  $("workspaceAlertStatus").addEventListener("change", (event) => {
    state.alertStatus = event.target.value;
    refreshAll().catch((e) => setStatus(e.message, true));
  });
  function refreshAlertFilters() {
    state.alertTicker = $("workspaceAlertTicker").value.trim();
    state.alertMinSeverity = $("workspaceAlertMinSeverity").value.trim();
    state.alertMinScore = $("workspaceAlertMinScore").value.trim();
    state.alertSort = $("workspaceAlertSort").value;
    renderAlerts(state.allAlerts, state.alertSummary);
  }
  $("workspaceAlertTicker").addEventListener("input", refreshAlertFilters);
  $("workspaceAlertMinSeverity").addEventListener("input", refreshAlertFilters);
  $("workspaceAlertMinScore").addEventListener("input", refreshAlertFilters);
  $("workspaceAlertSort").addEventListener("change", refreshAlertFilters);
  async function updateVisibleAlerts(status) {
    const ids = state.alerts.filter((a) => !["resolved", "invalidated"].includes(a.status)).map((a) => a.id).filter(Boolean).slice(0, 50);
    if (!ids.length) return;
    setStatus(`Updating ${ids.length} alert(s)...`);
    for (const id of ids) {
      await api(`/workspace/alerts/${id}`, {method: "PATCH", body: JSON.stringify({status})});
    }
    await refreshAll();
  }
  $("workspaceAckAll").addEventListener("click", () => updateVisibleAlerts("acknowledged").catch((e) => setStatus(e.message, true)));
  $("workspaceDismissAll").addEventListener("click", () => updateVisibleAlerts("dismissed").catch((e) => setStatus(e.message, true)));
  $("workspaceCreate").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const payload = watchlistPayloadFromForm(event.currentTarget);
      if (state.editingId) {
        const updated = await api(`/workspace/watchlists/${state.editingId}`, {method: "PUT", body: JSON.stringify(payload)});
        state.selectedId = updated.watchlist.id;
      } else {
        const created = await api("/workspace/watchlists", {method: "POST", body: JSON.stringify(payload)});
        state.selectedId = created.watchlist.id;
      }
      resetForm();
      await refreshAll();
    } catch (e) { setStatus(e.message, true); }
  });
  app.addEventListener("click", async (event) => {
    const button = event.target.closest("button");
    if (!button) return;
    try {
      if (button.dataset.action === "select") {
        state.selectedId = button.dataset.id;
        renderWatchlists(state.watchlists);
        await loadSelected();
      }
      if (button.dataset.action === "edit") editWatchlist(button.dataset.id);
      if (button.dataset.action === "snapshot") await snapshot(button.dataset.id);
      if (button.dataset.action === "delete") await deleteWatchlist(button.dataset.id);
      if (button.dataset.alertDetail) {
        state.selectedAlertId = button.dataset.alertDetail;
        renderAlertDetail(state.alerts.find((a) => a.id === state.selectedAlertId));
      }
      if (button.dataset.alert) {
        await api(`/workspace/alerts/${button.dataset.alert}`, {method: "PATCH", body: JSON.stringify({status: button.dataset.status})});
        await refreshAll();
      }
    } catch (e) { setStatus(e.message, true); }
  });
  if (state.token) refreshAll().catch(() => setStatus("Stored tab key could not authenticate.", true));
})();
"""
        return _html_response("Pro Workspace", body, script=script)

    def _admin_login_response(error: str = "") -> Response:
        csrf = _admin_csrf_token()
        user = _admin_auth_user()
        totp = _admin_totp_required()
        error_html = (
            f'<div class="admin-login-error">{html_escape(error)}</div>'
            if error else ""
        )
        totp_field = (
            '<label>Authenticator code <input name="totp" inputmode="numeric" '
            'autocomplete="one-time-code" pattern="[0-9]{6}" maxlength="6" required></label>'
            if totp else ""
        )
        html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin Login · 13FLOW</title>
<style>
body{{margin:0;background:#06110c;color:#e9f7ef;font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;min-height:100vh;display:grid;place-items:center;padding:20px}}
.admin-login{{width:min(420px,100%);border:1px solid rgba(116,156,132,.28);border-radius:8px;background:#102219;padding:18px;box-shadow:0 18px 60px rgba(0,0,0,.32)}}
h1{{font-size:24px;margin:0 0 6px}}p{{margin:0 0 14px;color:#a9bdb1;font-size:14px;line-height:1.45}}
form{{display:grid;gap:12px}}label{{display:grid;gap:5px;font-size:13px;color:#b8cfc1}}
input{{box-sizing:border-box;width:100%;border:1px solid rgba(116,156,132,.35);border-radius:8px;background:#08140f;color:#effbf3;padding:11px;font:inherit}}
button{{border:0;border-radius:8px;background:#20c48d;color:#04120c;padding:11px 14px;font-weight:750;cursor:pointer}}
.admin-login-error{{border:1px solid rgba(239,106,82,.55);border-radius:8px;background:rgba(239,106,82,.08);color:#ffd6cc;padding:10px;margin-bottom:12px;font-size:13px}}
.meta{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:#7f9a89;font-size:11px;margin-top:12px}}
</style></head><body>
<main class="admin-login">
<h1>13FLOW Admin</h1>
<p>Sign in with the server-side admin account. API mutations still require a scoped admin API key inside the panel.</p>
{error_html}
<form method="post" action="/pro/admin/login" autocomplete="off">
<input type="hidden" name="csrf" value="{html_escape(csrf, quote=True)}">
<label>Email <input name="username" type="email" autocomplete="username" value="{html_escape(user, quote=True)}" required></label>
<label>Password <input name="password" type="password" autocomplete="current-password" required></label>
{totp_field}
<button type="submit">Sign in</button>
</form>
<p class="meta">session={_admin_session_seconds()}s · totp_required={str(totp).lower()}</p>
</main></body></html>"""
        resp = Response(html, mimetype="text/html; charset=utf-8")
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        return resp

    @app.get("/pro/admin/login")
    def static_pro_admin_login():
        if not _admin_auth_configured():
            abort(404)
        if _admin_session_active():
            return redirect(url_for("static_pro_admin"))
        return _admin_login_response()

    @app.post("/pro/admin/login")
    def static_pro_admin_login_post():
        if not _admin_auth_configured():
            abort(404)
        ip = client_ip()
        if _admin_login_blocked(ip):
            app.logger.warning("admin_login_blocked ip=%s", ip)
            return _admin_login_response("Too many failed attempts. Try again later."), 429
        csrf = request.form.get("csrf", "")
        if not csrf or not hmac.compare_digest(csrf, session.get("admin_csrf", "")):
            _admin_record_login_failure(ip)
            app.logger.warning("admin_login_failed reason=csrf ip=%s", ip)
            return _admin_login_response("Session expired. Try again."), 400
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        totp = request.form.get("totp", "").strip()
        if (
            not hmac.compare_digest(username, _admin_auth_user())
            or not _admin_verify_password(password)
            or not _admin_verify_totp(totp)
        ):
            _admin_record_login_failure(ip)
            app.logger.warning("admin_login_failed user=%s ip=%s", username or "-", ip)
            return _admin_login_response("Invalid admin credentials."), 401
        session.clear()
        session["admin_user"] = _admin_auth_user()
        session["admin_login_at"] = int(time.time())
        session["admin_last_seen"] = int(time.time())
        session["admin_csrf"] = secrets.token_urlsafe(32)
        _admin_clear_login_failures(ip)
        app.logger.info("admin_login_ok user=%s ip=%s", _admin_auth_user(), ip)
        return redirect(url_for("static_pro_admin"))

    @app.post("/pro/admin/logout")
    def static_pro_admin_logout():
        user = session.get("admin_user", "-")
        session.clear()
        app.logger.info("admin_logout user=%s ip=%s", user, client_ip())
        return redirect(url_for("static_pro_admin_login"))

    @app.get("/pro/admin")
    @admin_panel_required
    def static_pro_admin():
        body = """
<style>
.admin-app{display:grid;gap:10px}
.admin-bar{display:grid;grid-template-columns:minmax(260px,1fr) auto auto auto;gap:8px;align-items:end;border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:10px}
.admin-panel{border:1px solid var(--line);border-radius:8px;background:var(--panel);padding:10px;min-width:0}
.admin-panel h2,.admin-panel h3{font-size:15px;margin:0 0 8px}
.admin-kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.admin-kpi{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:10px;min-width:0}
.admin-kpi b{display:block;font-family:var(--mono);font-size:18px;line-height:1.1}
.admin-kpi span{display:block;color:var(--faint);font-size:11px;margin-top:4px}
.admin-grid{display:grid;grid-template-columns:1.05fr 1fr;gap:10px}
.admin-list{display:grid;gap:8px}
.admin-row{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel-2);padding:8px;display:grid;gap:6px}
.admin-row-top{display:flex;align-items:center;justify-content:space-between;gap:10px}
.admin-row h3{font-size:13px;margin:0;overflow-wrap:anywhere}
.admin-row p{margin:0;color:var(--muted);font-size:12px}
.admin-status{border:1px solid var(--line-soft);border-radius:8px;background:var(--panel);padding:10px;color:var(--muted);font-size:13px}
.admin-button{border:1px solid var(--line);border-radius:8px;background:var(--panel-2);color:var(--text);padding:8px 10px;font:inherit;cursor:pointer}
.admin-button.primary{background:var(--accent);color:#05120d;border-color:transparent}
.admin-button.danger{border-color:rgba(239,106,82,.45);color:#ffb09f}
.admin-form{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.admin-form label{display:grid;gap:4px;font-size:12px;color:var(--muted)}
.admin-form input,.admin-form select{width:100%;box-sizing:border-box}
.admin-token-once{border-color:rgba(255,197,92,.55);background:rgba(255,197,92,.08);color:var(--text);overflow-wrap:anywhere}
.admin-mini{font-family:var(--mono);font-size:11px;color:var(--faint)}
.admin-empty{color:var(--faint);font-size:13px;margin:0}
.admin-secondary{display:none}
@media(max-width:900px){.admin-bar,.admin-grid{grid-template-columns:1fr}.admin-kpis{grid-template-columns:1fr 1fr}}
@media(max-width:640px){.admin-kpis{grid-template-columns:1fr}}
</style>
<section class="doc-hero"><div class="doc-copy"><div class="kicker">Pro admin</div>
<h1>Admin Console</h1>
<p class="doc-lede">Compact control plane for status, actionable errors and Pro API key lifecycle.</p></div>
<aside class="doc-panel"><h3>Locked surface</h3><p>Server-side admin session protects this page. Mutations require an API key with admin:write.</p></aside></section>
<main class="admin-app" data-pro-admin-app>
  <section class="admin-bar" aria-label="Pro admin access">
    <label>Admin API key <input id="adminToken" type="password" autocomplete="off" spellcheck="false" placeholder="13flow_live_... with admin:read or admin:write"></label>
    <button id="adminConnect" class="admin-button primary" type="button">Connect</button>
    <button id="adminForget" class="admin-button" type="button">Forget</button>
    <button id="adminLogout" class="admin-button" type="button">Logout</button>
  </section>
  <div id="adminStatus" class="admin-status">Disconnected</div>
  <section class="admin-kpis" id="adminKpis">
    <div class="admin-kpi"><b>-</b><span>Active keys</span></div>
    <div class="admin-kpi"><b>-</b><span>Rotation due</span></div>
    <div class="admin-kpi"><b>-</b><span>Open alerts</span></div>
    <div class="admin-kpi"><b>-</b><span>Server errors</span></div>
  </section>
  <section class="admin-grid">
    <section class="admin-panel"><h2>Priority</h2><div id="adminOps" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel"><h2>Errors</h2><div id="adminAudit" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel"><h2>API Keys</h2><div id="adminKeys" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel"><h2>Create API key</h2>
      <form id="adminCreateKey" class="admin-form">
        <label>Label <input name="label" required maxlength="120" placeholder="Acme pilot"></label>
        <label>Email <input name="contact_email" type="email" required maxlength="200" placeholder="ops@example.com"></label>
        <label>Scopes <select name="scopes"><option value="funds:read,quality:read,workspace:write">funds + quality + workspace</option><option value="funds:read,quality:read">funds + quality</option><option value="funds:read">funds only</option></select></label>
        <label>Expires days <input name="expires_days" type="number" min="1" max="365" value="30"></label>
        <label>Rotation days <input name="rotation_days" type="number" min="1" max="365" value="21"></label>
        <label>Rate/day <input name="rate_per_day" type="number" min="1" max="1000000" value="10000"></label>
        <button class="admin-button primary" type="submit">Create key</button>
      </form>
      <div id="adminCreatedToken" class="admin-status admin-token-once" hidden></div>
    </section>
    <section class="admin-panel admin-secondary"><h2>Release Readiness</h2><div id="adminRelease" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel admin-secondary"><h2>Workspace</h2><div id="adminWorkspace" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel admin-secondary"><h2>External Checks</h2><div id="adminExternal" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel admin-secondary"><h2>Pilot Fulfillment</h2><div id="adminPilot" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel admin-secondary"><h2>Buyer Handoff</h2><div id="adminHandoff" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel admin-secondary"><h2>Pilot Closeout</h2><div id="adminCloseout" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel admin-secondary"><h2>Pilot Renewal</h2><div id="adminRenewal" class="admin-list"><p class="admin-empty">No data loaded.</p></div></section>
    <section class="admin-panel admin-secondary"><h2>Pilot Request Assist</h2><div id="adminRequestAssist" class="admin-list"><p class="admin-empty">No data loaded.</p></div><textarea id="adminRequestNote" class="admin-status" spellcheck="false" rows="9"></textarea><p><button id="adminReviewRequest" class="admin-button primary" type="button">Review request</button></p></section>
  </section>
</main>
"""
        script = r"""
(() => {
  const TOKEN_KEY = "13flow.pro.admin.token";
  const $ = (id) => document.getElementById(id);
  const app = document.querySelector("[data-pro-admin-app]");
  if (!app) return;
  const ADMIN_PATHS = [
    "/admin/health",
    "/admin/ops",
    "/admin/pilot-fulfillment",
    "/admin/buyer-handoff",
    "/admin/release-readiness",
    "/admin/pilot-closeout",
    "/admin/pilot-renewal",
    "/admin/pilot-request-assist",
  ];
  void ADMIN_PATHS;
  const state = {token: sessionStorage.getItem(TOKEN_KEY) || ""};
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const number = (v) => Number.isFinite(Number(v)) ? String(Number(v)) : "-";
  const setStatus = (msg, bad=false) => {
    const node = $("adminStatus");
    node.textContent = msg;
    node.style.borderColor = bad ? "rgba(239,106,82,.55)" : "var(--line-soft)";
  };
  async function adminApi(path, init={}) {
    if (!state.token) throw new Error("Admin API key required");
    const headers = Object.assign({"Authorization": "Bearer " + state.token}, init.headers || {});
    if (init.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    const res = await fetch("/api/pro/v1" + path, Object.assign({}, init, {headers}));
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || ("HTTP " + res.status));
    return data;
  }
  function renderRelease(payload={}) {
    const release = payload.release_readiness || {};
    const decision = release.decision || {};
    const boundary = release.release_boundary || {};
    const smokes = release.required_smokes || {};
    const statuses = release.source_statuses || {};
    const privacy = release.privacy || {};
    const blockers = decision.blockers || [];
    const notices = decision.notices || [];
    const actions = release.operator_next_actions || [];
    $("adminRelease").innerHTML = `<article class="admin-row">
      <div class="admin-row-top"><h3>${esc((release.status || "unknown").toUpperCase())}</h3><span class="admin-mini">${esc(release.generated_at || "-")}</span></div>
      <p><span class="pill">go:${esc(String(decision.go))}</span><span class="pill">pilot_key:${esc(String(decision.can_issue_pilot_key))}</span><span class="pill">handoff:${esc(String(decision.can_send_buyer_handoff))}</span><span class="pill">renewal:${esc(decision.renewal_decision || "-")}</span></p>
      <p class="admin-mini">ops=${esc(statuses.ops || "-")} fulfillment=${esc(statuses.pilot_fulfillment || "-")} handoff=${esc(statuses.buyer_handoff || "-")} closeout=${esc(statuses.pilot_closeout || "-")}</p>
    </article>
    <article class="admin-row"><h3>Boundary</h3><p><span class="pill">auth_self_serve:${esc(String(boundary.browser_auth_self_serve))}</span><span class="pill">payment_self_serve:${esc(String(boundary.self_serve_payment))}</span><span class="pill">operator_keys:${esc(String(boundary.operator_issued_keys))}</span><span class="pill">investment_advice:${esc(String(!boundary.not_investment_advice))}</span></p></article>
    <article class="admin-row"><h3>Required smokes</h3><p>${Object.entries(smokes).map(([name, cmd]) => `<span class="pill">${esc(name)}</span><code>${esc(cmd || "-")}</code>`).join(" ")}</p></article>
    <article class="admin-row"><h3>Blockers</h3><p>${blockers.length ? blockers.map((x) => `<span class="pill">${esc(x)}</span>`).join("") : '<span class="pill">none</span>'}</p></article>
    <article class="admin-row"><h3>Notices</h3><p>${notices.length ? notices.slice(0, 6).map((x) => `<span class="pill">${esc(x)}</span>`).join("") : '<span class="pill">none</span>'}</p></article>
    <article class="admin-row"><h3>Next actions</h3><p>${actions.slice(0, 5).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p><p class="admin-mini">tokens=${esc(String(privacy.tokens_included))} secrets=${esc(String(privacy.secrets_included))} payloads_logged=${esc(String(privacy.payloads_logged))}</p></article>`;
  }
  function renderOps(payload={}) {
    const ops = payload.ops || {};
    const verdict = ops.verdict || {};
    const data = ops.public_data || {};
    const quality = data.quality_summary || {};
    const automation = ops.workspace_automation || {};
    const actions = verdict.operator_actions || [];
    $("adminOps").innerHTML = `<article class="admin-row">
      <div class="admin-row-top"><h3>${esc((verdict.status || ops.status || "unknown").toUpperCase())}</h3><span class="admin-mini">${esc(ops.generated_at || "-")}</span></div>
      <p><span class="pill">state:${esc(data.public_state || "-")}</span><span class="pill">latest_13f:${esc(data.latest_13f_quarter || "-")}</span><span class="pill">trusted:${esc(number(quality.trusted_funds))}</span><span class="pill">due:${esc(number(automation.due_count))}</span></p>
      <p class="admin-mini">backup_verify=${esc((ops.backup || {}).operator_verify_command || "-")} · shell_checks=${esc(String((ops.service_contracts || {}).read_only_web_worker_shell_checks))}</p>
    </article>` +
      ((verdict.critical || []).map((x) => `<article class="admin-row"><h3>Critical</h3><p>${esc(x)}</p></article>`).join("")) +
      ((verdict.warnings || []).map((x) => `<article class="admin-row"><h3>Warning</h3><p>${esc(x)}</p></article>`).join("")) +
      ((verdict.notices || []).map((x) => `<article class="admin-row"><h3>Notice</h3><p>${esc(x)}</p></article>`).join("")) +
      (actions.length ? actions.slice(0, 8).map((x) => `<article class="admin-row"><h3>Action</h3><p>${esc(x)}</p></article>`).join("") : '<p class="admin-empty">No operator action.</p>');
  }
  function renderHealth(payload={}) {
    const health = payload.health || {};
    const keys = health.keys || {};
    const audit = health.audit || {};
    const workspace = health.workspace || {};
    $("adminKpis").innerHTML = [
      ["Active keys", keys.active],
      ["Rotation due", keys.rotation_due],
      ["Open alerts", workspace.open_alerts],
      ["Server errors", audit.server_errors],
    ].map(([label, value]) => `<div class="admin-kpi"><b>${esc(number(value))}</b><span>${esc(label)}</span></div>`).join("");
    const rows = keys.recent || [];
    $("adminKeys").innerHTML = rows.length ? rows.map((k) => `<article class="admin-row">
      <div class="admin-row-top"><h3>${esc(k.label || k.id)}</h3><span class="admin-mini">${esc(k.id)}</span></div>
      <p><span class="pill">${esc(k.revoked ? "revoked" : (k.expired ? "expired" : "active"))}</span><span class="pill">rotation:${esc(k.rotation_due ? "due" : "scheduled")}</span><span class="pill">scopes:${esc((k.scopes || []).join(","))}</span></p>
      <p class="admin-mini">email=${esc(k.contact_email || "-")}</p>
      <p class="admin-mini">expires=${esc(k.expires_at || "-")} rotation_due=${esc(k.rotation_due_at || "-")} last_used=${esc(k.last_used_at || "-")}</p>
      <p>${k.revoked ? "" : `<button class="admin-button danger" type="button" data-revoke-key="${esc(k.id)}">Revoke</button>`}</p>
    </article>`).join("") : '<p class="admin-empty">No key usage bucket yet.</p>';
    $("adminAudit").innerHTML = `<article class="admin-row"><h3>Status</h3><p><span class="pill">${esc(health.status || "unknown")}</span><span class="pill">5xx:${esc(number(audit.server_errors))}</span><span class="pill">401:${esc(number(audit.unauthorized))}</span><span class="pill">403:${esc(number(audit.forbidden))}</span><span class="pill">429:${esc(number(audit.rate_limited))}</span></p><p class="admin-mini">latest=${esc(audit.latest_at || "-")}</p></article>` +
      ((audit.recent_errors || []).map((e) => `<article class="admin-row"><div class="admin-row-top"><h3>${esc(e.status)} ${esc(e.method)} ${esc(e.route)}</h3><span class="admin-mini">${esc(e.at)}</span></div><p><span class="pill">key:${esc(e.key_id || "-")}</span></p></article>`).join("") || '<p class="admin-empty">No recent error.</p>');
    $("adminWorkspace").innerHTML = `<article class="admin-row"><h3>Workspace totals</h3><p><span class="pill">watchlists:${esc(number(workspace.watchlists))}</span><span class="pill">snapshots:${esc(number(workspace.signal_snapshots))}</span><span class="pill">alerts:${esc(number(workspace.alerts))}</span><span class="pill">activity:${esc(number(workspace.activity_events))}</span></p><p class="admin-mini">latest_snapshot=${esc(workspace.latest_snapshot_at || "-")}</p></article>`;
    const external = health.external_checks || {};
    $("adminExternal").innerHTML = `<article class="admin-row"><h3>Out-of-process checks</h3><p>${esc(external.reason || "")}</p><p>${(external.expected_units || []).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p><p>${(external.expected_smokes || []).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p></article>`;
    setStatus(`Connected: admin key ${payload.meta?.admin_key_id || "-"} · ${health.status || "unknown"} · generated ${health.generated_at || "-"}`);
  }
  function renderPilot(payload={}) {
    const pack = payload.pilot_fulfillment || {};
    const limits = pack.default_limits || {};
    const policy = pack.least_privilege_policy || {};
    const checklist = pack.checklist || {};
    const commands = pack.operator_commands || {};
    const events = pack.operator_events || {};
    const before = checklist.before_issue || [];
    const after = checklist.after_issue || [];
    const recent = events.recent || [];
    $("adminPilot").innerHTML = `<article class="admin-row">
      <div class="admin-row-top"><h3>${esc((pack.status || "unknown").toUpperCase())}</h3><span class="admin-mini">${esc(pack.generated_at || "-")}</span></div>
      <p><span class="pill">read_only:${esc(String(pack.read_only))}</span><span class="pill">web_creates_tokens:${esc(String(pack.web_worker_creates_tokens))}</span><span class="pill">tokens_exposed:${esc(String(pack.tokens_exposed))}</span></p>
      <p><span class="pill">scopes:${esc((policy.default_customer_scopes || []).join(","))}</span><span class="pill">forbidden:${esc((policy.customer_forbidden_scopes || []).join(","))}</span></p>
      <p class="admin-mini">limits=${esc(number(limits.rate_per_min))}/min ${esc(number(limits.rate_per_day))}/day expiry=${esc(number(limits.expires_days))}d rotation=${esc(number(limits.rotation_days))}d operator_events=${esc(number(events.total))}</p>
    </article>
    <article class="admin-row"><h3>Create key command</h3><p><code>${esc(commands.create_bounded_pilot_key || "-")}</code></p></article>
    <article class="admin-row"><h3>Verify command</h3><p><code>${esc(commands.verify_issued_key_status || "-")}</code></p></article>
    <article class="admin-row"><h3>Recent operator events</h3><p>${recent.length ? recent.slice(0, 6).map((e) => `<span class="pill">${esc(e.event_type)}:${esc(e.key_id || "-")}</span>`).join("") : '<span class="pill">none</span>'}</p><p class="admin-mini">tokens_stored=${esc(String((events.privacy || {}).tokens_stored))} hashes_exposed=${esc(String((events.privacy || {}).token_hashes_exposed))}</p></article>
    <article class="admin-row"><h3>Before issue</h3><p>${before.slice(0, 6).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p></article>
    <article class="admin-row"><h3>After issue</h3><p>${after.slice(0, 4).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p></article>`;
  }
  function renderHandoff(payload={}) {
    const handoff = payload.buyer_handoff || {};
    const pack = handoff.customer_pack || {};
    const summary = handoff.issued_key_summary_template || {};
    const commands = handoff.customer_commands || {};
    const delivery = handoff.token_delivery || {};
    const privacy = handoff.privacy || {};
    const checklist = handoff.operator_checklist || [];
    $("adminHandoff").innerHTML = `<article class="admin-row">
      <div class="admin-row-top"><h3>${esc((handoff.status || "unknown").toUpperCase())}</h3><span class="admin-mini">${esc(handoff.generated_at || "-")}</span></div>
      <p><span class="pill">tokens_included:${esc(String(handoff.tokens_included))}</span><span class="pill">web_delivery:${esc(String(delivery.web_worker_delivers_token))}</span><span class="pill">operator_delivery:${esc(String(delivery.operator_delivery_required))}</span></p>
      <p class="admin-mini">${esc(pack.positioning || "")}</p>
    </article>
    <article class="admin-row"><h3>Issued key summary template</h3><p><span class="pill">scopes:${esc((summary.scopes || []).join(","))}</span><span class="pill">limits:${esc(number(summary.rate_per_min))}/min ${esc(number(summary.rate_per_day))}/day</span><span class="pill">watchlists:${esc(number(summary.max_watchlists_per_key))}</span></p><p class="admin-mini">key_id=${esc(summary.key_id || "-")} expires=${esc(summary.expires_at || "-")} rotation=${esc(summary.rotation_due_at || "-")}</p></article>
    <article class="admin-row"><h3>Customer commands</h3><p>${Object.entries(commands).map(([name, cmd]) => `<span class="pill">${esc(name)}</span><code>${esc(cmd)}</code>`).join(" ")}</p></article>
    <article class="admin-row"><h3>Operator checklist</h3><p>${checklist.slice(0, 6).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p></article>
    <article class="admin-row"><h3>Privacy</h3><p><span class="pill">tokens_echoed:${esc(String(privacy.tokens_echoed))}</span><span class="pill">hashes_exposed:${esc(String(privacy.token_hashes_exposed))}</span><span class="pill">payloads_logged:${esc(String(privacy.payloads_logged))}</span></p></article>`;
  }
  function renderCloseout(payload={}) {
    const report = payload.pilot_closeout || {};
    const summary = report.summary || {};
    const verdict = report.verdict || {};
    const privacy = report.privacy || {};
    const keys = report.keys || [];
    const actions = report.operator_next_actions || [];
    $("adminCloseout").innerHTML = `<article class="admin-row">
      <div class="admin-row-top"><h3>${esc((verdict.status || "unknown").toUpperCase())}</h3><span class="admin-mini">${esc((report.window || {}).since || "-")} -> ${esc((report.window || {}).until || "-")}</span></div>
      <p><span class="pill">keys:${esc(number(summary.keys))}</span><span class="pill">requests:${esc(number(summary.requests))}</span><span class="pill">ok:${esc(number(summary.ok_requests))}</span><span class="pill">errors:${esc(number(summary.server_errors))}</span><span class="pill">snapshots:${esc(number(summary.snapshots))}</span><span class="pill">alerts:${esc(number(summary.alerts))}</span></p>
      <p class="admin-mini">${(verdict.reasons || []).map((x) => esc(x)).join(" · ")}</p>
    </article>
    <article class="admin-row"><h3>Key summaries</h3><p>${keys.slice(0, 5).map((k) => `<span class="pill">${esc((k.key || {}).label || (k.key || {}).id)}:${esc(number((k.usage || {}).requests))} req:${esc(number((k.workspace || {}).watchlists))} wl</span>`).join("") || '<span class="pill">none</span>'}</p></article>
    <article class="admin-row"><h3>Closeout actions</h3><p>${actions.slice(0, 4).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p></article>
    <article class="admin-row"><h3>Closeout privacy</h3><p><span class="pill">tokens_echoed:${esc(String(privacy.tokens_echoed))}</span><span class="pill">hashes_exposed:${esc(String(privacy.token_hashes_exposed))}</span><span class="pill">payloads_logged:${esc(String(privacy.payloads_logged))}</span></p></article>`;
  }
  function renderRenewal(payload={}) {
    const renewal = payload.pilot_renewal || {};
    const terms = renewal.recommended_terms || {};
    const message = renewal.customer_message || {};
    const privacy = renewal.privacy || {};
    const boundary = renewal.commercial_boundary || {};
    $("adminRenewal").innerHTML = `<article class="admin-row">
      <div class="admin-row-top"><h3>${esc((renewal.decision || renewal.status || "unknown").toUpperCase())}</h3><span class="admin-mini">${esc(renewal.generated_at || "-")}</span></div>
      <p><span class="pill">status:${esc(renewal.status || "-")}</span><span class="pill">tokens_included:${esc(String(renewal.tokens_included))}</span><span class="pill">operator_review:${esc(String(boundary.operator_review_required))}</span></p>
      <p>${esc(renewal.rationale || "")}</p>
    </article>
    <article class="admin-row"><h3>Recommended terms</h3><p><span class="pill">scopes:${esc((terms.scopes || []).join(","))}</span><span class="pill">${esc(number(terms.rate_per_min))}/min</span><span class="pill">${esc(number(terms.rate_per_day))}/day</span><span class="pill">expiry:${esc(number(terms.expires_days))}d</span><span class="pill">rotation:${esc(number(terms.rotation_days))}d</span></p></article>
    <article class="admin-row"><h3>Customer message</h3><p><b>${esc(message.subject || "-")}</b></p><p>${(message.body_lines || []).slice(0, 5).map((x) => esc(x)).join(" ")}</p></article>
    <article class="admin-row"><h3>Renewal privacy</h3><p><span class="pill">tokens_echoed:${esc(String(privacy.tokens_echoed))}</span><span class="pill">hashes_exposed:${esc(String(privacy.token_hashes_exposed))}</span><span class="pill">payloads_logged:${esc(String(privacy.payloads_logged))}</span></p></article>`;
  }
  function renderRequestAssist(payload={}) {
    const assist = payload.pilot_request_assist || {};
    const privacy = assist.privacy || {};
    const sample = assist.sample_request || {};
    const missing = assist.missing_fields || [];
    const risks = assist.risk_flags || [];
    $("adminRequestAssist").innerHTML = `<article class="admin-row">
      <div class="admin-row-top"><h3>${esc((assist.status || "unknown").toUpperCase())}</h3><span class="admin-mini">${esc(assist.generated_at || "-")}</span></div>
      <p><span class="pill">stored:${esc(String(assist.request_persisted))}</span><span class="pill">tokens:${esc(String(assist.tokens_collected))}</span><span class="pill">missing:${esc(number(missing.length))}</span><span class="pill">risks:${esc(number(risks.length))}</span></p>
      <p class="admin-mini">server_side_pii_storage=${esc(String(privacy.server_side_pii_storage))} payloads_logged=${esc(String(privacy.payloads_logged))}</p>
    </article>
    <article class="admin-row"><h3>Operator checklist</h3><p>${(assist.operator_checklist || []).slice(0, 6).map((x) => `<span class="pill">${esc(x)}</span>`).join("")}</p></article>
    <article class="admin-row"><h3>Risk flags</h3><p>${risks.length ? risks.map((x) => `<span class="pill">${esc(x)}</span>`).join("") : '<span class="pill">none</span>'}</p></article>`;
    if (!$("adminRequestNote").value.trim()) $("adminRequestNote").value = JSON.stringify(sample, null, 2);
  }
  async function refresh() {
    setStatus("Loading admin surface...");
    const surface = await adminApi("/admin/release-readiness?days=7&include=surface");
    renderRelease(surface);
    renderOps(surface);
    renderHealth({meta: surface.meta || {}, health: (surface.ops || {}).pro_control_plane || {}});
    renderPilot(surface);
    renderHandoff(surface);
    renderCloseout(surface);
    renderRenewal(surface);
    renderRequestAssist(surface);
  }
  $("adminToken").value = state.token;
  $("adminConnect").addEventListener("click", async () => {
    state.token = $("adminToken").value.trim();
    sessionStorage.setItem(TOKEN_KEY, state.token);
    try { await refresh(); } catch (e) { setStatus(e.message, true); }
  });
  $("adminForget").addEventListener("click", () => {
    state.token = "";
    sessionStorage.removeItem(TOKEN_KEY);
    $("adminToken").value = "";
    renderHealth({});
    renderRelease({});
    renderPilot({});
    renderHandoff({});
    renderCloseout({});
    renderRenewal({});
    renderRequestAssist({});
    setStatus("Disconnected");
  });
  $("adminLogout").addEventListener("click", async () => {
    state.token = "";
    sessionStorage.removeItem(TOKEN_KEY);
    await fetch("/pro/admin/logout", {method: "POST", credentials: "same-origin"});
    window.location.href = "/pro/admin/login";
  });
  $("adminKeys").addEventListener("click", async (event) => {
    const button = event.target.closest("[data-revoke-key]");
    if (!button) return;
    const keyId = button.getAttribute("data-revoke-key");
    if (!keyId || !window.confirm(`Revoke API key ${keyId}?`)) return;
    try {
      await adminApi(`/admin/keys/${encodeURIComponent(keyId)}/revoke`, {method: "POST"});
      setStatus(`Revoked API key ${keyId}.`);
      await refresh();
    } catch (e) { setStatus(e.message, true); }
  });
  $("adminCreateKey").addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const payload = {
      label: form.get("label"),
      contact_email: form.get("contact_email"),
      scopes: String(form.get("scopes") || "").split(","),
      expires_days: Number(form.get("expires_days") || 30),
      rotation_days: Number(form.get("rotation_days") || 21),
      rate_per_day: Number(form.get("rate_per_day") || 10000),
      rate_per_min: 120,
    };
    try {
      const result = await adminApi("/admin/keys", {method: "POST", body: JSON.stringify(payload)});
      const created = result.created_key || {};
      const tokenBox = $("adminCreatedToken");
      tokenBox.hidden = false;
      tokenBox.textContent = `Token shown once for ${created.label || created.id}: ${created.token || "-"}`;
      event.currentTarget.reset();
      setStatus(`Created API key ${created.id || "-"}. Copy the token now.`);
      await refresh();
    } catch (e) { setStatus(e.message, true); }
  });
  $("adminReviewRequest").addEventListener("click", async () => {
    try {
      const raw = $("adminRequestNote").value.trim();
      const payload = raw ? JSON.parse(raw) : {};
      const result = await adminApi("/admin/pilot-request-assist", {method: "POST", body: JSON.stringify(payload)});
      renderRequestAssist(result);
      setStatus("Pilot request transformed without storage.");
    } catch (e) { setStatus(e.message, true); }
  });
  if (state.token) refresh().catch(() => setStatus("Stored tab key could not authenticate.", true));
})();
"""
        return _html_response("Admin Console", body, script=script)

    @app.get("/pro")
    def static_pro_offer():
        return redirect("/sandbox", code=302)

    @app.get("/sandbox")
    def sandbox_page():
        payload = _sandbox_key_payload()
        token = payload["token"]
        curl = (
            "TOKEN=$(curl -fsS https://13flow.eu/api/sandbox/key | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"token\"])')\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/status\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/funds\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/mcp-minimum"
        )
        mcp = (
            "curl -fsS https://13flow.eu/api/mcp \\\n"
            "  -H 'Content-Type: application/json' \\\n"
            "  -H 'Accept: application/json, text/event-stream' \\\n"
            "  --data '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\",\"params\":{}}'"
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Instant limited key</div>"
            "<h1>Sandbox in 60 seconds</h1>"
            "<p class=\"doc-lede\">Generate a public sandbox-only key, run API probes, and inspect the minimal MCP boundary. "
            "This key is deliberately limited to public sandbox endpoints and cannot unlock private operator/admin surfaces.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/sandbox/key\">Get sandbox key JSON</a>"
            "<a class=\"pill\" href=\"/developers\">Developer docs</a><a class=\"pill\" href=\"/trust-artifact\">Trust artifact</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Boundary</h3><div class=\"mini-list\">"
            f"<div><b>Token:</b> <code>{html_escape(token)}</code></div>"
            f"<div><b>Limits:</b> {payload['limits']['per_min']} / min · {payload['limits']['per_day']} / day.</div>"
            "<div><b>Security:</b> sandbox tokens are public-demo tokens and do not create production credentials.</div>"
            "</div></aside></section>"
            "<section class=\"doc-section\"><h2>Copy/paste API demo</h2>"
            f"<pre><code>{html_escape(curl)}</code></pre></section>"
            "<section class=\"doc-section\"><h2>Minimal MCP demo included</h2>"
            "<p>The public sandbox includes this minimum MCP shape only: public discovery and read-only status/product context. It is only a small public integration shape, not a product claim.</p>"
            f"<pre><code>{html_escape(mcp)}</code></pre></section>"
            "<section class=\"split\"><div class=\"doc-section\"><h2>What it proves</h2><ul>"
            "<li>Your workflow can fetch a key and call bounded JSON endpoints.</li>"
            "<li>Your agent or notebook can keep source, method and quality boundaries visible.</li>"
            "<li>MCP discovery is reachable without pretending private MCP tools are public.</li></ul></div>"
            "<div class=\"doc-section\"><h2>What it does not prove</h2><ul>"
            "<li>No private data entitlement from the public sandbox.</li><li>No SLA, redistribution right or investment advice.</li>"
            "<li>No standalone MCP product plan.</li></ul></div></section>"
        )
        return _html_response("Sandbox", body)

    @app.get("/alternatives")
    def alternatives_page():
        commercial = pro_offer_payload()["commercial_model"]
        cards = "".join(
            "<div class=\"doc-card\">"
            f"<h3>{html_escape(item['provider'])}</h3>"
            f"<p>{html_escape(item['observed_offer'])}</p>"
            f"<p class=\"meta\">Why not just that: {html_escape(item['risk_if_competing_directly'])}</p>"
            f"<p>{html_escape(item['thirteenflow_response'])}</p>"
            + (f"<p><a class=\"pill\" href=\"{html_escape(item['source_url'], quote=True)}\" rel=\"noopener\">Source</a></p>" if item.get("source_url") else "")
            + "</div>"
            for item in commercial["market_context"]
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Positioning</div>"
            "<h1>Why not sec-api, Financial Datasets or Dataroma?</h1>"
            "<p class=\"doc-lede\">Because 13FLOW should not pretend to be a cheaper clone of broad data APIs or retail portfolio pages. "
            "The wedge is narrower: a trust layer for agent builders and research ops that need source-linked filing evidence, quality boundaries and copyable API/MCP demos before any workflow relies on the data.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/sandbox\">Try sandbox</a><a class=\"pill\" href=\"/developers\">Developer docs</a>"
            "<a class=\"pill\" href=\"/trust-artifact\">Trust artifact</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Short answer</h3>"
            "<p class=\"callout\"><strong>Use SEC EDGAR for raw truth.</strong> Use broad vendors when you need broad catalogues. Use Dataroma for casual curated browsing. Use 13FLOW when a workflow needs an auditable filing trust layer.</p>"
            "</aside></section><section class=\"doc-grid\">" + cards + "</section>"
            "<section class=\"doc-section\"><h2>ICP discipline</h2><ul>"
            "<li>Primary ICP: agent builders and research operations.</li>"
            "<li>Not retail. Not a discretionary analyst workbench as the generic headline.</li>"
            "<li>Value claim: trust layer and workflow evidence, not signal alpha.</li>"
            "<li>MCP is included only as a minimum public demo until it becomes a real supported product.</li></ul></section>"
        )
        return _html_response("Alternatives", body)

    @app.get("/trust-artifact")
    def trust_artifact_page():
        artifact = trust_artifact_payload()
        rows = "".join(
            f"<tr><td>{html_escape(str(r.get('symbol') or '-'))}</td><td>{html_escape(str(r.get('fund_count') or 0))}</td>"
            f"<td>{_fmt_usd_html(r.get('value_usd'))}</td><td>{html_escape(str(r.get('position_count') or 0))}</td></tr>"
            for r in artifact["rows"][:80]
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Proof artifact</div>"
            "<h1>Trust layer, not alpha</h1>"
            "<p class=\"doc-lede\">A broader machine-readable artifact over the latest public 13F holdings. "
            "Its job is to prove coverage, source structure and workflow usefulness, even when the correct conclusion is no alpha claim.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/trust-artifact\">Machine-readable JSON</a>"
            "<a class=\"pill\" href=\"/validation\">Validation boundary</a><a class=\"pill\" href=\"/sandbox\">Sandbox</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Artifact status</h3><div class=\"mini-list\">"
            f"<div><b>Symbols:</b> {artifact['ticker_count']} latest-public symbols, capped at {artifact['sample_limit']}.</div>"
            f"<div><b>Larger than 25 ticker sample:</b> {str(artifact['larger_than_legacy_25_ticker_validation_sample']).lower()}.</div>"
            "<div><b>Claim:</b> trust layer evidence only; no validated alpha.</div></div></aside></section>"
            "<section class=\"doc-section\"><h2>Top rows</h2>"
            f"<table><thead><tr><th>Symbol</th><th>Funds</th><th>Value</th><th>Positions</th></tr></thead><tbody>{rows}</tbody></table></section>"
        )
        return _html_response("Trust Artifact", body)

    @app.get("/fr")
    def index_fr():
        live = live_status_payload()
        product = product_status_payload()
        validation = product["validation"]
        artifact = validation["current_artifact"]
        counts = live["counts"]
        status_label = "LIVE EDGAR" if live["public_state"] == "LIVE" and not live["uses_synthetic_data"] else live["public_state"]
        coverage = live.get("coverage") or {}
        coverage_value = coverage.get("overall_value_share")
        coverage_label = "-" if coverage_value is None else f"{float(coverage_value) * 100:.1f}%"
        quality = live.get("quality_summary") or {}
        latest_q = live.get("latest_13f_quarter") or "unknown"
        sha_short = live["git_sha"][:12]
        body = (
            "<section class=\"home-hero\"><div class=\"home-copy\">"
            "<div class=\"home-eyebrow\">"
            f"<span class=\"pill\">{html_escape(status_label.replace('LIVE EDGAR', 'LIVE · EDGAR'))}</span>"
            "<span>13F x Form 4</span><span>Sandbox public</span><span>Surface recherche ouverte</span></div>"
            "<h1>13FLOW</h1>"
            "<p class=\"home-lede\">Une couche de confiance issue des filings SEC pour les agent builders et les équipes research ops: ownership 13F, contexte Form 4 borné, alertes qualité et contrats API/MCP avant qu'un workflow cite la donnée.</p>"
            "<div class=\"home-proof\">"
            f"<div class=\"proof-item\"><b>{html_escape(str(counts.get('funds') or 0))}</b><span>fonds suivis</span></div>"
            f"<div class=\"proof-item\"><b>{html_escape(str(counts.get('filings') or 0))}</b><span>filings SEC</span></div>"
            f"<div class=\"proof-item\"><b>{html_escape(coverage_label)}</b><span>couverture valeur</span></div>"
            f"<div class=\"proof-item\"><b>{html_escape(latest_q)}</b><span>dernier trimestre 13F</span></div>"
            "</div><div class=\"home-actions\">"
            "<a class=\"button\" href=\"/app\">Ouvrir l'app research</a>"
            "<a class=\"button secondary\" href=\"/signals\">Voir Signals</a>"
            "<a class=\"button secondary\" href=\"/fr/sandbox\">Tester le sandbox</a>"
            "<a class=\"button secondary\" href=\"/fr/buyer-pack\">Pack recherche</a></div></div>"
            "<aside class=\"cockpit-shot\" aria-label=\"apercu cockpit 13FLOW\">"
            "<div class=\"shot-top\"><div><div class=\"shot-title\">File de recherche</div>"
            "<div class=\"meta\">Evidence first, claims bounded, API-ready</div></div>"
            f"<span class=\"shot-live\">{html_escape(status_label.replace('LIVE EDGAR', 'LIVE · EDGAR'))}</span></div>"
            "<div class=\"shot-grid\"><div class=\"quadrant\">"
            "<span class=\"axis y\">Recoupement Form 4</span><div class=\"axis x\"><span>Pression faible</span><span>Pression forte</span></div>"
            "<span class=\"bubble b1\">SIG</span><span class=\"bubble b2\">13F</span><span class=\"bubble b3\">F4</span>"
            "</div><div class=\"watchlist\">"
            "<div class=\"watch-row\"><b>QUEUE</b><span>Accumulation institutionnelle recente</span><i>ranked</i></div>"
            "<div class=\"watch-row\"><b>SOURCE</b><span>Accession, date de filing, contexte issuer</span><i>linked</i></div>"
            "<div class=\"watch-row\"><b>FORM 4</b><span>Recoupement insiders borne</span><i>bounded</i></div>"
            "<div class=\"watch-row\"><b>DQ</b><span>Warnings AUM et unit-scale visibles</span><i>visible</i></div>"
            "</div></div></aside></section>"
            "<section class=\"trust-band\">"
            f"<div><b>État live: {html_escape(status_label)}.</b><span>uses_synthetic_data={str(live['uses_synthetic_data']).lower()} · SHA {html_escape(sha_short)}</span></div>"
            f"<div><b>/api/funds sert {html_escape(str(counts.get('funds') or 0))} fonds</b><span>filings={html_escape(str(counts.get('filings') or 0))}</span></div>"
            f"<div><b>Dernier trimestre 13F {html_escape(latest_q)}</b><span>contrats publics et OpenAPI disponibles</span></div>"
            f"<div><b>{html_escape(str(quality.get('aum_jump_warnings') or 0))} warnings qualité</b><span>{html_escape(str(quality.get('unit_scale_candidates') or 0))} candidats unit-scale</span></div>"
            "</section>"
            "<section class=\"section-head\"><div><div class=\"kicker\">Workflow professionnel</div><h2>Construit pour les builders qui veulent l'évidence d'abord</h2></div>"
            "<p>13FLOW doit rester une couche compacte: sandbox instantané, limites visibles et évidence sourcée avant qu'un workflow cite la donnée.</p></section>"
            "<div class=\"journey\">"
            "<a class=\"step\" href=\"/app#confluence\"><div class=\"n\">01 · Triage</div><h3>Cockpit signal</h3><p>Prioriser les noms ou pression 13F et activite Form 4 se recoupent, puis verifier les sources.</p></a>"
            "<a class=\"step\" href=\"/funds\"><div class=\"n\">02 · Valider</div><h3>Fonds et issuers</h3><p>Vérifier qui a bougé, ce qui a changé, les accessions et les flags qualité.</p></a>"
            "<a class=\"step\" href=\"/fr/developers\"><div class=\"n\">03 · Intégrer</div><h3>API et agents</h3><p>Utiliser les endpoints read-only, OpenAPI, le sandbox et la frontière MCP minimale.</p></a>"
            "</div>"
            "<section class=\"boundary\"><div class=\"panel\"><h3>Ce qui est live</h3><ul>"
            "<li>Données 13F publiques read-only dérivées de SEC EDGAR.</li>"
            "<li>Artifact trust-layer plus large que l'ancien échantillon 25 tickers quand les holdings live le permettent.</li>"
            "<li>API publique, MCP minimal, méthodologie et pages de statut.</li></ul>"
            "<p><a class=\"pill\" href=\"/fr/sandbox\">Sandbox</a> <a class=\"pill\" href=\"/api/openapi.json\">OpenAPI</a></p></div>"
            "<div class=\"panel\"><h3>Ce qui n'est pas affirme</h3><ul>"
            "<li>Pas de claim d'alpha validé.</li><li>Pas de modèle de rendement attendu.</li>"
            "<li>Pas de promesse de rendement.</li><li>Pas de couverture exhaustive des actifs non-13F.</li><li>Pas de droit de redistribution sans accord écrit.</li></ul>"
            f"<p><span class=\"pill\">{html_escape(validation['status'])}</span> <span class=\"pill\">rows={html_escape(str(artifact['row_count']))}; tickers={html_escape(str(artifact['ticker_count']))}</span></p>"
            "<p><a class=\"pill\" href=\"/fr/validation\">Validation</a> <a class=\"pill\" href=\"/fr/methodology\">Méthodologie</a></p></div></section>"
        )
        return _html_response("Accueil", body, lang="fr", canonical_path="/")

    @app.get("/fr/pro")
    def static_pro_offer_fr():
        return redirect("/fr/sandbox", code=302)

    @app.get("/fr/sandbox")
    def sandbox_page_fr():
        payload = _sandbox_key_payload()
        token = payload["token"]
        curl = (
            "TOKEN=$(curl -fsS https://13flow.eu/api/sandbox/key | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"token\"])')\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/status\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/funds\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/mcp-minimum"
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Clé instantanée limitée</div>"
            "<h1>Sandbox en 60 secondes</h1>"
            "<p class=\"doc-lede\">Générez une clé publique sandbox-only, lancez des probes API et inspectez la frontière MCP minimale. Cette clé reste limitée aux endpoints publics du sandbox et ne déverrouille aucune surface d'administration.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/sandbox/key\">Obtenir la clé JSON</a> <a class=\"pill\" href=\"/fr/developers\">Docs développeurs</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Frontière</h3><div class=\"mini-list\">"
            f"<div><b>Token:</b> <code>{html_escape(token)}</code></div>"
            f"<div><b>Limites:</b> {payload['limits']['per_min']} / min · {payload['limits']['per_day']} / jour.</div>"
            "<div><b>Sécurité:</b> les tokens sandbox sont des tokens de démo publique et ne créent pas de credentials production.</div>"
            "</div></aside></section>"
            "<section class=\"doc-section\"><h2>Démo API copiable</h2>"
            f"<pre><code>{html_escape(curl)}</code></pre></section>"
            "<section class=\"split\"><div class=\"doc-section\"><h2>Ce que ça prouve</h2><ul><li>Votre workflow peut récupérer une clé et appeler des endpoints bornés.</li><li>Votre agent garde la source, la méthode et les limites visibles.</li></ul></div>"
            "<div class=\"doc-section\"><h2>Ce que ça ne prouve pas</h2><ul><li>Pas d'accès aux surfaces d'administration.</li><li>Pas de SLA ni droit de redistribution.</li><li>Pas de promesse de couverture exhaustive.</li></ul></div></section>"
        )
        return _html_response("Sandbox", body, lang="fr", canonical_path="/sandbox")

    @app.get("/fr/developers")
    def developers_page_fr():
        offer = pro_offer_payload()
        limits = offer["default_limits"]
        curl_status = (
            "TOKEN=$(curl -fsS https://13flow.eu/api/sandbox/key | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"token\"])')\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/status\n"
            "curl -fsS -H \"Authorization: Bearer $TOKEN\" https://13flow.eu/api/sandbox/v1/funds\n"
            "curl -fsS https://13flow.eu/api/product-status\n"
            "curl -fsS https://13flow.eu/api/i18n\n"
            "curl -fsS https://13flow.eu/api/agent-stats"
        )
        body = (
            "<h1>Développeurs</h1>"
            "<p class=\"lede\">API publique read-only et entrée MCP minimale pour du contexte SEC 13F sourcé. Le sandbox public sert uniquement à vérifier les contrats, les limites et les exemples d'intégration.</p>"
            "<div class=\"grid\">"
            "<div class=\"card\"><h3>Statut</h3><p><a href=\"/fr/status\">/fr/status</a></p><p class=\"meta\">SHA déployé, état live et frontière de validation.</p></div>"
            "<div class=\"card\"><h3>API publique</h3><p><a href=\"/api/openapi.json\">/api/openapi.json</a></p><p class=\"meta\">Pas de compte navigateur, pas de cookie, surface read-only.</p></div>"
            f"<div class=\"card\"><h3>Sandbox</h3><p><a href=\"/fr/sandbox\">/fr/sandbox</a></p><p class=\"meta\">Clé instantanée limitée: {limits['sandbox_rate_per_min']} / min, {limits['sandbox_rate_per_day']} / jour.</p></div>"
            "<div class=\"card\"><h3>Contrat i18n</h3><p><a href=\"/api/i18n\">/api/i18n</a></p><p class=\"meta\">Manifeste EN/FR utilisé par les tests et le smoke public.</p></div>"
            "<div class=\"card\"><h3>Statistiques agents</h3><p><a href=\"/fr/agents\">/fr/agents</a></p><p class=\"meta\">Agrégats MCP quotidiens sans identifiant ni claim d'utilisateur unique.</p></div>"
            "</div><div class=\"panel\" style=\"margin-top:18px\"><h2>Quick checks</h2>"
            f"<pre><code>{html_escape(curl_status)}</code></pre></div>"
            "<div class=\"panel\" style=\"margin-top:18px\"><h2>Politique d'usage</h2><ul><li>13FLOW est un outil de recherche, pas un conseil en investissement.</li><li>Les filings 13F sont retardés et incomplets par nature.</li><li>Ne pas présenter les outputs comme alpha validé ou recommandation de trading.</li></ul></div>"
        )
        return _html_response("Développeurs", body, lang="fr", canonical_path="/developers")

    @app.get("/fr/alternatives")
    def alternatives_page_fr():
        commercial = pro_offer_payload()["commercial_model"]
        cards = "".join(
            "<div class=\"doc-card\">"
            f"<h3>{html_escape(item['provider'])}</h3>"
            f"<p>{html_escape(item['observed_offer'])}</p>"
            f"<p class=\"meta\">Pourquoi pas seulement ça: {html_escape(item['risk_if_competing_directly'])}</p>"
            f"<p>{html_escape(item['thirteenflow_response'])}</p>"
            + (f"<p><a class=\"pill\" href=\"{html_escape(item['source_url'], quote=True)}\" rel=\"noopener\">Source</a></p>" if item.get("source_url") else "")
            + "</div>"
            for item in commercial["market_context"]
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Positionnement</div>"
            "<h1>Pourquoi pas sec-api, Financial Datasets ou Dataroma ?</h1>"
            "<p class=\"doc-lede\">13FLOW n'est pas un clone de broad data APIs ou de pages portfolio retail. Le périmètre est plus étroit: une trust layer pour agent builders et research ops.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/fr/sandbox\">Tester le sandbox</a><a class=\"pill\" href=\"/fr/trust-artifact\">Artifact</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Réponse courte</h3><p class=\"callout\"><strong>SEC EDGAR reste la vérité brute.</strong> 13FLOW sert quand le workflow a besoin d'évidence sourcée, de frontières qualité et de contrats API/MCP copiables.</p></aside></section>"
            "<section class=\"doc-grid\">" + cards + "</section>"
            "<section class=\"doc-section\"><h2>Discipline d'usage</h2><ul><li>Usage principal: agent builders et research operations.</li><li>Pas retail. Pas discretionary analyst générique.</li><li>Valeur: trust layer et évidence workflow, pas signal alpha.</li></ul></section>"
        )
        return _html_response("Alternatives", body, lang="fr", canonical_path="/alternatives")

    @app.get("/fr/trust-artifact")
    def trust_artifact_page_fr():
        artifact = trust_artifact_payload()
        rows = "".join(
            f"<tr><td>{html_escape(str(r.get('symbol') or '-'))}</td><td>{html_escape(str(r.get('fund_count') or 0))}</td>"
            f"<td>{_fmt_usd_html(r.get('value_usd'))}</td><td>{html_escape(str(r.get('position_count') or 0))}</td></tr>"
            for r in artifact["rows"][:80]
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Artifact de preuve</div>"
            "<h1>Trust layer, pas alpha</h1>"
            "<p class=\"doc-lede\">Artifact machine-readable plus large sur les holdings 13F publics les plus récents. Son rôle est de prouver couverture, structure source et utilité workflow, même quand la bonne conclusion est: pas de claim alpha.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/trust-artifact\">JSON machine-readable</a><a class=\"pill\" href=\"/fr/sandbox\">Sandbox</a></div></div>"
            "<aside class=\"doc-panel\"><h3>État de l'artifact</h3><div class=\"mini-list\">"
            f"<div><b>Symbols:</b> {artifact['ticker_count']} symbols latest-public, cap à {artifact['sample_limit']}.</div>"
            f"<div><b>Plus large que 25 tickers:</b> {str(artifact['larger_than_legacy_25_ticker_validation_sample']).lower()}.</div>"
            "<div><b>Claim:</b> évidence trust layer seulement; pas d'alpha validé.</div></div></aside></section>"
            f"<section class=\"doc-section\"><h2>Top rows</h2><table><thead><tr><th>Symbol</th><th>Fonds</th><th>Valeur</th><th>Positions</th></tr></thead><tbody>{rows}</tbody></table></section>"
        )
        return _html_response("Artifact de confiance", body, lang="fr", canonical_path="/trust-artifact")

    @app.get("/fr/status")
    def status_page_fr():
        live = live_status_payload()
        product = product_status_payload()
        counts = live["counts"]
        quality = live["quality_summary"]
        coverage = live.get("coverage") or {}
        cov = coverage.get("overall_value_share")
        cov_s = "-" if cov is None else f"{float(cov) * 100:.1f}%"
        validation = product["validation"]
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Console de preuve production</div>"
            "<h1>Statut</h1>"
            "<p class=\"doc-lede\">Page lisible pour vérifier l'état réellement servi: SHA, source, fraîcheur des données, couverture et frontière de validation.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/live-status\">JSON live</a>"
            "<a class=\"pill\" href=\"/api/product-status\">Contrat produit</a><a class=\"pill\" href=\"/fr/validation\">Validation</a></div></div>"
            "<aside class=\"doc-panel\"><h3>État servi</h3>"
            f"<p><span class=\"pill\">{html_escape(live['public_state'])}</span></p>"
            f"<p class=\"meta\">uses_synthetic_data={str(live['uses_synthetic_data']).lower()}</p>"
            f"<p class=\"meta\">commit={html_escape(live['git_sha'])}</p>"
            f"<p class=\"meta\">généré={html_escape(live['generated_at'])}</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(counts.get('funds') or 0))}</b><span>fonds suivis</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(counts.get('filings') or 0))}</b><span>filings SEC</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(cov_s)}</b><span>couverture valeur</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(live.get('latest_13f_quarter') or 'unknown')}</b><span>dernier trimestre 13F</span></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>Lecture opérationnelle</h2>"
            "<div class=\"runbook\"><div class=\"runstep\"><b>01</b><span>Vérifier le SHA après déploiement.</span></div>"
            "<div class=\"runstep\"><b>02</b><span>Confirmer LIVE et absence de données synthétiques.</span></div>"
            "<div class=\"runstep\"><b>03</b><span>Ouvrir l'app, les pages publiques et les docs via Apache.</span></div>"
            "<div class=\"runstep\"><b>04</b><span>Seulement ensuite qualifier la release de vérifiée.</span></div></div></section>"
            "<section class=\"split\"><div class=\"panel\"><h2>Qualité</h2>"
            f"<p><span class=\"pill\">trimestre courant:{html_escape(str(quality.get('current_status') or '-'))}</span>"
            f"<span class=\"pill\">trusted:{html_escape(str(quality.get('trusted_funds') or 0))}</span>"
            f"<span class=\"pill\">problèmes courants:{html_escape(str(quality.get('current_review_items') or 0))}</span>"
            f"<span class=\"pill\">anomalies historiques:{html_escape(str(quality.get('historical_review_items') or 0))}</span></p></div>"
            "<div class=\"panel\"><h2>Validation</h2>"
            f"<p>{html_escape(validation['blocked_by'])}</p>"
            f"<p class=\"meta\">score_claim={html_escape(validation['score_claim'])}</p></div></section>"
            "<section class=\"doc-section\"><h2>Surfaces de vérification</h2>"
            "<p><a class=\"pill\" href=\"/api/version\">/api/version</a> <a class=\"pill\" href=\"/api/live-status\">/api/live-status</a> "
            "<a class=\"pill\" href=\"/api/data-quality\">/api/data-quality</a> <a class=\"pill\" href=\"/api/agent-stats\">/api/agent-stats</a> "
            "<a class=\"pill\" href=\"/api/openapi.json\">OpenAPI</a></p></section>"
        )
        return _html_response("Statut", body, lang="fr", canonical_path="/status")

    @app.get("/fr/coverage")
    def coverage_page_fr():
        payload = coverage_quality_payload()
        summary = payload["summary"]
        excluded = payload["excluded_funds"]
        counts = payload["counts"]
        trusted_rows = "".join(
            "<tr>"
            f"<td>{html_escape(f.get('label') or '-')}<br><span class=\"meta\">CIK {html_escape(f.get('cik') or '-')}</span></td>"
            f"<td>{html_escape(((f.get('latest_filing') or {}).get('report_date')) or '-')}</td>"
            f"<td>{html_escape(str(f.get('series_points') or 0))}</td>"
            "</tr>"
            for f in payload["trusted_sample"]
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Couverture et qualité</div>"
            "<h1>Couverture des fonds fiables</h1>"
            "<p class=\"doc-lede\">13FLOW n'utilise dans les signaux courants que les fonds qui passent un quality gate automatique et fail-closed. Les fonds périmés, dégradés ou quarantined restent auditables, mais sortent des scores.</p></div>"
            "<aside class=\"doc-panel\"><h3>Frontière d'interprétation</h3>"
            "<p>Ce n'est pas une promesse de performance. C'est une disclosure opérationnelle sur l'univers réellement utilisé par les signaux.</p>"
            f"<p><span class=\"pill\">status:{html_escape(str(summary.get('status') or '-'))}</span><span class=\"pill\">excluded:{len(excluded)}</span></p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(summary.get('active_funds') or 0))}</b><span>fonds actifs</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(summary.get('trusted_funds') or 0))}</b><span>fonds fiables</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(summary.get('stale_funds') or 0))}</b><span>fonds périmés</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(counts.get('funds') or 0))}</b><span>fonds en base</span></div></section>"
            "<section class=\"doc-section\"><h2>Règle d'éligibilité</h2>"
            "<div class=\"mini-list\"><div><b>Trusted</b> éligible aux signaux produit.</div>"
            "<div><b>Stale</b> visible pour audit/historique, exclu des signaux courants.</div>"
            "<div><b>Degraded</b> visible pour audit, exclu des signaux produit.</div>"
            "<div><b>Quarantined</b> conservé en base, exclu des signaux.</div></div></section>"
            "<section class=\"doc-section\"><h2>Échantillon trusted</h2>"
            f"<table><thead><tr><th>Fonds</th><th>Dernier trimestre</th><th>Points de série</th></tr></thead><tbody>{trusted_rows}</tbody></table></section>"
            "<section class=\"doc-section\"><h2>Liens d'audit</h2>"
            "<p><a class=\"pill\" href=\"/api/data-quality\">Data-quality JSON</a> <a class=\"pill\" href=\"/api/funds\">Funds JSON</a> "
            "<a class=\"pill\" href=\"/api/live-status\">Live status</a></p></section>"
        )
        return _html_response("Couverture", body, lang="fr", canonical_path="/coverage")

    @app.get("/fr/validation")
    def validation_page_fr():
        product = product_status_payload()
        validation = product["validation"]
        artifact = validation["current_artifact"]
        metrics = validation["metrics_snapshot"]
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Preuve, pas hype</div>"
            "<h1>Validation</h1>"
            "<p class=\"doc-lede\">Cette page sépare la readiness mécanique d'un jeu de données de toute affirmation d'alpha ou de performance. C'est volontairement conservateur.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/product-status\">Product status JSON</a>"
            "<a class=\"pill\" href=\"/api/methodology/confluence-v1\">Contrat Confluence v1</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Statut courant</h3>"
            f"<p><span class=\"pill\">{html_escape(validation['status'])}</span></p>"
            f"<p>{html_escape(validation['blocked_by'])}</p>"
            f"<p>Claim public de validation: <code>{str(artifact['public_validation_claim']).lower()}</code></p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(artifact['row_count']))}</b><span>lignes features</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(artifact['ticker_count']))}</b><span>tickers</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(artifact['rows_with_form4_accessions']))}</b><span>lignes avec Form 4</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(metrics['hit_rate']))}</b><span>hit rate 60j brut</span></div></section>"
            "<section class=\"split\"><div class=\"panel\"><h2>Ce que ça prouve</h2><ul>"
            "<li>Le schéma minimum est valide.</li><li>L'artefact joint 13F et Form 4 sur un échantillon mature.</li><li>Les retours forward sont présents sur les horizons annoncés.</li></ul></div>"
            "<div class=\"panel\"><h2>Ce que ça ne prouve pas</h2><ul>"
            "<li>Pas d'alpha validé.</li><li>Pas de probabilité ni d'objectif de prix.</li><li>Pas de couverture historique complète.</li><li>Pas encore de revue coûts, liquidité, delisting et no-lookahead complète.</li></ul></div></section>"
            "<section class=\"doc-section\"><h2>Métriques descriptives</h2>"
            f"<p class=\"callout\"><strong>Lecture:</strong> {html_escape(metrics['interpretation'])}</p>"
            f"<p class=\"meta\">rank_ic={html_escape(str(metrics['rank_ic']))}; p_value={html_escape(str(metrics['rank_ic_permutation_p']))}; spread={html_escape(str(metrics['top_bottom_spread']))}</p></section>"
        )
        return _html_response("Validation", body, lang="fr", canonical_path="/validation")

    @app.get("/fr/security")
    def security_page_fr():
        payload = security_posture_payload()
        public = payload["public_surface"]
        pro = payload["pro_surface"]
        quality = payload["data_quality"]
        privacy = payload["privacy"]
        controls = "".join(f"<li>{html_escape(item)}</li>" for item in public.get("headers") or [])
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Posture sécurité</div>"
            "<h1>Sécurité de la surface research</h1>"
            "<p class=\"doc-lede\">Page de preuve pour revue sécurité: contrôles implémentés, limites opérateur et non-claims explicites, sans exposer de secrets, tokens, hashes, IP ou user-agent.</p></div>"
            f"<aside class=\"doc-panel\"><h3>Statut</h3><p><span class=\"pill\">{html_escape(payload['status'])}</span></p>"
            f"<p class=\"meta\">généré={html_escape(payload['generated_at'])}</p><p class=\"meta\">sha={html_escape(payload['git_sha'])}</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{str(public.get('synthetic_data')).lower()}</b><span>données synthétiques</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(quality.get('trusted_funds') or 0))}</b><span>fonds trusted</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(pro['workspace_limits']['max_watchlists_per_key']))}</b><span>watchlists/clé</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(pro['workspace_limits']['max_request_bytes']))}</b><span>taille max requête</span></div></section>"
            "<div class=\"split\"><section class=\"panel\"><h2>Surface publique</h2>"
            f"<p><span class=\"pill\">{html_escape(public['mode'])}</span><span class=\"pill\">auth:{html_escape(public['auth_billing_accounts'])}</span></p>"
            f"<p>{html_escape(public['mutation_policy'])}</p><ul>{controls}</ul></section>"
            "<section class=\"panel\"><h2>Surface privée</h2>"
            f"<p><span class=\"pill\">token_in_url:{str(pro['token_in_url_allowed']).lower()}</span><span class=\"pill\">storage:sessionStorage</span></p>"
            f"<p>{html_escape(pro['service_boundary'])}</p><p class=\"meta\">{html_escape(pro['audit'])}</p></section></div>"
            "<div class=\"split\" style=\"margin-top:18px\"><section class=\"panel\"><h2>Vie privée</h2>"
            f"<p><span class=\"pill\">tokens_echoed:{str(privacy['tokens_echoed']).lower()}</span>"
            f"<span class=\"pill\">secrets_in_payloads:{str(privacy['secrets_in_payloads']).lower()}</span></p>"
            f"<p>{html_escape(privacy['payload_policy'])}</p></section>"
            "<section class=\"panel\"><h2>Frontière data quality</h2>"
            f"<p>{html_escape(quality['signal_rule'])}</p></section></div>"
            "<p class=\"lede\"><a class=\"pill\" href=\"/api/security-posture\">Posture machine-readable</a> "
            "<a class=\"pill\" href=\"/fr/status\">Statut</a></p>"
        )
        return _html_response("Sécurité", body, lang="fr", canonical_path="/security")

    @app.get("/fr/methodology")
    def methodology_hub_fr():
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">À lire avant de croire un signal</div>"
            "<h1>Méthodologie</h1>"
            "<p class=\"doc-lede\">Comment 13FLOW transforme des filings publics SEC en surfaces research read-only, et comment la validation borne les claims exposés aux humains comme aux agents.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/fr/methodology/app\">Méthode application</a>"
            "<a class=\"pill\" href=\"/fr/methodology/mcp\">Méthode MCP</a>"
            "<a class=\"pill\" href=\"/api/methodology/confluence-v1\">Confluence v1 JSON</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Doctrine</h3>"
            "<p class=\"callout\"><strong>13FLOW est un système d'évidence filing.</strong> Il priorise, source et structure. Il ne remplace ni l'analyse fondamentale, ni le risk management, ni la revue juridique.</p></aside></section>"
            "<section class=\"doc-grid\">"
            "<a class=\"doc-card\" href=\"/fr/methodology/app\"><h3>Méthode application</h3><p>Pipeline data, limites 13F, quality warnings, scope Confluence et frontière de validation.</p></a>"
            "<a class=\"doc-card\" href=\"/fr/methodology/mcp\"><h3>Méthode MCP</h3><p>Contrat outil, gating Pro, fail-closed, readiness x402 et sûreté agents.</p></a>"
            "<a class=\"doc-card\" href=\"/fr/validation\"><h3>Pack validation</h3><p>Évidence mécanique, métriques descriptives, hashes et non-claims explicites.</p></a></section>"
            "<section class=\"doc-section\"><h2>Mode d'emploi</h2><div class=\"runbook\">"
            "<div class=\"runstep\"><b>01 · Confirmer</b><span>Ouvrir le statut et vérifier LIVE, SHA et trimestre 13F.</span></div>"
            "<div class=\"runstep\"><b>02 · Screener</b><span>Utiliser Cockpit, Signaux, Fonds et Titres pour bâtir la file research.</span></div>"
            "<div class=\"runstep\"><b>03 · Inspecter</b><span>Suivre les accessions SEC, le contexte manager, le recoupement Form 4 et les warnings.</span></div>"
            "<div class=\"runstep\"><b>04 · Décider</b><span>Décider hors 13FLOW, avec votre modèle et vos limites de risque.</span></div></div></section>"
        )
        return _html_response("Méthodologie", body, lang="fr", canonical_path="/methodology")

    @app.get("/fr/methodology/app")
    def app_methodology_page_fr():
        payload = app_methodology_payload()
        state = payload.get("current_state") or {}
        counts = state.get("counts") or {}
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Méthodologie application</div>"
            "<h1>Contrat d'interprétation</h1>"
            "<p class=\"doc-lede\">13FLOW sert une surface read-only issue de SEC EDGAR avec liens sources, quality warnings et limites visibles. Le score Confluence reste un ranking ordinal, pas une probabilité.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/methodology/app\">Contrat JSON</a><a class=\"pill\" href=\"/fr/validation\">Validation</a></div></div>"
            "<aside class=\"doc-panel\"><h3>État courant</h3>"
            f"<p><span class=\"pill\">fonds:{html_escape(str(counts.get('funds') or 'public'))}</span>"
            f"<span class=\"pill\">filings:{html_escape(str(counts.get('filings') or 'MCP'))}</span></p>"
            f"<p class=\"meta\">sha={html_escape(payload['git_sha'][:12])}</p></aside></section>"
            "<section class=\"doc-section\"><h2>À retenir</h2><ul>"
            "<li>Les 13F sont retardés et incomplets par construction.</li>"
            "<li>Les mappings CUSIP/ticker restent accompagnés de provenance et de warnings.</li>"
            "<li>Les signaux priorisent une revue, ils ne remplacent pas l'analyse.</li>"
            "<li>Les contrats JSON sont la source pour les agents et notebooks.</li></ul></section>"
        )
        return _html_response("Méthode application", body, lang="fr", canonical_path="/methodology/app")

    @app.get("/fr/methodology/mcp")
    def mcp_methodology_page_fr():
        payload = mcp_methodology_payload()
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Méthodologie MCP</div>"
            "<h1>Contrat MCP</h1>"
            "<p class=\"doc-lede\">Les outils publics MCP restent read-only. Les outils privés doivent échouer proprement sans credential valide, et exposer la frontière produit au lieu de laisser l'agent inventer.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"/api/methodology/mcp\">Contrat JSON</a><a class=\"pill\" href=\"/fr/developers\">Docs développeurs</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Frontière</h3>"
            f"<p><span class=\"pill\">x402:{html_escape(payload['security']['x402'])}</span></p>"
            f"<p class=\"meta\">sha={html_escape(payload['git_sha'][:12])}</p></aside></section>"
            "<section class=\"doc-section\"><h2>Règles MCP</h2><ul>"
            "<li>Les outils publics ne doivent pas exiger de compte navigateur.</li>"
            "<li>Les outils privés échouent fermés sans credential valide.</li>"
            "<li>Les réponses exposent statut produit, validation boundary et warnings qualité.</li>"
            "<li>Aucune sortie outil ne doit se présenter comme alpha validé ou recommandation.</li></ul></section>"
        )
        return _html_response("Méthode MCP", body, lang="fr", canonical_path="/methodology/mcp")

    @app.get("/fr/faq")
    def faq_fr():
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Questions fréquentes</div>"
            "<h1>Deux filings. Une piste de recherche.</h1>"
            "<p class=\"doc-lede\">13FLOW lit des filings publics SEC: les portefeuilles 13F déclarés par les institutionnels et les transactions Form 4 publiées par les insiders. Le produit cherche les zones où ces pistes indépendantes se recoupent.</p></div>"
            "<aside class=\"doc-panel\"><h3>Réponse courte</h3><p>13FLOW est un screen research sourcé, pas un conseil en investissement.</p></aside></section>"
            "<section class=\"doc-grid\">"
            "<div class=\"doc-card\"><h3>13F · Institutions</h3><p>Les managers au-dessus de 100 M$ en titres déclarables publient des portefeuilles 13F trimestriels. 13FLOW reconstruit holdings, mouvements et accessions sources.</p></div>"
            "<div class=\"doc-card\"><h3>Form 4 · Insiders</h3><p>Les insiders déclarent rapidement certaines transactions. Le score se concentre sur les transactions P/S à intention de marché et exclut les attributions mécaniques.</p></div>"
            "<div class=\"doc-card\"><h3>Confluence v1</h3><p>Quand des fonds suivis accumulent un titre et que des insiders achètent, 13FLOW classe ce recoupement comme écran exploratoire.</p></div></section>"
            "<section class=\"doc-section\"><h2>FAQ</h2><div class=\"mini-list\">"
            "<div><b>Le score est-il calibré ?</b> Non. Confluence v1 est un ranking ordinal heuristique, pas une probabilité ni un rendement attendu.</div>"
            "<div><b>D'où viennent les données ?</b> Du dataset local dérivé de SEC EDGAR, avec Form 4 quand un provider live ou précomputé est configuré.</div>"
            "<div><b>Quelles transactions insiders comptent ?</b> Les achats/ventes P/S open-market ou privés traités comme intention de marché.</div>"
            "<div><b>Est-ce un conseil en investissement ?</b> Non. Les décisions restent sous votre responsabilité.</div></div></section>"
            "<section class=\"doc-section\"><h2>Continuer</h2><p><a class=\"pill cta\" href=\"/signals\">Voir les signaux</a> <a class=\"pill\" href=\"/fr/methodology\">Méthodologie</a></p></section>"
        )
        return _html_response("FAQ", body, lang="fr", canonical_path="/faq")

    @app.get("/fr/about")
    def about_page_fr():
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\">"
            "<div class=\"kicker\">À propos de 13FLOW</div>"
            "<h1>Intelligence filing, construite dans le labo l0g</h1>"
            "<p class=\"doc-lede\">13FLOW est opéré par l0g: un laboratoire indépendant de recherche et de data, centré sur le risque macro, les marchés, les données publiques et l'intelligence financière machine-readable.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"https://l0g.fr/\" rel=\"noopener\">Visiter l0g.fr</a> "
            "<a class=\"pill\" href=\"/fr/methodology\">Méthodologie</a> <a class=\"pill\" href=\"/fr/validation\">Validation</a> <a class=\"pill\" href=\"/fr/developers\">API</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Ce que fait 13FLOW</h3><div class=\"mini-list\">"
            "<div><b>Pression 13F.</b> Les holdings institutionnels sont structurés depuis SEC EDGAR, avec accessions sources et flags qualité.</div>"
            "<div><b>Contexte Form 4.</b> L'activité insiders est jointe lorsqu'elle aide un analyste à trier une file research.</div>"
            "<div><b>Surfaces API et MCP.</b> Les endpoints publics read-only exposent les mêmes limites aux dashboards, notebooks et agents.</div>"
            "</div></aside></section>"
            "<section class=\"doc-metrics\">"
            "<div class=\"doc-metric\"><b>SEC EDGAR</b><span>source publique primaire</span></div>"
            "<div class=\"doc-metric\"><b>Read-only</b><span>site public ouvert, sans compte navigateur</span></div>"
            "<div class=\"doc-metric\"><b>Auditable</b><span>statut, méthode et contrats API</span></div>"
            "<div class=\"doc-metric\"><b>l0g</b><span>labo research derrière le produit</span></div></section>"
            "<section class=\"doc-section\"><h2>Qu'est-ce que l0g ?</h2>"
            "<p><a href=\"https://l0g.fr/\" rel=\"noopener\">l0g</a> est un projet de recherche ouverte qui transforme des données publiques macro, marché et réglementaires en dashboards, notes de méthodologie, endpoints machine-readable et analyses sourcées.</p>"
            "<p>13FLOW est l'un de ces outils: là où l0g.fr suit les régimes macro, le risque dette et les jeux de données publics, 13FLOW se concentre sur les filings SEC, les holdings 13F, les disclosures Form 4, les warnings qualité et les surfaces d'intégration.</p></section>"
            "<section class=\"doc-section\"><h2>Pourquoi ça existe</h2>"
            "<div class=\"split\"><div class=\"doc-card\"><h3>Pour les analystes</h3><p>Réduire le bruit des filings SEC en une file vérifiable: qui a bougé, quel issuer change, quelle source le prouve et où la donnée peut se tromper.</p></div>"
            "<div class=\"doc-card\"><h3>Pour les builders</h3><p>Exposer des contrats read-only stables pour dashboards, notebooks et agents sans prétendre que le signal est un alpha validé.</p></div></div>"
            "<div class=\"callout\" style=\"margin-top:12px\"><strong>La posture produit est conservatrice.</strong> 13FLOW priorise workflow, structure et auditabilité. Il ne promet pas un signal magique de trading.</div></section>"
            "<section class=\"doc-section\"><h2>Liens utiles</h2><div class=\"doc-grid\">"
            "<a class=\"doc-card\" href=\"https://l0g.fr/\" rel=\"noopener\"><h3>l0g.fr</h3><p>L'écosystème research et éditorial derrière 13FLOW.</p></a>"
            "<a class=\"doc-card\" href=\"/fr/methodology\"><h3>Méthodologie</h3><p>Comment interpréter l'app et les couches MCP.</p></a>"
            "<a class=\"doc-card\" href=\"/fr/legal\"><h3>Mentions légales et RGPD</h3><p>Éditeur, vie privée, droits RGPD, sources et responsabilité.</p></a></div></section>"
        )
        return _html_response("À propos", body, lang="fr", canonical_path="/about")

    @app.get("/fr/legal")
    def legal_fr():
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\">"
            "<div class=\"kicker\">Mentions légales, vie privée et RGPD</div>"
            "<h1>Conditions claires pour un outil public de recherche filing</h1>"
            "<p class=\"doc-lede\">13FLOW est une interface indépendante et read-only sur des filings publics SEC EDGAR. Cette page couvre l'identité éditeur, les droits RGPD, les logs, cookies, sources et limites de responsabilité.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"mailto:admin@toonux.com\">Contacter l'éditeur</a> "
            "<a class=\"pill\" href=\"/fr/security\">Sécurité</a> <a class=\"pill\" href=\"/api/live-status\">Statut live</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Version courte</h3><div class=\"mini-list\">"
            "<div><b>Pas de compte public.</b> Le site ouvert ne demande ni inscription, ni login navigateur, ni profil.</div>"
            "<div><b>Pas de tracking publicitaire.</b> Les pages publiques n'utilisent pas de pixels sociaux ni de cookies analytics tiers.</div>"
            "<div><b>Sources publiques.</b> 13FLOW structure des filings SEC EDGAR et expose des surfaces research sourcées.</div></div></aside></section>"
            "<section class=\"doc-metrics\">"
            "<div class=\"doc-metric\"><b>Éditeur</b><span>l0g / bluetouff</span></div>"
            "<div class=\"doc-metric\"><b>Contact</b><span>admin@toonux.com</span></div>"
            "<div class=\"doc-metric\"><b>Source</b><span>filings publics SEC EDGAR</span></div>"
            "<div class=\"doc-metric\"><b>Mise à jour</b><span>2026-07-19</span></div></section>"
            "<section class=\"doc-section\"><h2>Éditeur et entité derrière 13FLOW</h2>"
            "<p>13FLOW est opéré et publié par <a href=\"https://l0g.fr/\" rel=\"noopener\">l0g</a>, projet indépendant de recherche et de données sur la macroéconomie, les marchés, les sources publiques, le risque systémique et l'intelligence financière machine-readable. Le projet est porté par bluetouff.</p>"
            "<div class=\"mini-list\"><div><b>Site:</b> https://13flow.eu</div><div><b>Contact et demandes de droits:</b> <a href=\"mailto:admin@toonux.com\">admin@toonux.com</a></div>"
            "<div><b>Relation aux tiers:</b> 13FLOW n'est pas affilié à la SEC, aux fonds suivis, aux issuers ou aux fournisseurs de données tiers mentionnés.</div></div></section>"
            "<section class=\"doc-section\"><h2>Données personnelles et RGPD</h2>"
            "<p>Le site public 13FLOW est conçu comme une surface low-data et read-only. Il ne demande pas de compte public, ne crée pas de profil visiteur et ne pose pas de cookies publicitaires ou analytics comportementaux.</p>"
            "<div class=\"split\"><div class=\"doc-card\"><h3>Données pouvant être traitées</h3><ul><li>Logs techniques: IP, timestamp, URL demandée, code statut et user-agent.</li><li>Signaux sécurité et anti-abus nécessaires à l'exploitation.</li><li>Messages envoyés volontairement par email.</li><li>Pour une intégration privée: organisation, contact, key id, endpoint, scope, statut et métadonnées d'audit.</li></ul></div>"
            "<div class=\"doc-card\"><h3>Finalités</h3><ul><li>Opérer le site public et les APIs.</li><li>Sécuriser le service et prévenir les abus.</li><li>Répondre aux demandes légales, privacy, support ou research.</li><li>Administrer une intégration API privée quand un accord existe.</li></ul></div></div>"
            "<p class=\"callout\" style=\"margin-top:12px\"><strong>Base légale.</strong> Intérêt légitime pour la sécurité et l'opération du service, consentement lorsque vous contactez volontairement l'éditeur, obligation légale si applicable.</p></section>"
            "<section class=\"doc-section\"><h2>Statistiques publiques des agents MCP</h2>"
            "<p>La page <a href=\"/fr/agents\">/fr/agents</a> utilise un compteur distinct des logs techniques. Il conserve seulement des agrégats journaliers UTC par famille client fixe et nom de tool enregistré.</p>"
            "<p>Ce compteur ne conserve ni adresse IP, ni user-agent HTTP, ni version client, ni arguments, prompts, réponses, clés ou identifiants client bruts. Une initialisation est un handshake MCP et ne représente pas un utilisateur unique.</p></section>"
            "<section class=\"doc-section\"><h2>Vos droits</h2>"
            "<p>Au titre du RGPD, vous pouvez demander accès, rectification, effacement, limitation, opposition et portabilité lorsque c'est applicable. Écrivez à <a href=\"mailto:admin@toonux.com\">admin@toonux.com</a>. Une vérification raisonnable d'identité peut être demandée.</p>"
            "<p>En cas de désaccord, vous pouvez contacter l'autorité française: <a href=\"https://www.cnil.fr/\" rel=\"noopener\">CNIL</a>.</p></section>"
            "<section class=\"doc-section\"><h2>Cookies, tiers et conservation</h2>"
            "<div class=\"split\"><div class=\"doc-card\"><h3>Cookies et trackers</h3><p>Le site public n'utilise pas de cookies publicitaires, pixels sociaux ou tags analytics tiers. Les polices sont auto-hébergées.</p></div>"
            "<div class=\"doc-card\"><h3>Conservation</h3><p>Les logs techniques et traces d'audit sont conservés seulement le temps nécessaire à la sécurité, fiabilité, prévention des abus, preuve légale ou administration active.</p></div></div>"
            "<p class=\"meta\">Les liens externes, dont l0g.fr, SEC.gov, GitHub ou CNIL, ne sont contactés que si vous les ouvrez.</p></section>"
            "<section class=\"doc-section\"><h2>Données et sources</h2>"
            "<p>13FLOW agrège, formate et relie des filings publics SEC EDGAR, notamment les holdings institutionnels 13F-HR et les ownership reports Form 4. 13FLOW ne possède pas les filings SEC sous-jacents et ne les présente pas comme une donnée propriétaire.</p>"
            "<p>Délais de filing, amendements, erreurs issuer, tickers manquants, gaps CUSIP et incohérences source peuvent exister. Vérifiez via les accessions, la méthodologie et les endpoints de validation.</p></section>"
            "<section class=\"doc-section\"><h2>Pas de conseil en investissement</h2>"
            "<p>13FLOW est un outil de screening et de recherche. Scores, rankings, vues Confluence et réponses API ne constituent pas des recommandations personnalisées, conseils d'investissement, sollicitations, guidances d'exécution, probabilités ou promesses de performance.</p></section>"
        )
        return _html_response("Mentions légales", body, lang="fr", canonical_path="/legal")

    @app.get("/fr/buyer-pack")
    def buyer_pack_page_fr():
        payload = buyer_pack_payload()
        snapshot = payload["snapshot"]
        evidence = "".join(
            f"<li><a href=\"{html_escape(item['href'], quote=True)}\">{html_escape(item['label'])}</a></li>"
            for item in payload["evidence_links"]
        )
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\"><div class=\"kicker\">Pack recherche</div>"
            "<h1>13FLOW Pack de revue research</h1>"
            "<p class=\"doc-lede\">Version partageable pour évaluer 13FLOW comme surface de recherche ouverte: statut, preuves, limites, questions de revue et frontière juridique.</p></div>"
            f"<aside class=\"doc-panel\"><h3>Status</h3><p><span class=\"pill\">{html_escape(payload['status'])}</span></p><p class=\"meta\">read_only=true · public_validation_claim=false</p></aside></section>"
            "<section class=\"doc-metrics\">"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('funds') or 0))}</b><span>fonds suivis</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('trusted_funds') or 0))}</b><span>fonds trusted</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('latest_13f_quarter') or '-'))}</b><span>dernier 13F</span></div>"
            f"<div class=\"doc-metric\"><b>{html_escape(str(snapshot.get('artifact_tickers') or 0))}</b><span>tickers artifact</span></div></section>"
            "<div class=\"split\"><section class=\"panel\"><h2>Ce que le pack prouve</h2><ul><li>État live et données publiques vérifiables.</li><li>Frontière claire: pas de claim performance, pas de conseil en investissement.</li><li>Sandbox public utilisable pour vérifier les contrats API.</li></ul></section>"
            "<section class=\"panel\"><h2>Ce que le pack ne prouve pas</h2><ul><li>Pas de promesse de rendement.</li><li>Pas de couverture exhaustive.</li><li>Pas de SLA ni redistribution sans accord.</li><li>Pas d'alpha validé.</li></ul></section></div>"
            f"<div class=\"panel\" style=\"margin-top:18px\"><h2>Liens de preuve</h2><ul>{evidence}</ul></div>"
            "<p class=\"lede action-row\"><a class=\"pill\" href=\"/api/buyer-pack\">JSON research pack</a> <a class=\"pill\" href=\"/api/buyer-pack.md\">Markdown export</a> <a class=\"pill\" href=\"/fr/sandbox\">Sandbox builders</a></p>"
        )
        return _html_response("Pack recherche", body, lang="fr", canonical_path="/buyer-pack")

    @app.get("/fr/legal/pro-api")
    def pro_api_terms_page_fr():
        return redirect("/legal", code=302)

    _FONT_DIR = os.path.join(os.path.dirname(dash), "assets", "fonts")

    @app.get("/assets/fonts/<path:filename>")
    def font_asset(filename):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", filename or ""):
            abort(404)
        if not filename.endswith((".css", ".ttf", ".woff2")):
            abort(404)
        resp = send_from_directory(_FONT_DIR, filename)
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    @app.get("/app")
    def app_dashboard():
        return _serve_html(dash)

    @app.get("/confluence")
    def confluence_app_alias():
        return redirect("/app#confluence", code=302)

    @app.get("/")
    def index():
        live = live_status_payload()
        product = product_status_payload()
        validation = product["validation"]
        artifact = validation["current_artifact"]
        counts = live["counts"]
        status_label = "LIVE EDGAR" if live["public_state"] == "LIVE" and not live["uses_synthetic_data"] else live["public_state"]
        coverage = live.get("coverage") or {}
        coverage_value = coverage.get("overall_value_share")
        coverage_label = "-" if coverage_value is None else f"{float(coverage_value) * 100:.1f}%"
        quality = live.get("quality_summary") or {}
        data_as_of = live.get("data_as_of") or "unknown"
        latest_q = live.get("latest_13f_quarter") or "unknown"
        sha_short = live["git_sha"][:12]
        body = (
            "<section class=\"home-hero\"><div class=\"home-copy\">"
            "<div class=\"home-eyebrow\">"
            f"<span id=\"srcText\" class=\"pill\">{html_escape(status_label.replace('LIVE EDGAR', 'LIVE · EDGAR'))}</span>"
            "<span>13F x Form 4</span><span>Sandbox public</span><span>Open research surface</span></div>"
            "<h1>13FLOW</h1>"
            "<p class=\"home-lede\">A source-linked SEC-filings trust layer for agent builders and research operations teams that need 13F ownership, bounded Form 4 context, quality warnings and API/MCP contracts before a workflow cites the data.</p>"
            "<div class=\"home-proof\">"
            f"<div class=\"proof-item\"><b>{html_escape(str(counts.get('funds') or 0))}</b><span>tracked funds</span></div>"
            f"<div class=\"proof-item\"><b>{html_escape(str(counts.get('filings') or 0))}</b><span>SEC filings</span></div>"
            f"<div class=\"proof-item\"><b>{html_escape(coverage_label)}</b><span>value coverage</span></div>"
            f"<div class=\"proof-item\"><b>{html_escape(latest_q)}</b><span>latest 13F quarter</span></div>"
            "</div><div class=\"home-actions\">"
            "<a class=\"button\" href=\"/app\">Open research app</a>"
            "<a class=\"button secondary\" href=\"/signals\">Open Signals</a>"
            "<a class=\"button secondary\" href=\"/sandbox\">Try sandbox</a>"
            "<a class=\"button secondary\" href=\"/trust-artifact\">Trust artifact</a></div></div>"
            "<aside class=\"cockpit-shot\" aria-label=\"13FLOW cockpit preview\">"
            "<div class=\"shot-top\"><div><div class=\"shot-title\">Research queue</div>"
            "<div class=\"meta\">Evidence first, claims bounded, API-ready</div></div>"
            f"<span class=\"shot-live\">{html_escape(status_label.replace('LIVE EDGAR', 'LIVE · EDGAR'))}</span></div>"
            "<div class=\"shot-grid\"><div class=\"quadrant\">"
            "<span class=\"axis y\">Form 4 overlap</span><div class=\"axis x\"><span>Low fund pressure</span><span>High fund pressure</span></div>"
            "<span class=\"bubble b1\">SIG</span><span class=\"bubble b2\">13F</span><span class=\"bubble b3\">F4</span>"
            "</div><div class=\"watchlist\">"
            "<div class=\"watch-row\"><b>QUEUE</b><span>Fresh institutional accumulation</span><i>ranked</i></div>"
            "<div class=\"watch-row\"><b>SOURCE</b><span>Accession, filing date, issuer context</span><i>linked</i></div>"
            "<div class=\"watch-row\"><b>FORM 4</b><span>Open-market insider overlap</span><i>bounded</i></div>"
            "<div class=\"watch-row\"><b>DQ</b><span>AUM and unit-scale warnings</span><i>visible</i></div>"
            "</div></div></aside></section>"
            "<section class=\"trust-band\">"
            f"<div><b>Live data status: {html_escape(status_label)}.</b><span>uses_synthetic_data={str(live['uses_synthetic_data']).lower()} · data_as_of={html_escape(data_as_of)}</span></div>"
            f"<div><b>/api/funds serves {html_escape(str(counts.get('funds') or 0))} funds</b><span>filings={html_escape(str(counts.get('filings') or 0))}; latest_rows={html_escape(str(counts.get('latest_filings') or 0))}</span></div>"
            f"<div><b>latest 13F quarter {html_escape(latest_q)}</b><span>SHA {html_escape(sha_short)}</span></div>"
            f"<div><b>{html_escape(str(quality.get('aum_jump_warnings') or 0))} quality warnings</b><span>{html_escape(str(quality.get('unit_scale_candidates') or 0))} unit-scale candidates</span></div>"
            "</section>"
            "<section class=\"section-head\"><div><div class=\"kicker\">Professional workflow</div><h2>Built for builders who need evidence first</h2></div>"
            "<p>13FLOW should feel like a compact trust layer: instant sandbox, visible limitations and source-linked evidence before any workflow relies on it.</p></section>"
            "<div class=\"journey\">"
            "<a class=\"step\" href=\"/app#confluence\"><div class=\"n\">01 · Triage</div><h3>Signal cockpit</h3><p>Prioritize names where 13F pressure and Form 4 activity overlap, then drill into source evidence.</p></a>"
            "<a class=\"step\" href=\"/funds\"><div class=\"n\">02 · Validate</div><h3>Fund and issuer context</h3><p>Check who moved, what changed, reported values, accessions and quality flags before a model update.</p></a>"
            "<a class=\"step\" href=\"/developers\"><div class=\"n\">03 · Integrate</div><h3>API and agent surfaces</h3><p>Use read-only endpoints, OpenAPI, sandbox probes and the minimal MCP boundary for downstream workflows.</p></a>"
            "</div>"
            "<section class=\"buyer-strip\">"
            "<div><b>Agent builders</b><span>Source-linked filing context agents can cite without losing the boundary.</span></div>"
            "<div><b>Research ops</b><span>Read-only contracts, status endpoints and workflow-ready evidence.</span></div>"
            "<div><b>Compliance</b><span>Methodology, limitations and legal terms are visible before access.</span></div>"
            "<div><b>Open boundary</b><span>Public pages stay read-only and source-linked; admin surfaces remain private.</span></div>"
            "</section>"
            "<section class=\"boundary\">"
            "<div class=\"panel\"><h3>What is live</h3><ul>"
            "<li>Read-only public 13F data from SEC EDGAR-derived local storage.</li>"
            "<li>Trust-layer artifact broader than the legacy 25-ticker validation sample when live holdings allow.</li>"
            "<li>Public API, MCP public tools, methodology contracts and status pages.</li></ul>"
            "<p><a class=\"pill\" href=\"/funds\">Funds</a> <a class=\"pill\" href=\"/stocks\">Stocks</a> "
            "<a class=\"pill\" href=\"/signals\">Signals</a> <a class=\"pill\" href=\"/api/openapi.json\">OpenAPI</a></p></div>"
            "<div class=\"panel\"><h3>What is not claimed</h3><ul>"
            "<li>No validated alpha claim.</li><li>No probability or expected-return model.</li>"
            "<li>No complete view of shorts, non-US books, full derivatives or intra-quarter fund trading.</li>"
            "<li>No exhaustive insider-only or distribution universe yet.</li>"
            "<li>No investment advice or performance promise.</li><li>No standalone MCP product claim.</li><li>No private entitlement or SLA from public pages.</li>"
            "<li>No SLA or redistribution right without written agreement.</li></ul>"
            f"<p><span class=\"pill\">{html_escape(validation['status'])}</span> "
            f"<span class=\"pill\">rows={html_escape(str(artifact['row_count']))}; tickers={html_escape(str(artifact['ticker_count']))}; row_errors={html_escape(str(artifact['row_error_count']))}</span></p>"
            "<p><a class=\"pill\" href=\"/validation\">Validation evidence</a> "
            "<a class=\"pill\" href=\"/methodology\">Methodology</a> "
            "<a class=\"pill\" href=\"/status\">Status</a> "
            "<a class=\"pill\" href=\"/faq\">FAQ</a></p></div></section>"
        )
        return _html_response("Home", body)

    @app.get("/dashboard.html")
    def dashboard_alias():
        return redirect("/app", code=301)

    _FAQ = os.path.join(os.path.dirname(dash), "faq.html")

    @app.get("/faq")
    def faq():
        return _serve_html(_FAQ)

    @app.get("/faq.html")
    def faq_legacy_alias():
        return redirect("/faq", code=301)

    @app.get("/about")
    def about_page():
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\">"
            "<div class=\"kicker\">About 13FLOW</div>"
            "<h1>Filing intelligence, built in the l0g lab</h1>"
            "<p class=\"doc-lede\">13FLOW is operated by l0g: an independent research and data lab "
            "focused on macro risk, markets, public data and machine-readable financial intelligence.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"https://l0g.fr/\" rel=\"noopener\">Visit l0g.fr</a> "
            "<a class=\"pill\" href=\"/methodology\">Methodology</a> "
            "<a class=\"pill\" href=\"/validation\">Validation</a> "
            "<a class=\"pill\" href=\"/developers\">API</a></div></div>"
            "<aside class=\"doc-panel\"><h3>What 13FLOW does</h3>"
            "<div class=\"mini-list\">"
            "<div><b>13F pressure.</b> Institutional holdings are structured from SEC EDGAR filings, with source accessions and quality flags.</div>"
            "<div><b>Form 4 context.</b> Insider activity is joined where it can help a human analyst triage a research queue.</div>"
            "<div><b>API and MCP surfaces.</b> Public read-only endpoints expose the same boundaries to dashboards, notebooks and agent workflows.</div>"
            "</div></aside></section>"
            "<section class=\"doc-metrics\">"
            "<div class=\"doc-metric\"><b>SEC EDGAR</b><span>Primary public source for filings</span></div>"
            "<div class=\"doc-metric\"><b>Read-only</b><span>Open public build, no browser account</span></div>"
            "<div class=\"doc-metric\"><b>Auditable</b><span>Status, methodology and API contracts</span></div>"
            "<div class=\"doc-metric\"><b>l0g</b><span>Research lab behind the product</span></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>What is l0g?</h2>"
            "<p><a href=\"https://l0g.fr/\" rel=\"noopener\">l0g</a> is an independent open research project "
            "that turns public macro, market and regulatory data into dashboards, methodology notes, "
            "machine-readable endpoints and source-linked analysis. Its work is deliberately source-first: "
            "primary data is preferred, methods are documented, and uncertainty is kept visible instead of being hidden behind a glossy score.</p>"
            "<p>13FLOW is one of those tools. Where l0g.fr tracks macro regimes, debt risk and public datasets, "
            "13FLOW focuses on SEC filing intelligence: 13F institutional ownership, Form 4 insider disclosures, "
            "data-quality warnings and integration surfaces for analysts who want evidence before narrative.</p></section>"
            "<section class=\"doc-section\"><h2>Why this exists</h2>"
            "<div class=\"split\"><div class=\"doc-card\"><h3>For analysts</h3>"
            "<p>Reduce SEC filing noise into a reviewable queue: who moved, which issuer changed, what source filing supports it, and where the data can be wrong.</p></div>"
            "<div class=\"doc-card\"><h3>For builders</h3>"
            "<p>Expose stable read-only contracts for dashboards, notebooks and agent workflows without pretending the signal is validated alpha.</p></div></div>"
            "<div class=\"callout\" style=\"margin-top:12px\"><strong>The product stance is conservative.</strong> "
            "13FLOW prioritizes workflow, structure and auditability. It does not present a magic trading signal, a probability model or a performance promise.</div></section>"
            "<section class=\"doc-section\"><h2>Operating principles</h2>"
            "<div class=\"runbook\">"
            "<div class=\"runstep\"><b>01</b><span>Use public regulatory sources first, especially SEC EDGAR for the filing layer.</span></div>"
            "<div class=\"runstep\"><b>02</b><span>Show the boundary: delayed 13F snapshots, incomplete short exposure, mapping gaps and Form 4 limits.</span></div>"
            "<div class=\"runstep\"><b>03</b><span>Keep human-readable pages and machine-readable contracts aligned.</span></div>"
            "<div class=\"runstep\"><b>04</b><span>Separate evidence from claims: validation pages say what is proven and what is still only a hypothesis.</span></div>"
            "</div></section>"
            "<section class=\"doc-section\"><h2>Useful links</h2>"
            "<div class=\"doc-grid\">"
            "<a class=\"doc-card\" href=\"https://l0g.fr/\" rel=\"noopener\"><h3>l0g.fr</h3><p>The research lab and editorial ecosystem behind 13FLOW.</p></a>"
            "<a class=\"doc-card\" href=\"/methodology\"><h3>Methodology</h3><p>How the application and MCP layers should be interpreted.</p></a>"
            "<a class=\"doc-card\" href=\"/legal\"><h3>Legal and GDPR</h3><p>Publisher, privacy, RGPD rights, source and liability boundary.</p></a>"
            "</div></section>"
        )
        return _html_response("About", body)

    @app.get("/legal")
    def legal():
        body = (
            "<section class=\"doc-hero\"><div class=\"doc-copy\">"
            "<div class=\"kicker\">Legal, privacy and RGPD</div>"
            "<h1>Clear terms for a public filing research tool</h1>"
            "<p class=\"doc-lede\">13FLOW is an independent read-only research interface over public SEC EDGAR filings. "
            "This page covers publisher identity, GDPR / RGPD rights, logs, cookies, source boundaries and liability.</p>"
            "<div class=\"actions\"><a class=\"pill cta\" href=\"mailto:admin@toonux.com\">Contact publisher</a> "
            "<a class=\"pill\" href=\"/security\">Security posture</a> "
            "<a class=\"pill\" href=\"/api/live-status\">Live status</a></div></div>"
            "<aside class=\"doc-panel\"><h3>Short version</h3><div class=\"mini-list\">"
            "<div><b>No public account.</b> The open site does not require registration, browser login or profile creation.</div>"
            "<div><b>No ad tracking.</b> Public pages do not rely on advertising pixels, social embeds or third-party analytics cookies.</div>"
            "<div><b>Public sources.</b> 13FLOW structures SEC EDGAR filings and exposes source-linked research surfaces.</div>"
            "</div></aside></section>"
            "<section class=\"doc-metrics\">"
            "<div class=\"doc-metric\"><b>Publisher</b><span>l0g / bluetouff</span></div>"
            "<div class=\"doc-metric\"><b>Contact</b><span>admin@toonux.com</span></div>"
            "<div class=\"doc-metric\"><b>Source</b><span>SEC EDGAR public filings</span></div>"
            "<div class=\"doc-metric\"><b>Updated</b><span>2026-07-19</span></div>"
            "</section>"
            "<section class=\"doc-section\"><h2>Publisher and entity behind 13FLOW</h2>"
            "<p>13FLOW is operated and published by <a href=\"https://l0g.fr/\" rel=\"noopener\">l0g</a>, "
            "an independent research and data project focused on macroeconomics, markets, public sources, "
            "systemic risk and machine-readable financial intelligence. The project is run by bluetouff.</p>"
            "<div class=\"mini-list\">"
            "<div><b>Site:</b> https://13flow.eu</div>"
            "<div><b>Contact and rights requests:</b> <a href=\"mailto:admin@toonux.com\">admin@toonux.com</a></div>"
            "<div><b>Relationship to third parties:</b> 13FLOW is not affiliated with the SEC, tracked funds, issuers or third-party data providers mentioned on the site.</div>"
            "</div></section>"
            "<section class=\"doc-section\"><h2>Personal data and GDPR / RGPD</h2>"
            "<p>The public 13FLOW site is designed as a low-data read-only surface. It does not require a public user account, "
            "does not ask visitors to create a profile and does not set advertising or behavioral analytics cookies.</p>"
            "<div class=\"split\"><div class=\"doc-card\"><h3>Data that may be processed</h3><ul>"
            "<li>Technical server logs: IP address, timestamp, requested URL, status code and user-agent.</li>"
            "<li>Security and abuse signals needed to operate the service, rate-limit abuse and investigate incidents.</li>"
            "<li>Messages you send voluntarily by email, including your email address and the content of the request.</li>"
            "<li>For private operator-reviewed access only: organization, contact, key id, endpoint, scope, status and audit metadata needed to administer the API.</li>"
            "</ul></div><div class=\"doc-card\"><h3>Why it is processed</h3><ul>"
            "<li>Operate the public site and APIs.</li><li>Secure the service and prevent abuse.</li>"
            "<li>Respond to legal, privacy, support or research or operator requests.</li>"
            "<li>Administer scoped private API access when an operator-reviewed agreement exists.</li></ul></div></div>"
            "<p class=\"callout\" style=\"margin-top:12px\"><strong>Legal basis.</strong> Processing is based on legitimate interest for security and service operation, "
            "operator-reviewed private access discussions, consent where you voluntarily contact the publisher, and legal obligation where applicable.</p></section>"
            "<section class=\"doc-section\"><h2>Public MCP agent statistics</h2>"
            "<p>The <a href=\"/agents\">/agents</a> page uses a counter separate from technical server logs. It retains only UTC daily aggregates by fixed client family and registered tool name.</p>"
            "<p>This counter stores no IP address, HTTP user-agent, client version, arguments, prompts, responses, keys or raw client identifiers. An initialization is an MCP handshake and does not represent a unique user.</p></section>"
            "<section class=\"doc-section\"><h2>Your rights</h2>"
            "<p>Under the GDPR / RGPD, you can request access, rectification, erasure, restriction, objection and portability where applicable. "
            "Send requests to <a href=\"mailto:admin@toonux.com\">admin@toonux.com</a>. The request may require reasonable identity verification before disclosure or deletion.</p>"
            "<p>If you believe your request was not handled correctly, you can contact the French data protection authority: "
            "<a href=\"https://www.cnil.fr/\" rel=\"noopener\">CNIL</a>.</p></section>"
            "<section class=\"doc-section\"><h2>Cookies, third parties and retention</h2>"
            "<div class=\"split\"><div class=\"doc-card\"><h3>Cookies and trackers</h3>"
            "<p>The public research site does not use advertising cookies, social tracking pixels or third-party analytics tags. Fonts are self-hosted from the same domain.</p></div>"
            "<div class=\"doc-card\"><h3>Retention</h3>"
            "<p>Technical logs and audit records are kept only as long as needed for security, reliability, abuse prevention, legal evidence or active private administration.</p></div></div>"
            "<p class=\"meta\">External links, including l0g.fr, SEC.gov, GitHub or CNIL, are contacted only when you choose to open them.</p></section>"
            "<section class=\"doc-section\"><h2>Data and sources</h2>"
            "<p>13FLOW aggregates, formats and links public SEC EDGAR filings, including 13F-HR institutional holdings and Form 4 ownership reports. "
            "Those filings are public regulatory records. 13FLOW does not own the underlying SEC filings and does not sell raw SEC access as proprietary data.</p>"
            "<p>Filing delays, amendments, issuer mistakes, missing tickers, CUSIP mapping gaps and source inconsistencies can occur. "
            "Use accessions, methodology pages and validation endpoints to verify the evidence before relying on it.</p></section>"
            "<section class=\"doc-section\"><h2>No investment advice</h2>"
            "<p>13FLOW is a screening and research tool. Scores, rankings, Confluence views and API responses are not personalized recommendations, "
            "investment advice, solicitation, execution guidance, probability estimates or performance promises. You remain responsible for your own diligence, risk controls and regulatory framework.</p></section>"
            "<section class=\"doc-section\"><h2>Private access and operator boundary</h2>"
            "<p>The public site has no browser account creation, no public profile flow and no advertising tracker. Private operator/admin surfaces remain separated from public research pages.</p>"
            "<p><a class=\"pill\" href=\"/security\">Security posture</a> "
            "<a class=\"pill\" href=\"/sandbox\">Use the public sandbox</a></p></section>"
            "<section class=\"doc-section\"><h2>Intellectual property and liability</h2>"
            "<p>The 13FLOW interface, editorial text, name, product structure and logo are protected. Underlying SEC records remain reusable from their public source. "
            "13FLOW works to keep the site available and accurate, but cannot guarantee uninterrupted access, complete data, error-free filings, uninterrupted APIs or suitability for any investment process.</p></section>"
        )
        return _html_response("Legal, privacy and data terms", body)

    @app.get("/mentions-legales")
    @app.get("/mentions-legales.html")
    def mentions_legales():
        return redirect("/legal", code=301)

    return app


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="smartmoney.db")
    ap.add_argument("--host", default="127.0.0.1",
                    help="bind address (default localhost; this API has NO auth — do not "
                         "expose it directly, put it behind an authenticated reverse proxy)")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--value", action="store_true", help="enable live valuation (stooq)")
    ap.add_argument("--open", dest="open_mode", action="store_true",
                    help="open build: no auth, no billing, no alerts — public read-only screens only")
    ap.add_argument("--readonly", action="store_true",
                    help="open the database read-only (the web process cannot write it)")
    args = ap.parse_args()
    if args.readonly:
        os.environ["SMARTMONEY_DB_READONLY"] = "1"
    prov = None
    if args.value:
        from .prices import StooqProvider
        prov = StooqProvider()
    if args.host not in ("127.0.0.1", "localhost") and not args.open_mode:
        print("WARNING: binding to a non-local address. This API is unauthenticated; "
              "front it with auth + TLS before exposing it.", flush=True)
    # debug=False: never enable the Werkzeug debugger on a network-facing app (RCE).
    create_app(args.db, provider=prov, open_mode=args.open_mode).run(
        host=args.host, port=args.port, debug=False)
