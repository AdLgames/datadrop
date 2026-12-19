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

## A2 ea_landfills (2026-12-18)

### Sources and formats (checked live 2026-12-18)
- CKAN records `historic-landfill-sites1` and
  `permitted-waste-sites-authorised-landfill-site-boundaries1` (Environment
  Agency). Each record lists GDB, GeoJSON, GeoPackage and Shapefile ZIPs on
  `environment.data.gov.uk/api/file/download?...`. The agent picks the resource
  whose name ends `.gpkg.zip` (from config) at runtime through `package_show`.
- GeoPackage because it is one file, typed (real dates) and EPSG:27700. pyogrio reads
  it in place from the ZIP (`/vsizip/`): nothing is extracted. Sizes are 14 MB
  (historic, 19,853 features) and 1.3 MB (authorised, 1,652 features). This is far
  under the 100 MB streaming limit, but the download is still streamed to disk.
- WFS and OGC API endpoints exist too. They were not used: the spec asks for the bulk
  file, and a file gives one sha256 to archive and resume against.

### Licence: EA Conditional Licence, not OGL
Both records carry the Environment Agency Conditional Licence plus special
conditions: (1) the licence lasts one year from supply, and (2) the data contains
personal data (sites run by individuals or partnerships), and the licensee is
responsible for compliance with data protection law. The licence page allows
copying, adaptation and commercial use, with the attribution "Contains Environment
Agency information © Environment Agency and/or database right". `review_by`
(2027-12-01) is the yearly re-check of these conditions. The monthly download
restarts the one-year term.

### Personal data handling
- Address columns (`site_add`, `licholdadd`, `siteopadd`, `site_*`, `site_pcode`) are
  never read into rows. The polygon locates the site.
- Operator and licence-holder names pass through `redact_operator()`. In the pilot
  run every kept name was a company or public body.
- **If any named operator/holder of a site was redacted, the site name is dropped
  as well.** Pre-licensing site names are often a farm or owner's name ("X's Farm"),
  and where a person ran the site their name is likely to be in it. Sites with no
  named holder keep their name (mostly place names). Pilot result: 1,332 of 4,258
  sites have no name.
- The committed fixtures are a small real subset around York and Hull. Every non-corporate
  holder is replaced with "J Smith t/a Smith Skips", the matching site names with
  "Synthetic Farm Tip", and every address with "REDACTED".

### Keys, geometry, status
- Historic: `hld_ref` (unique). Authorised: `lic_epr` (EPR permit reference).
  2 of 1,652 permits have two polygons. They are dissolved into one MultiPolygon, so
  the key stays the permit.
- `make_valid()` (shapely), then keep only polygon parts. Everything is stored as
  MultiPolygon in `geom_27700`, with `geom` produced by PostGIS `ST_Transform` to 4326.
  The hash includes the sha256 of the geometry WKB, so a redrawn boundary counts as a
  change.
- Scope clip keeps whole polygons that intersect the buffered scope. They are not cut.
- `status`: historic layer → `historic`. Authorised `status` is mapped in config:
  Issued/Effective/(Part) Suspended/Consolidated → `active`; Closure/Expired/
  Superceded → `closed`. The raw value stays in `attrs.permit_status`. An unmapped
  value is stored as NULL with a warning.
- `confidence` 0.4 (historic) and 0.5 (authorised) are placeholders until the analysis
  layer defines a scoring. `location_confidence='exact'` (1:10k boundaries).
- Features that vanish from a later snapshot are kept, with their old `last_seen_at`.
  Views should filter on the latest run when "current" matters.

### Resume and drift
One AgentRun per layer (`ea_landfills:historic`, `ea_landfills:permitted`), sharing
one process deadline. Batches of 500 in id order. Each batch commits with
`cursor_val = last id` and `extra.sha256`. A rerun on the same file continues after
the cursor. A new file starts again. The resumed run carries forward `rows_seen` from
the checkpoint, so the snapshot drift check compares whole snapshots, not the tail
end. Pilot: 3,922 historic + 336 authorised features. `pfas_features` is 17 MB
including indexes. Both runs take about 12 s in total, most of it the download.

## A3 receptor_zones (2026-12-18)

### Sources (checked live 2026-12-18)
| Layer | CKAN / product | Key | zone_type |
|---|---|---|---|
| `spz` | `source-protection-zones-merged1` (EA) | derived (below) | `spz1`–`spz4`, `spz1c`–`spz3c` |
| `wfd_river` | `wfd-river-water-body-catchments-cycle-4-classification-2025-full-resolution` | `water_body_id` | `wfd_river` |
| `wfd_gw` | `wfd-groundwater-bodies-cycle-4-classification-2025-full-resolution` | `water_body_id` | `wfd_gw` |
| `op_catchment` | `wfd-surface-water-operational-catchments-cycle-4` | `opcat_id` | `op_catchment` |
| `rivers` | OS Downloads API, product `OpenRivers`, GeoPackage | `id` | → `river_network` |

- All five are OGL v3. The EA layers carry the EA attribution; OS Open Rivers carries
  "Contains OS data © Crown copyright and database right 2026".
- **WFD from the EA's CKAN files, not Catchment Data Explorer downloads.** The EA
  publishes the same Cycle 4 (2025 classification) water bodies and operational
  catchments as full-resolution GeoPackage ZIPs on data.gov.uk, with stable package
  names. CDE offers per-catchment CSV/shape exports behind a UI, which is harder to
  automate and gives no single file to hash.
- OS Open Rivers: the OS Downloads API lists each format with an md5. The agent picks
  the GeoPackage (52 MB ZIP, 121 MB `.gpkg`), streams it to disk, checks the md5 and
  reads the `watercourse_link` layer in place through `/vsizip/`.

### Aquifer designation is not open data (blocked)
The spec lists EA Aquifer Designation (bedrock and superficial). It is BGS/EA data
under the **BGS Digital Data Licence**, not OGL: it is free to view on MAGIC, but a
download is charged (about £0.35/km² for commercial use) and non-commercial users
have to apply to the EA. Both layers are in `config/receptors.yaml` with
`enabled: false` and are never run. To add them later: get a licence, record it in
`config/sources.yaml`, and flip `enabled`. SPZs (which are OGL) cover the main
groundwater-protection question for the pilot in the meantime.

### SPZ ids and c-zones
- The merged SPZ layer has no id column, only `number` (`1`, `2`, `3`, `4`, `1c`,
  `2c`, `3c`). The key is `"{zone_type}:" + sha256(original WKB)[:20]`. A redrawn
  zone therefore appears as a new row, and the old one is pruned (below). That is
  the right outcome for a snapshot.
- Exact duplicate polygons (same zone type and geometry) collapse to one row.
- `1c`/`2c`/`3c` are the EA's "subsurface activity" zones. They are kept as their own
  zone types (`spz1c` etc.), not merged into 1–3.
- 2 SPZ geometries in the GB file are invalid. `make_valid()` repairs them.

### Snapshots are pruned (migration 002)
Unlike landfills (where `status` and `last_seen_at` say a site is old), a receptor
zone that disappears from the source no longer exists. `sql/002_receptor_tracking.sql`
adds `first_seen_at`/`last_seen_at` to `receptor_zones`, and `source_id`, `flow_dir`,
`form`, `content_hash`, `first_seen_at`/`last_seen_at` to `river_network`.
- Every row in the current snapshot gets `last_seen_at = now()` (unchanged rows are
  touched, not rewritten).
- When the whole snapshot has loaded, rows of that source with `last_seen_at` older
  than the snapshot's start are deleted, in the same transaction as the final
  checkpoint.
- **Safety:** pruning is skipped (and logged as `prune_skipped`) if the new snapshot
  has under 70% of the previous one's rows. A broken or truncated file then cannot
  wipe the table; the snapshot drift check will usually fire on the same run.
- The spec's `sql/002_views.sql` analysis layer becomes `sql/003_views.sql`.

### River network direction
`river_network.from_node → to_node` is always downstream. OS Open Rivers publishes
`flow_direction`. For `in opposite direction` links (1 in the pilot) the agent swaps
`start_node`/`end_node` and reverses the line. The published value stays in
`flow_dir`. The recursive upstream walk in the views can then follow `to_node =
from_node` without special cases. `name` is `watercourse_name`, else the alternative
(Welsh or Gaelic) name. `form` is `inlandRiver`, `lake`, `tidalRiver` or `canal`.

### Simplification and originals
- Polygons are simplified at **5 m** in EPSG:27700 (`preserve_topology=True`), then
  `make_valid()` and keep polygon parts, as the spec asks. The tolerance is
  `simplify_tolerance_m` in config.
- The unsimplified originals in scope are written to R2 as GeoParquet
  (`{layer}_{scope}_original.parquet`, zstd, rows sorted by key so the file is
  byte-identical when nothing changed, which lets `archive_file` dedupe it). The raw
  ZIPs are archived too (`receptor_gpkg`, `river_gpkg`).
- The content hash uses the sha256 of the **original** geometry, so changing the
  tolerance does not count as a source change. To apply a new tolerance, clear the
  layer's `sync_state` and rows, or wait for the next source change.

### Storage (pilot, 27 LADs)
| Layer | Rows | Notes |
|---|---|---|
| spz | 937 | spz1 675, spz2 219, spz3 39, spz1c 1, spz2c 2, spz3c 1 |
| wfd_river | 754 | 29 MB of geometry |
| wfd_gw | 45 | |
| op_catchment | 89 | 12 MB of geometry |
| rivers | 17,512 | |

`receptor_zones` is 50 MB and `river_network` 30 MB with indexes (local PostGIS; the
whole pilot DB including landfills was 97 MB). A full run takes about 44 s; a rerun
writes 0 rows.

**5 m barely simplifies the WFD river catchments:** vertices fall only from 1.93 M to
1.49 M (−23%). At 10 m they fall to 422 k (−78%) and at 20 m to 199 k. National
coverage at 5 m would come close to Neon's 1 GB on its own. 5 m stays for the pilot
(per spec); revisit before `RUN_SCOPE=national`, where 10–20 m is the likely choice
(the R2 originals keep full detail either way).

### Shared helpers moved to `_common`
`clean_value`, `ckan_resource`, `os_download`, `md5_file`, `gpkg_path_in_zip`,
`polygonal` and `load_snapshot` (batched snapshot load with cursor resume, rows_seen
carried forward, optional guarded prune) now live in `_common`. `ea_landfills` was
refactored to use them, with no change in behaviour (its tests are unchanged apart
from the patch target).

### Schedule
Runs in `05 monthly bulk` after landfills (`needs: landfills`, but `if:
!cancelled()` so a landfill failure does not block it). One AgentRun per layer
(`receptor_zones:spz` … `receptor_zones:rivers`) sharing one 20-minute deadline;
one layer failing does not stop the others, and the process exits with the worst
code.

## A4 fidra_tfa_seed (2026-12-19)

### Source and licence (checked 2026-12-19)
- The Fidra / University of York TFA survey is now published as Stanforth, R. D. et al.
  (2026) "National-scale monitoring reveals widespread trifluoroacetic acid (TFA)
  contamination in UK surface waters", *Environ. Sci.: Processes Impacts*,
  doi:10.1039/d6em00715e (online 11 Nov 2026).
- **Licence:** the article PDF says "Licensed under CC-BY 4.0"; Crossref's licence field
  says CC BY 3.0. Either way reuse is allowed with attribution, so this is the "store
  the data" case of §6 A4, not "citation only". The attribution string is in
  `config/sources.yaml` (`fidra_tfa`).
- **Open point:** the supplementary-information PDF carries the journal's standard
  footer "This journal is © The Royal Society of Chemistry" and states no licence of
  its own. The paper's data statement says the data supporting the article is in the
  SI, and the article is CC BY, so the SI is treated as CC BY. `review_by` 2027-06-01
  is the reminder to confirm this with the authors or RSC before anything is published.
- The earlier Fidra project report (Li et al. 2025) has only regional summaries and is
  "© The Author(s)", reproduced with permission; it is not used as a data source.
- Sample-level data: SI Table S3, one row per sample: Sample ID, latitude, longitude,
  river, region, season, TFA (ng/L, or "<LOD"), the study's imputed value, modelled
  discharge. 214 samples, 54 sites, 32 rivers, 47 below LOD.

### Manual seed instead of a download
pubs.rsc.org answers 403 to automated requests (checked from this container and
through a separate fetcher; GitHub runners are assumed to be blocked too), and no
copy exists on Zenodo, figshare or the York, Glasgow or Cardiff repositories. The user
downloaded the SI in a browser; it was uploaded to R2 as
`seed/fidra_tfa/stanforth2026_tfa_si.pdf` (566,339 bytes) on 2026-12-19. The agent
reads the single `.pdf` under `seed/fidra_tfa/`, checks it against the pinned sha256
in `config/fidra_tfa.yaml`, archives it to `raw/fidra_tfa/...` and parses it. A
different file stops the run until someone checks it and updates `expected_sha256`
and `expected_rows`. `--file PATH` reads a local copy instead (local runs).

### Parsing
pdfplumber text, regex per row, between the "Table S3:" and "Table S4:" captions (so
the Table S1 field blanks and the Table S7 covariate rows, which reuse sample IDs, are
never read). The region is matched against a configured list (an unknown region fails
the parse); the river name is what lies between the longitude and the region. Short
alphabetic lines under a row continue its river name ("River Derwent / York",
"Kilmarnock / Water"). Checks: exactly `expected_rows` samples, unique IDs, one
position per site, all points inside the UK.

### Mapping to water_samples
- `source_record_id` = Sample ID (e.g. `UK_Y_WI_5`); `site_code` = the ID without the
  season (`UK_Y_5`), the same site in every season.
- `site_name` = river, with the York campaign suffix dropped ("River Foss York" ->
  "River Foss"; the printed value stays in `attrs.river_name_reported`).
- `medium` = `river`, except "Cardiff Bay Wetlands" = `wetland`.
- **Dates:** the SI gives seasons only. The Fidra report gives the months (July 2022,
  October 2022, January 2023, April 2023; all samples within one month of each other).
  `sampled_at` = the 1st of that month, UTC, with `attrs.sampled_at_precision =
  'month'`. Views must not treat these as exact days.
- **Values:** `result_value` = `value_ng_l` = the reported ng/L. "<LOD" gives
  `is_below_lod = TRUE`, `result_value` NULL (nothing numeric was reported) and
  `value_ng_l` = the LOD, 37.4 ng/L (paper §2.2; LOQ 74.9 ng/L, and quantified values
  under it get `attrs.below_loq`). The study's imputed value for <LOD samples is kept in
  `attrs.imputed_ng_l` only: it is a model estimate, not a measurement.
- `determinand` = `TFA`; `determinand_code` = `2872`, the EA code for trifluoroacetic
  acid (set in A5, so the two sources join on the code; the next 09 seeds run rewrites
  the 62 rows once).
- Geometry: the published WGS84 point.

### Migration 003
`water_samples` had no `attrs` or seen dates. `sql/003_water_samples_tracking.sql`
adds `attrs JSONB`, `first_seen_at`, `last_seen_at`, plus indexes on
(source_id, last_seen_at) and (source_id, site_code). A5 will use the same columns.
The analysis views move again: they become `sql/004_views.sql`.

### Scope and result
Scope filter as everywhere: points inside the buffered pilot polygons. Pilot: 62 of 214
samples. West Yorkshire: Aire (2 sites), Calder, Colne (16 samples). York area: Foss
(4 sites), Ouse (5), Derwent (3) (46 samples). 5 are below the LOD. A rerun writes 0
rows. `water_samples` is 192 kB.

### Schedule
`09 seeds` workflow, `workflow_dispatch` only (a one-off), deadline 5, timeout 13.

## A5 ea_water_quality (2026-12-19)

### API (checked live 2026-12-19; answers open question 1)
- The old Water Quality Archive API was retired. The new one is the **Water Quality
  Explorer / Archive API v1.3.1** at `https://environment.data.gov.uk/water-quality`
  (OpenAPI at `/water-quality/api/swagger`). No key, no auth header.
- Endpoints used: `GET /codelist/determinand` (JSON-LD, `limit` ≤ 250, `skip`; the
  `prefLabel` filter is a contains search on the preferred label only) and
  `POST /data/observation`, which takes a GeoJSON Polygon/MultiPolygon (lon/lat) as the
  body and `determinand`, `dateFrom`, `dateTo`, `skip`, `limit` as query parameters.
- Format by content negotiation: `Accept: application/x-jsonlines` allows `limit` up to
  2,500 (JSON-LD only 250). The response carries `x-total-items`, `x-page-skip`,
  `x-page-limit` and `content-crs`. We send `Accept-Crs: 27700` and check `content-crs`
  so eastings/northings are never read as lon/lat.
- Limits found by trial, none documented:
  - a multi-point query over more than one year answers **400 "maximum temporal range
    is 1 year"**, so the agent walks 365-day windows;
  - 159 comma-separated determinand codes in the query string (794 chars) answer **502**;
    120 codes (599 chars) work. Codes go in chunks of ≤ 450 chars (2 chunks today);
  - the codelist answers **429** at 0.8 s spacing and still does at 2 s with a 1 s
    backoff. `sources.yaml` now allows per-source `retry_base_s` and `max_attempts`; this
    source uses 2 s between calls, a 5 s backoff base and 7 attempts. `Retry-After` is
    honoured when sent.
- The spec's spacing (0.8 s) is a minimum; 2 s is used for every call.

### Polygon query instead of per-point
The spec says list the sampling points in scope, then query each point. The live API
takes a polygon, so one query per (year window, code chunk, page) covers the whole pilot:
about 50 calls for the full 2003–2026 backfill instead of several thousand per-point
calls. The polygon is the pilot scope (the buffered LA union from `scope_areas`)
simplified by 250 m to keep the request body small (208 vertices, 4.5 kB). Every record
is then clipped locally against the exact buffered polygon, like the other agents; the
number dropped is recorded per window so the drift check stays exact.

### Determinands
- Matching rules live in `config/determinands.yaml`:
  - `label_patterns` (case-insensitive, on label and alt label): perfluoro,
    fluorotelomer, trifluoroacet, GenX, HFPO;
  - `acronym_patterns` (case-sensitive, not inside a longer word): PFOS, PFOA, PFHxS,
    PFNA, PFBS, PFAS, TFA. Case-insensitive "TFA" matched "Intact faeces"
    (`IntactFaeces`), hence case-sensitive with word boundaries;
  - `include_codes`: PFAS the patterns miss: 2871 trifluoromethanesulfonic acid, 2979
    DPOSA, and F-53B / 9Cl-PF3ONS variants (2906, 2918, 2982, 2993);
  - `exclude_codes`: 9154 Intact faeces, as a belt-and-braces guard.
- 159 determinands resolve from the 8,082-entry codelist today; the list is in
  `resolved:` in the same file (made with `--resolve-determinands`) so it can be
  reviewed in git.
- At run time the resolved set is cached in `sync_state` (`ea_water_quality:determinands`)
  and re-resolved when older than 30 days or when the rules change. If the codelist
  cannot be read, the run carries on with the cached set (or the yaml snapshot) and
  records `determinands_stale`. Added or removed codes are recorded in the run detail.
- When the code set changes, the observation backfill restarts from `backfill_from`, so
  a newly matched determinand gets its history. Rows already loaded are skipped by hash.
- The codelist refresh is 33 pages and, with the 429s, takes a few minutes once a month
  (7.5 minutes on the first GitHub run). The yaml snapshot carries `resolved_on` and
  `resolved_rules` (a hash of the rules); while it is under 30 days old and made by the
  current rules, a first run seeds the cache from it instead of walking the codelist.
  A test fails if the rules change without the snapshot being regenerated.

### First GitHub run failed: Neon closed the idle connection (2026-12-19)
The first `03 weekly water` run spent 7.5 minutes on the rate-limited codelist with its
DB connection idle; Neon suspended the compute and terminated the connection
(`AdminShutdown`), so the next write failed, and so did recording the run row. Fixes in
`_common.AgentRun`, for every agent:
- before using a connection it owns that has been idle more than 2 minutes, it pings it
  (`SELECT 1`) and reconnects if the server closed it, between transactions only;
  `detail.reconnects` counts this;
- if the connection is lost under a run, the run row is still written on a fresh one.
A connection passed in by the caller (tests) is never replaced.

### Keys, values, time
- `source_record_id` = the observation's own id, shortened from its URL to
  `point/sample/determinand` (e.g. `AN-HUMB7702/2094354/9276`). No hash fallback needed.
- `result` is a string. `<`, `>`, `<=`, `~` are split off as the qualifier;
  `result_value` is the number as reported, `unit` as reported, `attrs.result_reported`
  the original string. `<` sets `is_below_lod` and `value_ng_l` holds the LOD.
  Non-numeric results are kept with `result_value` NULL.
- `value_ng_l` uses `ng_per_l` in `config/water_quality.yaml` (µg/L ×1,000, mg/L ×10⁶,
  ...). Mass-per-mass units (sediment, biota) stay NULL: they are not ng/L.
- `phenomenonTime` has no zone. EA samplers record UK local time, so it is read as
  Europe/London and stored in UTC (summer samples move back one hour).
- `medium` comes from `sampleMaterialType` via the ordered regex list `medium_rules`
  (sediment, soil, sludge, leachate, trade_effluent, effluent, groundwater, river, canal,
  lake, estuarine, sea, potable, biota, else `other`). The reported material is kept in
  `attrs.sample_material`. Views must filter on `medium` and never mix media.
- Geometry: the sampling point's easting/northing (EPSG:27700), stored as 4326.

### Personal data
The first live run showed that many groundwater sampling points are private boreholes,
wells and springs named after the farm or house, often with the full postal address
("… FARM, …, WHITBY YO22 …"), and their point type does not say "private". So
`site_name` is an allowlist: it is kept only for point types matching
`named_point_type_patterns` (`^FRESHWATER`, `^SALINE WATER`, water-company sewage
discharges), and even then dropped if it has a postcode or matches the
`personal_patterns` in `config/redaction.yaml` (now exposed as `looks_personal()` in
`_common`). Groundwater, trade discharges and every other type get NULL. `site_code` and
the coordinates are kept: they are the EA's public sampling-point ids and positions,
needed for the analysis, and the name can always be looked up from the EA by code if
a reviewer needs it.

### attrs kept small
`attrs` holds only `qualifier`, `sample_material`, `sampling_purpose`, `point_type`, and
`result_reported` when the result was not a number. Site-level fields (area, sub-area,
status) are one call away by `site_code`, and the coordinates are in `geom` (they are
still part of `content_hash`, so a moved point is rewritten). The first live run, with
everything in `attrs`, put 688 bytes per row on disk.

### Backfill, lookback, drift
- First runs backfill from 2003-01-01, one year window at a time, resuming from the
  checkpoint `window|chunk|skip` (committed with each page). Once the end is reached,
  later runs start at today − 120 days, so late-loaded or corrected results are picked
  up; unchanged rows are skipped by hash.
- Drift (incremental, §4.2): the source total (sum of `x-total-items` for the windows
  read in this pass, less the records dropped by the local clip) against the DB count
  for the same period. Zero new rows is not a warning.

### Volume and storage
Live local run against the pilot (27 LADs), 2026-12-19:
- Full backfill 2003-01-01 → 2026-12-19: **72,221 observations**, 679 sampling points
  (349 with a name kept), in about 7 minutes plus about 4 minutes for the monthly
  codelist refresh, so it fits in one 20-minute run (it would resume if not). About 40
  HTTP 429s along the way, all absorbed by the retries.
- By medium: groundwater 38,794, river 29,766, biota 1,373, estuarine 1,174, lake 529,
  effluent 300, trade effluent 180, other 94, sea 11. 86% of results are below the LOD.
  All water results are in µg/L (converted to ng/L); biota is µg/kg (`value_ng_l` NULL).
- Most rows are recent: 2021 3,273; 2022 6,726; 2023 7,473; 2024 15,844; 2025 17,398;
  2026 15,921. Before 2021 there are 0–1,050 a year.
- Second run: starts at today − 120 days, reads 3,033 records, writes 0, in 4 seconds.
  Source total = DB total in both runs (no drift); nothing was dropped by the local clip.
- **Storage:** `water_samples` 56 MB (37 MB table + 19 MB indexes, about 520 bytes a
  row); 69 MB before `attrs` was trimmed. Pilot total in Neon is now about 150 MB.
  National coverage would be several times this; revisit (drop the biota or pre-2010
  rows, or move old years to R2 Parquet) before going national.
- Weekly growth: roughly 300–400 rows (15–20k a year in the pilot), about 10 MB a year.

## A6 ea_registers (2026-12-19)

### API (checked live 2026-12-19; answers open questions 2 and 3)
- EA Public Registers Online: OpenAPI 3.0.3 at
  `https://environment.data.gov.uk/public-register/api-spec` (rendered at
  `/view/api-reference`). No key. Registers: waste-operations, end-of-life-vehicles,
  industrial-installations, water-discharges, radioactive-substance,
  waste-carriers-brokers, waste-exemptions, water-discharge-exemptions,
  scrap-metal-dealers, enforcement-action, flood-risk-exemptions.
- Each register has a paged `/{register}/registration` (JSON/CSV/RDF, `_limit` ≤ 10,000,
  `_offset`) **and a bulk download** `/downloads/{register}`: a ZIP with the whole
  register for England as CSV plus a licence note. All are small (water discharges
  9.4 MB, 117,731 rows; the rest under 1 MB) and download in about a second.
- **Bulk download instead of paging** (the spec says paginated pulls with 0.5 s delays and
  a cursor per register). One request per register gives a complete, consistent
  snapshot; it is archived to R2 and loaded with `load_snapshot` (batch + checkpoint
  together, resumable, prune of rows that left the register). The whole run takes about
  70 seconds.
- **Enforcement register (open question 3):** it exists: "Enforcement Action against
  Corporate Entities", 7,696 court cases and enforcement notices 1998–2026 (offender,
  address, date, legislation, action type, agency function). It is OGL. It has no
  coordinates and no permit number.
- **Document links (open question 2, the A10 gate):** only industrial installations have
  them (`Document URL`, 1,798 in England, **374 in the pilot**), so the gate (≥ 20) passes.
  They are gov.uk publication pages for permit decisions (e.g. "environmental permit
  issued – EPR/…/V005"), whose PDFs (permit, variation notice, decision document) are
  listed by the gov.uk content API (`/api/content/<path>` → `details.attachments`).
  They are **not** compliance assessment reports (CARs); A10 should treat them as permit
  documents. The URLs are kept in `attrs.document_url`, not in `raw_objects`: that table
  needs an object key and sha256, which exist only once A10 downloads a file.

### Registers loaded
| register | source_id | pilot rows | location |
|---|---|---|---|
| industrial installations | ea_reg_installations | 1,001 | EA grid reference |
| water discharges | ea_reg_water_discharges | 13,810 | EA grid reference |
| waste operations | ea_reg_waste_operations | 1,630 | EA grid reference |
| scrap metal dealers (sites) | ea_reg_scrap_metal | 212 | postcode (postcodes.io) |
| enforcement actions | ea_reg_enforcement | 1,142 | postcode in the address |

- **End-of-life vehicles is not loaded separately:** every one of its 1,504 permits is in
  the waste-operations register (matched on the EPR permit reference), with a grid
  reference there.
- Not loaded (not PFAS-relevant or no site): radioactive substances, waste
  carriers/brokers, waste exemptions, water discharge exemptions, flood risk exemptions.
- Water discharges: domestic discharges (site type "Domestic activities"), septic tank
  and trench-arch effluent, and land spreading (pesticides, sheep dip) are dropped
  (34,084 rows in England). Revoked consents are kept with `status = 'revoked'`
  (7,900 of the 13,810 in the pilot): a past discharge point is still a potential source.
- `category = 'permit'`, `subcategory` per register, except enforcement:
  `category = 'enforcement'`, `evidence_type = 'regulatory_action'` (a recorded
  regulatory event, not a co-location). Status: active / revoked / closed / suspended /
  expired from each register's own fields; enforcement rows are `recorded`.
- Keys: the register's own number. A number on several rows (one water permit with
  several outlets; a scrap licence on two sites) gets a suffix from a hash of the row's
  location, so it stays stable between runs.

### Licences
The ZIP's licence note links the data.gov.uk record that holds the conditions:
- Installations, waste operations: EA Conditional Licence with special conditions:
  internal or personal use, one-year term (waste operations also: contains personal
  data, the licensee is responsible under data protection law).
- **Water discharges: "you must not publish the Information in any way"**, one-year
  term, restricted because of personal data. Nothing from this register may appear in
  any published output (the phase-2 viewer included) without the EA's written
  permission. Recorded in `sources.notes`.
- Scrap metal dealers, enforcement actions: OGL v3.
- `review_by` 2027-12-01 for all; the weekly download restarts the one-year terms.

### Personal data
As in A2, plus:
- Addresses and postcodes are never stored, for any register.
- Holder names pass through `redact_operator()`; if any holder is redacted, the site name
  is dropped and `attrs.holder_redacted = true`. Any kept site name with a postcode or a
  personal pattern is dropped too.
- Registers without a grid reference (scrap metal, enforcement) are located from the
  holder's address, which for an individual may be their home. **Only corporate holders
  are loaded from these** (scrap: the business name; enforcement: the offender). Scrap
  "Collector" licences (mobile collectors, often a home address) are dropped.
- The committed fixtures are small real subsets around York and Hull with every address
  replaced by "REDACTED" (postcodes kept for the corporate postcode-located rows only),
  and every non-corporate holder by "J Smith t/a Smith Farms" / "J Smith".

### Geocoding: postcodes.io (interim)
Scrap-metal and enforcement postcodes go to postcodes.io: bulk `POST /postcodes` (100 a
call) for live postcodes, then `GET /terminated_postcodes/{pc}` one by one for retired
ones, but only in postcode areas (the letters, e.g. `HU`) where a live postcode fell in
scope; the area only decides what to look up, the scope polygon still decides what is
kept. Enforcement goes back to 1998, so many postcodes are retired: 98 found that way, 929
not found at all (dropped; counted in the run detail). Enforcement addresses may be an
office rather than the site: `location_confidence = 'approx'`; scrap sites
`'site_postcode'`. Only postcodes are sent. To be replaced by ONSPD once A8 loads it.

### Confidence (placeholders)
Per register in `config/registers.yaml`: if any rule matches, the highest matched rule
wins, otherwise the register's base. Installations by EPR Schedule 1 section in the
activity text (2.3 surface treatment of metals/plastics 0.8; 4.x chemicals 0.7; 6.4/6.5
textiles, coatings 0.7; 5.2 landfill 0.7; 6.1 paper 0.6; other waste 0.5; metals 0.4;
6.9 intensive farming 0.1), water discharges by site/effluent type (landfill leachate
0.7, sewage treatment and trade effluent 0.5, storm overflows 0.4), waste operations by
site type (landfill 0.7, hazardous 0.6, soils/sludge/compost 0.5). Matched tags go to
`attrs.pfas_tags`. To be tuned when the analysis views exist.

### Live local run (pilot, 27 LADs)
17,795 rows in about 70 s (enforcement 48 s of it, mostly retired-postcode lookups). The
second run writes 0. `pfas_features` grows by 13 MB.

### Schedule
`02 weekly EA core`, Mondays 02:17 UTC, deadline 20, timeout 28. One AgentRun per
register (`ea_registers:<register>`), snapshot drift per register.

## Analysis views: `sql/004_views.sql` (2026-12-19)

### Name and shape
- The spec's `sql/002_views.sql` is `sql/004_views.sql`: 002 and 003 were taken by the A3
  and A4 tracking migrations, and migrations apply in file order.
- `v_upstream_sources(site_code)` takes arguments, so it is a **SQL function**, not a
  view: `v_upstream_sources(p_site_code, p_max_km DEFAULT 10, p_buffer_m DEFAULT 500,
  p_snap_m DEFAULT 250)`. `site_upstream_sources` holds the same for every
  surface-water site at the defaults, rebuilt weekly.
- **`site_upstream_sources` is a table, not a materialised view.** Since PostgreSQL 17,
  `CREATE`/`REFRESH MATERIALIZED VIEW` run with `search_path = pg_catalog, pg_temp`.
  PostGIS and these functions live in `public`, so the first version (a materialised
  view) failed in CI on PostgreSQL 18 (`relation "water_samples" does not exist`) while
  passing locally on 16. `refresh_analysis_views()` now truncates and refills the table
  with its own fixed `search_path`. Reproduced and checked against the CI image
  (`postgis/postgis:18-3.6`).
- `v_source_indicators` (new) puts `pfas_features` and `companies` in one shape, so every
  view treats both alike. **It must stay flattenable**: every column typed explicitly in
  both UNION ALL branches and no WHERE clause. With a WHERE clause PostgreSQL could not
  pull the union up, the spatial joins fell back to sequential scans, and one site's
  upstream search took 2.6–5.6 s instead of 15–50 ms.
- `companies` gets a `geom_27700` point column and GiST index (A8 fills it), so companies
  join like every other layer. The view gives them `source_id = 'companies_house'`,
  `category = 'company'` and `sic_weight` as their confidence: A8 must use that id.
- Plain views where they are fast enough (`v_sources_in_spz` about 40 ms,
  `v_pfas_site_summary` about 40 ms for the whole pilot); only the all-sites upstream
  results are stored.

### Evidence type and confidence on every row
| view | evidence_type | confidence |
|---|---|---|
| v_sources_in_spz | `co_location` | indicator confidence × location weight |
| v_upstream_sources / site_upstream_sources | `upstream_co_location` | indicator confidence × location weight |
| v_pfas_site_summary | `measurement` | 1.0 (reported results) |

- The indicator's own `evidence_type` and `confidence` are kept beside them
  (`indicator_evidence_type`, `indicator_confidence`), e.g. `regulatory_action` for
  enforcement rows.
- Location weight (`location_weight()`, placeholders): exact 1.0, site_postcode 0.8,
  approx 0.6, registered_office 0.4, unknown 0.5. Change it with `CREATE OR REPLACE` in a
  later migration.
- Distance does not lower the confidence; `along_river_km` and `offset_m` are returned
  so a reader can weigh it. To revisit with the confidence placeholders (A6).

### v_sources_in_spz
- One row per (indicator, SPZ polygon), using `ST_Intersects` in EPSG:27700. SPZs nest
  (SPZ1 inside SPZ2 inside SPZ3), so an indicator appears once per zone it touches;
  `innermost` marks the tightest one. The subsurface-activity zones (1c–3c) are ranked
  separately (`subsurface_zone`).
- `relation` is `within` or `overlaps` (landfill polygons can cross a zone edge).
- All statuses are kept (revoked permits, closed landfills): a past activity is still a
  potential source indicator. `status` is in the row.

### v_upstream_sources
1. The site is the latest **surface-water** sample point of that `site_code` (river,
   canal, lake, estuarine, wetland: `surface_water_media()`). Groundwater, effluent,
   sediment and biota points are not on a river line, and return nothing.
2. It snaps to the nearest `river_network` edge within 250 m (`snap_m` is returned).
3. A recursive CTE walks upstream (`to_node = from_node`; A3 stores every edge in the
   downstream direction) until `p_max_km`. Each path carries the edges it has used, so
   loops in the network (braids, canals) cannot recurse forever; each edge keeps its
   shortest distance.
4. Indicators within `p_buffer_m` of those edges, each once, at its shortest distance
   along the river (`along_river_km`) with its distance from the river (`offset_m`).

Limits, all to keep in mind when reading results:
- The walk stops at the edge of the loaded network (pilot scope + 5 km).
- Indicators at `along_river_km = 0` are beside the sampling point and may be on either
  side of it.
- Results are only as good as the snap: a sampling point on a drain or ditch that OS
  Open Rivers does not map may snap to the wrong channel or not at all. In the pilot,
  314 of the 351 surface-water sites snap (median 4.3 m); 37 are more than 250 m
  from a mapped river. All 16 Fidra sites snap to the river they are named after.
- OS Open Rivers is a 1:15,000–1:25,000 centreline network: lakes are centrelines,
  and culverted or minor drains are missing.

### v_pfas_site_summary
- One row per `source_id`, `site_code`, `medium` and `determinand_code`. **Media are
  never mixed** (A5).
- `value_ng_l` holds the LOD for below-LOD results, so `max_detected_ng_l` and
  `median_detected_ng_l` use detected results only, and `min_lod_ng_l`/`max_lod_ng_l`
  give the LOD range. Sediment and biota (mass per mass) have no ng/L values; their
  `units` are listed.
- `month_precision_dates` flags the Fidra samples, whose dates are months only (A4).
- Grouping is by the EA determinand code, and the EA uses separate codes for one
  compound's forms (e.g. PFOS as "Perfluorooctylsulphonate anion", "Perfluorooctanesulfonic
  acid (linear)" and "(branched)"). Grouping those into compounds is left for later; it
  needs a reviewed mapping in `config/determinands.yaml`.

### Refresh
- `refresh_analysis_views()` rebuilds `site_upstream_sources` and returns the row counts.
  It is `SECURITY DEFINER` (owned by the migration role, fixed `search_path`) with
  `EXECUTE` granted only to `ingest`, which has no `TRUNCATE`.
- `agents.refresh_views` (`analysis_views:refresh`, snapshot drift on the rebuilt
  rows) calls it and records every view's row count in `ingestion_runs.detail.rows`.
  It is a second job in `03 weekly water`, after `water_quality`, and runs even if that
  failed (`if: !cancelled()`).
- The migration calls `refresh_analysis_views()` once, so the table is usable straight
  away.

### Local pilot result (all agents loaded, 2026-12-19)
| | rows |
|---|---|
| v_sources_in_spz | 2,896 (spz1 205, spz2 475, spz3 2,210, subsurface 6) |
| site_upstream_sources | 10,744 for 261 sites (permit 8,497, landfill 1,791, enforcement 456) |
| v_pfas_site_summary | 28,625 (groundwater 15,896, river 11,922, lake 353, ...) |

The migration takes about 2 s, including building `site_upstream_sources` (about 50 ms
a site). A refresh takes about 2 s. `site_upstream_sources` is 6 MB.
**Tier 2 acceptance:** `v_sources_in_spz` returns rows for the pilot.

## A8 companies_sic (2026-12-19)

### Sources (checked live 2026-12-19)
- **Companies House Free Company Data Product**, `https://download.companieshouse.gov.uk/en_output.html`.
  - The page links `BasicCompanyDataAsOneFile-<date>.zip` (470 MB) and the same data as
    7 parts (`BasicCompanyData-<date>-partN_7.zip`, about 70 MB each, about 420 MB of CSV
    each unpacked).
  - The file is dated by its publication day, not the 1st of the month (`2026-12-19`
    today). gov.uk now calls it a **daily** snapshot, while the page still says monthly;
    the agent reads the date from the page and runs monthly.
  - It holds **live companies only**: Active, Active – Proposal to Strike off,
    Liquidation, In Administration, and so on. 5,695,205 rows in all.
  - **Licence:** none is stated on the page, its FAQ or the data.gov.uk records (Barnet's
    copies say "not specified"). It is public-register data that Companies House gives
    away for reuse, so it is treated as OGL v3 / Crown copyright for internal use, with a
    `review_by` of 2027-06-01. **Confirm with Companies House before publishing.**
- **Postcodes: OS Code-Point Open**, not ONSPD. It comes from the OS Downloads API (product
  `CodePointOpen`, CSV, 14 MB, md5 checked) and is OGL. Every current GB postcode has
  a 1 m grid reference and its local-authority district (`Admin_district_code`).
  - All 27 pilot LADs are present, with 184,787 postcodes. That gives the LAD code and
    the coordinates the spec asks for.
  - ONSPD is about 200 MB on the ONS portal and adds terminated postcodes and many other
    geographies, which this agent does not need.
  - Its limit: it has **live postcodes only**. A registered office at a retired postcode is
    dropped (`outside_scope_or_unknown_postcode`).
- **Companies House REST API** (`api.company-information.service.gov.uk`, free key, HTTP
  basic auth with the key as the user name). I checked that it answers 401 with no key.
  The fields used (`company_status`, its enum, and `date_of_cessation`) come from the
  official swagger spec. **No live key was available here**, so the API fixtures are
  synthetic, in the spec's shape. The first GitHub run with `CH_API_KEY` is the live
  check.

### Method
- **Parts, not the single file.** Each part is downloaded to `/tmp`, streamed row by row
  from inside the ZIP (never unpacked) and deleted afterwards. One part plus its
  checkpoint is one transaction, so a run that hits its deadline resumes at the next
  part.
- **Rows broken by a newline.** A few rows in the file are split by an unquoted newline
  inside a previous-name field: 3 bad lines in part 1, 1 such row across the whole file.
  The reader joins the two pieces back together when their widths add up to the header
  width.
- **SIC filter** (`config/sic_codes.yaml`):
  - It matches the first 5 digits of each of the four `SICCode.SicText_n` fields. Old
    4-digit SIC 2003 codes never match.
  - Prefixes 13, 15, 17, 20, 22, 26 and 38 match by group. Exact codes are weighted high:
    13931 and 13939 carpets, 20301 paints, 20411 and 20412 detergents and cleaning
    products, 25610 metal coating (all 0.8), and 52230 air transport services (0.6).
  - `sic_weight` is the highest matched weight. The views use it as the company's
    confidence, times the registered-office location weight of 0.4.
- **Scope:** Code-Point Open is read into memory, but only postcodes whose point lies in
  the buffered scope polygon (219,330 for the pilot). A company is kept when its
  registered-office postcode is one of them. This is an exact point-in-polygon test, not
  a prefix match, so `S` never matches `SK`. `lad_code` is Code-Point Open's district,
  and the buffer brings in neighbouring LADs (50 in the pilot result).
- **Stored:** `postcode`, the postcode point (`geom`, `geom_27700`),
  `location_confidence = 'registered_office'`, `attrs` (`ch_status`, `ch_category`,
  `sic_matched`), and `status = 'active'` for anything in the file.
  - Address lines are never read into the database.
  - The R2 archive is one gzip CSV per part. It holds only the SIC-matched rows for all
    of GB (about 53,000 a month), with name, number, postcode, category, status,
    incorporation date, SIC codes and URI, and no address lines. The gzip `mtime` is 0,
    so an unchanged part dedupes.
  - The 470 MB file is not archived, as the spec says.
- **Personal data:** these are corporate bodies, so names are kept and `redact_operator()`
  is not applied (it would also drop corporate names without "Ltd", such as some
  guarantee companies). A small company's registered office can be a director's home, so
  only the postcode is kept, never the address. The postcode is the location of the
  company's registered office, which is on the public register.

### Monthly diff (migration 005)
`sql/005_companies_tracking.sql` adds `attrs`, `dissolved_on`, `status_checked_at` and
indexes on `(status, last_seen)` and `lad_code`.
- Every company in the file gets `last_seen` = the snapshot date. `first_seen` is set on
  insert only.
- A stored company that is still in the file but **no longer matches** (its SIC codes
  changed, or its office moved out of scope) is deleted.
- After the last part, stored companies that were `active` and are not in this snapshot
  become `missing_from_bulk`, keeping their `last_seen`.
- **Confirmation** (`companies_sic:confirm`) asks the API about `missing_from_bulk`
  companies, at most 400 a run, 0.55 s apart (the limit is 600 requests per 5 minutes).
  - `dissolved`, `converted-closed`, `removed` or `closed` sets `dissolved` with
    `dissolved_on` = `date_of_cessation`.
  - A 404 also sets `dissolved` (`attrs.api_status = 'not_found'`).
  - Any live status sets the company back to `active`.
  - Companies are re-asked after 30 days. Without `CH_API_KEY` the job logs it and
    leaves them as they are.
  - A 401 (bad key) fails the job.
- A company that reappears in a later file is rewritten as `active`, and `dissolved_on`
  and `status_checked_at` are cleared.

### Live local run (pilot, 27 LADs)
- **First run:** all 7 parts in **128 s** (about 17 s a part, mostly the download),
  peak memory **148 MB**.
- **Second run** of the same snapshot: skipped in 1 s (`snapshot already loaded`). After
  I cleared the checkpoint, a full re-read **wrote 0**.
- **5,695 companies** out of 53,017 SIC matches in GB. By group: waste 38 = 1,756,
  textiles 13 = 1,170, chemicals 20 = 993, plastics 22 = 970, electronics 26 = 674,
  paper 17 = 368, metal coating 25610 = 206, leather 15 = 123, air transport 52230 = 86.
  534 carry weight 0.8.
- Companies House status: Active 5,142, Proposal to Strike off 363, Liquidation 174,
  In Administration 16.
- **Registered-office clusters:** 152 companies sit at postcodes shared by 10 or more of
  them (61 at one accountant's postcode). Such points are formation agents or
  accountants, not sites. Readers should treat the 0.4 location weight as generous for
  these. A cluster flag in the views is a possible follow-up.
- `companies` is **3.2 MB**.

### Schedule
In `05 monthly bulk`, after `receptors` (`needs: receptors`, `if: !cancelled()`).
Deadline 20, timeout 28. Order: `bulk`, then `confirm`, sharing the deadline.
