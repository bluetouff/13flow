"""Dated stock splits confirmed for a specific 13F security.

The reported dollars and shares remain unchanged. Unit values are used to
identify the reporting basis only after the split itself has been verified.
"""
from dataclasses import dataclass
import hashlib
import json
import math


@dataclass(frozen=True)
class StockSplit:
    ticker: str
    effective_date: str
    previous_quarter: str
    current_quarter: str
    ratio: float
    previous_close: float
    current_close: float
    source: str

    def comparable_previous(self, previous, current, previous_value, current_value):
        # 13F values are reported in whole dollars. Allow up to 2% around
        # each corroborated close, plus that dollar-rounding error. The two
        # possible bases must be distinguishable. Never estimate a ratio.
        def matches(value, shares, close):
            expected = shares * close
            return (value is not None and math.isfinite(expected) and math.isfinite(value) and min(expected, value) > 0
                    and abs(value - expected) <= .02 * expected + .5)

        if not matches(current_value, current, self.current_close):
            return None
        raw = matches(previous_value, previous, self.previous_close)
        adjusted = matches(previous_value, previous, self.previous_close / self.ratio)
        if raw == adjusted:
            return None
        return previous * self.ratio if raw else previous

    def evidence(self):
        return {"effective_date": self.effective_date, "ratio": self.ratio, "source_url": self.source}


# The 10-Q confirms the listed common stock started trading ex-split on Aug 11.
# The quarter closes are corroborated by the 13F values and Yahoo historical
# closes ($48.06 in post-split units for June, $41.62 for September).
# https://ca.finance.yahoo.com/quote/MNST/history/
SPLITS = {
    "61174X109": StockSplit(
        "MNST", "2026-08-11", "2026-06-30", "2026-09-30", 2, 96.12, 41.62,
        "https://www.sec.gov/Archives/edgar/data/865752/000110465926123503/mnst-20260930x10q.htm",
    ),
}


def split_between(cusip, previous, current):
    split = SPLITS.get(cusip)
    if split and previous and current and previous < split.effective_date <= current:
        return split
    return None


def comparison_revision(quarter):
    """Keep 13F fingerprints and Watch cursors independent from score revisions."""
    inputs = [(cusip, split.effective_date, split.previous_quarter, split.ratio,
               split.previous_close, split.current_close)
              for cusip, split in sorted(SPLITS.items()) if split.current_quarter == quarter]
    return hashlib.sha256(json.dumps([1, inputs]).encode()).hexdigest() if inputs else None
