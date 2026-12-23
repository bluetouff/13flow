"""Issuer-level reuse after an unrelated 13F correction. No provider traffic."""
from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest
import requests

from smartmoney import trump_context, trump_evidence as evidence, trump_identity, trump_spending_pause as pause
from smartmoney import trump_obligations as history, trump_obligations_refresh as worker
from smartmoney import trump_sectors, trump_evidence_refresh as collector
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint, atomic_json
from smartmoney.db import Store
from smartmoney.watch_store import refresh
from tests.test_db_offline import _save
from tests.test_trump_anomaly_offline import PERIODS, RIGHT, TARGET, prepared, write_history
from tests.test_trump_context_offline import CIK, install, refs
from tests.test_trump_obligations_offline import award, reply, tx
from tests.test_watch_panel_offline import client


def no_network(*args, **kwargs):
    pytest.fail("No network or provider calls")


@pytest.fixture
def saved(tmp_path, monkeypatch):
    monkeypatch.setattr(requests.Session, "request", no_network)
    db = prepared(tmp_path)
    body = install(tmp_path, db)
    body["issuers"]["X00"]["name"] = "X00 Corp"
    atomic_json(tmp_path / evidence.FILE, evidence.seal(body))
    day = datetime.now(timezone.utc).date().isoformat()
    support = {**body, "as_of": day, "issuers": {CIK: refs()}}
    atomic_json(tmp_path / trump_context.FILE, evidence.seal(support))
    return db, body


def revise(db, serial=1):
    # Amend a manager's filing, keeping X00 untouched and changing X23.
    cik = RIGHT[0]
    with Store(str(db)) as store:
        rows = []
        for i in range(24):
            qty = 80 if i == 0 else 100 + (serial if i == 23 else 0)
            rows.append((f"X{i:02}", f"AA{i:07}", qty * 20, qty, ""))
        _save(store, cik, "Filer 5", "Manager", f"{cik}-26-{999900 + serial:06d}",
              "13F-HR/A", f"2026-07-{serial:02}", PERIODS[0], rows, "RESTATEMENT", serial)
        for i in range(24):
            store.apply_resolution(f"AA{i:07}", f"X{i:02}", None, "test", 1)
    refresh(db, db.parent)


def resume(db, minimum):
    return worker.refresh(db.parent, db, ConfluenceCheckpoint(db.parent / "trump-evidence"),
                          no_network, datetime.now(timezone.utc), collector.ProviderPause, min_reused=minimum)


def test_two_amendments_keep_purchases_contracts_and_history_without_rewriting_sources(saved, monkeypatch):
    db, body = saved
    root = db.parent
    api = client(root, monkeypatch)
    sources = [root / f for f in (evidence.FILE, history.FILE, trump_context.FILE)]
    before = [(p.read_bytes(), p.stat().st_mtime_ns) for p in sources]
    current = body["input_sha256"]
    url = TARGET + "&sort=cross&q=X00"
    expected = api.get(url).json["rows"][0]["cross"]
    assert expected["history"]["verified"] == 2 and expected["revenue"]
    head = api.get("/api/watch/v2/panel").json["head"]
    for serial in (1, 2):
        revise(db, serial)
        panel = api.get("/api/watch/v2/panel").json
        assert panel["head"] > head and panel["input_sha256"] != current
        head, current = panel["head"], panel["input_sha256"]
        for prefix in ("/fr", ""):
            html = api.get(prefix + "/trump?level=divergences&nearby=1").text
            assert 'class="nearby-case"' in html and 'id="case-1"' in html and "X00" in html
        result = api.get(url).json
        assert result["rows"][0]["cross"]["history"] == expected["history"]
        assert result["rows"][0]["cross"]["revenue"] == expected["revenue"]
        assert result["coverage"]["purchases"]["checked"] == 1
        assert result["coverage"]["contracts"]["checked"] == 1
        report = resume(db, 3)
        assert report["reused"] == report["target"] == 3 and not report["new"]
        assert before == [(p.read_bytes(), p.stat().st_mtime_ns) for p in sources]


@pytest.mark.parametrize("problem", ["name", "fund", "cik", "unknown", "period", "seal", "missing_sector"])
def test_changed_identity_or_period_never_reuses_history(saved, monkeypatch, problem):
    db, body = saved
    revise(db)
    root = db.parent
    api = client(root, monkeypatch)
    assert api.get(TARGET).json["coverage"]["contracts"]["checked"] == 1
    sector = root / trump_sectors.FILE
    if problem == "missing_sector":
        sector.unlink()
    elif problem in ("fund", "cik", "unknown"):
        info = json.loads(sector.read_bytes())["data"]
        if problem == "cik":
            info["issuers"]["X00"][0] += 1
        else:
            del info["issuers"]["X00"]
            if problem == "fund":
                info["funds"].append("X00")
        write_history(sector, info)
    else:
        if problem == "period":
            body["periods"][1] = "2025-12-31"
        if problem == "name":
            body["issuers"]["X00"]["name"] = "Another issuer"
        data = evidence.seal(body)
        if problem == "seal":
            data["sha256"] = "0" * 64
        atomic_json(root / evidence.FILE, data)
    old = (root / history.FILE).read_bytes()
    assert api.get(TARGET).json["coverage"]["contracts"]["checked"] == 0
    assert 'class="nearby-case"' not in api.get("/fr/trump?level=divergences&nearby=1").text
    with pytest.raises(ValueError, match="Verified evidence"):
        resume(db, 3)
    assert (root / history.FILE).read_bytes() == old


def test_one_unconfirmed_issuer_does_not_hide_others_or_allow_partial_rewrite(saved, monkeypatch):
    db, body = saved
    other = deepcopy(body["issuers"]["X00"])
    other.update(cik="0000000002", name="X01")
    other["contracts"]["events"] = []
    other["purchases"]["events"] = []
    body["issuers"]["X01"] = other
    atomic_json(db.parent / evidence.FILE, evidence.seal(body))
    revise(db)
    api = client(db.parent, monkeypatch)
    assert api.get(TARGET).json["coverage"]["contracts"]["checked"] == 2
    sector = db.parent / trump_sectors.FILE
    info = json.loads(sector.read_bytes())["data"]
    info["issuers"]["X01"][0] = 1234
    write_history(sector, info)
    assert api.get(TARGET).json["coverage"]["contracts"]["checked"] == 1
    assert api.get(TARGET + "&q=X00&sort=cross").json["rows"][0]["cross"]["history"]["verified"] == 2
    with pytest.raises(ValueError, match="Verified evidence"):
        resume(db, 3)


def test_reviewed_symbol_requires_its_exact_dated_share(saved, monkeypatch):
    db, body = saved
    revise(db)
    wrong = trump_identity.Share("ZZ0000000", CIK, "X00", ("X00",), "test")
    monkeypatch.setitem(trump_identity.REVIEWED, tuple(body["periods"]), {"X00": wrong})
    assert client(db.parent, monkeypatch).get(TARGET).json["coverage"]["contracts"]["checked"] == 0


@pytest.mark.parametrize("mismatch", ["source", "digest"])
def test_no_overwriting_an_unrelated_history_after_amendment(saved, mismatch):
    db, _ = saved
    revise(db)
    path = db.parent / history.FILE
    body = json.loads(path.read_bytes())["data"]
    if mismatch == "source":
        body["issuers"]["X00"]["source"] = "0" * 64
    else:
        body["input_sha256"] = "0" * 64
    atomic_json(path, evidence.seal(body))
    before = path.read_bytes()
    with pytest.raises(ValueError, match="histories"):
        resume(db, 0)
    assert path.read_bytes() == before


def test_pending_award_only_is_fetched_and_reused_after_next_revision(saved):
    db, body = saved
    root = db.parent
    issuer = body["issuers"]["X00"]
    pending = issuer["contracts"]["events"][1]
    pending.update(award(), date="2026-06-17")
    atomic_json(root / evidence.FILE, evidence.seal(body))
    path = root / history.FILE
    saved_history = json.loads(path.read_bytes())["data"]
    doc = saved_history["issuers"]["X00"]
    doc["source"] = history.source_key(issuer)
    del doc["awards"]["CONT_AWD_1"]
    atomic_json(path, evidence.seal(saved_history))
    revise(db)
    calls = []

    def fetch(route, payload):
        calls.append((route, payload["award_id"]))
        return reply(tx(when=pending["date"]))

    report = worker.refresh(root, db, ConfluenceCheckpoint(root / "trump-evidence"),
                            fetch, datetime.now(timezone.utc), collector.ProviderPause, min_reused=2)
    assert calls == [("transactions/", pending["id"])]
    assert report["new"] == 1 and report["reused"] == 2
    after = json.loads(path.read_bytes())["data"]
    assert after["input_sha256"] == body["input_sha256"]
    assert doc["awards"].items() <= after["issuers"]["X00"]["awards"].items()
    revise(db, 2)
    assert resume(db, 3)["reused"] == 3


def test_large_resume_keeps_all_verified_awards_and_respects_pause(saved):
    db, body = saved
    root = db.parent
    issuer = body["issuers"]["X00"]
    template = issuer["contracts"]["events"][1]
    events = [dict(template, number=f"A{i}", id=f"CONT_AWD_A{i}_9000_-NONE-_-NONE-") for i in range(26282)]
    issuer["contracts"]["events"] = events
    # X23 lacks a sector identity but has no federal records to recover.
    body["issuers"]["X23"] = dict(issuer, cik="0000000024", name="X23", contracts=None,
                                   purchases=dict(issuer["purchases"], events=[]))
    atomic_json(root / evidence.FILE, evidence.seal(body))
    actions = {a["id"]: [[a["date"], "0", a["amount_usd"]]] for a in events[:26272]}
    doc = {"source": history.source_key(issuer), "awards": actions}
    atomic_json(root / history.FILE, evidence.seal({**body, "as_of": issuer["contracts"]["as_of"],
                                                   "issuers": {"X00": doc}}))
    work = root / "trump-evidence"
    pause.defer(work, pause.load(work), CIK, 429, "90000", int(datetime.now(timezone.utc).timestamp()))
    files = [root / evidence.FILE, root / history.FILE, root / trump_context.FILE, work / pause.FILE]
    before = [p.read_bytes() for p in files]
    revise(db)
    report = resume(db, 26272)
    assert report["provider_paused"] == 1 and report["new"] == 0
    assert report["reused"] == 26272 and report["target"] - report["reused"] == 10
    assert before == [p.read_bytes() for p in files]


def test_unclassified_empty_records_cannot_supply_a_public_match_or_start_collection(saved, monkeypatch):
    db, body = saved
    issuer = body["issuers"]["X00"]
    body["issuers"]["X23"] = dict(issuer, cik="0000000024", name="X23", contracts=None,
                                   purchases=dict(issuer["purchases"], events=[]))
    atomic_json(db.parent / evidence.FILE, evidence.seal(body))
    revise(db)
    api = client(db.parent, monkeypatch)
    assert api.get(TARGET + "&q=X23").json["rows"][0]["purchases"]["status"] == "unavailable"
    checkpoint = ConfluenceCheckpoint(db.parent / "trump-evidence")
    before = (db.parent / evidence.FILE).read_bytes()
    result = collector.refresh(db.parent, db, checkpoint, no_network, no_network,
                               sources=("priority",), clock=datetime.now(timezone.utc))
    assert result == {"targeted": 0}
    assert (db.parent / evidence.FILE).read_bytes() == before


def test_revalidation_is_discarded_if_the_market_changes_during_the_read(saved, monkeypatch):
    db, _ = saved
    revise(db)
    confirm = evidence.confirmed

    def change_market(*args, **kwargs):
        result = confirm(*args, **kwargs)
        assert "X00" in result
        revise(db, 2)
        return result

    monkeypatch.setattr(evidence, "confirmed", change_market)
    with pytest.raises(ValueError, match="Verified evidence"):
        resume(db, 3)
