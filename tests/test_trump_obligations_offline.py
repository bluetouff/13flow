"""Illustrative federal actions only. No live SEC or USAspending requests."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import subprocess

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
    response["results"][1]["Transaction Amount"] = "10.01"
    response["results"].append(row(a))  # Valid rows still sum correctly, but can't hide an invalid row.
    result = dict(worker._batch(grouped, [a, b], TODAY))
    assert result[a["id"]] is None and result[b["id"]]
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


@pytest.mark.parametrize("failure", ["bad row", "invalid number"])
def test_award_local_failures_are_isolated(failure):
    a = award()
    if failure == "invalid number":
        a["number"] = "A_1"

    def fetch(*args):
        if failure == "bad row":
            return reply(tx(), tx(mod="P1", amount=None))
        pytest.fail("Invalid number reached the provider")

    assert list(worker._batch(fetch, [a], TODAY)) == [(a["id"], None)]


def test_unattributable_response_stops_instead_of_skipping_a_batch():
    a, b = award(), award("A2")
    with pytest.raises(KeyError):
        list(worker._batch(lambda *args: reply({"invalid": "unattributable"}), [a, b], TODAY))
    with pytest.raises(ValueError, match="transaction page"):
        list(worker._batch(lambda *args: reply(more=True), [a], TODAY))

    def http_error(*args):
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError(response=response)

    with pytest.raises(requests.HTTPError):
        list(worker._batch(http_error, [a], TODAY))


def test_empty_batch_checks_exact_awards_without_accepting_missing_history():
    a, b = award(), award("A2")
    calls = []

    def fetch(path, payload):
        calls.append(path)
        if path == "search/spending_by_transaction/" or payload["award_id"] == a["id"]:
            return reply()
        return reply(tx("A2"))

    result = dict(worker._batch(fetch, [a, b], TODAY))
    assert result[a["id"]] is None and result[b["id"]]
    assert calls == ["search/spending_by_transaction/", "transactions/", "transactions/"]


@pytest.mark.parametrize("extra,expected", [
    (["--history-only", "--min-reused-histories", "394"], 42),
    (["--history-only", "--min-reused-histories", "-1"], 2),
    (["--contracts-only", "--min-reused-histories", "394"], 2),
])
def test_zen_resume_guard_is_forwarded_to_history_worker(tmp_path, extra, expected):
    script = (Path(__file__).resolve().parents[1] / "deploy/refresh-trump-evidence.sh").read_text()
    stub = """
systemd-run() {
  [[ "$*" == *" --source history --min-reused-histories 394" ]] || return 23
  return 42
}
"""
    run = subprocess.run(["bash", "-c", stub + script.replace("/opt/13flow", str(tmp_path)),
                          "refresh", "b" * 40, *extra], capture_output=True)
    assert run.returncode == expected, run.stderr


def test_resume_requires_and_reuses_all_394_with_no_retry_of_isolated_award_in_a_slice(tmp_path, monkeypatch):
    db, doc = fixture(tmp_path)
    row = doc["issuers"]["X00"]
    first = row["contracts"]["events"][0]
    blocked = row["contracts"]["events"][1]
    saved = {}
    for i in range(394):
        e = dict(first, id=award(f"PRE{i}")["id"], number=f"PRE{i}")
        row["contracts"]["events"].append(e)
        saved[e["id"]] = [[e["date"], "0", e["amount_usd"]]]
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
    state = {"input_sha256": doc["input_sha256"], "periods": doc["periods"], "as_of": row["contracts"]["through"],
             "issuers": {"X00": {"awards": saved, "source": history.source_key(row)}}}
    path = tmp_path / history.FILE
    path.write_text(json.dumps(evidence.seal(state)))
    excluded = set()
    calls = []

    def fetch(*args, payload, **kw):
        key = payload["award_id"]
        assert key not in saved
        assert key not in calls or key == interrupted
        calls.append(key)
        if key == blocked["id"]:
            return json.dumps(reply(tx("A1", amount=99, when=blocked["date"]))).encode()
        if len(calls) == 3:
            raise ConfluencePending("end")
        return response(payload)

    interrupted = first["id"]
    monkeypatch.setattr(job, "_raw", fetch)
    def collect(minimum):
        return job.collect(tmp_path, db, "User test@offline.test", 1, ("history",),
                           history_options={"min_reused": minimum, "excluded": excluded})

    with pytest.raises(SystemExit, match="394 historiques réutilisables sur 395"):
        collect(395)
    assert not calls
    report = collect(394)
    assert (report["reused"], report["new"], report["remaining"]) == (394, 1, 2)
    assert report["unreconciled"] == report["collection_paused"] == 1
    assert "history_error" not in report
    report = collect(394)
    assert (report["reused"], report["new"], report["remaining"]) == (395, 1, 1)
    assert report["unreconciled"] == report["history_error"] == 1
    assert len(calls) == 4 and calls.count(blocked["id"]) == 1
    histories = json.loads(path.read_bytes())["data"]["issuers"]["X00"]["awards"]
    assert len(histories) == 396 and all(histories[k] == v for k, v in saved.items())
    assert blocked["id"] not in histories
