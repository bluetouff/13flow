"""Documented links for selected 13F filers. Eligibility follows the common quality gate."""
from dataclasses import dataclass

from . import trump_capital_links as links
from .registry import FIRST_TERM_MANAGERS


@dataclass(frozen=True)
class Profile:
    name: str
    group: str
    fr: str
    en: str
    sources: tuple[str, ...]
    event_date: str | None = None


GROUPS = {
    "kushner": {"fr": "Kushner et partenaires", "en": "Kushner and partners"},
    "office": {"fr": "Fonctions publiques", "en": "Public office"},
    "councils": {"fr": "Conseils et forums", "en": "Councils and forums"},
    "politics": {"fr": "Entourage et dons", "en": "Political ties and donations"},
    "business": {"fr": "Contrats et partenariats", "en": "Contracts and partnerships"},
    "first_office": {"fr": "Trump I · Administration", "en": "Trump I · Administration"},
    "first_fed": {"fr": "Trump I · Nomination à la Fed", "en": "Trump I · Fed nomination"},
    "first_employer": {"fr": "Trump I · Ancien employeur", "en": "Trump I · Former employer"},
    "first_roster": {"fr": "Trump I · Consultation de 2020", "en": "Trump I · 2020 consultation"},
}

# Initial selection reviewed 2026-12-16. First-term additions reviewed 2026-12-29.
PROFILES = {
    "0002059583": Profile(
        "Affinity Partners GP", "kushner",
        "Jared Kushner, gendre et ancien conseiller de Donald Trump à la Maison-Blanche, a fondé Affinity et contrôle Affinity Partners GP.",
        "Jared Kushner founded Affinity after serving as a senior adviser to his father-in-law, Donald Trump. He controls Affinity Partners GP.",
        (
            "https://www.sec.gov/Archives/edgar/data/1236275/000123627526000010/xslF345X06/wk-form4_1778184386.xml",
            "https://oversightdemocrats.house.gov/news/press-releases/chairwoman-maloney-launches-probe-of-saudi-government-s-2-billion-investment-in",
            "https://beyer.house.gov/news/documentsingle.aspx?DocumentID=5741",
        ),
    ),
    "0001765681": Profile(
        "Thrive Capital Management", "kushner",
        "Josh Kushner, frère de Jared Kushner, a fondé Thrive et dirige plusieurs de ses fonds.",
        "Thrive founder Josh Kushner, Jared Kushner’s brother, manages several Thrive funds.",
        (
            "https://www.sec.gov/Archives/edgar/data/1527725/000119312526395847/xslF345X06/ownership.xml",
            "https://www.forbes.com/sites/stevenbertoni/2017/04/10/josh-kushners-complicated-world-how-jareds-brother-runs-a-billion-dollar-fund-in-the-age-of-trump/",
        ),
    ),
    "0001767640": Profile(
        "Public Investment Fund", "kushner",
        "Le fonds souverain saoudien, présidé par le prince héritier Mohammed ben Salmane, a investi 2 milliards de dollars dans Affinity Partners, la société de Jared Kushner.",
        "Saudi Arabia’s sovereign wealth fund, chaired by Crown Prince Mohammed bin Salman, invested $2 billion in Affinity.",
        (
            "https://www.pif.gov.sa/en/who-we-are/our-leadership/",
            "https://www.finance.senate.gov/imo/media/doc/wyden_raskin_kushner_fara.pdf#page=3",
            "https://oversightdemocrats.house.gov/news/press-releases/chairwoman-maloney-launches-probe-of-saudi-government-s-2-billion-investment-in",
        ),
    ),
    "0001418226": Profile(
        "Silver Lake Group", "kushner",
        "Egon Durban dirige Silver Lake. Des fonds du groupe ont racheté Electronic Arts avec le fonds souverain saoudien et Affinity Partners, la société de Jared Kushner.",
        "Egon Durban leads Silver Lake. Funds affiliated with the firm acquired Electronic Arts alongside Saudi Arabia’s PIF and Jared Kushner’s Affinity Partners.",
        (
            "https://www.silverlake.com/people/egon-durban/",
            "https://www.sec.gov/Archives/edgar/data/712515/000114036126031157/ef20079099_ex99-1.htm",
        ),
    ),
    "0002056786": Profile(
        "Lunate Capital", "kushner",
        "Khalifa Al Suwaidi est associé dirigeant. Selon Bloomberg, le groupe Lunate, basé à Abou Dhabi, a investi dans Affinity Partners, la société de Jared Kushner.",
        "Khalifa Al Suwaidi is a managing partner. Bloomberg reported an investment by Abu Dhabi’s Lunate in Jared Kushner’s Affinity Partners.",
        (
            "https://www.lunate.com/en/our-people",
            "https://bloomberg.com/news/articles/2024-12-20/jared-kushner-s-affinity-gets-1-5-billion-more-from-qatar-abu-dhabi-s-lunate",
        ),
    ),
    "0001001085": Profile(
        "Brookfield Corp", "kushner",
        "Bruce Flatt dirige le groupe. En 2018, Brookfield Asset Management a signé avec Kushner Companies un bail de 99 ans sur le 666 Fifth Avenue, à Manhattan.",
        "Bruce Flatt leads Brookfield. In 2018, Brookfield Asset Management signed a 99-year lease with Kushner Companies for 666 Fifth Avenue in Manhattan.",
        (
            "https://www.brookfield.com/about-us/leadership/bruce-flatt",
            "https://www.finance.senate.gov/ranking-members-news/senate-finance-and-house-oversight-committees-seek-documents-from-state-and-defense-departments-on-kushners-conflicts-of-interest-improper-influence-on-u-s-foreign-policy/",
        ),
    ),
    "0001024896": Profile(
        "Cantor Fitzgerald", "office",
        "Brandon Lutnick a succédé à son père Howard à la présidence de Cantor quand celui-ci est devenu secrétaire au Commerce en 2025.",
        "Brandon Lutnick succeeded his father Howard as chairman of Cantor when Howard became Secretary of Commerce in 2025.",
        (
            "https://www.cantor.com/media-center/?category=cantor-fact-sheet",
            "https://www.cantor.com/cantor-fitzgerald-announces-next-generation-of-ownership/",
            "https://www.sec.gov/Archives/edgar/data/1819796/000121390026079145/xslF345X06/ownership.xml",
        ),
    ),
    "0001710477": Profile(
        "Cantor Fitzgerald Investment Advisors", "office",
        "Walter Karle y dirige la conformité. William Ferri supervise la gestion d’actifs de Cantor, groupe que présidait Howard Lutnick avant sa nomination au Commerce.",
        "Walter Karle heads compliance. William Ferri leads asset management at Cantor, the group formerly chaired by Commerce Secretary Howard Lutnick.",
        (
            "https://www.sec.gov/Archives/edgar/data/1710477/000171047726000005/0001710477-26-000005.txt",
            "https://www.cantor.com/our-business/asset-management/",
            "https://www.sec.gov/Archives/edgar/data/2038912/000139834426019188/fp0101554-1_424b3ixbrl.htm",
            "https://www.cantor.com/media-center/?category=cantor-fact-sheet",
        ),
    ),
    "0001893134": Profile(
        "Smith Group Asset Management", "office",
        "John Brim préside cette société de gestion et en dirige les investissements. Cantor, que présidait Howard Lutnick avant sa nomination au Commerce, en détient la majorité.",
        "John Brim is president and chief investment officer. Cantor, previously led by Commerce Secretary Howard Lutnick, holds a controlling stake.",
        (
            "https://www.sec.gov/Archives/edgar/data/1903606/000158064226006786/cantorselect_497.htm",
            "https://www.sec.gov/Archives/edgar/data/2038912/000139834426019188/fp0101554-1_424b3ixbrl.htm",
            "https://www.cantor.com/media-center/?category=cantor-fact-sheet",
        ),
    ),
    "0001525907": Profile(
        "Cerberus Capital Management", "office",
        "Frank Bruno dirige Cerberus. Son cofondateur Steve Feinberg est devenu secrétaire adjoint à la Défense en mars 2025.",
        "Frank Bruno leads Cerberus. Co-founder Steve Feinberg was sworn in as Deputy Secretary of Defense in March 2025.",
        (
            "https://www.cerberus.com/our-firm/leadership/frank-bruno/",
            "https://history.defense.gov/Multimedia/Biographies/Article-View/Article/4244298/stephen-a-feinberg/",
        ),
    ),
    "0001449434": Profile(
        "Apollo Management Holdings", "office",
        "Marc Rowan dirige Apollo. Jay Clayton a quitté la présidence du conseil en 2025 pour devenir procureur fédéral par intérim du district sud de New York.",
        "Marc Rowan leads Apollo. In 2025, Jay Clayton left its board chair role to serve as interim US Attorney for the Southern District of New York.",
        (
            "https://www.apollo.com/aboutus/leadership-and-people/marc-rowan",
            "https://www.sec.gov/Archives/edgar/data/1858681/000095014225001105/eh250617505_ex9901.htm",
        ),
    ),
    "0000757657": Profile(
        "Stephens Inc.", "office",
        "Miles et John Stephens ont succédé à leur père Warren, confirmé par le Sénat en 2025 comme ambassadeur au Royaume-Uni.",
        "Miles and John Stephens succeeded their father Warren. In 2025, the Senate confirmed him as US ambassador to the United Kingdom.",
        (
            "https://www.stephens.com/our-story",
            "https://www.senate.gov/legislative/LIS/roll_call_votes/vote1191/vote_119_1_00217.htm",
        ),
    ),
    "0001679688": Profile(
        "DigitalBridge Group", "office",
        "Marc Ganzi dirige l’ancienne Colony Capital, fondée par Tom Barrack, confirmé en 2025 comme ambassadeur en Turquie.",
        "Marc Ganzi heads DigitalBridge, formerly Colony Capital. The Senate confirmed Colony founder Tom Barrack as US ambassador to Turkey in 2025.",
        (
            "https://www.digitalbridge.com/about/leadership/",
            "https://www.sec.gov/Archives/edgar/data/898660/000110465910016320/a10-6994_1ex99d2.htm",
            "https://www.sec.gov/Archives/edgar/data/1679688/000167968821000065/dbrg-20210621.htm",
            "https://www.senate.gov/legislative/LIS/roll_call_votes/vote1191/vote_119_1_00219.htm",
        ),
    ),
    "0001639668": Profile(
        "SkyBridge Capital II", "office",
        "Anthony Scaramucci, fondateur et associé dirigeant de SkyBridge, a brièvement dirigé la communication de la Maison-Blanche en 2017.",
        "Anthony Scaramucci, SkyBridge founder and managing partner, briefly served as White House communications director in 2017.",
        (
            "https://skybridge.com/",
            "https://skybridge.com/documents/ADV_2B_Digital_Products_Supplement#page=2",
            "https://www.sec.gov/Archives/edgar/data/1482541/000148254126000072/bnc-2026x10x02xpr1.htm",
        ),
    ),
    "0001105497": Profile(
        "MSD Capital", "office",
        "Marc Lisker est l’un des dirigeants de MSD Capital Management. John Phelan, cofondateur de MSD Capital, est devenu secrétaire à la Marine en 2025.",
        "Marc Lisker is a manager of MSD Capital Management. MSD Capital co-founder John Phelan became Secretary of the Navy in 2025.",
        (
            "https://www.sec.gov/Archives/edgar/data/1105497/000119312526464014/xslSCHEDULE_13G_X02/primary_doc.xml",
            "https://www.history.navy.mil/browse-by-topic/people/sec-nav/john-phelan.html",
        ),
    ),
    "0001514334": Profile(
        "MSD Partners", "office",
        "Byron Trott et Gregg Lemkau codirigent BDT & MSD Partners. John Phelan, nommé secrétaire à la Marine en 2025, a cofondé MSD Partners.",
        "Byron Trott and Gregg Lemkau lead BDT & MSD Partners. John Phelan, named Secretary of the Navy in 2025, co-founded MSD Partners.",
        (
            "https://bdtmsd.com/bio-pages/gregg-lemkau",
            "https://bdtmsd.com/bio-pages/byron-trott",
            "https://www.history.navy.mil/browse-by-topic/people/sec-nav/john-phelan.html",
        ),
    ),
    "0001510974": Profile(
        "BDT Capital Partners", "office",
        "Byron Trott a fondé BDT. Le lien avec John Phelan, nommé secrétaire à la Marine en 2025, passe par le rapprochement avec MSD Partners, que Phelan a cofondé.",
        "Byron Trott founded BDT. Its combination with MSD Partners connects it to MSD co-founder John Phelan, named Secretary of the Navy in 2025.",
        (
            "https://bdtmsd.com/bio-pages/byron-trott",
            "https://bdtmsd.com/news/bdt-company-and-msd-partners-to-combine-as-the-preeminent-advisory-and-investment-firm-serving-family--and-founder-led-business-owners-and-strategic-long-term-investors",
            "https://www.sec.gov/Archives/edgar/data/1464022/000146402226000005/BDT_MSD_PUBLIC_2025.pdf#page=5",
            "https://www.history.navy.mil/browse-by-topic/people/sec-nav/john-phelan.html",
        ),
    ),
    "0000886982": Profile(
        "Goldman Sachs Group", "office",
        "David Solomon dirige la banque. Steven Mnuchin, ancien associé de Goldman Sachs, a dirigé le Trésor de 2017 à 2021.",
        "David Solomon heads Goldman Sachs. Former partner Steven Mnuchin served as Treasury Secretary from 2017 to 2021.",
        (
            "https://www.goldmansachs.com/our-firm/our-people-and-leadership/leadership",
            "https://home.treasury.gov/about/history/prior-secretaries/steven-t-mnuchin-2017-2021",
        ),
    ),
    "0000914208": Profile(
        "Invesco", "office",
        "Andrew Schlossberg dirige le groupe qui a racheté WL Ross & Co., la société de Wilbur Ross, secrétaire au Commerce pendant le premier mandat de Trump.",
        "Andrew Schlossberg leads Invesco, which acquired WL Ross & Co. Its founder Wilbur Ross served as Commerce Secretary during Trump’s first term.",
        (
            "https://www.invesco.com/corporate/en/our-people/andrew-schlossberg.html",
            "https://www.sec.gov/Archives/edgar/data/914208/000095014407010219/g10481e10vq.htm",
            "https://trumpwhitehouse.archives.gov/people/wilbur-ross/",
        ),
    ),
    "0001393825": Profile(
        "Hudson Bay Capital Management", "councils",
        "Sander Gerber, directeur général, fait partie des personnalités nommées en février 2025 au conseil présidentiel sur le renseignement.",
        "CEO Sander Gerber was appointed to the President’s Intelligence Advisory Board in February 2025.",
        (
            "https://www.hudsonbaycapital.com/team/sander-r-gerber",
            "https://www.whitehouse.gov/presidential-actions/2025/02/president-trump-announces-the-presidents-intelligence-advisory-board/",
        ),
    ),
    "0001393818": Profile(
        "Blackstone", "councils",
        "Le PDG Stephen Schwarzman participait au forum économique de Donald Trump en 2017. Wayne Berman, de Blackstone, a rejoint le conseil présidentiel sur le renseignement en 2025.",
        "CEO Stephen Schwarzman attended Trump’s 2017 economic forum. Blackstone’s Wayne Berman joined the President’s Intelligence Advisory Board in 2025.",
        (
            "https://www.blackstone.com/people/stephen-a-schwarzman/",
            "https://trumpwhitehouse.archives.gov/briefings-statements/remarks-president-trump-strategy-policy-forum/",
            "https://www.blackstone.com/people/wayne-berman/",
            "https://www.whitehouse.gov/presidential-actions/2025/02/president-trump-announces-the-presidents-intelligence-advisory-board/",
        ),
    ),
    "0002012383": Profile(
        "BlackRock", "councils",
        "Larry Fink, PDG, participait au forum économique de Donald Trump à la Maison-Blanche le 3 février 2017.",
        "CEO Larry Fink took part in Trump’s White House Strategy and Policy Forum on February 3, 2017.",
        (
            "https://www.blackrock.com/corporate/about-us/who-we-are/leadership/larry-fink",
            "https://trumpwhitehouse.archives.gov/briefings-statements/remarks-president-trump-strategy-policy-forum/",
        ),
    ),
    "0000019617": Profile(
        "JPMorgan Chase", "councils",
        "Jamie Dimon, PDG de la banque, a participé au forum économique de Donald Trump à la Maison-Blanche le 3 février 2017.",
        "CEO Jamie Dimon took part in Trump’s White House Strategy and Policy Forum on February 3, 2017.",
        (
            "https://www.jpmorganchase.com/about/leadership/jamie-dimon",
            "https://trumpwhitehouse.archives.gov/briefings-statements/remarks-president-trump-strategy-policy-forum/",
        ),
    ),
    "0001540358": Profile(
        "a16z Capital Management", "councils",
        "Phil Hathaway dirige les opérations. Marc Andreessen, cofondateur d’a16z, a été nommé en 2026 au conseil présidentiel pour les sciences et les technologies.",
        "Phil Hathaway is chief operating officer. In 2026, Trump appointed a16z co-founder Marc Andreessen to the President’s Council of Advisors on Science and Technology.",
        (
            "https://www.sec.gov/Archives/edgar/data/1540358/000154035826000014/0001540358-26-000014.txt",
            "https://a16z.com/author/marc-andreessen/",
            "https://www.whitehouse.gov/releases/2026/03/president-trump-announces-appointments-to-presidents-council-of-advisors-on-science-and-technology/",
        ),
    ),
    "0002009275": Profile(
        "a16z Perennial Management", "councils",
        "Michel Del Buono dirige les investissements de la branche de gestion de patrimoine d’a16z. Son cofondateur Marc Andreessen a rejoint le conseil scientifique de Donald Trump en 2026.",
        "Michel Del Buono leads investments at the wealth management arm of a16z. Co-founder Marc Andreessen joined Trump’s science and technology council in 2026.",
        (
            "https://www.sec.gov/Archives/edgar/data/2009275/000200927526000007/0002009275-26-000007.txt",
            "https://a16z.com/perennial/",
            "https://a16z.com/author/marc-andreessen/",
            "https://www.whitehouse.gov/releases/2026/03/president-trump-announces-appointments-to-presidents-council-of-advisors-on-science-and-technology/",
        ),
    ),
    "0001911136": Profile(
        "Paradigm Operations", "councils",
        "Matt Huang est associé dirigeant. Fred Ehrsam, avec qui il a fondé Paradigm, a été nommé en 2026 au conseil présidentiel pour les sciences et les technologies.",
        "Matt Huang is managing partner. His Paradigm co-founder Fred Ehrsam joined Trump’s science and technology council in 2026.",
        (
            "https://www.paradigm.xyz/static/Bitcoin_For_The_Open_Minded_Skeptic.pdf#page=8",
            "https://www.whitehouse.gov/releases/2026/03/president-trump-announces-appointments-to-presidents-council-of-advisors-on-science-and-technology/",
        ),
    ),
    "0001562087": Profile(
        "Thiel Macro", "politics",
        "Cette société gère des capitaux personnels de Peter Thiel, membre de l’équipe de transition de Trump en 2016. McLean Crichton y dirige la conformité.",
        "The firm manages Peter Thiel’s personal capital. Thiel served on Trump’s 2016 transition team. McLean Crichton is chief compliance officer.",
        (
            "https://www.sec.gov/Archives/edgar/data/1562087/000131586326000787/0001315863-26-000787.txt",
            "https://www.sec.gov/Archives/edgar/data/1810747/000182912625005082/simplifyexchange_485apos.htm",
            "https://fortune.com/2026/03/10/peter-thiel-nvidia-shares-sold-apple-microsoft-ai-bubble/",
            "https://www.presidency.ucsb.edu/documents/press-release-president-elect-donald-j-trump-announces-new-vice-chairs-and-executive",
        ),
    ),
    "0002106825": Profile(
        "Founders Fund Growth II Management", "politics",
        "Peter Thiel, associé de Founders Fund, a signé en 2022 une déclaration au nom de Growth II. Il a fait partie de l’équipe de transition de Donald Trump en 2016.",
        "Founders Fund partner Peter Thiel signed a filing on behalf of Growth II in 2022. He served on Trump’s transition team in 2016.",
        (
            "https://foundersfund.com/team/peter-thiel/",
            "https://www.sec.gov/Archives/edgar/data/1910667/000191066722000001/xslFormDX08/primary_doc.xml",
            "https://www.presidency.ucsb.edu/documents/press-release-president-elect-donald-j-trump-announces-new-vice-chairs-and-executive",
        ),
    ),
    "0001816374": Profile(
        "Revolution Growth Management", "politics",
        "Ted Leonsis est cofondateur et associé de Revolution Growth. Avant de devenir vice-président de Donald Trump, JD Vance a travaillé pour Rise of the Rest, autre fonds du groupe dirigé par Steve Case.",
        "Ted Leonsis co-founded Revolution Growth. Before becoming vice president, JD Vance worked at Rise of the Rest, another fund in Steve Case’s group.",
        (
            "https://www.revolution.com/team-member/ted-leonsis",
            "https://www.revolution.com/team-member/steve-case",
            "https://www.revolution.com/about",
        ),
    ),
    "0001954109": Profile(
        "Strive Asset Management", "politics",
        "Matthew Cole dirige Strive. Trump avait choisi son cofondateur Vivek Ramaswamy pour piloter avec Elon Musk la mission de réduction des dépenses fédérales DOGE. Ramaswamy s’en est retiré en janvier 2025.",
        "Matthew Cole leads Strive. Trump announced that co-founder Vivek Ramaswamy would lead the DOGE cost-cutting initiative with Elon Musk. Ramaswamy left in January 2025.",
        (
            "https://www.strivefunds.com/docs/STRV/prospectus.pdf#page=52",
            "https://www.sec.gov/Archives/edgar/data/2038912/000139834424019470/fp0090806-1_n2.htm",
            "https://www.presidency.ucsb.edu/documents/statement-president-elect-donald-j-trump-announcing-that-elon-musk-and-vivek-ramaswamy",
            "https://www.axios.com/2025/01/20/vivek-ramaswamy-leaving-doge-ohio-governor",
        ),
    ),
    "0001035674": Profile(
        "Paulson & Co.", "politics",
        "John Paulson contrôle la société. Il a fait un don personnel au comité électoral Trump 47 en 2024.",
        "John Paulson controls the firm. He made a personal contribution to the Trump 47 Committee in 2024.",
        (
            "https://www.sec.gov/Archives/edgar/data/1556739/000101359426000824/xslF345X06/form4.xml",
            "https://docquery.fec.gov/pdf/103/202408309675316103/202408309675316103.pdf#page=99",
            "https://www.forbes.com/sites/saradorn/2024/04/18/these-are-the-big-money-donors-backing-trump-as-he-trails-bidens-fundraising/",
        ),
    ),
    "0001446194": Profile(
        "Susquehanna International Group", "politics",
        "Jeff Yass, cofondateur de Susquehanna, a fait des dons personnels au comité de soutien à Trump MAGA Inc., selon Forbes.",
        "Co-founder Jeff Yass personally donated to the pro-Trump political committee MAGA Inc., according to Forbes.",
        (
            "https://www.forbes.com/sites/kylemullins/2026/05/04/the-billionaire-donors-behind-trumps-midterm-superweapon/",
            "https://www.forbes.com/sites/maryroeloffs/2024/03/18/billionaire-jeff-yass-may-be-the-donor-behind-trumps-tiktok-flipflop-heres-what-to-know/",
        ),
    ),
    "0001390777": Profile(
        "Bank of New York Mellon", "business",
        "Le Trésor a choisi la banque dirigée par Robin Vince pour lancer les Trump Accounts, des comptes d’investissement destinés aux enfants américains.",
        "The Treasury selected BNY, led by Robin Vince, to help launch Trump Accounts, investment accounts for US children.",
        (
            "https://www.bny.com/corporate/global/en/about-us/leadership/vince.html",
            "https://home.treasury.gov/news/press-releases/sb0433",
        ),
    ),
    "0001783879": Profile(
        "Robinhood Markets", "business",
        "BNY a choisi Robinhood, dirigée par Vlad Tenev, pour assurer le courtage des Trump Accounts, programme du Trésor américain destiné aux enfants.",
        "BNY selected Robinhood, led by Vlad Tenev, as the broker for the US Treasury’s Trump Accounts program.",
        (
            "https://investors.robinhood.com/governance/board-of-directors",
            "https://home.treasury.gov/news/press-releases/sb0433",
        ),
    ),
    "0001838613": Profile(
        "Yorkville Advisors Global", "business",
        "Mark Angelo préside Yorkville Advisors. Yorkville Advisors Global a acheté des actions Trump Media. Une société affiliée, Yorkville America Equities, conseille les fonds cotés Truth Social.",
        "Mark Angelo is president of Yorkville Advisors. Yorkville Advisors Global bought Trump Media shares. Its affiliate Yorkville America Equities advises the Truth Social ETFs.",
        (
            "https://www.sec.gov/Archives/edgar/data/2064658/000110465926037697/mcga-20251231x10k.htm",
            "https://www.sec.gov/Archives/edgar/data/1849635/000114036126007174/R18.htm",
            "https://www.sec.gov/Archives/edgar/data/1849635/000114036125046825/ef20062009_ex99-1.htm",
        ),
    ),
    "0000884546": Profile(
        "Charles Schwab Investment Management", "business",
        "Omar Aguilar dirige la filiale de gestion. En 2025, Trump Media a annoncé un partenariat avec le groupe Charles Schwab pour son offre financière Truth.Fi.",
        "Omar Aguilar leads the asset management subsidiary. In 2025, Trump Media announced plans to partner with Charles Schwab on its Truth.Fi financial products.",
        (
            "https://www.sec.gov/Archives/edgar/data/884546/000088454626000417/0000884546-26-000417.txt",
            "https://www.schwabassetmanagement.com/about-us/our-team",
            "https://www.schwab.com/learn/author/rick-wurster",
            "https://www.sec.gov/Archives/edgar/data/1849635/000114036125002278/ef20042481_ex99-1.htm",
        ),
    ),
    "0001704268": Profile(
        "Mubadala Investment", "business",
        "Le groupe dirigé par Khaldoon Al Mubarak a cofondé MGX. Pour investir dans Binance, MGX a choisi l’USD1, une cryptomonnaie indexée sur le dollar. La famille Trump détient des intérêts dans World Liberty Financial, à l’origine de l’USD1.",
        "Khaldoon Al Mubarak leads Mubadala, a co-founder of MGX. MGX chose USD1 for its investment in Binance. The Trump family has financial ties to World Liberty Financial, the firm behind USD1.",
        (
            "https://www.mubadala.com/en/who-we-are/investment-committee/khaldoon-al-mubarak",
            "https://www.mubadala.com/en/who-we-are/investment-committee/carlos-obeid",
            "https://www.mgx.ae/news-insights/tahnoon-bin-zayed-chairs-inaugural-meeting-mgx",
            "https://www.banking.senate.gov/imo/media/doc/warren_merkley_letter_to_mgx_binance_re__wlf_response.pdf#page=1",
        ),
    ),
}


def _first_term_profiles():
    # A connection or a newly documented SEC cover never enrolls a manager.
    # Limit the join to the explicitly reviewed roster, by legal filer CIK.
    by_cik = {item["related_13f"]["cik"]: item
              for item in (*links.FIRST, *links.CONSULTATION["members"]) if item.get("related_13f")}
    groups = {"treasury": "first_office", "homeland_security": "first_office",
              "fed_nomination": "first_fed", "prior_employer": "first_employer"}
    for fund in FIRST_TERM_MANAGERS:
        cik = fund.cik.zfill(10)
        item = by_cik[cik]
        pair = item["related_13f"]
        if "kind" in item:
            group = groups[item["kind"]]
            date = item["event_date"]
            fr, en = item["fr"], item["en"]
            sources = list(item["sources"])
        else:
            group = "first_roster"
            date = links.CONSULTATION["event_date"]
            name, firm = item["person"], item["firm"]
            fr = (f"La Maison-Blanche cite {name} pour {firm} dans ses groupes de relance. "
                  "Cette liste ne confirme ni participation effective ni soutien politique.")
            en = (f"The White House listed {name} for {firm} in its economic revival groups. "
                  "The list alone establishes neither participation nor political support.")
            sources = [links.CONSULTATION["source"]]
            if item.get("source"):
                sources.append(item["source"])
        sources.extend(report["source"] for report in pair["reports"])
        yield cik, Profile(pair["filer"], group, fr, en, tuple(sources), date)


PROFILES.update(_first_term_profiles())
