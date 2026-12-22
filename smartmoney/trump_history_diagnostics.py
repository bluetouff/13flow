"""Private, read-only accounting of missing USAspending histories."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from . import trump_evidence as evidence, trump_obligations as history
from . import trump_obligations_refresh as worker, trump_spending_pause as pause
from .confluence_cache import read_cache, snapshot_stamp

WINDOWS = ("±7 j", "trimestre", "semaines témoins")


def _stamp(path):
    try:
        return snapshot_stamp(path)
    except FileNotFoundError:
        return None


def _status(until, record, now):
    # A newer rejection by an older collector may have no corresponding reason.
    if record and (until == record[0] or (until is None and record[0] <= now)):
        code = record[1]
        label = f"{code} · {history.Reason[code].value}"
    elif until is not None:
        label = "Rejet antérieur, motif non enregistré"
    elif record:
        label = "Échéance de report incohérente, à vérifier"
    else:
        label = "Sans trace de rejet"
    if until is not None and until > now:
        end = datetime.fromtimestamp(until, timezone.utc)
        label += f" · report actif jusqu’au {end:%Y-%m-%d %H:%M:%S} UTC"
    return label


def diagnose(directory, clock, *, details=False):
    root = Path(directory)
    work = root / "trump-evidence"
    source, saved = root / evidence.FILE, root / history.FILE
    waits, reasons, provider = work / worker.DEFERRED, work / worker.REJECTIONS, work / pause.FILE
    stamps = {p: _stamp(p) for p in (source, saved, waits, reasons, provider)}
    today = clock.date().isoformat()
    now = clock.timestamp()
    doc = read_cache(source, stamp=stamps[source])
    panel = doc["data"]
    issuers = evidence.validate(doc, panel["input_sha256"], panel["periods"], today)
    histories = history.load(saved, stamps[saved], issuers, panel, today) if stamps[saved] else {}
    deadlines = worker._deferred(waits, -1)  # Include expired legacy entries still on disk.
    records = worker._rejections(reasons)
    notice = "État de la pause globale inconnu"
    if stamps[provider]:
        until = pause.read(provider, stamps[provider])["until"]
        notice = pause.notice(until) if until > now else "Aucune pause globale active enregistrée"
    total = 0
    groups = Counter()
    rows = []
    for (priority, ticker), events in worker._targets(issuers, panel):
        total += len(events)
        for event in events:
            if event["id"] in histories.get(ticker, {}):
                continue
            token = worker._retry_key(issuers[ticker], event)
            label = _status(deadlines.get(token), records.get(token), now)
            window = WINDOWS[priority]
            groups[ticker, window, event["date"][:4], label] += 1
            if details:
                rows.append(f'{ticker} · {window} · {event["date"]} · {event["id"]} · {label}')
    if any(_stamp(path) != stamp for path, stamp in stamps.items()):
        raise ValueError("Snapshots changed during diagnosis")
    missing = sum(groups.values())
    return [notice, f"Historiques vérifiés {total - missing}/{total} · manquants {missing}",
            *(f"{n} · " + " · ".join(key) for key, n in groups.most_common()), *rows]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=Path("/var/lib/13flow"))
    parser.add_argument("--details", action="store_true", help="Afficher les identifiants des contrats manquants")
    args = parser.parse_args(argv)
    try:
        lines = diagnose(args.directory, datetime.now(timezone.utc), details=args.details)
    except (OSError, ValueError, LookupError, TypeError, ArithmeticError, AttributeError, RecursionError):
        raise SystemExit("Diagnostic interrompu. Relevés absents, modifiés ou invalides.") from None
    print("\n".join(lines))


if __name__ == "__main__":
    main()
