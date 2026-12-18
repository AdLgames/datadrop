-- A3 receptor_zones (2026-12-18): snapshot bookkeeping for receptor layers.
-- receptor_zones and river_network are full snapshots with no "status" column, so a
-- feature that disappears from the source has to be removed. Rows touched by the
-- current snapshot get last_seen_at = now(); rows older than the snapshot start are
-- pruned when the snapshot completes (see docs/DECISIONS.md).
-- (The spec's sql/002_views.sql analysis layer will be 003_views.sql.)

ALTER TABLE receptor_zones
  ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ DEFAULT now(),
  ADD COLUMN IF NOT EXISTS last_seen_at  TIMESTAMPTZ DEFAULT now();
CREATE INDEX IF NOT EXISTS receptor_zones_zone_type_idx ON receptor_zones (zone_type);
CREATE INDEX IF NOT EXISTS receptor_zones_source_seen_idx ON receptor_zones (source_id, last_seen_at);

-- OS Open Rivers: flow_dir as published ('in direction' / 'in opposite direction');
-- from_node -> to_node is always stored in the downstream direction.
ALTER TABLE river_network
  ADD COLUMN IF NOT EXISTS source_id     TEXT REFERENCES sources,
  ADD COLUMN IF NOT EXISTS flow_dir      TEXT,
  ADD COLUMN IF NOT EXISTS form          TEXT,
  ADD COLUMN IF NOT EXISTS content_hash  TEXT,
  ADD COLUMN IF NOT EXISTS first_seen_at TIMESTAMPTZ DEFAULT now(),
  ADD COLUMN IF NOT EXISTS last_seen_at  TIMESTAMPTZ DEFAULT now();
CREATE INDEX IF NOT EXISTS river_network_source_seen_idx ON river_network (source_id, last_seen_at);
