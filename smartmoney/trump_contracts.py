"""Federal prime contract awards from USAspending, collected offline."""
from __future__ import annotations

import re
from decimal import Decimal

from .trump_evidence import MAX_EVENTS, SINCE, UEI, day, decimal
from .trump_recipients import GROUPS

API = "https://api.usaspending.gov/api/v2/"
PROFILE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}-[PCR]")
FIELDS = ["Award ID", "Award Amount", "Base Obligation Date", "Recipient UEI", "Recipient Name", "Awarding Agency"]
PAGE_SIZE = 100


class AwardLimit(ValueError):
    """The provider reports more awards than a complete snapshot can hold."""


# Crosswalk for recipients whose legal names or registered locations differ from the 13F issuer.
# Each entry pairs a corporate filing with a federal recipient or award record.
REVIEWED_ROOTS = {
    # Fisher Scientific. https://www.sec.gov/Archives/edgar/data/97745/000009774526000018/q4202510-kex21sublist.htm
    # https://www.usaspending.gov/award/CONT_AWD_70B03C25F00001041_7014_GS07F161BA_4732/
    "0000097745": ("HE7NJQGP4ED6",),
    # Axon Enterprise.
    # https://www.sec.gov/Archives/edgar/data/1069183/000162828026038860/0001628280-26-038860-index.htm
    # https://www.usaspending.gov/recipient/25ad37ff-89d4-1dd3-1291-f2d104af07aa-C/latest
    "0001069183": ("TBW7MGPYURM7",),
    # Kratos and Kratos Unmanned Aerial Systems.
    # https://www.sec.gov/Archives/edgar/data/1069258/000106925826000013/ktos20251228ex-211.htm
    # https://www.usaspending.gov/recipient/05b6a258-d26b-b8b7-dee5-169b3da4ab6e-P/latest
    # https://www.usaspending.gov/award/CONT_AWD_N0001926F1079_9700_N0001922D0022_9700/
    "0001069258": ("GURMFDFLENX4", "V1Q4EJF67641"),
    # CDW Government.
    # https://www.sec.gov/Archives/edgar/data/1402057/000140205725000018/cdw-20241231x10kxex221.htm
    # https://www.usaspending.gov/award/CONT_AWD_697DCK26F00593_6920_692M1519D00007_6920/
    "0001402057": ("PHZDZ8SJ5CM1",),
    # IQVIA Government Solutions.
    # https://www.sec.gov/Archives/edgar/data/1478242/000162828026008322/ex-2111231202510xk.htm
    # https://www.usaspending.gov/recipient/9b599e22-1d05-6b14-ac94-a5eb0908579a-C/latest
    "0001478242": ("T13YR5E14QY7",),
    # Amentum parent and Amentum Services share the principal office in Chantilly.
    # https://www.sec.gov/Archives/edgar/data/2011286/000110465926135612/tm2630305d2_ars.pdf#page=2
    # https://www.usaspending.gov/recipient/be555dcf-9195-a54a-e0a9-3592392d69d7-P/latest
    "0002011286": ("TU4KCXMM9AP6",),
}


def _words(value):
    return re.findall(r"[A-Z0-9]+", (value or "").upper().replace("&", " AND "))


def _legal_name(value):
    value = re.sub(r"\s*/[A-Z]{2,5}/?\s*$", "", value.upper())
    value = re.sub(r"\bL\.L\.C\.?$", "LLC", value)
    aliases = {"CORPORATION": "CORP", "COMPANY": "CO", "INCORPORATED": "INC", "LIMITED": "LTD"}
    words = _words(value)
    if words and words[0] == "THE":
        words = words[1:]
    return tuple(aliases.get(word, word) for word in words)


def _address(street, city, state, zip_code):
    aliases = {"STREET": "ST", "BOULEVARD": "BLVD", "AVENUE": "AVE", "ROAD": "RD",
               "DRIVE": "DR", "PARKWAY": "PKWY", "COURT": "CT", "LANE": "LN",
               "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W", "PLAZA": "PLZ"}
    words = _words(street)
    if words and words[0] == "ONE":
        words[0] = "1"
    for stop in ("SUITE", "STE", "FLOOR", "FL"):
        if stop in words[1:]:
            words = words[:words.index(stop)]
    if not (len(words) > 1 and words[0].isdigit() and _words(city) and state
            and re.fullmatch(r"[0-9]{5}(?:-[0-9]{4})?", zip_code or "")):
        return None
    return tuple(aliases.get(word, word) for word in words), tuple(_words(city)), state.upper(), zip_code[:5]


def business_address(sec):
    address = sec["addresses"]["business"]
    if address.get("isForeignLocation"):
        return None
    street = address.get("street1") or ""
    second = address.get("street2") or ""
    # EDGAR sometimes puts the building name first, e.g. Two Newton Place.
    # Never substitute a suite, PO box, mailing address or conflicting street.
    if (re.fullmatch(r"[A-Z][A-Z .'-]{1,70} (?:PLACE|PLAZA|TOWER|CENTER|BUILDING)", street.strip(), re.I)
            and re.fullmatch(r"\d+ [A-Z0-9 .'-]+ (?:STREET|ST|ROAD|RD|AVENUE|AVE|BOULEVARD|BLVD|DRIVE|DR)"
                             r"(?:,? (?:STE|SUITE|FLOOR) [A-Z0-9-]+)?", second.strip(), re.I)):
        street = second
    return _address(street, address.get("city"), address.get("stateOrCountry"), address.get("zipCode"))


def same_office(office, profile):
    place = profile["location"]
    return (office is not None and place["country_code"] == "USA"
            and office == _address(place["address_line1"], place["city_name"], place["state_code"], place["zip"]))


def sole_parent(profile, uei, name):
    return {(p.get("parent_uei"), _legal_name(p.get("parent_name") or ""))
            for p in profile["parents"]} == {(uei, name)}


def roots(sec, get, *, award_type="contracts"):
    """Use a reviewed UEI or require the same legal name and U.S. street address."""
    cik = str(sec["cik"]).zfill(10)
    if cik in REVIEWED_ROOTS:
        return list(REVIEWED_ROOTS[cik])
    name = _legal_name(sec["name"])
    group = GROUPS.get(cik)
    if group:
        if name != _legal_name(group.issuer):
            raise ValueError("SEC issuer no longer matches the reviewed group")
        for entity in group.recipients:
            if not PROFILE.fullmatch(entity.profile) or not UEI.fullmatch(entity.uei):
                raise ValueError("Invalid reviewed recipient")
            profile = get(f"recipient/{entity.profile}/")
            if (profile["recipient_id"] != entity.profile or profile["uei"] != entity.uei
                    or _legal_name(profile["name"]) != _legal_name(entity.name)):
                raise ValueError("Federal recipient identity changed")
            if entity.parent_uei:
                parent = entity.name if entity.parent_uei == entity.uei else group.issuer
                if (profile.get("parent_uei") != entity.parent_uei
                        or _legal_name(profile.get("parent_name") or "") != _legal_name(parent)):
                    raise ValueError("Federal recipient parent changed")
                if (group.verify_subsidiaries or name == _legal_name(entity.name)) and not sole_parent(
                        profile, entity.parent_uei, _legal_name(parent)):
                    raise ValueError("Competing federal recipient parents")
        return group.roots
    office = business_address(sec)
    search = " ".join(name[:-1] if len(name) > 1 and name[-1] in {"CORP", "INC", "CO", "LTD", "PLC", "LLC"} else name)
    if not office or not search:
        return []
    found = set()
    for page in range(1, 5):
        reply = get("recipient/", {"keyword": search, "award_type": award_type, "page": page, "limit": 100,
                                    "sort": "name", "order": "asc"})
        for candidate in reply["results"]:
            uei, identifier = candidate["uei"], candidate["id"]
            if (not uei or not UEI.fullmatch(uei) or not PROFILE.fullmatch(identifier)
                    or uei in found or _legal_name(candidate["name"] or "") != name):
                continue
            profile = get(f"recipient/{identifier}/")
            if award_type == "all" and (profile["recipient_id"] != identifier or profile.get("parent_uei") != uei
                                         or _legal_name(profile.get("parent_name") or "") != name
                                         or not sole_parent(profile, uei, name)):
                continue
            if profile["uei"] == uei and _legal_name(profile["name"]) == name and same_office(office, profile):
                found.add(uei)
        if reply["page_metadata"]["hasNext"] is False:
            return sorted(found)
    # There could be additional matches. Leave the issuer unavailable.
    raise ValueError("Federal recipient discovery was incomplete")


def filters_for(uei, start, end, date_type="date_signed"):
    return {"recipient_search_text": [uei], "award_type_codes": ["A", "B", "C", "D"],
            "time_period": [{"start_date": start, "end_date": end, "date_type": date_type}]}


def award_count(filters, get):
    count = get("search/spending_by_award_count/", {"filters": filters, "spending_level": "awards"})
    expected = count["results"]["contracts"]
    if count["spending_level"] != "awards" or type(expected) is not int or expected < 0:
        raise ValueError("Invalid federal award count")
    return expected


def issuer_names(sec, through):
    """Names of the same legal issuer, never a subsidiary or an acquired brand."""
    names = {_legal_name(sec["name"]): [(SINCE, through)]}
    for record in sec.get("formerNames", []):
        start, end = day(record["from"][:10]), day(record["to"][:10])
        key = _legal_name(record["name"])
        if key and start < end and start <= through and end >= SINCE and key != _legal_name(sec["name"]):
            names.setdefault(key, []).append((start, end))
    return names


def awards(roots, through, get, *, load_page=None, group=None, start=SINCE, changes=False, direct=False,
           names=None):
    """Sum unique new prime awards; verify each returned recipient against the federal hierarchy."""
    events = {}
    excluded = set()
    if not 1 <= len(roots) <= 12 or not all(UEI.fullmatch(uei) for uei in roots):
        raise ValueError("Unverified federal recipient")
    if group:
        reviewed = {entity.uei: _legal_name(entity.name) for entity in group.recipients}
        if set(roots) != reviewed.keys():
            raise ValueError("Incomplete reviewed recipient list")
        allowed = set(reviewed.values()) | {_legal_name(name) for name in group.subsidiaries}
    for root in roots:
        children = [] if direct else get(f"recipient/children/{root}/?year=all")
        if not isinstance(children, list):
            raise ValueError("Invalid federal recipient hierarchy")
        scope = {root: reviewed[root] if group else None}
        for child in children:
            uei = child["uei"]
            if not uei or not UEI.fullmatch(uei) or uei == root:
                continue
            # The all-years hierarchy contains former subsidiaries as well.
            # For reviewed groups require the same legal entity on the award.
            name = _legal_name(child["name"]) if group else None
            if group and (name not in allowed or (uei in reviewed and name != reviewed[uei])):
                continue
            if scope.setdefault(uei, name) != name:
                raise ValueError("Ambiguous federal recipient")
        filters = filters_for(root, start, through, "last_modified_date" if changes else "date_signed")
        fields = FIELDS + ["Last Modified Date"] if changes else FIELDS
        payload = {"filters": filters, "fields": fields, "limit": PAGE_SIZE, "sort": "Award Amount", "order": "desc",
                   "spending_level": "awards", "subawards": False}
        seen = set()
        expected = None
        for page in range(1, MAX_EVENTS // PAGE_SIZE + 1):
            request = {**payload, "page": page}
            if load_page is None:
                reply = get("search/spending_by_award/", request)
            else:
                reply = load_page(root, request)
            meta, rows = reply["page_metadata"], reply["results"]
            if (reply["spending_level"] != "awards" or meta["page"] != page or type(meta["hasNext"]) is not bool
                    or not isinstance(rows, list) or len(rows) > PAGE_SIZE or (meta["hasNext"] and len(rows) != PAGE_SIZE)):
                raise ValueError("Invalid federal awards page")
            if page == 1 and meta["hasNext"]:
                # Avoid downloading hundreds of thousands of records only to
                # discard the whole issuer at the publication limit.
                expected = award_count(filters, get)
                if expected <= len(rows):
                    raise ValueError("Invalid federal award count")
                if expected > MAX_EVENTS:
                    raise AwardLimit("Federal awards exceed refresh capacity")
            for row in rows:
                uei = row["Recipient UEI"]
                signed = day(row["Base Obligation Date"])
                identifier = row["generated_internal_id"]
                matched_date = signed
                if changes:
                    modified = row["Last Modified Date"]
                    if not isinstance(modified, str) or not re.fullmatch(
                            r"[0-9-]{10}(?: (?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:[.][0-9]+)?)?", modified):
                        raise ValueError("Invalid award modification date")
                    matched_date = day(modified[:10])
                if not start <= matched_date <= through or identifier in seen:
                    raise ValueError("Award outside verified federal scope")
                seen.add(identifier)
                if (uei not in scope or (group and _legal_name(row["Recipient Name"]) != scope[uei])
                        or (names is not None and not any(first <= signed <= last for first, last
                                                         in names.get(_legal_name(row["Recipient Name"]), ())))):
                    # The search index also matches historic parent fields. A returned
                    # recipient must be in the independently verified UEI scope.
                    excluded.add(identifier)
                    continue
                amount = row["Award Amount"]
                if type(amount) is int:
                    amount = str(amount)
                elif isinstance(amount, Decimal):
                    amount = format(amount, "f")
                elif not isinstance(amount, str):
                    raise ValueError("Missing federal obligation")
                amount = decimal(amount, signed=True)
                event = {"id": identifier, "number": row["Award ID"], "date": signed, "amount_usd": format(amount, "f"),
                         "agency": row["Awarding Agency"] or "", "recipient": row["Recipient Name"], "uei": uei}
                if events.setdefault(identifier, event) != event:
                    raise ValueError("Inconsistent copies of federal award")
                if len(events) > MAX_EVENTS:
                    raise ValueError("Federal awards exceed refresh capacity")
            if not meta["hasNext"]:
                if expected is not None and len(seen) != expected:
                    raise ValueError("Incomplete federal award search")
                break
            last_id = meta["last_record_unique_id"]
            last_sort = meta["last_record_sort_value"]
            if (type(last_id) is not int or last_id <= 0 or not re.fullmatch(r"-?[0-9]+", last_sort)
                    or (last_id, last_sort) == (payload.get("last_record_unique_id"), payload.get("last_record_sort_value"))):
                raise ValueError("Invalid federal award cursor")
            payload.update(last_record_unique_id=last_id, last_record_sort_value=last_sort)
        else:
            raise ValueError("Federal awards exceed refresh capacity")
    return list(events.values()), len(excluded - events.keys())
