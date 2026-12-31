"""Private preparation and guarded publication for the audited issuer disclosure batch."""

import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import runpy
import socket
import stat
import sys
import tempfile
from datetime import datetime, timezone


MANIFEST = Path("/var/lib/13flow-issuer-bindings/2026-09-30/issuer-bindings.json")
ISSUERS = "issuer-disclosures.json"
MARKET = "market-projection.json"
PERIOD = "2026-09-30"
MARKER = b'id="issuer-documents"'


def need(ok, message):
    if not ok:
        raise RuntimeError(message)


def exclusions(report, expected):
    ids = report["quality_gate"]["excluded_ciks"]
    digest = hashlib.sha256(json.dumps(sorted(ids), separators=(",", ":")).encode()).hexdigest()
    need(len(ids) == len(set(ids)) == 14 and digest == expected, "The 14 expected quality exclusions differ")


def stage(data, work, expected):
    def offline(*args, **kwargs):
        raise RuntimeError("Network disabled during offline issuer validation")

    socket.socket.connect = socket.socket.connect_ex = socket.create_connection = socket.getaddrinfo = offline
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from smartmoney import issuer_disclosures, public_projection
    from smartmoney.api import create_app
    from smartmoney.confluence_cache import database_stamp, snapshot_stamp
    from smartmoney.confluence_checkpoint import atomic_json
    from smartmoney.issuer_bindings import load_manifest
    from smartmoney.issuer_disclosures_build import build

    database = data / "13flow.db"
    stamp = database_stamp(database)
    manifest_stamp = MANIFEST.lstat()
    need(stat.S_ISREG(manifest_stamp.st_mode) and not manifest_stamp.st_uid
         and not manifest_stamp.st_mode & 0o022 and manifest_stamp.st_nlink == 1
         and MANIFEST.resolve() == MANIFEST, "Untrusted audited issuer manifest")
    manifest_identity = snapshot_stamp(MANIFEST)
    manifest = load_manifest(MANIFEST)
    need(manifest["report_date"] == PERIOD and len(manifest["manager_ciks"]) == 1300
         and len(manifest["bindings"]) == 373 and len(set(manifest["bindings"].values())) == 369,
         "The active register differs from the audited issuer batch")

    snapshot = build(MANIFEST, database, data, datetime.now(timezone.utc).date())
    need(set(snapshot["data"]["issuers"]) == set(manifest["bindings"].values()), "Issuer coverage mismatch")
    atomic_json(work / ISSUERS, snapshot)
    public_projection.publish(database, work)

    # Serve both staged read models in the private test client. All other
    # dependencies continue to point to the existing, read-only snapshot.
    read_market, read_issuers = public_projection.read, issuer_disclosures.read

    def market_from_stage(directory, version):
        return read_market(work, version)

    def issuers_from_stage(directory):
        return read_issuers(work)

    public_projection.read = market_from_stage
    issuer_disclosures.read = issuers_from_stage
    try:
        verify_cpu = runpy.run_path(str(Path(__file__).with_name("verify-quality-candidate.py")))["verify_stock_cpu"]
        screen = runpy.run_path(str(Path(__file__).with_name("check_public_output.py")))["contains_private_details"]
        ticker_links = snapshot["data"]["tickers"]
        rows = snapshot["data"]["issuers"]
        sample = next((cik for cik, item in rows.items() if item["annual"]), next(iter(rows)))
        tests = ["/issuers", "/fr/issuers", f"/issuers/{sample}",
                 f"/fr/issuers/{sample}"]
        with create_app(str(database)).test_client() as client:
            quality = client.get("/api/data-quality?view=full")
            need(quality.status_code == 200 and quality.is_json, "Issuer candidate quality endpoint failed")
            exclusions(quality.get_json(), expected)
            verify_cpu(client)
            for path in tests:
                response = client.get(path)
                need(response.status_code == 200 and not screen(response.get_data(as_text=True)),
                     "Issuer candidate check failed: " + path)
            # Verify that a real ticker can display the same issuer section
            # when the existing public 13F quality gate qualifies its holdings.
            sample_ticker = None
            for ticker in ticker_links:
                response = client.get("/stocks/" + ticker)
                if MARKER in response.data:
                    localized = client.get("/fr/stocks/" + ticker)
                    need(localized.status_code == 200 and MARKER in localized.data
                         and not screen(response.get_data(as_text=True))
                         and not screen(localized.get_data(as_text=True)), "Ticker disclosure verification failed")
                    sample_ticker = ticker
                    break
            need(not ticker_links or sample_ticker, "No verified issuer link on an existing ticker profile")
            if sample_ticker:
                tests.append("/stocks/" + sample_ticker)
                tests.append("/fr/stocks/" + sample_ticker)
            need(MARKER in client.get(f"/issuers/{sample}").data, "Missing issuer filing section")
    finally:
        public_projection.read, issuer_disclosures.read = read_market, read_issuers
    need(database_stamp(database) == stamp and snapshot_stamp(MANIFEST) == manifest_identity,
         "Issuer release inputs changed during offline verification")
    receipt = {"issuers": len(rows), "ticker_links": len(ticker_links),
               "10k": sum(bool(item["annual"] and item["annual"]["form"] == "10-K") for item in rows.values()),
               "20f": sum(bool(item["annual"] and item["annual"]["form"] == "20-F") for item in rows.values()),
               "form4": sum(bool(item["form4"]) for item in rows.values()), "checks": tests}
    atomic_json(work / "issuer-release-receipt.json", receipt)
    print("Issuer disclosures verified offline:", json.dumps(receipt), flush=True)


def read_staged(path, uid, gid, limit):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and (info.st_uid, info.st_gid) == (uid, gid)
             and not info.st_mode & 0o022 and 0 < info.st_size <= limit,
             "Unexpected staged issuer release file")
        raw = stream.read(limit + 1)
    need(len(raw) == info.st_size, "Staged issuer release file changed during read")
    return raw


def atomic_file(path, source, uid, gid):
    if os.path.lexists(path):
        old = path.lstat()
        need(stat.S_ISREG(old.st_mode) and old.st_nlink == 1
             and (old.st_uid, old.st_gid) == (uid, gid)
             and not old.st_mode & 0o022, "Unexpected file at issuer release destination")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(source)
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            os.fchown(stream.fileno(), uid, gid)
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


class IssuerRelease:
    def __init__(self, data, work, source, app, run, expected):
        self.data, self.run, self.expected = data, run, expected
        self.uid = pwd.getpwnam("flowingest").pw_uid
        self.gid = grp.getgrnam("flowapp").gr_gid
        self.issuer_path = data / ISSUERS
        self.old = None
        self.published = False
        if os.path.lexists(self.issuer_path):
            info = self.issuer_path.lstat()
            need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 1_000_000
                 and (info.st_uid, info.st_gid) == (self.uid, self.gid)
                 and stat.S_IMODE(info.st_mode) == 0o640, "Unexpected active issuer projection")
            self.old = read_staged(self.issuer_path, self.uid, self.gid, 1_000_000)
        os.chown(work, self.uid, self.gid)
        work.chmod(0o750)
        run("runuser", "-u", "flowingest", "-g", "flowapp", "--", app / ".venv/bin/python",
            "-I", "-B", "-u", source / "deploy/issuer-disclosures-release.py", data, work, expected,
            cwd=source, env={"SMARTMONEY_DB_READONLY": "1", "SMARTMONEY_CONFLUENCE_LIVE": "0",
                             "SMARTMONEY_PRO_API": "0", "SMARTMONEY_CACHE_DIR": str(data)}, timeout=360)
        self.receipt = json.loads(read_staged(work / "issuer-release-receipt.json", self.uid, self.gid, 4096))
        self.issuer_data = read_staged(work / ISSUERS, self.uid, self.gid, 1_000_000)
        self.market_data = read_staged(work / MARKET, self.uid, self.gid, 32_000_000)

    def publish(self):
        atomic_file(self.data / MARKET, self.market_data, self.uid, self.gid)
        self.published = True
        atomic_file(self.issuer_path, self.issuer_data, self.uid, self.gid)

    def restore(self):
        if self.published:
            if self.old is None:
                self.issuer_path.unlink(missing_ok=True)
            else:
                atomic_file(self.issuer_path, self.old, self.uid, self.gid)

    def verify_public(self):
        def read(path):
            return self.run("curl", "-qfsS", "--noproxy", "*", "--proto", "=https", "--compressed",
                            "--resolve", "13flow.eu:443:127.0.0.1", "--max-time", "12",
                            "--max-filesize", "5000000", "https://13flow.eu" + path,
                            user="flowapp", capture=True, timeout=14)
        exclusions(json.loads(read("/api/data-quality?view=full")), self.expected)
        for path in self.receipt["checks"]:
            page = read(path)
            if path not in {"/issuers", "/fr/issuers"}:
                need(MARKER in page, "SEC filing section missing after activation: " + path)
            else:
                need(b"/issuers/" in page, "Issuer directory missing after activation")
        print("FICHES ÉMETTEURS EN LIGNE", json.dumps(self.receipt), flush=True)


if __name__ == "__main__":
    stage(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
