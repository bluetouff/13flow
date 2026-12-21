"""USAspending pauses and resumption. All providers are local test doubles."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import os

import pytest
import requests

from smartmoney import trump_contracts, trump_evidence as evidence
from smartmoney import trump_evidence_refresh as job, trump_spending_pause as pause
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint, ConfluencePending
from smartmoney.watch_store import refresh
from tests.test_trump_evidence_offline import _award_row, _snapshot
from tests.test_trump_offline import seed

CLOCK = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
NOW = int(CLOCK.timestamp())


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No network in backoff tests")
    monkeypatch.setattr(requests.Session, "request", forbidden)


def setup_batch(tmp_path, monkeypatch, symbols):
    db = seed(tmp_path)
    refresh(db, tmp_path)
    body = _snapshot(db, CLOCK.date().isoformat())
    base = body["issuers"].pop("AAPL")
    records = body["issuers"]
    index = {}
    for i, t in enumerate(symbols, 1):
        issuer = records[t] = deepcopy(base)
        issuer.update(cik=f"{i:010d}", name=t + " Corp", contracts=None)
        index[t] = {"ticker": t, "title": issuer["name"], "cik_str": i}
        monkeypatch.setitem(trump_contracts.REVIEWED_ROOTS, issuer["cik"], (f"{i:012d}",))
    monkeypatch.setattr(job, "read_panel", lambda *_: body)
    monkeypatch.setattr(job, "build_comparison", lambda *_: (None, [(0, t, 0, {"ticker": t}) for t in symbols], None))
    labels = {t: {job._issuer_key(index[t]["title"])} for t in symbols}
    monkeypatch.setattr(job, "_issuer_names", lambda *_: (labels, {}))
    target = tmp_path / evidence.FILE
    calls = []

    def sec(url, *, limit):
        if url.endswith("/files/company_tickers.json"):
            calls.append("index")
            return json.dumps(index).encode()
        number = int(url.split("CIK")[-1].split(".")[0])
        t = symbols[number-1]
        calls.append(t)
        return json.dumps({"cik": number, "name": index[t]["title"]}).encode()

    def run(federal, source="priority", clock=CLOCK):
        sources = ("contracts", "purchases") if source == "all" else (source,)
        return job.refresh(tmp_path, db, ConfluenceCheckpoint(tmp_path / "work"), sec, federal,
                           sources=sources, clock=clock)

    target.write_text(json.dumps(evidence.seal(body)))
    return body, target, calls, run


def empty(path, payload=None):
    if path.startswith("recipient/children/"):
        return []
    assert path == "search/spending_by_award/"
    return {"results": [], "page_metadata": {"page": 1, "hasNext": False}, "spending_level": "awards"}


def test_existing_pause_six_fresh_first_manual_retry_and_no_repeat(tmp_path, monkeypatch):
    fresh = ["NMR", "CSQR", "SEVN", "RCUS", "BALL", "METC"]
    kept = ["FCNCA", "WERN", "FFIN", "ADSK", "IP"]
    body, target, calls, run = setup_batch(tmp_path, monkeypatch, ["LULU", "OEC", *fresh, *kept])
    records = body["issuers"]
    records["LULU"]["contract_review"] = "collection"
    records["OEC"]["contract_review"] = "recipient"
    for t in kept:
        records[t]["contracts"] = dict(as_of="2026-12-20", through="2026-12-20", events=[],
                                       roots=["00"+records[t]["cik"]], excluded_recipients=0)
    target.write_text(json.dumps(evidence.seal(body)))
    os.utime(target, (NOW-1800, NOW-1800))
    assert run(empty) == {"provider_paused": 1}
    assert not calls
    later = CLOCK + timedelta(hours=1)
    report = run(empty, clock=later)
    assert calls == ["index", *fresh]
    assert report["buyers_with_contract_data"] == 11
    saved = json.loads(target.read_text())["data"]["issuers"]
    assert all(saved[t] == records[t] for t in ["OEC", "LULU", *kept])
    assert all(saved[t]["purchases"] == records[t]["purchases"] for t in records)
    calls.clear()
    assert run(empty, clock=later) == {"targeted": 0}
    assert not calls
    run(empty, "deferred", later)
    assert calls == ["index", "LULU"]
    done = json.loads(target.read_text())["data"]["issuers"]
    assert "contract_review" not in done["LULU"] and done["LULU"]["contracts"]["events"] == []
    assert done["OEC"] == records["OEC"]
    assert run(empty, "deferred", later) == {"targeted": 0}


def test_pause_saves_completed_only_suppresses_every_contract_mode_and_rotates(tmp_path, monkeypatch, capsys):
    body, target, calls, run = setup_batch(tmp_path, monkeypatch, ["DONE", "BLOCK", "NEXT", "LAST"])
    def stop(path, payload=None):
        if calls[-1] in ("BLOCK", "NEXT"):
            raise job.ProviderPause("USAspending", 503, "7200")
        return empty(path, payload)

    first = run(stop)
    assert first["provider_paused"] == 1 and calls == ["index", "DONE", "BLOCK"]
    initial = target.read_bytes()
    saved = json.loads(initial)["data"]["issuers"]
    assert saved["DONE"]["contracts"] and saved["BLOCK"]["contracts"] is None
    assert saved["BLOCK"]["contract_review"] == "collection"
    assert saved["NEXT"] == body["issuers"]["NEXT"] and saved["LAST"] == body["issuers"]["LAST"]
    assert b"503" not in initial and b"USAspending" not in initial and b"until" not in initial
    state = pause.load(tmp_path / "work")
    assert NOW + 7200 <= state["until"] <= NOW + 7230
    calls.clear()
    for source in ("priority", "deferred", "recipients", "contracts", "all"):
        assert run(stop, source, CLOCK + timedelta(seconds=7199)) == {"provider_paused": 1}
    assert not calls and target.read_bytes() == initial
    assert "UTC" in capsys.readouterr().out
    second = CLOCK + timedelta(hours=3)
    assert run(stop, clock=second)["provider_paused"] == 1
    assert calls == ["index", "NEXT"]
    state = pause.load(tmp_path / "work")
    assert state["strikes"] == 2 and state["until"] >= second.timestamp() + 7200
    calls.clear()
    later = second + timedelta(hours=3)
    run(empty, clock=later)
    assert calls == ["index", "LAST"]
    calls.clear()
    assert run(stop, "deferred", later)["provider_paused"] == 1
    assert calls == ["index", "BLOCK"]
    calls.clear()
    run(empty, "deferred", later + timedelta(hours=5))
    assert calls == ["index", "NEXT"]
    saved = json.loads(target.read_text())["data"]["issuers"]
    assert saved["BLOCK"]["contracts"] is None and saved["NEXT"]["contracts"]
    assert all(saved[t]["purchases"] == r["purchases"] for t, r in body["issuers"].items())


def test_partial_pagination_does_not_publish_a_hit_or_a_false_zero(tmp_path, monkeypatch):
    body, target, calls, run = setup_batch(tmp_path, monkeypatch, ["STOP", "OTHER"])
    monkeypatch.setattr(trump_contracts, "PAGE_SIZE", 1)
    pages = []
    def incomplete(path, payload=None):
        if path.startswith("recipient/children/"):
            return []
        if path.endswith("_count/"):
            return dict(results={"contracts": 2}, spending_level="awards")
        page = payload["page"]
        pages.append(page)
        if page == 2:
            raise job.ProviderPause("USAspending", 503)
        hit = _award_row("CONT_AWD_TEST", "000000000001", "32.00")
        return dict(results=[hit], spending_level="awards",
                    page_metadata=dict(page=1, hasNext=True, last_record_unique_id=1, last_record_sort_value="32"))

    assert run(incomplete)["provider_paused"] == 1 and pages == [1, 2]
    saved = json.loads(target.read_text())["data"]["issuers"]
    assert saved["OTHER"] == body["issuers"]["OTHER"]
    assert saved["STOP"]["contracts"] is None and saved["STOP"]["contract_review"] == "collection"
    assert not list(evidence._source_events(saved["STOP"], "purchases", True))
    calls.clear()
    run(empty, clock=CLOCK+timedelta(hours=2))
    assert calls == ["index", "OTHER"]
    assert json.loads(target.read_text())["data"]["issuers"]["STOP"] == saved["STOP"]


def test_duplicate_award_does_not_inflate_coverage_or_generate_a_match(tmp_path, monkeypatch):
    _, target, _, run = setup_batch(tmp_path, monkeypatch, ["ONE", "TWO"])

    def disputed(path, payload=None):
        if path.startswith("recipient/children/"):
            return []
        uei = payload["filters"]["recipient_search_text"][0]
        return {**empty(path, payload), "results": [_award_row("CONT_AWD_DUPLICATE", uei, "32.00")]}

    report = run(disputed)
    assert report["disputed_awards"] == 1 and report["buyers_with_contract_data"] == 0
    records = json.loads(target.read_text())["data"]["issuers"]
    assert all(r["contracts"] is None and r["contract_review"] == "recipient" for r in records.values())
    assert run(disputed, "deferred") == {"targeted": 0}


def test_invalid_response_cannot_monopolize_manual_retries(tmp_path, monkeypatch):
    _, target, calls, run = setup_batch(tmp_path, monkeypatch, ["ONE", "TWO"])

    def invalid(*args):
        raise ValueError("Malformed response")

    assert run(invalid)["contracts_unavailable"] == 2
    calls.clear()
    assert run(invalid, "deferred")["contracts_unavailable"] == 1
    assert calls == ["index", "ONE"]
    calls.clear()
    assert run(empty, "deferred")["contracts"] == 1
    assert calls == ["index", "TWO"]
    records = json.loads(target.read_text())["data"]["issuers"]
    assert records["ONE"]["contracts"] is None and records["TWO"]["contracts"]


def test_deferred_recipient_cannot_displace_a_verified_recipient(tmp_path, monkeypatch):
    body, target, calls, run = setup_batch(tmp_path, monkeypatch, ["DONE", "RETRY"])
    records = body["issuers"]
    records["DONE"]["contracts"] = dict(as_of="2026-12-20", through="2026-12-20", events=[],
                                        roots=["000000000002"], excluded_recipients=0)
    records["RETRY"]["contract_review"] = "collection"
    target.write_text(json.dumps(evidence.seal(body)))
    os.utime(target, (NOW-7200, NOW-7200))
    before = target.read_bytes()
    with pytest.raises(ValueError, match="Conflicting recipient"):
        run(empty, "deferred")
    assert calls == ["index", "RETRY"] and target.read_bytes() == before


def test_work_slice_is_not_a_refusal(tmp_path, monkeypatch):
    body, target, calls, run = setup_batch(tmp_path, monkeypatch, ["NEXT"])
    def budget(*args):
        raise ConfluencePending()
    assert run(budget)["collection_paused"] == 1
    assert json.loads(target.read_text())["data"] == body
    calls.clear()
    assert run(empty)["contracts"] == 1 and calls == ["index", "NEXT"]


@pytest.mark.parametrize("status,header,minimum", [
    (429, "1", 6 * pause.HOUR), (403, None, pause.DAY), (503, None, pause.HOUR),
    (503, "172800", 2 * pause.DAY), (503, format_datetime(CLOCK+timedelta(days=3), usegmt=True), 3 * pause.DAY),
    (503, "secret-invalid-header", pause.DAY), (503, "9"*6000, pause.LAST_SECOND - NOW),
])
def test_private_deadline_honors_both_retry_after_formats(tmp_path, status, header, minimum):
    state = pause.load(tmp_path)
    until = pause.defer(tmp_path, state, "0000000001", status, header, NOW)
    assert until == NOW + minimum
    raw = (tmp_path / pause.FILE).read_bytes()
    assert b"secret" not in raw and pause.load(tmp_path)["until"] == until
    assert "UTC" in pause.notice(until)


def test_progressive_pause_resets_only_after_a_full_day_without_incident(tmp_path):
    now = NOW
    for hours in (1, 2, 4, 8, 16, 24, 24):
        until = pause.defer(tmp_path, pause.load(tmp_path), "0000000001", 503, None, now)
        assert until == now + hours * pause.HOUR
        now = until
    now += pause.DAY
    assert pause.defer(tmp_path, pause.load(tmp_path), "0000000001", 503, None, now) == now + pause.HOUR


@pytest.mark.parametrize("failure", [
    requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError,
    b"<html>private-response</html>", 302, 401, 502, 503, 429, 403, 408, 400,
])
def test_http_layer_never_retries_refusal_or_connection_error(tmp_path, monkeypatch, failure, capsys):
    db = seed(tmp_path)
    refresh(db, tmp_path)
    body = _snapshot(db, datetime.now(timezone.utc).date().isoformat())
    body["issuers"]["AAPL"]["contracts"] = None
    (tmp_path / evidence.FILE).write_text(json.dumps(evidence.seal(body)))
    monkeypatch.setitem(trump_contracts.REVIEWED_ROOTS, "0000320193", ("QK5Z0ZKGXG77",))
    calls = []
    def raw(session, limiter, url, **kwargs):
        if url.endswith("/company_tickers.json"):
            return b'{"0":{"ticker":"AAPL","title":"Apple Inc","cik_str":320193}}'
        if url.endswith(".json"):
            return b'{"cik":320193,"name":"Apple Inc"}'
        calls.append(url)
        assert limiter._min_interval >= 1
        if isinstance(failure, bytes):
            return failure
        if not isinstance(failure, int):
            raise failure("private-response")
        response = requests.Response()
        response.status_code = failure
        if failure not in (302, 401):
            response.headers["Retry-After"] = "90000"
        raise requests.HTTPError("private-response", response=response)

    monkeypatch.setattr(job, "_raw", raw)
    now = datetime.now(timezone.utc).timestamp()
    report = job.collect(tmp_path, db, "test", 1, ("priority",))
    assert report["provider_paused"] == 1 and len(calls) == 1
    delayed = isinstance(failure, int) and failure not in (302, 401)
    assert pause.load(tmp_path / "trump-evidence")["until"] >= now + (90000 if delayed else 3600)
    printed = capsys.readouterr().out
    assert "private-response" not in printed
    if isinstance(failure, int):
        assert f"HTTP {failure}" in printed
    elif failure is requests.Timeout:
        assert "délai dépassé" in printed
    elif isinstance(failure, bytes):
        assert "réponse illisible" in printed
    else:
        assert "erreur réseau" in printed


def test_recipient_checks_are_manual_isolated_and_not_repeated(tmp_path, monkeypatch):
    body, target, calls, run = setup_batch(tmp_path, monkeypatch, ["NEW", "WAIT", "FIRST", "SECOND"])
    records = body["issuers"]
    records["WAIT"]["contract_review"] = "collection"
    for t in ("FIRST", "SECOND"):
        records[t]["contract_review"] = "recipient"
    target.write_text(json.dumps(evidence.seal(body)))
    os.utime(target, (NOW-7200, NOW-7200))
    monkeypatch.setattr(job, "_recipient_evidence", lambda *_: None)
    for t in ("FIRST", "SECOND"):
        calls.clear()
        assert run(empty, "recipients")["buyers_with_contract_data"] == 0
        assert calls == ["index", t]
        assert json.loads(target.read_text())["data"] == body
    calls.clear()
    assert run(empty, "recipients") == {"targeted": 0} and not calls
    assert run(empty)["buyers_with_contract_data"] == 0 and calls == ["index", "NEW"]


def test_interrupted_recipient_review_is_not_retried_as_a_new_check(tmp_path, monkeypatch):
    body, target, calls, run = setup_batch(tmp_path, monkeypatch, ["ONE", "TWO"])
    for item in body["issuers"].values():
        item["contract_review"] = "recipient"
    target.write_text(json.dumps(evidence.seal(body)))

    def refused(*args):
        raise job.ProviderPause("USAspending", 503)

    assert run(refused, "recipients")["provider_paused"] == 1
    assert calls == ["index", "ONE"]
    saved = json.loads(target.read_text())["data"]["issuers"]
    assert saved["ONE"]["contract_review"] == "collection" and saved["ONE"]["contracts"] is None
    assert saved["TWO"] == body["issuers"]["TWO"]
    calls.clear()
    assert run(empty, "recipients", CLOCK + timedelta(hours=2))["contracts"] == 1
    assert calls == ["index", "TWO"]


@pytest.mark.parametrize("entry", ["not-json", "{}", '{"until":false,"strikes":0,"recent":[]}', "symlink"])
def test_corrupt_or_untrusted_pause_blocks_network(tmp_path, monkeypatch, entry):
    _, target, calls, run = setup_batch(tmp_path, monkeypatch, ["TEST"])
    work = tmp_path / "work"
    work.mkdir()
    original = target.read_bytes()
    if entry == "symlink":
        (work / pause.FILE).symlink_to(target)
    else:
        (work / pause.FILE).write_text(entry)
    with pytest.raises(ValueError):
        run(empty)
    assert not calls and target.read_bytes() == original
