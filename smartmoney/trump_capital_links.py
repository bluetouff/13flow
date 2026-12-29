"""Documented links with separate SEC filer identities where reviewed. Dates refer to the public event."""
_ARCHIVE = "https://trumpwhitehouse.archives.gov/"
_SEC = "https://www.sec.gov/Archives/edgar/data/"
_MNUCHIN = _ARCHIVE + "people/steven-mnuchin/"
_QUARLES = _ARCHIVE + "presidential-actions/president-donald-j-trump-announces-key-additions-administration-9/"
_BESSENT = "https://home.treasury.gov/about/general-information/officials/scott-bessent"
_OATH = "https://home.treasury.gov/news/featured-stories/scott-bessent-sworn-in-as-79th-secretary-of-the-department-of-treasury"
_ROSTER = _ARCHIVE + "briefings-statements/president-donald-j-trump-announces-great-american-economic-revival-industry-groups/"


def _pair(filer, cik, june, september):
    """Cover pages only. A related filer is not necessarily the organization on the roster."""
    return {"filer": filer, "cik": cik, "reports": [
        {"quarter": q, "source": f"{_SEC}{int(cik)}/{path}/primary_doc.xml"}
        for q, path in (("2026-06-30", june), ("2026-09-30", september))
    ]}


def _link(firm, person, event, kind, fr, en, sources, reports=None):
    return {"firm": firm, "person": person, "event_date": event, "kind": kind,
            "fr": fr, "en": en, "sources": sources, "related_13f": reports}


FIRST = [
    _link("Muzinich & Co.", "Justin Muzinich", "2017-03-10", "treasury",
          "Justin Muzinich, ancien président de Muzinich & Co., rejoint le Trésor comme conseiller de Steven Mnuchin.",
          "Justin Muzinich, the former president of Muzinich & Co., joined Treasury as counselor to Steven Mnuchin.",
          ["https://home.treasury.gov/news/press-releases/sm0025"],
          _pair("Muzinich & Co., Inc.", "0001618824", "000161882426000006/xslForm13F_X02", "000161882426000007/xslForm13F_X02")),
    _link("Cynosure Group", "Randal Quarles", "2017-07-10", "fed_nomination",
          "Trump propose Randal Quarles, cofondateur de Cynosure, à la vice-présidence de la Fed chargée de la supervision. Il prend ses fonctions en octobre. La Fed est indépendante.",
          "Trump nominated Cynosure co-founder Randal Quarles for vice chair for supervision at the independent Federal Reserve. He took office in October.",
          [_QUARLES, "https://www.federalreserve.gov/newsevents/pressreleases/other20211108a.htm"],
          _pair("Cynosure Group, LLC", "0001763409", "000117266126003081/xslForm13F_X02", "000117266126004814/xslForm13F_X02")),
    _link("The Carlyle Group", "Randal Quarles", "2017-07-10", "prior_employer",
          "Avant de cofonder Cynosure, Randal Quarles était associé chez Carlyle. La Maison-Blanche le précise en annonçant sa candidature à la Fed.",
          "The White House nomination notice identifies Randal Quarles as a former Carlyle partner before he co-founded Cynosure.",
          [_QUARLES], _pair("The Carlyle Group Inc.", "0001527166", "000089843226000602", "000089843226000769/xslForm13F_X02")),
    _link("Fortress Investment Group", "Richard Staropoli", "2017-04-28", "homeland_security",
          "La Maison-Blanche annonce que Richard Staropoli, ancien responsable de la sécurité informatique chez Fortress, dirigera les systèmes d’information du département de la Sécurité intérieure.",
          "The White House named Richard Staropoli, formerly head of information security at Fortress, as chief information officer at the Department of Homeland Security.",
          [_ARCHIVE + "presidential-actions/president-donald-j-trump-announces-key-additions-administration-24/"],
          _pair("Fortress Investment Group LLC", "0001380393", "000108514626000610/xslForm13F_X02", "000138039326000001/xslForm13F_X02")),
    _link("Bridgewater Associates", "David Bohigian", "2017-08-09", "prior_employer",
          "Ancien membre de l’équipe de direction de Bridgewater, il prend ses fonctions de vice-président exécutif de l’agence fédérale de financement OPIC.",
          "A former member of Bridgewater’s core management team, he took office as executive vice president of the Overseas Private Investment Corporation.",
          [_ARCHIVE + "presidential-actions/president-donald-j-trump-announces-intent-nominate-personnel-key-administration-posts-3/",
           "https://www.dfc.gov/sites/default/files/media/documents/DFC_BoardMeeting_11Dec2019-OpenSession-Minutes.pdf"]),
    _link("Icahn Capital", "Carl Icahn", "2017-08-18", "advisory_end",
          "Icahn annonce la fin de son rôle de conseiller informel du président sur la réglementation. Son 13F regroupe notamment Icahn Capital LP.",
          "Icahn announced the end of his informal regulatory advisory role. His consolidated 13F includes Icahn Capital LP.",
          ["https://carlicahn.com/carl-icahn-issues-statement/",
           _SEC + "921669/000153949726002964/xslForm13F_X02/primary_doc.xml"]),
    _link("Dune Capital Management", "Steven Mnuchin", "2017-02-13", "treasury",
          "Le fondateur et ancien dirigeant de Dune prête serment comme secrétaire au Trésor.",
          "Dune’s founder and former CEO was sworn in as Treasury secretary.", [_MNUCHIN]),
    _link("Liberty Strategic Capital", "Steven Mnuchin", "2017-02-13", "subsequent_role",
          "Après son passage au Trésor, commencé à cette date, Mnuchin devient associé dirigeant de Liberty. Un document SEC de 2026 confirme cette fonction.",
          "After the Treasury tenure that began on this date, Mnuchin became Liberty’s managing partner, as documented in a 2026 SEC filing.",
          [_MNUCHIN, _SEC + "1874315/000143774926013188/satl20260417_def14a.htm"]),
    _link("WL Ross & Co.", "Wilbur Ross", "2017-02-28", "commerce",
          "Son ancien président prête serment comme secrétaire au Commerce. Le rachat de WL Ross figure déjà dans la fiche Invesco.",
          "Its former chairman was sworn in as commerce secretary. The Invesco profile already covers its acquisition of WL Ross.",
          [_ARCHIVE + "people/wilbur-ross/", _SEC + "914208/000095014407010219/g10481e10vq.htm"]),
]

CONSULTATION = {
    "event_date": "2020-04-14", "source": _ROSTER, "kind": "industry_roster",
    "members": [
        {"firm": "Fidelity Investments", "person": "Abigail Johnson",
         "source": _SEC + "803013/000080301326000045/filing13320.htm",
         "related_13f": _pair("FMR LLC", "0000315066", "000031506626002260", "000031506626002964/xslForm13F_X02")},
        {"firm": "Starwood Capital Group", "person": "Barry Sternlicht",
         "source": _SEC + "1711929/000119312526117060/ck0001711929-20251231.htm",
         "related_13f": _pair("Starwood Capital Group Management, L.L.C.", "0001388788", "000110465926097011/xslForm13F_X02", "000110465926128170/xslForm13F_X02")},
        {"firm": "Citadel LLC", "person": "Kenneth Griffin"},
        {"firm": "Elliott Management", "person": "Paul Singer"},
        {"firm": "Vista Equity Partners", "person": "Robert Smith",
         "related_13f": _pair("Vista Equity Partners Management, LLC", "0001569532", "000117266126003729/xslForm13F_X02", "000117266126005407")},
        {"firm": "Sequoia Capital", "person": "Doug Leone",
         "source": _SEC + "1913045/000119312526460787/xslForm13F_X02/primary_doc.xml",
         "related_13f": _pair("SC US (TTGP), Ltd.", "0001607841", "000119312526350453/xslForm13F_X02", "000119312526460778")},
    ],
}

SECOND = [
    _link("Narya Capital Management", "JD Vance", "2025-01-20", "vice_president",
          "Vance devient vice-président. Un prospectus de 2021 le présentait comme associé dirigeant de Narya.",
          "Vance became vice president. A 2021 prospectus identified him as Narya’s managing partner.",
          ["https://www.whitehouse.gov/administration/jd-vance/", _SEC + "1807707/000110465921031911/tm213501-7_424b3.htm"]),
    _link("Key Square Capital Management", "Scott Bessent", "2025-01-28", "treasury",
          "Le fondateur de Key Square prête serment comme secrétaire au Trésor.",
          "Key Square’s founder was sworn in as Treasury secretary.", [_BESSENT, _OATH]),
    _link("Soros Fund Management", "Scott Bessent", "2025-01-28", "prior_employer",
          "Avant Key Square, Bessent était directeur des investissements chez Soros. La date est celle de son entrée au Trésor.",
          "Before Key Square, Bessent was chief investment officer at Soros. The date marks his Treasury swearing-in.",
          [_BESSENT, _OATH]),
    _link("Craft Ventures", "David Sacks", "2026-03-25", "presidential_council",
          "Le fondateur de Craft copréside le conseil scientifique et technologique du président, dont les premiers membres sont annoncés ce jour-là.",
          "Craft’s founder co-chairs the President’s Council of Advisors on Science and Technology. The first members were announced on this date.",
          ["https://www.craftventures.com/team/david-sacks",
           "https://www.whitehouse.gov/ostp/presidents-council-of-advisors-on-science-and-technology/",
           "https://www.whitehouse.gov/releases/2026/03/president-trump-announces-appointments-to-presidents-council-of-advisors-on-science-and-technology/"]),
]
