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

### Least-privilege `ingest` role (once per branch)

Following Neon's guidance, create it with SQL, not the Console: Console/API roles
inherit `neon_superuser`.

1. Run **00 setup** once (or `npm run migrate` from a machine that can reach port
   5432), so the tables exist.
2. In the Neon **SQL Editor**, as `neondb_owner`, run `sql/roles/ingest_role.sql`.
3. From a terminal:

   ```bash
   neon roles reset-password ingest --branch production
   ```

   then in the SQL Editor: `ALTER ROLE ingest LOGIN;`
4. `neon connection-string production --role-name ingest` gives the direct URL
   for the `DATABASE_URL` GitHub secret. Check that its host has no `-pooler`.

`ingest` can read and write rows. It can't create tables or truncate them, and it
gets access to tables added by later migrations automatically (default privileges).

Connection strings for the GitHub secrets (both direct, both `sslmode=require`):
- `MIGRATE_DATABASE_URL`: `neondb_owner` (= `DATABASE_URL_UNPOOLED` in `.env.local`)
- `DATABASE_URL`: the `ingest` role from step 4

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
