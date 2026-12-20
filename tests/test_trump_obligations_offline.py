"""Illustrative federal actions only. No live SEC or USAspending requests."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json

import pytest
import requests

from smartmoney import trump_anomaly, trump_context, trump_evidence as evidence, trump_evidence_refresh as job
from smartmoney import trump_nearby, trump_obligations as history, trump_obligations_refresh as worker
from smartmoney import trump_spending_pause as pause
from smartmoney.confluence_checkpoint import ConfluencePending
from tests.test_trump_context_offline import CIK, PERIODS, TARGET, TODAY, initial, install, prepared, record, refs
from tests.test_trump_nearby_offline import day, example
from tests.test_watch_panel_offline import client, page


def test_cutoffs_use_original_and_signed_amendments_including_same_day_and_deobligations():
    issuer = record()
    actions = initial(issuer)
    actions["CONT_AWD_0"] = [["2025-06-30", "0", "30.00"], ["2025-07-01", "P1", "20.00"]]
    actions["CONT_AWD_1"] = [["2026-06-17", "000", "11.01"], ["2026-06-17", "P1", "20"],
                             ["2026-06-30", "P2", "30.00"], ["2026-07-01", "P3", "50"],
                             ["2026-07-10", "P4", "-10.00"], ["2026-07-11", "P5", "0"]]
    for e in issuer["contracts"]["events"]:
        history.verify(e, TODAY, actions[e["id"]])
    x = trump_context.components(issuer, PERIODS, TODAY, refs(), actions)
    assert x["history"] == {"initial_usd": "10.00", "close_usd": "60.00", "revised_usd": "100.00",
                            "later_usd": "40.00", "count": 2, "verified": 2, "end": PERIODS[0], "through": TODAY}
    assert (x["previous_usd"], x["season"], x["weight"], x["revenue_bp"]) == ("30.00", 5, 3, "30.0000")
    assert x["previous_history"]["later_usd"] == "20.00"
    assert x["timing"] == 10
    seq = trump_anomaly.sequence(issuer, PERIODS, TODAY, evidence.SINCE, 7, history=actions)
    assert seq["amount_usd"] == "30.00"
    e = issuer["contracts"]["events"][1]
    detail = history.detail(e, actions[e["id"]], TODAY, "2026-06-10")
    assert detail["end"] == "2026-06-17" and detail["close_usd"] == "31.01"
    assert detail["recent"][-2]["amount_usd"] == "-10.00"
    del actions["CONT_AWD_0"]
    x = trump_context.components(issuer, PERIODS, TODAY, refs(), actions)
    assert x["season"] is None and x["weight"] == 3
    del actions["CONT_AWD_1"]
    x = trump_context.components(issuer, PERIODS, TODAY, refs(), actions)
    assert x["history"]["verified"] == 1 and x["history"]["revised_usd"] == "100.00"
    assert x["quarter_usd"] is x["season"] is x["weight"] is x["revenue_bp"] is None
    assert trump_context.combine({"score": 50}, x)["score"] is None


def test_purchase_ranking_excludes_revisions_after_each_week():
    issuer = example((1, "400"))
    actions = initial(issuer)
    actions["4"] = [[day(1), "0", "20"], [day(8), "P1", "380"]]
    def case():
        return trump_nearby.ranking({"ABC": issuer}, {CIK: refs()}, TODAY, {"ABC": actions})[0]
    assert case()["after"]["amount"] == 20 and case()["after"]["revised"] == 400
    assert case()["reason"] == "ordinary"
    actions["4"][1][0] = day(7)
    assert case()["reason"] == "review"
    actions["0"] = [[day(-175), "0", "500"], [day(-1), "P1", "-490"]]
    assert case()["history"]["lower"] == 3
    del actions["0"]
    assert case()["reason"] == "missing" and "positive" not in case()["history"]


def award(num="A1"):
    return {"id": f"CONT_AWD_{num}_9000_-NONE-_-NONE-", "number": num, "date": day(1),
            "amount_usd": "10.01", "uei": "QK5Z0ZKGXG77"}


def tx(num="A1", mod="0", amount=Decimal("10.01"), when=None):
    return {"id": f"CONT_TX_9000_-NONE-_{num}_{mod}_-NONE-_0", "action_date": when or day(1),
            "modification_number": mod, "federal_action_obligation": amount}


def reply(*rows, more=False):
    return {"page_metadata": {"page": 1, "hasNext": more}, "results": list(rows)}


@pytest.mark.parametrize("response", [
    reply(), reply(tx(), more=True), reply(tx("B1")), reply(tx(mod="P1")), reply(tx(amount=None)),
    reply(tx(amount=10.01)), reply(tx(amount=True)), reply(tx(amount=Decimal("10.009"))),
    reply(tx(amount=Decimal("1E+1000"))), reply(tx(amount=10)), reply(tx(when=day(0))),
    reply(tx(), tx(mod="P1", amount=0, when="2026-08-01")), reply(tx(), tx(amount=0)),
    reply(tx(), tx(mod="00", amount=0)), reply(tx(), tx(mod="<span>", amount=0)),
])
def test_unreconciled_history_never_becomes_a_value(response):
    with pytest.raises(ValueError):
        worker.single(lambda *args: response, award(), TODAY)


def test_batches_use_full_award_id_and_recipient_and_split_instead_of_skipping_pages():
    def row(e):
        return {"generated_internal_id": e["id"], "Award ID": e["number"], "Mod": "0",
                "Action Date": e["date"], "Transaction Amount": Decimal("10.01"), "Recipient UEI": e["uei"]}
    a, b = award(), award("A2")
    response = reply(row(a), row(b), row(dict(a, id=a["id"] + "X")))
    response["results"][0]["Transaction Amount"] = "10.01"
    def grouped(path, payload):
        assert path == "search/spending_by_transaction/" and payload["filters"]["award_ids"] == ["A1", "A2"]
        return response
    assert set(dict(worker._batch(grouped, [a, b], TODAY))) == {a["id"], b["id"]}
    response["results"][1]["Transaction Amount"] = "0.00"
    result = dict(worker._batch(grouped, [a, b], TODAY))
    assert result[a["id"]] and result[b["id"]] is None
    response["results"][0]["Recipient UEI"] = "XXXXXXXXXXXX"
    with pytest.raises(ValueError):
        list(worker._batch(grouped, [a, b], TODAY))
    def split(path, payload):
        if path.startswith("search/"):
            return reply(*([row(a)] * 100), more=True)
        return reply(tx(payload["award_id"].split("_")[2]))
    assert len(dict(worker._batch(split, [a, b], TODAY))) == 2


def fixture(tmp_path):
    db = prepared(tmp_path)
    doc = install(tmp_path, db)
    (tmp_path / history.FILE).unlink()
    row = doc["issuers"]["X00"]
    for i, e in enumerate(row["contracts"]["events"]):
        e.update(id=award(f"A{i}")["id"], number=f"A{i}", amount_usd=str(100 + i))
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
    return db, doc


def response(payload):
    num = payload["award_id"].split("_")[2]
    when = "2025-06-30" if num == "A0" else "2026-06-17"
    return json.dumps(reply(tx(num, amount=90, when=when),
                            tx(num, mod="P1", amount=10 + int(num[1]), when="2026-07-01"))).encode()


@pytest.mark.parametrize("stop", ["budget", "provider"])
def test_worker_resumes_and_preserves_every_other_feed(tmp_path, monkeypatch, stop):
    # Keep the journal response timestamp constant, including across UTC second boundaries.
    monkeypatch.setattr("smartmoney.api._now_iso", lambda: TODAY + "T12:00:00+00:00")
    db, doc = fixture(tmp_path)
    api = client(tmp_path, monkeypatch)
    calls = []
    def fetch(session, limiter, url, *, limit, payload):
        assert url == job.trump_contracts.API + "transactions/"
        calls.append(payload["award_id"])
        if len(calls) == 2:
            if stop == "budget":
                raise ConfluencePending("end")
            raise job.ProviderPause("USAspending", 503, "7200")
        return response(payload)
    monkeypatch.setattr(job, "_raw", fetch)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("No network"))
    monkeypatch.setattr(job, "refresh", lambda *a, **k: pytest.fail("No 13F or Form 4 refresh"))
    def collect():
        return job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    def consumers():
        return (db.read_bytes(), (tmp_path / "watch-v1.db").read_bytes(), (tmp_path / evidence.FILE).read_bytes(),
                api.get("/api/watch/v2/panel").json, page(api), api.get("/api/events/filings").json,
                api.get("/api/trump").json, api.get(TARGET).json, api.get(TARGET + "&sort=anomaly").json)
    url = TARGET + "&sort=cross&q=X00"
    def score():
        return api.get(url).json["rows"][0]["cross"]
    before = consumers()
    assert score()["quarter_usd"] is None
    report = collect()
    assert report["new"] == 1 and report["remaining"] == 2
    assert score()["history"]["verified"] == 1 and score()["quarter_usd"] is None
    if stop == "provider":
        work = tmp_path / "trump-evidence"
        assert pause.load(work)["until"] >= int(datetime.now(timezone.utc).timestamp()) + 7190
        assert collect()["provider_paused"] == 1 and len(calls) == 2
        (work / pause.FILE).unlink()
    else:
        assert report["collection_paused"] == 1
    assert collect()["new"] == 2
    assert collect()["reused"] == 3 and len(calls) == 4 and calls.count(calls[0]) == 1
    assert score()["quarter_usd"] == "180" and score()["previous_usd"] == "90"
    assert api.get(url + "&timeline=contracts").json["events"][0]["history"]["close_usd"] == "90"
    for prefix, label in (("/fr", "À la signature"), ("", "At signing")):
        html = api.get(prefix + "/trump?level=divergences&sort=cross&q=X00").text
        assert label in html and "P1" in html and "federal-close" in html
        nearby = api.get(prefix + "/trump?level=divergences&nearby=1").text
        assert "180" in nearby and "203" in nearby
    assert consumers() == before
    path = tmp_path / history.FILE
    valid = json.loads(path.read_bytes())
    for bad in ("seal", "panel", "issuer", "sum"):
        changed = deepcopy(valid["data"])
        item = changed["issuers"]["X00"]
        if bad == "panel":
            changed["input_sha256"] = "1" * 64
        elif bad == "issuer":
            item["source"] = "0" * 64
        elif bad == "sum":
            next(iter(item["awards"].values()))[0][2] = "9"
        path.write_text(json.dumps(evidence.seal(changed)) if bad != "seal" else "{")
        assert score()["quarter_usd"] is None and score()["history"]["verified"] == 0
    path.write_text(json.dumps(valid))
    assert score()["quarter_usd"] == "180"
    doc["issuers"]["X00"]["contracts"]["events"][1]["amount_usd"] = "999"
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
    assert score()["quarter_usd"] is None


def test_writer_rejects_snapshot_race(tmp_path, monkeypatch):
    db, doc = fixture(tmp_path)
    def fetch(*args, payload, **kw):
        (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
        return response(payload)
    monkeypatch.setattr(job, "_raw", fetch)
    with pytest.raises(ValueError, match="changed"):
        job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    assert not (tmp_path / history.FILE).exists()


def test_unreconciled_award_does_not_block_independent_histories(tmp_path, monkeypatch):
    db, _ = fixture(tmp_path)
    def fetch(*args, payload, **kw):
        if payload["award_id"] == award()["id"]:
            return json.dumps(reply(tx(amount=9, when="2026-06-17"))).encode()
        return response(payload)
    monkeypatch.setattr(job, "_raw", fetch)
    report = job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    assert report["new"] == 2 and report["unreconciled"] == report["history_error"] == 1
    api = client(tmp_path, monkeypatch)
    row = api.get(TARGET + "&sort=cross&q=X00").json["rows"][0]["cross"]
    assert row["history"]["verified"] == 1 and row["quarter_usd"] is None
    assert row["previous_usd"] == "90"
