-- Least-privilege role for the agents (CLAUDE.md §9). NOT applied by agents.migrate.
-- Run once per Neon branch, as neondb_owner, in the Neon SQL Editor, AFTER the
-- first migration (00 setup). Then, from a terminal:
--
--   neon roles reset-password ingest --branch production
--   psql "<owner direct URL>" -c 'ALTER ROLE ingest LOGIN;'      -- or SQL Editor
--   neon connection-string production --role-name ingest          -- direct URL
--
-- Neon's guidance: create custom roles with SQL (roles created in the Console/API
-- inherit neon_superuser, which can read and write everything). The role starts
-- NOLOGIN with a throwaway password; reset-password then issues the real one.

DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ingest') THEN
    EXECUTE format('CREATE ROLE ingest NOLOGIN PASSWORD %L', md5(gen_random_uuid()::text));
  END IF;
END $$;

GRANT USAGE ON SCHEMA public TO ingest;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO ingest;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO ingest;
-- tables and sequences created by later migrations (run as neondb_owner):
ALTER DEFAULT PRIVILEGES FOR ROLE neondb_owner IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ingest;
ALTER DEFAULT PRIVILEGES FOR ROLE neondb_owner IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO ingest;
-- no CREATE on schema public, no TRUNCATE: agents cannot change the schema.
