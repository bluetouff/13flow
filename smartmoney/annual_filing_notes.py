"""Reviewed historical 10-K and public 13F evidence for selected stock pages."""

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
    "NVDA": {
        "issuer": "Nvidia",
        "filings": (
            AnnualFiling(2025, "2025-02-26", "https://www.sec.gov/Archives/edgar/data/1045810/000104581025000023/nvda-20250126.htm"),
            AnnualFiling(2026, "2026-02-25", "https://www.sec.gov/Archives/edgar/data/1045810/000104581026000021/nvda-20260125.htm"),
        ),
        "title": {
            "en": "Sales surged as the largest direct customer accounted for more",
            "fr": "Les ventes bondissent, le premier client direct pèse davantage",
        },
        "summary": {
            "en": "The largest disclosed direct customer took a bigger share of revenue. Direct customers include distributors and system integrators that can serve multiple end users. Appaloosa, Coatue and Tiger Global all reported fewer Nvidia shares at the December quarter-end than at the September quarter-end.",
            "fr": "La part du premier client direct déclaré a augmenté. Ces clients directs comprennent des distributeurs et des intégrateurs qui peuvent servir plusieurs clients finaux. Appaloosa, Coatue et Tiger Global déclaraient tous moins d’actions Nvidia fin décembre que fin septembre.",
        },
        "metrics": (
            ("Revenue", "Chiffre d’affaires", "USD bn", "130.497", "215.938"),
            ("Largest disclosed direct customer’s share of revenue",
             "Part du premier client direct déclaré dans le chiffre d’affaires", "%", "12", "22"),
        ),
        "quarter_ends": ("2025-09-30", "2025-12-31"),
        "managers": (
            ("Appaloosa", "1656456", Holding(1900000, "2025-11-13", "0001656456-25-000007"),
             Holding(1700000, "2026-02-17", "0001656456-26-000001")),
            ("Coatue", "1135730", Holding(9870743, "2025-11-14", "0000919574-25-006976"),
             Holding(9203338, "2026-02-17", "0000919574-26-001239")),
            ("Tiger Global", "1167483", Holding(11709752, "2025-11-14", "0000919574-25-006931"),
             Holding(11011752, "2026-02-17", "0000919574-26-001143")),
        ),
    },
    "GOOGL": {
        "issuer": "Alphabet",
        "filings": (
            AnnualFiling(2024, "2025-02-05", "https://www.sec.gov/Archives/edgar/data/1652044/000165204425000014/goog-20241231.htm"),
            AnnualFiling(2025, "2026-02-05", "https://www.sec.gov/Archives/edgar/data/1652044/000165204426000018/goog-20251231.htm"),
        ),
        "title": {
            "en": "Alphabet spent more on infrastructure and less on buybacks",
            "fr": "Alphabet investit davantage dans ses infrastructures et réduit ses rachats",
        },
        "summary": {
            "en": "Most capital expenditure went into technical infrastructure, including servers and data centers. Berkshire Hathaway reported Class A shares (GOOGL) in September after reporting none in June. TCI reported fewer shares in both listed classes and still held Class C shares (GOOG).",
            "fr": "Les investissements ont surtout financé les infrastructures techniques, dont les serveurs et les centres de données. Berkshire Hathaway a déclaré des actions de classe A (GOOGL) en septembre après un trimestre sans ligne publique. TCI a réduit le nombre d’actions déclaré dans les deux classes cotées et détenait encore des actions de classe C (GOOG).",
        },
        "metrics": (
            ("Capital expenditure", "Dépenses d’investissement", "USD bn", "52.535", "91.447"),
            ("Share repurchases", "Rachats d’actions", "USD bn", "62.222", "45.709"),
        ),
        "quarter_ends": ("2025-06-30", "2025-09-30"),
        "managers": (
            ("Berkshire Hathaway · GOOGL", "1067983", Holding(0, "2025-08-14", "0000950123-25-008343"),
             Holding(17846142, "2025-11-14", "0001193125-25-282901")),
            ("TCI · GOOGL", "1647251", Holding(3155110, "2025-08-14", "0001647251-25-000009"),
             Holding(0, "2025-11-14", "0001647251-25-000014")),
            ("TCI · GOOG", "1647251", Holding(12966235, "2025-08-14", "0001647251-25-000009"),
             Holding(7596819, "2025-11-14", "0001647251-25-000014")),
        ),
    },
    "UNH": {
        "issuer": "UnitedHealth Group",
        "filings": (
            AnnualFiling(2024, "2025-02-27", "https://www.sec.gov/Archives/edgar/data/731766/000073176625000063/unh-20241231.htm"),
            AnnualFiling(2025, "2026-03-02", "https://www.sec.gov/Archives/edgar/data/731766/000073176626000062/unh-20251231.htm"),
        ),
        "title": {
            "en": "Revenue grew as operating cash flow fell",
            "fr": "Le chiffre d’affaires augmente, la trésorerie d’exploitation recule",
        },
        "summary": {
            "en": "Premiums from the Centers for Medicare & Medicaid Services (CMS) accounted for more of group revenue, and medical costs grew faster than revenue. Viking Global reported a position at year-end after reporting none in September. Dodge & Cox reported fewer shares.",
            "fr": "Les primes versées par les Centers for Medicare & Medicaid Services (CMS) représentent une part plus élevée du chiffre d’affaires du groupe, et les coûts médicaux ont augmenté plus vite que les recettes. Viking Global a déclaré une position à la clôture annuelle après un trimestre sans ligne publique. Dodge & Cox a déclaré moins d’actions.",
        },
        "metrics": (
            ("Revenue", "Chiffre d’affaires", "USD bn", "400.278", "447.567"),
            ("Medical costs", "Coûts médicaux", "USD bn", "264.185", "313.995"),
            ("Operating cash flow", "Flux de trésorerie d’exploitation", "USD bn", "24.204", "19.697"),
            ("CMS premiums as a share of revenue", "Part des primes CMS dans le chiffre d’affaires", "%", "40", "44"),
        ),
        "quarter_ends": ("2025-09-30", "2025-12-31"),
        "managers": (
            ("Viking Global", "1103804", Holding(0, "2025-11-14", "0001103804-25-000010"),
             Holding(1197273, "2026-02-17", "0001103804-26-000002")),
            ("Dodge & Cox", "200217", Holding(9505636, "2025-11-13", "0001193125-25-280187"),
             Holding(9172769, "2026-02-13", "0001193125-26-050636")),
        ),
    },
    "TSLA": {
        "issuer": "Tesla",
        "filings": (
            AnnualFiling(2024, "2025-01-30", "https://www.sec.gov/Archives/edgar/data/1318605/000162828025003063/tsla-20241231.htm"),
            AnnualFiling(2025, "2026-01-29", "https://www.sec.gov/Archives/edgar/data/1318605/000162828026003952/tsla-20251231.htm"),
        ),
        "title": {
            "en": "Energy storage grew while automotive revenue fell",
            "fr": "Le stockage d’énergie progresse, l’automobile recule",
        },
        "summary": {
            "en": "Tesla attributed most of the growth in energy generation and storage revenue to more Megapack and Powerwall deployments. Automotive revenue fell. In the filings available at the time, Viking Global reported more Tesla shares in September than in June, while Coatue reported fewer.",
            "fr": "Tesla attribue l’essentiel de la hausse des revenus de l’énergie et du stockage au déploiement d’un plus grand nombre de Megapack et de Powerwall. Le chiffre d’affaires automobile a reculé. Dans les 13F déjà publics, Viking Global déclarait davantage d’actions Tesla en septembre qu’en juin, tandis que Coatue en déclarait moins.",
        },
        "metrics": (
            ("Automotive revenue", "Chiffre d’affaires automobile", "USD bn", "77.070", "69.526"),
            ("Energy generation and storage revenue", "Chiffre d’affaires de la production et du stockage d’énergie",
             "USD bn", "10.086", "12.771"),
        ),
        "quarter_ends": ("2025-06-30", "2025-09-30"),
        "managers": (
            ("Viking Global", "1103804", Holding(1100331, "2025-08-14", "0001103804-25-000007"),
             Holding(1609828, "2025-11-14", "0001103804-25-000010")),
            ("Coatue", "1135730", Holding(2036991, "2025-08-14", "0000919574-25-004823"),
             Holding(1729211, "2025-11-14", "0000919574-25-006976")),
        ),
    },
    "BA": {
        "issuer": "Boeing",
        "filings": (
            AnnualFiling(2024, "2025-02-03", "https://www.sec.gov/Archives/edgar/data/12927/000001292725000015/ba-20241231.htm"),
            AnnualFiling(2025, "2026-01-30", "https://www.sec.gov/Archives/edgar/data/12927/000162828026004357/ba-20251231.htm"),
        ),
        "title": {
            "en": "Aircraft deliveries rebounded and operating cash flow turned positive",
            "fr": "Les livraisons repartent, le flux d’exploitation redevient positif",
        },
        "summary": {
            "en": "Boeing cited higher deliveries as one driver of the cash flow recovery. Its Commercial Airplanes division still posted an operating loss. Viking Global reported more Boeing shares in September than in June, ahead of the December closing of the Spirit AeroSystems acquisition.",
            "fr": "Boeing cite la hausse des livraisons parmi les moteurs du redressement de la trésorerie. La division des avions commerciaux restait déficitaire. Viking Global déclarait davantage d’actions Boeing en septembre qu’en juin, avant la finalisation du rachat de Spirit AeroSystems en décembre.",
        },
        "metrics": (
            ("Commercial aircraft delivered", "Avions commerciaux livrés", "", "348", "600"),
            ("Operating cash flow", "Flux de trésorerie d’exploitation", "USD bn", "-12.080", "1.065"),
            ("Commercial Airplanes operating loss", "Perte d’exploitation de la division avions commerciaux",
             "USD bn", "-7.969", "-7.079"),
        ),
        "quarter_ends": ("2025-06-30", "2025-09-30"),
        "managers": (
            ("Viking Global", "1103804", Holding(2835065, "2025-08-14", "0001103804-25-000007"),
             Holding(3010551, "2025-11-14", "0001103804-25-000010")),
        ),
    },
}

# Both listed Alphabet classes share the issuer’s filings and explicitly labelled rows.
ANNUAL_FILING_NOTES["GOOG"] = ANNUAL_FILING_NOTES["GOOGL"]
