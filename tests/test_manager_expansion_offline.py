"""Registry expansion, SEC verification, general ranking and Watch compatibility."""
from dataclasses import replace
from datetime import date
import json
import sqlite3
from types import SimpleNamespace

import pytest
import requests

from smartmoney import api, edgar, quality_release, tracker, watch_store
from smartmoney.amendments import rebuild_quarter
from smartmoney.confluence_cache import input_sha256
from smartmoney.db import Store
from smartmoney.edgar import Filing
from smartmoney.quality import quality_gate_report
from smartmoney.registry import (
    ADDITIONAL_MANAGERS, ARCHIVES, FIRST_TERM_MANAGERS, SUPERINVESTORS,
    TRUMP_CIKS, VERIFIED_CIKS, active_ciks, by_label,
)
from smartmoney.tracker import Tracker
from smartmoney.watch_store import refresh
from tests.test_db_offline import AAPL, KO, MSFT, _save
from tests.test_offline import _table
from tests.test_repair_offline import document
from tests.test_watch_panel_offline import client, page


FUND = by_label("Cantor")
CIK = "0001024896"
OLD = "0001067983"
Q1, Q2, Q3 = "2026-03-31", "2026-06-30", "2026-09-30"


@pytest.fixture(autouse=True)
def collection_date(monkeypatch):
    class Today(date):
        @classmethod
        def today(cls):
            return cls(2026, 12, 16)

    monkeypatch.setattr(tracker, "date", Today)
    monkeypatch.setattr(quality_release, "ADDITIONAL_MANAGERS", [FUND])


class Archive:
    def __init__(self):
        self.items = {}
        self.reads = 0
        self.listed = []

    def add(self, quarter, rows, *, amendment=None, number=1, omitted=False, mismatch=False, cik=CIK):
        seq = len(self.items) + 1
        f = Filing(cik, f"{cik}-26-{seq:06d}", "13F-HR/A" if amendment else "13F-HR",
                   quarter, quarter, "primary_doc.xml")
        total = sum(row[1] for row in rows)
        source = document(f, value=total, kind=amendment, number=number)
        source = source.replace(_table([("Company", AAPL, total, 50, "")]),
                                _table([("Company", *row) for row in rows]))
        source = source.replace("<tableEntryTotal>1", f"<tableEntryTotal>{len(rows)}")
        if mismatch:
            source = source.replace(f"<tableValueTotal>{total}", f"<tableValueTotal>{total+1}")
        if omitted:
            source = source.replace("</summaryPage>", "<isConfidentialOmitted>true</isConfidentialOmitted></summaryPage>")
        self.items[f.accession] = (f, source)
        return f

    def list_13f_filings(self, cik, **kwargs):
        self.listed.append(cik)
        return [replace(f) for f, _ in reversed(self.items.values()) if f.cik == cik]

    def get_text(self, url):
        self.reads += 1
        return self.items[url.split("/")[-1].removesuffix(".txt")][1]


def seed(store):
    for seq, quarter in enumerate([Q1, Q2]):
        _save(store, OLD, "Berkshire Hathaway", "Manager", f"{OLD}-26-{seq:06d}", "13F-HR",
              quarter, quarter, [("Apple", AAPL, 100 + seq * 100, 10 + seq * 10, "")])
    store.apply_resolution(AAPL, "AAPL", None, "openfigi", .95)


def test_daily_poll_keeps_published_consensus_until_a_real_change(tmp_path, monkeypatch):
    from run import cmd_sync
    from smartmoney import public_projection
    from smartmoney.confluence_cache import database_stamp

    path = tmp_path / "market.db"
    sec = Archive()
    sec.add(Q1, [(AAPL, 100, 10, "")])
    sec.add(Q2, [(AAPL, 200, 20, "")])
    http = client(tmp_path, monkeypatch)

    def sync():
        cmd_sync(sec, [FUND.label], str(path), False, 2, False, None, 0)

    with Store(str(path)) as s:
        seed(s)
    sync()
    public_projection.publish(path, tmp_path)
    before = database_stamp(path)
    first = http.get("/api/consensus/cockpit?view=preview").json
    assert first["buys"][0][0] == AAPL
    reads = sec.reads
    sync()
    assert sec.reads == reads and database_stamp(path) == before
    assert http.get("/api/consensus/cockpit?view=preview").json == first

    sec.add(Q2, [(KO, 200, 20, "")], amendment="RESTATEMENT")
    sync()
    assert sec.reads == reads + 1 and database_stamp(path) != before
    fresh = http.get("/api/consensus/cockpit?view=preview").json
    assert fresh["revision"] != first["revision"] and not fresh["buys"]

    # A ticker correction without a new accession still needs its journal entry.
    with sqlite3.connect(path) as db:
        db.execute("UPDATE holdings SET ticker='FIX' WHERE cusip=?", (KO,))
    public_projection.publish(path, tmp_path)
    head = http.get("/api/events/filings").json["head"]
    sync()
    assert http.get("/api/events/filings").json["head"] > head
    assert sec.reads == reads + 1


def test_registry_and_existing_confluence_fingerprint(monkeypatch):
    additions = {f.cik.zfill(10) for f in ADDITIONAL_MANAGERS}
    assert len(additions) == len(ADDITIONAL_MANAGERS) == 300
    assert additions <= VERIFIED_CIKS and additions.isdisjoint(TRUMP_CIKS)
    assert len(active_ciks() - additions) == 2243
    assert FUND == by_label("Cantor Fitzgerald") and FUND.cik.zfill(10) == CIK
    assert len({f.label.casefold() for f in SUPERINVESTORS}) == len(active_ciks()) == len(SUPERINVESTORS)
    assert not (active_ciks() & (set(ARCHIVES) | {"0000017018", "0001372349", "0001688906", "0002069999"}))
    assert {"0002059583", "0001893134", "0001710477", CIK} <= active_ciks()
    with Store(":memory:") as store:
        seed(store)
        previous = active_ciks() - VERIFIED_CIKS
        with monkeypatch.context() as m:
            m.setattr(api, "active_ciks", lambda: previous)
            old_hash = input_sha256(store, [OLD], Q2)
        assert input_sha256(store, [OLD], Q2) == old_hash
        sec = Archive()
        sec.add(Q2, [(AAPL, 100, 10, "")])
        Tracker(sec).sync_fund(store, FUND)
        assert input_sha256(store, [OLD], Q2) != old_hash
        gate = quality_gate_report(store)
        assert gate["trusted_ciks"] == [OLD] and gate["excluded_ciks"] == [CIK]


def test_first_term_batch_only_imports_new_filings_and_gates_both_rankings(tmp_path, monkeypatch):
    from smartmoney.trump_profiles import PROFILES

    groups = {"0001618824": "first_office", "0001380393": "first_office",
              "0001763409": "first_fed", "0001527166": "first_employer",
              "0000315066": "first_roster", "0001388788": "first_roster",
              "0001569532": "first_roster", "0001607841": "first_roster"}
    ciks = {f.cik.zfill(10) for f in FIRST_TERM_MANAGERS}
    assert {cik: PROFILES[cik].group for cik in ciks} == groups
    assert ciks <= VERIFIED_CIKS & TRUMP_CIKS
    assert "0001913045" not in active_ciks()  # Sequoia notice, not the reporting portfolio
    monkeypatch.setattr(quality_release, "ADDITIONAL_MANAGERS", FIRST_TERM_MANAGERS)
    sec, path = Archive(), tmp_path / "market.db"
    fmr = "0000315066"
    for cik in sorted(ciks):
        for i, quarter in enumerate((Q1, Q2)):
            sec.add(quarter, [(AAPL, 100 + 50 * i, 10 + 5 * i, "")], cik=cik, mismatch=cik == fmr)
    with Store(str(path)) as store:
        seed(store)
        previous = store.stored_accessions(OLD)
        result = quality_release.expand_registry(store, sec, add_funds=True)
        assert result["new_comparable"] == 7 and result["pending_ciks"] == [fmr]
        assert store.stored_accessions(OLD) == previous
        assert set(quality_gate_report(store)["comparable_ciks"]) == (ciks - {fmr}) | {OLD}
        with pytest.raises(ValueError, match="No new verified"):
            quality_release.expand_registry(store, sec, add_funds=True)
    assert sorted(sec.listed) == sorted(ciks) and sec.reads == 16
    refresh(path, tmp_path)
    http = client(tmp_path, monkeypatch)
    manifest = http.get("/api/watch/v2/panel").get_json()
    journal = http.get("/api/events/filings").get_json()
    assert manifest["head"] == journal["head"] and manifest["stream"] == journal["stream_id"]
    assert manifest["funds"] == 8
    qualified = {f.label for f in FIRST_TERM_MANAGERS if f.cik.zfill(10) != fmr}
    buys = http.get("/api/consensus/buys?min_funds=2").get_json()["rows"]
    assert len(buys) == 1 and buys[0]["n_funds"] == 8
    assert set(buys[0]["funds"]) == qualified | {"Berkshire Hathaway"}
    comparison = http.get("/api/trump").get_json()
    assert set(comparison["selection_ciks"]) == ciks - {fmr} and comparison["other_ciks"] == [OLD]
    assert ciks <= {r["cik"] for r in http.get("/api/funds").get_json()}
    for prefix in ("", "/fr"):
        profiles = http.get(prefix + "/trump?section=profiles").text
        card = profiles.split(f'id="cik-{fmr}"')[1].split("</article>")[0]
        assert "Abigail Johnson" in card and "2020-04-14" in card
        assert ("En observation" if prefix else "Watching") in card
        assert "Comparable" not in card
        assert f'href="{prefix}/trump?section=profiles#cik-0001763409"' in http.get(
            prefix + "/trump?detail=AAPL").text


def test_atomic_chain_overlap_and_restatement():
    sec = Archive()
    base = [(AAPL, 100, 10, ""), (KO, 120, 12, "")]
    sec.add(Q1, base)
    sec.add(Q2, base)
    amendment = sec.add(Q2, base + [(MSFT, 200, 20, "")], amendment="NEW HOLDINGS")
    valid = sec.items[amendment.accession]
    sec.items[amendment.accession] = (amendment, valid[1].replace(f"<cik>{CIK}", "<cik>123"))
    tracker = Tracker(sec)
    with Store(":memory:") as store:
        with pytest.raises(ValueError, match="cover mismatch"):
            tracker.sync_fund(store, FUND)
        assert not store.stored_accessions(CIK)
        sec.items[amendment.accession] = valid
        assert tracker.sync_fund(store, FUND) == 3
        assert store.load_portfolio(CIK).composition_status == "overlapping_amendment"
        assert not quality_gate_report(store)["trusted_ciks"]
        assert not tracker.latest_diff(FUND).changes
        assert store.conn.execute("SELECT COUNT(*) FROM holdings").fetchone()[0] == 7
        sec.add(Q2, base, amendment="RESTATEMENT", number=2)
        assert tracker.sync_fund(store, FUND) == 1
        assert store.load_portfolio(CIK).total_value == 220
        assert quality_gate_report(store)["comparable_ciks"] == [CIK]
        reads = sec.reads
        assert tracker.sync_fund(store, FUND) == 0 and sec.reads == reads


@pytest.mark.parametrize("flag,issue", [("mismatch", "unreconciled_table"), ("omitted", "omitted_holdings")])
def test_bad_baseline_is_retained_and_ages_out(flag, issue):
    sec = Archive()
    first = sec.add(Q1, [(AAPL, 100, 10, "")], **{flag: True})
    sec.add(Q2, [(AAPL, 150, 15, "")])
    with Store(":memory:") as store:
        tracker = Tracker(sec)
        tracker.sync_fund(store, FUND)
        rebuild_quarter(store.conn, CIK, Q1)
        assert store.load_portfolio(CIK, Q1).composition_status == issue
        assert store.get_filing(first.accession)["total_value"] == (101 if flag == "mismatch" else 100)
        assert not quality_gate_report(store)["trusted_ciks"]
        sec.add(Q3, [(AAPL, 200, 20, "")])
        tracker.sync_fund(store, FUND)
        assert quality_gate_report(store)["comparable_ciks"] == [CIK]


def test_staged_expansion_reaches_general_ranking_and_watch(tmp_path, monkeypatch):
    sec = Archive()
    sec.add(Q1, [(AAPL, 100, 10, "")])
    sec.add(Q2, [(AAPL, 200, 20, ""), (MSFT, 100, 10, "Call")])
    debt = sec.add(Q2, [(KO, 1000, 10000, "")], amendment="NEW HOLDINGS")
    sec.items[debt.accession] = (debt, sec.items[debt.accession][1].replace(">SH<", ">PRN<"))
    monkeypatch.setattr(quality_release, "VERIFIED_MANAGERS", [by_label("Berkshire Hathaway"), FUND])
    monkeypatch.setattr(quality_release, "VERIFIED_CIKS", {OLD, CIK})
    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        seed(store)
        original = store.stored_accessions(OLD)
        result = quality_release.expand_registry(store, sec, add_funds=True)
        assert result["gate"]["comparable_funds"] == 2
        assert result["new_comparable"] == 1 and result["new_pending"] == 0
        assert sec.listed == [CIK] and sec.reads == 3
        assert store.stored_accessions(OLD) == original
        head = store.conn.execute("SELECT MAX(sequence) FROM filing_events").fetchone()[0]
        writes = store.conn.total_changes
        with pytest.raises(ValueError, match="No new verified"):
            quality_release.expand_registry(store, sec, add_funds=True)
        assert store.conn.total_changes == writes
        assert sec.listed == [CIK] and sec.reads == 3
        assert store.conn.execute("SELECT MAX(sequence) FROM filing_events").fetchone()[0] == head
        assert store.load_portfolio(CIK).total_value == 1300
        assert store.load_portfolio(CIK).positions[(KO, "")].sh_prn_type == "PRN"
        assert not store.holders(KO, Q2)
        assert [x["cusip"] for x in store.consensus_holdings(Q2, min_funds=1)] == [AAPL]
    assert refresh(path, tmp_path)["symbols"] == 1
    http = client(tmp_path, monkeypatch)
    buys = http.get("/api/consensus/buys?min_funds=2").get_json()["rows"]
    assert len(buys) == 1 and buys[0]["n_funds"] == 2 and FUND.label in buys[0]["funds"]
    watch = page(http)
    assert set(watch) == {"AAPL"} and watch["AAPL"]["adds"] == 2
    positions = http.get(f"/api/fund/{CIK}").get_json()["positions"]
    debt_row = next(p for p in positions if p["cusip"] == KO)
    assert debt_row["principal"] == 10000 and debt_row["shares"] is None


def test_addition_requires_a_filing_and_leaves_future_amendments_to_sync(monkeypatch):
    monkeypatch.setattr(quality_release, "VERIFIED_MANAGERS", [FUND])
    monkeypatch.setattr(quality_release, "VERIFIED_CIKS", {CIK})
    sec = Archive()
    with Store(":memory:") as store:
        seed(store)
        with pytest.raises(ValueError, match="No 13F filings"):
            quality_release.expand_registry(store, sec, add_funds=True)
        sec.add(Q1, [(AAPL, 100, 10, "")])
        sec.add(Q2, [(AAPL, 200, 20, "")])
        result = quality_release.expand_registry(store, sec)
        assert quality_release.expand_registry(store, sec) == result
        sec.add(Q2, [(AAPL, 220, 22, "")], amendment="RESTATEMENT")
        with pytest.raises(ValueError, match="No new verified"):
            quality_release.expand_registry(store, sec, add_funds=True)
        assert sec.reads == 2 and sec.listed == [CIK, CIK, CIK]
        assert Tracker(sec).sync_fund(store, FUND, max_quarters=2) == 1
        assert sec.reads == 3 and store.load_portfolio(CIK).total_value == 220


def test_addition_ignores_absent_incumbents_and_never_redownloads_a_known_cik(monkeypatch):
    sec = Archive()
    sec.add(Q1, [(AAPL, 100, 10, "")])
    sec.add(Q2, [(AAPL, 200, 20, "")])
    with Store(":memory:") as store:
        seed(store)
        quality_release.expand_registry(store, sec, add_funds=True)
        assert sec.listed == [CIK] and sec.reads == 2
        with pytest.raises(ValueError, match="No new verified"):
            quality_release.expand_registry(store, sec, add_funds=True)
        assert sec.listed == [CIK] and sec.reads == 2


def test_addition_budget_covers_the_release_roster(monkeypatch):
    class StopAtFirstLookup:
        def list_13f_filings(self, cik, **kwargs):
            assert self.remaining == 3 * len(ADDITIONAL_MANAGERS) + 100 == 1000
            return []

    monkeypatch.setattr(quality_release, "ADDITIONAL_MANAGERS", ADDITIONAL_MANAGERS)
    with Store(":memory:") as store:
        seed(store)
        with pytest.raises(ValueError, match="No 13F filings"):
            quality_release.expand_registry(store, StopAtFirstLookup(), add_funds=True)


def test_addition_spaces_index_and_filing_requests(monkeypatch):
    clock = 100.0
    reads = []

    def sleep(seconds):
        nonlocal clock
        clock += seconds

    def read(url, **kwargs):
        reads.append(clock)
        response = requests.Response()
        response.status_code = 200
        response._content = b"{}"
        response._content_consumed = True
        return response

    client = quality_release.RepairClient("13flow fixture@example.com")
    monkeypatch.setattr(edgar, "time", SimpleNamespace(monotonic=lambda: clock, sleep=sleep))
    monkeypatch.setattr(client._session, "get", read)
    client.get_text(f"{edgar.DATA_HOST}/submissions/CIK{CIK}.json")
    client.get_text(f"{edgar.WWW_HOST}/Archives/edgar/data/{int(CIK)}/{CIK}26000001/{CIK}-26-000001.txt")
    client.get_text(f"{edgar.DATA_HOST}/submissions/CIK{OLD}.json")
    assert len(reads) == 3 and all(b - a >= 2 for a, b in zip(reads, reads[1:]))


def test_addition_commits_complete_managers_in_bounded_batches(monkeypatch):
    roster = ADDITIONAL_MANAGERS[:33]
    monkeypatch.setattr(quality_release, "ADDITIONAL_MANAGERS", roster)
    sec = Archive()
    for fund in roster:
        for quarter in (Q1, Q2):
            sec.add(quarter, [(AAPL, 100, 10, "")], cik=fund.cik.zfill(10))
    with Store(":memory:") as store:
        seed(store)
        sizes = []
        save = store.save_batch

        def record(groups):
            assert all(len(pairs) == 2 for pairs, _ in groups)
            sizes.append(len(groups))
            save(groups)

        monkeypatch.setattr(store, "save_batch", record)
        result = quality_release.expand_registry(store, sec, add_funds=True)
        assert result["new_comparable"] == 33 and not result["pending_ciks"]
        assert sizes == [32, 1] and sec.reads == 66 and len(sec.listed) == 33


@pytest.mark.parametrize("at_index", [False, True])
def test_throttle_saves_only_completed_managers_and_stops(monkeypatch, at_index):
    roster = ADDITIONAL_MANAGERS[:3]
    first, second, third = [f.cik.zfill(10) for f in roster]
    monkeypatch.setattr(quality_release, "ADDITIONAL_MANAGERS", roster)
    sec = Archive()
    for cik in (first, second, third):
        for quarter in (Q1, Q2):
            sec.add(quarter, [(AAPL, 100, 10, "")], cik=cik)
    original = sec.list_13f_filings if at_index else sec.get_text
    attempts = []

    def request(arg, **kwargs):
        attempts.append(arg)
        if len(attempts) == (2 if at_index else 4):
            response = requests.Response()
            response.status_code = 429
            response.headers["Retry-After"] = "120"
            raise requests.HTTPError(response=response)
        return original(arg, **kwargs)

    monkeypatch.setattr(sec, "list_13f_filings" if at_index else "get_text", request)
    with Store(":memory:") as store:
        seed(store)
        with pytest.raises(requests.HTTPError):
            quality_release.expand_registry(store, sec, add_funds=True)
        assert len(attempts) == (2 if at_index else 4)
        assert len(store.stored_accessions(first)) == 2
        assert not store.stored_accessions(second) and not store.stored_accessions(third)


def test_addition_with_no_comparable_managers_cannot_activate(monkeypatch):
    monkeypatch.setattr(quality_release, "VERIFIED_MANAGERS", [by_label("Berkshire Hathaway"), FUND])
    monkeypatch.setattr(quality_release, "VERIFIED_CIKS", {OLD, CIK})
    sec = Archive()
    sec.add(Q2, [(AAPL, 200, 20, "")])
    with Store(":memory:") as store:
        seed(store)
        previous = store.stored_accessions(OLD)
        with pytest.raises(ValueError, match=r"1 new managers are not comparable: .*missing_comparison_quarter"):
            quality_release.expand_registry(store, sec, add_funds=True)
        assert store.stored_accessions(OLD) == previous


def test_addition_quarantines_only_the_manager_missing_a_quarter(monkeypatch):
    other = by_label("Cantor Fitzgerald Investment Advisors")
    other_cik = other.cik.zfill(10)
    monkeypatch.setattr(quality_release, "ADDITIONAL_MANAGERS", [FUND, other])
    monkeypatch.setattr(quality_release, "VERIFIED_MANAGERS", [FUND, other])
    sec = Archive()
    sec.add(Q2, [(AAPL, 200, 20, "")])
    sec.add(Q1, [(AAPL, 100, 10, "")], cik=other_cik)
    sec.add(Q2, [(AAPL, 200, 20, "")], cik=other_cik)
    with Store(":memory:") as store:
        seed(store)
        report = quality_release.expand_registry(store, sec, add_funds=True)
        assert report["new_comparable"] == report["new_pending"] == 1
        assert report["pending_ciks"] == report["excluded"] == [CIK]
        assert set(quality_gate_report(store)["comparable_ciks"]) == {OLD, other_cik}


@pytest.mark.parametrize(("statuses", "successful"), [
    ([502, 504], True),
    ([502, 502, 502], False),
    ([404], False),
])
def test_addition_processes_other_filings_before_retrying(monkeypatch, statuses, successful):
    other = by_label("Cantor Fitzgerald Investment Advisors")
    other_cik = other.cik.zfill(10)
    monkeypatch.setattr(quality_release, "ADDITIONAL_MANAGERS", [FUND, other])
    monkeypatch.setattr(quality_release, "VERIFIED_MANAGERS", [FUND, other])
    monkeypatch.setattr(quality_release, "sleep", lambda _: None)
    sec = Archive()
    first = sec.add(Q1, [(AAPL, 100, 10, "")]).accession
    second = sec.add(Q2, [(AAPL, 200, 20, "")]).accession
    other_first = sec.add(Q1, [(AAPL, 100, 10, "")], cik=other_cik).accession
    other_second = sec.add(Q2, [(AAPL, 200, 20, "")], cik=other_cik).accession
    requests_seen = []
    errors = iter(statuses)
    read = sec.get_text

    with Store(":memory:") as store:
        seed(store)

        def get(url):
            accession = url.split("/")[-1].removesuffix(".txt")
            requests_seen.append(accession)
            if accession in (first, second):
                assert not store.stored_accessions(CIK)
            if accession == first:
                status = next(errors, None)
                if status is not None:
                    response = requests.Response()
                    response.status_code = status
                    raise requests.HTTPError(response=response)
                assert store.stored_accessions(other_cik) == {other_first, other_second}
            return read(url)

        monkeypatch.setattr(sec, "get_text", get)
        result = quality_release.expand_registry(store, sec, add_funds=True)
        if successful:
            assert result["new_comparable"] == 2 and result["new_pending"] == 0
            assert store.stored_accessions(CIK) == {first, second}
        else:
            assert result["new_comparable"] == result["new_pending"] == 1
            assert result["pending_ciks"] == [CIK]
            assert not store.stored_accessions(CIK)
        assert store.stored_accessions(other_cik) == {other_first, other_second}
        assert sec.listed == [CIK, other_cik]
        assert requests_seen[:4] == [first, second, other_first, other_second]
        assert requests_seen[4:] == [first] * (len(statuses) - 1 + successful)
        if not successful:
            monkeypatch.setattr(sec, "get_text", read)
            retry = quality_release.expand_registry(store, sec, add_funds=True)
            assert retry["new_comparable"] == 1 and not retry["pending_ciks"]
            assert sec.listed == [CIK, other_cik, CIK]
            assert store.stored_accessions(CIK) == {first, second}


@pytest.mark.parametrize(("status", "retry_after"), [(403, None), (429, None), (503, "60")])
def test_addition_stops_on_sec_access_or_backoff(monkeypatch, status, retry_after):
    sec = Archive()
    sec.add(Q1, [(AAPL, 100, 10, "")])
    sec.add(Q2, [(AAPL, 200, 20, "")])
    attempts = []

    def get(url):
        attempts.append(url)
        response = requests.Response()
        response.status_code = status
        if retry_after is not None:
            response.headers["Retry-After"] = retry_after
        raise requests.HTTPError(response=response)

    monkeypatch.setattr(sec, "get_text", get)
    with Store(":memory:") as store:
        seed(store)
        with pytest.raises(requests.HTTPError):
            quality_release.expand_registry(store, sec, add_funds=True)
        assert len(attempts) == 1
        assert not store.stored_accessions(CIK)


def test_staging_rejects_live_paths_and_skips_completed_migration(tmp_path, monkeypatch):
    source = tmp_path / "source.db"
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    path = candidate / source.name
    with Store(str(source)) as store:
        seed(store)
        with sqlite3.connect(path) as target:
            store.conn.backup(target)
        target.close()
    fingerprint = source.read_bytes()
    refresh(path, candidate)
    original_watch = (candidate / "watch-v1.db").read_bytes()
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(candidate))
    monkeypatch.setenv("SEC_UA", "offline")
    monkeypatch.setattr(quality_release, "PARENT", OLD)
    monkeypatch.setattr(quality_release, "VERIFIED_MANAGERS", [FUND])
    monkeypatch.setattr(quality_release, "VERIFIED_CIKS", {CIK})
    monkeypatch.setattr(quality_release, "prepare", lambda *a: pytest.fail("unrelated repair"))
    sec = Archive()
    monkeypatch.setattr(quality_release, "RepairClient", lambda ua: sec)
    sec.add(Q1, [(AAPL, 100, 10, "")])
    sec.add(Q2, [(AAPL, 200, 20, "")])
    with pytest.raises(SystemExit):
        quality_release.main(["--db", str(source)])
    monkeypatch.delenv("MASSIVE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="Missing Massive"):
        quality_release.main(["--db", str(path), "--add-funds"])
    monkeypatch.setenv("MASSIVE_API_KEY", "fixture")
    with monkeypatch.context() as context:
        context.setattr(quality_release, "PARENT", "0000000002")
        with pytest.raises(ValueError, match="Missing previous"):
            quality_release.main(["--db", str(path), "--add-funds"])
    assert sec.listed == []
    quality_release.main(["--db", str(path), "--add-funds"])
    assert (candidate / "watch-v1.db").read_bytes() == original_watch
    with pytest.raises(ValueError, match="No new verified"):
        quality_release.main(["--db", str(path), "--add-funds"])
    assert sec.listed == [CIK]
    assert sec.remaining == 103
    assert source.read_bytes() == fingerprint
    with Store(str(path), read_only=True) as store:
        assert len(store.stored_accessions(CIK)) == 2


def test_missing_profile_blocks_staging_before_watch_rebuild(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    with Store(str(path)) as store:
        seed(store)
    sec = Archive()
    for quarter in (Q1, Q2):
        sec.add(quarter, [(AAPL, 100, 10, "")], cik=FIRST_TERM_MANAGERS[0].cik.zfill(10))
    monkeypatch.setattr(quality_release, "PARENT", OLD)
    monkeypatch.setattr(quality_release, "ADDITIONAL_MANAGERS", FIRST_TERM_MANAGERS[:2])
    monkeypatch.setattr(quality_release, "RepairClient", lambda ua: sec)
    monkeypatch.setattr(quality_release, "check_watch_expansion", lambda *args: pytest.fail("partial panel"))
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SEC_UA", "offline")
    monkeypatch.setenv("MASSIVE_API_KEY", "fixture")
    with pytest.raises(ValueError, match="Missing 13F filings for a new cockpit profile"):
        quality_release.main(["--db", str(path), "--add-funds"])
    assert not (tmp_path / ".pending-13f.json").exists()


def test_unit_correction_invalidates_existing_watch_observation():
    sec = Archive()
    first = sec.add(Q1, [(AAPL, 100, 10, "")])
    with Store(":memory:") as store:
        t = Tracker(sec)
        t.sync_fund(store, FUND)
        sec.items[first.accession] = (first, sec.items[first.accession][1].replace(">SH<", ">PRN<"))
        t.sync_fund(store, FUND, force=True)
        events = [json.loads(r[0]) for r in store.conn.execute("SELECT payload_json FROM filing_events ORDER BY sequence")]
        assert len(events) == 2 and "holdings_hash" in events[-1]["changed_fields"]


def test_watch_budget_preserves_symbols_and_stored_history(monkeypatch):
    monkeypatch.setattr(watch_store, "PAGE_BYTES", 2000)
    db = sqlite3.connect(":memory:")
    db.executescript(watch_store.SCHEMA)
    rows = {f"T{i:02d}": dict(adds=1, trims=0, entries=0, exits=0) for i in range(48)}
    for symbol in rows:
        for day in range(10):
            db.execute("INSERT INTO observations(ticker,observed,reasons,payload) VALUES(?,?,?,?)",
                       (symbol, f"2026-12-{day+1:02d}T00:00:00+00:00", '["coverage"]', json.dumps(rows[symbol])))
    with db:
        digests = watch_store._publish(db, rows)
    assert len(digests) == 48
    payload = {}
    for (page,) in db.execute("SELECT payload FROM pages"):
        assert len(page.encode()) <= watch_store.PAGE_BYTES
        payload.update(json.loads(page))
    assert set(payload) == set(rows)
    assert all(len(v["history"]) == 10 for v in payload.values())
    assert all(v["history"][0]["observed"].startswith("2026-12-10") for v in payload.values())
    with pytest.raises(ValueError, match="budget"), db:
        watch_store._publish(db, {**rows, "T48": {**rows["T00"], "issuer": "A" * 800}})
    assert {digest for (digest,) in db.execute("SELECT digest FROM pages")} == set(digests)
    assert db.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 480
    db.close()
