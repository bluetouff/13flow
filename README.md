# SmartMoney — 13F superinvestor tracker

Reconstructs hedge-fund / superinvestor portfolios straight from **SEC EDGAR**
13F-HR filings, and diffs quarter-over-quarter to surface new positions, exits,
adds and trims. Data is U.S.-government public domain — free to use and redistribute.

**Guides:** [`TEST_LOCAL.md`](TEST_LOCAL.md) to run it on your machine in minutes ·
[`INSTALL_SERVER.md`](INSTALL_SERVER.md) for production deployment · [`SECURITY.md`](SECURITY.md)
for the threat model and audit.

## Setup
```bash
python -m pip install -r requirements.txt
export SEC_UA="SmartMoney/1.0 you@example.com"   # SEC requires a contact email or 403s you
export OPENFIGI_APIKEY="..."                       # optional, free; lifts FIGI rate limits
python run.py --list                 # tracked funds
python run.py --verify               # sanity-check seed CIKs against EDGAR
python run.py --fund "Berkshire Hathaway" --top 15 --enrich   # --enrich adds tickers
```
Offline tests (no network):
```bash
pip install pytest
python -m pytest tests/ -q     # offline suites: parsing, figi, db, valuation, alerts, resolver, security, Pro API
```

## CUSIP resolution & the long tail
13F rows carry only CUSIPs. `resolver.py` runs a confidence-ranked chain so the tail that
OpenFIGI misses still gets resolved where possible, with provenance recorded:
```
manual override (1.0) → OpenFIGI (0.95) → CUSIP issuer-prefix (0.65–0.85)
→ SEC name match (0.60) → unresolved (0.0, issuer name kept)
```
The CUSIP-prefix step reuses a confident sibling's ticker for a different share class/unit of
the same issuer; the SEC step matches `nameOfIssuer` against SEC `company_tickers.json`. Misses
are cached with a timestamp and re-tried after a TTL (the tail shrinks as data improves), not
forever. `--sync --enrich` uses the full chain.
```bash
python run.py --coverage                 # % of 13F value resolved, per fund + the worst tail
python run.py --resolve-sweep            # re-run the chain over unresolved CUSIPs, back-fill
```
Provenance + confidence are stored per holding, so the dashboard's reconcile dot and the
valuation reconcile ratio can flag weak mappings. Optional `cusip_overrides.json` (`{"<cusip>":"TKR"}`)
hard-maps stubborn names at top confidence.

## Dashboard (web UI)
A read-only Flask API exposes the store as JSON, and a single-file dashboard consumes it.
```bash
python -m pip install -r requirements.txt
python -m smartmoney.api --db smartmoney.db            # serves http://localhost:5000
python -m smartmoney.api --db smartmoney.db --value     # also enable live valuation (stooq)
```
Open `http://localhost:5000`. The UI is branded **13FLOW** (dark editorial theme — emerald =
institutions, amber = insiders, converging like the Confluence score) with five screens:
**Consensus** (who's buying / most owned), **Funds** (holdings, current weights, implied P&L,
conviction sparklines), **Compare** (overlap matrix across funds), **Alerts** (subscriptions +
the diff feed), and **Confluence** (13F accumulation × insider buying). A served **FAQ** page
(`/faq`) explains the product, linked from the sidebar. Demo data is available only when
explicitly requested (`?demo=1` in the browser or `SMARTMONEY_CONFLUENCE_DEMO=1` for the
Confluence API); production errors are shown instead of silently substituting samples. API endpoints:
`/api/live-status`, `/api/funds`, `/api/fund/<cik>`,
`/api/consensus/{buys,holdings}`, `/api/compare`,
`/api/signals/confluence`, `/api/signals/confluence/history`,
`/api/methodology/confluence-v1`, `/api/data-quality`, `/api/agent-stats`,
`/api/openapi.json`, and the
MCP Streamable HTTP endpoint `/api/mcp`. The Registry surface exposes only bounded, read-only
public tools. Optional Pro/x402 tools are disabled by default and are not advertised publicly.
The official Registry manifest is [`server.json`](server.json). Static,
crawler-friendly pages are
served at `/funds`, `/funds/<cik>`, `/stocks`, `/stocks/<ticker>`, `/signals`, and
`/signals/<ticker>`, with SEC links where an accession or issuer search can be resolved.

`/agents` and `/fr/agents` publish 7/30-day MCP activity from durable UTC aggregates. They
make no unique-user claim and retain no IP address, User-Agent, client version, raw client
identifier, arguments, prompts, responses or keys.
The separate operator-only `/stats/` surface is an optional password-protected GoAccess
report generated from Apache logs. It adds no browser tracking, strips query strings,
anonymizes report IPs at level 2 and keeps a 90-day reporting window. Its dedicated CSP is
scoped to the authenticated report so the public site's nonce policy remains unchanged.
Production also installs a first-in-order static `000-zen-default.conf` vhost. Unknown Host
headers receive an inert ZEN page and a separate minimal access log instead of reaching
13FLOW or contaminating `13flow_access.log`; named vhosts continue to route normally.
`/api/live-status` is the public,
machine-readable proof of live state: SHA, source (`SEC EDGAR`), latest quarter, row counts,
data-quality summary, and `uses_synthetic_data=false`. `/api/product-status` is the
machine-readable operational status surface: it states live data coverage, disabled
claims, and why full quantitative validation remains blocked until imported 2013-2026
adjusted-price and normalized Form 4 transaction artifacts are available. See the
Core V1 scope gate in [`docs/CORE_V1_BOUNDARY.md`](docs/CORE_V1_BOUNDARY.md).
Current product and research boundaries are exposed at `/status`, `/readiness`,
`/api/product-status` and `/api/research-readiness`. `/api/pro-offer` remains a retired
compatibility endpoint and is not exposed as a canonical MCP tool.

## Annual filing context on stock pages

The daily incremental refresh checks up to 200 eligible symbols for bilingual
10-K comparisons after the 13F jobs. The 35-day display window includes a
seven-day cooldown. Monitor completed checks and deferred symbols to make sure
the entire queue fits in the remaining time. To advance the queue separately, use the
bounded SEC refresh below. The web worker reads compact snapshots in
`annual-filings/` under its existing
`SMARTMONEY_CACHE_DIR`. The URLs are `/stocks/<ticker>#annual-filing` and
`/fr/stocks/<ticker>#annual-filing` for covered symbols.

```bash
python -m smartmoney.annual_financials_refresh --db "$MARKET_DB" --cache-dir "$CACHE_DIR" --limit 32
```

Set `SEC_UA` to a descriptive User-Agent with a contact email. The DB is read
only. The standalone command defaults to 32 symbols. It selects high-confidence
stock symbols in that snapshot, filters them through the SEC ticker index, and
checks the least recently verified first.
Use `--tickers COST WMT V` for a targeted run. Successfully checked symbols are
eligible again after seven days. An unchanged filing pair reuses its financial
facts. Check the per-run counts for coverage, failures, and queued issuers.

For an initial catch-up, run `deploy/refresh-annual-bulk.sh` as the ingest user
with the configured SEC contact. It keeps local copies of the nightly SEC
submissions and company facts archives, along with the ticker index. It reads
only the archive members for eligible symbols and uses the same financial
facts and 13F validation as the daily job. Downloading the archives leaves the
shared SEC lock available. The archive reader waits for the lock before it
reads the market database and publishes each verified issuer snapshot.

Both fiscal-year figures come from one original 10-K using the same consolidated
US-GAAP tag and USD unit. Fiscal period ends and both original filings are
linked. A later amendment of the current annual report requires review before
showing an automatic comparison. For 13F context the refresh uses positive
positions with the same resolved CUSIP in two complete single-source filings
that were public before the 10-K filing date. The page labels unavailable
historical context. Editorial notes take precedence for the same filing and
newer verified annual comparisons can update covered stock pages.

## Supplemental Form 4 signals

The issuer collector checks equity symbols from the two latest 13F quarters.
It serves both languages from the same dated evidence. It takes the existing
SEC ingestion lock, reads the Confluence XML cache and keeps its own queue,
downloads and snapshots. The standard timer runs bounded work slices. An
isolated issuer failure can be retried while the rest of the queue advances.
An SEC rate-limit or availability response pauses the queue. An unresolved
issuer, ambiguous share class or incomplete source does not produce a signal.

The separate systemd service and timer are in `deploy/13flow-issuer-form4.*`.
The code deployment alone does not install or enable these units. The collector
runs as the existing ingest user and publishes only the stock-page evidence.

## No browser accounts or checkout
Core V1 deliberately has no browser account system, no public signup, no
self-serve checkout and no Stripe billing flow. Pro API access is operator
issued: create a scoped key, deliver the plaintext token once through an
approved secure channel, verify `/api/pro/v1/status`, and keep audit/rotation
in the Pro control plane.

## Pro API
The Pro API is an explicit, versioned API-key surface for institutional and automated use.
It is off by default. Enable it with `SMARTMONEY_PRO_API=1` and store keys, counters, and
audit events in a dedicated control-plane SQLite file via `SMARTMONEY_PRO_DB`.

Recommended production split:
```bash
# /etc/13flow/13flow-web.env, used by 13flow.service on 127.0.0.1:8000
SMARTMONEY_OPEN=1
SMARTMONEY_DB_READONLY=1
SMARTMONEY_DB=/var/lib/13flow/13flow.db
SMARTMONEY_ADMIN_PANEL_USER=admin@toonux.com
SMARTMONEY_ADMIN_SESSION_SECRET=<server-only-random-secret>
SMARTMONEY_ADMIN_PASSWORD_PBKDF2=<pbkdf2-sha256$...>
SMARTMONEY_ADMIN_SESSION_SECONDS=1800
SMARTMONEY_ADMIN_TOTP_SECRET=<base32-secret>
SMARTMONEY_ADMIN_TOTP_REQUIRED=1

# /etc/13flow/13flow-pro.env, used by 13flow-pro.service on 127.0.0.1:8001
SMARTMONEY_OPEN=1
SMARTMONEY_DB_READONLY=1
SMARTMONEY_DB=/var/lib/13flow/13flow.db
SMARTMONEY_PRO_API=1
SMARTMONEY_PRO_DB=/var/lib/13flow-pro/13flow-pro.db
SMARTMONEY_PRO_KEY_PEPPER=<server-only-random-secret>
SMARTMONEY_PRO_REQUIRE_KEY_PEPPER=1
SMARTMONEY_PRO_ACCEPT_LEGACY_SHA256_KEYS=0
```

Do not grant `/var/lib/13flow-pro` write access to the public `13flow.service`. Apache
should route only `/api/pro/` to `13flow-pro.service`, while the public site and open JSON
endpoints stay on the read-only service.

Admin panel access at `/pro/admin` is protected by a server-side admin session. Generate
the session secret and password hash on the server; the Pro API key used inside the panel
is still separate and must carry `admin:read,admin:write`.

```bash
openssl rand -hex 32
/opt/13flow/.venv/bin/python /opt/13flow/run.py --hash-admin-password
/opt/13flow/.venv/bin/python -c 'import base64,secrets; print(base64.b32encode(secrets.token_bytes(20)).decode().rstrip("="))'
```

Create an API key offline as the operator. The plaintext token is shown exactly once. In
production, only an HMAC-SHA256 hash derived with the server-only
`SMARTMONEY_PRO_KEY_PEPPER` is stored, so tokens generated from a GitHub clone or another
instance cannot authenticate against `13flow.eu`. With
`SMARTMONEY_PRO_REQUIRE_KEY_PEPPER=1`, legacy SHA-256 rows are rejected unless
`SMARTMONEY_PRO_ACCEPT_LEGACY_SHA256_KEYS=1` is explicitly set for a short migration window.
```bash
sudo -u flowpro env SMARTMONEY_PRO_KEY_PEPPER="$SMARTMONEY_PRO_KEY_PEPPER" \
  SMARTMONEY_PRO_REQUIRE_KEY_PEPPER=1 \
  /opt/13flow/.venv/bin/python /opt/13flow/run.py \
  --create-api-key "Acme Asset Management" \
  --pro-db /var/lib/13flow-pro/13flow-pro.db \
  --api-key-scopes funds:read,quality:read \
  --api-key-rate-per-min 120 \
  --api-key-rate-per-day 10000

python run.py --list-api-keys --pro-db /var/lib/13flow-pro/13flow-pro.db
python run.py --revoke-api-key <key_id> --pro-db /var/lib/13flow-pro/13flow-pro.db
python run.py --prune-pro-audit-days 180 --pro-db /var/lib/13flow-pro/13flow-pro.db
```

Use `Authorization: Bearer <token>` or `X-13FLOW-Key: <token>`.
```bash
curl -H "Authorization: Bearer $TOKEN" https://13flow.eu/api/pro/v1/status
curl -H "Authorization: Bearer $TOKEN" https://13flow.eu/api/pro/v1/funds
curl -H "Authorization: Bearer $TOKEN" https://13flow.eu/api/pro/v1/fund/0001067983
curl -H "Authorization: Bearer $TOKEN" \
  "https://13flow.eu/api/pro/v1/fund/0001067983?include_holds=0&limit_positions=20&limit_moves=50"
curl -H "Authorization: Bearer $TOKEN" https://13flow.eu/api/pro/v1/data-quality
curl https://13flow.eu/api/pro/v1/openapi.json
curl https://13flow.eu/api/product-status
curl https://13flow.eu/api/research-readiness
```

Security properties: opaque high-entropy tokens, key hashes only at rest, scoped access
(`funds:read`, `quality:read`), persistent per-minute/per-day rate limits, and an audit row
for every Pro request including denied and rate-limited calls. Pro responses are explicitly
non-cacheable (`private, no-store, max-age=0`) and vary on both supported key headers so
reverse proxies cannot mix responses across credentials.

Operational baseline:
- one active key per institution or internal service;
- revoke unused QA/bootstrap keys immediately;
- rotate institutional keys on a fixed schedule and after personnel/vendor changes;
- keep Pro audit rows long enough for incident response, then prune with
  `--prune-pro-audit-days`;
- back up `SMARTMONEY_PRO_DB` with encrypted backups only. See
  [`deploy/PRO_API_SPLIT.md`](deploy/PRO_API_SPLIT.md) and `deploy/backup-pro-db.sh`.

Before issuing or renewing a Pro key, confirm
`/api/pro/v1/admin/release-readiness` returns `go: true` with no blockers.

`GET /api/pro/v1/fund/<cik>` is the institutional detail endpoint: it returns the selected
filing metadata, previous filing metadata, full holdings, share-count moves versus the
previous quarter, fund-scoped data-quality warnings, and the methodology block needed to
reproduce the interpretation. For production integrations, use `include_holds=0`,
`limit_positions`, and `limit_moves` to keep payloads bounded while retaining the same
calculation basis. Responses include `positions_total`/`positions_returned` and
`changes_total`/`changes_returned` so clients can detect truncation deterministically.

## Alerts — real delivery

The Pro workspace report compares the last two saved snapshots. It now includes
per-ticker explanations, before/after scores and the SEC filings referenced by
the saved movements. The first snapshot establishes a baseline; filtered list
entries and removals are not described as purchases or sales. Manual snapshots
and the existing scheduled runner use the same comparison logic.

Saved workspace alerts automatically become `resolved` when their conditions
stop matching, or `invalidated` when data quality blocks them. A fresh qualifying
snapshot reactivates the alert. Acknowledgements and dismissals survive unchanged
signals; unavailable observations do not imply a resolution. These states are
visible through the existing workspace, reports and alert endpoints.

Subscribe to a fund and get the **diff** (not just "a filing appeared") delivered when a
new 13F lands. Channels: console (default), webhook, email.
```bash
python run.py --subscribe "Berkshire Hathaway"                       # console, primed
python run.py --subscribe "Scion Asset Mgmt" --channel webhook --target https://hooks.you/x
python run.py --list-subs
python run.py --alerts-run          # sync subscribed funds from EDGAR, then deliver new ones
python run.py --alerts-dispatch     # deliver pending from already-stored filings (offline)
```
Email needs `SMTP_HOST` / `SMTP_PORT` / `SMTP_USER` / `SMTP_PASS` / `SMTP_FROM` in the env.
Key properties: idempotent (a crash/restart never re-sends or drops — the deliveries table is
the boundary), new subscribers are **primed** so they only get future filings, failed sends are
recorded and retried next run, and subscribing is gated to the paid tier. Drive `--alerts-run`
from cron rather than the in-process `poll()` loop.

## Observed 13F revisions

`GET /api/events/filings?after=0&limit=100` exposes a public, read-only cursor
journal for tracked funds (optional `cik` filter, maximum page size 200).
Each event has a stable `id`, `sequence`, `recorded_at`, fund and quarter,
immutable `before`/`after` states, changed fields and SEC source links.
Raw declared totals stay separate from composed totals, which are unavailable
for incomplete amendment chains. An unchanged re-import emits no event.

The existing sync writer records changes in the same transaction as the filing.
On initialization, it records the latest two stored quarters per tracked fund as
`baseline` events with the actual observation time. To initialize without an
EDGAR request, run `python run.py --db <market-db> --record-filing-events` under
the existing writer account. Back up the database first using the normal release
procedure; this adds a table but does not rewrite existing market data. No new
service, timer or dependency is needed. Before initialization, the endpoint
returns `not_initialized` or `empty` without writing to the database.

Consumers follow `next_cursor` while `has_more` is true. Restart from zero if
`stream_id` changes or `head` falls below the stored cursor after a restore.
The journal begins at installation: baselines do not reconstruct prior knowledge,
filing dates have day precision and are not trade dates, and composition status
is not a fund quality rating. It excludes private watchlists and ranking changes.
It retains observed portfolio summaries and fingerprints, not historical
per-security holdings: it is not a complete point-in-time backtest dataset.

## Confluence (13FLOW) — where 13F accumulation meets insider buying
A separate screen ranks tickers where **superinvestor 13F accumulation** and **open-market
Form 4 insider buying** coincide — a rare, hard-to-fake overlap. It reuses the existing EDGAR
etiquette (UA + rate limit), the `defusedxml` hardening, and the dashboard theme.
```
GET /api/signals/confluence?window=90&min_score=0
→ { "kpis": {...}, "signals": [ {ticker, score, quadrant, breakdown{...}, institutional{...}, insider{...}}, ... ] }
GET /api/methodology/confluence-v1
→ frozen score version, parameters, universe, split, parameter_hash
GET /api/signals/confluence/history?ticker=TSM&window=90
→ append-only signal revisions from confluence-history.jsonl
```
The 0–100 score is an **ordinal exploratory ranking**, not a probability, not a historical
frequency, and not an expected-return estimate. `FeatureParams` controls *what the signal
measures* (recency half-life, buy-size curve, cluster window, seniority) and remains a set of
judgement parameters until sensitivity tables are published. `Weights` controls *how the
pillars combine* (institutional breadth, insider conviction, recency-weighted dollars,
agreement bonus, minus trim/sell penalties). The default weights are **heuristic**; the
current live build must be treated as **not calibrated on live historical outcomes** and not
validated out-of-sample. Each signal exposes its per-pillar `breakdown`
and a quadrant label (Conviction / Institutional bid / Insider conviction / Distribution /
Divergent / Neutral), but the quadrant describes direction while the score describes heuristic
intensity, so they can diverge.

Data-scope boundary: 13F filings are delayed long-US-securities disclosures, not complete
fund portfolios. They omit shorts, most non-US holdings, bonds, full derivative books,
intra-quarter trading and confidential-treatment omissions. The live Confluence rail also
uses a bounded Form 4 issuer universe driven by tracked 13F activity; insider-only and
distribution quadrants are therefore not exhaustive. Current Form 4 parsing focuses on
normalized Table I transactions; Table II derivatives, 10b5-1 plan flags, multi-owner
attribution and weighted-average price footnotes remain explicit limitations until modeled.

The quantitative proof boundary is public: `VALIDATION_PROTOCOL.md` defines the required
point-in-time dataset, train/validation/test split, baselines, neutralization, costs,
confidence intervals, permutation tests, and version log before any score can be called
validated. Until then, the correct wording is: **backtest harness available; default weights
are heuristic**. The offline price export, dataset builder and publication gate are:

```bash
python run.py \
  --build-validation-prices \
  --validation-tickers /var/lib/13flow/validation_tickers_sample25.txt \
  --validation-prices-out /var/lib/13flow/validation_prices_sample25.csv \
  --validation-price-provider massive \
  --validation-start 2013-01-01 \
  --validation-end 2026-07-02 \
  --validation-price-sleep-sec 15 \
  --validation-price-retry-attempts 8 \
  --validation-price-retry-base-sec 60 \
  --validation-price-retry-max-sec 900 \
  --validation-price-timeout-sec 10 \
  --validation-json

python run.py --db /var/lib/13flow/13flow.db \
  --build-validation-dataset /var/lib/13flow/confluence_features.csv \
  --validation-prices /var/lib/13flow/validation_prices_sample25.csv \
  --validation-form4 /var/lib/13flow/validation_form4_sample25.csv \
  --validation-tickers /var/lib/13flow/validation_tickers_sample25.txt \
  --validation-code-commit "$SHA" \
  --validation-json

python run.py --validation-dataset /path/to/confluence_features.csv --validation-json
```

The price exporter writes a provider-neutral `ticker,date,adj_close` CSV and reuses
already exported ticker rows unless `--validation-price-force` is set. Massive requires
`MASSIVE_API_KEY` in the process environment; `stooq` is available as a free fallback for
operator smoke tests, and `yahoo` is a no-key research fallback when a vendor account cannot
serve enough history. Any non-Massive fallback must be disclosed in the validation artifact
as a research price source, not an institutional production feed. The exporter retries `429`
and `5xx` responses with exponential backoff, honors `Retry-After`, deduplicates resumed rows
and reports complete/partial history coverage per ticker. It checkpoints the CSV after each
ticker so interrupted runs remain resumable. Use `--validation-price-max-tickers 1` for first
contact with any new or fallback provider. Passing the same
`--validation-tickers` file to the dataset builder filters the feature export to that priced
universe; omit it only when the price CSV covers the full validation universe. The dataset
gate returns the feature-table SHA256, split counts, schema gaps, version mismatches and rank
metrics for the score plus available baselines.

Imported vendor/bulk price files can be checked without touching any external API:

```bash
python run.py \
  --validate-price-csv /var/lib/13flow/validation_prices_full.csv \
  --validation-tickers /var/lib/13flow/validation_tickers_priceable.txt \
  --validation-start 2013-01-01 \
  --validation-end 2026-07-02 \
  --validation-json
```

The validator reports required columns, positive-price failures, duplicate ticker/date rows,
missing tickers, partial histories and major calendar gaps before the file is used in a
validation dataset.

The Form 4 validation artifact can be produced from SEC EDGAR with a conservative,
checkpointed exporter:

```bash
SEC_UA='13FLOW/1.0 contact@example.com' python run.py \
  --build-validation-form4 \
  --validation-tickers /var/lib/13flow/validation_tickers_sample25.txt \
  --validation-form4-out /var/lib/13flow/validation_form4_sample25.csv \
  --validation-start 2024-07-03 \
  --validation-end 2026-07-02 \
  --validation-form4-sleep-sec 2 \
  --validation-form4-max-tickers 1 \
  --validation-json
```

Increase `--validation-form4-max-tickers` only after the one-ticker smoke succeeds. The
exporter reuses existing ticker rows unless `--validation-form4-force` is set and caps each
ticker with `--validation-form4-max-filings-per-ticker`.

For the operator checklist after a long Form 4 export finishes, including the offline CSV
gate and deployment order, see `docs/POST_RUN_FORM4_VALIDATION.md`.

The dataset builder joins the reviewed local Form 4 transaction file with
`--validation-form4`. Accepted CSV/JSONL rows include `ticker`, `accession`,
`filing_date`, `transaction_date`, owner identity/role fields, transaction code,
acquired/disposed flag, shares, price and ownership-after fields. The join is point-in-time:
only Form 4 filings accepted by the dataset `as_of` date and transactions inside the trailing
window enter the row. Without that file the builder still exports
`feature_scope=13f_only_no_form4`; with it the scope becomes `13f_form4_joined`. Neither scope
is a full validation claim until the imported price and Form 4 artifacts, coverage, costs and
no-lookahead controls are reviewed. Non-priceable/common equity suspects are excluded by
default; use `--validation-include-non-priceable` only for auditing noisy 13F rows.

Confluence v1 is frozen as a machine-readable research contract in
`docs/confluence_v1.json` and documented in `docs/CONFLUENCE_V1.md`. The append-only signal
history is written to `confluence-history.jsonl` in `SMARTMONEY_CACHE_DIR`; corrections are
new revisions, not in-place edits.

The production live provider also has an explicit effective universe: to keep the public tier
off abusive Form 4 fan-out, it scans insider filings only for tickers with at least
`SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS` tracked funds opening or adding in the latest 13F
quarter (default 3). Trim/exits are computed more broadly, but insider-only, distribution,
and divergent categories are therefore not exhaustive in this production path. This is
exposed in `/api/signals/confluence` under `metadata.effective_universe`. Only symbols
matched to the SEC company index enter the score. Share-class delimiters such as `BRK/B`
or `BRK.B` resolve to `BRK-B` only when that symbol exists in the index. Unmatched
securities are listed in `metadata.universe_coverage.excluded_tickers`; their security
type is not inferred and no insider score is assigned to them. Raw 13F holdings remain
unchanged.

Precomputed Confluence responses retain their UTC calculation date in `generated_at`.
`metadata.edgar_refresh_verified` attests completed SEC lookups in that bounded universe;
it does not imply exhaustive coverage or validation of the score. Cache reads retain that
date and expose `cache_status` and `cache_age_seconds`. A cache older than 26 hours, with
an invalid date, or without a calculation date is no longer attested as fresh. Failed
issuer or filing lookups abort precomputation and preserve the previous cache files.
One CLI refresh fetches the widest requested filing window first, with the existing cap
of 60 filings per issuer, then derives narrower windows by filing date. The institutional
snapshot is confined to that refresh. The receipt records
`issuers_reused` and retains the earliest lookup start; HTTP live requests do not reuse
these batch snapshots. Share classes mapped to the same SEC CIK reuse one issuer lookup
within the CLI refresh; each ticker retains its own institutional signal.

SEC submissions can list a company as a reporting owner of another issuer. Such Form 4s
are excluded from its score only when the ownership XML explicitly identifies that company
among the reporting owners. They are cached and disclosed by accession, actual issuer,
requested CIK and filing date in `metadata.edgar_refresh.non_issuer_filings`. Unknown
issuer mismatches still abort the refresh. The 60-document bound includes these inspected
reporting-owner filings; it does not promise 60 issuer-only filings or exhaustive coverage.

CLI refreshes keep validated Form 4 XML in `form4-filings/` next to the market DB
(`--form4-cache-dir` overrides this directory). Each document is saved atomically after
parsing and issuer validation, with its content hash and original UTC retrieval date.
Unfinished CLI runs also save completed issuer lists under `confluence-progress/` next
to the DB. These checkpoints are bound to the 13F scope, issuer mappings, methodology,
code revision and widest window; a process interruption resumes completed issuers
without fetching their lists again. A checkpoint is reused for at most 24 hours and
its XML is revalidated before scoring. Empty, successfully checked issuer lists are
saved too. Completing all windows closes the batch, so the next scheduled refresh checks new SEC
accessions. Corrupt, expired or incompatible checkpoints require a fresh issuer check.
Source documents and checkpoints are separate from the three public signal files,
which are published only after all requested windows have completed.
The SEC `primaryDocument` selects the raw XML directly, saving one directory request per
uncached document. The full institutional universe and SEC request rate are retained.
The scheduled worker and the CLI default to a 50-minute budget (`--confluence-budget-seconds`, exit
75), preserving progress before the service timeout. An incomplete issuer retains its
validated XML but must fetch its list again. A shared ingestion lock prevents concurrent
13F/Confluence SEC requests and database changes during a Confluence work slice.
`edgar_refresh.oldest_source_checked_at` records the oldest actual listing check used;
`generated_at` remains the calculation completion time. The API and deployment checks
reject a freshness attestation once the oldest source exceeds 26 hours.

On Zen, `13flow-confluence.service` runs independently from the daily 13F sync. Its timer
checks every 15 minutes after completion; `--confluence-if-due` avoids SEC requests while
published source checks are less than 20 hours old. Pending slices resume automatically.
This replaces Confluence's inline one-hour `timeout` during 13F ingestion. The activation
below installs both new units and disables inline Confluence in the 13F job.

Progress reports the current issuer and filing counts. The first failed issuer stops
the refresh with a bounded HTTP diagnostic, preserving the prior published signals.
The existing SEC request rate is retained; a long `Retry-After` stops the run rather
than retrying earlier than the server permits.

`deploy/deploy-code-safe.sh` places rollback copies in
`/var/backups/13flow-deploy` by default. It prepares that directory as
`root:root` with mode `0700` before copying code or stopping services, and
rejects unsafe ownership, permissions or symlinks in its fixed anchors.
An explicitly supplied `BACKUP_DIR` retains its existing behavior, including
the separate Confluence activation transaction. Existing backups are not
moved or deleted; this destination change does not add a retention policy.

For a Confluence release on Zen, use the versioned activation entrypoint from the exact
release checkout, with the SHA currently served by `/api/version` as `--previous-sha`:

```bash
sudo python3 -I deploy/activate-confluence.py --sha <release-sha> --previous-sha <served-sha>
```

It streams the refresh journal, qualifies candidate caches before publication, delegates
code deployment to `deploy-code-safe.sh`, runs public smoke checks, and restores the
previous release on failure. It reuses the installed ingest unit and its security
settings, refuses overlapping activation/ingestion, and preserves issuer checkpoints and
downloaded Form 4 documents after a failed attempt. During activation, the launcher
continues only planned exit-75 yields, up to 15 slices of 90 minutes (22.5 hours of
scan time). The temporary service timeout is three hours per invocation to allow for
imports and snapshot checks. Provider errors or a killed service stop activation.
Keep the launching terminal connected until final verification completes.

### Adding reporting managers

Limit `ADDITIONAL_MANAGERS` to the new legal filers for the release. Retain
prior batches in `VERIFIED_MANAGERS`. The general ranking and the Trump
cockpit share the quality gate. Only documented profiles also enter the cockpit.
Once the launcher supports `--add-funds`, use it with the full commit containing
the additions at the tip of main.

```bash
sudo /opt/13flow/deploy/13flow-deploy --add-funds "$SHA"
```

The staged release backs up the market database and works on a copy. It requests
the latest two reporting periods and their amendments only for verified managers
with no stored filings. Managers need two usable consecutive quarters to enter
the comparison. A new cockpit profile requires filings on file even if the
quality gate excludes it. The release checks the accepted set against Watch,
preserves existing exclusions and rejects an entirely ineligible batch.
The scheduled 13F sync continues to check existing managers for revisions.
Repeating an already active commit runs verification only.

The first normal Confluence run populates `form4-filings/listings/`. During staging,
`--reuse-form4-lists` accepts a list less than 20 hours old for the same SEC issuer
and sufficient date range. It checks the digest and revalidates the XML locally.
Missing, expired or invalid sources trigger a new lookup for that issuer. A cold
cache can still require a full Form 4 scan. All scores and Watch are rebuilt for
the new panel, retaining original source check times. The three windows, journal,
public API and installed Watch reader must pass the release checks.

The screen lives as a fifth dashboard tab. Production must use either a precomputed
`confluence-<window>.json` cache or the live provider. The live provider needs EDGAR access
for Form 4s:
```bash
SEC_UA="you@example.com" SMARTMONEY_CONFLUENCE_LIVE=1 python -m smartmoney.api --db demo.db
```
With no cache and no live provider, the endpoint returns `503 confluence_unavailable`. Use
`SMARTMONEY_CONFLUENCE_DEMO=1` only for explicit local demos. Evaluate hypotheses or fit
research weights with `python -m smartmoney.backtest` (synthetic demo only) — see
`FORMS4_INTEGRATION.md` and `VALIDATION_PROTOCOL.md` for the feature write-up and validation
contract.

Offline research/admin helpers:
```bash
python run.py --freeze-confluence-v1 docs/confluence_v1.json
python run.py --append-signal-history --cache-dir /var/lib/13flow --confluence-windows 30,90,180
```

## Valuation — current weights & implied P&L
A 13F reports value at *quarter-end*. To see what the book is worth *now* and the paper
P&L since the filing, revalue stored holdings at live prices:
```bash
python run.py --value "Berkshire Hathaway"                       # stooq (free, default)
python run.py --value "Berkshire Hathaway" --provider massive --fundamentals
python run.py --value "Berkshire Hathaway" --basis 2024-09-30    # value a specific quarter
```
Prices are pluggable: **stooq** (free, no key) by default; **massive** (Massive Market Data,
Polygon-shaped) with `MASSIVE_API_KEY` set, which also yields market cap and % of company owned.
Each priced line shows a **reconcile ratio** (reported ÷ shares×quarter-end-close): ~1.00×
means the CUSIP→ticker map is right; far from 1 flags a bad mapping. P&L is *paper* — it
assumes holdings are unchanged since the filing, which the 45-day lag guarantees they're not.

## 13F comparisons and Form 4 disclosures

The English and French cockpit pages are `/trump` and `/fr/trump`. The same
`level` filter works on `/api/trump`. Default `holdings` compares the selected
filers with the other comparable filers or the full panel. `issuers` intersects
current share positions with the verified 90-day Confluence snapshot for the
same input fingerprint. These views reuse the published Watch data.

The optional `level=capital` view accepts no other filters. It documents
1789 Capital, individual disclosures and links across both Trump terms.
The first-term profiles distinguish administration roles, a Federal Reserve
nomination, a previous employer and a White House consultation roster.
Only the explicitly registered 13F filers can enter the comparison.
The Sequoia notice points to SC US (TTGP) and adds no separate portfolio.
The dated portfolio, financing announcements, listings and Form 4 examples
are curated. A listing date does not date a fund exit.
Only direct prime contracts for reviewed recipients can be refreshed separately
with `--capital-only` on the existing evidence launcher. Each award is counted
once by signature date relative to the documented financing announcement,
including a distinct same-day bucket. The totals are revised net obligations
at review, not historical disbursements. Unverified coverage stays unavailable.
Neither the comparison scores nor the Watch panel consume this review.

For holdings, `summary` and `sectors.groups` report equally weighted means
and medians of the **unrounded** gaps in percentage points. For each symbol,
subtract the benchmark net rate from the selection net rate. Use the absolute
value of each gap for the magnitude view. `base=others` excludes the selection
and `base=global` includes it. Only the detail rows respond to `view`, `q`,
`page` and `sector` (SIC divisions A through J, `funds` or `unknown`). The
HTML controls `measure=signed` and `display=json` change the presentation.
The API always returns both measures. 13F positions describe quarter ends
and are reported with a delay.

The optional classification joins the [SEC company and fund directories](https://www.sec.gov/search-filings/edgar-search-assistance/accessing-edgar-data)
at observation time to [SEC submission metadata](https://www.sec.gov/data-research/sec-markets-data/financial-statement-data-sets).
The latest filing quarter with a single SIC code is used within the four
quarters ending on the panel date. Conflicts in that latest quarter remain
unclassified. Directory symbols can change over time. Fund shares are a
separate instrument group with no inferred industry exposure. All symbols
remain in the summary even if the sector file is missing, invalid or for
another quarter. In this case `sectors` is null and explicit sector queries
return HTTP 503.

For first load or retry on Zen, run `sudo /opt/13flow/deploy/refresh-sectors.sh`
after the code release. It reads the published panel quarter, checks the
shared SEC lock, reuses a valid quarterly snapshot or makes six bounded
metadata requests, then checks the result over HTTPS. The daily job also
attempts this step independently of the success of the optional owner feed.
The sector worker publishes only its own validated file by atomic replacement.
It never downloads 13Fs, rebuilds Watch or writes to the holdings database.

`people` lists distinct Form 4 and 4/A filings in a rolling 365-day window.
The register separates personal CIKs from institutional CIKs. Only confirmed
reporting owners present in the filing XML qualify. Joint documents count once,
even when several tracked people appear. Amounts are decimal strings in the
reported units. Missing fields are null. A transaction-code filter selects
documents and retains all their lines for context.

The daily job also updates this separate feed. To refresh **only** the named
Form 4 feed, run `python -m smartmoney.trump_form4` from the application root
in the existing ingest environment. It uses the configured SEC contact, the
shared ingestion lock and a maximum of one request per second. It never opens
the 13F database. An interrupted attempt keeps validated documents for reuse
and leaves the previous complete snapshot in place. After 48 hours the API
reports the feed unavailable until the next successful refresh.

For the first code-only deployment on Zen, let the registry activation finish.
The deployment checks the installed registry and the presence of filings for
all 45 managers under the release locks, before stopping any service. A single
quarter qualifies for this presence check. Comparison eligibility still comes
from the Watch panel. After the code deployment, run `sudo /opt/13flow/deploy/refresh-owners.sh`
to load the named filings and check the public page and API against the snapshot.
If the separate load fails, retry just that command when ingestion is idle.

`level=divergences` follows the first 100 absolute net filer gaps against the
other funds. An exact `q` returns the selected issuer’s signed awards and
reported purchases, newest first. `timeline` can filter the detail by source.
The list preserves the sign of the gap.
Both sources start on January 20, 2025 and show their respective review dates.
USD totals are decimal strings, with `null` for unavailable amounts. Federal
amounts are net obligations on new prime awards. Reported officer purchases use
non-derivative Form 4 code P and multiply the reported shares by the reported
unit price from the original SEC XML. Quarterly files locate purchases and
never supply the price used in monetary totals. The detailed view links to the award or filing. Joint reports,
unresolved amendments and purchases without a price have explicit coverage
indicators.

For documented groups, `smartmoney/trump_recipients.py` links the SEC issuer
identifier (CIK) to the legal entities in its filings and their USAspending
profiles. The collector checks each profile's name and unique entity identifier
(UEI) before querying awards. It accepts a related recipient only when the
federal hierarchy, award recipient and documented legal name agree. A historical
parent link alone is insufficient for these groups. The detail page shows
the sources and search perimeter. Affiliation reflects the cited disclosures,
which may differ from ownership on the signature date.

The collector counts a shared award only once. Unresolved cross-issuer matches
are excluded. A complete search with no awards in scope does not establish
that a group has no other federal contracts. Multipage results must reconcile
with the federal award count. Oversized searches leave the previous verified
record and its date in place, or remain unavailable.

The ±7 day view counts securities with both verified records among the original
top 100 after excluding identified fund shares. The second count is restricted
to securities with an officer purchase. Expand coverage to inspect the purchases
whose recipients still need checking. A checked search with zero contracts is
limited to its verified recipients. Unavailable data never supplies a zero.

The collector checks historical share classes against the CUSIPs and names
in the actual holdings. The dated exceptions in `smartmoney/trump_identity.py`
are restricted to one pair of quarter ends and link to SEC Schedule 13G
issuer records. A position may be present at only one quarter end. Conflicting
identifiers block the match. A reassigned symbol cannot supply a sector score
for an earlier owner.

For unresolved issuers the wider USAspending recipient directory can identify
a direct recipient with a matching US address and legal name. If the SEC business
address starts with a building name, a numbered street on the second line can
supply the address. City, state and ZIP must still match. Only federal
prime contracts are then queried by UEI. Historical SEC names may confirm an
award under the same UEI within their reported dates. An all-years child list
alone cannot extend a newly resolved direct recipient's scope.
If award discovery fails to identify a subsidiary, the collector can check
up to four names sharing the issuer's first word in the wider directory.
Each must appear in both annual lists, share the issuer's US address, and
have one confirmed parent. The contract check still runs separately by UEI.

The collector also checks the two most recent reporting periods for 10-K
Exhibit 21 and 20-F Exhibit 8, including amendments. For embedded 20-F lists
it accepts only an identified ownership table with a 100% interest. Parallel
paragraphs in an exhibit must align across columns. A former or trade name
in a legal name field cannot independently establish a match.

Before the first annual report, a recent S-1 Exhibit 21 can supply candidates
when the issuer has a single registration, a matching EFFECT notice and a
final 424B4 prospectus on the same SEC file number. The check excludes withdrawn
registrations and requires at least one independently verified award on or
after the prospectus filing date. The public detail links both filings.

The collector checks up to 400 names and their normalized variants, at most
four search terms per request. A separate limiter spaces subsidiary searches
by four seconds. A run can issue up to 40 such searches per issuer. Complete
batches are checkpointed privately for that UTC day and exact query set.
An interrupted run resumes at the first unverified batch. A truncated search
or an exhausted budget cannot supply an award count. These hits only identify
candidates. Inclusion requires a matching legal name, a verified
recipient profile with one unambiguous parent matching the issuer, and a
separate search by UEI. Only awards signed on or after the earliest matching
report date count. The detail view links the disclosures and identifies that
date. This conservative search can miss subsidiaries and ownership changes.

Cardinal Health uses an independent SQLite ledger for its two reviewed UEIs.
The first pass reconciles signature months and full-period counts. Later runs
replay modified awards with two days of overlap and rebuild mismatched months.
The snapshot records monthly net obligations and daily counts. Only a
completed, verified ledger is published, and the timeline reads at most
one page of awards at a time. A mismatch keeps the prior verified snapshot.
The ledger is limited to 100,000 results per recipient and month and two
million awards overall. Reserve disk space for the working copy, checkpoints
and immutable generations before the initial fill.

Run `python -m smartmoney.trump_evidence_refresh` from the application root with
the existing ingest environment and SEC contact. `--source contracts` and
`--source purchases` refresh each source independently. The collector reads the
verified Watch comparison and the existing 13F filings in read-only mode. It
reuses quarterly SEC archives, cached XML and same-day contract pages, then checks newer Form 4 filings
for the selected issuers. It shares the SEC ingestion lock, writes a separate
atomic snapshot and can be rerun after a work slice or source failure. The
cockpit reads this snapshot locally and shows source coverage per issuer.

On Zen, after the normal code deployment, run
`sudo /opt/13flow/deploy/refresh-trump-evidence.sh <full-deployed-sha>`.
Append `--contracts-only` to refresh federal awards and retain existing
Form 4 records and dates without downloading ownership filings.
Use `--priority-only` first for issuers with known purchases whose contracts
have yet to be checked, most distinct purchase days first. This leaves interrupted
checks and unresolved recipient identities aside. After the pause, use
`--retry-deferred` to retry one interrupted issuer per manual run, in one slice.
Use `--review-recipients` to recheck one unresolved recipient with purchases,
skipping negative checks already completed that UTC day with this matcher.
All three modes require and preserve verified Form 4 records and refuse to displace
an existing award with a conflicting new match. A general refresh can revisit
unresolved recipients and puts interrupted checks last.
The normal combined refresh is still needed for newly identified issuers
without Form 4 coverage. No command treats a failed provider call or an
unresolved recipient as evidence that no contracts exist.
The job reads the existing 13F and Watch databases read-only. The combined
job allows three 15-minute slices. Contracts alone can use up to twelve
slices and check CAH, PRIM and RYZ individually when present in the top 100.
USAspending requests are limited to one per second. A refusal, server error
or connection failure stops the job without an automatic retry. All contract
modes share a private pause deadline across restarts. The local minimum is
one hour for a 503 or connection failure, six hours for a 429 and 24 hours
for a 403. Repeated failures increase the delay up to 24 hours. A longer
`Retry-After` takes precedence. For older snapshots with an interrupted check
and no saved deadline, allow one hour from the snapshot's last write.
Resume manually after the UTC deadline shown in the journal.
The journal distinguishes elapsed timeouts, network errors, unreadable
responses, byte limits and HTTP status codes. It includes the operation
without exposing request bodies, response excerpts or headers.
The final check compares the public
ranking and sample timelines to the local snapshot, checks the filing journal
against Watch and l0g, and reports l0g Confluence health separately.

The Trump cockpit ranks unusual 13F movements within the original top 100.
Use `/api/trump?level=divergences&sort=anomaly` for the optional JSON view.
The default ranking, filing journal, Watch feeds and Confluence stay unchanged.
The offline panel publisher reuses local quarter ends to write
a separate `trump-history-v1.json` bound to the exact input digest and observation.
Missing weights, ambiguous splits during the comparison and sparse peers leave a score
unavailable. The score is a retrospective review aid, not a probability.

The fixed panel requires five continuous filers per group and holders on at
least one side of each quarter transition in each group. Each component is
ranked against at least 20 other issuers in the same two-digit SIC group or,
if needed, division. Peers include issuers outside the top 100. Each peer
contributes its highest-ranked share class. Points use the fraction below the
absolute value plus half of ties, with zero deviations worth zero. Components
are rounded to tenths before adding. Distance from the median of the previous
three net gaps contributes 50 points, current net gap 30 and the difference
in median portfolio weight changes 20. The weights are heuristic.

The entire ranking uses one method. With five continuous filers in each group
over five quarter ends, `anomaly_method=13f-sector-v1` uses the full history.
Otherwise `13f-sector-pair-v1` compares the latest two quarter ends with at least
five filers per group. It scores the net gap and median weight change gap
on 60 and 40 points (the same 30:20 ratio), with one gap and a null historical
median. Do not compare scores across methods. A missing, corrupt or mismatched
snapshot cannot trigger the provisional method. It leaves scoring unavailable.

Separately, compare awards signed one to seven days after each officer purchase
date in the report quarter or following 90 days against the preceding 26 weeks.
Keep the window beating the most prior weeks by count, breaking ties by count
then recency. The cockpit and `sort=cross` show obligations through the end
of each seven-day period. The original `sort=anomaly` API retains revised
totals for compatibility. This is a selected window, sensitive to seasonality and multiple
comparisons. Missing coverage, stale sources or unresolved purchase reviews
suppress the comparison. Neither event source changes the 13F score.

### Officer purchases within seven days of a federal award

The HTML view `/fr/trump?level=divergences&nearby=1#evidence-results` uses the
100 largest absolute 13F gaps to select securities. It then groups officer
purchases by security and trade date across the entire evidence period.
The links use `purchase_day=YYYY-MM-DD` to show that day's trades and awards
signed within seven calendar days on either side. An award can appear on
multiple cards. The sortable company totals still cover the whole period.

For a purchase on D, the baseline tests Monday through Friday dates in
[D−196, D−15]. Count how many of these 130 dates also fall within seven days
of an award. For the amount comparison, divide [D−189, D−8] into 26 consecutive
weeks and retain the weeks with positive net obligations. Both baselines
exclude the displayed window. Daily amounts come from actual awards only.
Monthly ledger totals cannot supply a weekly amount.

Priority requires fewer than 65 hits, at least four positive weeks and a
strict increase in obligations from [D−7, D−1] to [D+1, D+7]. The latter
amount must exceed at least 75% of positive weeks. Same-day signatures are
shown separately because their order is unknown. Unverified amounts, missing
plan flags, stale or incomplete coverage and unresolved filings block priority.
Only ordinary shares from filings with the trading plan box unchecked
contribute to the buyer count and purchase amount used for ranking.

Within each review tier, sort by fewer baseline hits, then greater share of
positive weeks beaten, more distinct qualifying buyers and higher qualifying
purchase amount. Break ties by recency and ticker. The cutoffs are editorial
heuristics. The windows overlap, award obligations can be revised, and the
comparison cannot establish advance knowledge or estimate a fraud probability.

### Financial futures in the Trump cockpit

The HTML view `/fr/trump?level=markets#cockpit` (or `/trump?level=markets#cockpit`)
compares asset managers and leveraged funds on four US markets from the
[CFTC TFF futures-only dataset](https://publicreporting.cftc.gov/stories/s/TFF-Futures-Only/98ig-3k9y/).
The bar is (long minus short) / open interest. Spreading cancels on the two
sides. The arrow shows the change in net contracts between the dated reports.
The three-year comparison takes one final observation per previous ISO week.
It requires 156 weeks and strictly more than 90% above or below the current
net share. A position can hedge a different exposure.

The ±7 day cards and purchase timelines select the last S&P 500 report known
strictly before the purchase date in New York. The CFTC historical dataset
provides creation and update timestamps. Use the latter to avoid backdating
revisions. For new Watch data, record first local observation, retaining
earlier versions. Exclude same-day releases, gaps and old observations.
The retrospective comparison covers the top 100, independently of awards.
For each issuer and purchase date in the 13F quarter, require a verified
issuer, a priced ordinary share purchase with the 10b5-1 flag explicitly
unchecked, coverage through quarter close and no outstanding filing reviews.
Compare the sign of the selection's 13F net filer count with the sign of
the preceding change in leveraged funds' net S&P 500 contracts. List opposite
signs alphabetically, with the latest matching purchase per ticker and a link
to the filing. These groups may overlap. The 13F comparison is retrospective.
This additional HTML context never enters the API, scores or purchase ranking.

For initial setup after code deployment, create the private cache and seed it
**once**, before enabling the offline copy. From the installed project root on
Debian, use the existing ingest account and the web reader's group.

```bash
sudo install -d -o flowingest -g flowapp -m 0750 /var/lib/13flow/trump-cftc
sudo -u flowingest -g flowapp .venv/bin/python -B -m smartmoney.trump_cftc_import --bootstrap
sudo install -o root -g root -m 0644 deploy/13flow-cftc.service deploy/13flow-cftc.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl start 13flow-cftc.service
sudo systemctl enable --now 13flow-cftc.timer
```

Stop on any error. The initial import makes one bounded request for the
history and timestamps missing from Watch. It refuses to overwrite a cache.
The timer only reads a local copy of Watch's positioning file via systemd,
with no external networking or additional group access for the web process.
Deploy the 13FLOW reader before enabling longer Watch histories. It accepts
up to 128 reports per market in Watch's 400-day window, including older v1
files. This limit applies to the incoming file, not to the local archive.
Invalid or regressing snapshots leave the last validated copy intact. After
36 hours without a fresh Watch snapshot the page flags the saved data.
Current positions disappear if the report is older than 11 calendar days.
The application still serves the comparison and its sources without this feed.

### Combined review score

The cockpit also offers `/api/trump?level=divergences&sort=cross`.
The original top 100, default response and `sort=anomaly` stay unchanged.
The combined view requires a 13F score, the same issuer CIK and a verified
quarter of awards with no excluded recipients. For awards signed in each
quarter, `cross.history` and `cross.previous_history` separate the original
obligation, signed changes through **that quarter's own close**, the latest
verified award total and the net change since close. `quarter_usd` and
`previous_usd` use the closing amounts. This is a reconstruction by action
date. A filing or correction may have become public later. A quarter-end
position cannot date a manager's order.

After deploying the code, use
`sudo /bin/bash /opt/13flow/deploy/refresh-trump-evidence.sh <full-deployed-sha> --history-only`.
This mode requests only [USAspending transactions](https://github.com/fedspendingtransparency/usaspending-api/blob/master/usaspending_api/api_contracts/contracts/v2/transactions.md)
on already identified awards, using [transaction search](https://github.com/fedspendingtransparency/usaspending-api/blob/master/usaspending_api/api_contracts/contracts/v2/search/spending_by_transaction.md)
for large sets. It prioritizes purchase windows, the two quarters and the
26 reference weeks. It never refreshes SEC filings, award lists or sales.
The same pause rules and 12-slice limit apply. Repeat the command to resume
after a pause. The separate `trump-obligations-v1.json` is bound to the
panel, issuer, award list and coverage date. Rerun after changing these inputs.
Ordinary page views never start a refresh.

An inconsistent transaction excludes the whole award. Independent awards
can still be checked in the same run. An action without a usable award
identifier stops the run before that page is accepted. A private checkpoint
defers unchanged rejected awards for 24 hours across work slices and restarts.
The journal counts rejections in this run in `unreconciled`, skips from
earlier runs in `deferred` and both in `remaining`. If gaps remain after the other work
finishes, the command reports incomplete coverage and exits nonzero.
Invalid pagination or three consecutive complete pages without a verified
award trigger a shared pause. A provider refusal still stops requests
immediately, including during a split search. No-match searches for more
than two awards never expand into individual requests. Use
`--history-only --min-reused-histories N` with the last verified total
to prevent a restart with fewer reusable histories.

For a read-only diagnosis on the server, run from `/opt/13flow`

```bash
sudo -u flowapp .venv/bin/python -B -m smartmoney.trump_history_diagnostics
```

Add `--details` for the signing date and full award ID of each missing history.
The report groups gaps by issuer, window, year, last known rejection and active
UTC deadline. It reads local snapshots only, even during a provider pause.
An older deferral may have no recorded reason. A gap without a rejection record
does not establish whether the award was requested. A provider interruption
never counts as an award rejection.

Each slice logs new counts by code in `rejection_reasons`. The private
`trump-evidence/obligations-rejections-v1.json` retains the first validation
failure from the last rejected attempt for the same issuer, cutoff and award.
It stores no raw responses and supplies neither amounts nor retry permissions.
Only a fully reconciled history closes a gap. A `diagnostic_error` means the
private record could not be updated. Retry deadlines remain independent.

After both cooldowns, each slice can prioritize up to two Defense Department
awards previously rejected for multiple initial transactions. Under
[DFARS PGI 204.606](https://www.acquisition.gov/dfarspgi/pgi-204.606-reporting-data.),
the same award can have distinct reports numbered 14 and 16. The collector
combines these reports for an action only when the initial pair shares the
award signature date, transaction IDs and modification dates are consistent,
and the complete total reconciles to the cent. One corroborating search must
match all rows and confirm the same full award ID and beneficiary UEI.
A recorded UEI conflict still needs transaction results that contain the UEI.
Both checks use the existing rate limiter and stop immediately on a provider
pause.

An award needs an original transaction, unique modifications, a complete
response and a sum that matches the award to the cent. Negative adjustments
reduce obligations. The amounts are neither payments nor contract ceilings.
The cockpit shows the last ten amendments and links to the source for the rest.
Weekly amounts also stop at the end of each window, including control weeks.
Missing transactions leave affected amounts unknown. Monthly ledger totals
alone never supply transaction histories. A verified empty period counts as zero.

The heuristic `13f-contracts-officers-v2` uses four components rounded to tenths.

- **70 points for 13F** from the unchanged industry score times 0.7.
- **10 for seasonality** from the fraction of positive net obligations above
  the same quarter a year earlier, with a zero floor on the prior amount.
  One comparison cannot establish recurring seasonality. Both quarters must
  be fully covered, including each Exhibit 21 recipient's start date.
- **10 for economic weight** at one point per 10 basis points of verified
  annual revenue, capped at 100 basis points. Quarterly commitments are
  neither annualized nor treated as earned revenue. Use the latest annual USD
  10-K or 10-K/A available before the quarter, 350–380 days long, ending
  within 550 days of the cutoff. In SEC-only mode, match
  [SEC Company Facts to the issuer's submissions](https://www.sec.gov/search-filings/edgar-application-programming-interfaces)
  by CIK, accession, form, period end and filing date (`source: "sec"`).
  When an entire 10-K is missing from those US GAAP facts, check its extracted
  XBRL instance for a consolidated USD amount (`source: "sec-xbrl"`).
  [Total Revenues](https://xbrl.fasb.org/impguidance/Rev2_TIG/revenue_2.pdf#page=47)
  takes precedence over its customer-contract component. Conflicting totals
  or an amendment without matching annual facts leave the amount unknown.
  The separate dual-source mode requires agreement with
  [Massive income statements](https://massive.com/docs/rest/stocks/fundamentals/income-statements)
  on the CIK, period end and whole-dollar amount and retains `massive_filed`.
  [Later comparative disclosures](https://massive.com/knowledge-base/article/does-massive-provide-the-filing-date-for-any-financial-reports)
  can leave the denominator unavailable. Zero or negative net obligations
  earn no points even without a verified denominator.
- **10 for timing** from the best seven-day window following an officer's
  ordinary share purchase **in the report quarter**. Count award signatures
  on days 1–7 only. Award `10 × max(0, weeks beaten − 13) / 13` against the
  prior 26 weeks. Require coverage through seven days after quarter end.
  Exclude a whole [Form 4](https://www.sec.gov/files/form4.pdf) if it declares
  a Rule 10b5-1 plan. An unchecked box does not establish discretion.
  Unknown flags can only increase the upper bound. Distinct dates compete
  for one bonus. More dates give more chances to find an unusual week.

Stale sources (over seven days) or unresolved reviews cannot earn points.
Unknown components retain their possible range. `cross.score` is null when
`min` and `max` differ. Sort on `min`, with unavailable rows last. A missing
or incompatible reference file leaves local seasonality available.

After deployment, run `sudo /opt/13flow/deploy/refresh-trump-evidence.sh <full-deployed-sha> --score-sec`
to update just `trump-context-v1.json`. This reads the existing panel, awards,
local XML and [SEC quarterly submissions](https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets).
No 13F, Form 4, contracts or Exhibit 21 documents are downloaded. The worker
reuses verified revenue for the same panel and only requests missing annual
references for issuers with positive quarterly obligations. This mode never
calls Massive, even with credentials configured. Use `--score-only` for the
existing dual-source check on missing references. Without Massive access,
that mode leaves uncovered revenue unavailable and never silently switches sources.
Run again after an evidence update to pick up newly cached plan declarations.
Web reads never call a provider. The launcher checks the published ranking
and verifies the Watch and l0g journal alignment.

## Watch feeds

`GET /api/watch/v1/confluence` reads the existing 90-day cache. It returns the original totals,
the classification and insider activity of **every** signal in order, and up to 100 detailed
records. Each index row contains the ticker, category, label, purchases and sales in USD,
buyer count and C-suite buyer count. Incomplete checks, sources older than 26 hours and
responses above 2,000,000 bytes are unavailable. The original Confluence and filing journal
routes remain independent.

`GET /api/watch/v1/panel` returns the observation time in UTC, five quarter ends, comparable
fund counts, breadth and a list of SHA-256 digests. Read each `?page=<digest>` and verify the
digest of its decoded JSON bytes before using the set. A changed page, a partial download,
a filing journal mismatch or a snapshot older than 36 hours requires a fresh manifest.
The pages are public and identical for all consumers. Match personal lists locally.

After a single-fund or full 13F sync, or a completed 90-day precompute, the ingest process updates
`watch-v1.db` in the cache directory. The source database opens read-only. Changed filings
and newly resolved symbols update the portfolio cache. History, pages and the journal cursor
commit together. Each symbol carries up to ten changes since its baseline. The feed
allows up to 48 pages at 1,900,000 bytes each and 20,000 symbols. If a budget is
exceeded, the transaction aborts and keeps the previous snapshot; it never
shortens histories to fit. The database keeps the complete history. Dates refer to
observations, filings and quarter ends. No trade date is inferred from a 13F.

To build the panel offline, run `python run.py --db <database> --watch-panel` as the ingest
user with the normal cache configuration and a populated filing journal. This does not
contact EDGAR or advance Form 4 timestamps. The next complete Confluence refresh reuses
its checked Form 4 documents for issuer purchases. An error in this extra calculation is
logged separately and does not invalidate the original caches.

The optional `--watch-reference N` command uses `MASSIVE_API_KEY` to enrich up to 100
pending public symbols per run. It spaces requests by 13 seconds, saves completed symbols
in `watch-reference.json` and stops on provider errors. Re-run `--watch-panel` afterwards.
[Massive Ticker Overview](https://massive.com/docs/rest/stocks/tickers/ticker-overview)
provides the dated SIC description and USD market cap when available.
[A complete split history](https://massive.com/docs/rest/stocks/corporate-actions/splits)
blocks comparisons across split dates. Without it, shares remain unadjusted and flagged.
A share ratio at least 1.45 or at most 0.69 with reported value within 20% of the previous
quarter also blocks the comparison. This heuristic cannot detect every corporate action.

### Portfolio weight changes

The offline `--watch-panel` step also saves paired positions alongside the panel.
It reuses the stored filings and leaves Watch pages, scores and the journal unchanged.
`/api/exposure?ticker=NFLX` reports the latest two comparable quarters and filing links.
The stock, signal and Confluence views show the net filer count alongside changes
in the share of each filer's disclosed 13F portfolio. One percentage point equals
100 basis points. A change in weight can reflect valuation or other holdings.
Quarter-end snapshots cannot identify trades or execution prices.

Each filer holding the security in either quarter contributes one observation to
the mean and median. Entries start at zero and exits end at zero. Missing filings
are excluded. The original participation rate keeps all comparable filers in its
denominator. In `/api/trump?view=weight`, the gap equals the selection's mean change
minus the benchmark's mean change, for securities represented in both groups.
`view=divergent` finds opposite signs for net count and mean change within either group.

Optionally run `python run.py --db <database> --exposure-prices` with `MASSIVE_API_KEY`.
This separate batch uses [unadjusted US closes](https://massive.com/docs/rest/stocks/aggregates/daily-market-summary)
and [split records](https://massive.com/docs/rest/stocks/corporate-actions/splits).
The USD estimate multiplies the change in reported shares by the last available
market close at quarter end. A missing close leaves the estimate unavailable.
A known split excludes the security from the weight comparison. No provider
request is made by the web views or the offline panel refresh.

## Persistence & cross-fund screens
Snapshots are stored in SQLite so diffs and multi-fund questions become queries.
```bash
python run.py --sync "Berkshire Hathaway" --enrich      # backfill one fund
python run.py --sync-all --max-quarters 12 --enrich     # backfill everything
python run.py --buys 2024-12-31 --min-funds 3           # who's BUYING (diff-based)
python run.py --consensus 2024-12-31 --min-funds 3      # who's HOLDING (pure SQL)
python run.py --quality --db smartmoney.db              # DB-only data-quality warnings
python run.py --preflight --db smartmoney.db            # DB-only production readiness checks
python run.py --timeline "Berkshire Hathaway" --cusip 037833100   # conviction over time
```
`--sync` only fetches filings not already stored, so re-runs are cheap and pick up just
the newest quarter. The `--buys`/`--consensus`/`--timeline` screens are pure DB reads —
no SEC_UA needed once data is synced.

## Operator preflight
`run.py --preflight` is an offline release gate. It never calls EDGAR. It checks deploy SHA
traceability, opens the market DB read-only, verifies the `latest_filings` view has content,
summarizes data quality, verifies the Pro DB is writable, checks active Pro keys and recent
audit rows, and, when a token is provided via environment, validates the Pro API contract
in-process without putting the token in shell history. In rsync-style deployments without a
`.git` directory, the CLI reads the deployed SHA from the systemd drop-in
`/etc/systemd/system/13flow.service.d/version.conf`.

```bash
SHA=<deployed-git-sha>

printf "API token: "
read -r -s SMARTMONEY_PRO_TOKEN
printf "\n"
export SMARTMONEY_PRO_TOKEN

sudo -E /opt/13flow/.venv/bin/python /opt/13flow/run.py --preflight \
  --db /var/lib/13flow/13flow.db \
  --pro-db /var/lib/13flow-pro/13flow-pro.db \
  --require-pro \
  --expected-sha "$SHA"

unset SMARTMONEY_PRO_TOKEN

sudo -E /opt/13flow/.venv/bin/python /opt/13flow/run.py --preflight --preflight-json ...
```

## Public smoke test
`deploy/smoke-public.sh` is the crawler-visible release gate. It makes live HTTP calls to the
public site or staging, but never calls EDGAR. It fails if the root page regresses to
`SAMPLE DATA`, auth/checkout copy appears in the open build, FAQ/Legal show legacy text,
legacy page aliases stop redirecting to canonical URLs, public JSON contracts break, MCP
disappears, or a private MCP tool is exposed on the default public surface. It also checks
that the Watch panel is available and matches the stream and cursor of the filing journal.

```bash
EXPECTED_SHA=<deployed-git-sha> /opt/13flow/deploy/smoke-public.sh
SITE=https://staging.13flow.eu EXPECTED_SHA=<sha> /opt/13flow/deploy/smoke-public.sh
```

The public smoke now prints a timing summary and slow checks so a longer release gate can be
distinguished from slower production routes. For a focused latency guard, run the lightweight
public perf smoke after the functional smoke:

```bash
/opt/13flow/deploy/perf-smoke-public.sh
SAMPLES=7 WARN_MS=1500 FAIL_MS=3000 /opt/13flow/deploy/perf-smoke-public.sh
```

## Open build (public, read-only — no auth, no Stripe, no browser alerts)
There is a first-class **open mode** for a public deployment that exposes only the read-only
screens (Consensus / Funds / Compare / Confluence) with no accounts and no payment.
`--open` is kept for compatibility; Core V1 always registers only the public/Pro controlled
pilot surface:
```bash
SMARTMONEY_OPEN=1 SMARTMONEY_DB_READONLY=1 python -m smartmoney.api --db demo.db
# or: python -m smartmoney.api --db demo.db --open --readonly
```
Core V1 does not register browser auth, billing or subscription routes
(`/api/auth/*`, `/api/billing/*`, `/api/subscriptions`, `/api/alerts/*` return
404, not 401). `SMARTMONEY_DB_READONLY=1` opens SQLite read-only so the public web process
cannot write the market database, and the dashboard auto-detects the build via `/api/config`.
The Pro API is separate: run it in the dedicated `13flow-pro.service` with
`SMARTMONEY_PRO_API=1`; `/api/pro/v1/*` writes only to `SMARTMONEY_PRO_DB`, not to the
read-only 13F data DB, and the public `13flow.service` should keep no Pro DB write path. A complete
**Debian + Apache** deployment kit (gunicorn systemd unit with a sandbox,
Apache TLS reverse-proxy vhost with a GET-only method allow-list + HSTS/CSP, an ingest user
separated from the web user, and a scheduled refresh) lives in [`deploy/`](deploy/) — see
[`deploy/INSTALL_DEBIAN_APACHE.md`](deploy/INSTALL_DEBIAN_APACHE.md).

## Architecture
- `edgar.py` — rate-limited client (8 req/s, under SEC's 10/s ceiling), CIK resolution,
  submissions feed, locates + downloads the holdings XML.
- `parser.py` — namespace-agnostic info-table parser → raw holdings.
- `portfolio.py` — aggregates rows to one line per (CUSIP, put/call), normalizes value units, weights.
- `figi.py` — **CUSIP → ticker** via OpenFIGI v3: batched, rate-limited, 429-aware,
  no-exchCode fallback, persistent disk cache.
- `resolver.py` — long-tail resolver chain (OpenFIGI → CUSIP-prefix → SEC name → manual),
  confidence + provenance, retryable cache, coverage reporting.
- `diff.py` — classifies moves by **share count**: NEW / EXIT / ADD / TRIM / HOLD.
- `db.py` / `amendments.py` — **SQLite store**: preserve raw filings, compose declared
  amendments, and SQL screens (consensus holdings, conviction timeline, holders, AUM timeline).
- `analytics.py` — **consensus buys/sells** across funds (diff-based, the sharper screen).
- `prices.py` — pluggable price/fundamentals providers: `StooqProvider` (free) + `MassiveProvider`.
- `valuation.py` — revalue a stored portfolio at current prices: current weights, implied
  P&L since quarter-end, reconcile check, % of company owned.
- `registry.py` — superinvestor seed list (CIK is the stable key).
- `tracker.py` — wires it together: `sync_fund` ingestion + freemium gating (free = 3 funds).
- `channels.py` — delivery channels: console / webhook / email (+ callable for tests).
- `alerts.py` — `AlertEngine`: diff-carrying alerts, persistent dedup, priming, paid-tier gate.
- `api.py` — controlled-pilot Flask JSON API over the store; serves public pages and Pro API routes.
- `netsec.py` — egress safety: SSRF guard for webhook URLs + email-recipient validation.
- `pro.py` — Pro API keys, scopes, persistent rate limits, and request audit.
- `forms4.py` — Form 4 discovery by issuer CIK + ownership-XML parser (open-market P/S), XXE-hardened.
- `crosssignal.py` — Confluence engine: 13F accumulation × insider buying → scored, classified signal.
- `backtest.py` — rank-IC / quantile-spread harness + coordinate-ascent research optimiser.
- `api_signals.py` — read-only `GET /api/signals/confluence` blueprint (live + sample providers).
- `dashboard.html` — single-file research app source; served at `/app`, with `/dashboard.html` redirecting there.
- `faq.html` — branded FAQ / explainer source, served at `/faq`; `/faq.html` redirects there.

See **`SECURITY.md`** for the threat model, the audit findings, and deployment hardening.

## Gotchas this code already handles (and the ones it doesn't)
**Handled:**
- Mandatory `User-Agent` + 10 req/s limit on EDGAR.
- **Value units changed in 2023**: pre-2023-01-03 `<value>` is in *thousands*, after it's
  *whole dollars*. Normalized by submission date (report date only if unavailable).
  Same-quarter discrepancies near 1,000× are quarantined, never silently rescaled.
  At least three matching peer funds within 5% of the median and three divergent
  securities covering at least 80% of comparable names are required.
- Multiple rows per security are aggregated. Options and reported principal amounts
  remain in portfolio values and are excluded from long stock signals. The API reports
  principal amounts as `principal` with `shares` set to null.
- The expanded registry uses full SEC submissions and the ordinary ranking. A manager
  needs two adjacent usable quarters. A cover mismatch, confidential omission or
  unreconciled table prevents publication of the affected comparison. A supplemental
  amendment repeating a majority of prior positions with identical quantities and
  values (at least two positions) is held for review. A restatement can replace it.
- A 13F-HR/A restatement replaces the earlier disclosure. Additional holdings
  require a base and consecutive amendments. Audit missing chains without writing
  or contacting EDGAR: `python -m smartmoney.repair --db smartmoney.db`.
- Movements require two usable consecutive quarter ends for one CIK. Empty
  disclosures and changes of reporting manager are not purchases or exits.
  `/api/data-quality` separates current exclusions, history and reporting changes.
  Confluence and Watch check the active 13F input fingerprint before serving scores.
- **CUSIP → ticker** via OpenFIGI: batch 100 jobs/req with key (5 without), v3 `warning`
  = no-match handled, 429 backoff, results cached to disk so steady-state cost ≈ only new CUSIPs.

**Not handled yet (the real work ahead):**
- **No-match CUSIPs.** OpenFIGI resolves the vast majority of 13(f) securities, but expect a
  long tail (some bonds, units, recently-issued names) to come back empty — they're cached as
  misses and worth a periodic re-sweep.
- **The 45-day lag.** 13F is filed up to 45 days after quarter-end, so no alert is ever
  trade-fresh — the edge is being first to the *filing event* and to a clean diff, not to price.
- Confidential-treatment requests can delay/omit positions; backfill when the amendment lands.
- Pre-2013 filings are plain-text tables, not XML — this parser targets the XML era.

## Roadmap toward the product
1. ✅ CUSIP→ticker enrichment (OpenFIGI) — `figi.py`. Next: join price/market-cap.
2. ✅ Persistence (SQLite) + cross-fund screens — `db.py` / `analytics.py`.
3. ✅ Price / market-cap join — `prices.py` / `valuation.py` (current weights, implied P&L).
4. ✅ Real alert delivery — `alerts.py` / `channels.py` (diff payload, dedup, channels, paywall).
5. Freemium server-side: gating logic lives in `tracker.Tier` (fund limit + alerts flag).
6. ✅ UX layer — `api.py` + `dashboard.html` (consensus, fund pages, compare, alert feed).

When you outgrow SQLite, the swap to Postgres is mechanical: the schema uses standard
window functions + one view, and the repository is plain SQL (no ORM lock-in).

## License

13FLOW is licensed under the **GNU Affero General Public License v3.0** (AGPL-3.0-or-later).
If you run a modified version on a network server, you must make the complete source
available to its users. See [LICENSE](LICENSE).

Data: SEC EDGAR (US public domain). 13FLOW is an analysis screen, not investment advice.
