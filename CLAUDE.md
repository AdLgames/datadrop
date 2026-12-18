# UK PFAS Data Collation — Build Spec (Revised Dec 2026)

> This file is for Claude Code. Read it fully before writing code. Where this spec and a live API's documentation disagree, **the live docs win**: stop, note the difference in `docs/DECISIONS.md`, and adapt.

## 0. Goal

Build an automated UK PFAS data ingestion and analysis pipeline that costs £0 a month. It starts with a Northern pilot (Yorkshire and Lancashire) and must be able to grow to national coverage.

The pipeline gathers **potential PFAS source indicators**, **pathways** and **receptors**, and links them with a provenance trail. The data shows that things are located near each other. It does **not** show that contamination happened. Every output must keep that distinction.

## 1. Stack

| Layer | Choice | Free-tier notes |
|---|---|---|
| Runner | GitHub Actions (`ubuntu-latest`) | 2,000 min/mo on a private repo; unlimited on a public one (see §9) |
| Database | Neon Postgres + PostGIS | 1 GB storage/project, 100 CU-hours/mo, scales to zero after 5 min |
| Object store | Cloudflare R2 | 10 GB, zero egress fees |
| Language | Python 3.12, managed with `uv` | |
| Output (phase 2) | PMTiles on R2 + MapLibre on Cloudflare Pages | Free |

Libraries: `httpx`, `psycopg[binary]` (v3), `boto3`, `geopandas`, `pyogrio`, `shapely`, `pyproj`, `pyarrow`, `pdfplumber`, `pydantic`, `tenacity`. Tests use `pytest` and `respx`.

## 2. Ground rules for the coding agent

1. **Check every endpoint before coding against it.** Fetch the API docs page, make one small real request, and save the response as a test fixture in `tests/fixtures/`. Don't trust URLs, parameters or HTTP methods from memory or from this spec.
2. **Don't hard-code determinand codes, SIC lists or register names** inside agent code. Put them in `config/*.yaml`.
3. **Every agent must be resumable, idempotent and time-boxed** (see §4).
4. **Stream large files.** Never load a whole ZIP, GeoPackage or CSV over 100 MB into memory.
5. **No personal data** (see §7). If unsure, drop the field.
6. **Small PRs, one agent per PR**, each with tests and a fixture-based dry run.
7. Record every non-obvious choice in `docs/DECISIONS.md`, with the date and reason.

## 3. Repository layout

```
uk-pfas-ingest/
├── CLAUDE.md
├── pyproject.toml / uv.lock
├── config/
│   ├── scope.yaml            # pilot LA codes, bbox, RUN_SCOPE
│   ├── determinands.yaml     # PFAS label patterns → resolved codes (cached)
│   ├── sic_codes.yaml        # 5-digit SIC 2007 codes + weight
│   └── sources.yaml          # source_id, url, licence, attribution, review_by
├── sql/
│   ├── 001_init.sql
│   └── 002_views.sql         # analysis layer (§8)
├── agents/
│   ├── _common.py
│   ├── ea_daily_watcher.py
│   ├── ea_landfills.py
│   ├── receptor_zones.py
│   ├── fidra_tfa_seed.py
│   ├── ea_water_quality.py
│   ├── ea_registers.py
│   ├── ea_hydrology.py       # deferred / scoped (see §6)
│   ├── companies_sic.py
│   ├── hse_comah.py
│   ├── ea_car_pdfs.py        # gated on verification (see §6)
│   ├── hmlr_inspire.py
│   └── pdf_inbox_parser.py
├── tests/
│   ├── fixtures/
│   └── test_*.py
├── docs/DECISIONS.md
└── .github/workflows/
    ├── _run_agent.yml        # reusable workflow (see §5)
    ├── 01_daily_watcher.yml
    ├── 02_weekly_ea_core.yml
    ├── 03_weekly_water.yml
    ├── 04_weekly_pdfs.yml
    ├── 05_monthly_bulk.yml
    ├── 06_quarterly_comah.yml
    ├── 07_inbox_parser.yml
    ├── 08_keepalive.yml      # only if the repo is public
    └── ci.yml                # lint + tests on PR
```

## 4. Shared core: `agents/_common.py`

### 4.1 Run lifecycle (required for every agent)

```python
with AgentRun(job_key="ea_registers:installations", deadline_min=20) as run:
    cursor = run.checkpoint.get()          # from sync_state
    for page in fetch_pages(cursor):
        if run.out_of_time(): break        # stops on its own deadline, NOT GitHub's timeout
        rows = transform(page)
        with run.tx() as cur:              # one transaction:
            upsert(cur, rows)              #   data
            run.checkpoint.set(cur, next)  #   + checkpoint
        run.seen(len(rows))
```

- **Deadline:** the agent stops itself at `deadline_min` (default 20). Set the workflow's `timeout-minutes` to `deadline_min + 8`. GitHub's timeout kills the process without cleanup, so it must never be what stops a run.
- **Atomic checkpoint:** each page's data and its checkpoint are committed together.
- **Exit codes:** `0` = ok, `1` = error, `2` = drift warning. The workflow treats both 1 and 2 as failure.
- **Connections:** open late, close early. One connection per run, so Neon can scale to zero.

### 4.2 Drift detection (replaces the "50% of last run" rule)

Each job declares a `DriftPolicy` in its module:

| Job type | Check |
|---|---|
| Full snapshot (landfills, SPZ, CH bulk) | `rows_seen` vs the median of the last 5 successful runs; warn if it's under 70% or over 150% |
| Incremental (water quality, registers) | Compare the source's total count (where the API gives one) with the DB count; **zero new rows is not a warning** |
| Watcher | No drift check |

On a warning: write `ingestion_runs.status = 'drift_warn'` with details, then exit 2.

### 4.3 Hashing

- `content_hash = sha256(canonical_json(record, exclude=VOLATILE_FIELDS))`, where `VOLATILE_FIELDS` covers `fetched_at`, `etag`, request IDs and similar.
- Canonical JSON means sorted keys, no whitespace, normalised floats and UTC ISO timestamps.
- If the hash hasn't changed, skip the write but update `last_seen_at` in batches.

### 4.4 HTTP client

- `httpx.Client(timeout=60, headers={"User-Agent": "UK-PFAS-Research-Bot/1.0 (+mailto:CONTACT)"})`
- Retry with `tenacity` on 429/500/502/503/504 and connection errors: exponential backoff with jitter, up to 5 tries, honouring `Retry-After`.
- Each source sets its own delay (`polite_delay_s`) in `sources.yaml`.

### 4.5 R2 archiving

- Key format: `raw/{source_id}/{YYYY}/{MM}/{DD}/{filename}`
- Log every object in `raw_objects`, with its sha256 and byte size. Skip the upload if an object with the same sha256 already exists for that source.
- Add an R2 lifecycle rule: raw objects move to Infrequent Access after 30 days (if available on the free tier, otherwise skip), and `tmp/` is deleted after 7 days.

### 4.6 Scope

- `RUN_SCOPE=pilot|national` (env var, default `pilot`).
- The pilot is defined by **local-authority codes** in `config/scope.yaml`: the ONS LAD codes for North, West, South and East Yorkshire, Hull, York and Lancashire (including Blackpool and Blackburn with Darwen).
- Filter in two steps:
  1. A coarse bbox filter in **EPSG:27700**, using the LA polygons' bounds plus a 5 km buffer, applied when reading the file (`pyogrio` `bbox=`).
  2. An exact clip to the LA polygons (also buffered 5 km, so features just over the boundary that feed receptors are kept).
- Store geometry in **EPSG:4326** in the DB, plus an `_27700` column wherever distance calculations matter.

## 5. GitHub Actions

### 5.1 Reusable workflow `_run_agent.yml`

```yaml
on:
  workflow_call:
    inputs:
      agent: { required: true, type: string }
      deadline_min: { required: false, type: number, default: 20 }
permissions:
  contents: read
  issues: write
jobs:
  run:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    concurrency:
      group: agent-${{ inputs.agent }}
      cancel-in-progress: false
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
        with: { enable-cache: true }
      - run: uv sync --frozen
      - run: uv run python -m agents.${{ inputs.agent }}
        env:
          DATABASE_URL: ${{ secrets.DATABASE_URL }}
          R2_ENDPOINT: ${{ secrets.R2_ENDPOINT }}
          R2_ACCESS_KEY_ID: ${{ secrets.R2_ACCESS_KEY_ID }}
          R2_SECRET_ACCESS_KEY: ${{ secrets.R2_SECRET_ACCESS_KEY }}
          R2_BUCKET: ${{ secrets.R2_BUCKET }}
          DEADLINE_MIN: ${{ inputs.deadline_min }}
          RUN_SCOPE: pilot
      - name: Heartbeat
        if: success()
        run: curl -fsS -m 10 "${{ secrets.HEARTBEAT_URL }}/${{ inputs.agent }}" || true
      - name: Open issue on failure
        if: failure()
        env: { GH_TOKEN: "${{ github.token }}" }
        run: |
          gh issue create \
            --title "❌ ${{ inputs.agent }} failed ($(date -u +%F))" \
            --body "Run: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}" \
            --label ingest-failure
```

- Before opening a new issue, the failure step should check for an open issue with the same agent in its title, and comment on that instead, so failures don't flood the issue list.
- **Heartbeat:** use the free healthchecks.io tier, with one check per scheduled workflow, so a run that silently never starts still sends an alert.
- Every workflow also has `workflow_dispatch`, so it can be started by hand from the phone.

### 5.2 Schedules (UTC; off-the-hour minutes are deliberate)

| Workflow | Cron | Agents |
|---|---|---|
| 01 daily watcher | `11 6 * * *` | ea_daily_watcher |
| 02 weekly EA core | `17 2 * * 1` | ea_registers |
| 03 weekly water | `43 3 * * 2` | ea_water_quality (+ ea_hydrology if enabled) |
| 04 weekly PDFs | `23 4 * * 3` | ea_car_pdfs |
| 05 monthly bulk | `9 2 4 * *` | ea_landfills, companies_sic, hmlr_inspire |
| 06 quarterly COMAH | `31 2 10 1,4,7,10 *` | hse_comah |
| 07 inbox | `workflow_dispatch` + `5 7 * * *` | pdf_inbox_parser (exits within seconds if the R2 `inbox/` prefix is empty) |

Run the jobs inside a workflow one after another (`needs:`) so they never compete for the database.

### 5.3 Minutes budget

GitHub rounds every job up to a whole minute, and setup (checkout, uv sync) takes about 1 minute when cached. Allow about **300–400 min/month** for steady state, not 185. Measure the real figure after month 1 and record it in `DECISIONS.md`.

## 6. Agents

Each section below gives the **source**, **method**, **target** and **gotchas**. Build them in the tier order in §10.

### A1 `ea_daily_watcher.py`
- **Sources:**
  - data.gov.uk CKAN `package_search?q=PFAS&rows=100&sort=metadata_modified desc`
  - gov.uk search API (`/api/search.json?q=PFAS&order=-public_timestamp`)
  - the EA PFAS engagement page (HTML)
- **Method:** reduce each source to a stable fingerprint before hashing:
  - CKAN: a sorted list of `(id, metadata_modified)`
  - gov.uk: a sorted list of `(link, public_timestamp)`
  - HTML: the main-content text only, with whitespace collapsed and dates and CSRF tokens removed
- **Alert:** if a fingerprint changes, open an issue titled `🚨 New UK PFAS data detected` listing the **added items** (the diff, not just "changed").
- **Gotcha:** the engagement page may block bots. If it returns 403, record that in `sync_state` and skip it without failing the run.

### A2 `ea_landfills.py`
- **Sources:** EA Historic Landfill Sites and Permitted Waste Sites (Authorised Landfill Site Boundaries). Find their current download URLs from data.gov.uk at runtime; don't hard-code them.
- **Method:** stream the ZIP to `/tmp`, archive it to R2, read it with `pyogrio` using the 27700 bbox, clip to the LA polygons, then write to the DB.
- **Target:** `pfas_features`, with `category='landfill'` and `status in ('historic','active','closed')`. The `attrs` column holds the waste types, first and last input dates, and surrender date.
- **Gotchas:**
  - Operator fields pass through `redact_operator()` (see §7).
  - Historic landfill polygons can be invalid geometries. Run them through `make_valid()`.

### A3 `receptor_zones.py`
- **Sources:**
  - EA Source Protection Zones (merged)
  - EA Aquifer Designation (bedrock and superficial)
  - WFD river and groundwater water bodies and operational catchments (via Catchment Data Explorer downloads)
  - OS Open Rivers
- **Targets:**
  - SPZs, aquifers and water bodies go in `receptor_zones`.
  - OS Open Rivers links go in `river_network(edge_id, from_node, to_node, flow_dir, geom)`.
- **Gotchas:**
  - Simplify polygons with a 5 m tolerance in 27700 before storing them, to protect the 1 GB limit.
  - Keep the unsimplified originals in R2 as GeoParquet.

### A4 `fidra_tfa_seed.py`
- **Source:** the Fidra / University of York TFA dataset. **Check the licence first**, and record it in `sources`. If the licence doesn't allow reuse, store only the citation and link, not the data.
- **Target:** `water_samples`, with `determinand='TFA'` and `source_id='fidra_tfa'`.

### A5 `ea_water_quality.py`
- **Source:** the EA Water Quality Explorer API. **The old API was retired in Dec 2025.** Read `https://environment.data.gov.uk/water-quality/api-docs` first. A Feb 2026 user guide describes a GET request with `Accept: text/csv` content negotiation, not POST. Use whatever the docs say.
- **Determinands:** match labels against these patterns: `perfluoro`, `PFOS`, `PFOA`, `PFHxS`, `PFNA`, `PFBS`, `PFAS`, `fluorotelomer`, `trifluoroacet`, `TFA`, `GenX`, `HFPO`. Cache the resolved codes in `config/determinands.yaml` and refresh them monthly.
- **Method:**
  1. List the sampling points in scope.
  2. Pull observations for each point and PFAS determinand, using a date window starting from the checkpoint.
  3. Wait at least 0.8 s between calls.
- **Keys:** use the API's own sample/observation ID as `source_record_id`. Fall back to a hash of `site|sampled_at_utc|determinand|sample_id_if_any` only if no ID exists.
- **Values:**
  - Keep `result_value` and `unit` exactly as reported, and add `value_ng_l` normalised to ng/L.
  - A `<` qualifier sets `is_below_lod = TRUE`; store the LOD in `value_ng_l` with the flag.
- **Gotcha:** sample media vary (river, groundwater, effluent, sediment, biota). Store the medium, and don't mix media in the analysis views.

### A6 `ea_registers.py`
- **Source:** the EA Public Registers API. List the available registers from the API first, then pick from config: industrial installations, water discharges (this includes sewage treatment works), waste operations, end-of-life vehicles, scrap metal, and enforcement (only if it exists and relates to companies).
- **Method:** a paginated pull with 0.5 s delays, and a checkpoint cursor for each register.
- **Target:** `pfas_features` with `category='permit'` and `subcategory=<register>`. Any linked document URLs go in `raw_objects` with `parsed=false` and `kind='car_pdf'`.
- **Gotcha:** permit holders can be individuals. Run them through `redact_operator()`.

### A7 `ea_hydrology.py` (**deferred / scoped**)
- These sensors measure conductivity, turbidity and similar. **None of them measure PFAS.** Only build this agent after the analysis views exist.
- **Scope when built:** only stations within 5 km downstream of a source feature or inside SPZ 1–2.
- **Storage:**
  - Raw 15-minute readings go to R2 as Parquet.
  - Neon gets only `hydro_daily(station, property, date, min, max, mean, p95, n)`.

### A8 `companies_sic.py`
- **Source:** the Companies House `BasicCompanyDataAsOneFile` bulk ZIP (about 470 MB). Find the current filename from the download page.
- **Method:** stream it to `/tmp`, open it with `zipfile`, read it with `csv.DictReader`, and filter row by row. Archive only the filtered rows to R2, not the whole ZIP.
- **SIC filter:** match the 5-digit SIC 2007 codes in `config/sic_codes.yaml` (all four SIC columns). Starter list with weights:
  - 20xxx chemicals (20.30 paints and 20.41 detergents weighted high)
  - 22xxx plastics and rubber
  - 13xxx and 15xxx textiles and leather (13.93 carpets weighted high)
  - 17xxx paper
  - 25610 metal treatment and coating (weighted high: chrome plating)
  - 26xxx electronics
  - 38xxx waste
  - 52230 air transport services (AFFF)
- **Postcode filter:** parse the **outward code** with a regex, then look up the postcode in ONSPD or Code-Point Open to get its LAD code and coordinates. A prefix match on letters is **not** enough (it would make `S` match `SK` and `M` match `ME`).
- **Dissolution logic:** if a company that was in last month's file is missing, set `status='missing_from_bulk'`. Confirm it with the Companies House REST API (free key, `CH_API_KEY` secret, stay under 600 requests per 5 minutes) before setting `dissolved`. Keep `last_seen`.
- **Gotcha:** the address is the **registered office**, which is often not the operating site. Set `location_confidence='registered_office'`.

### A9 `hse_comah.py`
- **Source:** the HSE COMAH 2015 public search. Check the site's terms first.
- **Method:** use `httpx` with ASP.NET form state (`__VIEWSTATE`, `__EVENTVALIDATION`). Avoid Playwright unless it's essential, because the install costs minutes. Wait 2 s per page. Archive the HTML to R2.
- **Fields:** site name, operator (corporate bodies only), tier, postcode. Geocode with ONSPD (preferred) or postcodes.io.
- **Target:** `pfas_features`, `category='comah'`.

### A10 `ea_car_pdfs.py` (**gated**)
- **Gate:** before building this, check that A6 actually finds document links. If fewer than 20 are found in the pilot area, skip this agent and note it in `DECISIONS.md`.
- **Method:** at most 30 PDFs per run, 2.5 s apart. Archive each to R2, then extract text with `pdfplumber`. Flag keywords with regex only (PFAS, PFOS, PFOA, AFFF, foam, fire, bund, spill, CCS, score). **No paid LLM calls.**
- **Scanned PDFs** (no text layer): mark them `needs_ocr=true` and skip them. Don't install Tesseract on the runner.

### A11 `hmlr_inspire.py` (optional)
- **Source:** HM Land Registry INSPIRE Index Polygons, per local authority. Check whether downloading needs an account, and record the licence and attribution.
- **Fields:** `inspire_id`, geometry and `valid_from` only. **There are no title numbers in this dataset**, so don't invent a title field.
- **Target:** a separate `parcels` table, pilot LAs only. Simplify geometries if storage gets tight.

### A12 `pdf_inbox_parser.py`
- **Input:** files the user uploads to R2 under `inbox/` (EIR/FOI replies, water-company spreadsheets).
- **Method:**
  1. Parse the tables and text.
  2. Extract foam brand, date, site type (training or incident), location, and volume.
  3. Run `redact_personal()` over **all free text** (names, emails, phone numbers) before storing anything.
  4. Move the file to `processed/`. If parsing fails, move it to `failed/` with an error JSON beside it.
- **Target:** `pfas_features` with `category in ('afff','biosolids')`.

## 7. Data protection, licensing and legal framing

- **`redact_operator(name)`** keeps the name only if it matches a corporate or public-body pattern: `\b(ltd|limited|plc|llp|lp|cic|council|authority|agency|trust|nhs|university|college|plc\.?)\b` (case-insensitive) or a known public body. Otherwise it returns `NULL`. Watch for patterns like "J Smith t/a Smith Skips"; those return `NULL`.
- **`redact_personal(text)`** removes emails, UK phone numbers and lines that look like signatures. Free text from EIR replies is kept in R2 only, never in the DB.
- **The `sources` table is required for every `source_id`.** It holds the licence, the attribution string, the URL, and a `review_by` date. A licence that needs renewing creates a reminder issue 30 days before that date.
- **Wording:** in code, columns, views and any output, use "potential source indicator" and "co-location". Never use "polluter" or "contaminated" unless the data is a measured exceedance. Every derived row carries `evidence_type` and `confidence`.
- **Nothing is published** without the user's sign-off and a legal review. This pipeline does no public publishing.

## 8. Database schema: `sql/001_init.sql`

```sql
CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE sources (
  source_id     TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  url           TEXT,
  licence       TEXT NOT NULL,
  attribution   TEXT,
  review_by     DATE,
  notes         TEXT
);

CREATE TABLE ingestion_runs (
  run_id        BIGSERIAL PRIMARY KEY,
  job_key       TEXT NOT NULL,
  started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at   TIMESTAMPTZ,
  status        TEXT NOT NULL CHECK (status IN ('running','ok','drift_warn','error','partial')),
  rows_seen     INT DEFAULT 0,
  rows_written  INT DEFAULT 0,
  detail        JSONB,
  gh_run_url    TEXT
);
CREATE INDEX ON ingestion_runs (job_key, started_at DESC);

CREATE TABLE sync_state (
  job_key       TEXT PRIMARY KEY,
  cursor_val    TEXT,
  last_date     TIMESTAMPTZ,
  last_hash     TEXT,
  extra         JSONB,
  updated_at    TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE raw_objects (
  object_key    TEXT PRIMARY KEY,
  source_id     TEXT REFERENCES sources,
  kind          TEXT,
  origin_url    TEXT,
  sha256        TEXT NOT NULL,
  bytes         BIGINT,
  fetched_at    TIMESTAMPTZ DEFAULT now(),
  parsed        BOOLEAN DEFAULT FALSE,
  needs_ocr     BOOLEAN DEFAULT FALSE,
  parse_result  JSONB
);
CREATE INDEX ON raw_objects (kind, parsed);
CREATE UNIQUE INDEX ON raw_objects (source_id, sha256);

CREATE TABLE pfas_features (
  feature_id        BIGSERIAL PRIMARY KEY,
  source_id         TEXT NOT NULL REFERENCES sources,
  source_record_id  TEXT NOT NULL,
  category          TEXT NOT NULL,      -- landfill|permit|comah|company|afff|biosolids
  subcategory       TEXT,
  name              TEXT,
  operator          TEXT,               -- corporate only, else NULL
  status            TEXT,
  evidence_type     TEXT NOT NULL DEFAULT 'co_location',
  confidence        REAL CHECK (confidence BETWEEN 0 AND 1),
  location_confidence TEXT,             -- exact|site_postcode|registered_office|approx
  geom              geometry(Geometry, 4326),
  geom_27700        geometry(Geometry, 27700),
  attrs             JSONB DEFAULT '{}',
  content_hash      TEXT NOT NULL,
  first_seen_at     TIMESTAMPTZ DEFAULT now(),
  last_seen_at      TIMESTAMPTZ DEFAULT now(),
  UNIQUE (source_id, source_record_id)
);
CREATE INDEX ON pfas_features USING GIST (geom);
CREATE INDEX ON pfas_features USING GIST (geom_27700);
CREATE INDEX ON pfas_features (category);

CREATE TABLE companies (
  company_no        TEXT PRIMARY KEY,
  name              TEXT NOT NULL,
  sic_codes         TEXT[],
  sic_weight        REAL,
  postcode          TEXT,
  lad_code          TEXT,
  status            TEXT,               -- active|missing_from_bulk|dissolved
  incorporated_on   DATE,
  first_seen        DATE,
  last_seen         DATE,
  location_confidence TEXT DEFAULT 'registered_office',
  geom              geometry(Point, 4326),
  content_hash      TEXT NOT NULL
);
CREATE INDEX ON companies USING GIST (geom);

CREATE TABLE water_samples (
  sample_pk         BIGSERIAL PRIMARY KEY,
  source_id         TEXT NOT NULL REFERENCES sources,
  source_record_id  TEXT NOT NULL,
  site_code         TEXT,
  site_name         TEXT,
  medium            TEXT,               -- river|groundwater|effluent|sediment|biota|...
  sampled_at        TIMESTAMPTZ NOT NULL,
  determinand       TEXT NOT NULL,
  determinand_code  TEXT,
  result_value      NUMERIC,
  unit              TEXT,
  value_ng_l        NUMERIC,
  is_below_lod      BOOLEAN DEFAULT FALSE,
  geom              geometry(Point, 4326),
  content_hash      TEXT NOT NULL,
  UNIQUE (source_id, source_record_id)
);
CREATE INDEX ON water_samples USING GIST (geom);
CREATE INDEX ON water_samples (determinand, sampled_at);

CREATE TABLE receptor_zones (
  zone_id           BIGSERIAL PRIMARY KEY,
  source_id         TEXT NOT NULL REFERENCES sources,
  source_record_id  TEXT NOT NULL,
  zone_type         TEXT NOT NULL,      -- spz1|spz2|spz3|spz4|aquifer_principal|...|wfd_river|wfd_gw|op_catchment
  name              TEXT,
  geom              geometry(MultiPolygon, 4326),
  geom_27700        geometry(MultiPolygon, 27700),
  attrs             JSONB DEFAULT '{}',
  content_hash      TEXT NOT NULL,
  UNIQUE (source_id, source_record_id)
);
CREATE INDEX ON receptor_zones USING GIST (geom_27700);

CREATE TABLE river_network (
  edge_id           TEXT PRIMARY KEY,
  from_node         TEXT NOT NULL,
  to_node           TEXT NOT NULL,
  name              TEXT,
  geom              geometry(LineString, 4326),
  geom_27700        geometry(LineString, 27700)
);
CREATE INDEX ON river_network (from_node);
CREATE INDEX ON river_network (to_node);
CREATE INDEX ON river_network USING GIST (geom_27700);

CREATE TABLE parcels (
  inspire_id        TEXT PRIMARY KEY,
  lad_code          TEXT,
  valid_from        DATE,
  geom              geometry(MultiPolygon, 4326)
);
CREATE INDEX ON parcels USING GIST (geom);

CREATE TABLE hydro_daily (
  station_id        TEXT,
  property          TEXT,
  day               DATE,
  min_v REAL, max_v REAL, mean_v REAL, p95_v REAL, n INT,
  PRIMARY KEY (station_id, property, day)
);
```

### Storage guard
After each run, `_common` checks `pg_database_size()`. Above **800 MB** it marks the run `partial`, opens an issue, and keeps going. Above **950 MB** it refuses further writes.

### Analysis layer: `sql/002_views.sql` (build after Tier 2)
- `v_sources_in_spz`: features and companies inside each SPZ zone, with the zone type.
- `v_upstream_sources(site_code)`: a recursive CTE over `river_network` that finds source features within 500 m of the edges upstream of a sampling point, up to N km.
- `v_pfas_site_summary`: per site and determinand, the count, the share below LOD, max and median `value_ng_l`, and the latest sample.
- All views expose `evidence_type` and `confidence`. Make them materialised views if they're slow, and refresh them at the end of the weekly water workflow.

## 9. Public or private repo

- **Private (default):** 2,000 free minutes, which is enough for this.
- **Public:** unlimited minutes. The catch is that **scheduled workflows are switched off after 60 days with no repository activity**. If you go public, add `08_keepalive.yml`: a monthly job that re-enables the workflows through `gh workflow enable` or makes an empty commit.
- Either way, **no data goes in git.** The data lives in R2 and Neon. Secrets are never available to workflows triggered by pull requests from forks.

### Secrets
`DATABASE_URL` (with `sslmode=require`, using a least-privilege role, not the owner), `R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY` (a token scoped to this bucket only), `R2_BUCKET`, `CH_API_KEY`, `HEARTBEAT_URL`.

## 10. Build order and acceptance criteria

| Tier | Work | Done when |
|---|---|---|
| 0 | `001_init.sql`, `_common.py`, `_run_agent.yml`, `ci.yml`, `config/scope.yaml` with the LA polygons loaded | CI green; a dummy agent runs, checkpoints, hits its deadline and resumes; the failure-issue path is tested |
| 1 | daily watcher, landfills, receptor zones, Fidra seed | Each runs twice with no duplicates (idempotent); a test drift warning opens an issue |
| 2 | water quality, registers, `002_views.sql` | PFAS determinands resolved from live docs; `v_sources_in_spz` returns rows for the pilot |
| 3 | companies SIC, COMAH, (CAR PDFs if the gate passes) | CH monthly diff produces `missing_from_bulk`, then CH API confirmation |
| 4 | inbox parser, (hydrology), (INSPIRE) | First real EIR reply parsed with personal data removed |
| 5 | PMTiles export and private MapLibre viewer | Viewer loads from R2/Pages with attribution for every layer |

### Tests (every agent)
- A unit test for `transform()` against a saved fixture.
- An idempotency test: run against the fixture twice and get the same row count and no changed hashes.
- A resume test: interrupt after page N, re-run, and check that no page is skipped or done twice.
- A redaction test, wherever operator or free-text fields exist.

## 11. Open questions to resolve during the build (log answers in `docs/DECISIONS.md`)

1. The EA Water Quality API's method, auth headers, pagination and rate limits.
2. Whether the EA Public Registers API exposes document (CAR) links. This decides the A10 gate.
3. Whether the EA public registers include an enforcement register, and what it contains.
4. The licence for the Fidra TFA dataset.
5. Whether the HMLR INSPIRE download needs an account.
6. The HSE COMAH search terms of use.
7. Real monthly Actions minutes after month 1, and Neon storage after the Tier 2 backfill.
