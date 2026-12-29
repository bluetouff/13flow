"""First code-only cockpit release. Run as the reader under the Zen launcher locks."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys


def verify(path, expected):
    if len(expected) != 45 or path.is_symlink() or not path.is_file():
        raise SystemExit("Intégration des 45 déclarants non confirmée. Déploiement annulé.")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        present = {row[0] for row in db.execute("SELECT DISTINCT cik FROM filings")}
    count = len(expected.intersection(present))
    if count != len(expected):
        raise SystemExit(f"Dépôts 13F présents pour {count}/{len(expected)} déclarants. Déploiement annulé.")
    print(f"{count}/{len(expected)} déclarants présents dans la base 13F en lecture seule.")


if __name__ == "__main__":
    # Import the already installed registry, never the incoming one.
    sys.path.insert(0, "/opt/13flow")
    from smartmoney import registry

    expected = getattr(registry, "TRUMP_CIKS", frozenset())
    verify(Path("/var/lib/13flow/13flow.db"), expected)
