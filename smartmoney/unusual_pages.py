"""Bounded read-only lookups. A failed or outdated companion never alters stock data."""
from contextlib import closing
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3

from .annual_financials import SYMBOL, calendar_day
from .confluence_cache import database_stamp
from .form4_insights import _sec
from .relative_profiles import _digest, read_profiles
from .unusual_activity import _balance
from .unusual_refresh import DIRECTIONS, VERSION, _open

PATHS = {"fr": "/fr/ruptures", "en": "/unusual-activity"}
FILTERS = {
    "funds": DIRECTIONS,
    "insiders": ("quiet", "reversal", "record", "repeat", "history_review"),
    "filers": ("match", "many", "indirect", "direct", "plan"),
}
VIEWS = {"funds": "funds", "insiders": "people", "filers": "owners"}
LIMIT = 25
LABELS = {
    "return": ("Retour", "Return"), "first": ("Première apparition", "First appearance"),
    "short": ("Historique court", "Short history"), "faster": ("Accélération", "Acceleration"),
    "build": ("Hausses successives", "Consecutive increases"), "exit_long": ("Sortie après 4 T ou plus", "Exit after 4+ quarters"),
    "trim": ("Allégement", "Reduction"), "exit": ("Sortie", "Exit"), "add": ("Renforcement", "Increase"),
    "record": ("Nouveau maximum", "New high"), "reversal": ("Vente puis achat", "Seller to buyer"),
    "repeat": ("Achat répété", "Repeat buyer"), "quiet": ("Aucun achat antérieur repéré", "No earlier buy found"),
    "history_review": ("Historique incomplet", "Incomplete history"), "review": ("À vérifier", "Needs review"),
    "match": ("Même déclarant 13F", "Same 13F filer"), "many": ("Dépôts multiples", "Multiple filings"),
    "indirect": ("Indirect", "Indirect"), "direct": ("Direct", "Direct"),
    "plan": ("Plan signalé", "Flagged plan"), "pending": ("Données indisponibles", "Data unavailable"),
    "checked": ("Aucun achat retenu", "No eligible purchase"),
    "none": ("Aucun mouvement retenu", "No qualifying change"), "identity": ("Identité incertaine", "Uncertain identity"),
    "director": ("Administrateur", "Director"), "officer": ("Direction", "Officer"), "holder": ("Actionnaire", "Holder"),
    "ceo": ("Direction générale", "CEO"), "cfo": ("Direction financière", "CFO"), "coo": ("Direction des opérations", "COO"),
    "vp": ("Vice-présidence", "VP"), "funds": ("Fonds", "Funds"), "insiders": ("Insiders", "Insiders"),
    "filers": ("Déclarants", "Filers"), "all": ("Tout le périmètre", "Full universe"),
}


def _line(row, dates):
    symbol, cik, kind, amounts, manager, docs = row
    points = []
    for day, shares, filing in zip(dates, json.loads(amounts), json.loads(docs), strict=True):
        point = dict(day=day, shares=shares)
        if filing:
            point.update(url=_sec(cik, filing[0]), filed=filing[1])
        points.append(point)
    if len(points) != 6:
        raise ValueError("Invalid history")
    return dict(symbol=symbol, kind=kind, manager=manager, cik=cik, points=points)


def _indirect_total(filings):
    """A short run of distinct, reconciled purchases for one reporting CIK."""
    if not 2 <= len(filings) <= 5 or len({f["accession"] for f in filings}) != len(filings):
        return None
    accounts, lots = set(), []
    for f in filings:
        if (not f["indirect"] or f["plan"] or f.get("review") or f["side"] != "P"
                or len(f["lots"]) != 1 or Decimal(f["lots"][0][1]) != f["qty"]):
            return None
        account = f["lots"][0][3]
        if not f.get("vehicle") and account != "Business":
            return None
        accounts.add((f["owner"], f.get("vehicle"), account))
        lots.extend(f["lots"])
    if len(accounts) != 1 or len({lot[0] for lot in lots}) != len(lots) or not _balance(lots):
        return None
    return sum(f["qty"] for f in filings)


def _groups(raw):
    groups = json.loads(raw or "[]")
    for g in groups:
        ev = g.get("personal")
        for f in g["filings"]:
            f["url"] = _sec(g["issuer"], f["accession"], f["document"])
            f["days"] = list(dict.fromkeys(lot[0] for lot in f["lots"]))
            if ev and ev["accession"] == f["accession"]:
                ev["filing"] = f
        if ev:
            for link in ev["prior"]["links"]:
                link["url"] = _sec(g["issuer"], link["accession"])
            if ev["pct"] is not None:
                ev["pct"] = Decimal(ev["pct"])
        vehicles = {f.get("vehicle") for f in g["filings"]}
        g["vehicle"] = next(iter(vehicles)) if len(vehicles) == 1 else ""
        if len(groups) == 1 and not g.get("match"):
            g["indirect_total"] = _indirect_total(g["filings"])
    return groups


def _company(con, symbol, dates, earliest, full, selected, page=1):
    row = con.execute("SELECT name,cusip,status,checked,buyers FROM companies WHERE symbol=?", (symbol,)).fetchone()
    if not row:
        return None
    name, code, status, checked, raw = row
    if not checked or checked < earliest:
        checked, status, raw = None, "pending", None
    if not code:
        status = "identity"
    counts = dict(con.execute("SELECT kind,count FROM highlights WHERE view='funds' AND symbol=?", (symbol,)))
    items = con.execute("""
        SELECT p.symbol,p.cik,p.kind,p.series,m.name,m.docs FROM positions p JOIN managers m USING(cik)
        WHERE p.symbol=? ORDER BY p.cik=? DESC,
        (p.kind='return' AND json_extract(p.series,'$[3]')=json_extract(p.series,'$[5]')) DESC,
        CASE kind WHEN 'return' THEN 0 WHEN 'faster' THEN 1 WHEN 'exit_long' THEN 2
                  WHEN 'first' THEN 3 WHEN 'build' THEN 4 ELSE 5 END, strength DESC, p.cik
        LIMIT ? OFFSET ?""", (symbol, selected, 50 if full else 1, (page-1)*50))
    moves = [_line(r, dates) for r in items]
    groups = _groups(raw)
    people = [g for g in groups if g.get("personal") and g["personal"]["kind"] != "review"]
    people.sort(key=lambda g: (g["owner"] == selected, g["personal"]["pct"] or 0), reverse=True)
    groups.sort(key=lambda g: (g["owner"] == selected, bool(g["match"]), len(g["filings"])), reverse=True)
    return dict(name=name, symbol=symbol, code=code, status=status, checked=checked, groups=groups,
                people=people, total=sum(counts.values()), pages=(sum(counts.values())+49)//50, counts=counts, moves=moves,
                forms=sum(len(g["filings"]) for g in groups), quarter=dates[-1])


def _totals(con, earliest):
    result = dict(con.execute("""
        SELECT kind,sum(count) FROM highlights h JOIN companies c USING(symbol)
        WHERE h.view='funds' OR c.checked>=? GROUP BY kind""", (earliest,)))
    scope, checked, ambiguous = con.execute("""
        SELECT count(*),sum(status='checked' AND checked>=?),sum(cusip IS NULL)
        FROM companies""", (earliest,)).fetchone()
    result.update(scope=scope, checked=checked or 0, ambiguous=ambiguous or 0)
    for view, n in con.execute("""
        SELECT view,count(DISTINCT symbol) FROM highlights JOIN companies USING(symbol)
        WHERE view='funds' OR checked>=? GROUP BY view""", (earliest,)):
        result[view] = n
    return result


def _list(con, view, kind, query, page, earliest):
    # All request parameters are bound. The same selection drives the label, link and count.
    name = VIEWS[view]
    pattern = query.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    common = """
        FROM companies c
        LEFT JOIN highlights h ON c.symbol=h.symbol AND h.view=?
            AND (h.view='funds' OR c.checked>=?) AND (? IN ('','all') OR h.kind=?)
        WHERE (?='all' OR h.kind IS NOT NULL)
        AND (?='' OR c.symbol LIKE ? ESCAPE '!' OR c.name LIKE ? ESCAPE '!' OR h.label LIKE ? ESCAPE '!')
    """
    args = (name, earliest, kind, kind, kind, query, *(["%" + pattern + "%"] * 3))
    total, = con.execute("SELECT count(DISTINCT c.symbol)" + common, args).fetchone()
    rows = con.execute("""
        WITH choices AS (SELECT c.symbol,c.name,c.status,c.checked,h.label,h.kind,h.count,h.rank,h.owner,
          row_number() OVER (PARTITION BY c.symbol ORDER BY
          CASE h.kind WHEN 'return' THEN 0 WHEN 'match' THEN 0 WHEN 'many' THEN 1
            WHEN 'faster' THEN 1 WHEN 'exit_long' THEN 2 ELSE 3 END,
          h.rank DESC,h.kind) AS choice
        """ + common + """)
        SELECT symbol,name,label,kind,count,rank,owner,checked FROM choices WHERE choice=1
        ORDER BY symbol=? COLLATE NOCASE DESC,
          CASE kind WHEN 'match' THEN 0 WHEN 'return' THEN 0 WHEN 'many' THEN 1
               WHEN 'faster' THEN 1 WHEN 'exit_long' THEN 2 WHEN 'short' THEN 5 ELSE 3 END,
          CASE WHEN ?='people' THEN rank ELSE count END DESC,rank DESC,symbol
        LIMIT ? OFFSET ?""", (*args, query, name, LIMIT, (page-1)*LIMIT))
    return dict(rows=[dict(r) for r in rows], total=total, pages=(total+LIMIT-1)//LIMIT)


def _lead(con, view, dates, earliest):
    if view == "funds":
        # The exact prior share count makes the difference between two and six quarters visible.
        candidate = con.execute("""
            SELECT p.symbol,p.cik FROM positions p JOIN companies c USING(symbol)
            WHERE p.kind='return' AND json_extract(p.series,'$[3]')=json_extract(p.series,'$[5]')
            ORDER BY (c.buyers!='[]' AND c.checked>=?) DESC,
                     json_extract(p.series,'$[5]') DESC,p.symbol,p.cik LIMIT 1""", (earliest,)).fetchone()
    else:
        candidate = con.execute("""
            SELECT h.symbol,h.owner FROM highlights h JOIN companies c USING(symbol)
            WHERE h.view=? AND c.checked>=? AND
              ((h.view='owners' AND h.kind IN ('match','many')) OR
               (h.view='people' AND h.rank>0 AND h.kind!='history_review'))
            ORDER BY (h.kind='match') DESC,h.rank DESC,h.symbol LIMIT 1""",
            (VIEWS[view], earliest)).fetchone()
    if candidate:
        return _company(con, candidate[0], dates, earliest, False, candidate[1])
    return None


def read(cache, db, today, *, symbol=None, full=False, selected="", view="funds", kind="", query="", page=1):
    """Refuse cross-revision joins, stale snapshots and untrusted links. No network or cache writes."""
    if symbol and not SYMBOL.fullmatch(symbol):
        return None
    try:
        profiles = read_profiles(cache, db, today)
        if not profiles:
            return None
        with closing(_open(cache)) as con:
            con.row_factory = sqlite3.Row
            con.execute("BEGIN")
            row = con.execute("SELECT * FROM metadata WHERE id=1").fetchone()
            if (not row or row["version"] != VERSION or row["market"] != profiles["market"]
                    or row["revision"] != profiles["key"] or not 0 <= (today-calendar_day(row["day"])).days <= 5):
                return None
            dates = json.loads(row["periods"])
            if dates[-2:] != profiles["quarters"]:
                return None
            earliest = (today-timedelta(days=5)).isoformat()
            if symbol:
                result = _company(con, symbol, dates, earliest, full, selected, page)
            else:
                result = dict(day=row["day"], dates=dates, profiles=row["profiles"], totals=_totals(con, earliest),
                              lead=_lead(con, view, dates, earliest),
                              **_list(con, view, kind, query, page, earliest))
        return result if _digest(database_stamp(Path(db))) == profiles["market"] else None
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError):
        return None


def presentation(lang):
    """Common labels and numeric display for the directory and stocks."""
    fr = lang == "fr"

    def number(x, places=None):
        value = Decimal(str(x))
        text = format(value, f",.{places}f" if places is not None else ",f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text.replace(",", " ").replace(".", ",") if fr else text

    def day(d):
        parsed = calendar_day(d)
        return parsed.strftime("%d/%m/%Y" if fr else "%b %d, %Y")

    def pct(x):
        if x is None:
            return "Base nulle" if fr else "Zero base"
        value = Decimal(str(x))
        if 0 < value < Decimal("0.01"):
            return "< 0,01 %" if fr else "< 0.01%"
        return "+" + number(value, 2 if value < 10 else 1) + (" %" if fr else "%")

    return dict(fr=fr, root=PATHS[lang], stocks="/fr/stocks/" if fr else "/stocks/",
                label=lambda key: LABELS[key][0 if fr else 1], num=number, day=day, pct=pct,
                qtr=lambda d: ("T" if fr else "Q") + str(calendar_day(d).month//3) + " " + d[2:4])


def directory(cache, db, demo, today, lang, args):
    from urllib.parse import urlencode
    from flask import abort, render_template

    view = args.get("view", "funds")
    kind = args.get("filter", "")
    search = args.get("q", "").strip()
    symbol = args.get("symbol", "").strip().upper()
    selected = args.get("owner", "")
    page = args.get("page", "1")
    if (set(args) - {"view", "filter", "q", "page", "symbol", "owner"}
            or any(len(args.getlist(key)) != 1 for key in args)
            or view not in FILTERS or kind not in ("", "all", *FILTERS[view])
            or not page.isascii() or not page.isdigit() or not 1 <= len(page) <= 4 or int(page) < 1
            or len(search) > 80 or not search.isprintable()
            or symbol and (not SYMBOL.fullmatch(symbol) or not any(c.isalnum() for c in symbol))
            or selected and (not symbol or len(selected) != 10 or not selected.isascii() or not selected.isdigit())):
        abort(400)
    page = int(page)
    data = None if demo else read(cache, db, today, symbol=symbol, selected=selected, full=True,
                                  view=view, kind=kind, query=search, page=page)
    if symbol and not data:
        abort(404)
    if data and page > max(1, data["pages"]):
        abort(404)

    def path(**values):
        params = urlencode({key: value for key, value in values.items() if value})
        return PATHS[lang] + ("?" + params if params else "")

    suffix = "?" + urlencode(args.to_dict()) if args else ""
    paths = {l: p + suffix for l, p in PATHS.items()}
    title = "Ruptures d’habitude" if lang == "fr" else "Unusual activity"
    body = render_template("unusual-activity.html", ua=presentation(lang), data=data, title=title,
                           symbol=symbol, selected=selected, view=view, kind=kind, search=search, page=page,
                           options=FILTERS[view], link=path)
    return (symbol + " · " if symbol else "") + title, body, paths
