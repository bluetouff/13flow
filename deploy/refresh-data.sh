#!/usr/bin/env bash
# Refresh the 13FLOW database from SEC EDGAR, then make it a self-contained snapshot
# the read-only web workers can serve. Run as the INGEST user (write access to the DB),
# NOT as the web user. Wire to a systemd timer or cron (see install guide).
set -euo pipefail

APP_DIR=${APP_DIR:-/opt/13flow}
DB=${SMARTMONEY_DB:-/var/lib/13flow/13flow.db}
VENV=${VENV:-$APP_DIR/.venv}
# EDGAR requires a User-Agent with a contact email, or it returns 403.
export SEC_UA=${SEC_UA:-"13FLOW/1.0 you@example.com"}
# Caches go next to the DB (writable by the ingest user), never in the read-only install dir.
export SMARTMONEY_CACHE_DIR=${SMARTMONEY_CACHE_DIR:-$(dirname "$DB")}
export MAXQ=${MAXQ:-2}   # daily refresh: newest filings only, keep EDGAR volume low
export FORCE=${FORCE:-0} # FORCE=1 re-fetches/replaces stored filings after data fixes
export REPORT_DATE=${REPORT_DATE:-}
export SMARTMONEY_EDGAR_RATE_PER_SEC=${SMARTMONEY_EDGAR_RATE_PER_SEC:-1.0}
export SMARTMONEY_SYNC_SLEEP_SEC=${SMARTMONEY_SYNC_SLEEP_SEC:-30}
export SKIP_CONFLUENCE=${SKIP_CONFLUENCE:-0}
force_arg=""
[[ "$FORCE" == "1" || "$FORCE" == "true" || "$FORCE" == "yes" ]] && force_arg="--force"
report_arg=""
[[ -n "$REPORT_DATE" ]] && report_arg="--report-date $REPORT_DATE"

cd "$APP_DIR"

# Serialize SEC collectors. A Confluence slice yields within 50 minutes; allow
# it to finish before the daily 13F job, without running both request streams.
ingest_lock="$(dirname "$DB")/edgar-ingest.lock"
[[ ! -L "$ingest_lock" ]] || exit 3
exec 9>>"$ingest_lock"
flock --wait 3300 9

# The cumulative index covers missed runs. Full scans remain explicit repairs.
sync_mode=--sync-changed
if [[ -n "$force_arg" || -n "$report_arg" || ! -s "$DB" ]]; then
  sync_mode=--sync-all
fi
"$VENV/bin/python" run.py --db "$DB" "$sync_mode" --enrich ${MAXQ:+--max-quarters $MAXQ} \
  $force_arg $report_arg

# Store.close already checkpoints before Watch publishes the read model.
# A redundant chmod changes ctime and invalidates that model in every worker.
"$VENV/bin/python" - "$DB" <<'PY'
import os, sqlite3, stat, sys
from contextlib import closing
from pathlib import Path
from smartmoney.db import finish_snapshot
from smartmoney.public_projection import publish_optional

db = Path(sys.argv[1])
# A previous run may have committed but missed the journal transition.
# Use mode=rw so a missing database is never silently recreated.
with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=rw", uri=True)) as c:
    finish_snapshot(c)
if stat.S_IMODE(db.stat().st_mode) != 0o640:
    db.chmod(0o640)
# Reuse the published file when valid, or repair it after the final DB changes.
publish_optional(db, os.environ["SMARTMONEY_CACHE_DIR"])
PY
flock --unlock 9

# Precompute the Confluence screen (13F accumulation x live Form 4) into cache JSON so the
# public tier serves it instantly and never hits EDGAR per request.
if [[ "$SKIP_CONFLUENCE" == "1" || "$SKIP_CONFLUENCE" == "true" || "$SKIP_CONFLUENCE" == "yes" ]]; then
  echo "  (inline confluence skipped; handled by 13flow-confluence.service when installed)"
else
  if "$VENV/bin/python" run.py --db "$DB" --confluence --confluence-budget-seconds 3000; then
    chmod 640 "$SMARTMONEY_CACHE_DIR"/confluence-*.json 2>/dev/null || true
  else
    status=$?
    if [[ "$status" == "75" ]]; then
      echo "  (confluence work slice saved; resume with the Confluence service)"
      exit 75
    fi
    echo "  (confluence precompute failed; previous caches preserved)" >&2
    exit 1
  fi
fi
# Separate owner feed, with its own attempt at the shared SEC lock. Never
# invalidate a successful 13F refresh when the optional feed is unavailable.
if ! SMARTMONEY_DB="$DB" "$VENV/bin/python" -m smartmoney.trump_form4; then
  echo "  (reporting-owner Form 4 refresh deferred; previous snapshot retained)" >&2
fi
# Optional reference only. A matching quarter reuses the saved index offline.
if ! SMARTMONEY_DB="$DB" "$VENV/bin/python" -m smartmoney.trump_sectors; then
  echo "  (sector reference deferred; holdings and Watch unchanged)" >&2
fi
# The annual reader takes the shared SEC lock itself and saves each issuer
# atomically. At 200 symbols per run, ~4,900 symbols fit in 25 successful
# batches, leaving room for the seven-day cooldown before snapshots expire.
if [[ "$sync_mode" == "--sync-changed" ]]; then
  if ! "$VENV/bin/python" -m smartmoney.annual_financials_refresh --db "$DB" --limit 200; then
    echo "  (annual filing refresh incomplete; completed issuers retained)" >&2
  fi
fi
echo "refresh complete: $DB"
