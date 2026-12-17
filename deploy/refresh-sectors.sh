#!/bin/bash
# First load or retry. This job only reads the panel and SEC reference data.
set -euo pipefail
cd /opt/13flow
systemd-run --wait --collect --unit=13flow-trump-sectors \
  --uid=flowingest --gid=flowapp --working-directory=/opt/13flow \
  -p EnvironmentFile=/etc/13flow/13flow.env \
  -p EnvironmentFile=/etc/13flow/13flow-confluence-worker.env \
  -p NoNewPrivileges=yes -p PrivateTmp=yes -p ProtectSystem=strict \
  -p ReadWritePaths=/var/lib/13flow \
  -p 'ReadOnlyPaths=/var/lib/13flow/13flow.db /var/lib/13flow/watch-v1.db' \
  /opt/13flow/.venv/bin/python -B -m smartmoney.trump_sectors

runuser -u flowapp -- curl -qfsS --proto '=https' --max-time 20 --max-filesize 2000000 \
  'https://13flow.eu/api/trump' |
  runuser -u flowapp -- .venv/bin/python -B -c '
import json, sys
from smartmoney.trump import compare, read_panel
from smartmoney.trump_sectors import reference

def uncached(name, load, **kwargs):
    return load()

data = json.load(sys.stdin)
panel = read_panel("/var/lib/13flow", "/var/lib/13flow/13flow.db", uncached)
lookup = panel and reference("/var/lib/13flow", panel["periods"][0], uncached)
if not lookup or data != compare(panel, reference=lookup) or not data["sectors"]["classified"]:
    raise SystemExit("Classification publique non vérifiée.")
sectors = data["sectors"]
print("Classification vérifiée en HTTPS.", sectors["classified"], "titres classés,",
      sectors["funds"], "parts de fonds,", sectors["unknown"], "non classés.")
'
