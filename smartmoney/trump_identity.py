"""Dated 13F share classes. A current ticker is not a historical identifier."""
from __future__ import annotations

from dataclasses import dataclass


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
