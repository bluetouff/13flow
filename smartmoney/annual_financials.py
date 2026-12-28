"""Small, source-linked snapshots for the automatic stock-page 10-K block."""

import json
import os
import re
import stat
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from .annual_filing_notes import AnnualFiling, Holding

DIRECTORY = "annual-filings"
VERSION = 1
MAX_BYTES = 32_000
SYMBOL = re.compile(r"[A-Z0-9.\-]{1,12}")
CIK = re.compile(r"[0-9]{10}")
ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")
DOCUMENT = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.html?", re.ASCII)

# The tag fixes the label. Contract revenue cannot silently stand for total revenue.
METRIC_GROUPS = (
    {
        "Revenues": ("Revenue", "Chiffre d’affaires"),
        "RevenueFromContractWithCustomerExcludingAssessedTax": (
            "Revenue from customer contracts", "Produits des contrats avec les clients"),
        "SalesRevenueNet": ("Net sales", "Ventes nettes"),
    },
    {"NetCashProvidedByUsedInOperatingActivities": ("Operating cash flow", "Flux de trésorerie d’exploitation")},
    {
        "PaymentsToAcquirePropertyPlantAndEquipment": (
            "Purchases of property, plant and equipment", "Achats d’immobilisations corporelles"),
        "PaymentsToAcquireProductiveAssets": ("Purchases of productive assets", "Achats d’actifs productifs"),
    },
    {"PaymentsForRepurchaseOfCommonStock": ("Common stock repurchases", "Rachats d’actions ordinaires")},
)


def calendar_day(value):
    day = date.fromisoformat(value)
    if value != day.isoformat():
        raise ValueError("Invalid calendar date")
    return day


def snapshot_path(directory, ticker):
    if not SYMBOL.fullmatch(ticker) or not any(c.isalnum() for c in ticker):
        raise ValueError("Invalid annual filing symbol")
    return Path(directory) / DIRECTORY / f"{ticker}.json"


def read_snapshot(directory, ticker):
    try:
        path = snapshot_path(directory, ticker)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return None
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return None
        value = json.loads(raw)
        if value["version"] != VERSION or value["ticker"] != ticker:
            return None
        calendar_day(value["checked"])
        return value
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None


def filing_url(cik, filing):
    accession, document = filing["accession"], filing["document"]
    if not CIK.fullmatch(cik) or int(cik) == 0 or not ACCESSION.fullmatch(accession) or not DOCUMENT.fullmatch(document):
        raise ValueError("Invalid annual filing reference")
    return f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession.replace('-', '')}/{document}"


def _millions(value):
    if type(value) is not int or abs(value) >= 10**16:
        raise ValueError("Invalid USD amount")
    return format(Decimal(value).scaleb(-6).normalize(), "f")


def _manager_rows(value, cutoff):
    dates, managers = value["quarter_ends"], value["managers"]
    if not managers and not dates:
        return (), ()
    previous, current = (calendar_day(value) for value in dates)
    if not 89 <= (current - previous).days <= 93 or not 0 < (cutoff - current).days <= 135:
        raise ValueError("Invalid 13F quarter scope")
    if len(managers) > 3:
        raise ValueError("Too many 13F comparisons")
    rows = []
    for manager, cik, *holdings in managers:
        if not isinstance(manager, str) or not 0 < len(manager) <= 180 or not CIK.fullmatch(cik) or int(cik) == 0:
            raise ValueError("Invalid 13F manager")
        pair = []
        for quarter, holding in zip((previous, current), holdings, strict=True):
            shares, filed, accession, amended = holding
            if (not quarter <= calendar_day(filed) < cutoff or not ACCESSION.fullmatch(accession)
                    or type(shares) is not int or not 0 < shares < 2**53 or type(amended) is not bool):
                raise ValueError("Invalid 13F disclosure")
            pair.append(Holding(shares, filed, accession, amended))
        rows.append((manager, cik, *pair))
    return dates, rows


def _headline(values):
    cash = values.get("NetCashProvidedByUsedInOperatingActivities")
    revenue = values.get("Revenues") or values.get("SalesRevenueNet")
    capex = values.get("PaymentsToAcquirePropertyPlantAndEquipment")
    if cash and cash[0] < 0 < cash[1]:
        return {"en": "Operating cash flow turned positive",
                "fr": "Le flux de trésorerie d’exploitation redevient positif"}
    if cash and cash[1] < 0 <= cash[0]:
        return {"en": "Operating cash flow turned negative",
                "fr": "Le flux de trésorerie d’exploitation devient négatif"}
    if cash and revenue and revenue[1] > revenue[0] and cash[1] < cash[0]:
        return {"en": "Revenue rose and operating cash flow fell",
                "fr": "Les ventes progressent et le flux d’exploitation recule"}
    if cash and capex and 0 <= capex[0] <= cash[0] and 0 <= cash[1] < capex[1]:
        return {"en": "Property and equipment purchases exceeded operating cash flow",
                "fr": "Les achats d’immobilisations dépassent le flux d’exploitation"}
    return None


def as_note(value, today):
    """Validate the read model and construct the shared bilingual template input."""
    try:
        if not value or value["status"] != "available" or not 0 <= (today - calendar_day(value["checked"])).days <= 35:
            return None
        previous, current = value["filings"]
        previous_end, current_end = (calendar_day(item["end"]) for item in (previous, current))
        previous_filed, current_filed = (calendar_day(item["filed"]) for item in (previous, current))
        # A late prior 10-K can be filed after the next fiscal year ends.
        # Both reports must still be public in order at the comparison date.
        if (not previous_end <= previous_filed < current_filed
                or not current_end <= current_filed <= today
                or not 350 <= (current_end - previous_end).days <= 380
                or (today - current_end).days > 550 or previous["accession"] == current["accession"]):
            return None
        filings = tuple(AnnualFiling(None, item["filed"], filing_url(value["cik"], item)) for item in (previous, current))
        metrics = []
        for group in METRIC_GROUPS:
            present = group.keys() & value["values"].keys()
            if len(present) > 1:
                return None
            if present:
                tag = present.pop()
                before, after = value["values"][tag]
                metrics.append((*group[tag], "USD m", _millions(before), _millions(after)))
        if not metrics or len(metrics) != len(value["values"]):
            return None
        dates, rows = _manager_rows(value, current_filed)
        return {
            "automatic": True,
            "title": _headline(value["values"]),
            "filings": filings,
            "period_ends": (previous["end"], current["end"]),
            "metrics": metrics,
            "quarter_ends": dates,
            "managers": rows,
        }
    except (TypeError, ValueError, AttributeError, KeyError):
        return None


def load_note(directory, ticker):
    return as_note(read_snapshot(directory, ticker), datetime.now(timezone.utc).date())
