#!/usr/bin/env bash
# One-time EDGAR catch-up using two official bulk archives and the existing 10-K reader.
# Run as the normal ingestion user, with its configured SEC contact.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 027

APP_DIR=${APP_DIR:-/opt/13flow}
VENV=${VENV:-$APP_DIR/.venv}
DB=${SMARTMONEY_DB:-/var/lib/13flow/13flow.db}
CACHE=${SMARTMONEY_CACHE_DIR:-$(dirname -- "$DB")}
if [[ $(id -u) == 0 || ! -f "$DB" || -L "$DB" || ! -d "$CACHE" || -L "$CACHE" ]]; then
    echo "Expected the ingestion account, the market database, and the regular cache directory." >&2
    exit 2
fi
if [[ ${SEC_UA:-} != *@* || $SEC_UA == *you@example.com* ]]; then
    echo "Set the configured SEC contact before retrieving the archives." >&2
    exit 2
fi

archives="$CACHE/annual-bulk"
[[ ! -L "$archives" ]]
install -d -m 750 -- "$archives"
[[ ! -L "$archives/download.lock" ]]
exec 8>>"$archives/download.lock"
flock --nonblock 8

current_download=
trap 'if [[ -n "$current_download" ]]; then rm -f -- "$current_download"; fi' EXIT
fetch() {
    local url="$1" name="$2" max_bytes="$3" response
    local target="$archives/$name"
    local conditional=()
    [[ ! -L "$target" ]]
    if [[ -e "$target" ]]; then
        [[ -s "$target" && -f "$target" ]]
        conditional=(--time-cond "$target")
    fi
    current_download=$(mktemp -- "$archives/.download.XXXXXXXX")
    response=$(curl -q --fail --silent --show-error --proto '=https' --connect-timeout 15 --max-time 1800 \
        --max-filesize "$max_bytes" --user-agent "$SEC_UA" --remote-time "${conditional[@]}" \
        --output "$current_download" --write-out '%{http_code}' "$url")
    case "$response" in
      200)
        [[ -s "$current_download" ]]
        chmod 640 -- "$current_download"
        mv -fT -- "$current_download" "$target"
        ;;
      304)
        [[ -s "$target" ]]
        rm -f -- "$current_download"
        ;;
      *)
        printf '%s: unexpected SEC HTTP %s\n' "$name" "$response" >&2
        return 1
        ;;
    esac
    current_download=
    printf 'SEC archive ready: %s (%s bytes)\n' "$name" "$(stat -c '%s' -- "$target")"
}

fetch 'https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip' submissions.zip 3000000000
fetch 'https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip' companyfacts.zip 3000000000
fetch 'https://www.sec.gov/files/company_tickers.json' company_tickers.json 4000000

# Downloading does not hold the shared SEC lock. The loader itself takes that
# lock while reading the 13F snapshot and saving each verified issuer atomically.
cd -- "$APP_DIR"
deadline=$((SECONDS + 3300))
while :; do
    result=0
    "$VENV/bin/python" -B -m smartmoney.annual_financials_refresh --db "$DB" --cache-dir "$CACHE" \
        --sec-archives "$archives" --limit 20000 || result=$?
    if (( result != 75 || SECONDS >= deadline )); then
        exit "$result"
    fi
    sleep 15
done
