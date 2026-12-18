-- 001_init.sql — core schema (CLAUDE.md §8).
-- Applied by `python -m agents.migrate`, which records it in schema_migrations.
-- Additions beyond the spec are marked "ADDED" and explained in docs/DECISIONS.md.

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

-- ADDED: local-authority polygons that define every scope (CLAUDE.md §4.6).
CREATE TABLE admin_areas (
  lad_code          TEXT PRIMARY KEY,
  name              TEXT NOT NULL,
  vintage           TEXT NOT NULL,
  source_id         TEXT NOT NULL REFERENCES sources,
  geom              geometry(MultiPolygon, 4326) NOT NULL,
  geom_27700        geometry(MultiPolygon, 27700) NOT NULL,
  content_hash      TEXT NOT NULL,
  first_seen_at     TIMESTAMPTZ DEFAULT now(),
  last_seen_at      TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX ON admin_areas USING GIST (geom_27700);

-- ADDED: one buffered (buffer_m) union polygon + bbox per scope, rebuilt by
-- agents.la_boundaries. Agents use bbox_* for the coarse pyogrio read and
-- geom_27700 for the exact clip.
CREATE TABLE scope_areas (
  scope             TEXT PRIMARY KEY,
  lad_codes         TEXT[] NOT NULL,
  buffer_m          INT NOT NULL,
  geom_27700        geometry(MultiPolygon, 27700) NOT NULL,
  bbox_minx DOUBLE PRECISION NOT NULL, bbox_miny DOUBLE PRECISION NOT NULL,
  bbox_maxx DOUBLE PRECISION NOT NULL, bbox_maxy DOUBLE PRECISION NOT NULL,
  updated_at        TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX ON scope_areas USING GIST (geom_27700);

-- ADDED: scratch table for agents.selftest (Tier 0 acceptance checks only).
CREATE TABLE selftest_pages (
  page              INT PRIMARY KEY,
  writes            INT NOT NULL DEFAULT 1,
  written_at        TIMESTAMPTZ DEFAULT now()
);
