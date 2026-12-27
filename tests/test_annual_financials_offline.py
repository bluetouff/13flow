from datetime import date, datetime, timedelta, timezone

import pytest
import requests

from smartmoney.annual_financials import DIRECTORY, as_note, read_snapshot, snapshot_path
from smartmoney.annual_financials_refresh import (
    SEC_TICKERS, annual_pair, financial_comparison, historical_positions, refresh,
)
from smartmoney.api import create_app
from smartmoney.db import Store
from tests.test_db_offline import AAPL, KO, _save

CIK = "0000104169"
REVENUE = "Revenues"
CASH = "NetCashProvidedByUsedInOperatingActivities"
REPURCHASE = "PaymentsForRepurchaseOfCommonStock"


def filing(year, *, amendment=False):
    return {
        "end": f"{year}-12-31",
        "filed": f"{year + 1}-02-27",
        "accession": f"{CIK}-{(year + 1) % 100:02d}-{'000002' if amendment else '000001'}",
        "document": f"wmt-{year}1231.htm",
    }


def submissions(year, *, amended=False):
    filings = [filing(year), filing(year - 1)]
    forms = ["10-K", "10-K"]
    if amended:
        filings.insert(0, filing(year, amendment=True))
        forms.insert(0, "10-K/A")
    block = {"form": forms}
    for sec, key in (("reportDate", "end"), ("filingDate", "filed"),
                     ("accessionNumber", "accession"), ("primaryDocument", "document")):
        block[sec] = [f[key] for f in filings]
    return {"cik": int(CIK), "tickers": ["WMT"], "filings": {"recent": block, "files": []}}


def fact(latest, year, value, **extra):
    return dict(accn=latest["accession"], filed=latest["filed"], fp="FY", form="10-K",
                start=f"{year}-01-01", end=f"{year}-12-31", val=value, **extra)


def test_comparison_uses_the_same_annual_filing_period_tag_and_currency():
    previous, latest = filing(2024), filing(2025)
    valid = [fact(latest, 2024, 500_000_000), fact(latest, 2025, 800_000_000)]
    gaap = {
        REVENUE: {"units": {"USD": valid + [
            valid[1], {**valid[0], "accn": previous["accession"], "val": 300_000_000},
            {**valid[1], "start": "2025-10-01", "val": 200_000_000},
        ], "EUR": [{**valid[1], "val": 900_000_000}]}},
        CASH: {"units": {"USD": [fact(latest, 2024, -10_000_000), fact(latest, 2025, 90_000_000)]}},
        REPURCHASE: {"units": {"USD": [fact(latest, 2024, 0), fact(latest, 2025, 3_900_000)]}},
    }
    assert financial_comparison(gaap, (previous, latest)) == {
        REVENUE: [500_000_000, 800_000_000],
        CASH: [-10_000_000, 90_000_000],
        REPURCHASE: [0, 3_900_000],
    }
    gaap[REVENUE]["units"]["USD"].append({**valid[1], "val": 810_000_000})
    gaap["RevenueFromContractWithCustomerExcludingAssessedTax"] = {"units": {"USD": valid}}
    assert REVENUE not in financial_comparison(gaap, (previous, latest))
    assert "RevenueFromContractWithCustomerExcludingAssessedTax" not in financial_comparison(gaap, (previous, latest))


def test_annual_pair_checks_identity_and_holds_amended_filings_for_review():
    cutoff = date(2026, 3, 5)
    get = lambda *a, **k: submissions(2025)
    assert annual_pair(get, "WMT", CIK, cutoff) == ("available", [filing(2024), filing(2025)])
    assert annual_pair(get, "COST", CIK, cutoff) == ("identity_unavailable", [])
    assert annual_pair(get, "WMT", CIK, date(2026, 2, 26)) == ("no_recent_pair", [])
    assert annual_pair(lambda *a, **k: submissions(2025, amended=True), "WMT", CIK, cutoff) == (
        "amendment_review", [])


def test_annual_pair_ignores_missing_document_in_older_filing():
    data = submissions(2025)
    recent = data["filings"]["recent"]
    older = filing(1999)
    for key, value in (("form", "10-K"), ("reportDate", older["end"]),
                       ("filingDate", older["filed"]), ("accessionNumber", older["accession"]),
                       ("primaryDocument", "")):
        recent[key].append(value)

    def pair():
        return annual_pair(lambda *a, **k: data, "WMT", CIK, date(2026, 3, 5))

    assert pair() == ("available", [filing(2024), filing(2025)])
    for index in (0, 1):
        original = recent["primaryDocument"][index]
        recent["primaryDocument"][index] = ""
        with pytest.raises(ValueError, match="Invalid annual filing reference"):
            pair()
        recent["primaryDocument"][index] = original


def test_13f_context_uses_only_visible_complete_single_source_same_security(tmp_path):
    with Store(str(tmp_path / "market.db")) as store:
        good, amend, swap, absent = "0001067983", "0000200217", "0001103804", "0001656456"
        q3, q4 = "2025-09-30", "2025-12-31"

        def deposit(cik, serial, quarter, day, shares, *, cusip=AAPL, form="13F-HR", **meta):
            accession = f"{cik}-{day[2:4]}-{serial:06d}"
            _save(store, cik, f"Manager {cik}", "", accession, form, day, quarter,
                  [("Fixture", cusip, shares * 100, shares, "")], **meta)

        deposit(good, 1, q3, "2025-11-14", 10)
        deposit(good, 2, q4, "2026-02-13", 20)
        deposit(good, 3, q4, "2026-02-27", 40, form="13F-HR/A",
                amendment_type="RESTATEMENT", amendment_number=1)
        deposit(amend, 1, q3, "2025-11-14", 100)
        deposit(amend, 2, q4, "2026-02-13", 100)
        deposit(amend, 3, q4, "2026-02-20", 20, cusip=KO, form="13F-HR/A",
                amendment_type="NEW HOLDINGS", amendment_number=1)
        deposit(swap, 1, q3, "2025-11-14", 40)
        deposit(swap, 2, q4, "2026-02-13", 50, cusip=KO)
        deposit(absent, 2, q4, "2026-02-13", 8)
        store.apply_resolution(AAPL, "WMT", None, "override", 1.0)
        store.apply_resolution(KO, "WMT", None, "override", 1.0)
        dates, rows = historical_positions(store.conn, "WMT", "2026-02-27", {good, amend, swap, absent})
        assert dates == [q3, q4]
        assert [row[1] for row in rows] == [good]
        assert rows[0][2:] == [
            [10, "2025-11-14", f"{good}-25-000001", False],
            [20, "2026-02-13", f"{good}-26-000002", False],
        ]
        _, revised = historical_positions(store.conn, "WMT", "2026-03-01", {good})
        assert revised[0][3][0] == 40 and revised[0][3][3]


def test_refresh_reuses_facts_keeps_valid_output_on_failure_and_serves_bilingual_routes(tmp_path, monkeypatch):
    today = datetime.now(timezone.utc).date()
    year = (today - timedelta(days=60)).year - 1
    latest = filing(year)
    calls = []

    def sec(url, *, limit):
        calls.append(url)
        if url == SEC_TICKERS:
            return {"0": {"ticker": "WMT", "cik_str": int(CIK)}}
        if "/submissions/" in url:
            return submissions(year)
        return {"cik": int(CIK), "facts": {"us-gaap": {
            REVENUE: {"units": {"USD": [fact(latest, year - 1, 500_000), fact(latest, year, 800_000)]}},
            CASH: {"units": {"USD": [fact(latest, year - 1, -3_000_000), fact(latest, year, 500_000)]}},
        }}}

    (tmp_path / DIRECTORY).mkdir()
    status = refresh(tmp_path, None, {"AAFX", "WMT"}, today=today, sec=sec, limit=1, refresh_days=7)
    assert status["available"] == 1
    assert status["identity_unavailable"] == 1 and status["deferred"] == 0
    assert read_snapshot(tmp_path, "AAFX") is None
    assert len(calls) == 3
    calls.clear()
    refresh(tmp_path, None, {"WMT"}, today=today, sec=sec, limit=1, refresh_days=0)
    assert len(calls) == 2  # No download of Company Facts for an unchanged filing pair.
    original = read_snapshot(tmp_path, "WMT")

    def unavailable(url, *, limit):
        if url == SEC_TICKERS:
            return sec(url, limit=limit)
        response = requests.Response()
        response.status_code = 429
        raise requests.HTTPError(response=response)

    result = refresh(tmp_path, None, {"WMT"}, today=today, sec=unavailable, limit=1, refresh_days=0)
    assert result["sec_paused"] == 1 and read_snapshot(tmp_path, "WMT") == original
    snapshot_path(tmp_path, "ALIAS").symlink_to(snapshot_path(tmp_path, "WMT"))
    assert read_snapshot(tmp_path, "ALIAS") is None
    assert read_snapshot(tmp_path, "../WMT") is None
    assert as_note(original, today + timedelta(days=36)) is None
    tampered = {**original, "filings": [{**original["filings"][0], "document": "//example.org"}, latest]}
    assert as_note(tampered, today) is None

    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    client = create_app(str(tmp_path / "view.db"), open_mode=True).test_client()
    for prefix, lang, amount in (("", "en", "0.8"), ("/fr", "fr", "0,8")):
        response = client.get(f"{prefix}/stocks/WMT")
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert f'<html lang="{lang}">' in html
        assert 'hreflang="en" href="/stocks/WMT"' in html
        assert 'hreflang="fr" href="/fr/stocks/WMT"' in html
        block = html.split('id="annual-filing"', 1)[1].split('</section>', 1)[0]
        headline = "Operating cash flow turned positive" if lang == "en" else "redevient positif"
        assert amount in block and headline in block and "wmt-" in block
        assert "https://www.sec.gov/Archives/edgar/data/" in block
        assert "13F" in block and block.count("<table") == 1
    assert client.get("/fr/stocks/NOFILING").status_code == 404
    assert b'id="annual-filing"' not in client.get("/stocks/NOFILING").data
