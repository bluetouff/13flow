import hashlib
import json
from datetime import date, timedelta
from zipfile import ZipFile

import pytest

from smartmoney.api import create_app
from smartmoney.db import Store
from smartmoney.issuer_bindings import _digest
from smartmoney.issuer_disclosures import FILE, checksum, read
from smartmoney.issuer_disclosures_build import build
from tests.test_db_offline import AAPL, KO, _save

CIK = "0000320193"
UNLISTED = "0000021344"
MANAGER = "0001067983"
QUARTER = "2026-09-30"
TODAY = date(2026, 12, 31)
ANNUAL = f"{CIK}-26-000001"
OWNER = "0001234567-26-000001"
WRONG = "0001234567-26-000002"


def cache_xml(cache, accession, issuer):
    xml = f"""<ownershipDocument><documentType>4</documentType>
    <issuer><issuerCik>{issuer}</issuerCik></issuer>
    <reportingOwner><reportingOwnerId><rptOwnerCik>{CIK}</rptOwnerCik></reportingOwnerId></reportingOwner>
    </ownershipDocument>"""
    identity = f"{CIK}-{accession}"
    (cache / "form4-filings" / f"{identity}.json").write_text(json.dumps({
        "version": 1, "identity": identity, "xml": xml, "sha256": hashlib.sha256(xml.encode()).hexdigest(),
    }))


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        raise AssertionError("Unexpected network access")
    monkeypatch.setattr("socket.socket.connect", offline)
    monkeypatch.setenv("SMARTMONEY_DB_READONLY", "1")
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SMARTMONEY_PRO_API", "0")
    database = tmp_path / "market.db"
    with Store(str(database)) as store:
        for i, period in enumerate(("2026-06-30", QUARTER)):
            _save(store, MANAGER, "Berkshire Hathaway", "", f"{MANAGER}-26-00000{i}",
                  "13F-HR", f"2026-{8+3*i:02d}-10", period,
                  [("Apple Inc", AAPL, 4000, 20, ""), ("Other issuer", KO, 5000, 20, "")])
        store.apply_resolution(AAPL, "AAPL", None, "override", 1.0)

    binding = {AAPL: CIK, KO: UNLISTED}
    manifest = tmp_path / "issuer-bindings.json"
    manifest.write_text(json.dumps({
        "version": 1, "report_date": QUARTER, "audited_at": "2026-12-31T12:00:00+00:00",
        "bindings": binding, "bindings_sha256": _digest(binding), "manager_ciks": [MANAGER],
    }))
    (tmp_path / "annual-bulk").mkdir()
    (tmp_path / "form4-filings").mkdir()
    filed = (TODAY - timedelta(days=5)).isoformat()
    recent = {"form": ["20-F", "4", "4"], "accessionNumber": [ANNUAL, OWNER, WRONG],
              "filingDate": ["2026-03-05", filed, filed], "reportDate": ["2025-12-31", "", ""],
              "primaryDocument": ["report.htm", "", ""]}
    with ZipFile(tmp_path / "annual-bulk" / "submissions.zip", "w") as archive:
        archive.writestr(f"CIK{CIK}.json", json.dumps({
            "cik": int(CIK), "name": 'Apple <Example>', "tickers": ["AAPL"], "filings": {"recent": recent},
        }))
    cache_xml(tmp_path, OWNER, CIK)
    cache_xml(tmp_path, WRONG, UNLISTED)
    return database, manifest, tmp_path


def test_public_issuer_identity_and_documents_are_bound_to_actual_cusip(candidate):
    database, manifest, cache = candidate
    projection = build(manifest, database, cache, TODAY)
    assert set(projection["data"]["issuers"]) == {CIK, UNLISTED}
    assert projection["data"]["tickers"] == {"AAPL": [CIK, [AAPL]]}
    assert [row["accession"] for row in projection["data"]["issuers"][CIK]["form4"]] == [OWNER]
    (cache / FILE).write_text(json.dumps(projection))
    with create_app(str(database)).test_client() as client:
        for prefix in ("", "/fr"):
            page = client.get(f"{prefix}/issuers/{CIK}")
            assert page.status_code == 200
            assert b"Apple &lt;Example&gt;" in page.data and b"report.htm" in page.data
            assert b"20-F" in page.data and OWNER.encode() in page.data and WRONG.encode() not in page.data
            assert AAPL.encode() not in page.data and MANAGER.encode() not in page.data
            assert client.get(f"{prefix}/issuers/{UNLISTED}").status_code == 200
            assert client.get(f"{prefix}/issuers/0000000000").status_code == 404
        assert b"/issuers/" + UNLISTED.encode() in client.get("/issuers").data
        response = client.get("/stocks/AAPL")
        assert response.status_code == 200
        assert b"issuer-documents" in response.data
        assert b"/issuers" in client.get("/stocks").data


def test_mixed_cusips_block_ticker_link_and_invalid_read_model_fails_closed(candidate):
    database, manifest, cache = candidate
    monkey_database = Store(str(database))
    with monkey_database:
        monkey_database.apply_resolution(KO, "AAPL", None, "override", 1.0)
    projection = build(manifest, database, cache, TODAY)
    assert not projection["data"]["tickers"]
    file = cache / FILE
    file.write_text(json.dumps(projection))
    assert read(cache)["issuers"][CIK]["annual"]["form"] == "20-F"
    projection["data"]["issuers"][CIK]["annual"]["document"] = "https://example.com/false.htm"
    projection["sha256"] = checksum(projection["data"])
    file.write_text(json.dumps(projection))
    assert read(cache) is None


def test_issuer_release_restores_previous_projection_when_publication_stops(tmp_path, monkeypatch):
    from pathlib import Path
    from runpy import run_path
    release = run_path(str(Path(__file__).resolve().parents[1] / "deploy/issuer-disclosures-release.py"))
    instance = release["IssuerRelease"].__new__(release["IssuerRelease"])
    instance.data = tmp_path
    instance.issuer_path = tmp_path / FILE
    instance.uid, instance.gid = 0, 0
    instance.market_data = b"new market"
    instance.issuer_data = b"new issuers"
    instance.old = b"old issuers"
    instance.published = False
    instance.issuer_path.write_bytes(instance.old)

    def publish(path, raw, uid, gid):
        if raw == instance.issuer_data:
            raise OSError("interrupted issuer publication")
        path.write_bytes(raw)

    monkeypatch.setitem(instance.publish.__globals__, "atomic_file", publish)
    with pytest.raises(OSError, match="interrupted issuer publication"):
        instance.publish()
    assert instance.published
    instance.restore()
    assert instance.issuer_path.read_bytes() == instance.old
