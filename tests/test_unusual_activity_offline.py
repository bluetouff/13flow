"""Filing identity, coverage and arithmetic of the local activity view."""
from decimal import Decimal

import pytest

from smartmoney.unusual_activity import ownership, personal_activity, prior_activity, trajectory


DAYS = ("2025-06-30", "2025-09-30", "2025-12-31", "2026-03-31", "2026-06-30", "2026-09-30")
OWNER = "0000000001"
ISSUER = "0000000002"


def book(positions):
    return [(date, n, n * 10, f"0000000001-26-00000{i}", date) if n is not None
            else (date, None, None, None, None)
            for i, (date, n) in enumerate(zip(DAYS, positions))]


@pytest.mark.parametrize("positions,kind", [
    ([0, 0, 0, 0, 0, 12], "first"),
    ([0, 0, 2, 0, 0, 12], "return"),
    ([0, None, 0, 0, 0, 12], "short"),
    ([0, None, 2, 0, 0, 12], "short"),
    ([1, 2, 3, 5, 6, 8], "faster"),
    ([1, 2, 3, 5, 6, 7], "build"),
    ([1, 2, 3, 5, 6, 0], "exit_long"),
    ([1, None, 3, 5, 6, 0], "exit"),
    ([1, 2, 3, 5, 6, 4], "trim"),
])
def test_trajectory(positions, kind):
    result = trajectory("123456789", OWNER, book(positions))
    assert result["kind"] == kind
    assert [p["shares"] for p in result["points"]] == positions


def test_comparison_requires_two_books_and_adjacent_periods():
    for positions in ([0, 0, 0, 0, None, 1], [1, 1, 1, 1, 1, 1], [0, 1]):
        with pytest.raises(ValueError):
            trajectory("123456789", OWNER, book(positions))
    rows = book([1, 2, 3, 4, 5, 6])
    rows[1] = rows[0]
    with pytest.raises(ValueError):
        trajectory("123456789", OWNER, rows)


def test_potential_split_is_not_acceleration():
    rows = book([1, 2, 3, 4, 5, 10])
    rows[-1] = (DAYS[-1], 10, 50, *rows[-1][3:])
    assert trajectory("123456789", OWNER, rows)["kind"] == "review"


def filing(**kwargs):
    f = dict(owner=OWNER, name="Director", role="director", side="P", plan=False, indirect=False,
             filed="2026-10-12", accession="0000000001-26-000003", document="xslF345X06/form4.xml",
             lots=[("2026-10-10", "10", "20.5", ""), ("2026-10-10", "12", "32.5", "")], notes="")
    return {**f, **kwargs}


def past(*rows):
    return prior_activity(rows, issuer=ISSUER, owner=OWNER, symbol="ABC", security_class="common",
                          start="2024-01-01", stop="2026-09-30")


def prior(code="S", plan="0", form="4", mode="D"):
    row = ["Common Stock", "2025-05-04", code, "D" if code == "S" else "A", "21.0", "", "", mode, []]
    return ("0000000001-25-000001", [ISSUER, "ABC", "", "2025-05-06", form, plan, "", [[OWNER]], [row], {}])


def test_identity_and_non_additivity():
    f = filing()
    g, = ownership(ISSUER, [f, f, filing(accession="0000000001-26-000004", indirect=True,
                                       lots=[("2026-10-11", "5", "24", "LLC")])], [dict(cik=OWNER)])
    assert len(g["filings"]) == 2 and len(g["indirect"]) == len(g["direct"]) == 1
    assert g["match"]["cik"] == OWNER
    assert personal_activity(g, past())["pct"] is None


def test_duplicate_lots_and_conflicting_accessions_fail_closed():
    for other in (filing(plan=True), filing(accession="0000000001-26-000004")):
        with pytest.raises(ValueError):
            ownership(ISSUER, [filing(), other], [])
    with pytest.raises(ValueError):
        ownership(ISSUER, [filing(document="../other")], [])


def test_initial_balance_and_history():
    g, = ownership(ISSUER, [filing()], [])
    e = personal_activity(g, past(prior()))
    assert e["kind"] == "reversal"
    assert e["filing"]["balance"] == (Decimal("10.5"), Decimal("32.5"))
    assert e["pct"] == Decimal(2200) / Decimal("10.5")
    assert personal_activity(g, past(prior(plan="true")))["kind"] == "quiet"
    assert personal_activity(g, past(prior(mode="I")))["kind"] == "quiet"
    assert personal_activity(g, past(prior(form="4/A")))["kind"] == "history_review"
    assert personal_activity(g, past(prior(code="P")))["kind"] == "repeat"
    assert personal_activity(g, dict(past(), previous=3, peak=21))["kind"] == "record"
    assert personal_activity(g, dict(past(), previous=3, peak=22))["kind"] == "repeat"


def test_plans_indirect_and_ambiguous_balances():
    for f in (filing(indirect=True), filing(plan=True)):
        g, = ownership(ISSUER, [f], [])
        assert personal_activity(g, past()) is None
    for f in (filing(role="holder"), filing(notes="Shares jointly held"),
              filing(lots=[("2026-10-10", "22", "22", "")]),
              filing(lots=[("2026-10-10", "10", "20", ""), ("2026-10-10", "4", "42", "")])):
        g, = ownership(ISSUER, [f], [])
        assert personal_activity(g, past())["pct"] is None
    with pytest.raises(ValueError):
        ownership(ISSUER, [filing(lots=[("2026-10-10", "25", "20", "")])], [])
