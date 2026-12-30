"""Small artificial books for unit and chronological boundary checks."""
from datetime import date
from decimal import Decimal
from dataclasses import replace

import pytest

from smartmoney.validation_units import ShareBook, review_quarter
from smartmoney.validation_conviction import History, movement, thresholds


def review(values, *, day=date(2023, 1, 3), peers=5):
    period = date(2022, 12, 31)
    def book(i, prices):
        positions = {f"{j+1:09d}": (1, v) for j, v in enumerate(prices)}
        return ShareBook(str(i), str(i), period, day, day, positions)

    filings = [book(i, [10000] * len(values)) for i in range(1, peers + 1)]
    filings.append(book(0, values))
    return review_quarter(filings, period, day)["0"]


def test_unit_conversion_is_derived_and_reversible():
    raw = [10] * 10
    check = review(raw)
    assert check.status == "derived" and check.dollars(10) == 10000
    assert raw == [10] * 10 and check.raw_value == 100
    assert review([10000000] * 10).dollars(10) == Decimal("0.010")
    assert review([10000] * 10).dollars(1) == 1
    assert review([10000] * 10, day=date(2023, 1, 2)).dollars(1) == 1000


def test_insufficient_or_mixed_evidence_is_not_rescaled():
    for prices in ([10] * 9, [10] * 19 + [10000], [10] * 19 + [10000000],
                   [10] * 19 + [999999], [0] * 20):
        assert review(prices).dollars(1) is None
    assert review([10] * 10, peers=4).dollars(1) is None


def test_lookahead_and_double_votes_rejected():
    q = date(2023, 3, 31)
    d = date(2023, 5, 15)
    f = ShareBook("1", "a", q, d, d, {"123456789": (100, 50)})
    for books in ([f, replace(f, accession="b")], [replace(f, available=date(2023, 5, 16))],
                  [replace(f, period=d)], [replace(f, positions={"123456789": (0, 1)})]):
        with pytest.raises(ValueError):
            review_quarter(books, q, d)


def test_manager_history_is_prior_directional_and_bounded():
    window = [History(d, tuple(j / 100 for j in range(1, 11)),
                      tuple(j / 1000 for j in range(1, 11)))
              for d in ("2022-03-31", "2022-06-30", "2022-09-30", "2022-12-31")]
    d = "2023-03-31"
    assert thresholds(window, d) == (.08, .008)
    assert thresholds([None, *window[1:]], d) == (.08, .008)
    assert thresholds([None, None, *window[2:]], d) is None
    assert thresholds([replace(x, decreases=(.1,)) for x in window], d) is None
    with pytest.raises(ValueError):
        thresholds([*window[:3], replace(window[-1], quarter=d)], d)
    with pytest.raises(ValueError):
        thresholds(window[::-1], d)


def test_direction_scale_and_split():
    def size(a, b):
        return movement(a, b, 1000, 2000000, prior_scale=1000, current_scale=1)
    assert size((100, 100), (125, 150000)) == .015
    assert size((100, 100), (75, 120000)) == -.025
    assert size((100, 100), (200, 100000)) is None
    assert size((1000, 100), (1005, 120000)) is None
    assert size((100, 100), None) == -.1
    assert size(None, (100, 100000)) == .05
    assert size((100, 0), (200, 100000)) is None
