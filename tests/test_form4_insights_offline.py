"""Form 4 stock evidence, time boundaries and bilingual HTML."""
from decimal import Decimal
import re

import pytest

from smartmoney.form4_insights import Purchase, Report, detect, stock_note, _sec
from smartmoney.form4_stock_notes import CASES


def report(n, day, shares=10, *, owner=None, filed=None):
    return Report(str(owner or n).zfill(10), "Test", "director", filed or day,
                  f"0000000001-26-{n:06d}", "ownership.xml",
                  (Purchase(day, shares, "1.00", 100000),))


def run(reports, *, down=1, as_of="2026-12-27"):
    return detect(reports, quarter="2026-09-30", as_of=as_of, increases=1, decreases=down)


def test_cluster_is_by_person_with_14_inclusive_calendar_days_and_visible_filings():
    first = report(1, "2026-11-01")
    second = report(2, "2026-11-08")
    last = report(3, "2026-11-14", filed="2026-11-17")
    rows = (first, second, last, first)
    assert run(rows, as_of="2026-11-16") is None
    hit = run(rows)
    assert hit["cluster"] and hit["people"] == 3 and hit["amount"] == 30
    assert hit["threshold"] == "2026-11-17"
    assert run([first, second, report(3, "2026-11-15")]) is None
    assert run([first, second, report(3, "2026-11-14", owner=1)]) is None
    with pytest.raises(ValueError):
        run([first, first._replace(owner="0000000002")])


def test_repeat_threshold_price_precision_calendar_and_distinct_dates():
    rows = [report(1, "2026-11-01", 40000), report(2, "2026-11-12", 20000, owner=1)]
    assert run(rows+[report(3, "2026-11-30", 40000, owner=1)])["repeat"]
    assert run(rows+[report(3, "2026-11-30", 39999, owner=1)]) is None
    assert run(rows+[report(3, "2026-12-01", 40000, owner=1)]) is None
    assert run(rows+[report(3, "2026-11-12", 40000, owner=1)]) is None
    assert run(rows+[report(3, "2026-11-15", 40000, owner=2)]) is None


def test_divergence_can_stand_alone_and_requires_a_subsequent_buy():
    assert run([report(1, "2026-09-30")], down=3) is None
    assert run([report(1, "2026-11-14")]) is None
    hit = run([report(1, "2026-11-14")], down=2)
    assert hit["divergent"] and not hit["cluster"] and not hit["repeat"]


def fixture_stock(ticker):
    case = CASES[ticker]
    return dict(ticker=ticker, latest_13f_quarter="2026-09-30",
                holders=[dict(cusip=case["cusip"])],
                movements=[dict(cik=cik, label="Manager <em>",
                    previous_quarter="2026-06-30", current_quarter="2026-09-30",
                    prev_shares=before.shares, curr_shares=after.shares,
                    move="EXIT" if not after.shares else "TRIM" if before.shares>after.shares else "ADD",
                    filing=dict(accession=after.accession, filing_date=after.filed,
                                composition_status="complete", source_accessions=[after.accession],
                                form="13F-HR/A" if after.amended else "13F-HR"))
                    for cik,(before,after) in reversed(case["positions"].items())])


@pytest.mark.parametrize("ticker,people,days,shares,value,first,last,up,down", [
    ("EONR", 5, 2, 147296, "33726.1384", "2026-12-02", "2026-12-03", 1, 3),
    ("FLNA", 3, 2, 160575, "74204.50", "2026-11-20", "2026-11-20", 2, 17),
    ("XBIT", 1, 9, 150000, "315591.342", "2026-12-02", "2026-12-11", 2, 6),
])
def test_reviewed_figures_and_bilingual_evidence(ticker, people, days, shares, value, first,
                                                  last, up, down):
    from flask import Flask, render_template
    app = Flask("smartmoney")
    note = stock_note(fixture_stock(ticker))
    assert note["amount"] == Decimal(value) and note["shares"] == shares
    assert note["threshold"] == first and note["last"] == last
    assert (note["up"], note["down"], note["people"], note["days"]) == (up, down, people, days)
    assert note["divergent"] and note["cluster"] == (ticker != "XBIT")
    assert note["repeat"] == (ticker == "XBIT")
    with app.app_context():
        blocks = [render_template("form4-insights.html", fr=fr, ticker=ticker,
                                  move_labels={}, insider_note=note) for fr in (True, False)]
    assert "Divergence avec les 13F" in blocks[0] and "Divergence from 13F" in blocks[1]
    assert f"{shares:,}".replace(",", " ") in blocks[0] and f"{shares:,}" in blocks[1]
    assert all("Manager &lt;em&gt;" in h and first in h and last in h for h in blocks)
    urls = [re.findall(r'href="([^"]+)"', h) for h in blocks]
    assert urls[0] == urls[1] and all(u.startswith("https://www.sec.gov/Archives/edgar/data/") for u in urls[0])
    assert len(set(urls[0])) == {"EONR": 14, "FLNA": 41, "XBIT": 20}[ticker]


def test_wrong_basis_or_invalid_document_cannot_render():
    for field in ("cusip", "date", "shares", "accession", "duplicate", "composition", "component", "form"):
        s = fixture_stock("FLNA")
        if field == "cusip":
            s["holders"][0]["cusip"] = "000000000"
        elif field == "date":
            s["latest_13f_quarter"] = "2026-12-31"
        elif field == "shares":
            s["movements"][0]["curr_shares"] += 1
        elif field == "accession":
            s["movements"][0]["filing"]["accession"] = "unrelated"
        elif field == "composition":
            s["movements"][0]["filing"]["composition_status"] = "incomplete"
        elif field == "component":
            s["movements"][0]["filing"]["source_accessions"].append("unrelated")
        elif field == "form":
            s["movements"][0]["filing"]["form"] = "13F-HR/A"
        else:
            s["movements"][-1] = s["movements"][0]
        assert stock_note(s) is None
    with pytest.raises(ValueError):
        _sec("0000000001", "0000000001-26-000001", "../ownership.xml")
