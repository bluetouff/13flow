"""Dated 13F share classes. A current ticker is not a historical identifier."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass

from .db import Store
from .resolver import normalize_name


@dataclass(frozen=True)
class Share:
    cusip: str
    cik: str
    issuer: str
    names: tuple[str, ...]  # normalized 13F labels, including abbreviations
    filing: str  # Schedule 13G issuerInfo (not the reporting owner's CIK)


# Restrict these resolutions to the reviewed pair of 13F quarter ends.
REVIEWED = {
    ("2026-09-30", "2026-06-30"): {
        "AVB": Share("053484101", "0000915912", "AvalonBay Communities Inc",
                     ("AVALONBAY COMMUNITIES", "AVALONBAY CMNTYS", "AVALONBAY COMMUN",
                      "AVALONBAY COMMUNITIES US REIT"), "2100119/000210011926000219/primary_doc.xml"),
        "EA": Share("285512109", "0000712515", "Electronic Arts Inc",
                    ("ELECTRONIC ARTS", "ELECTRONIC ARTS US"), "712515/000090266426002533/primary_doc.xml"),
        "SATS": Share("278768106", "0001415404", "EchoStar Corporation",
                      ("ECHOSTAR",), "1415404/000009375126000650/primary_doc.xml"),
    }
}


def issuer_names(db_path, tickers, periods, *, latest_only=False):
    """Use the raw SEC names alongside the resolved symbol to disambiguate shares."""
    result = defaultdict(set)
    securities = defaultdict(set)
    if not tickers:
        return result, securities
    params = ",".join("?" for _ in tickers)
    # A superseded name must not authorize reuse of a different company.
    tables = ("share_portfolio_holdings h JOIN latest_filings f USING(accession)" if latest_only
              else "holdings h JOIN filings f USING(accession)")
    with Store(str(db_path), read_only=True) as db:
        for ticker, name, cusip, period in db.conn.execute(f"""
            SELECT DISTINCT h.ticker, h.issuer, h.cusip, f.report_date FROM {tables}
            WHERE h.ticker IN ({params}) AND h.put_call='' AND f.report_date IN (?, ?)
        """, (*tickers, *periods)):
            securities[ticker].add((period, cusip))
            if name:
                result[ticker].add(issuer_key(name))
    return result, securities


def issuer_key(name):
    # EDGAR appends some state qualifiers and splits legal suffixes with punctuation.
    value = re.sub(r"\s*/[A-Z]{2,5}/?\s*$", "", name.upper())
    value = re.sub(r"\bS\s*\.\s*A\.?$", "SA", value)
    value = re.sub(r"\bCOS\b", "COMPANIES", value)
    return normalize_name(value.replace("&", " "))


def confirmed(issuers, rows, periods, market_path, *, retain_empty=False):
    """Match saved issuers to independently verified SEC and current 13F identities."""
    reviewed = REVIEWED.get(tuple(periods), {})
    scope = {t: item for _, t, _, item in rows if t in issuers and item.get("sector") != "funds"}
    names, securities = issuer_names(market_path, list(scope), periods, latest_only=True)
    result = {}
    for ticker, item in scope.items():
        saved = issuers[ticker]
        number = item.get("issuer_cik")
        share = reviewed.get(ticker)
        cusips = {cusip for _, cusip in securities[ticker]}
        if not names[ticker] or len(cusips) != 1 or not all(cusips):
            continue
        if share:
            # Never transfer a reviewed exception to a different share class.
            if (saved["cik"] != share.cik or number not in (None, share.cik)
                    or not names[ticker].issubset(share.names)
                    or not securities[ticker].issubset({(d, share.cusip) for d in periods})):
                continue
        else:
            name = issuer_key(saved["name"])
            if not name or name not in names[ticker]:
                continue
            if number != saved["cik"]:
                # An unclassified, activity-free record can be kept privately.
                # It is never displayed or targeted. The evidence collector
                # independently checks its CIK against the SEC before updates.
                if not (retain_empty and item.get("sector") == "unknown" and number is None
                        and saved["contracts"] is None and saved["purchases"]
                        and not saved["purchases"]["events"]):
                    continue
        result[ticker] = saved
    return result
