# Decisions log

Non-obvious choices, with date and reason (CLAUDE.md §2.7). Newest last.

## 2026-12-18 — Tier 0

### Pilot LAD codes (verified live)
Verified against ONS *Local Authority Districts (May 2026) Boundaries UK BGC*
(ArcGIS FeatureServer, `LAD26CD`). All 27 codes exist. Two differ from older
lists: **Barnsley is E08000038** and **Sheffield is E08000039** (recoded after the
2019 boundary change; E08000016/E08000019 are retired). North Yorkshire is the
single unitary E06000065 (since April 2023).

"North Yorkshire" means the unitary council plus York. Middlesbrough
(E06000002) and Redcar and Cleveland (E06000003) are in ceremonial North Yorkshire
but are **not** in the pilot. North Lincolnshire and North East Lincolnshire
(in the Yorkshire and the Humber region) are also excluded. To add any of them,
add the code to `config/scope.yaml` and re-run `00 setup`.

### Boundary product: BGC (generalised, 20 m)
The scope polygons are buffered by 5 km before clipping, so full-resolution
(BFC) boundaries add storage without changing which features are kept. The 27
pilot LADs take about 23k vertices. The URL and vintage live in
`config/scope.yaml`. A newer vintage means a config change only.

### Boundaries requested in EPSG:4326, transformed by PostGIS
The ArcGIS layer is natively EPSG:27700, but its GeoJSON output is requested as
4326 (GeoJSON's CRS), and `geom_27700` is computed with `ST_Transform`. Without the
OSTN15 grid the transform is accurate to a few metres. That doesn't matter at a 5 km buffer. Agents
that need survey-grade 27700 should read the source's native 27700.

### Added tables: `admin_areas`, `scope_areas`
§4.6 needs LA polygons and a buffered clip area, but §8 has no table for them.
`admin_areas` holds one row per LAD. `scope_areas` holds one buffered union
polygon and bbox per scope (`pilot`, `national`). The bbox feeds pyogrio's coarse
read and the polygon feeds the exact clip (`Scope.bbox_27700()`,
`Scope.clip_gdf()`). Both are rebuilt by `agents.la_boundaries`.

### Run status for a deadline stop: `partial`
A run that stops at its own deadline is recorded as `status='partial'`,
`detail.reason='deadline'`, and **exits 0**: stopping on time is normal, and the
next run resumes. Drift is only evaluated for complete runs (`run.complete()`),
and snapshot history uses only `status='ok'` runs. The storage guard's 800 MB
warning also uses `partial` (`detail.storage='warn'`).

### Drift: minimum history
Snapshot drift needs at least 3 earlier successful runs before it can warn.
Otherwise the first few runs of a new job would compare against nothing.

### R2 lifecycle: no Infrequent Access transition
Cloudflare's R2 pricing page (checked 2026-12-18) says "the free tier only
applies to Standard storage, and does not apply to Infrequent Access storage".
IA also has a 30-day minimum storage charge and retrieval fees. So only the
`tmp/` 7-day expiry, plus aborting stale multipart uploads, is applied
(`scripts/r2_lifecycle.py`).

### Migrations use a separate owner connection
`python -m agents.migrate` reads `MIGRATE_DATABASE_URL` (the owner role) so that
the `DATABASE_URL` used by agents can stay least-privilege (§9). Migrations
are recorded in `schema_migrations` with their sha256. A migration edited after
it was applied logs a warning instead of being re-run.

### Failure issues and heartbeats
The failure step opens one issue per agent (label `ingest-failure`) and
comments on it for repeat failures. Exit code 2 gets a "drift warning" title.
Heartbeats use healthchecks.io slug pings (`$HEARTBEAT_URL/<agent>?create=1`,
`/fail` on failure). This is one check per agent, which is finer than one per
workflow, so a chained job that never starts also goes quiet and alerts.

### `timeout_min` input
GitHub expressions can't do arithmetic, so `_run_agent.yml` takes `timeout_min`
as well as `deadline_min` and fails fast unless `timeout_min >= deadline_min + 8`.

### User-Agent contact
The contact address comes from the repository variable `BOT_CONTACT` (not a
secret, not hard-coded). If it isn't set, the UA is `UK-PFAS-Research-Bot/1.0`.

### Action versions
`actions/checkout@v4` and `astral-sh/setup-uv@v5` as in the spec. They weren't
re-checked against the latest releases from the build environment. Bump them
when convenient.

### CI database image
`postgis/postgis:17-3.5` (tag checked on Docker Hub). Keep its major version in
step with the Neon project's Postgres version. (Superseded below, on the same day.)

## 2026-12-18 — Neon setup

### Project and versions
Linked with `neon init` to project `odd-tree-09576278` ("Plundr pfas"), branch
`production`, `aws-eu-west-2`, **Postgres 18**. Neon's extension table lists
PostGIS 3.6.4 for PG18, so CI now uses `postgis/postgis:18-3.6` (tag checked) to
match. `neon.ts` declares Postgres only (no Auth, Data API or Functions).

### Driver and connection type
Kept `psycopg` 3, as Neon's skill says to keep the existing driver. The agents are batch
jobs on GitHub Actions with one connection per run, transactions over a page of
work, and multi-statement migrations. That's the "direct" case in Neon's pooled-vs-direct
table, so `connect()` prefers `DATABASE_URL_UNPOOLED` and warns on a `-pooler`
host. `agents.migrate` refuses a `-pooler` URL. A 30 s `connect_timeout` covers
a compute waking from scale-to-zero.

### `.env.local` loading
`neon deploy` / `neon env pull` write `.env.local`. A small loader in
`_common.load_env_files()` reads `.env.local` then `.env` without overriding
existing variables (no python-dotenv dependency), so Actions secrets always win.

### Least-privilege role is created by SQL, not a migration
`sql/roles/ingest_role.sql` is applied by hand per branch. It needs a password step
through `neon roles reset-password`, and roles are per-branch on Neon, so it doesn't
belong in the numbered migrations. It was rehearsed on local Postgres with a
stand-in `neondb_owner`. `ingest` reads and writes rows, can't CREATE or TRUNCATE,
and picks up later tables through default privileges.

### npm scripts
`package.json` exists because `neon.ts` needs `@neon/config`. Its scripts (`build`,
`test`, `migrate`, `boundaries`, `selftest`) are thin wrappers over `uv`. The
pipeline itself stays Python.

### Connections fetched from the Neon API in Actions
Neon's GitHub integration put `NEON_API_KEY` (secret) and `NEON_PROJECT_ID` in the
repo. The workflows use them to fetch direct connection strings per run
(`neon connection-string <branch> --role-name <role>`), so no database password
is stored in GitHub. The cost is one `npx neon` call (a few seconds) per job.
00 setup rotates the `ingest` password through Neon (`neon roles reset-password`)
in Neon's documented order (NOLOGIN + grants, reset, LOGIN). Agents always fetch
the current one. Explicit `DATABASE_URL` / `MIGRATE_DATABASE_URL` secrets still win.

### `ARCHIVE_MODE=skip` before R2 exists
So the Neon setup can be run before Cloudflare R2 is configured, agent runs on
GitHub without R2 secrets skip raw archiving. Nothing goes in `raw_objects`, so
the sha256 dedupe doesn't later stop the real upload.

### Action versions bumped (Node 20 deprecation)
The first Actions run warned that Node 20 actions are deprecated. Checked each
`action.yml`: `actions/checkout@v5` and `astral-sh/setup-uv@v7` run on node24
(`setup-uv@v6` is still node20). `enable-cache` still exists in setup-uv v7.

### R2 bucket
`uk-pfas-raw` on the personal Cloudflare account, which already had R2 enabled
(the other account visible to the login didn't). Location hint `weur`, close to the
Neon project in `aws-eu-west-2`. Default jurisdiction, not `eu`: the UK isn't in the
EU jurisdiction, and `eu` changes the S3 endpoint. Lifecycle rules were set with
`cf r2 buckets lifecycle replace`, keeping Cloudflare's default multipart-abort rule.

## A1 ea_daily_watcher (2026-12-18)

### Endpoints (checked live 2026-12-18)
- **CKAN:** `data.gov.uk/api/action/package_search` now redirects to
  `ckan.publishing.service.gov.uk/api/action/package_search`. The config uses the
  target host directly. `q=PFAS` returned 7 datasets. Paging is by `start`/`rows`.
- **GOV.UK search:** `/api/search.json?q=PFAS&order=-public_timestamp` returned
  `total: 210` with 10 results by default. `count` goes up to 1500 (1501 gives 422),
  so one `count=1000` request covers the whole result set. `fields=` cuts the
  response to what's stored. Fetching everything, rather than the newest N, means
  results dropping out of a window can't later reappear as "new".
- **EA engagement page:** the spec doesn't give the URL. It is
  `engageenvironmentagency.uk.engagementhq.com/ea-role-with-pfas` (EngagementHQ).
  It answered 200 to the bot user agent. There is no robots.txt (404). The page
  holds the text twice: `.truncated-description` and `.full-description`. Only
  `.full-description` (from config) is fingerprinted.
- Fixtures: `tests/fixtures/ckan_package_search_pfas.json` (organisation contact
  emails replaced with `redacted@example.invalid`), `govuk_search_pfas.json` and
  `ea_engagement_pfas.html`.

### Fingerprints keep their items
`sync_state.last_hash` holds the fingerprint hash and `extra.items` holds the items
behind it, so the issue can list what was added (new key) or updated (same key, new
`metadata_modified` / `public_timestamp`). Titles don't affect the hash. HTML items
are the main content's text blocks and links. Dates, times and whitespace are
removed. Outlook "safelinks" wrappers are unwrapped so the real URL is compared.
mailto/tel links are dropped and `redact_personal()` runs over the text. Removed
items are logged but never alerted.

### Alert first, then commit
A changed watch's new state is committed only after the issue was opened. If GitHub
refuses, the run fails and the next run reports the same diff again. Without a
GitHub token (local runs) changed state isn't committed, so a developer's run can't
swallow the scheduled run's alert. The first run per watch records a baseline and
alerts nothing. The issue title carries the date: a same-day rerun comments on that
day's issue, and a new day opens a fresh one, so news isn't buried in an old thread.

### Blocked page
401/403/429 from the HTML page (`block_ok` in config) is recorded as
`extra.status='blocked'` with the last good items kept, and the run still succeeds.
Other errors (including CKAN/GOV.UK failures) fail the run (exit 1) after the other
watches are saved.

### No R2 archive for the watcher
The responses change every day (search scores and so on) and the fingerprint is
the useful product, so nothing is archived. Deadline 5 min, timeout 13 min.
