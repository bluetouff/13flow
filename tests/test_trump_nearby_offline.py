"""Officer purchase days and federal awards. All fixtures are local and illustrative."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json

import pytest

from smartmoney import trump_evidence as evidence, trump_nearby as nearby
from smartmoney.watch_store import refresh
from tests.test_trump_context_offline import CIK, TODAY, initial, record, refs
from tests.test_trump_evidence_offline import _snapshot
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client


def day(n):
    return (date(2026, 6, 10) + timedelta(days=n)).isoformat()


def example(*orders):
    issuer = record()
    event = issuer["purchases"]["events"][0]
    event.update(shares="100", unit_price_usd="11.327", price_verified=True)
    # Four distinct, positive weeks in the history. Ties never count as lower.
    history = [(-175, "10"), (-133, "20"), (-91, "30"), (-49, "40")]
    issuer["contracts"]["events"] = [{"date": day(i), "amount_usd": amount, "id": str(j)}
                                     for j, (i, amount) in enumerate(history + list(orders))]
    return issuer


def assess(issuer, ref=None, today=TODAY):
    return nearby.ranking({"ABC": issuer}, {CIK: refs() if ref is None else ref}, today, {"ABC": initial(issuer)})


def test_reference_windows_ignore_focal_awards_and_do_not_look_forward():
    issuer = example((-7, "9"), (0, "98000"), (1, "41"), (7, "-1"), (8, "456"), (-8, "0"))
    original = deepcopy(issuer)
    c, = assess(issuer)
    assert c["reason"] == "review" and c["tier"] == 0
    assert c["before"] == {"count": 1, "amount": 9, "revised": 9, "end": day(-1)}
    assert c["same"] == {"count": 1, "amount": 98000, "revised": 98000, "end": day(0)}
    assert c["after"] == {"count": 2, "amount": 40, "revised": 40, "end": day(7)}
    assert c["history"]["positive"] == 4 and c["history"]["lower"] == 3
    assert c["next_day"] == 1 and c["calendar"][7] == (day(0), 1)
    assert c["paid"] == Decimal("1132.7")
    anchors = [n for n in range(-196, -14) if date.fromisoformat(day(n)).weekday() < 5]
    assert len(anchors) == c["history"]["days"] == 130
    assert c["history"]["hits"] == sum(any(abs(n - i) <= 7 for i in [-175, -133, -91, -49, -8]) for n in anchors)
    assert issuer == original
    assert assess(example((-8, "0"), (1, "10")))[0]["history"]["hits"] == c["history"]["hits"]


@pytest.mark.parametrize("orders,reason", [
    ([(0, "99999")], "same"), ([(-7, "10")], "after"), ([(7, "31")], "review"),
    ([(1, "30")], "ordinary"), ([(-7, "50"), (1, "50")], "previous"),
    ([(7, "-50")], "nonpositive"), ([(3, "400"), (7, "-400")], "nonpositive"),
])
def test_priority_never_infers_order_within_a_day(orders, reason):
    assert assess(example(*orders))[0]["reason"] == reason
    assert not assess(example((-8, "20"), (8, "999")))


def test_routine_supplier_even_with_large_order_and_overlapping_purchases():
    issuer = example((1, "9999999"), *((i, "20") for i in range(-200, -7, 7)))
    buys = issuer["purchases"]["events"]
    buys.append(dict(buys[0], date=day(2), filed=day(3)))
    first, second = assess(issuer)
    assert first["history"]["hits"] == 130 and first["reason"] == "frequent"
    assert first["after"]["amount"] == second["before"]["amount"] == 9999999
    assert second["reason"] == "after" and second["buyers"] == 0
    assert first["tier"] < second["tier"]


def test_rank_distinct_officers_then_verified_amount_without_planned_lines():
    a = example((1, "60"))
    b, c = deepcopy(a), deepcopy(a)
    for r in (b, c):
        buys = r["purchases"]["events"]
        buys.append(dict(buys[0], line=1, shares="125"))
    c["purchases"]["events"][1].update(owner_cik="0000000003", owner="Second", shares="1", accession="0000000003-26-000001")
    ref = refs()
    ref["plans"]["0000000003-26-000001"] = [day(1), False]
    rows = nearby.ranking({"A": a, "B": b, "C": c}, {CIK: ref}, TODAY, dict.fromkeys("ABC", initial(a)))
    assert [(r["ticker"], r["buyers"]) for r in rows] == [("C", 2), ("B", 1), ("A", 1)]
    assert rows[1]["verified_usd"] == Decimal("2548.575")
    ref["plans"]["0000000003-26-000001"][1] = True
    x, = assess(c, ref)
    assert x["buyers"] == 1 and x["officers"] == 2 and x["verified_usd"] == rows[2]["verified_usd"]
    assert assess(a, refs(True))[0]["reason"] == "plan"
    assert assess(a, refs(None))[0]["reason"] == "verify"
    a["purchases"]["events"][0].update(unit_price_usd=None, price_verified=False)
    unpriced, = assess(a)
    assert unpriced["paid"] is None and unpriced["reason"] == "verify"
    a["purchases"]["events"][0]["security"] = "Preferred"
    assert assess(a)[0]["reason"] == "security"


def test_incomplete_coverage_plans_and_no_weekly_dollars_cannot_earn_priority():
    a = example((1, "60"))
    a["purchases"]["review"] = [{}]
    assert assess(a)[0]["reason"] == "verify"
    a["purchases"]["review"] = []
    a["contracts"]["through"] = day(6)
    assert assess(a, today=day(6))[0]["reason"] == "incomplete"
    assert assess(a)[0]["reason"] == "incomplete"
    a["contracts"]["through"] = TODAY
    a["contracts"]["excluded_recipients"] = 1
    assert assess(a)[0]["reason"] == "incomplete"
    a["contracts"].update(excluded_recipients=0, exhibit={"entities": [{"since": day(-202)}]})
    assert assess(a)[0]["reason"] == "history"
    a["contracts"]["exhibit"]["entities"][0]["since"] = day(-203)
    assert assess(a)[0]["reason"] == "review"
    del a["contracts"]["events"][0]
    assert assess(a)[0]["reason"] == "limited"
    a["contracts"].update(ledger={"days": {day(1): 48}, "monthly": {"2026-06": "700"}}, events=[])
    large, = assess(a)
    assert large["reason"] == "missing" and large["after"]["amount"] is None and large["timeline_page"] == 3
    a["contracts"] = None
    assert not assess(a)


def test_public_review_escapes_text_handles_missing_data_and_follows_timeline(tmp_path, monkeypatch):
    db = seed(tmp_path)
    refresh(db, tmp_path)
    api = client(tmp_path, monkeypatch)
    route = "/fr/trump?level=divergences&nearby=1"
    assert "Données insuffisantes" in api.get(route).text
    today = datetime.now(timezone.utc).date().isoformat()
    source = _snapshot(db, today)
    target = tmp_path / evidence.FILE
    item = source["issuers"]["AAPL"]
    item["purchases"]["events"] = item["purchases"]["events"][:1]
    contract = item["contracts"]["events"][0]
    item["contracts"]["events"] = [dict(contract, id=f"CONT_AWD_{n}", date="2025-01-22") for n in range(24)]
    target.write_text(json.dumps(evidence.seal(source)))
    for prefix in ("", "/fr"):
        response = api.get(prefix + route[3:])
        assert response.status_code == 200
        assert 'id="evidence-results" tabindex="-1"' in response.text
        assert 'class="nearby-case"' in response.text and 'class="anomaly"' not in response.text
        assert 'Executive &lt;Person&gt;' in response.text and '&lt;Company&gt;' in response.text
        assert 'q=AAPL&amp;nearby=1&amp;purchase_day=2025-01-21&amp;page=2#timeline' in response.text
        detail = api.get(prefix + route[3:] + '&q=AAPL&purchase_day=2025-01-21&page=2')
        assert 'Executive &lt;Person&gt;' in detail.text and 'data-kind="purchases"' in detail.text
    item["contracts"]["events"] = []
    target.write_text(json.dumps(evidence.seal(source)))
    assert 'Aucun rapprochement' in api.get(route).text
    assert api.get("/api/trump?level=divergences&nearby=1").status_code == 400


def test_focused_timeline_keeps_only_the_selected_buy_and_its_awards(tmp_path, monkeypatch):
    db = seed(tmp_path)
    refresh(db, tmp_path)
    api = client(tmp_path, monkeypatch)
    source = _snapshot(db, datetime.now(timezone.utc).date().isoformat())
    item = source["issuers"]["AAPL"]
    item["contracts"]["events"][1]["date"] = "2025-01-31"
    item["purchases"]["events"][1]["owner"] = "Later officer"
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(source)))
    route = "/fr/trump?level=divergences&q=AAPL&nearby=1"
    filtered = route + "&purchase_day=2025-01-21"
    first = api.get(filtered).text
    assert "1 j avant l’achat" in first and "P001 ↗" in first and "P002 ↗" not in first
    assert "Later officer" not in first and "purchase_day=2025-01-21#timeline" in first
    second = api.get(route + "&purchase_day=2025-01-24").text
    assert "7 j après l’achat" in second and "P002 ↗" in second and "Later officer" in second
    assert "Executive &lt;Person&gt;" not in second
    assert "P001 ↗" not in api.get(filtered + "&timeline=purchases").text
    assert "P001 ↗" not in api.get(route + "&purchase_day=2025-01-22").text
    assert "Later officer" in api.get(route).text and "P002 ↗" in api.get(route).text
    for bad in (filtered.replace("nearby=1", "nearby=0"), filtered.replace("&q=AAPL", ""),
                filtered.replace("/fr/", "/api/"), filtered + "&purchase_day=2025-01-24",
                route + "&purchase_day=2025-02-29", route + "&purchase_day=20250121",
                route + "&purchase_day=%3Cimg%3E", route + "&purchase_day="):
        assert api.get(bad).status_code == 400
