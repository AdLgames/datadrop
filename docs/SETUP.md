# Setup (one-off)

Everything here is on free tiers. No data goes in git.

## 1. Neon (Postgres + PostGIS)

The project is already created and linked:
**Plundr pfas** (`odd-tree-09576278`), org `org-still-moon-73878695`, branch
`production`, region `aws-eu-west-2` (London), **Postgres 18** (PostGIS 3.6.4 is
available). `neon.ts` declares the services (Postgres only). `.neon` and
`.env.local` are local-only and gitignored.

```bash
npm i -g neon@latest
neon deploy        # applies neon.ts, writes DATABASE_URL + DATABASE_URL_UNPOOLED to .env.local
```

Agents and `agents.migrate` load `.env.local` (then `.env`) at start-up, and never
override variables that are already set, so GitHub secrets always win. They connect
with the **direct** URL (`DATABASE_URL_UNPOOLED`, no `-pooler` in the host), falling back to
`DATABASE_URL`. Migrations refuse a `-pooler` URL.

### GitHub: no connection strings to copy

Neon's GitHub integration (Neon Console → Integrations → GitHub, connected to
`AdLgames/datadrop`) adds the `NEON_API_KEY` secret and `NEON_PROJECT_ID`. With
those, the workflows fetch **direct** connection strings from the Neon API on every
run (`scripts/neon_url.sh`, masked in the logs):

- **00 setup** uses `neondb_owner` to apply migrations and `sql/roles/ingest_role.sql`,
  sets the `ingest` password through Neon, and allows `ingest` to log in.
- **Every agent run** uses the least-privilege `ingest` role.

`MIGRATE_DATABASE_URL` / `DATABASE_URL` secrets are optional overrides. If you set
`DATABASE_URL`, 00 setup stops resetting the `ingest` password. Set the repository
variable `NEON_BRANCH` to target a branch other than `production`.

Until the R2 secrets exist, agent runs on GitHub set `ARCHIVE_MODE=skip`: data is
loaded, but raw files aren't archived or recorded, so they're archived on the
first run after R2 is configured.

### `ingest` role by hand (only if not using 00 setup)

Run `sql/roles/ingest_role.sql` in the Neon SQL Editor as `neondb_owner`, then
`neon roles reset-password ingest --branch production`, then
`ALTER ROLE ingest LOGIN;`. `ingest` can read and write rows. It can't create or
truncate tables, and it gets later tables automatically through default privileges.

## 2. Cloudflare R2

Done on 2026-12-18 with the `cf` CLI, on the personal Cloudflare account:

- Bucket **`uk-pfas-raw`**: location hint Western Europe (`weur`), Standard storage
  (the free tier covers Standard only).
- Lifecycle rules: Cloudflare's default (abort incomplete multipart uploads after 7
  days) plus `expire-tmp-after-7-days` (delete `tmp/` objects after 7 days). Check
  with `cf r2 buckets lifecycle get uk-pfas-raw`.
- S3 endpoint: `https://<account_id>.r2.cloudflarestorage.com`.

The agents' access key is an R2 API token limited to this bucket, created in the
dashboard so the secret goes straight into GitHub: **R2 → Manage API tokens →
Create Account API token → Object Read & Write → Apply to specific buckets only:
`uk-pfas-raw`**.

## 3. healthchecks.io (optional but recommended)

Create a project and copy its **ping key**. Set `HEARTBEAT_URL` to
`https://hc-ping.com/<ping-key>`. A check per agent is created on its first
ping (`?create=1`). Set each check's period to match its schedule.

## 4. GitHub repository settings

Secrets (Settings → Secrets and variables → Actions):

| Secret | Value |
|---|---|
| `NEON_API_KEY` | added by Neon's GitHub integration (also `NEON_PROJECT_ID`) |
| `DATABASE_URL` / `MIGRATE_DATABASE_URL` | optional overrides; normally fetched from Neon |
| `R2_ENDPOINT` | `https://<account_id>.r2.cloudflarestorage.com` |
| `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` | bucket-scoped token |
| `R2_BUCKET` | bucket name |
| `HEARTBEAT_URL` | `https://hc-ping.com/<ping-key>` |
| `CH_API_KEY` | Companies House key (Tier 3; can wait) |

Variable: `BOT_CONTACT`, the address put in the HTTP User-Agent.

Settings → Actions → General → Workflow permissions: allow GitHub Actions to
create issues (the workflows ask for `issues: write`).

## 5. First runs

1. **Actions → 00 setup → Run workflow**: applies `sql/`, sets up the `ingest`
   role, and loads the pilot LA polygons. The workflows appear in the Actions tab
   only once they are on the default branch (`main`).
2. **Actions → 00 self-test**, mode `resume`: the first job stops at its 1-minute
   deadline after about 3 pages, and the second resumes and finishes.
3. Same workflow, mode `fail`, then mode `drift`. Each should open (or comment on)
   an `ingest-failure` issue.
4. **Actions → 01 daily watcher → Run workflow**: the first run records a baseline
   for each watch and opens no issue. After that it runs daily at 06:11 UTC and
   opens "🚨 New UK PFAS data detected (date)" when something new appears.
5. **Actions → 05 monthly bulk → Run workflow**: loads the EA historic and
   authorised landfill boundaries for the pilot (about 4,300 features, ~15 MB in
   Neon). After that it runs on the 4th of each month at 02:09 UTC.
   The same workflow then loads the receptor layers (A3): source protection zones,
   WFD river and groundwater water bodies, operational catchments and OS Open
   Rivers (about 19,300 rows, ~80 MB in Neon).
   **When A3 is first merged, run 00 setup again before this**, so that
   `sql/002_receptor_tracking.sql` is applied.
6. **Actions → 09 seeds → Run workflow** (once): loads the Fidra / University of York
   TFA survey samples for the pilot (62 samples) into `water_samples`, from the copy
   of the paper's supplementary PDF in R2 under `seed/fidra_tfa/`. Run **00 setup**
   first after A4 is merged, so `sql/003_water_samples_tracking.sql` is applied.
7. **Actions → 03 weekly water → Run workflow**: pulls PFAS results (159 EA
   determinands) for the pilot from the EA Water Quality Archive API into
   `water_samples`. The first run backfills from 2003 one year at a time; if it stops
   at its 20-minute deadline, run it again (or wait for Tuesday 03:43 UTC) and it
   resumes. After that each weekly run re-reads the last 120 days. A5 adds no
   migration, so 00 setup is not needed again for it. Run **09 seeds** once more as
   well: it gives the 62 Fidra TFA samples the EA determinand code (2872).
8. **Actions → 02 weekly EA core → Run workflow**: loads the EA public registers for
   the pilot (A6: installations, water discharges, waste operations, scrap-metal sites,
   enforcement actions; about 17,800 rows, ~13 MB) in about a minute. After that it
   runs every Monday at 02:17 UTC. No migration; 00 setup is not needed for it.
   The water-discharge register's licence forbids publishing it in any form.
9. **Analysis views** (`sql/004_views.sql`): run **00 setup** first (it applies the
   migration and builds `site_upstream_sources`), then **03 weekly water → Run
   workflow**. Its new second job, `refresh_views`, refreshes the views after the water
   run and logs how many rows each returns. From then on it runs every Tuesday after
   the water job. To look at the views, use the Neon SQL Editor, e.g.
   `SELECT * FROM v_sources_in_spz LIMIT 50;` or
   `SELECT * FROM v_upstream_sources('<site_code>');`.
10. **Companies (A8)**: get a free Companies House API key (developer.company-information
   .service.gov.uk → register → create an application → *REST* API key) and save it as
   the `CH_API_KEY` repository secret. Run **00 setup** (migration 005), then **05
   monthly bulk → Run workflow**. Its new `companies` job reads the Companies House file
   in 7 parts (about 2 minutes) and keeps about 5,700 pilot companies. Without the key
   it still loads; only the dissolution check waits for the key.

## Local development

```bash
uv sync
# a local PostGIS matching Neon (Postgres 18 / PostGIS 3.6), e.g.:
docker run -d --name pfas-pg -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgis/postgis:18-3.6
export TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
uv run pytest
npm run build    # uv sync + ruff + compile

# run an agent locally without R2 (against Neon, .env.local is picked up automatically;
# or point it at the local database instead):
export DATABASE_URL_UNPOOLED=postgresql://postgres:postgres@localhost:5432/pfas LOCAL_OBJECT_STORE=.local_r2
uv run python -m agents.migrate
uv run python -m agents.la_boundaries
```
