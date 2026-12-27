"""Reviewed historical 10-K and public 13F evidence for three stock pages."""

from typing import NamedTuple


class AnnualFiling(NamedTuple):
    year: int
    filed: str
    url: str


class Holding(NamedTuple):
    shares: int
    filed: str
    accession: str
    amended: bool = False


ANNUAL_FILING_NOTES = {
    "AVGO": {
        "issuer": "Broadcom",
        "filings": (
            AnnualFiling(2025, "2025-12-18", "https://www.sec.gov/Archives/edgar/data/1730168/000173016825000121/avgo-20251102.htm"),
            AnnualFiling(2026, "2026-12-16", "https://www.sec.gov/Archives/edgar/data/1730168/000173016826000094/avgo-20261101.htm"),
        ),
        "title": {
            "en": "More of Broadcom’s growth runs through one distributor",
            "fr": "La croissance passe de plus en plus par un seul distributeur",
        },
        "summary": {
            "en": "As revenue grew, direct sales to a single semiconductor distributor took up a larger share of it. The filing measures sales to the distributor, which is an intermediary between Broadcom and end customers.",
            "fr": "Le chiffre d’affaires a augmenté, et les ventes directes à un seul distributeur de semi-conducteurs en représentent une part croissante. Le rapport mesure les ventes à cet intermédiaire entre Broadcom et les clients finaux.",
        },
        "metrics": (
            ("Revenue", "Chiffre d’affaires", "USD bn", "63.887", "106.531"),
            ("Direct sales to one distributor as a share of revenue", "Part du chiffre d’affaires réalisée auprès d’un seul distributeur", "%", "32", "49"),
        ),
        "quarter_ends": ("2026-06-30", "2026-09-30"),
        "managers": (
            ("Coatue", "1135730", Holding(5846831, "2026-08-14", "0000919574-26-005478"),
             Holding(6666450, "2026-11-16", "0000919574-26-007862")),
            ("Appaloosa", "1656456", Holding(150000, "2026-08-14", "0001656456-26-000003"),
             Holding(0, "2026-11-16", "0001656456-26-000004")),
        ),
    },
    "ORCL": {
        "issuer": "Oracle",
        "filings": (
            AnnualFiling(2025, "2025-06-18", "https://www.sec.gov/Archives/edgar/data/1341439/000095017025087926/orcl-20250531.htm"),
            AnnualFiling(2026, "2026-06-22", "https://www.sec.gov/Archives/edgar/data/1341439/000119312526277521/orcl-20260531.htm"),
        ),
        "title": {
            "en": "Cloud contracts grew as investment outpaced operating cash flow",
            "fr": "Les contrats cloud s’accumulent, les dépenses arrivent d’abord",
        },
        "summary": {
            "en": "Several large cloud contracts drove most of the increase in remaining performance obligations, or contracted revenue still to be recognized. Capital expenditure rose above the cash Oracle generated from operations.",
            "fr": "Plusieurs gros contrats cloud expliquent l’essentiel de la hausse du chiffre d’affaires contracté qui reste à comptabiliser. Les investissements ont dépassé la trésorerie générée par l’exploitation.",
        },
        "metrics": (
            ("Contracted revenue still to be recognized", "Chiffre d’affaires contracté restant à comptabiliser", "USD bn", "137.8", "638"),
            ("Capital expenditure", "Dépenses d’investissement", "USD bn", "21.215", "55.663"),
            ("Operating cash flow", "Flux de trésorerie d’exploitation", "USD bn", "20.821", "31.977"),
        ),
        "quarter_ends": ("2025-12-31", "2026-03-31"),
        "managers": (
            ("Coatue", "1135730", Holding(4440008, "2026-05-15", "0000919574-26-003414", amended=True),
             Holding(0, "2026-05-15", "0000919574-26-003501")),
            ("Harris Associates", "813917", Holding(760995, "2026-02-17", "0000813917-26-000022"),
             Holding(740525, "2026-05-15", "0000813917-26-000038")),
        ),
    },
    "OXY": {
        "issuer": "Occidental Petroleum",
        "filings": (
            AnnualFiling(2024, "2025-02-18", "https://www.sec.gov/Archives/edgar/data/797468/000079746825000029/oxy-20241231.htm"),
            AnnualFiling(2025, "2026-02-18", "https://www.sec.gov/Archives/edgar/data/797468/000162828026009059/oxy-20251231.htm"),
        ),
        "title": {
            "en": "A shareholder bought OxyChem, changing the basis for comparing sales",
            "fr": "Un actionnaire achète OxyChem, le périmètre des ventes change",
        },
        "summary": {
            "en": "Occidental sold OxyChem to Berkshire Hathaway and moved the chemicals business into discontinued operations. The latest 10-K recasts the prior year’s net sales on the same continuing-operations basis. Berkshire reported the same common-stock position at both quarter-ends before the sale.",
            "fr": "Occidental a vendu OxyChem à Berkshire Hathaway et a reclassé la chimie en activités abandonnées. Le dernier 10-K recalcule les ventes nettes de l’exercice précédent sur le périmètre des activités poursuivies. Berkshire déclarait le même nombre d’actions ordinaires aux deux clôtures précédant la vente.",
        },
        "metrics": (
            ("Comparable net sales", "Ventes nettes comparables", "USD bn", "22.019", "21.593"),
        ),
        "sale": {
            "closed": "2026-01-02",
            "price": "9.7",
            "debt_repaid": "5.4",
            "prior_sales_original": "26.725",
        },
        "quarter_ends": ("2025-09-30", "2025-12-31"),
        "managers": (
            ("Berkshire Hathaway", "1067983", Holding(264941431, "2025-11-14", "0001193125-25-282901"),
             Holding(264941431, "2026-02-17", "0001193125-26-054580")),
        ),
    },
}
