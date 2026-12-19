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
- `determinand` = `TFA`; `determinand_code` stays NULL until A5 resolves the EA code.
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
