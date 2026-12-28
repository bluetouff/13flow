"""Read the annual-filing inputs from SEC EDGAR's official ZIP archives."""
from __future__ import annotations

import json
import re
from contextlib import contextmanager, ExitStack
from pathlib import Path
from zipfile import BadZipFile, ZipFile


SUBMISSIONS = re.compile(r"https://data\.sec\.gov/submissions/(CIK[0-9]{10}(?:-submissions-[0-9]{3})?\.json)")
FACTS = re.compile(r"https://data\.sec\.gov/api/xbrl/companyfacts/(CIK[0-9]{10}\.json)")
TICKERS = "https://www.sec.gov/files/company_tickers.json"


class MissingCompanyFacts(LookupError):
    """The issuer is absent from the XBRL archive for this snapshot."""


def _member(archive, name, limit, missing):
    try:
        info = archive.getinfo(name)
    except KeyError:
        raise missing(name) from None
    if info.file_size > limit or info.is_dir():
        raise ValueError("SEC archive member exceeds byte budget or is not a file")
    try:
        with archive.open(info) as stream:
            raw = stream.read(limit + 1)
    except (OSError, EOFError, RuntimeError, BadZipFile) as error:
        raise ValueError("SEC archive member could not be read") from error
    if len(raw) != info.file_size or len(raw) > limit:
        raise ValueError("Unexpected SEC archive member size")
    return json.loads(raw)


@contextmanager
def archive_reader(directory: Path):
    # Read individual members directly. The archive is never extracted to disk.
    with ExitStack() as stack:
        submissions = stack.enter_context(ZipFile(directory / "submissions.zip"))
        facts = stack.enter_context(ZipFile(directory / "companyfacts.zip"))
        for archive in (submissions, facts):
            members = archive.infolist()
            if not members or len({info.filename for info in members}) != len(members):
                raise ValueError("Empty or ambiguous SEC archive")

        def read(url, *, limit):
            if url == TICKERS:
                with (directory / "company_tickers.json").open("rb") as stream:
                    raw = stream.read(limit + 1)
                if len(raw) > limit:
                    raise ValueError("SEC ticker index exceeds byte budget")
                return json.loads(raw)
            if match := SUBMISSIONS.fullmatch(url):
                return _member(submissions, match[1], limit, ValueError)
            if match := FACTS.fullmatch(url):
                return _member(facts, match[1], limit, MissingCompanyFacts)
            raise ValueError("Unexpected SEC archive lookup")

        yield read
