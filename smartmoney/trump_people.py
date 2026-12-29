"""Reviewed reporting people. Associations refer to the sources on each filer card.

A blank CIK stays visible for review and MUST NOT result in name-based collection.
The same individual may be associated with multiple filers or their parent group.
"""
from dataclasses import dataclass


@dataclass(frozen=True)
class Person:
    name: str
    cik: str | None
    funds: tuple[str, ...]
    fr: str
    en: str


PEOPLE = (
    Person("Jared Kushner", "0002031474", ("0002059583",), "Fondateur", "Founder"),
    Person("Josh Kushner", "0001844181", ("0001765681",), "Fondateur", "Founder"),
    Person("Mohammed ben Salmane", None, ("0001767640",), "Président", "Chair"),
    Person("Yasir Al-Rumayyan", "0001775176", ("0001767640",), "Gouverneur", "Governor"),
    Person("Turqi Alnowaiser", "0001873801", ("0001767640",), "Gouverneur adjoint", "Deputy governor"),
    Person("Egon Durban", "0001651403", ("0001418226",), "Dirigeant", "Executive"),
    Person("Mohamed Hassan Alsuwaidi", None, ("0002056786",), "Président exécutif", "Executive chair"),
    Person("Khalifa Al Suwaidi", None, ("0002056786",), "Associé dirigeant", "Managing partner"),
    Person("Bruce Flatt", "0001504711", ("0001001085",), "Directeur général", "CEO"),
    Person("Brandon Lutnick", "0002048880", ("0001024896",), "Président", "Chair"),
    Person("William Ferri", "0001502501", ("0001710477",), "Gestion d’actifs du groupe", "Group asset management"),
    Person("Walter Karle", None, ("0001710477",), "Conformité", "Compliance"),
    Person("John Brim", None, ("0001893134",), "Président et directeur des investissements", "President and CIO"),
    Person("Frank Bruno", "0001728693", ("0001525907",), "Dirigeant", "Executive"),
    Person("Marc Rowan", "0001032681", ("0001449434",), "Directeur général du groupe", "Group CEO"),
    Person("Miles Stephens", "0001763996", ("0000757657",), "Codirigeant", "Co-head"),
    Person("John Stephens", "0001764037", ("0000757657",), "Codirigeant", "Co-head"),
    Person("Marc Ganzi", "0001817264", ("0001679688",), "Directeur général", "CEO"),
    Person("Anthony Scaramucci", "0001555327", ("0001639668",), "Fondateur", "Founder"),
    Person("Marc Lisker", "0001761864", ("0001105497",), "Dirigeant", "Executive"),
    Person("Byron Trott", "0001472182", ("0001514334", "0001510974"), "Codirigeant du groupe", "Group co-CEO"),
    Person("Gregg Lemkau", "0001846894", ("0001514334", "0001510974"), "Codirigeant du groupe", "Group co-CEO"),
    Person("David Solomon", "0001693709", ("0000886982",), "PDG", "Chair and CEO"),
    Person("Andrew Schlossberg", "0001661103", ("0000914208",), "Directeur général", "CEO"),
    Person("Sander Gerber", "0001416593", ("0001393825",), "Directeur général", "CEO"),
    Person("Stephen Schwarzman", "0001070844", ("0001393818",), "PDG", "Chair and CEO"),
    Person("Larry Fink", "0001059245", ("0002012383",), "PDG", "Chair and CEO"),
    Person("Jamie Dimon", "0001195345", ("0000019617",), "PDG", "Chair and CEO"),
    Person("Marc Andreessen", "0001160077", ("0001540358", "0002009275"), "Cofondateur du groupe", "Group co-founder"),
    Person("Phil Hathaway", None, ("0001540358",), "Directeur des opérations", "COO"),
    Person("Michel Del Buono", None, ("0002009275",), "Directeur des investissements", "CIO"),
    Person("Matt Huang", None, ("0001911136",), "Associé dirigeant", "Managing partner"),
    Person("Fred Ehrsam", "0001851442", ("0001911136",), "Cofondateur", "Co-founder"),
    Person("Peter Thiel", "0001211060", ("0001562087", "0002106825"), "Capital personnel et associé", "Personal capital and partner"),
    Person("McLean Crichton", None, ("0001562087",), "Conformité", "Compliance"),
    Person("Ted Leonsis", "0001452645", ("0001816374",), "Cofondateur", "Co-founder"),
    Person("Matthew Cole", "0002084252", ("0001954109",), "Directeur général", "CEO"),
    Person("John Paulson", "0001394923", ("0001035674",), "Actionnaire de contrôle", "Controlling shareholder"),
    Person("Jeff Yass", None, ("0001446194",), "Cofondateur", "Co-founder"),
    Person("Robin Vince", "0001825740", ("0001390777",), "PDG", "Chair and CEO"),
    Person("Vlad Tenev", "0001871006", ("0001783879",), "Directeur général", "CEO"),
    Person("Mark Angelo", "0001271848", ("0001838613",), "Président", "President"),
    Person("Omar Aguilar", None, ("0000884546",), "Directeur général de la filiale", "Subsidiary CEO"),
    Person("Rick Wurster", "0001889263", ("0000884546",), "Directeur général du groupe", "Group CEO"),
    Person("Khaldoon Al Mubarak", None, ("0001704268",), "Dirigeant du groupe", "Group executive"),
    Person("Carlos Obeid", "0001966902", ("0001704268",), "Directeur financier du groupe", "Group CFO"),
    # Historical associations only. Do not query Form 4 by name or by manager CIK.
    Person("Justin Muzinich", None, ("0001618824",), "Ancien président", "Former president"),
    Person("Randal Quarles", None, ("0001763409", "0001527166"), "Cofondateur de Cynosure, ancien associé de Carlyle",
           "Cynosure co-founder, former Carlyle partner"),
    Person("Richard Staropoli", None, ("0001380393",), "Ancien responsable de la sécurité informatique", "Former CISO"),
    Person("Abigail Johnson", None, ("0000315066",), "Liste de 2020 · Fidelity", "2020 roster · Fidelity"),
    Person("Barry Sternlicht", None, ("0001388788",), "Liste de 2020 · Starwood", "2020 roster · Starwood"),
    Person("Robert Smith", None, ("0001569532",), "Liste de 2020 · Vista", "2020 roster · Vista"),
    Person("Doug Leone", None, ("0001607841",), "Liste de 2020 · Sequoia", "2020 roster · Sequoia"),
)

OWNERS = {person.cik: person for person in PEOPLE if person.cik}
