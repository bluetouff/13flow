"""Read and verify period-specific, audited 13F security-to-issuer bindings."""

from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3


_CIK = re.compile(r"[0-9]{10}", re.ASCII)
_CUSIP = re.compile(r"[A-Z0-9*@#]{8}[0-9]", re.ASCII)
_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ*@#"
_MAX_BYTES = 192_000


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate manifest field: {key}")
        result[key] = value
    return result


def _cik(value):
    return isinstance(value, str) and _CIK.fullmatch(value) and value != "0000000000"


def _cusip(value):
    if not isinstance(value, str) or not _CUSIP.fullmatch(value):
        return False
    digits = (_ALPHABET.index(char) * (1 + offset % 2) for offset, char in enumerate(value[:8]))
    return str((-sum(digit // 10 + digit % 10 for digit in digits)) % 10) == value[-1]


def _digest(bindings):
    body = json.dumps(bindings, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(body).hexdigest()


def read_manifest(raw):
    if len(raw) > _MAX_BYTES:
        raise ValueError("Issuer binding manifest exceeds its size limit")
    doc = json.loads(raw, object_pairs_hook=_unique_fields)
    if not isinstance(doc, dict) or set(doc) != {
        "version", "report_date", "audited_at", "manager_ciks", "bindings", "bindings_sha256"
    } or type(doc["version"]) is not int or doc["version"] != 1:
        raise ValueError("Invalid issuer binding manifest")
    day = date.fromisoformat(doc["report_date"])
    audited = datetime.fromisoformat(doc["audited_at"])
    if (day.isoformat() != doc["report_date"]
            or (day.month, day.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
            or audited.tzinfo is None or audited.astimezone(timezone.utc).date() < day):
        raise ValueError("Invalid binding dates")
    managers, bindings = doc["manager_ciks"], doc["bindings"]
    if (not isinstance(managers, list) or not 1 <= len(managers) <= 5000
            or not all(_cik(cik) for cik in managers) or managers != sorted(set(managers))):
        raise ValueError("Invalid auditing manager set")
    if (not isinstance(bindings, dict) or not 1 <= len(bindings) <= 4000
            or not all(_cusip(cusip) and _cik(cik) for cusip, cik in bindings.items())
            or doc["bindings_sha256"] != _digest(bindings)):
        raise ValueError("Invalid issuer bindings or digest")
    return doc


def load_manifest(path):
    with Path(path).open("rb") as stream:
        return read_manifest(stream.read(_MAX_BYTES + 1))


def verify_database(path, manifest):
    managers = set(manifest["manager_ciks"])
    bindings = set(manifest["bindings"])
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        filers = {row[0] for row in db.execute(
            "SELECT DISTINCT cik FROM latest_filings WHERE report_date=?", (manifest["report_date"],))}
        if managers - filers:
            raise ValueError(f"{len(managers - filers)} audited managers lack a filing in the selected quarter")

        seen = set()
        # A small CUSIP-first lookup keeps the market snapshot read bounded.
        for cusip, manager in db.execute(
            f"""SELECT DISTINCT h.cusip, f.cik
                FROM holdings h JOIN latest_filings f USING(accession)
                WHERE h.cusip IN ({','.join('?' for _ in bindings)})
                  AND f.report_date=? AND h.sh_prn_type='SH' AND coalesce(h.put_call,'')=''""",
            (*sorted(bindings), manifest["report_date"]),
        ):
            if manager in managers:
                seen.add(cusip)
        if bindings - seen:
            raise ValueError(f"{len(bindings - seen)} CUSIPs lack a matching 13F position in the audited lots")
    return {
        "report_date": manifest["report_date"],
        "audited_at": manifest["audited_at"],
        "managers_verified": len(managers),
        "cusips_verified": len(seen),
        "issuer_ciks": len(set(manifest["bindings"].values())),
        "bindings_sha256": manifest["bindings_sha256"],
    }
