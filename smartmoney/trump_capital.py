"""Dated private-market disclosures. Independent of 13F selection, scores and Watch."""
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from . import trump_capital_links as links
from . import trump_evidence as evidence
from .confluence_cache import read_cache, snapshot_stamp

REVIEWED = "2026-12-29"
START = "2017-01-20"
FILE = "trump-capital-awards-v1.json"
MAX_BYTES = 256_000
PORTFOLIO = (
    "Anduril", "Apex", "Axiom Space", "Ayar Labs", "Base Power", "Blink Health", "Blue Origin",
    "The Boring Company", "Cerebras", "CHAOS Industries", "ClickHouse", "Crusoe", "Databricks",
    "deel", "Eliyan", "Firehawk", "Groq", "Hadrian", "K2 Space", "Neuralink", "Nous Research",
    "Perplexity", "Plaid", "Polymarket", "Project Prometheus", "PsiQuantum", "Ramp", "Reflection AI",
    "Replit", "Saildrone", "Sambanova", "Skild AI", "SpaceX", "Starlab", "Vulcan Elements",
    "VulcanForms", "World Labs", "xAI",
)
EXITED = {"Cerebras", "Groq", "SpaceX", "World Labs", "xAI"}
ANNOUNCEMENTS = {
    "Axiom Space": {"date": "2026-02-12", "source": "https://www.axiomspace.com/release/axiom-space-secures-350m-financing-to-accelerate-space-station-spacesuit-development"},
    "Hadrian": {"date": "2025-07-17", "source": "https://www.hadrian.co/blog/series-c",
                "participation_source": "https://www.propublica.org/article/donald-trump-jr-hadrian-pentagon-loan",
                "follow_on_date": "2026-08-06",
                "follow_on_source": "https://www.prnewswire.com/news-releases/hadrian-raises-1-37b-series-d-to-build-highly-automated-factories-to-accelerate-americas-industrial-renewal-302844408.html"},
    "Ayar Labs": {"date": "2026-03-03", "source": "https://ayarlabs.com/news/ayar-labs-closes-500m-series-e-accelerates-volume-production-of-co-packaged-optics/"},
    "Polymarket": {"date": "2025-08-26", "source": "https://www.prnewswire.com/news-releases/polymarket-receives-strategic-investment-from-1789-capital-and-welcomes-donald-trump-jr-to-advisory-board-302538997.html"},
}
_SEC = "https://www.sec.gov/Archives/edgar/data/"
LISTINGS = [
    {"name": "Cerebras", "ticker": "CBRS", "first_trade": "2026-05-14",
     "source": _SEC + "2021728/000162828026056357/cbrs-20260630.htm"},
    {"name": "SpaceX", "ticker": "SPCX", "first_trade": "2026-06-12",
     "source": "https://www.nasdaq.com/articles/spacex-commences-trading-nasdaq-after-record-75-billion-ipo"},
]
DISCLOSURES = [
    {"owner": "Andrew D. Feldman", "issuer": "Cerebras", "ticker": "CBRS", "scope": "issuer_executive",
     "date": "2026-08-21", "filed": "2026-08-25", "code": "S", "shares": 237559, "plan_adopted": "2026-05-20",
     "source": _SEC + "2021728/000162828026058961/xslF345X05/wk-form4_1787696023.xml"},
    {"owner": "Donald Trump Jr.", "issuer": "PSQ Holdings", "ticker": "PSQH", "scope": "outside_portfolio",
     "date": "2026-07-09", "filed": "2026-07-10", "code": "A", "unvested_rsus": 125000,
     "source": _SEC + "1847064/000201618126000003/xslF345X06/form4-07102026_080701.xml"},
]

RECIPIENTS = {"Axiom Space": ("WAXDQTVKGQE8", "AXIOM SPACE INC"),
              "Hadrian": ("G2G9S5DZJGP7", "HADRIAN AUTOMATION, INC.")}

# Direct recipients only. USAspending search/spending_by_award, types A-D, date_signed.
# Each value reconciled with date_signed and total_obligation on the linked award.
_REVIEW = [
    ("2018-08-20", "80JSC018C0031_8000_-NONE-_-NONE-", "0.00"),
    ("2019-02-12", "80JSC019C0002_8000_-NONE-_-NONE-", "1200000.00"),
    ("2021-04-28", "80JSC021F0183_8000_80JSC021G0001_8000", "4135728.35"),
    ("2022-08-02", "80JSC022F0056_8000_80JSC021G0001_8000", "897233.00"),
    ("2022-09-08", "80JSC022FA103_8000_80JSC022DA022_8000", "382539931.60"),
    ("2023-03-14", "80JSC023F0008_8000_80JSC021G0001_8000", "1047742.00"),
    ("2023-06-23", "80JSC023FA154_8000_80JSC022DA022_8000", "131014257.00"),
    ("2023-07-28", "80JSC023F0090_8000_80JSC021G0001_8000", "546941.00"),
    ("2024-09-27", "80JSC024FA196_8000_80JSC022DA022_8000", "40309193.00"),
    ("2026-01-16", "HQ085926FG423_9700_HQ085926DG194_9700", "500.00"),
    ("2026-01-30", "80JSC026F0015_8000_80JSC026G0003_8000", "0.00"),
    ("2026-07-28", "80JSC026FA082_8000_80JSC022DA022_8000", "0.00"),
    ("2026-08-11", "80JSC026F0048_8000_80JSC026G0003_8000", "1651826.25"),
    ("2026-10-23", "80JSC027FA005_8000_80JSC022DA022_8000", "48348006.98"),
]


def _award(name, signed, key, amount, agency):
    uei, recipient = RECIPIENTS[name]
    return {"date": signed, "id": "CONT_AWD_" + key, "number": key.split("_")[0],
            "amount_usd": amount, "agency": agency, "recipient": recipient, "uei": uei}


REVIEW = {"through": REVIEWED, "awards": {
    "Axiom Space": [_award("Axiom Space", signed, key, amount, "NASA" if key.startswith("80JSC") else "Department of Defense")
                    for signed, key, amount in _REVIEW],
    "Hadrian": [_award("Hadrian", "2026-03-17", "W911RQ26CA011_9700_-NONE-_-NONE-", "79436000.00", "Department of Defense")],
}}


def _term(day):
    if day < "2021-01-20":
        return "first"
    if day >= "2025-01-20":
        return "second"
    return "between"


def _totals(rows, key, groups):
    result = {}
    for group in groups:
        amounts = [Decimal(r["amount_usd"]) for r in rows if r[key] == group]
        result[group] = {"count": len(amounts), "net_usd": format(sum(amounts), ".2f")}
    return result


def summarize(body, today):
    if (not isinstance(body, dict) or set(body) != {"through", "awards"}
            or not REVIEWED <= evidence.day(body["through"]) <= today
            or not isinstance(body["awards"], dict) or set(body["awards"]) != set(RECIPIENTS)):
        raise ValueError("Invalid capital snapshot")
    seen = set()
    result = []
    for name, (uei, recipient) in RECIPIENTS.items():
        events = body["awards"][name]
        if not isinstance(events, list) or not 1 <= len(events) <= 100:
            raise ValueError("Incomplete capital awards")
        anchor = ANNOUNCEMENTS[name]["date"]
        rows = []
        for event in events:
            if not isinstance(event, dict):
                raise ValueError("Invalid award row")
            key = evidence._validate_contract(event, [uei])
            signed = evidence.day(event["date"])
            if (not START <= signed <= body["through"] or key in seen or event["uei"] != uei
                    or event["recipient"] != recipient or key.split("_")[2] != event["number"]):
                raise ValueError("Invalid direct award")
            evidence.text(event["agency"])
            seen.add(key)
            rows.append({**event, "term": _term(signed), "source": f"https://www.usaspending.gov/award/{key}/",
                         "timing": "before" if signed < anchor else "after" if signed > anchor else "same_day"})
        if not {r["id"] for r in REVIEW["awards"][name]} <= {r["id"] for r in rows}:
            raise ValueError("Missing reviewed prime award")
        result.append({"name": name, "uei": uei, "recipient": recipient,
                       "by_announcement": _totals(rows, "timing", ("before", "same_day", "after")),
                       "by_term": _totals(rows, "term", ("first", "between", "second")),
                       "awards": sorted(rows, key=lambda row: (row["date"], row["id"]))})
    return {"through": body["through"], "since": START, "count": len(seen), "companies": result,
            "basis": "net_obligations_by_prime_award_signature_date", "scope": "reviewed_direct_ueis"}


def read_snapshot(directory):
    path = Path(directory) / FILE
    try:
        stamp = snapshot_stamp(path)
    except FileNotFoundError:
        return REVIEW
    if stamp[2] > MAX_BYTES:
        raise ValueError("Oversized capital snapshot")
    doc = read_cache(path, stamp=stamp)
    if not isinstance(doc, dict) or doc != evidence.seal(doc["data"]):
        raise ValueError("Invalid capital receipt")
    return doc["data"]


def view(directory):
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        contracts = summarize(read_snapshot(directory), today)
    except (OSError, KeyError, TypeError, ValueError, RecursionError, ArithmeticError, IndexError):
        contracts = None
    return {"schema": "13flow/trump-capital/v1", "reviewed": REVIEWED, "coverage": "partial",
            "fund": "1789 Capital", "partner": "Donald Trump Jr.", "partner_since": "2024-11",
            "partner_source": "https://1789capital.io/team/don-trump-jr/",
            "fund_i": {"formed": 2022, "first_sale": "2023-01-31",
                       "source": _SEC + "1965234/000196523423000001/xslFormDX01/primary_doc.xml"},
            "portfolio_source": "https://1789capital.io/portfolio/",
            "portfolio": [{"name": n, "exit_reported": n in EXITED} for n in PORTFOLIO],
            "announcements": ANNOUNCEMENTS, "contracts": contracts, "listings": LISTINGS,
            "form4": DISCLOSURES, "first_term": links.FIRST, "consultation": links.CONSULTATION,
            "second_term": links.SECOND}
