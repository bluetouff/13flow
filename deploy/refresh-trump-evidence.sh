#!/bin/bash
# Run after the coordinated code deployment. Never start the 13F or Confluence jobs.
set -euo pipefail
history_args=()
if [[ $# == 4 && $2 == --history-only && $3 == --min-reused-histories && $4 =~ ^[0-9]{1,8}$ ]]; then
  history_args=("$3" "$4")
  set -- "$1" "$2"
fi
[[ $# -ge 1 && $# -le 2 && $1 =~ ^[a-f0-9]{40}$ && ( $# == 1 || $2 == --capital-only || $2 == --priority-only || $2 == --retry-deferred || $2 == --review-recipients || $2 == --contracts-only || $2 == --score-only || $2 == --score-sec || $2 == --history-only ) ]] || {
  echo "Usage : refresh-trump-evidence.sh SHA [--capital-only | --priority-only | --retry-deferred | --review-recipients | --contracts-only | --score-only | --score-sec | --history-only [--min-reused-histories N]]" >&2
  exit 2
}
cd /opt/13flow
source=all
slices=3
runtime=55min
if [[ ${2:-} == --capital-only ]]; then
  source=capital
  slices=1
  runtime=20min
  echo "1789 Capital. Contrats directs USAspending uniquement, sans collecte SEC."
elif [[ ${2:-} == --priority-only ]]; then
  source=priority
  echo "Achats de dirigeants. Recherche des contrats pour les sociétés en attente d’un premier contrôle."
elif [[ ${2:-} == --retry-deferred ]]; then
  source=deferred
  slices=1
  runtime=20min
  echo "Reprise manuelle pour une seule société différée, sous réserve du délai de pause."
elif [[ ${2:-} == --review-recipients ]]; then
  source=recipients
  slices=1
  runtime=20min
  echo "Contrôle manuel du bénéficiaire d’une seule société avec achats, sous réserve du délai de pause."
elif [[ ${2:-} == --history-only ]]; then
  source=history
  slices=12
  runtime=210min
  echo "Historique USAspending des contrats déjà identifiés. Aucun téléchargement 13F ou Form 4."
elif [[ ${2:-} == --contracts-only ]]; then
  source=contracts
  slices=12
  runtime=210min
  echo "Contrats fédéraux du top 100. Reprise depuis les relevés validés, sans collecte Form 4."
elif [[ ${2:-} == --score-only || ${2:-} == --score-sec ]]; then
  source=context
  if [[ $2 == --score-sec ]]; then
    source=context-sec
    echo "Chiffres d’affaires manquants via SEC EDGAR uniquement, sans appel à Massive."
  fi
  slices=1
  runtime=20min
  echo "Score croisé. Relecture locale des Form 4 et contrôle des revenus annuels. Aucun téléchargement 13F, Form 4 ou contrats."
else
  echo "Contrats fédéraux et Form 4 du top 100. Reprise depuis les relevés validés."
fi
echo "Suivi dans un autre terminal avec sudo journalctl -fu 13flow-trump-evidence.service"
systemd-run --wait --collect --unit=13flow-trump-evidence \
  --uid=flowingest --gid=flowapp --working-directory=/opt/13flow \
  -p EnvironmentFile=/etc/13flow/13flow.env \
  -p EnvironmentFile=/etc/13flow/13flow-confluence-worker.env \
  -p NoNewPrivileges=yes -p PrivateTmp=yes -p ProtectSystem=strict -p ProtectHome=yes \
  -p Nice=10 -p "RuntimeMaxSec=$runtime" -p ReadWritePaths=/var/lib/13flow \
  -p 'ReadOnlyPaths=/var/lib/13flow/13flow.db /var/lib/13flow/watch-v1.db' \
  /opt/13flow/.venv/bin/python -uB -m smartmoney.trump_evidence_refresh --expected-sha "$1" --slices "$slices" --source "$source" ${history_args[@]+"${history_args[@]}"}

# Test the public route with the web reader's permissions, outside the ingestion lock.
runuser -u flowapp -- .venv/bin/python -B - "$@" <<'PY'
import json
import subprocess
import sys
from datetime import datetime, timezone
from urllib.parse import urlencode

from smartmoney.trump import build_comparison, read_panel
from smartmoney.trump_evidence import SOURCES, view
from smartmoney.trump_sectors import reference


def fetch(path, *, origin="https://13flow.eu"):
    url = origin + path
    return subprocess.check_output(["curl", "-qfsS", "--proto", "=https", "--max-time", "25",
                                    "--max-filesize", "5000000", url])


def uncached(name, build, **kw):
    return build()


root = "/var/lib/13flow"
capital_only = sys.argv[2:] == ["--capital-only"]
if capital_only:
    from smartmoney.trump_capital import view as capital_view
    expected = capital_view(root)
    if not expected["contracts"] or json.loads(fetch("/api/trump?level=capital")) != expected:
        sys.exit("Contrats 1789 non validés en HTTPS.")
    print("1789 Capital ·", expected["contracts"]["count"], "contrats vérifiés en HTTPS.")
panel = read_panel(root, root + "/13flow.db", uncached)
if not panel:
    sys.exit("Comparaison 13F indisponible.")
lookup = reference(root, panel["periods"][0], uncached)
ranking = build_comparison({**panel, "weights": {}}, "others", lookup)
today = datetime.now(timezone.utc).date().isoformat()
cache = {}


def cached(name, build, **kw):
    if name not in cache:
        cache[name] = build()
    return cache[name]


def check(symbol="", timeline="all"):
    path = "/api/trump?level=divergences"
    if symbol:
        path += "&" + urlencode({"q": symbol, "timeline": timeline})
    expected = view(root, cached, panel, ranking, symbol, 1, today, timeline=timeline, market_path=root + "/13flow.db")
    if json.loads(fetch(path)) != expected:
        sys.exit("Divergences publiées différentes du relevé local.")
    return expected


report = check()
if not report["total"] or b'id="divergences" data-panel="ready"' not in fetch("/fr/trump?level=divergences"):
    sys.exit("Classement du cockpit indisponible.")
rows = list(report["rows"])
for page in range(2, report["pages"] + 1):
    rows.extend(view(root, cached, panel, ranking, "", page, today, market_path=root + "/13flow.db")["rows"])
history_only = sys.argv[2:] == ["--history-only"]
score_only = history_only or sys.argv[2:] in (["--score-only"], ["--score-sec"])
if score_only:
    from smartmoney.trump_anomaly import read
    from smartmoney.trump_evidence import LIMIT
    scoring = read(root, uncached, panel, ranking, LIMIT, None)
    expected = view(root, cached, panel, ranking, "", 1, today, scoring=scoring, sort="cross", market_path=root + "/13flow.db")
    coverage = expected["cross_coverage"]
    if (json.loads(fetch("/api/trump?level=divergences&sort=cross")) != expected
            or (not history_only and coverage["as_of"] != today) or not coverage["available"]):
        sys.exit("Score croisé indisponible ou différent du calcul local. Vérifier la couverture.")
    if history_only:
        history = expected["history_coverage"]
        print(f'Engagements à la clôture · {history["verified"]}/{history["count"]} contrats du trimestre.')
        if history["count"] and not history["verified"]:
            sys.exit("Aucun engagement du trimestre reconstitué.")
        if not any(row["purchases"]["status"] == "checked" for row in rows):
            sys.exit("Aucun relevé Form 4 conservé.")
    print(f'Score croisé · {coverage["available"]} titres dont {coverage["exact"]} scores complets, '
          f'{coverage["revenue"]} chiffres d’affaires vérifiés.')
targeted = sys.argv[2:] in (["--priority-only"], ["--retry-deferred"], ["--review-recipients"])
if targeted:
    buyers = [r for r in rows if r["purchases"].get("count")]
    covered = [r for r in buyers if r["contracts"]["status"] == "checked"]
    missing = [r for r in buyers if r not in covered]
    for row in buyers:
        check(row["ticker"], "contracts")
    print(f"Contrats vérifiés pour {len(covered)} des {len(buyers)} titres avec achat.")
    for reason, label in ((None, "Non traités"), ("collection", "Collecte différée"),
                          ("recipient", "Bénéficiaire à confirmer")):
        names = [r["ticker"] for r in missing if r["contracts"].get("review") == reason]
        if names:
            print(label, "·", ", ".join(names))
for key, label in zip(() if score_only or capital_only else SOURCES, ("Contrats", "Form 4")):
    if targeted and key == "contracts":
        continue
    if key == "purchases" and (targeted or sys.argv[2:] == ["--contracts-only"]):
        retained = [row for row in rows if row[key]["status"] == "checked"]
        if not retained:
            sys.exit("Aucun relevé Form 4 conservé. Contrôler le cache.")
        check(next((row for row in retained if row[key]["count"]), retained[0])["ticker"], key)
        print(f'Form 4 · {len(retained)}/{len(rows)} titres couverts, sans nouvelle collecte.')
        continue
    verified = [row for row in rows if row[key].get("through") == today]
    if not verified:
        sys.exit(label + " sans relevé vérifié du jour. Contrôler le journal de collecte.")
    example = next((row for row in verified if row[key]["amount_usd"] is not None), None)
    if example:
        check(example["ticker"], key)
    print(f"{label} · {len(verified)}/{len(rows)} titres vérifiés jusqu'au {today}, "
          f'{report["coverage"][key]["with_events"]} titres avec événements au total.')

incomplete = []
if sys.argv[2:] == ["--contracts-only"]:
    targets = {"CAH": "0000721371", "PRIM": "0001361538", "RYZ": "0001481582"}
    for row in rows:
        ticker = row["ticker"]
        if ticker not in targets:
            continue
        contracts = row["contracts"]
        if row["issuer_cik"] != targets[ticker] or contracts.get("through") != today:
            incomplete.append(ticker)
            continue
        detail = check(ticker, "contracts")
        if contracts["count"] and not detail["events"]:
            sys.exit("Chronologie des contrats incomplète.")
        print(f'{ticker} · {contracts["count"]} marchés vérifiés au {today}.')

journal = json.loads(fetch("/api/events/filings?limit=1"))
watch = json.loads(fetch("/api/watch/v2/panel"))
log = json.loads(fetch("/confluence.json", origin="https://l0g.fr"))
feed = log["filingEvents"]
if (journal["producer_revision"] != sys.argv[1] or journal["status"] != "ok" or feed["status"] != "ok"
        or watch["schema"] != "13flow/watch-panel/v2" or type(journal["head"]) is not int or journal["head"] <= 0
        or not journal["stream_id"] or type(feed["cursor"]) is not int or type(watch["head"]) is not int
        or not journal["stream_id"] == watch["stream"] == feed["streamId"]
        or not journal["head"] == watch["head"] == feed["cursor"]
        or watch["observed"] != report["observed"]):
    sys.exit("Version, panel Watch ou journaux 13FLOW et l0g non alignés. Contrôler les flux.")
print("Divergences vérifiées en HTTPS. Journal 13FLOW, Watch et l0g alignés à", journal["head"])
if feed.get("producerRevision") != sys.argv[1]:
    print("l0g signale encore une autre révision du producteur.", file=sys.stderr)
if log.get("sourceStatus") != "ok" or log.get("fallbackUsed") is not False or not log.get("items"):
    print("Attention, agrégat Confluence l0g dégradé malgré les journaux alignés.", file=sys.stderr)
if incomplete:
    sys.exit("Relevé des contrats à vérifier pour " + ", ".join(incomplete) + ". Consulter le journal de collecte.")
PY
