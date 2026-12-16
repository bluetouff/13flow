#!/bin/bash
# First load or manual retry. Never start the daily 13F ingestion service.
set -euo pipefail
cd /opt/13flow
echo "Collecte des Form 4 nominatifs uniquement. Les documents validés seront réutilisés."
systemd-run --wait --collect --unit=13flow-form4-owners \
  --uid=flowingest --gid=flowapp --working-directory=/opt/13flow \
  -p EnvironmentFile=/etc/13flow/13flow.env \
  -p EnvironmentFile=/etc/13flow/13flow-confluence-worker.env \
  -p NoNewPrivileges=yes -p PrivateTmp=yes -p ProtectSystem=strict \
  -p ReadWritePaths=/var/lib/13flow -p ReadOnlyPaths=/var/lib/13flow/13flow.db \
  /opt/13flow/.venv/bin/python -B -m smartmoney.trump_form4

# Check what a reader actually sees, including the snapshot timestamp.
runuser -u flowapp -- curl -qfsS --proto '=https' --max-time 20 --max-filesize 32000000 \
  'https://13flow.eu/fr/trump?level=people' |
  grep -F 'data-activity="people" data-panel="ready"' >/dev/null
runuser -u flowapp -- curl -qfsS --proto '=https' --max-time 20 --max-filesize 32000000 \
  'https://13flow.eu/api/trump?level=people' |
  runuser -u flowapp -- .venv/bin/python -B -c '
import json, sys
from smartmoney.trump_form4 import people_activity
expected = people_activity("/var/lib/13flow", lambda name, load, **kw: load())
if not expected or json.load(sys.stdin) != json.loads(json.dumps(expected)):
    raise SystemExit("Les Form 4 publiés ne correspondent pas au dernier relevé.")
print("Form 4 vérifiés en HTTPS.", expected["checked"], "personnes,", expected["matched"], "dépôts.")
'
