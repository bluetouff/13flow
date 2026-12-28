import json
import sys
from zipfile import ZipFile

import pytest

from smartmoney.annual_financials_archive import archive_reader, MissingCompanyFacts
from smartmoney.annual_financials_refresh import SEC_TICKERS, main
from smartmoney.confluence_checkpoint import ConfluenceCheckpoint


CIK = "CIK0000001234"
SUB = f"https://data.sec.gov/submissions/{CIK}.json"
SHARD = f"https://data.sec.gov/submissions/{CIK}-submissions-001.json"
FACT = f"https://data.sec.gov/api/xbrl/companyfacts/{CIK}.json"


def put(path, entries):
    with ZipFile(path, "w") as archive:
        for name, value in entries:
            archive.writestr(name, json.dumps(value))


def test_reads_only_the_requested_official_member(tmp_path):
    put(tmp_path / "submissions.zip", [(CIK + ".json", {"cik": 1234}), (CIK + "-submissions-001.json", {"form": ["10-K"]})])
    put(tmp_path / "companyfacts.zip", [(CIK + ".json", {"cik": 1234, "facts": {}})])
    (tmp_path / "company_tickers.json").write_text(json.dumps({"0": {"cik_str": 1234, "ticker": "TEST"}}))
    with archive_reader(tmp_path) as sec:
        assert sec(SUB, limit=500)["cik"] == 1234
        assert sec(SHARD, limit=500)["form"] == ["10-K"]
        assert sec(FACT, limit=500)["facts"] == {}
        assert sec(SEC_TICKERS, limit=500)["0"]["ticker"] == "TEST"
        with pytest.raises(MissingCompanyFacts):
            sec(FACT.replace(CIK, "CIK0000005678"), limit=500)
        for url in (SUB, SHARD, FACT, SEC_TICKERS):
            with pytest.raises(ValueError, match="byte budget"):
                sec(url, limit=2)
        for url in (SUB.replace("data.sec.gov", "example.org"), SUB.replace(CIK, "../" + CIK), SUB + "?a=1"):
            with pytest.raises(ValueError, match="Unexpected"):
                sec(url, limit=500)


def test_refuses_ambiguous_official_member(tmp_path):
    with pytest.warns(UserWarning, match="Duplicate"):
        put(tmp_path / "submissions.zip", [(CIK + ".json", {}), (CIK + ".json", {})])
    put(tmp_path / "companyfacts.zip", [(CIK + ".json", {})])
    with pytest.raises(ValueError, match="ambiguous"):
        with archive_reader(tmp_path):
            pytest.fail("accepted duplicate archive key")


def test_bulk_waits_for_a_busy_lock_before_opening_the_database(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["refresh", "--db", str(tmp_path / "missing.db"),
                                     "--cache-dir", str(tmp_path), "--sec-archives", str(tmp_path)])
    with ConfluenceCheckpoint(tmp_path / "annual-filings").locked():
        with pytest.raises(SystemExit) as exc:
            main()
    assert exc.value.code == 75
