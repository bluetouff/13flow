"""
Superinvestor registry.

CIKs are the stable key — names drift and collide ("XYZ Capital Management"
exists many times over). The CIKs below are seeds; ALWAYS verify on first run
with `EdgarClient.entity_name(cik)` (run.py does this with --verify). If a CIK is
wrong, set it to None and the tracker will fall back to name resolution.

Berkshire (1067983) is confirmed. Treat the rest as 'verify before trusting'.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Fund:
    label: str          # human-friendly, what the UI shows
    manager: str
    cik: str | None     # 10-digit not required here; client zero-pads
    search_name: str    # fallback for resolve_cik if cik is None/wrong


SUPERINVESTORS: list[Fund] = [
    Fund("Berkshire Hathaway", "Warren Buffett", "1067983", "Berkshire Hathaway"),
    Fund("Pershing Square Inc.", "Bill Ackman", "2026053", "Pershing Square Inc."),
    Fund("Bridgewater", "Ray Dalio (firm)", "1350694", "Bridgewater Associates"),
    Fund("Baupost Group", "Seth Klarman", "1061768", "Baupost Group"),
    Fund("Duquesne FO", "Stanley Druckenmiller", "1536411", "Duquesne Family Office"),
    Fund("Himalaya Capital", "Li Lu", "1709323", "Himalaya Capital Management"),
    Fund("Appaloosa", "David Tepper", "1656456", "Appaloosa LP"),
    Fund("Greenlight",     "David Einhorn",   "1489933",         "DME Capital Management"),
    Fund("Lone Pine",      "Stephen Mandel",  "1061165",         "Lone Pine Capital"),
    Fund("Third Point",    "Dan Loeb",        "1040273",         "Third Point LLC"),
    Fund("Akre Capital",   "Chuck Akre",      "1112520",         "Akre Capital Management"),
    # --- value / concentrés (riches en signal) ---
    Fund("Value Act",       "Jeff Ubben/ValueAct", "1418814", "ValueAct Holdings"),
    Fund("Oakmark/Harris",   "Bill Nygren",         "813917", "Harris Associates"),
    # --- growth / tech (gros déposants, utiles au consensus) ---
    Fund("Tiger Global",     "Chase Coleman",       "1167483", "Tiger Global Management"),
    Fund("Coatue",           "Philippe Laffont",    "1135730", "Coatue Management"),
    Fund("Viking Global",    "Andreas Halvorsen",   "1103804", "Viking Global Investors"),
    # --- activistes / macro ---
    Fund("Icahn",            "Carl Icahn",          "0921669", "Icahn Capital"),
    Fund("Trian",            "Nelson Peltz",        "1345471", "Trian Fund Management"),
    Fund("Soros",            "Soros (FO)",          "1029160", "Soros Fund Management"),
    # --- value / deep value ---
    Fund("Fairholme",        "Bruce Berkowitz",     "1056831", "Fairholme Capital"),
    Fund("FPA / Romick",     "Steven Romick",       "1377581", "First Pacific Advisors"),
    Fund("Dodge & Cox",      "Dodge & Cox",         "200217",  "Dodge & Cox"),
    Fund("Davis Advisors",   "Chris Davis",         "1036325", "Davis Selected Advisers"),
    # --- quality / compounders ---
    Fund("Ruane Cunniff",    "Sequoia Fund",        "89043",   "Ruane Cunniff"),
    Fund("Gardner Russo",    "Tom Russo",           "860643",  "Gardner Russo & Quinn"),
    Fund("TCI",              "Chris Hohn",          "1647251", "TCI Fund Management"),
    Fund("Polen Capital",    "Polen Capital",       "1034524", "Polen Capital Management"),
    # --- activistes / event-driven ---
    Fund("Elliott",          "Paul Singer",         "1791786", "Elliott Investment Management"),
    Fund("Starboard Value",  "Jeff Smith",          "1517137", "Starboard Value"),
    Fund("JANA Partners",    "Barry Rosenstein",    "1998597", "JANA Partners Management"),
    Fund("Sachem Head",      "Scott Ferguson",      "1582090", "Sachem Head Capital"),
    Fund("Eminence",         "Ricky Sandler",       "1107310", "Eminence Capital"),
    # --- growth / tech / multistrat ---
    Fund("Whale Rock",       "Alex Sacerdote",      "1387322", "Whale Rock Capital"),
    Fund("Altimeter",        "Brad Gerstner",       "1541617", "Altimeter Capital"),
    Fund("D1 Capital",       "Dan Sundheim",        "1747057", "D1 Capital Partners"),
    Fund("Light Street",     "Glen Kacher",         "1569049", "Light Street Capital"),
    # --- sector specialists and special situations ---
    Fund("Goehring & Rozencwajg", "Leigh Goehring & Adam Rozencwajg", "1863154", "Goehring & Rozencwajg Associates"),
    Fund("Basswood Capital", "Bennett & Matthew Lindenbaum", "1085393", "Basswood Capital Management"),
    Fund("Voss Capital", "Travis Cocke", "1730145", "Voss Capital"),
    Fund("Land & Buildings", "Jonathan Litt", "1536520", "Land & Buildings Investment Management"),
    # --- quant / multistrat / market structure (coverage-critical for Pro) ---
    Fund("Renaissance Tech",  "Jim Simons (firm)",   "1037389", "Renaissance Technologies"),
    Fund("Citadel Advisors",  "Ken Griffin",         "1423053", "Citadel Advisors"),
    Fund("Millennium",        "Izzy Englander",      "1273087", "Millennium Management"),
    Fund("AQR Capital",       "Cliff Asness",        "1167557", "AQR Capital Management"),
    Fund("Two Sigma",         "Two Sigma",           "1179392", "Two Sigma Investments"),
    Fund("D. E. Shaw",        "D. E. Shaw",          "1009207", "D. E. Shaw & Co."),
    Fund("Point72",           "Steve Cohen",         "1603466", "Point72 Asset Management"),
    Fund("Farallon",          "Farallon",            "0909661", "Farallon Capital Management"),
]


# Reporting managers with full-submission checks on ingestion. A 13F-NT
# referencing one of these managers does not constitute another portfolio.
TRUMP_MANAGERS = [
    Fund("Cantor Fitzgerald", "Cantor Fitzgerald, L.P.", "1024896", "Cantor Fitzgerald, L. P."),
    Fund("Cantor Fitzgerald Investment Advisors", "CFIA", "1710477", "Cantor Fitzgerald Investment Advisors"),
    Fund("Smith Group", "Smith Group Asset Management", "1893134", "Smith Group Asset Management"),
    Fund("Affinity Partners", "Affinity Partners GP LP", "2059583", "Affinity Partners GP"),
    Fund("Cerberus", "Cerberus Capital Management", "1525907", "Cerberus Capital Management"),
    Fund("Hudson Bay", "Hudson Bay Capital Management", "1393825", "Hudson Bay Capital Management"),
    Fund("Apollo", "Apollo Management Holdings", "1449434", "Apollo Management Holdings"),
    Fund("Blackstone", "Blackstone Inc.", "1393818", "Blackstone Inc."),
    Fund("MSD Capital", "MSD Capital, L.P.", "1105497", "MSD Capital"),
    Fund("MSD Partners", "MSD Partners, L.P.", "1514334", "MSD Partners"),
    Fund("BDT Capital", "BDT Capital Partners", "1510974", "BDT Capital Partners"),
    Fund("Stephens", "Stephens Inc.", "757657", "Stephens Inc"),
    Fund("DigitalBridge", "DigitalBridge Group", "1679688", "DigitalBridge Group"),
    Fund("SkyBridge", "SkyBridge Capital II", "1639668", "SkyBridge Capital II"),
    Fund("Yorkville", "Yorkville Advisors Global", "1838613", "Yorkville Advisors Global"),
    Fund("Thrive Capital", "Thrive Capital Management", "1765681", "Thrive Capital Management"),
    Fund("a16z Capital", "a16z Capital Management", "1540358", "a16z Capital Management"),
    Fund("a16z Perennial", "a16z Perennial Management", "2009275", "a16z Perennial Management"),
    Fund("Thiel Macro", "Thiel Macro LLC", "1562087", "Thiel Macro"),
    Fund("Founders Fund Growth II", "Founders Fund Growth II Management", "2106825", "Founders Fund Growth II Management"),
    Fund("Paradigm", "Paradigm Operations LP", "1911136", "Paradigm Operations"),
    Fund("Strive", "Strive Asset Management", "1954109", "Strive Asset Management"),
    Fund("Paulson & Co.", "Paulson & Co. Inc.", "1035674", "Paulson & Co."),
    Fund("Public Investment Fund", "Public Investment Fund", "1767640", "Public Investment Fund"),
    Fund("Silver Lake", "Silver Lake Group", "1418226", "Silver Lake Group"),
    Fund("Lunate", "Lunate Capital Ltd", "2056786", "Lunate Capital"),
    Fund("Mubadala", "Mubadala Investment Co PJSC", "1704268", "Mubadala Investment Co"),
    Fund("Brookfield", "Brookfield Corp", "1001085", "Brookfield Corp"),
    Fund("Revolution Growth", "Revolution Growth Management", "1816374", "Revolution Growth Management"),
    Fund("Robinhood Markets", "Robinhood Markets, Inc.", "1783879", "Robinhood Markets"),
    Fund("BNY Mellon", "Bank of New York Mellon Corp", "1390777", "Bank of New York Mellon Corp"),
    Fund("BlackRock", "BlackRock, Inc.", "2012383", "BlackRock, Inc."),
    Fund("JPMorgan Chase", "JPMorgan Chase & Co.", "19617", "JPMorgan Chase & Co"),
    Fund("Goldman Sachs", "Goldman Sachs Group Inc.", "886982", "Goldman Sachs Group"),
    Fund("Invesco", "Invesco Ltd.", "914208", "Invesco Ltd."),
    Fund("Susquehanna", "Susquehanna International Group", "1446194", "Susquehanna International Group"),
    Fund("Schwab Investment Management", "Charles Schwab Investment Management", "884546", "Charles Schwab Investment Management"),
]
TRUMP_CIKS = frozenset(f.cik.zfill(10) for f in TRUMP_MANAGERS)
VERIFIED_MANAGERS = [
    *TRUMP_MANAGERS,
    # General directory only: complete, reconciled EDGAR holdings reports for
    # June and September 2026. Ordered by September share value excluding options.
    Fund("Vanguard Capital Management", "VANGUARD CAPITAL MANAGEMENT LLC", "2100119", "VANGUARD CAPITAL MANAGEMENT LLC"),
    Fund("Geode Capital Management", "GEODE CAPITAL MANAGEMENT, LLC", "1214717", "GEODE CAPITAL MANAGEMENT, LLC"),
    Fund("Capital World Investors", "Capital World Investors", "1422849", "Capital World Investors"),
    Fund("Dimensional Fund Advisors", "DIMENSIONAL FUND ADVISORS LP", "354204", "DIMENSIONAL FUND ADVISORS LP"),
    Fund("Legal & General", "Legal & General Group Plc", "764068", "Legal & General Group Plc"),
    Fund("Fisher Asset Management", "Fisher Asset Management, LLC", "850529", "Fisher Asset Management, LLC"),
    Fund("AllianceBernstein", "ALLIANCEBERNSTEIN L.P.", "1109448", "ALLIANCEBERNSTEIN L.P."),
    Fund("MFS Investment Management", "MASSACHUSETTS FINANCIAL SERVICES CO /MA/", "912938", "MASSACHUSETTS FINANCIAL SERVICES CO /MA/"),
    Fund("CalPERS", "California Public Employees Retirement System", "919079", "California Public Employees Retirement System"),
    Fund("Swiss National Bank", "Swiss National Bank", "1582202", "Swiss National Bank"),
    Fund("CPP Investments", "CANADA PENSION PLAN INVESTMENT BOARD", "1283718", "CANADA PENSION PLAN INVESTMENT BOARD"),
    Fund("Jennison Associates", "JENNISON ASSOCIATES LLC", "53417", "JENNISON ASSOCIATES LLC"),
    Fund("PRIMECAP Management", "PRIMECAP MANAGEMENT CO/CA/", "763212", "PRIMECAP MANAGEMENT CO/CA/"),
    Fund("National Pension Service (Korea)", "National Pension Service", "1608046", "National Pension Service"),
    Fund("Fidelity International (FIL)", "FIL Ltd", "318989", "FIL Ltd"),
    Fund("Schroder Investment Management", "SCHRODER INVESTMENT MANAGEMENT GROUP", "1086619", "SCHRODER INVESTMENT MANAGEMENT GROUP"),
    Fund("Nordea Investment Management", "NORDEA INVESTMENT MANAGEMENT AB", "1218210", "NORDEA INVESTMENT MANAGEMENT AB"),
    Fund("Baillie Gifford", "BAILLIE GIFFORD & CO", "1088875", "BAILLIE GIFFORD & CO"),
    Fund("Marshall Wace", "MARSHALL WACE, LLP", "1318757", "MARSHALL WACE, LLP"),
    Fund("Qube Research & Technologies", "Qube Research & Technologies Ltd", "1729829", "Qube Research & Technologies Ltd"),
    Fund("Voya Investment Management", "VOYA INVESTMENT MANAGEMENT LLC", "1068837", "VOYA INVESTMENT MANAGEMENT LLC"),
    Fund("Mackenzie Financial", "MACKENZIE FINANCIAL CORP", "919859", "MACKENZIE FINANCIAL CORP"),
    Fund("Adage Capital", "ADAGE CAPITAL PARTNERS GP, L.L.C.", "1165408", "ADAGE CAPITAL PARTNERS GP, L.L.C."),
    Fund("La Caisse (CDPQ)", "Caisse de depot et placement du Quebec", "898286", "Caisse de depot et placement du Quebec"),
    Fund("Florida State Board of Administration", "STATE BOARD OF ADMINISTRATION OF FLORIDA RETIREMENT SYSTEM", "938076", "STATE BOARD OF ADMINISTRATION OF FLORIDA RETIREMENT SYSTEM"),
    Fund("Brown Advisory", "BROWN ADVISORY INC", "1345929", "BROWN ADVISORY INC"),
    Fund("HOOPP", "HEALTHCARE OF ONTARIO PENSION PLAN TRUST FUND", "1535845", "HEALTHCARE OF ONTARIO PENSION PLAN TRUST FUND"),
    Fund("BAMCO (Baron Capital)", "BAMCO INC /NY/", "1017918", "BAMCO INC /NY/"),
    Fund("WCM Investment Management", "WCM INVESTMENT MANAGEMENT, LLC", "1061186", "WCM INVESTMENT MANAGEMENT, LLC"),
    Fund("Connor, Clark & Lunn", "Connor, Clark & Lunn Investment Management Ltd.", "1596800", "Connor, Clark & Lunn Investment Management Ltd."),
    Fund("Artisan Partners", "Artisan Partners Limited Partnership", "1466153", "Artisan Partners Limited Partnership"),
    Fund("Korea Investment Corporation", "Korea Investment CORP", "1441689", "Korea Investment CORP"),
    Fund("Squarepoint", "Squarepoint Ops LLC", "1642575", "Squarepoint Ops LLC"),
    Fund("Ninety One", "Ninety One UK Ltd", "1418329", "Ninety One UK Ltd"),
    Fund("Holocene Advisors", "Holocene Advisors, LP", "1700574", "Holocene Advisors, LP"),
    Fund("Alyeska Investment Group", "Alyeska Investment Group, L.P.", "1453072", "Alyeska Investment Group, L.P."),
    Fund("Polar Capital", "Polar Capital Holdings Plc", "1837309", "Polar Capital Holdings Plc"),
    Fund("Hotchkis & Wiley", "HOTCHKIS & WILEY CAPITAL MANAGEMENT LLC", "1164833", "HOTCHKIS & WILEY CAPITAL MANAGEMENT LLC"),
    Fund("Fuller & Thaler", "FULLER & THALER ASSET MANAGEMENT, INC.", "1082327", "FULLER & THALER ASSET MANAGEMENT, INC."),
    Fund("Woodline Partners", "Woodline Partners LP", "1784547", "Woodline Partners LP"),
    Fund("Eagle Capital", "EAGLE CAPITAL MANAGEMENT LLC", "945631", "EAGLE CAPITAL MANAGEMENT LLC"),
    Fund("KLP Kapitalforvaltning", "KLP KAPITALFORVALTNING AS", "1717443", "KLP KAPITALFORVALTNING AS"),
    Fund("William Blair Investment Management", "WILLIAM BLAIR INVESTMENT MANAGEMENT, LLC", "1644956", "WILLIAM BLAIR INVESTMENT MANAGEMENT, LLC"),
    Fund("Westfield Capital Management", "WESTFIELD CAPITAL MANAGEMENT CO LP", "1177719", "WESTFIELD CAPITAL MANAGEMENT CO LP"),
    Fund("Orbis Allan Gray", "Orbis Allan Gray Ltd", "1663865", "Orbis Allan Gray Ltd"),
    Fund("Sands Capital", "SANDS CAPITAL MANAGEMENT, LLC", "1020066", "SANDS CAPITAL MANAGEMENT, LLC"),
    Fund("Alkeon Capital", "ALKEON CAPITAL MANAGEMENT LLC", "1230239", "ALKEON CAPITAL MANAGEMENT LLC"),
    Fund("Tudor Investment", "TUDOR INVESTMENT CORP ET AL", "923093", "TUDOR INVESTMENT CORP ET AL"),
    Fund("Schonfeld Strategic Advisors", "Schonfeld Strategic Advisors LLC", "1665241", "Schonfeld Strategic Advisors LLC"),
    Fund("Soroban Capital", "Soroban Capital Partners LP", "1517857", "Soroban Capital Partners LP"),
]
VERIFIED_CIKS = frozenset(f.cik.zfill(10) for f in VERIFIED_MANAGERS)
SUPERINVESTORS.extend(VERIFIED_MANAGERS)


# These records stay addressable for historical research, but are never
# concatenated with another CIK or collected by the routine --sync-all job.
ARCHIVES = {
    "0001336528": {
        "label": "Pershing Square", "since": "2026-06-30", "reason": "consolidated",
        "successor_cik": "0002026053", "reporting_managers": ["Pershing Square Inc."],
        "accession": "0001172661-26-003777", "form": "13F-NT",
    },
    "0000949509": {
        "label": "Oaktree", "since": "2026-09-30", "reason": "multiple_managers",
        "reporting_managers": ["Brookfield Corp", "Russell Investments Group, Ltd.", "Hartree Partners, LP"],
        "accession": "0001193125-26-464327", "form": "13F-NT",
    },
    "0001649339": {
        "label": "Scion Asset Mgmt", "since": "2025-12-31", "reason": "archived",
        "accession": "0001649339-25-000007", "form": "13F-HR",
    },
}


def by_label(label: str) -> Fund | None:
    if label.casefold() == "pershing square":
        label = "Pershing Square Inc."
    elif label.casefold() == "cantor":
        label = "Cantor Fitzgerald"
    for f in SUPERINVESTORS:
        if f.label.lower() == label.lower():
            return f
    return None


def active_ciks() -> set[str]:
    """CIKs that belong to the current public/product registry."""
    return {f.cik.zfill(10) for f in SUPERINVESTORS if f.cik}
