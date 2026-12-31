"""Reviewed historical relative conviction is a read-only stock page companion."""
from copy import deepcopy
from datetime import date
from decimal import Decimal
import json
from urllib.parse import urlsplit

import pytest

from smartmoney.db import Store
from smartmoney.relative_conviction import stock_note
from smartmoney.relative_stock_notes import CASES
from tests.confluence_fixtures import dated_cache
from tests.test_db_offline import _save
from tests.test_open_mode_offline import _hrefs
from tests.test_watch_panel_offline import client

TODAY = date(2026, 1, 1)


def stock(case):
    return {"ticker": case["symbol"], "holders": [{"cusip": case["cusip"]}],
            "latest_13f_quarter": "2025-09-30"}


@pytest.mark.parametrize("ticker,v1,counts,change,weight,threshold,bought,sold", [
    ("IONS", (26, 34), (10, 4), 2630279, 2.56965838, 1.03077479, "477900", "220905.36"),
    ("LUMN", (32, 48), (6, 4), 344612, 0.14898417, 0.07295581, "859113.50", "0"),
])
def test_reviewed_moves_and_report_totals(ticker, v1, counts, change, weight, threshold, bought, sold):
    case = CASES[ticker]
    record = stock(case)
    before = deepcopy(record)
    note = stock_note(record, case, TODAY)
    assert record == before
    assert (note["up"], note["down"]) == counts and note["v1"] == v1
    assert note["bought"] == Decimal(bought) and note["sold"] == Decimal(sold)
    assert note["lead"].change == change
    assert note["lead"].fraction * 100 == pytest.approx(weight)
    assert note["lead"].threshold * 100 == pytest.approx(threshold)
    at_cutoff = stock_note(record, case, date.fromisoformat(case["as_of"]))
    assert all(r["signal"] < case["as_of"] for r in at_cutoff["outcomes"])
    assert at_cutoff["moves"] == note["moves"]


def test_wrong_class_or_date_missing_history_duplicate_and_unsafe_source_fail_closed():
    case = CASES["IONS"]
    record = stock(case)
    assert stock_note(record, case, date(2025, 5, 30)) is None
    assert stock_note(dict(record, latest_13f_quarter="2024-12-31"), case, TODAY) is None
    assert stock_note(dict(record, ticker="LUMN"), case, TODAY) is None
    assert stock_note(dict(record, holders=record["holders"] + [{"cusip": "other"}]), case, TODAY) is None
    moves, forms = case["moves"], case["forms"]
    m = moves[0]
    for bad in [m._replace(quarters=2), m._replace(decreases=19), m._replace(threshold=1),
                m._replace(after=m.after._replace(filed="2025-06-01")),
                m._replace(before=m.before._replace(accession="../bad"))]:
        assert stock_note(record, dict(case, moves=(bad,) + moves[1:]), TODAY) is None
    for bad_case in [dict(case, forms=forms * 2), dict(case, moves=moves * 2),
                     dict(case, forms=forms[:-1]), dict(case, forms=(forms[-1]._replace(document="../file.xml"),)),
                     dict(case, forms=(forms[-1]._replace(filed="2025-06-01"),))]:
        assert stock_note(record, bad_case, TODAY) is None


def _edgar_links(markup):
    return {
        href for href in _hrefs(markup)
        if (url := urlsplit(href)).scheme == "https"
        and url.netloc == "www.sec.gov"
        and url.path.startswith("/Archives/edgar/data/")
    }


def test_edgar_links_require_the_exact_https_origin():
    valid = "https://www.sec.gov/Archives/edgar/data/123/filing.xml"
    others = (
        "https://www.sec-gov/Archives/edgar/data/123/filing.xml",
        "https://www.sec.gov@example.org/Archives/edgar/data/123/filing.xml",
        "http://www.sec.gov/Archives/edgar/data/123/filing.xml",
        "https://www.sec.gov/Archives/edgar/search/",
    )
    markup = "".join(f'<a href="{href}">Filing</a>' for href in (valid, *others))
    assert _edgar_links(markup) == {valid}


@pytest.mark.parametrize("ticker,n_links", [("IONS", 33), ("LUMN", 22)])
def test_bilingual_pages_leave_stock_api_and_confluence_unchanged(tmp_path, monkeypatch, ticker, n_links):
    case = CASES[ticker]
    lead = case["moves"][0]
    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        for period, holding in zip(case["quarters"], (lead.before, lead.after)):
            _save(store, lead.cik, lead.manager, lead.manager, holding.accession, "13F-HR",
                  holding.filed, period, [(case["issuer"], case["cusip"], lead.value, holding.shares, "")])
        store.apply_resolution(case["cusip"], ticker, None, "test", 1)
    # A test fixture, independent from the historical evidence.
    signal = {"ticker": ticker, "score": 17, "rationale": "unchanged"}
    receipt = dated_cache(path, {"signals": [signal]})
    receipt["metadata"]["institutional_enrichment"] = {"quarters_ago": 0}
    cache = tmp_path / "confluence-90.json"
    cache.write_text(json.dumps(receipt))
    raw = cache.read_bytes()
    worker = client(tmp_path, monkeypatch)
    query = {"view": "detail", "ticker": ticker, "revision": receipt["generated_at"]}
    base = "/api/signals/confluence"
    assert worker.get(base, query_string=query).json["signal"] == signal
    old = worker.get("/api/stocks/" + ticker).json
    links = []
    for prefix, title in [("/fr", "Conviction relative"), ("", "Relative conviction")]:
        page = worker.get(prefix + "/stocks/" + ticker)
        assert page.status_code == 200
        text = page.get_data(as_text=True)
        assert 'hreflang="fr"' in text and 'hreflang="en"' in text
        block = text.split('id="relative-conviction"', 1)[1].split("</section>", 1)[0]
        assert title in block and case["as_of"] in block
        assert lead.before.filed in block and lead.after.filed in block
        assert all(doc.filed in block for doc in case["forms"])
        assert all(str(t.day) in block for doc in case["forms"] for t in doc.trades)
        links.append(_edgar_links(block))
        assert len(links[-1]) == n_links
        if ticker == "LUMN":
            assert "31,47" in block or "31.47" in block
    assert links[0] == links[1]
    assert worker.get("/api/stocks/" + ticker).json == old
    assert worker.get(base, query_string=query).json["signal"] == signal
    assert cache.read_bytes() == raw
