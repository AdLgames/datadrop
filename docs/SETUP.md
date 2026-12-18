# Setup (one-off)

Everything here is on free tiers. No data goes in git.

## 1. Neon (Postgres + PostGIS)

1. Create a project (Postgres 17 to match CI) in an EU/UK region.
2. In the SQL editor, as the owner:

   ```sql
   CREATE EXTENSION IF NOT EXISTS postgis;
   CREATE ROLE ingest LOGIN PASSWORD '<generate>';
   GRANT USAGE ON SCHEMA public TO ingest;
   ALTER DEFAULT PRIVILEGES IN SCHEMA public
     GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ingest;
   ALTER DEFAULT PRIVILEGES IN SCHEMA public
     GRANT USAGE, SELECT ON SEQUENCES TO ingest;
   ```

   Default privileges cover every table the owner creates later through
   migrations, so `ingest` never needs `CREATE`.

3. Two connection strings, both with `?sslmode=require`:
   - `MIGRATE_DATABASE_URL`: the owner role (used only by `00 setup`)
   - `DATABASE_URL`: the `ingest` role (used by every agent)

## 2. Cloudflare R2

1. Create a bucket, e.g. `uk-pfas-raw`.
2. Create an API token with **Object Read & Write** scoped to that bucket only.
3. Note the S3 endpoint `https://<account_id>.r2.cloudflarestorage.com`.
4. Apply the lifecycle rule once, with a token allowed to edit bucket settings:
   `uv run python scripts/r2_lifecycle.py --apply`, or add the same rules in the dashboard.

## 3. healthchecks.io (optional but recommended)

Create a project and copy its **ping key**. Set `HEARTBEAT_URL` to
`https://hc-ping.com/<ping-key>`. A check per agent is created on its first
ping (`?create=1`). Set each check's period to match its schedule.

## 4. GitHub repository settings

Secrets (Settings → Secrets and variables → Actions):

| Secret | Value |
|---|---|
| `DATABASE_URL` | ingest role, `sslmode=require` |
| `MIGRATE_DATABASE_URL` | owner role, `sslmode=require` |
| `R2_ENDPOINT` | `https://<account_id>.r2.cloudflarestorage.com` |
| `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` | bucket-scoped token |
| `R2_BUCKET` | bucket name |
| `HEARTBEAT_URL` | `https://hc-ping.com/<ping-key>` |
| `CH_API_KEY` | Companies House key (Tier 3; can wait) |

Variable: `BOT_CONTACT`, the address put in the HTTP User-Agent.

Settings → Actions → General → Workflow permissions: allow GitHub Actions to
create issues (the workflows ask for `issues: write`).

## 5. First runs

1. **Actions → 00 setup → Run workflow**: applies `sql/` and loads the pilot
   LA polygons.
2. **Actions → 00 self-test**, mode `resume`: the first job stops at its 1-minute
   deadline after about 3 pages, and the second resumes and finishes.
3. Same workflow, mode `fail`, then mode `drift`. Each should open (or comment on)
   an `ingest-failure` issue.

## Local development

```bash
uv sync
# a local PostGIS, e.g.:
docker run -d --name pfas-pg -e POSTGRES_PASSWORD=postgres -p 5432:5432 postgis/postgis:17-3.5
export TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/postgres
uv run pytest
uv run ruff check . && uv run ruff format --check .

# run an agent locally without R2:
export DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pfas LOCAL_OBJECT_STORE=.local_r2
uv run python -m agents.migrate
uv run python -m agents.la_boundaries
```
