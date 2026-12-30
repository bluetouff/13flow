"""Dated identity evidence and purchase attribution on the supplemental path only."""
from datetime import timedelta
import json

import pytest

from smartmoney import form4_reviewed as reviewed
from smartmoney.db import Store
from smartmoney.form4_insights import CACHE_DIR
from smartmoney.form4_refresh import refresh, SEC_TICKERS
from smartmoney.form4_transactions import reviewed_purchases
from smartmoney.forms4 import Form4Client
from smartmoney.relative_forms import Filings
from smartmoney.unusual_pages import _indirect_total
from tests.test_form4_identity_offline import ACC, schedule
from tests.test_form4_refresh_offline import CIK, CUSIP, SYMBOL, NOW, TODAY, filing, _submissions
from tests.test_unusual_refresh_offline import local, update


COVER = "0000001234-26-000900"
SECOND = "0000009876-26-000006"
ENTRY = reviewed.Review(CIK, CUSIP, "Example", reviewed.QUARTER, ACC, "10-Q", COVER, "test.htm")


def test_two_independent_continuous_books_and_instrument_veto(local, monkeypatch):
    root, path, profiles, _ = local
    monkeypatch.setitem(reviewed.REVIEWED, SYMBOL, ENTRY)
    with Store(str(path)) as store:
        conn = store.conn

        def votes(data=profiles, today=TODAY):
            return reviewed.reviewed_books(conn, root, data, today)

        managers = votes()[SYMBOL]["managers"]
        assert len(set(managers)) == 2
        assert not votes({**profiles, "managers": {managers[0]: profiles["managers"][managers[0]]}})
        assert not votes(today=TODAY + timedelta(days=60))
        assert not votes({**profiles, "quarters": ["2026-09-30", "2026-12-31"]})
        # The June book has no such holding. A stale event cannot bridge that gap.
        monkeypatch.setitem(reviewed.REVIEWED, SYMBOL, ENTRY._replace(event="2026-06-30"))
        assert not votes()
        monkeypatch.setitem(reviewed.REVIEWED, SYMBOL, ENTRY)
        for column, value in (("ticker", "OTHER"), ("cusip", "987654321"),
                              ("title_of_class", "PFD"), ("title_of_class", "CLASS A")):
            conn.execute(f"UPDATE holdings SET {column}=? WHERE cusip=? AND accession=?",
                         (value, CUSIP, profiles["managers"][managers[0]][1][0]))
            assert not votes()
            conn.rollback()
        # Even with two clean 13Fs, a documented split disqualifies this bridge.
        monkeypatch.setattr(reviewed, "split_between", lambda *args: True)
        assert not votes()


def documents():
    return [((COVER, "2026-11-02", "10-Q", "test.htm"), ""),
            ((ACC, "2026-11-05", "SCHEDULE 13G", "primary_doc.xml"), schedule()),
            ((SECOND, "2026-11-05", "SCHEDULE 13G", "primary_doc.xml"),
             schedule(title="Common Stock (Par Value $0.01)"))]


def test_both_same_day_documents_or_neither(tmp_path, monkeypatch):
    monkeypatch.setitem(reviewed.REVIEWED, SYMBOL, ENTRY._replace(corroborating=SECOND))

    def verify(rows, name="Example", cik=CIK, cusip=CUSIP):
        data = dict(_submissions(SYMBOL, CIK, rows), name=name)
        def sec(url, **kwargs):
            return next(body for meta, body in rows if meta[0].replace("-", "") in url)
        return reviewed.reviewed_issuer(SYMBOL, cik, cusip, data, TODAY, sec,
                                        Form4Client(user_agent="Test contact@example.org"),
                                        {"quarter": reviewed.QUARTER})
    rows = documents()
    assert verify(rows)["schedule"]["corroborating"]["accession"] == SECOND
    assert not verify(rows[:-1])
    assert not verify(rows[1:])
    assert not verify(rows, cik="0000002222")
    assert not verify(rows, cusip="123456780")
    assert not verify(rows, name="Example Holding")
    for title in ("Preferred Stock", "Class A Common Stock", "Common Stock (Par Value $0..1)"):
        assert not verify([*rows[:-1], (rows[-1][0], schedule(title=title))])
    assert not verify([*rows[:-1], (rows[-1][0], schedule().replace("09/30/2026", "06/30/2026"))])
    for form in ("SCHEDULE 13G/A", "10-Q/A"):
        assert not verify([*rows, (("0000009876-26-000007", "2026-11-06", form, "primary_doc.xml"), "")])


@pytest.mark.parametrize("security", ["Common Stock", "Warrant"])
def test_bhvn_requires_independent_table_one_and_current_receipt(local, monkeypatch, security):
    root, path, profiles, universe = local
    universe.pop(SYMBOL)
    monkeypatch.setitem(reviewed.REVIEWED, "BHVN", ENTRY)
    managers = sorted(profiles["managers"])[:2]
    items = documents()[:2]
    meta, xml = filing(1, 2001, security=security)
    items.append((meta, xml.replace(SYMBOL, "BHVN")))
    def sec(url, **kwargs):
        if url == SEC_TICKERS:
            return {"0": {"ticker": "BHVN", "cik_str": int(CIK)}}
        if not kwargs.get("raw"):
            return dict(_submissions("BHVN", CIK, items), name=ENTRY.name)
        return next(body for meta, body in items if meta[0].replace("-", "") in url)
    own = Form4Client(user_agent="Test contact@example.org", cache_dir=root / "xml")
    reviews = {"BHVN": {"quarter": reviewed.QUARTER, "managers": managers, "revision": profiles["key"]}}
    assert update(local)["activity_scope"] == 1
    refresh(root / CACHE_DIR, {"BHVN": {(CUSIP, "", "")}}, now=NOW, sec=sec, shared=own,
            own=own, limit=1, relative=True, reviews=reviews)
    file = root / CACHE_DIR / "BHVN.json"
    doc = json.loads(file.read_bytes())
    if security == "Warrant":
        assert doc["status"] == "identity_review"
        assert update(local)["activity_scope"] == 1
        return
    assert reviewed.current_binding(doc, profiles, TODAY)
    assert update(local)["activity_scope"] == 2
    assert "BHVN" not in universe
    assert not reviewed.current_binding(doc, profiles, TODAY + timedelta(days=60))
    assert not reviewed.current_binding(doc, dict(profiles, key="other"), TODAY)
    doc["review"]["binding"]["managers"] = [managers[0]] * 2
    file.write_text(json.dumps(doc))
    assert update(local)["activity_scope"] == 1


@pytest.mark.parametrize("scope,plan", [("derivative", False), ("shared", True), ("unassigned", True),
                                        ("flag", True), ("other", True), ("duplicate", None)])
def test_phantom_stock_note_is_not_a_direct_purchase_plan(scope, plan):
    text = "Phantom stock units from dividend reinvestment"
    if scope == "other":
        text += " and a purchase plan"
    meta, xml = filing(1, 2001, notes=text, plan="1" if scope == "flag" else "0")
    ref = '<footnoteId id="F1"/>'
    if scope != "shared":
        xml = xml.replace(ref, "")
    if scope != "unassigned":
        xml = xml.replace("<footnotes>", f"<derivativeTable>{ref}</derivativeTable><footnotes>")
    if scope == "duplicate":
        xml = xml.replace("</footnotes>", '<footnote id="F1">other</footnote></footnotes>')
    window = Filings(TODAY)
    reviewed_purchases([(meta, xml)], cik=CIK, symbol=SYMBOL, security_class="common", as_of=TODAY, relative=window)
    if plan is None:
        assert window.review
    else:
        assert window.activity[0]["plan"] is plan


def test_indirect_summary_requires_a_single_coherent_chain():
    a = dict(owner="0000002222", accession=ACC, indirect=True, plan=False, side="P",
             qty=10, lots=[["2026-12-01", "10", "20", "Business"]])
    b = dict(a, accession=SECOND, lots=[["2026-12-02", "10", "30", "Business"]])
    assert _indirect_total([a, b]) == 20
    for changes in (dict(accession=ACC), dict(owner=CIK), dict(plan=True), dict(indirect=False),
                    dict(review=True), dict(qty=11), dict(vehicle="Another vehicle"),
                    dict(lots=[["2026-12-02", "10", "31", "Business"]])):
        assert _indirect_total([a, {**b, **changes}]) is None



def test_first_review_precedes_rotation_once_and_keeps_limits(tmp_path, monkeypatch):
    monkeypatch.setitem(reviewed.REVIEWED, SYMBOL, ENTRY)
    cache = tmp_path / CACHE_DIR
    cache.mkdir()
    client = Form4Client(user_agent="Test contact@example.org", cache_dir=tmp_path / "xml")
    queue = cache / "_queue.json"
    files = cache / (SYMBOL + ".json")
    files.write_text(json.dumps({"symbol": SYMBOL, "status": "identity_review"}))
    later = (NOW + timedelta(days=2)).isoformat()
    queue.write_text(json.dumps({"attempts": {SYMBOL: later}, "index_day": TODAY.isoformat(),
                                 "index": {SYMBOL: CIK, "AAA": CIK}, "pause_until": later}))
    scope = {s: {(CUSIP, "", "")} for s in ("AAA", SYMBOL)}
    requested = []

    def offline(*args, **kwargs):
        requested.append(args[0])
        return _submissions(SYMBOL, CIK)

    def collect():
        return refresh(cache, scope, now=NOW, sec=offline, shared=client, own=client,
                       relative=True, limit=1, reviews={SYMBOL: {"quarter": ENTRY.event}})

    assert collect()["provider_paused"] == 1
    assert not requested
    queue.write_text(json.dumps({**json.loads(queue.read_bytes()), "pause_until": ""}))
    assert collect()["queued"] == 2
    assert len(requested) == 1
    assert json.loads(files.read_bytes())["as_of"] == TODAY.isoformat()
    assert not (cache / "AAA.json").exists()
    assert collect()["queued"] == 1
    assert (cache / "AAA.json").is_file()
    assert collect()["queued"] == 0
    assert len(requested) == 2
