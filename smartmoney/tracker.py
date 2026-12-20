"""
High-level tracker + freemium gating.

The freemium rule lives in one place so it's trivial to move server-side later:
free users watch up to FREE_TIER_FUND_LIMIT funds, no alerts; paid unlocks the rest.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from .diff import DiffReport, diff_portfolios
from .db import Store
from .edgar import EdgarClient, Filing
from .figi import OpenFigiClient, TickerCache, enrich_portfolio
from .resolver import CusipResolver, resolve_portfolio
from .parser import parse_info_table
from .portfolio import Portfolio, build_portfolio
from .registry import VERIFIED_CIKS, Fund

FREE_TIER_FUND_LIMIT = 3


class EntitlementError(Exception):
    pass


@dataclass
class Tier:
    name: str               # "free" | "paid"
    watched: list[str]      # fund labels the user follows

    @property
    def alerts_enabled(self) -> bool:
        return self.name == "paid"

    def assert_can_watch(self, label: str) -> None:
        if self.name == "paid":
            return
        if label in self.watched:
            return
        if len(self.watched) >= FREE_TIER_FUND_LIMIT:
            raise EntitlementError(
                f"Free tier follows {FREE_TIER_FUND_LIMIT} funds. "
                f"Upgrade to add '{label}'."
            )


class Tracker:
    def __init__(
        self,
        client: EdgarClient,
        figi: OpenFigiClient | None = None,
        cache: TickerCache | None = None,
        resolver: CusipResolver | None = None,
    ):
        self.client = client
        self.figi = figi
        self.cache = cache
        self.resolver = resolver

    def cik_for(self, fund: Fund) -> str:
        cik = fund.cik
        if cik:
            return cik.zfill(10)
        resolved = self.client.resolve_cik(fund.search_name)
        if not resolved:
            raise LookupError(f"Could not resolve CIK for '{fund.label}'")
        return resolved

    def portfolio_for_filing(self, fund: Fund, filing: Filing) -> Portfolio:
        if fund.cik and fund.cik.zfill(10) in VERIFIED_CIKS:
            from .repair import verified_portfolio
            if filing.cik != fund.cik.zfill(10):
                raise ValueError("Unexpected SEC filer")
            pf = verified_portfolio(self.client, filing, fund.label, quarantine=True)
            if filing.source_issue:
                return pf
        else:
            pf = self._table_portfolio(fund, filing)
        if self.resolver is not None:
            resolve_portfolio(pf, self.resolver)
        elif self.figi is not None:
            enrich_portfolio(pf, self.figi, self.cache)
        return pf

    def _table_portfolio(self, fund: Fund, filing: Filing) -> Portfolio:
        if filing.form == "13F-HR/A":
            self.client.fetch_amendment_metadata(filing)
        xml = self.client.fetch_info_table_xml(filing)
        raw = parse_info_table(xml)
        return build_portfolio(
            cik=filing.cik,
            fund_label=fund.label,
            report_date=filing.report_date,
            form=filing.form,
            raw=raw,
            filing_date=filing.filing_date,
        )

    def latest_filings(self, fund: Fund, limit: int = 2) -> list[Filing]:
        cik = self.cik_for(fund)
        # Skip amendments for the headline diff; they restate, not re-trade.
        filings = self.client.list_13f_filings(cik, include_amendments=False)
        return filings[:limit]

    def latest_diff(self, fund: Fund) -> DiffReport | None:
        """Diff the two most recent 13F-HR quarters. None if <2 quarters exist."""
        cik = self.cik_for(fund)
        if cik in VERIFIED_CIKS:
            with Store(":memory:") as store:
                self.sync_fund(store, fund, max_quarters=2)
                pair = store.latest_portfolios(cik)
                return diff_portfolios(pair[1], pair[0]) if len(pair) == 2 else None
        filings = self.latest_filings(fund, limit=2)
        if len(filings) < 2:
            return None
        curr = self.portfolio_for_filing(fund, filings[0])
        prev = self.portfolio_for_filing(fund, filings[1])
        return diff_portfolios(prev, curr)

    def sync_fund(self, store: Store, fund: Fund, max_quarters: int | None = None,
                  force: bool = False, report_date: str | None = None) -> int:
        """
        Backfill a fund into the store. By default, only filings not already persisted
        are fetched + parsed (and enriched, if a FIGI client is attached), so re-runs
        are cheap and pick up only the newest quarter each time. With force=True,
        persisted filings are re-fetched and replaced, which is useful after parser or
        normalization fixes. report_date narrows repair jobs to one quarter. Returns
        #saved/replaced.
        """
        pending = self.pending_filings(store, fund, max_quarters, force, report_date)
        return self.save_pending(store, fund, pending)

    def pending_filings(self, store: Store, fund: Fund, max_quarters, force, report_date):
        """Check the SEC index without opening a writer for an unchanged fund."""
        cik = self.cik_for(fund)
        if cik in VERIFIED_CIKS and max_quarters is not None and 0 < max_quarters <= 12 and not report_date:
            # Bound index pagination for high-volume issuers in the daily job.
            since = (date.today() - timedelta(days=93 * (max_quarters + 2))).isoformat()
            filings = self.client.list_13f_filings(cik, since=since)
            filings = [f for f in filings if f.report_date >= since]
        else:
            filings = self.client.list_13f_filings(cik, include_amendments=True)
        if report_date is not None:
            filings = [f for f in filings if f.report_date == report_date]
        quarters = sorted({f.report_date for f in filings}, reverse=True)
        if max_quarters is not None:
            quarters = quarters[:max_quarters]
        filings = sorted(
            (f for f in filings if f.report_date in quarters),
            key=lambda f: (f.report_date, f.filing_date or "", f.accession),
        )
        already = store.stored_accessions(cik) if not force else set()
        already -= store.unclassified_amendments(cik)
        return [f for f in filings if f.accession not in already]

    def save_pending(self, store: Store, fund: Fund, filings: list[Filing]) -> int:
        if not filings:
            return 0
        if self.cik_for(fund) in VERIFIED_CIKS:
            # Fetch and verify the whole chain before exposing any new base.
            pending = [(self.portfolio_for_filing(fund, f), f) for f in filings]
            if pending:
                store.save_filings(pending, manager=fund.manager)
            return len(pending)
        saved = 0
        for filing in filings:
            try:
                pf = self.portfolio_for_filing(fund, filing)
            except FileNotFoundError:
                continue  # 13F-NT / confidential filings with no info table
            store.save_portfolio(pf, filing, manager=fund.manager)
            saved += 1
        return saved
