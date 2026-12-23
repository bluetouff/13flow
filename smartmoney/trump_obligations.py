"""Reconcile federal actions with award snapshots. All public reads stay local."""
from __future__ import annotations

import re
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, localcontext
from enum import Enum
from pathlib import Path

from . import trump_evidence as evidence
from .confluence_cache import read_cache, snapshot_stamp

FILE = "trump-obligations-v1.json"
MAX_ACTIONS = 5000
MOD = re.compile(r"[A-Z0-9._-]{1,60}")


class Reason(Enum):
    """Stable names for the private collector. Never include upstream values."""
    AWARD_NUMBER = "Numéro de contrat incompatible avec la recherche"
    AWARD_ID = "Identifiant du contrat mal formé"
    NUMBER_MISSING = "Numéro de contrat absent de la transaction"
    NUMBER_MISMATCH = "Numéro différent de celui du contrat"
    RECIPIENT_MISSING = "Identifiant du bénéficiaire absent"
    RECIPIENT = "Identifiant du bénéficiaire différent de celui du contrat"
    RECIPIENT_UNCONFIRMED = "Historique insuffisant pour confirmer l’identifiant du bénéficiaire"
    TRANSACTION_ID = "Identifiant de transaction absent ou incompatible"
    EMPTY_SEARCH = "Recherche groupée sans résultat"
    NO_MATCH = "Aucun identifiant correspondant dans la recherche groupée"
    NO_ACTIONS = "Aucune transaction pour cet identifiant exact"
    TOO_MANY = "Historique au-delà de la limite de transactions"
    ROW = "Structure de transaction invalide"
    DATE = "Date de transaction absente ou invalide"
    BEFORE_SIGNING = "Transaction antérieure à la signature"
    AFTER_CUTOFF = "Transaction postérieure à la date du relevé"
    OUT_OF_ORDER = "Transactions dans un ordre incohérent"
    ORIGINAL_DATE = "Date de la transaction initiale différente de la signature"
    NO_ORIGINAL = "Transaction initiale absente ou mal placée"
    MULTIPLE_ORIGINALS = "Plusieurs transactions initiales"
    SPLIT_UNCONFIRMED = "Décomposition des transactions non confirmée par la recherche par contrat"
    MODIFICATION = "Numéro d’avenant absent ou invalide"
    DUPLICATE = "Numéro d’avenant répété"
    AMOUNT = "Montant de transaction absent ou invalide"
    PRECISION = "Montant non exprimable au centime"
    TOTAL = "Somme des engagements différente du montant du contrat"


class Rejected(ValueError):
    def __init__(self, reason: Reason):
        self.reason = reason
        super().__init__("Unverified award history")


def verify(event, through, actions):
    """Require one original action, dated amendments and the exact net obligation."""
    if not isinstance(actions, list):
        raise Rejected(Reason.ROW)
    if not actions:
        raise Rejected(Reason.NO_ACTIONS)
    if len(actions) > MAX_ACTIONS:
        raise Rejected(Reason.TOO_MANY)
    seen = set()
    with localcontext() as ctx:
        ctx.prec = 60
        total = Decimal(0)
        for i, action in enumerate(actions):
            if not isinstance(action, list) or len(action) != 3:
                raise Rejected(Reason.ROW)
            day, mod, value = action
            if not isinstance(mod, str) or not MOD.fullmatch(mod):
                raise Rejected(Reason.MODIFICATION)
            if not i and mod.strip("0"):
                raise Rejected(Reason.NO_ORIGINAL)
            if i and not mod.strip("0"):
                raise Rejected(Reason.MULTIPLE_ORIGINALS)
            if mod in seen:
                raise Rejected(Reason.DUPLICATE)
            try:
                evidence.day(day)
            except ValueError:
                raise Rejected(Reason.DATE) from None
            if day < event["date"]:
                raise Rejected(Reason.BEFORE_SIGNING)
            if day > through:
                raise Rejected(Reason.AFTER_CUTOFF)
            if not i and day != event["date"]:
                raise Rejected(Reason.ORIGINAL_DATE)
            if i and day < actions[i - 1][0]:
                raise Rejected(Reason.OUT_OF_ORDER)
            try:
                usd = evidence.decimal(value, signed=True)
            except ValueError:
                raise Rejected(Reason.AMOUNT) from None
            if usd != usd.quantize(Decimal("0.01")):
                raise Rejected(Reason.PRECISION)
            seen.add(mod)
            total += usd
        if total != Decimal(event["amount_usd"]):
            raise Rejected(Reason.TOTAL)
    return actions


def source_key(issuer):
    source = issuer["contracts"]
    return evidence.seal([issuer["cik"], source["through"], source["events"]])["sha256"]


def load(path, stamp, issuers, panel, today, *, preserve=False):
    snapshot = read_cache(path, stamp=stamp)
    body = snapshot["data"]
    if (snapshot != evidence.seal(body) or set(body) != {"input_sha256", "periods", "as_of", "issuers"}
            or not isinstance(body["issuers"], dict) or len(body["issuers"]) > evidence.LIMIT
            or evidence.day(body["as_of"]) > today):
        raise ValueError("Invalid obligation snapshot")
    if body["input_sha256"] != panel["input_sha256"] or body["periods"] != panel["periods"]:
        if preserve and body["issuers"]:
            raise ValueError("Existing histories belong to another source snapshot")
        return {}
    histories = {}
    for ticker, doc in body["issuers"].items():
        issuer = issuers.get(ticker)
        source = issuer and issuer["contracts"]
        if not source or "ledger" in source or doc["source"] != source_key(issuer):
            if preserve:
                raise ValueError("Cannot replace unverified existing histories")
            continue
        events = {e["id"]: e for e in source["events"]}
        if not source["through"] <= body["as_of"] or not isinstance(doc["awards"], dict):
            raise ValueError("Unverified award coverage")
        histories[ticker] = {key: verify(events[key], source["through"], actions)
                             for key, actions in doc["awards"].items()}
    return histories


def read(directory, cached, issuers, panel, today, evidence_stamp):
    path = Path(directory) / FILE
    try:
        stamp = snapshot_stamp(path)
        key = stamp, evidence_stamp, panel["input_sha256"], tuple(panel["periods"]), today, tuple(issuers)
        histories = cached("trump_obligations", lambda: load(path, stamp, issuers, panel, today),
                           version=key, immutable_snapshot=True)
        return histories, stamp
    except (OSError, KeyError, TypeError, ValueError, AttributeError, ArithmeticError, RecursionError):
        return {}, None


def at(actions, cutoff):
    return sum((Decimal(v) for day, _, v in actions if day <= cutoff), Decimal(0))


def summary(source, start, end, revised, history):
    """Follow only awards signed in this period, including signed deobligations."""
    with localcontext() as ctx:
        ctx.prec = 60
        count = verified = 0
        initial = close = Decimal(0)
        if "ledger" in source:
            count = sum(n for d, n in source["ledger"]["days"].items() if start <= d <= end)
        else:
            for event in source["events"]:
                if start <= event["date"] <= end:
                    count += 1
                    actions = history.get(event["id"])
                    if actions:
                        verified += 1
                        initial += Decimal(actions[0][2])
                        close += at(actions, end)
        complete = verified == count
        return {"end": end, "through": source["through"], "count": count, "verified": verified,
                "initial_usd": format(initial, "f") if complete else None,
                "close_usd": format(close, "f") if complete else None,
                "revised_usd": format(revised, "f"),
                "later_usd": format(revised - close, "f") if complete else None}


def detail(event, actions, through, purchase=None):
    if not actions:
        return None
    signed = date.fromisoformat(event["date"])
    month = ((signed.month - 1) // 3 + 1) * 3
    cutoff = date(signed.year, month, monthrange(signed.year, month)[1])
    if purchase:
        anchor = date.fromisoformat(purchase)
        cutoff = anchor + timedelta(days=7 if signed > anchor else -1 if signed < anchor else 0)
    end = cutoff.isoformat()
    with localcontext() as ctx:
        ctx.prec = 60
        close = at(actions, end) if end <= through else None
        return {"initial_usd": actions[0][2], "through": through, "end": end,
                "close_usd": format(close, "f") if close is not None else None,
                "later_usd": format(Decimal(event["amount_usd"]) - close, "f") if close is not None else None,
                "amendments": len(actions) - 1,
                "recent": [{"date": d, "mod": m, "amount_usd": v} for d, m, v in actions[1:][-10:]]}
