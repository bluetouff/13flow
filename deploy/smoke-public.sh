#!/usr/bin/env bash
# Public production/staging smoke test for 13FLOW.
#
# This is the crawler-visible truth gate. It does not call EDGAR and does not
# need secrets. It fails if production falls back to demo/sample UI, exposes
# auth/checkout copy in the open build, breaks live metadata, or loses MCP.
#
# Usage:
#   ./deploy/smoke-public.sh
#   SITE=https://staging.13flow.eu ./deploy/smoke-public.sh
#   EXPECTED_SHA=<git-sha> ./deploy/smoke-public.sh
set -uo pipefail

SITE=${SITE:-https://13flow.eu}
HTTP_SITE=${HTTP_SITE:-http://13flow.eu}
EXPECTED_SHA=${EXPECTED_SHA:-}
REQUIRE_MCP=${REQUIRE_MCP:-1}
SMOKE_TIMING=${SMOKE_TIMING:-1}
SMOKE_SLOW_SECONDS=${SMOKE_SLOW_SECONDS:-2}
output_check="$(dirname -- "${BASH_SOURCE[0]}")/check_public_output.py"

tmpdir=$(mktemp -d)
cleanup() { rm -rf "$tmpdir"; }
trap cleanup EXIT

fail=0
smoke_start_tick=$(date +%s)
smoke_last_tick=$smoke_start_tick
smoke_check_count=0
smoke_slow_labels=()
smoke_slow_durations=()
say(){ printf '%-58s %s\n' "$1" "$2"; }
record_check_timing(){
  [[ "$SMOKE_TIMING" == "1" ]] || return 0
  local label=$1 now delta
  now=$(date +%s)
  delta=$((now - smoke_last_tick))
  smoke_last_tick=$now
  smoke_check_count=$((smoke_check_count + 1))
  if (( delta >= SMOKE_SLOW_SECONDS )); then
    smoke_slow_labels+=("$label")
    smoke_slow_durations+=("$delta")
  fi
}
ok(){ record_check_timing "$1"; say "$1" "OK"; }
bad(){ record_check_timing "$1"; say "$1" "FAIL - $2"; fail=1; }
print_timing_summary(){
  [[ "$SMOKE_TIMING" == "1" ]] || return 0
  local total now i
  now=$(date +%s)
  total=$((now - smoke_start_tick))
  echo
  echo "PUBLIC SMOKE TIMING: total=${total}s checks=${smoke_check_count} slow_threshold=${SMOKE_SLOW_SECONDS}s"
  if ((${#smoke_slow_labels[@]})); then
    echo "PUBLIC SMOKE SLOW CHECKS:"
    for i in "${!smoke_slow_labels[@]}"; do
      printf '  %4ss  %s\n' "${smoke_slow_durations[$i]}" "${smoke_slow_labels[$i]}"
    done
  fi
}

fetch() {
  local path=$1 out=$2
  curl -fsS --max-time 20 "$SITE$path" -o "$out"
}

only_theme_local_storage() {
  python3 -I "$output_check" --check-local-storage "$1"
}

redirects_to() {
  local label=$1 path=$2 target=$3
  local headers code location
  headers=$(curl -sS -D - -o /dev/null --max-time 15 "$SITE$path" || true)
  code=$(printf '%s\n' "$headers" | awk 'NR==1{print $2}')
  location=$(printf '%s\n' "$headers" | awk 'tolower($1)=="location:"{print $2; exit}' | tr -d '\r')
  if [[ "$code" =~ ^30 && "$location" == "$target" ]]; then
    ok "$label"
  else
    bad "$label" "got code=${code:-none}, expected 30x -> $target"
  fi
}

json_check() {
  local label=$1 file=$2 code=$3
  python3 - "$file" "$code" <<'PY'
import json, sys
path, code = sys.argv[1], sys.argv[2]
with open(path, "r", encoding="utf-8") as fh:
    data = json.load(fh)
env = {"data": data, "ok": True, "msg": ""}
exec(code, env, env)
if not env.get("ok"):
    raise SystemExit("json check failed")
PY
  local rc=$?
  [[ $rc -eq 0 ]] && ok "$label" || bad "$label" "invalid JSON contract"
}

contains_none() {
  local label=$1 file=$2
  shift 2
  local hit=""
  for needle in "$@"; do
    if grep -Fq "$needle" "$file"; then
      hit=$needle
      break
    fi
  done
  [[ -z "$hit" ]] && ok "$label" || bad "$label" "forbidden text found: $hit"
}

has_retired_19_offer_copy() {
  local file=$1 needle
  for needle in \
    '$19/month' '$19 / month' '$19 public' '$19 offer' '$19 plan' \
    '$19 trust layer' 'What $19 means' 'if $19 is too high' 'offer is $19'; do
    grep -Fiq "$needle" "$file" && return 0
  done
  return 1
}

code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 15 "$HTTP_SITE/" || echo 000)
[[ "$code" =~ ^30 ]] && ok "http redirects to https ($code)" || bad "http redirects to https" "got $code"

root="$tmpdir/root.html"
if fetch "/" "$root"; then
  ok "root html fetch"
  contains_none "root has no demo/auth/checkout copy" "$root" \
    "SAMPLE DATA" "Sign in" "Upgrade to Pro" "Continue to checkout" "€12" 'data-view="alerts"'
  grep -Fq "Live data status: LIVE EDGAR." "$root" \
    && ok "root crawler live proof" \
    || bad "root crawler live proof" "missing LIVE EDGAR marker"
else
  bad "root html fetch" "curl failed"
fi

legacy_forbidden=(
  "SAMPLE DATA"
  "Sign in"
  "Upgrade to Pro"
  "Continue to checkout"
  "€12"
  "fonts.googleapis.com"
  "fonts.gstatic.com"
  "aucun compte"
  "aucun cookie"
  "pas de compte"
  "pas de cookie"
  "dur à truquer"
  "signal rare"
)

for path in /faq /legal; do
  out="$tmpdir/${path//\//_}.html"
  if fetch "$path" "$out"; then
    ok "$path fetch"
    contains_none "$path has no legacy/legal contradiction" "$out" "${legacy_forbidden[@]}"
  else
    bad "$path fetch" "curl failed"
  fi
done

redirects_to "legacy /dashboard.html redirects app" "/dashboard.html" "/app"
redirects_to "canonical /confluence opens app Confluence" "/confluence" "/app#confluence"
redirects_to "legacy /faq.html redirects canonical" "/faq.html" "/faq"
redirects_to "legacy /mentions-legales redirects canonical" "/mentions-legales" "/legal"
redirects_to "legacy /mentions-legales.html redirects canonical" "/mentions-legales.html" "/legal"

status_page="$tmpdir/status.html"
if fetch "/status" "$status_page"; then
  grep -q "Evidence status" "$status_page" \
    && grep -q "/api/live-status" "$status_page" \
    && grep -q "/api/product-status" "$status_page" \
    && grep -q "Publishable as full validation" "$status_page" \
    && ok "/status evidence page" \
    || bad "/status evidence page" "missing public evidence copy"
  contains_none "/status has no legacy/auth/checkout copy" "$status_page" "${legacy_forbidden[@]}"
else
  bad "/status evidence page" "curl failed"
fi

coverage_page="$tmpdir/coverage.html"
if fetch "/coverage" "$coverage_page"; then
  grep -q "Trusted Fund Coverage" "$coverage_page" \
    && grep -q "Signal Eligibility Rule" "$coverage_page" \
    && grep -q "Excluded Funds" "$coverage_page" \
    && grep -q "Trusted Sample" "$coverage_page" \
    && grep -q "automated_fail_closed" "$coverage_page" \
    && grep -q "/api/data-quality" "$coverage_page" \
    && grep -q "/methodology" "$coverage_page" \
    && grep -q "not a performance claim" "$coverage_page" \
    && ok "/coverage quality page" \
    || bad "/coverage quality page" "missing coverage quality contract"
  contains_none "/coverage has no legacy/auth/checkout copy" "$coverage_page" "${legacy_forbidden[@]}"
else
  bad "/coverage quality page" "curl failed"
fi

security_page="$tmpdir/security.html"
if fetch "/security" "$security_page"; then
  grep -q "Research Surface Security" "$security_page" \
    && grep -q "Machine-readable security posture" "$security_page" \
    && ! grep -q "Operator Checks" "$security_page" \
    && grep -q "Non-Claims" "$security_page" \
    && grep -q "tokens_echoed:false" "$security_page" \
    && grep -q "secrets_in_payloads:false" "$security_page" \
    && grep -q "third-party penetration test" "$security_page" \
    && ok "/security posture page" \
    || bad "/security posture page" "missing security posture contract"
  contains_none "/security has no legacy/auth/checkout copy" "$security_page" "${legacy_forbidden[@]}"
else
  bad "/security posture page" "curl failed"
fi

pilot_page="$tmpdir/pilot.html"
if fetch "/pilot" "$pilot_page"; then
  grep -q "Operator Review Intake" "$pilot_page" \
    && grep -q "Operator Note Template" "$pilot_page" \
    && grep -q "Required Fields" "$pilot_page" \
    && grep -q "public_form_submission=false" "$pilot_page" \
    && grep -q "server_side_pii_storage=false" "$pilot_page" \
    && grep -q "/api/pilot-intake" "$pilot_page" \
    && grep -q "/api/pilot-intake.md" "$pilot_page" \
    && ok "/pilot intake page" \
    || bad "/pilot intake page" "missing pilot intake contract"
  contains_none "/pilot has no legacy/auth/checkout copy" "$pilot_page" "${legacy_forbidden[@]}"
else
  bad "/pilot intake page" "curl failed"
fi

pilot_request_page="$tmpdir/pilot-request.html"
if fetch "/pilot/request" "$pilot_request_page"; then
  grep -q "Assisted Operator Request" "$pilot_request_page" \
    && grep -q "data-pilot-request-app" "$pilot_request_page" \
    && grep -q "/api/pilot-request-assist" "$pilot_request_page" \
    && grep -q "server_side_pii_storage:false" "$pilot_request_page" \
    && grep -q "public_submission_endpoint:none" "$pilot_request_page" \
    && grep -q "navigator.clipboard.writeText" "$pilot_request_page" \
    && only_theme_local_storage "$pilot_request_page" \
    && ! grep -qi "sessionStorage" "$pilot_request_page" \
    && ok "/pilot/request assisted page" \
    || bad "/pilot/request assisted page" "missing assisted request contract"
  contains_none "/pilot/request has no legacy/auth/checkout copy" "$pilot_request_page" "${legacy_forbidden[@]}"
else
  bad "/pilot/request assisted page" "curl failed"
fi

readiness_page="$tmpdir/readiness.html"
if fetch "/readiness" "$readiness_page"; then
  grep -q "Readiness Checklist" "$readiness_page" \
    && grep -q "Public Checks" "$readiness_page" \
    && grep -q "/api/research-readiness" "$readiness_page" \
    && ! grep -q "/api/pro/v1/admin/" "$readiness_page" \
    && ! grep -q "/pro/admin" "$readiness_page" \
    && grep -q "validated alpha" "$readiness_page" \
    && ok "/readiness evidence page" \
    || bad "/readiness evidence page" "missing research readiness copy"
  contains_none "/readiness has no legacy/auth/checkout copy" "$readiness_page" "${legacy_forbidden[@]}"
else
  bad "/readiness evidence page" "curl failed"
fi

buyer_pack_page="$tmpdir/buyer-pack.html"
if fetch "/buyer-pack" "$buyer_pack_page"; then
  grep -q "13FLOW Research Review Pack" "$buyer_pack_page" \
    && grep -q "Proof Points" "$buyer_pack_page" \
    && grep -q "Research Checklist" "$buyer_pack_page" \
    && grep -q "Research Questions" "$buyer_pack_page" \
    && grep -q "Terms Boundary" "$buyer_pack_page" \
    && grep -q "/api/buyer-pack" "$buyer_pack_page" \
    && grep -q "/api/buyer-pack.md" "$buyer_pack_page" \
    && grep -q "/buyer-pack/print" "$buyer_pack_page" \
    && grep -q "/pilot" "$buyer_pack_page" \
    && grep -q "/security" "$buyer_pack_page" \
    && ! grep -q "/pro/onboarding" "$buyer_pack_page" \
    && grep -q "not a performance claim" "$buyer_pack_page" \
    && ok "/buyer-pack review page" \
    || bad "/buyer-pack review page" "missing research pack contract"
  contains_none "/buyer-pack has no legacy/auth/checkout copy" "$buyer_pack_page" "${legacy_forbidden[@]}"
else
  bad "/buyer-pack review page" "curl failed"
fi

buyer_pack_print="$tmpdir/buyer-pack-print.html"
if fetch "/buyer-pack/print" "$buyer_pack_print"; then
  grep -q "13FLOW Research Review Pack" "$buyer_pack_print" \
    && grep -q "PDF-ready printable view" "$buyer_pack_print" \
    && grep -q "Review Scope" "$buyer_pack_print" \
    && grep -q "Terms Boundary" "$buyer_pack_print" \
    && grep -q "/api/buyer-pack.md" "$buyer_pack_print" \
    && grep -q "not investment advice" "$buyer_pack_print" \
    && ok "/buyer-pack printable page" \
    || bad "/buyer-pack printable page" "missing printable buyer pack contract"
  contains_none "/buyer-pack printable has no legacy/auth/checkout copy" "$buyer_pack_print" "${legacy_forbidden[@]}"
else
  bad "/buyer-pack printable page" "curl failed"
fi

buyer_pack_md="$tmpdir/buyer-pack.md"
if fetch "/api/buyer-pack.md" "$buyer_pack_md"; then
  grep -q "# 13FLOW Research Review Pack" "$buyer_pack_md" \
    && grep -q "## Proof Points" "$buyer_pack_md" \
    && grep -q "## Evidence Links" "$buyer_pack_md" \
    && grep -q "/coverage" "$buyer_pack_md" \
    && grep -q "not investment advice" "$buyer_pack_md" \
    && ok "/api/buyer-pack.md export" \
    || bad "/api/buyer-pack.md export" "missing markdown research pack contract"
else
  bad "/api/buyer-pack.md export" "curl failed"
fi

validation_page="$tmpdir/validation.html"
if fetch "/validation" "$validation_page"; then
  grep -q "Current Confluence evidence pack" "$validation_page" \
    && grep -q "Mechanical Evidence" "$validation_page" \
    && grep -q "Descriptive Metrics" "$validation_page" \
    && grep -q "Public validation claim" "$validation_page" \
    && grep -q "It does not prove validated alpha" "$validation_page" \
    && ok "/validation evidence page" \
    || bad "/validation evidence page" "missing validation boundary copy"
  contains_none "/validation has no legacy/auth/checkout copy" "$validation_page" "${legacy_forbidden[@]}"
else
  bad "/validation evidence page" "curl failed"
fi

for path in /methodology /methodology/app /methodology/mcp; do
  out="$tmpdir/${path//\//_}.html"
  if fetch "$path" "$out"; then
    ok "$path fetch"
    contains_none "$path has no legacy/auth/checkout copy" "$out" "${legacy_forbidden[@]}"
  else
    bad "$path fetch" "curl failed"
  fi
done

developers_page="$tmpdir/developers.html"
if fetch "/developers" "$developers_page"; then
  grep -q "MCP tools/list" "$developers_page" \
    && grep -q "/api/openapi.json" "$developers_page" \
    && ! grep -q "payment flow" "$developers_page" \
    && ! grep -q "/api/pro/v1/openapi.json" "$developers_page" \
    && ! grep -q "Pro tools are intentionally visible" "$developers_page" \
    && ok "/developers page" \
    || bad "/developers page" "missing open developer contract copy"
  contains_none "/developers has no legacy/auth/checkout copy" "$developers_page" "${legacy_forbidden[@]}"
else
  bad "/developers page" "curl failed"
fi

agents_page="$tmpdir/agents.html"
if fetch "/agents" "$agents_page"; then
  grep -q "Agent statistics" "$agents_page" \
    && grep -q "/api/agent-stats" "$agents_page" \
    && grep -q "not people, active users or unique installations" "$agents_page" \
    && grep -q "stores no IP address" "$agents_page" \
    && grep -q 'id="agentChart"' "$agents_page" \
    && ! grep -q '\.innerHTML' "$agents_page" \
    && ok "/agents aggregate privacy page" \
    || bad "/agents aggregate privacy page" "missing statistics or privacy contract"
  contains_none "/agents has no legacy/auth/checkout copy" "$agents_page" "${legacy_forbidden[@]}"
else
  bad "/agents aggregate privacy page" "curl failed"
fi

pro_terms_code=$(curl -sS -o "$tmpdir/legal-pro-api.html" -w '%{http_code}' --max-time 20 "$SITE/legal/pro-api" || echo 000)
if [[ "$pro_terms_code" =~ ^30[12378]$ ]]; then
  ok "/legal/pro-api redirects to neutral legal page"
else
  bad "/legal/pro-api redirects to neutral legal page" "got HTTP $pro_terms_code"
fi

pro_code=$(curl -sS -o "$tmpdir/pro.html" -w '%{http_code}' --max-time 20 "$SITE/pro" || echo 000)
if [[ "$pro_code" =~ ^30[12378]$ ]]; then
  ok "/pro redirects to sandbox"
else
  bad "/pro redirects to sandbox" "got HTTP $pro_code"
fi

fr_pages=(
  "/fr|Construit pour les builders|Accueil FR"
  "/fr/sandbox|Sandbox en 60 secondes|Sandbox FR"
  "/fr/developers|Développeurs|Developers FR"
  "/fr/agents|Statistiques agents|Agent statistics FR"
  "/fr/alternatives|Pourquoi pas sec-api|Alternatives FR"
  "/fr/trust-artifact|Trust layer, pas alpha|Trust artifact FR"
  "/fr/status|Statut|Status FR"
  "/fr/coverage|Couverture|Coverage FR"
  "/fr/validation|Validation|Validation FR"
  "/fr/security|Sécurité de la surface research|Security FR"
  "/fr/methodology|Méthodologie|Methodology FR"
  "/fr/methodology/app|Contrat d'interprétation|App methodology FR"
  "/fr/methodology/mcp|Contrat MCP|MCP methodology FR"
  "/fr/faq|Deux filings. Une piste de recherche.|FAQ FR"
  "/fr/about|Intelligence filing, construite dans le labo l0g|About FR"
  "/fr/legal|Conditions claires pour un outil public de recherche filing|Legal FR"
  "/fr/buyer-pack|Pack recherche|Research pack FR"
)
for item in "${fr_pages[@]}"; do
  IFS='|' read -r path needle label <<<"$item"
  out="$tmpdir/${path//\//_}.html"
  if fetch "$path" "$out"; then
    grep -q "$needle" "$out" \
      && grep -q 'hreflang="en"' "$out" \
      && grep -q 'hreflang="fr"' "$out" \
      && ! has_retired_19_offer_copy "$out" \
      && ok "$label" \
      || bad "$label" "missing FR/i18n contract copy"
    contains_none "$label has no legacy/auth/checkout copy" "$out" \
      "490 EUR / month" "Continue to checkout" "accès payant" "accès Pro" \
      "Pro production" "payant" "payante" "commercial" "commerciale" \
      "pack acheteur" "acheteur" "vendre" "vend pas" "paiement" \
      "checkout" "billing" "sales_motion" "public_quote_ready"
  else
    bad "$label" "curl failed"
  fi
done

for prefix in "" /fr; do
  home="$root"
  [[ -z "$prefix" ]] || home="$tmpdir/_fr.html"
  if grep -Fq 'class="tracker-feature"' "$home" \
      && grep -Fq "href=\"$prefix/trump?level=divergences&amp;sort=anomaly&amp;direction=desc#evidence-intro\"" "$home" \
      && grep -Fq "href=\"$prefix/trump?level=divergences&amp;nearby=1#evidence-intro\"" "$home"; then
    ok "${prefix:-/} Trump Tracker shortcuts"
  else
    bad "${prefix:-/} Trump Tracker shortcuts" "missing direct ranking links"
  fi
done
if curl -fsS --max-time 15 --max-filesize 1000000 "$SITE/assets/ui/trump-tracker.webp" \
    | python3 -c 'import sys; b = sys.stdin.buffer.read(); sys.exit(not (b[:4] == b"RIFF" and b[8:12] == b"WEBP" and len(b) == 8 + int.from_bytes(b[4:8], "little")))'; then
  ok "Trump Tracker portrait"
else
  bad "Trump Tracker portrait" "missing or incomplete WebP"
fi

pro_onboarding_page="$tmpdir/pro-onboarding.html"
if fetch "/pro/onboarding" "$pro_onboarding_page"; then
  grep -q "Integration Diagnostic" "$pro_onboarding_page" \
    && grep -q "data-pro-onboarding-app" "$pro_onboarding_page" \
    && grep -q "13flow.pro.onboarding.token" "$pro_onboarding_page" \
    && grep -q "/api/pro/v1/onboarding" "$pro_onboarding_page" \
    && grep -q "sessionStorage" "$pro_onboarding_page" \
    && grep -q "Authorization" "$pro_onboarding_page" \
    && grep -q "token_echoed" "$pro_onboarding_page" \
    && grep -q "token_in_url_allowed" "$pro_onboarding_page" \
    && only_theme_local_storage "$pro_onboarding_page" \
    && ! grep -qi "checkout" "$pro_onboarding_page" \
    && ok "/pro/onboarding diagnostic page" \
    || bad "/pro/onboarding diagnostic page" "missing onboarding diagnostic contract"
else
  bad "/pro/onboarding diagnostic page" "curl failed"
fi

pro_workspace_page="$tmpdir/pro-workspace.html"
if fetch "/pro/workspace" "$pro_workspace_page"; then
  grep -q "Workspace Cockpit" "$pro_workspace_page" \
    && grep -q "data-pro-workspace-app" "$pro_workspace_page" \
    && grep -q "sessionStorage" "$pro_workspace_page" \
    && grep -q "Edit Watchlist" "$pro_workspace_page" \
    && grep -q "Save changes" "$pro_workspace_page" \
    && grep -q "Changes between snapshots" "$pro_workspace_page" \
    && grep -q 'id="workspaceReport"' "$pro_workspace_page" \
    && grep -q "workspaceReportRefresh" "$pro_workspace_page" \
    && grep -q "renderWorkspaceReport" "$pro_workspace_page" \
    && grep -q "Export JSON" "$pro_workspace_page" \
    && grep -q "Export CSV" "$pro_workspace_page" \
    && grep -q "downloadWorkspaceExport" "$pro_workspace_page" \
    && grep -q "Scheduled alerts" "$pro_workspace_page" \
    && grep -q "alert_policy: {enabled: alertEnabled" "$pro_workspace_page" \
    && grep -q "workspace/overview" "$pro_workspace_page" \
    && grep -q "workspaceAlertStatus" "$pro_workspace_page" \
    && grep -q "workspaceAlertTicker" "$pro_workspace_page" \
    && grep -q "workspaceAlertMinSeverity" "$pro_workspace_page" \
    && grep -q "workspaceAlertMinScore" "$pro_workspace_page" \
    && grep -q "workspaceAlertSort" "$pro_workspace_page" \
    && grep -q "visibleAlerts" "$pro_workspace_page" \
    && grep -q "Ack visible" "$pro_workspace_page" \
    && grep -q "Dismiss visible" "$pro_workspace_page" \
    && grep -q "Alert Details" "$pro_workspace_page" \
    && grep -q "data-alert-detail" "$pro_workspace_page" \
    && grep -q 'method: "PATCH"' "$pro_workspace_page" \
    && grep -q 'method: "PUT"' "$pro_workspace_page" \
    && only_theme_local_storage "$pro_workspace_page" \
    && ! grep -qi "checkout" "$pro_workspace_page" \
    && ok "/pro/workspace cockpit page" \
    || bad "/pro/workspace cockpit page" "missing workspace cockpit contract"
else
  bad "/pro/workspace cockpit page" "curl failed"
fi

pro_admin_page="$tmpdir/pro-admin.html"
admin_code=$(curl -sS -o "$pro_admin_page" -w '%{http_code}' --max-time 20 "$SITE/pro/admin" || echo 000)
if [[ "$admin_code" == "302" || "$admin_code" == "401" || "$admin_code" == "404" ]]; then
  ok "/pro/admin is not public ($admin_code)"
else
  bad "/pro/admin is not public" "got $admin_code"
fi
admin_login_code=$(curl -sS -o "$tmpdir/pro-admin-login.html" -w '%{http_code}' --max-time 20 "$SITE/pro/admin/login" || echo 000)
if [[ "$admin_login_code" == "200" ]]; then
  grep -q "13FLOW Admin" "$tmpdir/pro-admin-login.html" \
    && grep -Fq 'name="username" type="text" autocomplete="username" required' "$tmpdir/pro-admin-login.html" \
    && ! grep -q "data-pro-admin-app" "$tmpdir/pro-admin-login.html" \
    && ok "/pro/admin/login is login-only" \
    || bad "/pro/admin/login is login-only" "admin app leaked"
else
  [[ "$admin_login_code" == "404" ]] \
    && ok "/pro/admin/login unavailable when admin auth disabled" \
    || bad "/pro/admin/login login-only" "got $admin_login_code"
fi

version="$tmpdir/version.json"
if fetch "/api/version" "$version"; then
  json_check "/api/version contract" "$version" "
commit = data.get('commit') or data.get('git_sha')
ok = data.get('open') is True and data.get('demo') is False and data.get('public_state') == 'LIVE' and bool(commit)
msg = str(data)
"
  if [[ -n "$EXPECTED_SHA" ]]; then
    python3 - "$version" "$EXPECTED_SHA" <<'PY'
import json, sys
data=json.load(open(sys.argv[1]))
sha=sys.argv[2]
got=data.get("commit") or data.get("git_sha")
raise SystemExit(0 if got == sha else "unexpected revision")
PY
    [[ $? -eq 0 ]] && ok "/api/version expected SHA" || bad "/api/version expected SHA" "mismatch"
  fi
else
  bad "/api/version fetch" "curl failed"
fi

agent_stats="$tmpdir/agent-stats.json"
if fetch "/api/agent-stats" "$agent_stats"; then
  json_check "/api/agent-stats aggregate privacy contract" "$agent_stats" "
privacy = data.get('privacy') or {}
server = data.get('server') or {}
windows = data.get('windows') or {}
forbidden_keys = {'ip', 'ip_address', 'user_agent', 'client_version', 'arguments', 'prompts', 'responses', 'keys', 'raw_client_id'}
seen_forbidden = []
def walk(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if str(key).lower() in forbidden_keys:
                seen_forbidden.append(str(key))
            walk(child)
    elif isinstance(value, list):
        for child in value:
            walk(child)
walk(data)
ok = (
    data.get('schema_version') == 'agent_stats_v1'
    and 'persistence' not in (data.get('source') or {})
    and privacy.get('aggregate_only') is True
    and privacy.get('stores_ip_addresses') is False
    and privacy.get('stores_user_agents') is False
    and privacy.get('stores_client_versions') is False
    and privacy.get('stores_arguments_prompts_or_responses') is False
    and privacy.get('initializations_are_not_unique_users') is True
    and isinstance(data.get('daily'), list)
    and {'7d', '30d'} <= set(windows)
    and bool(server.get('version'))
    and not seen_forbidden
)
msg = 'forbidden keys: ' + ', '.join(seen_forbidden) if seen_forbidden else str(data)[:1000]
"
else
  bad "/api/agent-stats aggregate privacy contract" "curl failed"
fi

live="$tmpdir/live-status.json"
if fetch "/api/live-status" "$live"; then
  json_check "/api/live-status LIVE contract" "$live" "
counts = data.get('counts') or {}
accessions = data.get('accessions') or {}
period = data.get('period_13f') or {}
quality = data.get('quality_summary') or {}
ok = (
    data.get('public_state') == 'LIVE'
    and data.get('uses_synthetic_data') is False
    and bool(data.get('generated_at'))
    and bool(data.get('data_as_of'))
    and bool(period.get('to'))
    and int(counts.get('funds') or 0) > 0
    and int(counts.get('latest_filings') or 0) > 0
    and int(accessions.get('latest_count') or 0) > 0
    and 'unit_scale_candidates' in quality
)
msg = str(data)
"
else
  bad "/api/live-status fetch" "curl failed"
fi

config="$tmpdir/config.json"
if fetch "/api/config" "$config"; then
  json_check "/api/config open build" "$config" "
features = data.get('features') or {}
ok = data.get('open') is True and not features.get('auth') and not features.get('billing') and not features.get('alerts')
msg = str(data)
"
else
  bad "/api/config fetch" "curl failed"
fi

product="$tmpdir/product-status.json"
if fetch "/api/product-status" "$product"; then
  json_check "/api/product-status GTM boundary" "$product" "
validation = data.get('validation') or {}
artifact = validation.get('current_artifact') or {}
metrics = validation.get('metrics_snapshot') or {}
offer = data.get('offer_boundary') or {}
readiness = data.get('research_readiness') or {}
ok = (
    data.get('public_state') == 'LIVE'
    and validation.get('status') == 'mechanical_evidence_ready_for_review_metrics_unreviewed'
    and readiness.get('public_api') == 'live_read_only'
    and readiness.get('mcp') == 'available_read_only'
    and readiness.get('x402') == 'not_enabled'
    and 'path' not in artifact
    and artifact.get('evidence_review_status') == 'mechanical_evidence_ready_for_review'
    and artifact.get('row_error_count') == 0
    and artifact.get('public_validation_claim') is False
    and artifact.get('publishable_as_full_validation') is False
    and metrics.get('n') == 113
    and metrics.get('rank_ic') == -0.003655
    and 'validated alpha' in (offer.get('do_not_claim_yet') or [])
)
msg = str(data)
"
else
  bad "/api/product-status fetch" "curl failed"
fi

readiness="$tmpdir/research-readiness.json"
if fetch "/api/research-readiness" "$readiness"; then
  json_check "/api/research-readiness contract" "$readiness" "
snapshot = data.get('snapshot') or {}
quality = snapshot.get('quality_gate') or {}
public_checks = {item.get('id'): item for item in (data.get('public_checks') or [])}
ok = (
    data.get('status') in {'controlled_pilot_ready', 'controlled_pilot_ready_with_disclosures'}
    and data.get('sales_motion') == 'open_research_first'
    and data.get('self_serve_checkout') is False
    and data.get('public_quote_ready') is False
    and int(quality.get('trusted_funds') or 0) > 0
    and quality.get('human_review_required_for_routine_publication') is False
    and (public_checks.get('public_live_data') or {}).get('status') == 'pass'
    and 'external_checks' not in data and 'runbook' not in data
    and 'validated alpha' in (data.get('do_not_claim_yet') or [])
)
msg = str(data)[:1000]
"
else
  bad "/api/research-readiness fetch" "curl failed"
fi

security="$tmpdir/security-posture.json"
if fetch "/api/security-posture" "$security"; then
  json_check "/api/security-posture contract" "$security" "
public = data.get('public_surface') or {}
pro = data.get('pro_surface') or {}
privacy = data.get('privacy') or {}
quality = data.get('data_quality') or {}
links = {item.get('href') for item in (data.get('evidence_links') or [])}
ok = (
    data.get('status') == 'controlled_pilot_security_ready'
    and 'operations' not in data and 'workspace_limits' not in pro
    and public.get('mode') == 'read_only_open_build'
    and public.get('synthetic_data') is False
    and pro.get('token_in_url_allowed') is False
    and privacy.get('tokens_echoed') is False
    and privacy.get('secrets_in_payloads') is False
    and quality.get('manual_13f_review_required_for_routine_publication') is False
    and '/api/security-posture' in links
    and '/api/openapi.json' in links
    and '/coverage' in links
    and '/validation' in links
    and 'third-party penetration test' in (data.get('non_claims') or [])
)
msg = str(data)[:1000]
"
else
  bad "/api/security-posture fetch" "curl failed"
fi

pilot="$tmpdir/pilot-intake.json"
if fetch "/api/pilot-intake" "$pilot"; then
  json_check "/api/pilot-intake contract" "$pilot" "
privacy = data.get('privacy') or {}
fields = {item.get('id'): item for item in (data.get('required_fields') or [])}
links = {item.get('href') for item in (data.get('evidence_links') or [])}
ok = (
    data.get('status') == 'operator_review_required'
    and data.get('self_serve_checkout') is False
    and data.get('public_form_submission') is False
    and data.get('public_submission_endpoint') is None
    and privacy.get('server_side_pii_storage') is False
    and privacy.get('token_collection') is False
    and privacy.get('secret_collection') is False
    and fields.get('organization', {}).get('required') is True
    and fields.get('requested_scopes', {}).get('purpose') == 'least-privilege key issuance'
    and '/api/pilot-intake.md' in links
    and '/security' in links
)
msg = str(data)[:1000]
"
else
  bad "/api/pilot-intake fetch" "curl failed"
fi

pilot_assist="$tmpdir/pilot-request-assist.json"
if fetch "/api/pilot-request-assist" "$pilot_assist"; then
  json_check "/api/pilot-request-assist contract" "$pilot_assist" "
schema = data.get('input_schema') or {}
privacy = data.get('privacy') or {}
sample = data.get('sample_request') or {}
raw = str(data)
ok = (
    data.get('public_submission_endpoint') is None
    and data.get('server_side_pii_storage') is False
    and data.get('request_persisted') is False
    and data.get('web_worker_creates_tokens') is False
    and data.get('tokens_collected') is False
    and 'organization' in (schema.get('required') or [])
    and 'admin:read' in (schema.get('forbidden_customer_scopes') or [])
    and 'admin_transform' not in data and 'operator_checklist' not in data
    and sample.get('organization')
    and privacy.get('payloads_logged') is False
    and '13flow_live_' not in raw
)
msg = str(data)[:1000]
"
else
  bad "/api/pilot-request-assist fetch" "curl failed"
fi

pilot_md="$tmpdir/pilot-intake.md"
if fetch "/api/pilot-intake.md" "$pilot_md"; then
  grep -q "# 13FLOW Pilot Intake" "$pilot_md" \
    && grep -q "Public form submission: false" "$pilot_md" \
    && grep -q "## Operator Note Template" "$pilot_md" \
    && grep -q "requested_scopes" "$pilot_md" \
    && grep -q "/security" "$pilot_md" \
    && ok "/api/pilot-intake.md export" \
    || bad "/api/pilot-intake.md export" "missing markdown pilot intake contract"
else
  bad "/api/pilot-intake.md export" "curl failed"
fi

buyer_pack="$tmpdir/buyer-pack.json"
if fetch "/api/buyer-pack" "$buyer_pack"; then
  json_check "/api/buyer-pack contract" "$buyer_pack" "
snapshot = data.get('snapshot') or {}
terms = data.get('terms_boundary') or {}
links = {item.get('href') for item in (data.get('evidence_links') or [])}
ok = (
    data.get('status') in {'controlled_pilot_ready', 'controlled_pilot_ready_with_disclosures'}
    and data.get('sales_motion') == 'open_research_first'
    and data.get('self_serve_checkout') is False
    and data.get('public_quote_ready') is False
    and int(snapshot.get('trusted_funds') or 0) > 0
    and terms.get('operator_review_required') is True
    and 'validated alpha' in (data.get('do_not_claim_yet') or [])
    and '/pro/onboarding' not in links
    and '/pilot' in links
    and '/coverage' in links
    and '/security' in links
    and '/api/research-readiness' in links
    and (data.get('security_boundary') or {}).get('status') == 'controlled_pilot_security_ready'
    and (data.get('pilot_intake') or {}).get('public_form_submission') is False
    and any('Private keys are scoped' in item for item in (data.get('proof_points') or []))
)
msg = str(data)[:1000]
"
else
  bad "/api/buyer-pack fetch" "curl failed"
fi

offer="$tmpdir/pro-offer.json"
if fetch "/api/pro-offer" "$offer"; then
  json_check "/api/pro-offer retired compatibility" "$offer" "
surface = data.get('public_surface') or {}
commercial = data.get('commercial_model') or {}
limits = data.get('default_limits') or {}
ok = (
    data.get('status') == 'public_offer_retired'
    and surface.get('name') == '13FLOW Open Research Surface'
    and surface.get('payment_flow') is False
    and surface.get('browser_account') is False
    and commercial.get('status') == 'paused'
    and commercial.get('recommended_packages') == []
    and int(limits.get('sandbox_rate_per_min') or 0) == 20
)
msg = str(data)[:1000]
"
else
  bad "/api/pro-offer fetch" "curl failed"
fi

method_app="$tmpdir/methodology-app.json"
if fetch "/api/methodology/app" "$method_app"; then
  json_check "/api/methodology/app contract" "$method_app" "
sources = data.get('primary_sources') or []
state = data.get('current_state') or {}
interp = data.get('user_interpretation') or []
ok = (
    data.get('title') == '13FLOW application methodology'
    and state.get('public_state') == 'LIVE'
    and any(s.get('name') == 'SEC EDGAR filing and data APIs' for s in sources)
    and interp and interp[0].startswith('13F filings are delayed')
    and 'validated alpha' in (data.get('not_claimed') or [])
)
msg = str(data)
"
else
  bad "/api/methodology/app fetch" "curl failed"
fi

method_mcp="$tmpdir/methodology-mcp.json"
if fetch "/api/methodology/mcp" "$method_mcp"; then
  json_check "/api/methodology/mcp contract" "$method_mcp" "
contract = data.get('contract') or []
security = data.get('security') or {}
ok = (
    data.get('title') == '13FLOW MCP methodology'
    and any('Private tools must be absent' in item for item in contract)
    and any('Agent statistics must remain aggregate-only' in item for item in contract)
    and security.get('credential_headers') == ['X-13FLOW-Key: <token>']
    and security.get('authorization_passthrough') is False
)
msg = str(data)
"
else
  bad "/api/methodology/mcp fetch" "curl failed"
fi

funds="$tmpdir/funds.json"
if fetch "/api/funds" "$funds"; then
  json_check "/api/funds non-empty" "$funds" "
ok = isinstance(data, list) and len(data) > 0 and bool(data[0].get('cik')) and bool(data[0].get('label'))
msg = str(data[:1] if isinstance(data, list) else data)
"
else
  bad "/api/funds fetch" "curl failed"
fi

# Verify each full evidence response separately from the compact cockpit checks.
for window in 30 90 180; do
  confluence="$tmpdir/confluence-$window.json"
  if curl -fsS --remove-on-error --max-time 25 --max-filesize 32000000 \
      "$SITE/api/signals/confluence?window=$window" -o "$confluence"; then
    json_check "Confluence cockpit ${window}d contract" "$confluence" "
import math
meta = data.get('metadata') or {}
kpis = data.get('kpis') or {}
signals = data.get('signals')
ok = (
    not data.get('error')
    and meta.get('served_from_cache') is True
    and meta.get('sample_data') is not True
    and meta.get('demo_mode') is not True
    and meta.get('provider') != 'sample_confluence'
    and isinstance(signals, list) and len(signals) > 0
    and kpis.get('window_days') == $window
    and kpis.get('n_signals') == len(signals)
    and all(isinstance(s.get('ticker'), str) and s['ticker'].strip()
            and type(s.get('score')) in (int, float)
            and math.isfinite(s['score']) and 0 <= s['score'] <= 100
            for s in signals)
)
msg = 'Cockpit needs non-demo cached signals for the requested window.'
"
    json_check "Confluence cockpit ${window}d EDGAR freshness" "$confluence" "
from datetime import datetime, timezone
meta = data.get('metadata') or {}
receipt = meta.get('edgar_refresh') or {}
scope = meta.get('universe_coverage') or {}
generated = datetime.fromisoformat(str(data.get('generated_at')).replace('Z', '+00:00'))
age = (datetime.now(timezone.utc) - generated).total_seconds()
oldest = datetime.fromisoformat(str(receipt.get('oldest_source_checked_at')).replace('Z', '+00:00'))
source_age = (datetime.now(timezone.utc) - oldest).total_seconds()
ok = (
    meta.get('cache_status') == 'fresh'
    and meta.get('edgar_refresh_verified') is True
    and len(scope.get('input_sha256') or '') == 64
    and scope.get('eligible_tickers') == len(data['signals'])
    and 0 <= age <= 26 * 3600
    and age <= source_age <= 26 * 3600
    and receipt.get('issuers_checked', 0) > 0
    and receipt.get('issuers_checked') == receipt.get('issuers_requested')
    and receipt.get('issuer_failures') == 0
    and receipt.get('completed_at') == data.get('generated_at')
)
msg = 'Confluence needs a dated, complete EDGAR refresh within the daily cache budget.'
"
  else
    bad "Confluence cockpit ${window}d fetch" "API unavailable or over the response budget"
  fi
done

summary="$tmpdir/cockpit-summary.json"
if curl -fsS --compressed --max-time 8 --max-filesize 2000000 "$SITE/api/signals/confluence?view=summary&window=90" -o "$summary"; then
  json_check "Cockpit compact ranking keeps all signals" "$summary" "
import json, pathlib, sys
full = json.loads(pathlib.Path(sys.argv[1]).with_name('confluence-90.json').read_text())
ok = (
    data.get('schema') == '13flow/confluence-summary/v1'
    and data.get('generated_at') == full['generated_at']
    and data.get('kpis') == full['kpis']
    and data.get('index') == [
        [s['ticker'], s['issuer_name'], s['quadrant'], s['quadrant_label'], s['score'], s['x'], s['y'],
         s['institutional']['funds_accumulating'], s['insider']['n_buyers'], s['insider']['buy_value_usd']]
        for s in full['signals']
    ]
)
msg = 'The compact cockpit ranking differs from the original ranking.'
"
  mobile_preview="$tmpdir/confluence-mobile-preview.json"
  if curl -fsS --compressed --max-time 8 --max-filesize 32000 "$SITE/api/signals/confluence?view=preview&window=90" -o "$mobile_preview"; then
    json_check "Mobile Confluence preview keeps full-snapshot KPIs" "$mobile_preview" "
import json, pathlib, sys
summary = json.loads(pathlib.Path(sys.argv[1]).with_name('cockpit-summary.json').read_text())
ok = data == dict(summary, schema='13flow/confluence-preview/v1', index=summary['index'][:12])
"
  else
    bad "Mobile Confluence preview" "unavailable or over its response budget"
  fi
  if read -r ticker revision < <(python3 -c 'import json,sys; p=json.load(open(sys.argv[1])); print(p["index"][-1][0],p["generated_at"])' "$summary") \
      && curl -fsS --max-time 8 --max-filesize 500000 --get "$SITE/api/signals/confluence" \
        --data 'view=detail' --data 'window=90' --data-urlencode "ticker=$ticker" \
        --data-urlencode "revision=$revision" -o "$tmpdir/cockpit-detail.json"; then
    json_check "Cockpit on-demand signal evidence" "$tmpdir/cockpit-detail.json" "
import json, pathlib, sys
full = json.loads(pathlib.Path(sys.argv[1]).with_name('confluence-90.json').read_text())
ok = data.get('generated_at') == full['generated_at'] and data.get('window_days') == 90 and data.get('signal') == full['signals'][-1]
msg = 'The detailed signal differs from the published snapshot.'
"
  else
    bad "Cockpit on-demand signal evidence" "details unavailable"
  fi
else
  bad "Cockpit compact ranking" "unavailable or over its response budget"
fi

flows="$tmpdir/cockpit-flows.json"
if curl -fsS --compressed --max-time 8 --max-filesize 2000000 "$SITE/api/consensus/cockpit" -o "$flows"; then
  json_check "Cockpit compact 13F flows" "$flows" "
import re
ok = (
    data.get('schema') == '13flow/consensus-cockpit/v1'
    and re.fullmatch(r'[0-9a-f]{64}', data.get('revision', ''))
    and re.fullmatch(r'\\d{4}-\\d{2}-\\d{2}', data.get('date', ''))
    and type(data.get('funds_tracked')) is int and data['funds_tracked'] >= 2
    and all(rows and all(len(row) == n and row[3] >= 2 for row in rows)
            for rows, n in [(data.get('buys'), 4), (data.get('holdings'), 5)])
)
msg = 'Expected both 13F rankings in one compact response.'
"
  preview="$tmpdir/cockpit-preview.json"
  if curl -fsS --compressed --max-time 8 --max-filesize 32000 "$SITE/api/consensus/cockpit?view=preview" -o "$preview"; then
    json_check "Cockpit first page matches full rankings" "$preview" "
import pathlib, json, sys
full = json.loads(pathlib.Path(sys.argv[1]).with_name('cockpit-flows.json').read_text())
ok = (
    data.get('schema') == '13flow/consensus-preview/v1'
    and all(data[k] == full[k] for k in ('revision', 'date', 'funds_tracked'))
    and all(data[k] == full[k][:20] and data['counts'][k] == len(full[k]) for k in ('buys','holdings'))
)
"
  else
    bad "Cockpit first page" "unavailable or over its response budget"
  fi
  if read -r cusip revision < <(python3 -c 'import json,sys; p=json.load(open(sys.argv[1])); print(p["buys"][0][0],p["revision"])' "$flows") \
      && curl -fsS --max-time 8 --max-filesize 100000 --get "$SITE/api/consensus/cockpit" \
        --data 'book=buys' --data-urlencode "cusip=$cusip" --data-urlencode "revision=$revision" \
        -o "$tmpdir/cockpit-flow-detail.json"; then
    json_check "Cockpit on-demand fund detail" "$tmpdir/cockpit-flow-detail.json" "
import json, pathlib, sys
summary = json.loads(pathlib.Path(sys.argv[1]).with_name('cockpit-flows.json').read_text())
row = data['row']
ok = (
    data.get('revision') == summary['revision']
    and [row[k] for k in ('cusip', 'ticker', 'issuer', 'n_funds')] == summary['buys'][0]
    and len(row['funds']) == len(row['moves']) == row['n_funds']
    and set(row['moves']) <= {'NEW', 'ADD'}
)
msg = 'Detail needs the selected row and its managers from the same ranking.'
"
  else
    bad "Cockpit on-demand fund detail" "detail unavailable"
  fi
else
  bad "Cockpit compact 13F flows" "unavailable or over its response budget"
fi

compact="$tmpdir/watch-compact.json"
if curl -fsS --max-time 8 --max-filesize 2000000 "$SITE/api/watch/v1/confluence" -o "$compact"; then
  json_check "Watch 90d classification and totals" "$compact" "
import json, pathlib, sys
legacy = json.loads(pathlib.Path(sys.argv[1]).with_name('confluence-90.json').read_text())
index = data.get('index') or []
ok = (
    data.get('schema') == '13flow/watch-confluence/v1'
    and data.get('metadata', {}).get('edgar_refresh_verified') is True
    and data['metadata']['generated_at'] == legacy['generated_at']
    and data.get('kpis') == legacy['kpis']
    and 0 < len(data['signals']) <= 100
    and index == [[s['ticker'], s['quadrant'], s['quadrant_label'],
                   s['insider']['buy_value_usd'], s['insider']['sell_value_usd'],
                   s['insider']['n_buyers'], s['insider']['n_c_suite_buyers']]
                  for s in legacy['signals']]
)
msg = 'Watch and the public 90-day feed disagree.'
"
else
  bad "/api/watch/v1/confluence" "unavailable or over the Watch relay limit"
fi

# Reading Confluence alone does not establish that the Watch panel follows the filing journal.
panel="$tmpdir/watch-panel.json"
journal="$tmpdir/watch-journal.json"
if curl -fsS --max-time 8 --max-filesize 500000 "$SITE/api/watch/v2/panel" -o "$panel" \
   && curl -fsS --max-time 8 --max-filesize 500000 "$SITE/api/events/filings?limit=1" -o "$journal"; then
  json_check "Watch panel and filing journal" "$panel" "
import json, pathlib, re, sys
journal = json.loads(pathlib.Path(sys.argv[1]).with_name('watch-journal.json').read_text())
pages = data.get('pages')
ok = (
    data.get('schema') == '13flow/watch-panel/v2'
    and 0 < len(data.get('sources', [])) <= data['funds']
    and all(isinstance(s, list) and len(s) == 5 and re.fullmatch('[0-9]{10}', s[0])
            and re.fullmatch('[0-9]{10}-[0-9]{2}-[0-9]{6}', s[3]) for s in data['sources'])
    and journal.get('status') == 'ok'
    and re.fullmatch('[a-f0-9]{32}', data.get('stream', ''))
    and data['stream'] == journal.get('stream_id')
    and type(data.get('head')) is int and data['head'] > 0
    and data['head'] == journal.get('head')
    and 0 < data['funds'] <= data['active']
    and isinstance(pages, list) and 1 <= len(pages) <= 48
    and all(re.fullmatch('[a-f0-9]{64}', digest) for digest in pages)
    and len(set(pages)) == len(pages)
)
msg = 'Invalid Watch manifest or filing journal mismatch.'
"
else
  bad "Watch panel and filing journal" "unavailable or over the response size limit"
fi

for path in /trump /fr/trump; do
  out="$tmpdir/${path//\//_}.html"
  profiles="$tmpdir/${path//\//_}-profiles.html"
  if fetch "$path" "$out" && grep -q 'data-panel="ready"' "$out" \
      && grep -q 'class="gap-summary" data-measure="absolute"' "$out" \
      && grep -q 'class="ex-brief"' "$out" \
      && grep -q 'class="sector-chart"' "$out" \
      && grep -q 'class="compare-line detail-link"' "$out" \
      && ! grep -qE 'class="compare-detail"|data-group="' "$out" \
      && fetch "$path?section=profiles" "$profiles" \
      && [[ $(grep -c 'data-group="' "$profiles") == 45 ]] \
      && [[ $(grep -c 'data-group="first_office"' "$profiles") == 2 ]] \
      && [[ $(grep -c 'data-group="first_fed"' "$profiles") == 1 ]] \
      && [[ $(grep -c 'data-group="first_employer"' "$profiles") == 1 ]] \
      && [[ $(grep -c 'data-group="first_roster"' "$profiles") == 4 ]]; then
    ok "$path summary and on-demand profiles"
  else
    bad "$path summary and on-demand profiles" "missing comparison, eager details, or incomplete selection"
  fi
  for query in 'level=markets' 'level=divergences&nearby=1' 'level=capital'; do
    view="$out-${query%%&*}.html"
    if fetch "$path?$query" "$view" && grep -q 'level=markets#cockpit' "$view" \
        && ! grep -Eq 'attemptedAt|nextAttemptAt|l0g-watch/cftc|CREDENTIALS_DIRECTORY|provider_unavailable' "$view" \
        && { [[ "$query" != level=capital ]] || grep -q 'id="capital-contracts"' "$view"; } \
        && { [[ "$query" != level=markets ]] || grep -q 'id="market-detection-title"' "$view"; }; then
      ok "$path $query"
    else
      bad "$path $query" "missing view or private output"
    fi
  done
done

if fetch "/api/trump?level=capital" "$tmpdir/capital.json"; then
  json_check "1789 Capital and both terms" "$tmpdir/capital.json" "
c = data['contracts']
ok = (data['schema'] == '13flow/trump-capital/v1' and data['coverage'] == 'partial'
      and data['first_term'] and data['second_term'] and data['portfolio']
      and c and c['count'] == sum(len(r['awards']) for r in c['companies']) > 0)
"
else
  bad "1789 Capital and both terms" "missing data"
fi

trump="$tmpdir/trump.json"
if fetch "/api/trump" "$trump"; then
  json_check "13F comparison matches Watch" "$trump" "
import json, pathlib, sys
panel = json.loads(pathlib.Path(sys.argv[1]).with_name('watch-panel.json').read_text())
a, b = data['selection_size'], data['benchmark_size']
s, sectors = data['summary'], data['sectors']
ok = (
    data['schema'] == '13flow/trump/v1' and data['base'] == 'others'
    and data['periods'] == panel['periods'][:2] and data['observed'] == panel['observed']
    and 0 < a <= 45 and b > 0 and a + b == panel['funds']
    and a == len(set(data['selection_ciks'])) and b == len(set(data['other_ciks']))
    and not set(data['selection_ciks']).intersection(data['other_ciks'])
    and data['symbols'] == sum(panel['segments']['all']) and data['rows']
    and s['scope'] == 'all_symbols' and s['symbols'] == data['symbols']
    and s['opposite'] == data['opposite_count'] and s['opposite'] + s['same'] + s['neutral'] == s['symbols']
    and all(0 <= abs(s['signed'][k]) <= s['absolute'][k] <= 200 for k in ('mean_pp', 'median_pp'))
    and (sectors is None or (
        sectors['classified'] + sectors['funds'] + sectors['unknown'] == s['symbols']
        and sum(g['symbols'] for g in sectors['groups'].values()) == s['symbols']
        and all(r['sector'] in sectors['groups'] for r in data['rows'])))
    and all(r['gap_pp'] == round(100 * (r['selection']['net']*b - r['benchmark']['net']*a) / (a*b), 2)
            for r in data['rows'])
)
if ok and sectors is None:
    print('13F sectors unavailable for this quarter. Summary verified independently.', file=sys.stderr)
elif ok:
    for language in ('_trump', '_fr_trump'):
        html = pathlib.Path(sys.argv[1]).with_name(language + '.html').read_text()
        ok = ok and 'class=\"sector-line\"' in html and sectors['observed'][:10] in html
"
else
  bad "13F comparison matches Watch" "comparison unavailable"
fi

if read -r trump_ticker < <(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["rows"][0]["ticker"])' "$trump") \
    && curl -fsS --compressed --max-time 8 --max-filesize 1500000 --get "$SITE/fr/trump" \
      --data-urlencode "detail=$trump_ticker" -o "$tmpdir/trump-filings.html" \
    && [[ $(grep -c 'class="compare-detail"' "$tmpdir/trump-filings.html") == 1 ]]; then
  ok "Trump opens only the requested security's filings"
else
  bad "Trump on-demand filings" "missing or overbroad filing detail"
fi

if fetch "/api/trump?view=weight" "$tmpdir/weights.json"; then
  json_check "13F exposure matches paired filings" "$tmpdir/weights.json" "
import json, math, pathlib, statistics, sys
panel = json.loads(pathlib.Path(sys.argv[1]).with_name('watch-panel.json').read_text())
ok = (data['view'] == 'weight' and data['base'] == 'others' and bool(data['rows'])
      and data['periods'] == panel['periods'][:2] and data['observed'] == panel['observed'])
for row in data['rows']:
    for group, ciks in [('selection', data['selection_ciks']), ('benchmark', data['other_ciks'])]:
        filings = [f for f in row['filings'] if f['cik'] in ciks]
        changes = [(f['current_pct'] - f['previous_pct']) * 100 for f in filings]
        e = row[group]['exposure']
        ok = (ok and e['filers'] == len(changes) > 0
              and math.isclose(e['mean_change_bp'], statistics.mean(changes), abs_tol=1e-6)
              and math.isclose(e['median_change_bp'], statistics.median(changes), abs_tol=1e-6)
              and e['divergent'] == (row[group]['net'] * e['mean_change_bp'] < 0)
              and (e['price_date'] is None) == (e['constant_price_usd'] is None))
    gap = row['selection']['exposure']['mean_change_bp'] - row['benchmark']['exposure']['mean_change_bp']
    ok = ok and math.isclose(row['weight_gap_bp'], gap, abs_tol=1e-6)
"
else
  bad "13F exposure matches paired filings" "weight comparison unavailable"
fi

if fetch "/api/trump?level=divergences&sort=anomaly" "$tmpdir/anomaly.json" &&
   fetch "/fr/trump?level=divergences&sort=anomaly" "$tmpdir/anomaly.html"; then
  json_check "Cockpit anomaly scores and panel" "$tmpdir/anomaly.json" "
import json, math, pathlib, sys
root = pathlib.Path(sys.argv[1]).parent
panel = json.loads((root / 'watch-panel.json').read_text())
comparison = json.loads((root / 'trump.json').read_text())
html = (root / 'anomaly.html').read_text()
values = [r['anomaly'] for r in data['rows'] if r['anomaly'] is not None]
scores = [x['score'] for x in values]
ready = (comparison['sectors'] is not None and comparison['sectors']['classified'] > 20
         and min(comparison['selection_size'], comparison['benchmark_size']) >= 5)
method = data['anomaly_method']
paired = method == '13f-sector-pair-v1'
periods = panel['periods'][:2] if paired else panel['periods']
caps = (60, 40) if paired else (50, 30, 20)
def valid(row):
    a = row['anomaly']
    if a is None:
        return True
    return (a['periods'] == periods and len(a['gaps']) == len(periods) - 1
            and len(a['parts']) == len(caps)
            and all(0 <= p <= cap for p, cap in zip(a['parts'], caps))
            and 0 <= a['score'] <= 100 and math.isclose(sum(a['parts']), a['score'])
            and a['peers'] >= 20 and min(a['selected'], a['others']) >= 5
            and ((a['median_gap_pp'] is None and a['gaps'][0] == row['gap_pp']
                  and a['selected'] == comparison['selection_size']
                  and a['others'] == comparison['benchmark_size']) if paired
                 else math.isfinite(a['median_gap_pp'])))
ok = (method in ('13f-sector-v1', '13f-sector-pair-v1') and data['observed'] == panel['observed']
      and data['periods'] == panel['periods'][:2] and type(data['scored']) is type(data['total']) is int
      and 0 <= data['scored'] <= data['total'] == min(100, comparison['symbols'])
      and len(data['rows']) == min(12, data['total'])
      and len(values) == min(data['scored'], len(data['rows'])) and bool(values) == ready
      and scores == sorted(scores, reverse=True) and all(valid(row) for row in data['rows'])
      and ('data-method=\"%s\"' % method) in html
      and ('data-scored=\"%s\"' % data['scored']) in html and ('class=\"anomaly-link\"' in html) == ready)
if ok:
    print('Cockpit Trump · %d/%d titres évalués · %d clôtures' %
          (data['scored'], data['total'], len(periods)))
else:
    print('Cockpit Trump · %d scores visibles · %d clôtures attendues' %
          (len(values), len(periods)), file=sys.stderr)
"
else
  bad "Cockpit anomaly scores and panel" "missing comparison"
fi

if fetch "/api/trump?level=divergences&sort=cross" "$tmpdir/cross.json"; then
  json_check "Cockpit combined anomaly bounds" "$tmpdir/cross.json" "
import json, pathlib, sys
root = pathlib.Path(sys.argv[1]).parent
base = json.loads((root / 'anomaly.json').read_text())
coverage = data['cross_coverage']
from decimal import Decimal
def reconciled(h, end, amount):
    if h is None:
        return amount is None
    if not (h['end'] == end <= h['through'] and 0 <= h['verified'] <= h['count'] and h['close_usd'] == amount):
        return False
    if h['verified'] < h['count']:
        return h['initial_usd'] is amount is h['later_usd'] is None
    return h['initial_usd'] is not None and Decimal(amount) + Decimal(h['later_usd']) == Decimal(h['revised_usd'])
values = [r['cross'] for r in data['rows'] if r['cross'] is not None]
def bounded(row):
    x = row['cross']
    if x is None:
        return True
    amounts = [x['season'], x['weight']]
    low = x['base'] + sum(v for v in amounts if v is not None)
    return (row['anomaly'] and row['contracts']['status'] == 'checked' and not row['contracts']['stale']
            and x['history'] and reconciled(x['history'], data['periods'][0], x['quarter_usd'])
            and reconciled(x['previous_history'], x['previous_end'], x['previous_usd'])
            and (x['quarter_usd'] is not None or x['weight'] is x['season'] is x['revenue_bp'] is None)
            and abs(x['base'] - 0.7 * row['anomaly']['score']) < 0.051
            and all(v is None or 0 <= v <= 10 for v in amounts)
            and 0 <= x['timing_min'] <= x['timing_max'] <= 10
            and 0 <= x['min'] <= x['max'] <= 100
            and x['min'] == round(low + x['timing_min'], 1)
            and x['max'] == round(low + 10 * amounts.count(None) + x['timing_max'], 1)
            and x['score'] == (x['min'] if x['min'] == x['max'] else None))
ok = (data['cross_method'] == '13f-contracts-officers-v2'
      and 0 <= data['history_coverage']['verified'] <= data['history_coverage']['count']
      and all(data[k] == base[k] for k in ('anomaly_method', 'observed', 'periods', 'total', 'scored'))
      and 0 <= coverage['exact'] <= coverage['available'] <= data['scored']
      and len(data['rows']) == len(base['rows']) and len(values) == min(coverage['available'], len(data['rows']))
      and [r['cross'] for r in data['rows'][:len(values)]] == sorted(values, key=lambda x: -x['min'])
      and all(bounded(r) for r in data['rows'])
      and ('data-cross=\"%s\"' % coverage['available']) in (root / 'anomaly.html').read_text())
"
else
  bad "Cockpit combined anomaly bounds" "missing combined comparison"
fi

for level in issuers people; do
  out="$tmpdir/trump-$level.html"
  feed="$tmpdir/trump-$level.json"
  if ! fetch "/fr/trump?level=$level" "$out" || ! grep -q "data-activity=\"$level\"" "$out"; then
    bad "Form 4 $level" "missing cockpit view"
  elif [[ "$level" == people ]] && grep -q 'data-panel="unavailable"' "$out"; then
    # Code-only releases may precede the first daily reporting-owner snapshot.
    echo "Form 4 people: unavailable, no verified snapshot served" >&2
  elif ! grep -q 'data-panel="ready"' "$out" || ! fetch "/api/trump?level=$level" "$feed"; then
    bad "Form 4 $level" "activity unavailable"
  elif [[ "$level" == issuers ]]; then
    json_check "Form 4 held companies" "$feed" "
ok = (data['schema'] == '13flow/trump/issuers/v1' and data['window_days'] == 90
      and 0 < data['covered'] == data['matched'] <= data['held'] and data['rows']
      and all(r['holders'] and set(r['holders']) <= set(data['selection_ciks']) for r in data['rows']))
"
  else
    json_check "Form 4 reporting owners" "$feed" "
people = {p['cik'] for p in data['people'] if p['cik']}
ok = (data['schema'] == '13flow/trump/people/v1' and len(people) == data['checked'] > 0
      and sum(data['months'].values()) == data['matched'] and len(data['rows']) == min(12,data['matched'])
      and all(r['owners'] and set(r['owners']) <= people and r['form'] in ('4','4/A') for r in data['rows']))
"
  fi
done

watchlist_discover="$tmpdir/watchlist-discover.json"
if fetch "/api/watchlist/discover?limit=10" "$watchlist_discover"; then
  json_check "/api/watchlist/discover contract" "$watchlist_discover" "
meta = data.get('metadata') or {}
items = data.get('items') or []
summary = data.get('summary') or {}
ok = (
    meta.get('version') == 'watchlist_discovery_v1'
    and meta.get('source') == 'trusted_ticker_flow'
    and meta.get('human_review_required_for_routine_publication') is False
    and isinstance(meta.get('filters'), dict)
    and int(meta.get('returned_count') or 0) <= 10
    and isinstance(items, list)
    and set(summary.keys()) >= {'alerts', 'watch', 'monitor', 'blocked'}
    and (not items or (
        bool(items[0].get('ticker'))
        and items[0].get('action') in {'alert', 'watch', 'monitor', 'blocked'}
        and bool(items[0].get('score'))
        and bool(items[0].get('discovery'))
    ))
)
msg = str(data)[:1000]
"
else
  bad "/api/watchlist/discover fetch" "curl failed"
fi

watchlist_filtered="$tmpdir/watchlist-discover-filtered.json"
if fetch "/api/watchlist/discover?limit=10&action=alert&min_score=50" "$watchlist_filtered"; then
  json_check "/api/watchlist/discover filtered contract" "$watchlist_filtered" "
meta = data.get('metadata') or {}
items = data.get('items') or []
filters = meta.get('filters') or {}
ok = (
    meta.get('version') == 'watchlist_discovery_v1'
    and filters.get('action') == ['alert']
    and float(filters.get('min_score') or 0) == 50.0
    and int(meta.get('returned_count') or 0) <= 10
    and int(meta.get('filtered_count') or 0) >= int(meta.get('returned_count') or 0)
    and all((item.get('action') == 'alert' and float((item.get('score') or {}).get('score') or 0) >= 50) for item in items)
)
msg = str(data)[:1000]
"
else
  bad "/api/watchlist/discover filtered fetch" "curl failed"
fi

for path in /api/data-quality /api/methodology/confluence-v1 /api/i18n /api/openapi.json \
    /app /assets/ui/site.js /assets/ui/confluence.js /api/trust-artifact /api/commercial-readiness \
    /api/pro/v1/openapi.json; do
  out="$tmpdir/${path//\//_}.json"
  if fetch "$path" "$out"; then
    ok "$path fetch"
  else
    bad "$path fetch" "curl failed"
  fi
done

quality_summary="$tmpdir/quality-summary.json"
if fetch "/api/data-quality?view=summary" "$quality_summary"; then
  json_check "Quality cockpit compact summary" "$quality_summary" "
summary = data['summary']
gate = data['quality_gate']
counts = gate['summary']
ok = (
    set(data) == {'summary', 'quality_gate', 'confluence_caches'}
    and set(gate) == {'summary'}
    and set(counts) == {'active_funds', 'signal_eligible_funds', 'comparable_funds'}
    and all(type(value) is int for value in counts.values())
    and 0 <= counts['comparable_funds'] <= counts['signal_eligible_funds'] <= counts['active_funds']
    and type(summary['current_review_items']) is int
    and type(summary['historical_review_items']) is int
    and [row['window_days'] for row in data['confluence_caches']] == [30, 90, 180]
)
"
else
  bad "Quality cockpit compact summary" "curl failed"
fi

signals="$tmpdir/signals.html"
if signals_time=$(curl -fsS --compressed --max-time 10 --max-filesize 16000000 \
    -o "$signals" -w '%{time_starttransfer}' "$SITE/signals"); then
  json_check "/signals directory (TTFB ${signals_time}s)" "$tmpdir/confluence-90.json" "
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote
import sys
class Directory(HTMLParser):
    def handle_starttag(self, tag, attrs):
        href = dict(attrs).get('href') or ''
        if tag == 'a' and href.startswith('/signals/'):
            links.append(unquote(href[len('/signals/'):]))
links = []
parser = Directory()
parser.feed(Path(sys.argv[1]).with_name('signals.html').read_text(encoding='utf-8'))
parser.close()
ok = bool(links) and links == [s['ticker'] for s in data['signals']]
msg = 'Signals directory differs from the 90-day ranking.'
"
else
  bad "/signals directory" "fetch failed or exceeded its response budget"
fi

stocks="$tmpdir/stocks.html"
if stocks_time=$(curl -fsS --compressed --max-time 10 --max-filesize 1000000 \
    -o "$stocks" -w '%{time_starttransfer}' "$SITE/stocks") \
    && grep -q '<h1>Stocks</h1>' "$stocks" \
    && grep -q 'class="sheet directory stocks-list"' "$stocks" \
    && grep -q 'href="/stocks/' "$stocks"; then
  ok "/stocks directory (TTFB ${stocks_time}s)"
else
  bad "/stocks directory" "fetch failed or missing stock links"
fi

# Include both activity pages and their error responses in the public output gate.
for activity in /unusual-activity /fr/ruptures; do
  out="$tmpdir/${activity##*/}"
  if fetch "$activity" "$out.html" && grep -q 'class="ua ua-funds"' "$out.html" \
      && grep -q 'href="/assets/ui/unusual-activity.css"' "$out.html" \
      && [[ $(curl -sS --max-time 10 -o "$out.error" -w '%{http_code}' "$SITE$activity?view=invalid") == 400 ]]; then
    ok "$activity"
  else
    bad "$activity" "activity page or validation error unavailable"
  fi
done
fetch /assets/ui/unusual-activity.css "$tmpdir/activity.css" && grep -q '.ua-story' "$tmpdir/activity.css" \
  && ok "Activity styles" || bad "Activity styles" "missing stylesheet"

# Time the real request within the MCP client's default timeout. A fast empty
# history must not pass just because the HTTP status is 200.
history_file="$tmpdir/confluence-history.json"
history_url='/api/signals/confluence/history?limit=1'
if history_time=$(curl -fsS --max-time 10 -o "$history_file" -w '%{time_total}' "$SITE$history_url"); then
  json_check "$history_url (${history_time}s)" "$history_file" "
rows = data.get('history')
ok = (
    data.get('count') == 1 and isinstance(rows, list) and len(rows) == 1
    and (data.get('metadata') or {}).get('append_only') is True
    and rows[0].get('source') == '13FLOW Confluence'
    and bool(rows[0].get('revision_hash'))
)
"
else
  bad "$history_url" "fetch failed or exceeded 10s"
fi

json_check "Trust, funds and status share one filing snapshot" "$tmpdir/_api_trust-artifact.json" "
import json, pathlib, sys
root = pathlib.Path(sys.argv[1]).parent
live = json.loads((root / 'live-status.json').read_text())
product = json.loads((root / 'product-status.json').read_text())['data']
funds = json.loads((root / 'funds.json').read_text())
quality = json.loads((root / '_api_data-quality.json').read_text())
ok = (
    data['data_as_of'] == live['data_as_of'] == product['data_as_of']
    and data['latest_13f_quarter'] == live['latest_13f_quarter'] == product['latest_13f_quarter']
    and live['counts']['funds'] == len(funds)
    and live['quality_summary'] == product['quality_summary']
    and live['quality_summary']['current_quarter'] == quality['quality_gate']['current_quarter']
    and 0 < len(data['rows']) == data['ticker_count'] <= data['sample_limit'] == 250
    and all(set(row) == {'symbol', 'fund_count', 'value_usd', 'position_count'} for row in data['rows'])
)
msg = 'Public 13F views disagree.'
"

quality="$tmpdir/_api_data-quality.json"
if [[ -s "$quality" ]]; then
  json_check "Quality gate, comparison scope and snapshots" "$quality" "
import json, pathlib, re, sys
directory = pathlib.Path(sys.argv[1]).parent
cockpit = json.loads((directory / 'trump.json').read_text())
profiles = [set(re.findall(r'<article id=\"cik-([0-9]{10})\" data-group=', (directory / name).read_text()))
            for name in ('_trump-profiles.html', '_fr_trump-profiles.html')]
gate = data['quality_gate']
trusted = set(gate['trusted_ciks'])
excluded = set(gate['excluded_ciks'])
comparable = set(gate['comparable_ciks'])
windows = {r['window_days']:r['status'] for r in data['confluence_caches']}
ok = (
    gate['current_quarter'] == data['summary']['current_quarter']
    and bool(comparable) and comparable <= trusted and not trusted & excluded
    and len(profiles[0]) == 45 and profiles[0] == profiles[1]
    and profiles[0] <= (trusted | excluded)
    and set(cockpit['selection_ciks']) == profiles[0] & comparable
    and set(cockpit['other_ciks']) == comparable - profiles[0]
    and len(trusted | excluded) == gate['summary']['active_funds']
    and not {r['cik'] for r in data['reporting_changes']} & (trusted | excluded)
    and all(r['fund']['cik'] in excluded for r in data['portfolio_warnings'] + data['amendment_warnings']
            if r['affects_current_quarter'])
    and windows == {30:'fresh', 90:'fresh', 180:'fresh'}
)
msg = 'Invalid 13F quality perimeter or Confluence snapshots.'
"
fi

openapi="$tmpdir/_api_openapi.json"
if [[ -s "$openapi" ]]; then
  json_check "/api/openapi.json public paths" "$openapi" "
paths = data.get('paths') or {}
required = ['/api/live-status', '/api/product-status', '/api/research-readiness', '/api/security-posture', '/api/agent-stats', '/api/pilot-intake', '/api/pilot-intake.md', '/api/pilot-request-assist', '/api/buyer-pack', '/api/buyer-pack.md', '/api/i18n', '/api/funds', '/api/watchlist/discover', '/api/mcp', '/api/methodology/confluence-v1']
missing = [p for p in required if p not in paths]
ok = not missing
msg = 'missing paths: ' + ', '.join(missing)
"
fi

pro_status=$(curl -sS -o "$tmpdir/pro-status.txt" -w '%{http_code}' --max-time 15 "$SITE/api/pro/v1/status" || echo 000)
if [[ "$pro_status" == "401" ]] && grep -qi 'WWW-Authenticate: Bearer realm="13flow-pro"' <(curl -sSI "$SITE/api/pro/v1/status" || true); then
  ok "Pro API unauthenticated challenge"
else
  bad "Pro API unauthenticated challenge" "got HTTP $pro_status"
fi

if [[ "$REQUIRE_MCP" == "1" ]]; then
  mcp_malformed_status=$(curl -sS -o "$tmpdir/mcp-malformed.txt" -w '%{http_code}' \
      --max-time 20 "$SITE/api/mcp" \
      -H 'Content-Type: application/json' \
      -H 'Accept: application/json, text/event-stream' \
      --data-binary '{' || echo 000)
  case "$mcp_malformed_status" in
    400)
      ok "MCP malformed JSON rejected by backend (400)"
      ;;
    500)
      # Debian 12's ModSecurity 2.x JSON processor can reject truncated JSON
      # before REQBODY_ERROR is available to a phase-2 rule (upstream #2807).
      ok "MCP malformed JSON rejected by ModSecurity 2.x (500)"
      ;;
    *)
      bad "MCP malformed JSON rejected" \
        "got HTTP $mcp_malformed_status, expected backend 400 or known WAF 500"
      ;;
  esac

  mcp_tools="$tmpdir/mcp-tools.json"
  if curl -fsS --max-time 20 "$SITE/api/mcp" \
      -H 'Content-Type: application/json' \
      -H 'Accept: application/json, text/event-stream' \
      --data '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' \
      -o "$mcp_tools"; then
    json_check "MCP tools/list public contract" "$mcp_tools" "
tools = ((data.get('result') or {}).get('tools') or [])
names = {t.get('name') for t in tools}
required = {
    'get_live_status', 'get_product_status', 'get_research_readiness',
    'list_funds', 'get_fund', 'get_stock', 'preview_watchlist',
    'discover_watchlist', 'get_confluence_signals', 'get_signal_history',
    'get_confluence_methodology', 'get_data_quality', 'get_agent_stats',
}
missing = sorted(required - names)
forbidden = sorted({'get_pro_offer', 'get_payment_policy', 'pro.list_funds', 'pro.get_fund', 'pro.get_data_quality'} & names)
ok = not missing and not forbidden
msg = 'missing MCP tools: ' + ', '.join(missing) if missing else 'private/retired MCP tools exposed: ' + ', '.join(forbidden)
"
  else
    bad "MCP tools/list public contract" "curl failed"
  fi

  mcp_pro_status=$(curl -sS -o "$tmpdir/mcp-pro.json" -w '%{http_code}' --max-time 20 "$SITE/api/mcp" \
      -H 'Content-Type: application/json' \
      -H 'Accept: application/json, text/event-stream' \
      --data '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"pro.list_funds","arguments":{}}}' \
      || echo 000)
  if [[ "$mcp_pro_status" == "200" ]]; then
    json_check "MCP private tool is not executable" "$tmpdir/mcp-pro.json" "
error = data.get('error') or {}
result = data.get('result') or {}
ok = bool(error) or result.get('isError') is True
msg = 'private tool unexpectedly returned a successful result'
"
  else
    bad "MCP private tool is not executable" "expected JSON-RPC HTTP 200 rejection, got HTTP $mcp_pro_status"
  fi
fi

if python3 -I "$output_check" "$tmpdir"; then
  ok "Public responses exclude operator details"
else
  bad "Public responses exclude operator details" "output check failed"
fi

print_timing_summary
echo
if [[ $fail -eq 0 ]]; then
  echo "PUBLIC SMOKE: all good"
else
  echo "PUBLIC SMOKE: problems found"
  exit 1
fi
