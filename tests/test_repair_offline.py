"""Rebuild historical filing composition without replacing source records."""

import fcntl
import json

import pytest
import requests

from smartmoney import filing_events, repair
from smartmoney.db import Store
from smartmoney.edgar import Filing
from tests.test_db_offline import AAPL, KO, MSFT, _save
from tests.test_offline import _table


CIK = "0001009207"
Q = "2024-03-31"


def filing(sequence, *, quarter=Q, amendment=None, filed=None):
    return Filing(CIK, f"0000902664-24-{sequence:06d}", "13F-HR/A" if amendment else "13F-HR",
                  filed or f"2024-05-{sequence+10:02d}", quarter, "primary_doc.xml")


def document(f, symbol=AAPL, value=100, *, kind="NEW HOLDINGS", number=1):
    period = f.report_date[5:] + "-" + f.report_date[:4]
    amendment = ""
    if f.form.endswith("/A"):
        amendment = f"""<isAmendment>true</isAmendment><amendmentNo>{number}</amendmentNo>
                         <amendmentInfo><amendmentType>{kind}</amendmentType></amendmentInfo>"""
    table = _table([("Company", symbol, value, 50, "")])
    return f"""<SEC-DOCUMENT>{f.accession}.txt
<SEC-HEADER>
ACCESSION NUMBER: {f.accession}
CONFORMED SUBMISSION TYPE: {f.form}
CENTRAL INDEX KEY: {f.cik}
CONFORMED PERIOD OF REPORT: {f.report_date.replace("-", "")}
FILED AS OF DATE: {f.filing_date.replace("-", "")}
</SEC-HEADER>
<DOCUMENT>
<TYPE>{f.form}
<XML>
<edgarSubmission xmlns="urn:sec">
<headerData><submissionType>{f.form}</submissionType>
<filerInfo><filer><credentials><cik>{f.cik}</cik></credentials></filer>
<periodOfReport>{period}</periodOfReport></filerInfo></headerData>
<formData><coverPage>{amendment}<reportCalendarOrQuarter>{period}</reportCalendarOrQuarter></coverPage>
<summaryPage><tableEntryTotal>1</tableEntryTotal><tableValueTotal>{value}</tableValueTotal></summaryPage>
</formData></edgarSubmission>
</XML>
</DOCUMENT>
<DOCUMENT>
<TYPE>INFORMATION TABLE
<XML>
{table}
</XML>
</DOCUMENT>
</SEC-DOCUMENT>"""


def save(store, f, symbol, value):
    _save(store, CIK, "Original label", "Manager", f.accession, f.form, f.filing_date,
          f.report_date, [("Company", symbol, value, 50, "")])


class FixtureClient:
    def __init__(self, *pairs):
        self.filings = [f for f, _ in pairs]
        self.docs = {f.accession + ".txt": doc for f, doc in pairs}
        self.calls = []

    def list_13f_filings(self, cik, *, since):
        assert cik == CIK
        self.calls.append(since)
        return self.filings

    def get_text(self, url):
        name = url.rsplit("/", 1)[-1]
        self.calls.append(name)
        if isinstance(self.docs[name], Exception):
            raise self.docs[name]
        return self.docs[name]


def test_missing_base_and_intermediate_are_recovered_atomically(tmp_path):
    base, first, second = filing(1), filing(2, amendment=True), filing(3, amendment=True)
    client = FixtureClient((base, document(base)), (first, document(first, KO, 20)),
                           (second, document(second, MSFT, 50, number=2)))
    with Store(str(tmp_path / "data.db")) as s:
        save(s, second, MSFT, 50)
        s.conn.execute("UPDATE holdings SET ticker='MSFT'")
        s.conn.execute("DELETE FROM filing_revisions")
        # Snapshot predates the filing journal, as well as amendment metadata.
        s.conn.execute("DELETE FROM filing_events")
        s.conn.commit()
        raw = tuple(s.conn.execute("SELECT * FROM holdings").fetchone())
        assert repair.repair_pending(s, client) == {
            "pending": 1, "repaired": 1, "unresolved": 0, "remaining": 0,
        }
        pf = s.load_portfolio(CIK)
        assert pf.total_value == 170 and pf.composition_status == "complete"
        assert pf.source_accessions == [f.accession for f in (base, first, second)]
        assert tuple(s.conn.execute("SELECT * FROM holdings WHERE accession=?", (second.accession,)).fetchone()) == raw
        changes = filing_events.read(s.conn)["events"]
        assert len(changes) == 2 and changes[-1]["kind"] == "data_revised"
        assert changes[-1]["before"]["portfolio_value_usd"] is None
        assert changes[-1]["after"]["portfolio_value_usd"] == 170
        client.calls.clear()
        assert repair.repair_pending(s, client)["pending"] == 0
        assert not client.calls


def test_gapped_addition_rolls_back_base_metadata_and_events(tmp_path):
    base, second = filing(1), filing(3, amendment=True)
    client = FixtureClient((base, document(base)), (second, document(second, KO, 20, number=2)))
    with Store(str(tmp_path / "data.db")) as s:
        save(s, second, KO, 20)
        assert repair.repair_pending(s, client)["unresolved"] == 1
        assert not s.has_filing(base.accession)
        assert s.load_portfolio(CIK).composition_status == "unknown_amendment"
        assert filing_events.read(s.conn)["head"] == 1


def test_first_confirmed_restatement_replaces_rather_than_extending_prior_versions(tmp_path):
    base, second = filing(1), filing(3, amendment=True)
    client = FixtureClient((base, document(base)), (second, document(second, KO, 20,
                           kind="RESTATEMENT", number=2)))
    with Store(str(tmp_path / "data.db")) as s:
        save(s, base, AAPL, 100)
        save(s, second, KO, 20)
        assert repair.repair_pending(s, client)["repaired"] == 1
        assert s.load_portfolio(CIK).total_value == 20
        assert client.calls == [Q, second.accession + ".txt"]


def test_local_source_disagreement_cannot_overwrite_an_accession(tmp_path):
    f = filing(3, amendment=True)
    client = FixtureClient((f, document(f, KO, 20, kind="RESTATEMENT")))
    with Store(str(tmp_path / "data.db")) as s:
        save(s, f, MSFT, 20)
        assert repair.repair_pending(s, client)["unresolved"] == 1
        assert s.load_portfolio(CIK).composition_status == "unknown_amendment"
        assert (MSFT, "") in s.load_portfolio(CIK).positions


def test_contradictory_revision_metadata_is_not_overwritten(tmp_path):
    f = filing(3, amendment=True)
    client = FixtureClient((f, document(f, KO, 20, kind="RESTATEMENT")))
    with Store(str(tmp_path / "data.db")) as s:
        save(s, f, KO, 20)
        s.conn.execute("UPDATE filing_revisions SET amendment_type='NEW HOLDINGS'")
        s.conn.commit()
        assert repair.repair_pending(s, client)["unresolved"] == 1
        assert s.load_portfolio(CIK).composition_status == "unknown_amendment"
        assert s.get_filing(f.accession)["amendment_type"] == "NEW HOLDINGS"


def test_missing_accession_and_bad_quarter_do_not_trigger_requests(tmp_path):
    f = filing(2, amendment=True)
    with Store(str(tmp_path / "data.db")) as s:
        save(s, f, KO, 20)
        client = FixtureClient()
        assert repair.repair_pending(s, client)["unresolved"] == 1
        assert client.calls == [Q]
        s.conn.execute("UPDATE filings SET report_date='2024-01-42'")
        s.conn.commit()
        client.calls.clear()
        assert repair.repair_pending(s, client)["unresolved"] == 1
        assert not client.calls


def test_unit_review_and_journal_are_atomic(tmp_path, monkeypatch):
    f = filing(3, amendment=True)
    client = FixtureClient((f, document(f, KO, 20, kind="RESTATEMENT")))
    with Store(str(tmp_path / "data.db")) as s:
        save(s, f, KO, 20)

        def fail(store, periods):
            assert periods == {Q} and store.conn.in_transaction
            raise RuntimeError("interrupted check")

        monkeypatch.setattr(repair, "refresh_units", fail)
        with pytest.raises(RuntimeError):
            repair.repair_pending(s, client)
        assert s.load_portfolio(CIK).composition_status == "unknown_amendment"
        assert filing_events.read(s.conn)["head"] == 1


@pytest.mark.parametrize("old,new", [
    ("CENTRAL INDEX KEY: " + CIK, "CENTRAL INDEX KEY: 0000000001"),
    ("ACCESSION NUMBER:", "WRONG ACCESSION NUMBER:"),
    ("FILED AS OF DATE: 20240511", "FILED AS OF DATE: 20240512"),
    ("<cik>" + CIK, "<cik>0000000001"),
    ("<periodOfReport>03-31-2024", "<periodOfReport>06-30-2024"),
    ("<tableValueTotal>100", "<tableValueTotal>100000"),
    ("<tableEntryTotal>1", "<tableEntryTotal>2"),
    ("<amendmentNo>1", "<amendmentNo>0"),
    ("<amendmentType>NEW HOLDINGS", "<amendmentType>UNDECLARED"),
    ("<TYPE>INFORMATION TABLE", "<TYPE>OTHER"),
])
def test_unverified_submission_is_rejected_before_writing(old, new):
    f = filing(1, amendment=True)
    with pytest.raises(ValueError):
        repair.verified_portfolio(FixtureClient((f, document(f).replace(old, new))), f, "Test")


def test_unit_switch_applies_to_submission_date_not_quarter():
    f = filing(1, amendment=True, quarter="2022-09-30", filed="2022-12-30")
    assert repair.verified_portfolio(FixtureClient((f, document(f))), f, "Test").total_value == 100_000
    f.filing_date = "2023-01-03"
    assert repair.verified_portfolio(FixtureClient((f, document(f))), f, "Test").total_value == 100


def test_rate_limit_stops_run_and_completed_quarters_are_skipped_on_resume(tmp_path):
    last = filing(3, amendment=True)
    prior = filing(2, amendment=True, quarter="2023-12-31")
    response = requests.Response()
    response.status_code = 429
    client = FixtureClient((last, document(last, kind="RESTATEMENT")),
                           (prior, requests.HTTPError(response=response)))
    with Store(str(tmp_path / "data.db")) as s:
        save(s, last, AAPL, 100)
        save(s, prior, AAPL, 100)
        with pytest.raises(requests.HTTPError):
            repair.repair_pending(s, client)
        assert client.calls == [prior.report_date, last.accession + ".txt", prior.accession + ".txt"]
        client.calls.clear()
        client.docs[prior.accession + ".txt"] = document(prior, kind="RESTATEMENT")
        assert repair.repair_pending(s, client)["repaired"] == 1
        assert client.calls == [prior.report_date, prior.accession + ".txt"]


def test_edgar_queries_only_relevant_shards(monkeypatch):
    client = repair.RepairClient("13flow fixture@example.com")
    root = f"https://data.sec.gov/submissions/CIK{CIK}"
    calls = []

    def get(url):
        calls.append(url)
        if url == root + ".json":
            return json.dumps({"cik": CIK, "filings": {"recent": {}, "files": [
                {"name": f"CIK{CIK}-submissions-001.json", "filingTo": "2024-06-30"},
                {"name": f"CIK{CIK}-submissions-002.json", "filingTo": "2024-03-30"},
            ]}})
        return json.dumps({"form": ["13F-HR", "13F-HR/A"], "reportDate": ["2023-12-31", Q],
                           "filingDate": ["2024-02-14", "2024-05-15"],
                           "accessionNumber": [filing(1).accession, filing(2).accession]})

    monkeypatch.setattr(client, "get_text", get)
    assert [f.accession for f in client.list_13f_filings(CIK, since=Q)] == [filing(2).accession]
    assert calls == [root + ".json", root + "-submissions-001.json"]


def test_no_redirect_or_retry_and_reject_invalid_paths(monkeypatch):
    client = repair.RepairClient("13flow fixture@example.com")
    root = f"https://data.sec.gov/submissions/CIK{CIK}.json"
    calls = []

    def redirect(url, **kwargs):
        assert kwargs["allow_redirects"] is False
        calls.append(url)
        response = requests.Response()
        response.status_code = 302
        response._content_consumed = True
        return response

    monkeypatch.setattr(client._session, "get", redirect)
    with pytest.raises(ValueError):
        client.get_text(root + "/../test")
    with pytest.raises(requests.HTTPError):
        client.get_text(root)
    client.remaining = 0
    with pytest.raises(requests.RequestException):
        client.get_text(root)
    assert calls == [root]


def test_cli_inventory_is_offline_then_apply_requires_free_lock_and_creates_backup(tmp_path, monkeypatch, capsys):
    path = str(tmp_path / "data.db")
    f = filing(2, amendment=True)
    with Store(path) as s:
        save(s, f, KO, 20)
    before = (tmp_path / "data.db").read_bytes()
    monkeypatch.delenv("SEC_UA", raising=False)
    repair.main(["--db", path])
    assert json.loads(capsys.readouterr().out)["pending"] == 1
    assert (tmp_path / "data.db").read_bytes() == before
    client = FixtureClient((f, document(f, KO, 20, kind="RESTATEMENT")))
    monkeypatch.setattr(repair, "RepairClient", lambda ua: client)
    args = ["--db", path, "--apply", "--limit", "1", "--quarter", Q, "--cik", CIK]
    with (tmp_path / "edgar-ingest.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            repair.main(args)
    assert not client.calls
    repair.main(args)
    backup, = tmp_path.glob("before-13f-repair-*.db")
    with Store(str(backup), read_only=True) as snapshot:
        assert snapshot.load_portfolio(CIK).composition_status == "unknown_amendment"
    with Store(path, read_only=True) as updated:
        assert updated.load_portfolio(CIK).composition_status == "complete"
