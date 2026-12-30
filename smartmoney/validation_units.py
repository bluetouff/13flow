"""Read-only, as-of unit reconciliation for historical 13F validation.

Inputs are reconciled original filings. Supply one aggregate per CUSIP for
shares only (no options or principal amounts), in the raw SEC reporting unit.
This module does not write to Store or change portfolio ingestion.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from statistics import median
from typing import Mapping

from .portfolio import DOLLARS_EFFECTIVE


@dataclass(frozen=True)
class ShareBook:
    cik: str
    accession: str
    period: date
    filed: date
    available: date
    # (share count, unscaled reported value), after aggregation
    positions: Mapping[str, tuple[int, int]]

    @property
    def legal_factor(self) -> int:
        return 1000 if self.filed < DOLLARS_EFFECTIVE else 1


@dataclass(frozen=True)
class UnitReview:
    status: str
    legal_factor: int
    adjustment: Decimal | None
    comparable: int
    ordinary: int
    low: int
    high: int
    matched_value: int
    raw_value: int

    def dollars(self, raw: int) -> Decimal | None:
        if type(raw) is not int or raw < 0:
            raise ValueError("invalid reported value")
        if self.adjustment is None:
            return None
        return Decimal(raw) * self.legal_factor * self.adjustment


def review_quarter(books: list[ShareBook], period: date, as_of: date) -> dict[str, UnitReview]:
    """Compare same-quarter marks. Reject mixed evidence instead of guessing."""
    groups = defaultdict(list)
    managers = set()
    totals = {}
    for book in books:
        if book.period != period or not period <= book.filed <= book.available <= as_of:
            raise ValueError("ineligible filing date")
        if not book.cik or book.cik in managers or not book.accession or book.accession in totals:
            raise ValueError("duplicate or missing manager or filing")
        managers.add(book.cik)
        total = 0
        for code, (shares, raw) in book.positions.items():
            if (not code or code == "000000000" or type(shares) is not int or shares <= 0
                    or type(raw) is not int or raw < 0):
                raise ValueError("invalid share position")
            if raw:
                groups[code].append((book.accession, raw * book.legal_factor / shares, raw))
                total += raw
        totals[book.accession] = total

    counts = defaultdict(lambda: [0, 0, 0, 0, 0])
    for marks in groups.values():
        if len(marks) < 6:
            continue
        center = median(price for _, price, _ in marks)
        if sum(.95 * center <= price <= 1.05 * center for _, price, _ in marks) * 10 < 7 * len(marks):
            continue
        for accession, price, raw in marks:
            bucket = counts[accession]
            bucket[0] += 1
            ratio = price / center
            if .95 <= ratio <= 1.05:
                bucket[1] += 1
            elif .00095 <= ratio <= .00105:
                bucket[2] += 1
                bucket[4] += raw
            elif 950 <= ratio <= 1050:
                bucket[3] += 1
                bucket[4] += raw

    reviews = {}
    for book in books:
        n, ordinary, low, high, matched = counts[book.accession]
        total = totals[book.accession]
        status, factor = "as_filed", Decimal(1)
        if not ordinary or low or high:
            status, factor = "review", None
            if (not ordinary and bool(low) != bool(high) and n >= 10
                    and max(low, high) * 100 >= 95 * n and matched * 2 >= total):
                status = "derived"
                factor = Decimal(1000) if low else Decimal("0.001")
        reviews[book.accession] = UnitReview(
            status, book.legal_factor, factor, n, ordinary, low, high, matched, total,
        )
    return reviews
