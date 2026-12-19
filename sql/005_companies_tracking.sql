-- A8 companies_sic (2026-12-19): bookkeeping for the Companies House SIC filter.
-- attrs holds what has no column (Companies House status and category, the SIC codes
-- that matched); dissolved_on and status_checked_at come from the REST API check of
-- companies that dropped out of the monthly bulk file (missing_from_bulk -> dissolved).
-- (geom_27700 was added in 004_views.sql.)

ALTER TABLE companies
  ADD COLUMN IF NOT EXISTS attrs             JSONB DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS dissolved_on      DATE,
  ADD COLUMN IF NOT EXISTS status_checked_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS companies_status_idx ON companies (status, last_seen);
CREATE INDEX IF NOT EXISTS companies_lad_idx ON companies (lad_code);
