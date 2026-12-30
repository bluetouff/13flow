"""Experimental, offline comparison of managers' own 13F movement sizes."""
from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from .portfolio import adjacent_quarters
from .watch_metrics import _suspect_split


@dataclass(frozen=True)
class History:
    quarter: str
    increases: tuple[float, ...]
    decreases: tuple[float, ...]


def thresholds(previous: list[History | None], current: str) -> tuple[float, float] | None:
    """Upper quartiles of each side in the previous four calendar slots only."""
    from datetime import date, timedelta

    if len(previous) != 4:
        raise ValueError("four previous calendar slots required")
    up, down = [], []
    covered = 0
    for sample in reversed(previous):
        d = date.fromisoformat(current)
        last = (d.replace(month=d.month - 2, day=1) - timedelta(days=1)).isoformat()
        if not adjacent_quarters(last, current) or (sample and sample.quarter != last):
            raise ValueError("unordered, duplicate or forward quarter")
        if sample:
            covered += 1
            up.extend(sample.increases)
            down.extend(sample.decreases)
        current = last
    if covered < 3 or min(len(up), len(down)) < 20:
        return None

    def upper_quartile(seq):
        if not all(isfinite(v) and 0 < v <= 1 for v in seq):
            raise ValueError("invalid portfolio fraction")
        seq.sort()
        return seq[(3 * len(seq) - 1) // 4]

    return upper_quartile(up), upper_quartile(down)


def movement(before, after, prior_total: int, current_total: int, *, prior_scale: int, current_scale: int) -> float | None:
    """Signed change as a fraction of the same share book used for valuation.

    Each pair is (shares, value). None means absent in a reconciled table.
    The filing-wide scale cancels exactly, including for corrected reports.
    """
    if min(prior_total, current_total, prior_scale, current_scale) <= 0:
        raise ValueError("empty share book")
    q0, v0 = before if before is not None else (0, 0)
    q1, v1 = after if after is not None else (0, 0)
    if min(q0, q1, v0, v1) < 0 or v0 > prior_total or v1 > current_total:
        raise ValueError("invalid holding")
    if (before is not None and not (q0 and v0)) or (after is not None and not (q1 and v1)):
        return None
    change = q1 - q0
    if abs(change) * 200 <= q0:
        return None
    if before and after and _suspect_split((0, q0, v0 * prior_scale), (0, q1, v1 * current_scale)):
        return None
    if change > 0:
        return change * v1 / (q1 * current_total)
    return change * v0 / (q0 * prior_total)
