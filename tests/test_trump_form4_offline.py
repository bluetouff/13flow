"""Form 4 views stay independent of the 13F ingestion and the Watch contract."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import time
from types import SimpleNamespace

import pytest

from smartmoney.api_signals import confluence_payload
from smartmoney.confluence_cache import current_inputs
from smartmoney.forms4 import Form4Client
from smartmoney.sample_confluence import sample_signals
from smartmoney.trump import issuer_activity, read_panel
from smartmoney.trump_form4 import FILE, _digest, parse_owner, refresh_owners
from smartmoney.trump_people import OWNERS, PEOPLE
from smartmoney.trump_profiles import PROFILES
from smartmoney.watch_store import refresh
from tests.test_trump_offline import seed
from tests.test_watch_panel_offline import client, page

A, B = "0002031474", "0002048880"
ACC = "0000000001-26-000001"
XML = """<ownershipDocument xmlns="urn:ownership"><documentType>4</documentType>
<aff10b5One>1</aff10b5One><issuer><issuerCik>999</issuerCik><issuerName>&lt;script&gt;test&lt;/script&gt;</issuerName>
<issuerTradingSymbol>TEST</issuerTradingSymbol></issuer>
<reportingOwner><reportingOwnerId><rptOwnerCik>2048880</rptOwnerCik></reportingOwnerId></reportingOwner>
<reportingOwner><reportingOwnerId><rptOwnerCik>2031474</rptOwnerCik></reportingOwnerId><reportingOwnerRelationship>
<isOfficer>true</isOfficer></reportingOwnerRelationship>
<reportingOwnerAddress>private-canary</reportingOwnerAddress></reportingOwner>
<nonDerivativeTable><nonDerivativeTransaction>
<securityTitle><value>Stock</value></securityTitle>
<transactionDate><value>2025-01-05</value></transactionDate>
<transactionCoding><transactionCode>S</transactionCode></transactionCoding>
<transactionAmounts><transactionShares><value>500.0001</value></transactionShares>
<transactionAcquiredDisposedCode><value>D</value></transactionAcquiredDisposedCode></transactionAmounts>
<ownershipNature><directOrIndirectOwnership><value>I</value></directOrIndirectOwnership></ownershipNature>
</nonDerivativeTransaction></nonDerivativeTable>
<derivativeTable><derivativeTransaction><transactionCoding><transactionCode>M</transactionCode></transactionCoding>
<transactionAmounts><transactionPricePerShare><value>0</value></transactionPricePerShare></transactionAmounts>
</derivativeTransaction></derivativeTable></ownershipDocument>"""


def collector(tmp_path, monkeypatch, stamp, *, invalid=False):
    f4 = Form4Client("Offline test@example.org", cache_dir=tmp_path / "xml")
    downloads = []

    def get(url):
        if url.endswith("/test.xml"):
            downloads.append(url)
            return SimpleNamespace(text=XML)
        cik = url.split("CIK")[-1].split(".")[0]
        assert cik in OWNERS
        if invalid and cik == max(OWNERS):
            raise OSError("collector unavailable")
        n = int(cik in (A, B))
        submissions = {"cik": cik, "filings": {"files": [], "recent": {
            "form": ["4"] * n, "accessionNumber": [ACC] * n, "primaryDocument": ["xslF345X05/test.xml"] * n,
            "filingDate": [stamp.date().isoformat()] * n}}}
        return SimpleNamespace(json=lambda: submissions)

    monkeypatch.setattr(f4, "_get", get)
    return f4, downloads


def test_people_registry_and_identity():
    assert {c for p in PEOPLE for c in p.funds} == set(PROFILES)
    assert len(OWNERS) == len([p for p in PEOPLE if p.cik]) == 34
    assert len({c for p in OWNERS.values() for c in p.funds}) == 34
    assert not OWNERS.keys() & PROFILES.keys()
    meta = {"form": "4/A", "filing_date": "2025-01-06", "accession": ACC}
    assert parse_owner(XML.replace(">4<", ">4/A<"), A, meta)["form"] == "4/A"
    with pytest.raises(ValueError):
        parse_owner(XML, A, meta)
    for xml in (XML.replace("2031474", "2031475"), XML.replace("500.0001", "NaN"),
                XML.replace(">999<", ">0<"), XML.replace(">I<", ">X<"),
                '<!DOCTYPE d [<!ENTITY x "x">]>' + XML.replace("Stock", "&x;")):
        with pytest.raises(ValueError):
            parse_owner(xml, A, dict(meta, form="4"))


def test_owner_list_must_be_complete_and_bound(monkeypatch):
    f4 = Form4Client("Offline test@example.org")
    for cik, files in ((B, []), (A, [{"filingTo": "2025-01-01"}])):
        monkeypatch.setattr(f4, "_get", lambda url: SimpleNamespace(json=lambda: {
            "cik": cik, "filings": {"files": files, "recent": {}}}))
        with pytest.raises(ValueError):
            f4.list_form4_accessions(A, since=datetime(2025, 1, 1).date(), strict=True, reporting_owner=True)


def test_atomic_resumption_and_read_only_owner_filters(tmp_path, monkeypatch):
    path = seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    assert api.get("/api/trump?level=people").status_code == 503
    assert "Suivi nominatif indisponible" in api.get("/fr/trump?level=people").text
    before = hashlib.sha256(path.read_bytes()).digest()
    now = datetime.now(timezone.utc)
    f4, downloads = collector(tmp_path, monkeypatch, now)
    assert refresh_owners(tmp_path, f4, now) == 1
    assert len(downloads) == 1
    snapshot = tmp_path / FILE
    original = snapshot.read_bytes()
    f4, downloads = collector(tmp_path, monkeypatch, now, invalid=True)
    with pytest.raises(OSError):
        refresh_owners(tmp_path, f4, now)
    assert not downloads and snapshot.read_bytes() == original
    monkeypatch.setattr(Form4Client, "_get", lambda *args: pytest.fail("HTTP worker contacted EDGAR"))
    for query in ("", "&q=tes", "&person=" + A, "&fund=0001024896", "&kind=M", "&kind=S&page=99"):
        r = api.get("/api/trump?level=people" + query)
        assert r.status_code == 200 and "private-canary" not in r.text
        assert r.json["matched"] == sum(r.json["months"].values()) == 1
        doc, = r.json["rows"]
        assert doc["owners"] == [A, B] and doc["declarants"] == 2
        assert doc["plan_10b5_1"] is True and doc["roles"] == {A: ["isOfficer"], B: []}
        stock, opt = doc["lines"]
        assert stock["table"] == "I" and stock["price"] is None and stock["shares"] == "500.0001"
        assert stock["ownership"] == "I" and stock["date"] == "2025-01-05"
        assert opt["table"] == "II" and opt["price"] == "0" and opt["ownership"] is None
    html = api.get("/fr/trump?level=people").text
    assert "Dépôt conjoint" in html and "&lt;script&gt;test" in html and "private-canary" not in html
    assert f"/999/{ACC.replace('-', '')}/{ACC}-index.htm" in html
    assert "Aucun CIK personnel confirmé" in api.get("/fr/trump?level=people&fund=0001446194").text
    assert api.get("/api/trump?level=people&kind=P").json["matched"] == 0
    assert api.get("/api/trump?level=people").json["active"] == 2
    for bad in ("level=none", "level=people&person=1", "level=people&fund=0001446194&person=" + A,
                "level=people&level=people", "level=issuers&kind=M", "level=issuers&person=" + B,
                "person=" + B, "level=people&base=others", "level=people&kind=PS"):
        assert api.get("/api/trump?" + bad).status_code == 400
    assert before == hashlib.sha256(path.read_bytes()).digest()
    assert not (tmp_path / "watch-v1.db").exists()


def test_people_snapshot_expires_without_a_file_change(tmp_path, monkeypatch):
    from smartmoney import trump_form4

    seed(tmp_path)
    http = client(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    f4, _ = collector(tmp_path, monkeypatch, now)
    refresh_owners(tmp_path, f4, now)
    url = "/api/trump?level=people"
    assert http.get(url).status_code == 200
    monkeypatch.setattr(trump_form4, "_snapshot", lambda *_: pytest.fail("unnecessary reload"))
    monkeypatch.setattr(time, "time", lambda: now.timestamp() + 120)
    assert http.get(url).status_code == 200

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(hours=48, seconds=1)

    monkeypatch.setattr(trump_form4, "datetime", Later)
    assert http.get(url).status_code == 503


@pytest.mark.parametrize("case", ["stale", "future", "roster", "invalid", "tampered", "private", "symlink"])
def test_owner_cache_failures(tmp_path, monkeypatch, case):
    seed(tmp_path)
    api = client(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    f4, _ = collector(tmp_path, monkeypatch, now)
    refresh_owners(tmp_path, f4, now)
    path = tmp_path / FILE
    assert api.get("/api/trump?level=people").status_code == 200
    data = json.loads(path.read_text())
    if case in ("stale", "future"):
        then = now + timedelta(hours=-49 if case == "stale" else 1)
        f4, _ = collector(tmp_path, monkeypatch, then)
        refresh_owners(tmp_path, f4, then)
    elif case == "symlink":
        target = path.rename(tmp_path / "target")
        path.symlink_to(target)
    else:
        if case == "roster":
            data["owners"].pop()
        elif case == "invalid":
            data["rows"][0]["accession"] = "../invalid"
            data["digest"] = _digest(data)
        elif case == "private":
            data["rows"][0]["internal"] = "private-canary"
            data["digest"] = _digest(data)
        else:
            data["rows"] = []
        path.write_text(json.dumps(data))
    assert api.get("/api/trump?level=people").status_code == 503
    assert 'data-panel="unavailable"' in api.get("/trump?level=people").text


def test_held_issuers_current_verified_and_no_exits(tmp_path, monkeypatch):
    path = seed(tmp_path)
    refresh(path, tmp_path)
    api = client(tmp_path, monkeypatch)
    before = page(api)
    assert api.get("/api/trump?level=issuers").status_code == 503
    stamp = datetime.now(timezone.utc).isoformat()
    signal = sample_signals()[0]
    signals = [replace(signal, ticker=t) for t in ("AAPL", "MSFT", "OTHER")]
    quarter, digest = current_inputs(path)
    payload = confluence_payload(signals, 90, metadata={
        "generated_at": stamp, "edgar_refresh_verified": True, "provider": "live_store_confluence",
        "edgar_refresh": {"oldest_source_checked_at": stamp, "completed_at": stamp,
                          "issuers_checked": 3, "issuers_requested": 3, "issuer_failures": 0},
        "universe_coverage": {"report_date": quarter, "eligible_tickers": 3, "input_sha256": digest}})
    payload["signals"][0]["insider"].update(buy_value_usd=2, sell_value_usd=0, secret="private-canary")
    payload["signals"][1]["insider"].update(buy_value_usd=0, sell_value_usd=1)
    cache = tmp_path / "confluence-90.json"
    cache.write_text(json.dumps(payload))
    r = api.get("/api/trump?level=issuers")
    assert r.status_code == 200 and r.json["covered"] == r.json["held"] == 2 and "private-canary" not in r.text
    assert r.json["with_sales"] == r.json["with_purchases"] == 1
    with monkeypatch.context() as reuse:
        from smartmoney import confluence_cache, trump
        reuse.setattr(time, "time", lambda: datetime.now(timezone.utc).timestamp() + 120)
        reuse.setattr(trump, "_issuer_rows", lambda *_: pytest.fail("rebuilt issuer ranking"))
        assert api.get("/api/trump?level=issuers&kind=P").json["matched"] == 1
        clock = datetime.now(timezone.utc) + timedelta(hours=27)
        from smartmoney.api_signals import confluence_cache_metadata
        reuse.setattr(confluence_cache, "confluence_cache_metadata",
                      lambda receipt: confluence_cache_metadata(receipt, now=clock))
        assert api.get("/api/trump?level=issuers").status_code == 503
    assert api.get("/api/trump?level=issuers&kind=S").json["rows"][0]["ticker"] == "MSFT"
    assert api.get("/api/trump?level=issuers&fund=0001393825").json["matched"] == 1
    assert 'href="/signals/AAPL"' in api.get("/fr/trump?level=issuers").text
    assert page(api) == before

    def uncached(name, factory, **kwargs):
        return factory()

    panel = read_panel(tmp_path, path, uncached)
    panel["rows"]["AAPL"] = ([("0002059583", "exits", "1"), ("0001067983", "adds", "2")], True)
    with api.application.app_context():
        snapshot_for = api.application.extensions["confluence_snapshot"]
        assert issuer_activity(panel, snapshot_for, path, uncached)["held"] == 1
    for change in ({"input_sha256": "a" * 64}, {"report_date": "2020-06-30"}):
        metadata = payload["metadata"]["universe_coverage"]
        metadata.update(input_sha256=digest, report_date=quarter)
        metadata.update(change)
        cache.write_text(json.dumps(payload))
        assert api.get("/api/trump?level=issuers").status_code == 503
    metadata.update(input_sha256=digest, report_date=quarter)
    payload["metadata"]["edgar_refresh"]["oldest_source_checked_at"] = (
        datetime.now(timezone.utc) - timedelta(hours=27)).isoformat()
    cache.write_text(json.dumps(payload))
    assert api.get("/api/trump?level=issuers").status_code == 503


@pytest.mark.parametrize("contact", ["you@EXAMPLE.COM", "you@sub.example.net", "you@example.org",
                                     "missing", "no@domain", "bad@.test", "a@b.test\nX: bad"])
def test_form4_only_cli_rejects_placeholder_contacts(tmp_path, monkeypatch, contact):
    from smartmoney.trump_form4 import main

    monkeypatch.setenv("SMARTMONEY_DB", str(tmp_path / "market.db"))
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SEC_UA", "Offline " + contact)
    monkeypatch.setattr(Form4Client, "_get", lambda *args: pytest.fail("unexpected request"))
    with pytest.raises(ValueError, match="configured SEC contact"):
        main()


def test_form4_only_cli_shares_lock_without_opening_market_db(tmp_path, monkeypatch):
    from smartmoney.confluence_checkpoint import ConfluenceCheckpoint
    from smartmoney.trump_form4 import main

    directory = tmp_path / "out"
    directory.mkdir()
    monkeypatch.setenv("SMARTMONEY_DB", str(tmp_path / "market.db"))
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(directory))
    monkeypatch.setenv("SEC_UA", "Offline (test@notexample.com.test)")
    monkeypatch.setenv("SMARTMONEY_EDGAR_RATE_PER_SEC", "4")
    f4, downloads = collector(tmp_path, monkeypatch, datetime.now(timezone.utc))
    monkeypatch.setattr(Form4Client, "_get", lambda self, url: f4._get(url))
    with ConfluenceCheckpoint(tmp_path / "confluence-progress").locked():
        with pytest.raises(RuntimeError, match="already running"):
            main()
        assert not downloads
    main()
    assert len(downloads) == 1 and (directory / FILE).exists()
    assert not (tmp_path / "market.db").exists()
    main()
    assert len(downloads) == 1


def test_zen_owner_job_verifies_the_served_snapshot(tmp_path, monkeypatch):
    from pathlib import Path
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy/refresh-owners.sh").read_text()
    assert "13flow-refresh.service" not in script and "--sync" not in script
    script = script.replace("/opt/13flow", str(root)).replace("/var/lib/13flow", str(tmp_path))
    script = script.replace(".venv/bin/python", sys.executable)
    stubs = """
systemd-run() {
  [[ "$*" == *" --uid=flowingest --gid=flowapp "* ]]
  [[ "$*" == *" -B -m smartmoney.trump_form4" ]]
  return "$JOB_STATUS"
}
runuser() {
  [[ "$1 $2 $3" == "-u flowapp --" ]]
  shift 3
  case "$1" in
    curl) case "${!#}" in
      *'/fr/trump?level=people') cat "$FIXTURE/page" ;;
      *'/api/trump?level=people') cat "$FIXTURE/api" ;;
      *) return 1 ;;
    esac ;;
    *) "$@" ;;
  esac
}
"""
    def run(status=0):
        return subprocess.run(["bash", "-c", stubs + script], capture_output=True, text=True,
                              env={"FIXTURE": str(tmp_path), "JOB_STATUS": str(status), "PATH": "/usr/bin:/bin"})

    seed(tmp_path)
    stamp = datetime.now(timezone.utc)
    f4, _ = collector(tmp_path, monkeypatch, stamp)
    refresh_owners(tmp_path, f4, stamp)
    api = client(tmp_path, monkeypatch)
    page_file, feed = tmp_path / "page", tmp_path / "api"
    page_file.write_bytes(api.get("/fr/trump?level=people").data)
    feed.write_bytes(api.get("/api/trump?level=people").data)
    good = run()
    assert good.returncode == 0 and "34 personnes" in good.stdout, good.stderr
    assert run(7).returncode == 7
    feed.write_text("{}")
    assert run().returncode != 0
    page_file.write_text("unavailable")
    assert run().returncode != 0


def test_candidate_checks_all_three_views_offline(tmp_path, monkeypatch):
    from pathlib import Path
    import runpy
    from tests.confluence_fixtures import dated_cache

    check = Path(__file__).parents[1] / "deploy/verify-quality-candidate.py"
    verify = runpy.run_path(str(check))["verify"]
    monkeypatch.setenv("SMARTMONEY_GIT_SHA", "a" * 40)
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: pytest.fail("unexpected request"))
    db = seed(tmp_path)
    refresh(db, tmp_path)
    for window in (30, 90, 180):
        signal = replace(sample_signals(window)[0], ticker="AAPL")
        payload = dated_cache(db, confluence_payload([signal], window), window)
        (tmp_path / f"confluence-{window}.json").write_text(json.dumps(payload))
    api = client(tmp_path, monkeypatch)
    verify(api, "a" * 40)
    body = dated_cache(db, confluence_payload([replace(sample_signals()[0], ticker="OTHER")], 90))
    (tmp_path / "confluence-90.json").write_text(json.dumps(body))
    with pytest.raises(RuntimeError, match="Cockpit coverage"):
        verify(api, "a" * 40)
