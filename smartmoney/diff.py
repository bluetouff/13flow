"""
Diff two portfolios (prev -> curr) into the moves a 'smart money' tracker cares about.

Classification is by SHARE COUNT, not value — value moves with price, shares move
with conviction. A position whose value rose only because the stock rallied isn't a
'buy'; we want to surface what the manager actually did.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .portfolio import Portfolio, Position, adjacent_quarters
from .stock_splits import StockSplit, split_between


class Move(str, Enum):
    NEW = "NEW"            # opened a position
    EXIT = "EXIT"          # closed entirely
    ADD = "ADD"            # increased share count
    TRIM = "TRIM"          # decreased share count (still holding)
    HOLD = "HOLD"          # share count unchanged


def classify_shares(previous: float, current: float | None, hold_epsilon: float = .005) -> Move:
    if current is None:
        return Move.EXIT
    if not previous:
        return Move.NEW if current else Move.HOLD
    relative = (current - previous) / previous
    if abs(relative) <= hold_epsilon:
        return Move.HOLD
    return Move.ADD if relative > 0 else Move.TRIM


@dataclass
class Change:
    move: Move
    cusip: str
    issuer: str
    put_call: str
    prev_shares: float
    curr_shares: float
    prev_value: float
    curr_value: float
    curr_weight: float      # weight in the current portfolio (0 for exits)
    ticker: str | None = None
    prev_shares_comparable: float | None = None
    split: StockSplit | None = None

    @property
    def share_change_pct(self) -> float | None:
        if self.prev_shares == 0:
            return None  # new position; percent change is undefined
        previous = self.prev_shares if self.prev_shares_comparable is None else self.prev_shares_comparable
        return (self.curr_shares - previous) / previous

    def adjustment(self) -> dict:
        if self.split is None:
            return {}
        return {"prev_shares_comparable": self.prev_shares_comparable, "stock_split": self.split.evidence()}


@dataclass
class DiffReport:
    fund_label: str
    prev_period: str
    curr_period: str
    changes: list[Change]
    status: str = "available"

    def by_move(self, move: Move) -> list[Change]:
        sub = [c for c in self.changes if c.move == move]
        # Most interesting first: new/exit by size, add/trim by magnitude of change.
        if move in (Move.NEW, Move.EXIT, Move.HOLD):
            sub.sort(key=lambda c: max(c.curr_value, c.prev_value), reverse=True)
        else:
            sub.sort(key=lambda c: abs((c.share_change_pct or 0)), reverse=True)
        return sub


def diff_portfolios(prev: Portfolio, curr: Portfolio, hold_epsilon: float = 0.005) -> DiffReport:
    """
    hold_epsilon: relative share change below which we treat a position as HOLD,
    to swallow rounding noise (e.g. 0.5%).
    """
    for pf in (curr, prev):
        if pf.report_date and pf.availability != "available":
            return DiffReport(curr.fund_label, prev.report_date, curr.report_date, [],
                              status=pf.availability)
    if prev.cik.zfill(10) != curr.cik.zfill(10) or not adjacent_quarters(prev.report_date, curr.report_date):
        return DiffReport(curr.fund_label, prev.report_date, curr.report_date, [],
                          status="missing_comparison_quarter")
    keys = set(prev.positions) | set(curr.positions)
    changes: list[Change] = []

    for key in keys:
        p: Position | None = prev.positions.get(key)
        c: Position | None = curr.positions.get(key)
        if (p and p.sh_prn_type == "PRN") or (c and c.sh_prn_type == "PRN"):
            continue
        if key[0] == "000000000" or any(row is not None and row.shares <= 0 for row in (p, c)):
            continue

        prev_sh = p.shares if p else 0.0
        curr_sh = c.shares if c else 0.0
        prev_val = p.value_usd if p else 0.0
        curr_val = c.value_usd if c else 0.0
        ref = c or p  # at least one exists
        weight = c.weight if c else 0.0

        split = split_between(ref.cusip, prev.report_date, curr.report_date) if p and c else None
        comparable = prev_sh
        if split:
            if ref.put_call:
                # The stock split establishes no equivalence between option contracts.
                continue
            comparable = split.comparable_previous(prev_sh, curr_sh, prev_val, curr_val)
            if comparable is None:
                continue
        move = classify_shares(comparable, curr_sh if c is not None else None, hold_epsilon)

        changes.append(
            Change(
                move=move,
                cusip=ref.cusip,
                issuer=ref.issuer,
                put_call=ref.put_call,
                prev_shares=prev_sh,
                curr_shares=curr_sh,
                prev_value=prev_val,
                curr_value=curr_val,
                curr_weight=weight,
                ticker=getattr(ref, "ticker", None),
                prev_shares_comparable=comparable if split else None,
                split=split,
            )
        )
    return DiffReport(
        fund_label=curr.fund_label,
        prev_period=prev.report_date,
        curr_period=curr.report_date,
        changes=changes,
    )
