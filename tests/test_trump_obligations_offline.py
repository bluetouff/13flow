"""Illustrative federal actions only. No live SEC or USAspending requests."""
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

import pytest
import requests

from smartmoney import trump_anomaly, trump_context, trump_evidence as evidence, trump_evidence_refresh as job
from smartmoney import trump_history_diagnostics as diagnostics
from smartmoney import trump_nearby, trump_obligations as history, trump_obligations_refresh as worker
from smartmoney import trump_spending_pause as pause
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint, ConfluencePending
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


def row(e):
    return {"generated_internal_id": e["id"], "Award ID": e["number"], "Mod": "0",
            "Action Date": e["date"], "Transaction Amount": e["amount_usd"], "Recipient UEI": e["uei"]}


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


@pytest.mark.parametrize("rows,code", [
    ([], "NO_ACTIONS"), ([None], "ROW"), ([tx("B1")], "TRANSACTION_ID"),
    ([tx(mod="P1")], "NO_ORIGINAL"), ([tx(), tx(mod="00")], "MULTIPLE_ORIGINALS"),
    ([tx(), tx(mod="P1"), tx(mod="P1")], "DUPLICATE"),
    ([tx(when=day(0))], "BEFORE_SIGNING"), ([tx(when=day(2))], "ORIGINAL_DATE"),
    ([tx(), tx(mod="P1", when="2026-08-01")], "AFTER_CUTOFF"),
    ([tx(amount="10.001")], "PRECISION"), ([tx(amount=10)], "TOTAL"),
])
def test_exact_rejection_codes(rows, code):
    with pytest.raises(history.Rejected) as exc:
        worker.single(lambda *args: reply(*rows), award(), TODAY)
    assert exc.value.reason.name == code


def test_base_sorts_before_a_same_day_amendment_even_with_leading_zeros():
    rows = reply(tx(mod="00A", amount=1), tx(mod="0000", amount="9.01"))
    actions = worker.single(lambda *args: rows, award(), TODAY)
    assert actions == [[day(1), "0000", "9.01"], [day(1), "00A", "1"]]


def dod_split():
    contract = {**award(), "id": "CONT_AWD_A1_9700_-NONE-_-NONE-"}
    rows = []
    search = []
    for mod, part, amount, when in [
        ("0", "14", "6.03", day(1)), ("0", "16", "4", day(1)),
        ("P1", "14", "-1", day(2)), ("P1", "16", "0.98", day(2)),
    ]:
        rows.append(dict(tx(mod=mod, amount=amount, when=when), id=f"CONT_TX_9700_-NONE-_A1_{mod}_-NONE-_{part}"))
        search.append(dict(row(contract), Mod=mod, **{"Action Date": when, "Transaction Amount": amount}))
    return contract, rows, search


@pytest.mark.parametrize("problem,reason,count", [
    (None, None, 2),
    ("duplicate", "MULTIPLE_ORIGINALS", 1),
    ("unknown number", "MULTIPLE_ORIGINALS", 1),
    ("different date", "MULTIPLE_ORIGINALS", 1),
    ("total", "TOTAL", 1),
    ("subcent component", "PRECISION", 1),
    ("wrong recipient", "RECIPIENT", 2),
    ("missing part", "SPLIT_UNCONFIRMED", 2),
    ("incomplete", "SPLIT_UNCONFIRMED", 2),
    ("same total different parts", "SPLIT_UNCONFIRMED", 2),
])
def test_split_requires_two_numbered_reports_and_matching_search(problem, reason, count):
    contract, exact, search = dod_split()
    if problem == "duplicate":
        exact[1]["id"] = exact[0]["id"]
    if problem == "unknown number":
        exact[1]["id"] = exact[1]["id"].removesuffix("16") + "0"
    if problem == "different date":
        exact[1]["action_date"] = day(2)
    if problem == "total":
        exact[1]["federal_action_obligation"] = "9"
    if problem == "subcent component":
        exact[1]["federal_action_obligation"] = "4.002"
    if problem == "wrong recipient":
        search[1]["Recipient UEI"] = "XXXXXXXXXXXX"
    if problem == "missing part":
        search.pop(1)
    if problem == "same total different parts":
        search[0]["Transaction Amount"], search[1]["Transaction Amount"] = "6.02", "4.01"
    calls = []

    def fetch(path, payload):
        calls.append(path)
        if path == "transactions/":
            assert payload["award_id"] == contract["id"]
            return reply(*exact)
        assert payload["filters"]["award_ids"] == ['"A1"']
        if problem == "incomplete":
            other = row(award("OTHER"))
            return reply(*search, *([other] * 96), more=True)
        return reply(*search)

    reasons = {}
    found = dict(worker._batch(fetch, [contract], TODAY, confirm_split=True, reasons=reasons))[contract["id"]]
    assert len(calls) == count
    if reason:
        assert not found and reasons == {contract["id"]: history.Reason[reason]}
    else:
        assert found == [[day(1), "0", "10.03"], [day(2), "P1", "-0.02"]]
        assert history.at(found, day(1)) == Decimal("10.03")


@pytest.mark.parametrize("recipient_rows,reason", [
    ("same", None), ("different", "RECIPIENT"), ("absent", "RECIPIENT_MISSING"),
    ("no rows", "RECIPIENT_UNCONFIRMED"), ("incomplete", "RECIPIENT_UNCONFIRMED"),
])
def test_recipient_conflict_retry_keeps_full_id_and_uei_checks(recipient_rows, reason):
    a = award()
    calls = []

    def fetch(path, payload):
        assert path == "search/spending_by_transaction/"
        assert payload["filters"]["award_ids"] == ['"A1"']
        calls.append(path)
        foreign = row(award("OTHER"))
        match = row(a)
        if recipient_rows == "different":
            match["Recipient UEI"] = foreign["Recipient UEI"] = "XXXXXXXXXXXX"
        elif recipient_rows == "absent":
            match.pop("Recipient UEI")
        elif recipient_rows == "no rows":
            return reply(foreign)
        elif recipient_rows == "incomplete":
            return reply(match, *([foreign] * 99), more=True)
        return reply(foreign, match)

    reasons = {}
    found = dict(worker._batch(fetch, [a], TODAY, recipient_checks={a["id"]}, reasons=reasons))
    assert len(calls) == 1
    assert bool(found[a["id"]]) == (reason is None)
    assert reasons == ({a["id"]: history.Reason[reason]} if reason else {})


def test_split_confirmation_budget_preserves_remaining_contracts():
    a, _, _ = dod_split()
    events = [dict(a, number=f"A{i}", id=a["id"].replace("_A1_", f"_A{i}_")) for i in range(1, 5)]
    issuer = {"cik": CIK, "contracts": {"through": TODAY}}
    previous = {worker._retry_key(issuer, event): [10, "MULTIPLE_ORIGINALS"] for event in events}
    pending = [(False, "X00", events, worker.BATCH)]
    checks = worker._prioritize_split_checks(pending, {"X00": issuer}, previous, {}, 20)
    assert checks == [
        (False, "X00", events[:1], 1, True),
        (False, "X00", events[1:2], 1, True),
        (False, "X00", events[2:], worker.BATCH, False),
    ]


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


@pytest.mark.parametrize("state", ["due", "deferred", "paused", "refused", "stale"])
def test_scoped_split_recovery_respects_both_pauses_and_reuses_history(tmp_path, state):
    db, doc = fixture(tmp_path)
    issuer = doc["issuers"]["X00"]
    a, exact, search = dod_split()
    events = issuer["contracts"]["events"]
    events[1].update(a)
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
    saved = {e["id"]: [[e["date"], "0", e["amount_usd"]]] for e in (events[0], events[2])}
    now = datetime.now(timezone.utc)
    snapshot = dict(doc, as_of=now.date().isoformat(),
                    issuers={"X00": {"source": history.source_key(issuer), "awards": saved}})
    (tmp_path / history.FILE).write_text(json.dumps(evidence.seal(snapshot)))
    checkpoint = ConfluenceCheckpoint(tmp_path / "trump-evidence")
    key = worker._retry_key(issuer, events[1])
    deadline = int(now.timestamp()) + (60 if state == "deferred" else -60)
    (checkpoint.directory / worker.DEFERRED).write_text(json.dumps(evidence.seal({key: deadline})))
    recorded = deadline - int(state == "stale")
    (checkpoint.directory / worker.REJECTIONS).write_text(json.dumps(evidence.seal({key: [recorded, "MULTIPLE_ORIGINALS"]})))
    if state == "paused":
        pause.defer(checkpoint.directory, pause.load(checkpoint.directory), issuer["cik"], 429, "90000",
                    int(now.timestamp()))
    calls = []

    def fetch(path, payload):
        calls.append(path)
        if path == "transactions/":
            assert payload["award_id"] == a["id"]
            return reply(*exact)
        if state == "refused":
            raise job.ProviderPause("USAspending", 429, "90000")
        return reply(*search)

    report = worker.refresh(tmp_path, db, checkpoint, fetch, now, job.ProviderPause, min_reused=2)
    assert report["reused"] == 2
    expected_calls = {
        "due": 2, "deferred": 0, "paused": 0, "refused": 2, "stale": 1,
    }
    assert len(calls) == expected_calls[state] and report["new"] == int(state == "due")
    if state == "refused":
        assert report["provider_paused"] == 1
        assert pause.load(checkpoint.directory)["until"] >= now.timestamp() + 89999
        assert (tmp_path / history.FILE).read_text() == json.dumps(evidence.seal(snapshot))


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
    assert report["rejection_reasons"] == {"TOTAL": 1}
    api = client(tmp_path, monkeypatch)
    public = api.get(TARGET + "&sort=cross&q=X00")
    assert b"rejection_reasons" not in public.data and b'"TOTAL"' not in public.data
    row = public.json["rows"][0]["cross"]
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
    with pytest.raises(worker.InvalidPage, match="Unattributable"):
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


def test_similar_number_with_different_full_id_is_not_an_empty_search_or_a_match():
    a, b = award(), award("A2")
    other = dict(a, id=a["id"] + "X")
    reasons = {}
    result = dict(worker._batch(lambda *args: reply(row(other), row(b)), [a, b], TODAY, reasons=reasons))
    assert result[a["id"]] is None and result[b["id"]]
    assert reasons == {a["id"]: history.Reason.NO_MATCH}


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


@pytest.mark.parametrize("changed,code", [
    ({"Recipient UEI": ""}, "RECIPIENT_MISSING"), ({"Award ID": None}, "NUMBER_MISSING"),
    ({"Recipient UEI": "XXXXXXXXXXXX"}, "RECIPIENT"), ({"Award ID": "OTHER"}, "NUMBER_MISMATCH"),
    ({"Mod": None}, "MODIFICATION"), ({"Action Date": "2026-02-31"}, "DATE"),
    ({"Transaction Amount": True}, "AMOUNT"), ({"Transaction Amount": "0.001"}, "PRECISION"),
])
def test_one_bad_amendment_disqualifies_its_entire_award_only(changed, code):
    a, b = award(), award("A2")
    bad = {**row(a), "Mod": "P1", "Transaction Amount": "0", **changed}
    calls = []

    def grouped(path, payload):
        calls.append(path)
        return reply(row(a), bad, row(b))

    reasons = {}
    result = dict(worker._batch(grouped, [a, b], TODAY, reasons=reasons))
    assert reasons == {a["id"]: history.Reason[code]}
    assert result[a["id"]] is None and result[b["id"]] == [[b["date"], "0", "10.01"]]
    assert calls == ["search/spending_by_transaction/"]


def test_split_keeps_known_mismatch_and_skips_a_second_lookup():
    a, b = award(), award("A2")
    calls = []

    def fetch(path, payload):
        calls.append(path)
        if path.startswith("search/"):
            bad = {**row(a), "Recipient UEI": None}
            return reply(bad, *([row(b)] * 99), more=True)
        assert payload["award_id"] == b["id"]
        return reply(tx("A2"))

    reasons = {}
    result = dict(worker._batch(fetch, [a, b], TODAY, reasons=reasons))
    assert result[a["id"]] is None and result[b["id"]]
    assert reasons == {a["id"]: history.Reason.RECIPIENT_MISSING}
    assert len(calls) == 2


def test_large_cohort_keeps_peers_and_next_issuer_without_requerying_rejects(tmp_path, monkeypatch):
    db, doc = fixture(tmp_path)
    issuer = doc["issuers"].pop("X00")
    for cik, ticker, size in (("0000000001", "X00", 102), ("0000000002", "X01", 103)):
        other = doc["issuers"][ticker] = deepcopy(issuer)
        other["cik"] = cik
        other["contracts"]["events"] = [
            dict(award(f"{ticker}-{i}"), recipient="Test Issuer", agency="Test") for i in range(size)]
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
    calls = []

    def fetch(session, limiter, url, *, limit, payload):
        assert url == job.trump_contracts.API + "search/spending_by_transaction/"
        numbers = payload["filters"]["award_ids"]
        calls.append(numbers)
        if "X00-40" in numbers:
            return json.dumps(reply()).encode()  # No match for this page, no individual retries.
        rows = [row(award(n)) for n in numbers]
        if "X00-0" in numbers:
            rows[0]["Recipient UEI"] = "XXXXXXXXXXXX"
        return json.dumps(reply(*rows)).encode()

    monkeypatch.setattr(job, "_raw", fetch)
    report = job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    assert [len(batch) for batch in calls] == [40, 40, 22, 40, 40, 23]
    assert report["new"] == 164 and report["remaining"] == report["unreconciled"] == 41
    assert report["rejection_reasons"] == {"RECIPIENT": 1, "EMPTY_SEARCH": 40}
    assert report["history_error"] == 1 and "provider_paused" not in report
    saved = json.loads((tmp_path / history.FILE).read_bytes())["data"]["issuers"]
    assert len(saved["X01"]["awards"]) == 103
    assert set(saved["X00"]["awards"]) == {award(f"X00-{i}")["id"] for i in [*range(1, 40), *range(80, 102)]}
    report = job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    assert report["reused"] == 164 and report["remaining"] == report["deferred"] == 41
    assert report["history_error"] == 1 and len(calls) == 6


def test_invalid_award_survives_slice_boundary_without_blocking_others(tmp_path, monkeypatch, capsys):
    db, doc = fixture(tmp_path)
    monkeypatch.setattr(sys, "argv", ["refresh", "--source", "history", "--slices", "12"])
    monkeypatch.setenv("SMARTMONEY_DB", str(db))
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SEC_UA", "Offline user@offline.test")
    calls, sleeps = [], []

    def fetch(*args, payload, **kw):
        if len(calls) == 1 and not sleeps:
            raise ConfluencePending("budget")
        calls.append(payload["award_id"])
        if len(calls) == 1:
            return json.dumps(reply(tx(amount="untrusted-value"))).encode()
        return response(payload)

    monkeypatch.setattr(job, "_raw", fetch)
    monkeypatch.setattr(job.time, "sleep", sleeps.append)
    with pytest.raises(SystemExit, match="Historique incomplet"):
        job.main()
    assert calls == [award(k)["id"] for k in ("A1", "A2", "A0")] and sleeps == [15]
    log = capsys.readouterr().out
    assert "untrusted-value" not in log and "Historiques écartés pour 24 h · 1" in log
    saved = json.loads((tmp_path / history.FILE).read_bytes())["data"]["issuers"]["X00"]["awards"]
    assert set(saved) == set(calls[1:])
    case, = trump_nearby.ranking(doc["issuers"], {CIK: refs()}, TODAY, {"X00": saved})
    assert case["after"]["amount"] is None and case["reason"] == "missing"
    work = tmp_path / "trump-evidence"
    now = datetime.now(timezone.utc).timestamp()
    retry = worker._deferred(work / worker.DEFERRED, now)
    until, = retry.values()
    assert now + pause.DAY - 10 <= until <= now + pause.DAY + 10
    assert not worker._deferred(work / worker.DEFERRED, until)
    assert pause.load(work)["until"] == 0


@pytest.mark.parametrize("failure", ["pagination", "refusal", "invalid_json", "empty", "timeout"])
def test_provider_failures_stop_all_requests_even_after_an_isolated_error(tmp_path, monkeypatch, failure, capsys):
    db, _ = fixture(tmp_path)
    calls = []

    def fetch(*args, payload, **kw):
        calls.append(payload["award_id"])
        if len(calls) == 1:
            return json.dumps(reply(tx("FOREIGN", amount=101))).encode()
        if failure == "pagination":
            return json.dumps(reply(tx(amount=102), more=True)).encode()
        if failure == "refusal":
            r = requests.Response()
            r.status_code = 429
            r.headers["Retry-After"] = "90000"
            raise requests.HTTPError(response=r)
        if failure == "invalid_json":
            return b"{"
        if failure == "timeout":
            raise requests.Timeout()
        return json.dumps(reply()).encode()

    monkeypatch.setattr(job, "_raw", fetch)
    for _ in range(2):
        report = job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
        assert report["provider_paused"] == 1 and "history_error" not in report
    assert len(calls) == (3 if failure == "empty" else 2)
    log = capsys.readouterr().out
    assert ("Pause locale" in log) == (failure in ("pagination", "empty"))
    minimum = 90000 if failure == "refusal" else pause.HOUR
    assert pause.load(tmp_path / "trump-evidence")["until"] >= datetime.now(timezone.utc).timestamp() + minimum - 10
    assert not (tmp_path / history.FILE).exists()
    lines = diagnostics.diagnose(tmp_path, datetime.now(timezone.utc), details=True)
    assert "USAspending en pause" in lines[0] and "0/3" in lines[1]
    assert "TRANSACTION_ID" in lines[-3]
    for line in lines[-2:]:
        assert ("NO_ACTIONS" if failure == "empty" else "Sans trace de rejet") in line


def test_split_page_preserves_progress_on_pause_then_recovers_only_due_awards(tmp_path):
    db, doc = fixture(tmp_path)
    issuer = doc["issuers"]["X00"]
    issuer["contracts"]["events"] = [
        dict(award(f"A{i}"), recipient="Test Issuer", agency="Test") for i in range(42)]
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
    checkpoint = ConfluenceCheckpoint(tmp_path / "trump-evidence")
    calls = []

    def fetch(path, payload):
        if path == "transactions/":
            calls.append([payload["award_id"].split("_")[2]])
            return reply(tx("A0"))
        numbers = payload["filters"]["award_ids"]
        calls.append(numbers)
        if len(calls) == 1:
            return reply(*([row(award("A0"))] * 100), more=True)
        if len(calls) == 3:
            raise job.ProviderPause("USAspending", 503, "7200")
        rows = [row(award(n)) for n in numbers]
        if len(calls) == 2:
            rows[0]["Transaction Amount"] = None
        return reply(*rows)

    def run(clock):
        return worker.refresh(tmp_path, db, checkpoint, fetch, clock, job.ProviderPause)

    now = datetime.now(timezone.utc)
    first = run(now)
    assert first["provider_paused"] == first["unreconciled"] == 1 and first["new"] == 19
    diagnostic = checkpoint.directory / worker.REJECTIONS
    assert diagnostic.stat().st_mode & 0o777 == 0o640
    lines = diagnostics.diagnose(tmp_path, now, details=True)
    assert any(award("A0")["id"] in line and "AMOUNT" in line for line in lines)
    assert run(now)["provider_paused"] == 1 and list(map(len, calls)) == [40, 20, 20]
    deadline = pause.load(checkpoint.directory)["until"]
    resumed = run(datetime.fromtimestamp(deadline, timezone.utc))
    assert resumed["remaining"] == resumed["deferred"] == 1 and resumed["new"] == 22
    assert set(calls[-1]) == {f"A{i}" for i in range(20, 42)}
    until, = worker._deferred(checkpoint.directory / worker.DEFERRED, deadline).values()
    due = diagnostics.diagnose(tmp_path, datetime.fromtimestamp(until, timezone.utc))[-1]
    assert "AMOUNT" in due and "report actif" not in due
    done = run(datetime.fromtimestamp(until, timezone.utc))
    assert done["reused"] == 41 and done["new"] == 1 and done["remaining"] == 0
    assert calls[-1] == ["A0"] and len(calls) == 5
    assert worker._rejections(diagnostic) == {}


def test_legacy_deadline_is_not_a_known_reason_and_diagnosis_is_read_only(tmp_path, monkeypatch, capsys):
    _, doc = fixture(tmp_path)
    issuer = doc["issuers"]["X00"]
    token = worker._retry_key(issuer, issuer["contracts"]["events"][1])
    work = tmp_path / "trump-evidence"
    work.mkdir(exist_ok=True)
    until = int(datetime.now(timezone.utc).timestamp()) + pause.HOUR
    (work / worker.DEFERRED).write_text(json.dumps(evidence.seal({token: until})))
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("Network request"))
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")}
    diagnostics.main(["--directory", str(tmp_path), "--details"])
    output = capsys.readouterr().out
    assert "État de la pause globale inconnu" in output and "0/3 · manquants 3" in output
    rows = [line for line in output.splitlines() if "CONT_AWD_" in line]
    assert len(rows) == 3 and sum("Sans trace de rejet" in line for line in rows) == 2
    assert "motif non enregistré" in rows[0] and "report actif" in rows[0]
    assert {p: p.stat().st_mtime_ns for p in tmp_path.rglob("*")} == before
    path = work / worker.REJECTIONS
    path.write_text(json.dumps(evidence.seal({token: [until - 1, "TOTAL"]})))
    assert "TOTAL" not in " ".join(diagnostics.diagnose(tmp_path, datetime.now(timezone.utc)))
    path.write_text(json.dumps(evidence.seal({token: [until, "TOTAL"]})))
    lines = diagnostics.diagnose(tmp_path, datetime.now(timezone.utc))
    assert any("TOTAL" in line and "report actif" in line for line in lines)
    assert "CONT_AWD_" not in " ".join(lines)
    issuer["contracts"]["events"][1]["amount_usd"] = "900"
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
    changed = " ".join(diagnostics.diagnose(tmp_path, datetime.now(timezone.utc)))
    assert "TOTAL" not in changed and "report actif" not in changed


def test_bad_diagnostics_never_change_backoff_or_publish_a_rejection(tmp_path, monkeypatch, capsys):
    db, _ = fixture(tmp_path)
    work = tmp_path / "trump-evidence"
    work.mkdir(exist_ok=True)
    path = work / worker.REJECTIONS
    path.write_text(json.dumps(evidence.seal({"a" * 64: [123, "untrusted-value"]})))
    with pytest.raises(SystemExit, match="Diagnostic interrompu"):
        diagnostics.main(["--directory", str(tmp_path)])
    calls = []

    def fetch(*args, payload, **kw):
        calls.append(payload["award_id"])
        if payload["award_id"] == award()["id"]:
            return json.dumps(reply(tx(amount="untrusted-value"))).encode()
        return response(payload)

    monkeypatch.setattr(job, "_raw", fetch)
    report = job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    assert report["rejection_reasons"] == {"AMOUNT": 1} and report["diagnostic_error"] == 1
    again = job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    assert again["reused"] == 2 and again["deferred"] == 1 and len(calls) == 3
    assert "untrusted-value" not in capsys.readouterr().out
    assert b"untrusted-value" not in (tmp_path / history.FILE).read_bytes()


def test_invalid_local_number_is_never_sent_and_damaged_checkpoint_blocks_requests(tmp_path, monkeypatch):
    db, doc = fixture(tmp_path)
    doc["issuers"]["X00"]["contracts"]["events"][1]["number"] = "A1?"
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(doc)))
    calls = []

    def fetch(*args, payload, **kw):
        calls.append(payload["award_id"])
        return response(payload)

    monkeypatch.setattr(job, "_raw", fetch)
    report = job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    assert calls == [award(k)["id"] for k in ("A2", "A0")]
    assert report["new"] == 2 and report["unreconciled"] == 1
    path = tmp_path / "trump-evidence" / worker.DEFERRED
    state = json.loads(path.read_bytes())
    state["data"].clear()
    path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match="checkpoint"):
        job.collect(tmp_path, db, "User test@offline.test", 1, ("history",))
    assert len(calls) == 2
