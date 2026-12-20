"""Public issuer-to-recipient evidence for the divergence collector.

Keys are SEC CIKs, never stock symbols. Keep the legal name and UEI together
with the USAspending profile that must still confirm them at collection time.
Only named subsidiaries may extend a reviewed scope via the federal hierarchy.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Recipient:
    name: str
    uei: str
    profile: str
    parent_uei: str = ""


@dataclass(frozen=True)
class Group:
    issuer: str
    filing: str  # EDGAR path below /Archives/edgar/data/
    recipients: tuple[Recipient, ...]
    subsidiaries: tuple[str, ...] = ()
    additional_source: str = ""
    ledger: bool = False
    # For reviewed banks require a fresh subsidiary list, as well as a unique parent.
    verify_subsidiaries: bool = False

    @property
    def roots(self):
        return sorted(entity.uei for entity in self.recipients)


# Reviewed 2026-12-20. A profile identifies an entity, not a particular award.
# Ownership evidence is a dated perimeter, not a history of changes of control.
GROUPS = {
    "0000004281": Group("Howmet Aerospace Inc", "4281/000000428126000012/ex21_4q25.htm", (
        Recipient("Howmet Global Fastening Systems Inc", "DNKWWW1EHS28", "adfe926c-6c38-ea9c-648c-030def07f609-P"),
        Recipient("Howmet Global Fastening Systems Inc", "LB1RA7SPKMV4", "90b1fe82-71d0-deab-76bd-615356a8a796-P"),
    )),
    "0000010456": Group("Baxter International Inc", "10456/000162828026007733/bax-20251231xexx21.htm", (
        Recipient("Baxter Healthcare Corporation", "RSKLEFCZ6127", "d210a162-3405-47ee-3252-a38b8c00f8a6-P"),
    )),
    "0000036029": Group("First Financial Bankshares Inc", "36029/000119312526071549/ffin-ex21_1.htm", (
        # Abilene, 400 Pine St. The similarly named national association is out of scope.
        Recipient("First Financial Bank", "JRMWYA9NK136", "a47f953d-17fa-fcd3-9796-550ff902ee1f-C", "W1XZRMXMGWZ8"),
    ), verify_subsidiaries=True),
    "0000040545": Group("General Electric Company", "40545/000004054526000008/ex21subsidiariesofregistra.htm", (
        Recipient("General Electric Company", "J1T1FEN3PWX6", "61dfb4da-ba2f-398f-13e9-5792607bf051-P"),
    ), ("GE Aviation Systems LLC", "GE Aviation Systems Limited", "GE Engine Services Distribution, L.L.C.",
        "Unison Industries LLC")),
    "0000051434": Group("International Paper Company", "51434/000005143426000055/ip-20251231.htm", (
        # Memphis headquarters. Never infer ownership of former businesses like xpedx.
        Recipient("International Paper Company", "J2DGZZ22C4C6", "01e07f09-6525-3522-f45c-aed134c2f473-P", "J2DGZZ22C4C6"),
    )),
    "0000056047": Group("Kirby Corporation", "56047/000119312526054016/kex-20251231.htm", (
        Recipient("Kirby Corp", "CDG4SCAMNLB5", "62c1e57f-9ebe-b2ad-d6ab-2c41e9ed17ce-P"),
    ), ("Engine Systems Inc", "Marine Systems Inc", "Kirby Inland Marine LP")),
    "0000088948": Group("Seneca Foods Corp", "88948/000143774926020290/senea20260331_10k.htm", (
        Recipient("Seneca Foods Corp", "ZR2YR7PNLTT6", "2bcf633a-8a8b-e695-92a1-bcbb86471080-C"),
    )),
    "0000316709": Group("Schwab Charles Corp", "316709/000031670926000009/schw-123125xex21110k.htm", (
        Recipient("Charles Schwab & Co., Inc", "GY14NCSKDET9", "c6327f1e-f894-a047-0645-9f3437001d9b-P"),
    )),
    "0000353278": Group("Novo Nordisk A S", "353278/000035327826000012/nvo-20251231_d2.htm", (
        Recipient("Novo Nordisk Inc", "W72BJMJYBMN3", "61ac0ec2-ac16-31df-0c83-c5999e5712cc-P"),
    )),
    "0000721371": Group("Cardinal Health Inc", "721371/000072137126000038/a26q4_10kx063026xexhibit211.htm", (
        Recipient("Cardinal Health 200, LLC", "ZJEUBM5FYLQ2", "f10ee812-1419-69f4-1cc5-85651ce21e16-C", "N25KC4APTJ98"),
        Recipient("Cardinal Health 414, LLC", "CWN9UGL3NCL9", "40992dfb-2861-fc12-128f-a0c27663d4e5-C", "N25KC4APTJ98"),
    ), ledger=True),
    "0000723254": Group("Cintas Corporation", "723254/000072325426000028/exhibit22-subsidiaryguaran.htm", (
        Recipient("Cintas Corporation", "UMB7VH738LM1", "23e9e4e5-69e4-bf74-8239-89472729f508-P"),
        Recipient("Cintas Corporation No. 2", "PLHPF7CCVPN3", "2d78ad7d-7cce-4e35-7166-6d329e666e98-P"),
        Recipient("Cintas Corporation No. 2", "UMCTNNH2SVN1", "9b34eea6-8c57-3e9a-5651-ed6eb5394f22-P"),
        Recipient("Cintas Corporation No. 2", "JMPMZREZ6C65", "f424bc0d-e53d-7652-412d-bff14a5838a2-P"),
    )),
    "0000769397": Group("Autodesk Inc", "769397/000076939726000015/adsk-20260131.htm", (
        Recipient("Autodesk Inc.", "E5ARM36KBMX7", "c10aa0d6-b931-c62c-b303-f638b66bed59-P", "E5ARM36KBMX7"),
    )),
    "0000793074": Group("Werner Enterprises Inc", "793074/000079307426000071/wern-20251231.htm", (
        # 14507 Frontier Road, Omaha. No automatic transfer from the other Werner profile.
        Recipient("Werner Enterprises Inc", "S4QNG3H3M3J8", "3a75cf37-096e-aee8-c863-214e764037d0-P", "S4QNG3H3M3J8"),
    )),
    "0000798941": Group("First Citizens BancShares Inc", "798941/000079894126000015/fcnca_exx21xsubsidiariesx1.htm", (
        Recipient("First-Citizens Bank & Trust Company", "HNS7DM2ALHB1", "529b066a-e610-93df-3a63-d7b725f6bd5a-C", "M8U6CZNAVQ23"),
        Recipient("First-Citizens Bank & Trust Company", "LFHPJJ8DQLA5", "114cb6e7-3c68-53e4-57b3-e14790403eb9-C", "M8U6CZNAVQ23"),
    ), verify_subsidiaries=True),
    "0000811156": Group("CMS Energy Corp", "201533/000081115626000004/cms10k20251231_ex21-1.htm", (
        Recipient("Consumers Energy Company", "MJLAKT69Z3J5", "9c21cd70-cf38-871a-18a8-dc2166810690-P"),
    )),
    "0000874716": Group("IDEXX Laboratories Inc", "874716/000087471625000037/exhibit21-202410xk.htm", (
        Recipient("IDEXX Laboratories Inc", "UJTGU4PX3DN8", "2e435fcf-9d6f-c9b6-8735-16962a7c0ece-P"),
        Recipient("IDEXX Distribution Inc", "G1CRJN5P5YD8", "2ae727ba-251b-b569-5f20-44dac9bef293-C"),
    )),
    "0001024478": Group("Rockwell Automation Inc", "1024478/000130817925000664/0001308179-25-000664-index.htm", (
        Recipient("Rockwell Automation Inc", "J8LKX6JUDNM3", "2daab7a7-91da-74a6-ba82-682ef9da1fc7-P"),
    )),
    "0001053706": Group("CRA International Inc", "1053706/000105370626000021/R1.htm", (
        Recipient("CRA International Inc", "M8EJHX6AA3F1", "35479a2b-5052-8704-5f27-a8e3496e0fb5-P"),
    )),
    "0001121788": Group("Garmin Ltd", "1121788/000119312526056028/grmn-ex21_1.htm", (
        Recipient("Garmin International Inc", "Q1RFVFX4QFN5", "5baf64de-b62f-046c-04f1-21681dbafbd3-C"),
        Recipient("Garmin Services Inc", "GYZ1AF2YPLT4", "822bef2f-ce0d-29de-00c4-c74662cc836d-P"),
    )),
    "0001361538": Group("Primoris Services Corp", "1361538/000110465926018677/prim-20251231xex21d1.htm", (
        Recipient("Primoris Energy Services Corporation", "M4VJM3JZEH65", "17a0008b-17ea-e67f-2fd8-20fd5ef718ee-C", "M4VJM3JZEH65"),
    )),
    "0001383312": Group("Broadridge Financial Solutions Inc", "1383312/000162828026052243/exhibit_21x-xsubsidiariesx.htm", (
        Recipient("Broadridge Financial Solutions Inc", "H4NADYPXHKR8", "9a3d274c-8c0f-eab5-84b1-f2597c2bad02-P"),
        Recipient("Broadridge Output Solutions LLC", "WDRHD8RLMNJ9", "adb4857d-2ef0-530a-05bc-bf783b6129cf-P"),
    )),
    "0001481582": Group("Ryerson Holding Corp", "1481582/000119312526436167/ryz-20260930.htm", (
        # ZM8CV5ND9LG8 is out of scope. Its awards identify a different parent.
        Recipient("Joseph T. Ryerson & Son, Inc.", "EP2FM624KJK3", "8a214ee7-e91a-e30a-ccc8-93125cbc128e-C", "XXADYWMX8FE7"),
        # Also listed as its own parent. The 10-Q explicitly identifies the legal entity.
        Recipient("Joseph T. Ryerson & Son, Inc.", "XMQWYBGNAD25", "57cd5111-d4a4-3c38-dfa3-2303e7ec096d-C", "XMQWYBGNAD25"),
    )),
    "0001551182": Group("Eaton Corp plc", "1551182/000155118226000007/etn12312025ex21.htm", (
        Recipient("Eaton Corporation Public Limited Company", "MBJ8ANU347W7", "abad8377-c3ca-1cb4-75d8-8b7ad9822532-P"),
    ), ("Eaton Corporation", "Eaton Aeroquip LLC", "Eaton Aerospace LLC", "Wright Line LLC",
        "Mission Systems Wimborne Limited", "Eaton Limited", "Eaton Industries (Italy) S.r.l.")),
    "0001652044": Group("Alphabet Inc", "1652044/000165204426000018/googexhibit2101q42025.htm", (
        Recipient("Google LLC", "NQV3T7DDKNT6", "eddf926f-f4fe-e72c-14f1-ab22d5925171-C"),
        Recipient("Google Public Sector LLC", "N424F1LU4FK3", "fa80ed82-5b68-ffce-2167-5a87592ebb7f-P"),
    ), additional_source="https://cloud.google.com/blog/topics/public-sector/announcing-google-public-sector"),
    "0001792044": Group("Viatris Inc", "1792044/000179204426000013/ex_21xvtrsx20251231.htm", (
        Recipient("Viatris Inc", "TZY5BKQHCF21", "8f05e976-c49d-4f99-45cd-ff8ff2210882-P"),
    ), ("Greenstone LLC", "Mylan Institutional LLC", "Mylan Institutional Inc", "Mylan Pharmaceuticals Inc")),
    "0001900304": Group("Haleon plc", "1900304/000110465926027443/R36.htm", (
        Recipient("Haleon US LP", "X16KA2L89F91", "becf14aa-79c3-7543-ac91-b6b86b377e44-P"),
    )),
}
