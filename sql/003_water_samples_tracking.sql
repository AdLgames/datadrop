-- A4 fidra_tfa_seed (2026-12-19): water_samples gets the same bookkeeping as the
-- other tables, plus attrs for what has no column (season, date precision, the
-- study's imputed value for <LOD results, modelled discharge, ...).
-- (The spec's analysis views will be 004_views.sql.)

ALTER TABLE water_samples
  ADD COLUMN IF NOT EXISTS attrs         JSONB DEFAULT '{}',
  ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ DEFAULT now(),
  ADD COLUMN IF NOT EXISTS last_seen_at  TIMESTAMPTZ DEFAULT now();
CREATE INDEX IF NOT EXISTS water_samples_source_seen_idx ON water_samples (source_id, last_seen_at);
CREATE INDEX IF NOT EXISTS water_samples_site_idx ON water_samples (source_id, site_code);
