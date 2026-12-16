"""
Reconstruct a clean portfolio from raw 13F holdings.

A single issuer can appear on many rows (different internal managers, voting
discretion, share lots). We aggregate to one line per economic position, keyed
by (cusip, put_call) so that long stock, puts, and calls on the same name stay
distinct — they're very different bets.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
import math

from .parser import RawHolding

# The SEC switched 13F <value> reporting from thousands to whole dollars with the
# 2022 amendments, first effective for filings submitted on/after this date.
DOLLARS_EFFECTIVE = date(2023, 1, 3)


def adjacent_quarters(previous: str, current: str) -> bool:
    """Only compare consecutive calendar quarter ends, including the year boundary."""
    try:
        end = date.fromisoformat(current)
        start = date(end.year, end.month - 2, 1)
        return (end.month % 3 == 0 and (end + timedelta(days=1)).day == 1
                and (start - timedelta(days=1)).isoformat() == previous)
    except (TypeError, ValueError, OverflowError):
        return False


@dataclass
class Position:
    cusip: str
    issuer: str
    title_of_class: str
    put_call: str           # '', 'Put', 'Call'
    value_usd: float        # normalized to actual USD
    shares: float
    weight: float = 0.0     # share of total portfolio value, 0..1
    ticker: str | None = None       # filled by enrichment (OpenFIGI / resolver chain)
    figi_name: str | None = None     # canonical instrument name from FIGI
    ticker_source: str | None = None # manual | openfigi | cusip_prefix | sec_name
    ticker_confidence: float | None = None
    sh_prn_type: str = "SH"

    @property
    def key(self) -> tuple[str, str]:
        return (self.cusip, self.put_call)


@dataclass
class Portfolio:
    cik: str
    fund_label: str
    report_date: str         # quarter end, YYYY-MM-DD
    form: str
    positions: dict[tuple[str, str], Position] = field(default_factory=dict)
    composition_status: str = "complete"
    source_accessions: list[str] = field(default_factory=list)
    unit_mismatch: bool = False

    @property
    def availability(self) -> str:
        if self.composition_status in {"unreconciled_table", "omitted_holdings", "overlapping_amendment"}:
            return self.composition_status
        if self.composition_status != "complete":
            return "incomplete_amendment_chain"
        if not self.has_holdings:
            return "no_usable_holdings"
        return "unit_mismatch" if self.unit_mismatch else "available"

    @property
    def total_value(self) -> float:
        return sum(p.value_usd for p in self.positions.values())

    @property
    def has_holdings(self) -> bool:
        return any(p.cusip and p.cusip != "000000000" and
                   math.isfinite(p.shares) and p.shares > 0 and
                   math.isfinite(p.value_usd) and p.value_usd > 0
                   for p in self.positions.values())

    def top(self, n: int = 20) -> list[Position]:
        return sorted(self.positions.values(), key=lambda p: p.value_usd, reverse=True)[:n]


def _parse_date(raw: str | None) -> date | None:
    try:
        return date.fromisoformat(str(raw)[:10])
    except (ValueError, TypeError):
        return None


def _value_multiplier(report_date: str, filing_date: str | None = None) -> float:
    filing_dt = _parse_date(filing_date)
    if filing_dt is not None:
        return 1.0 if filing_dt >= DOLLARS_EFFECTIVE else 1000.0

    report_dt = _parse_date(report_date)
    if report_dt is None:
        # Unknown period: assume modern (dollars). Better to under- than over-scale.
        return 1.0
    return 1.0 if report_dt >= DOLLARS_EFFECTIVE else 1000.0


def build_portfolio(
    cik: str,
    fund_label: str,
    report_date: str,
    form: str,
    raw: list[RawHolding],
    filing_date: str | None = None,
) -> Portfolio:
    mult = _value_multiplier(report_date, filing_date)
    pf = Portfolio(cik=cik, fund_label=fund_label, report_date=report_date, form=form)

    for h in raw:
        if not h.cusip or h.cusip == "000000000":
            continue
        key = (h.cusip, h.put_call)
        if h.sh_prn_type not in {"SH", "PRN"}:
            raise ValueError("Unknown 13F quantity unit")
        pos = pf.positions.get(key)
        if pos is None:
            pf.positions[key] = Position(
                cusip=h.cusip,
                issuer=h.name_of_issuer,
                title_of_class=h.title_of_class,
                put_call=h.put_call,
                value_usd=h.value * mult,
                shares=h.shares,
                sh_prn_type=h.sh_prn_type,
            )
        else:
            if pos.sh_prn_type != h.sh_prn_type:
                raise ValueError("Mixed 13F quantity units")
            pos.value_usd += h.value * mult
            pos.shares += h.shares

    total = pf.total_value
    if total > 0:
        for p in pf.positions.values():
            p.weight = p.value_usd / total
    return pf
