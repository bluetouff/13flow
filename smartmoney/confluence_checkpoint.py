"""Private issuer checkpoints and verified SEC lists for registry additions.

Only SEC listing metadata is stored here. XML is revalidated from the separate
document cache before reuse; scores are always rebuilt from the current 13F scope.
"""
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


LIST_FRESHNESS_SECONDS = 20 * 3600


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


class ConfluencePending(Exception):
    """The work budget expired normally; nothing has been published."""


def utc_now():
    return datetime.now(timezone.utc)


def atomic_json(path, value):
    if path.is_symlink():
        raise ValueError("Confluence checkpoint must not be a symlink")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".checkpoint-", delete=False) as output:
            temporary = output.name
            json.dump(value, output, allow_nan=False)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            os.unlink(temporary)


class ConfluenceCheckpoint:
    def __init__(self, directory, budget_seconds=3000, *, filing_cache_dir=None, reuse_lists=False):
        self.directory = Path(directory)
        if self.directory.is_symlink():
            raise ValueError("Confluence checkpoint directory must not be a symlink")
        self.directory.mkdir(parents=True, mode=0o750, exist_ok=True)
        self.listings = None
        self.reuse_lists = reuse_lists
        if filing_cache_dir is not None:
            self.listings = Path(filing_cache_dir) / "listings"
            if self.listings.parent.is_symlink() or self.listings.is_symlink():
                raise ValueError("Form 4 listing directory must not be a symlink")
            self.listings.mkdir(parents=True, mode=0o750, exist_ok=True)
        if not 1 <= budget_seconds <= 6000:
            raise ValueError("Confluence work budget must be between 1 and 6000 seconds")
        self.deadline = time.monotonic() + budget_seconds
        self.state = None

    @contextmanager
    def locked(self, *, skip_busy=False):
        # The 13F ingestion shell takes the same lock. Splitting the jobs must
        # not multiply their combined SEC request rate or race a DB rewrite.
        fd = os.open(self.directory.parent / "edgar-ingest.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if skip_busy:
                    yield False
                    return
                raise RuntimeError("SEC ingestion is already running") from None
            yield True

    def check_budget(self):
        if time.monotonic() >= self.deadline:
            raise ConfluencePending("Work slice complete; issuer checkpoints retained, public caches unchanged.")

    @staticmethod
    def _read(path):
        if path.is_symlink():
            raise ValueError("Confluence checkpoint must not be a symlink")
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as source:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("Invalid Confluence checkpoint")
                raw = source.read(65537)
            if len(raw) <= 65536:
                value = json.loads(raw)
                return value if isinstance(value, dict) else {}
        except (FileNotFoundError, ValueError, RecursionError):
            pass
        return {}

    def prepare(self, context):
        digest = _digest(context)
        state = self._read(self.directory / "batch.json")
        if (state.get("context") != digest or state.get("complete") is not False
                or not re.fullmatch(r"[0-9a-f]{32}", str(state.get("id", "")))):
            state = {"context": digest, "id": uuid.uuid4().hex, "complete": False}
            atomic_json(self.directory / "batch.json", state)
        self.state = state

    def load(self, cik, client, window_days, as_of):
        name = self._name(cik)
        record = self._read(self.directory / name)
        max_age = 24 * 3600
        if record.get("batch") != self.state["id"]:
            if not self.reuse_lists or self.listings is None:
                return None
            # Only registry staging may cross batch boundaries. The issuer list
            # is independent of 13F inputs. A score or a ticker mapping is not.
            record = self._read(self.listings / name)
            max_age = LIST_FRESHNESS_SECONDS
        excluded_count = len(client.non_issuer_filings)
        cached_count = client.filings_cached
        try:
            checksum = record.pop("sha256")
            if record["cik"] != cik or record["version"] != 1 or checksum != _digest(record):
                return None
            checked = datetime.fromisoformat(record["checked_at"])
            # Leave two hours of margin for final calculation/publication.
            if checked.tzinfo is None or not 0 <= (utc_now() - checked).total_seconds() < max_age:
                return None
            since = as_of - timedelta(days=window_days)
            if date.fromisoformat(record["since"]) > since:
                return None
            metas = record["filings"]
            if not isinstance(metas, list) or len(metas) > 60:
                return None
            seen = set()
            for meta in metas:
                accession = meta["accession"]
                if (not re.fullmatch(r"[0-9]{10}-[0-9]{2}-[0-9]{6}", accession)
                        or accession in seen):
                    return None
                seen.add(accession)
                date.fromisoformat(meta["filing_date"])
            selected = [meta for meta in metas if date.fromisoformat(meta["filing_date"]) >= since]
            forms = client._parse_filings(cik, selected, strict=True, cached_only=True)
            return forms, checked.astimezone(timezone.utc).isoformat()
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
            del client.non_issuer_filings[excluded_count:]
            client.filings_cached = cached_count
            return None

    def save(self, cik, listing):
        # Called only after EVERY filing in this list has passed strict validation.
        name = self._name(cik)
        record = {**listing, "version": 1, "cik": cik, "batch": self.state["id"]}
        record["sha256"] = _digest(record)
        atomic_json(self.directory / name, record)
        if self.listings is not None:
            atomic_json(self.listings / name, record)

    @staticmethod
    def _name(cik):
        if not re.fullmatch(r"[0-9]{10}", cik) or int(cik) == 0:
            raise ValueError("Invalid checkpoint issuer")
        return f"issuer-{cik}.json"

    def complete(self):
        if self.state is not None:
            atomic_json(self.directory / "batch.json", {**self.state, "complete": True})
