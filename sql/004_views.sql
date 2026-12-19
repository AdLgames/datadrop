-- Analysis layer (CLAUDE.md §8, "sql/002_views.sql"; renumbered, see docs/DECISIONS.md).
--
-- Everything here describes CO-LOCATION: a potential source indicator lies inside a
-- receptor zone, or near a river upstream of a sampling point. It does not show that
-- contamination happened. Every row carries evidence_type and confidence.
--
--   v_source_indicators     pfas_features + companies in one shape (internal building block)
--   v_sources_in_spz        indicators inside each Source Protection Zone
--   v_upstream_sources(...) indicators within 500 m of the river upstream of one site
--   site_upstream_sources   the same for every surface-water site (a table, refreshed)
--   v_pfas_site_summary     per site, medium and determinand: counts, LOD share, values
--   refresh_analysis_views() rebuilds site_upstream_sources (run by agents.refresh_views)

-- Companies (A8) get a 27700 point like every other layer, so distance joins can use an
-- index. A8 fills it; until then the table is empty.
ALTER TABLE companies ADD COLUMN IF NOT EXISTS geom_27700 geometry(Point, 27700);
CREATE INDEX IF NOT EXISTS companies_geom_27700_idx ON companies USING GIST (geom_27700);

-- Placeholder weights: how far a row's location can be trusted. Derived confidence =
-- indicator confidence x location weight. Replace with CREATE OR REPLACE in a later
-- migration when the weights are reviewed.
CREATE OR REPLACE FUNCTION location_weight(location_confidence TEXT)
RETURNS REAL LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT (CASE location_confidence
    WHEN 'exact'             THEN 1.0
    WHEN 'site_postcode'     THEN 0.8
    WHEN 'approx'            THEN 0.6
    WHEN 'registered_office' THEN 0.4
    ELSE 0.5
  END)::real
$$;

-- Kept flattenable on purpose: every column typed explicitly in both branches and no
-- WHERE clause. Otherwise PostgreSQL cannot pull the UNION ALL up into the query, and a
-- spatial join against the view does a sequential scan (2.6 s instead of 15 ms for one
-- site's upstream search). Rows without a geometry simply never match a spatial join.
CREATE OR REPLACE VIEW v_source_indicators AS
SELECT 'feature'::text           AS indicator_kind,
       f.feature_id::text        AS indicator_id,
       f.source_id,
       f.source_record_id,
       f.category,
       f.subcategory,
       f.name,
       f.operator,
       f.status,
       f.evidence_type           AS indicator_evidence_type,
       f.confidence              AS indicator_confidence,
       f.location_confidence,
       f.geom,
       f.geom_27700
FROM pfas_features f
UNION ALL
SELECT 'company'::text,
       c.company_no,
       'companies_house'::text,   -- A8 must register this source_id
       c.company_no,
       'company'::text,
       NULL::text,
       c.name,
       c.name,
       c.status,
       'co_location'::text,
       c.sic_weight,
       c.location_confidence,
       c.geom,
       c.geom_27700
FROM companies c;

-- One row per (indicator, SPZ polygon). Zones nest (SPZ1 inside SPZ2 inside SPZ3), so an
-- indicator in SPZ1 also appears for its SPZ2 and SPZ3; innermost marks the tightest
-- zone it touches (the subsurface-activity zones 1c-3c are ranked separately).
CREATE OR REPLACE VIEW v_sources_in_spz AS
SELECT z.zone_id,
       z.zone_type,
       z.source_record_id                                   AS zone_record_id,
       substring(z.zone_type FROM 'spz([0-9])')::int        AS spz_level,
       z.zone_type LIKE 'spz_c'                             AS subsurface_zone,
       s.indicator_kind,
       s.indicator_id,
       s.source_id,
       s.source_record_id,
       s.category,
       s.subcategory,
       s.name,
       s.operator,
       s.status,
       s.location_confidence,
       s.indicator_evidence_type,
       s.indicator_confidence,
       CASE WHEN ST_Within(s.geom_27700, z.geom_27700) THEN 'within' ELSE 'overlaps' END
                                                            AS relation,
       substring(z.zone_type FROM 'spz([0-9])')::int
         = min(substring(z.zone_type FROM 'spz([0-9])')::int) OVER (
             PARTITION BY s.indicator_kind, s.indicator_id, z.zone_type LIKE 'spz_c')
                                                            AS innermost,
       'co_location'::text                                  AS evidence_type,
       round((s.indicator_confidence * location_weight(s.location_confidence))::numeric, 3)::real
                                                            AS confidence,
       s.geom
FROM receptor_zones z
JOIN v_source_indicators s ON ST_Intersects(s.geom_27700, z.geom_27700)
WHERE z.zone_type LIKE 'spz%';

-- Surface-water media a sampling point can be snapped to a river for. Groundwater,
-- effluent, sediment and biota points are not on the river line.
CREATE OR REPLACE FUNCTION surface_water_media()
RETURNS TEXT[] LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
  SELECT ARRAY['river', 'canal', 'lake', 'estuarine', 'wetland']
$$;

-- Indicators within p_buffer_m of the river network upstream of one sampling point, up to
-- p_max_km along the river. The point is snapped to the nearest river_network edge within
-- p_snap_m (only for surface-water samples); from_node -> to_node is always downstream
-- (A3), so the walk follows to_node = from_node upwards. The walk stops at the edge of
-- the loaded network (the pilot scope + 5 km), so near the boundary it is incomplete.
CREATE OR REPLACE FUNCTION v_upstream_sources(
  p_site_code TEXT,
  p_max_km    DOUBLE PRECISION DEFAULT 10,
  p_buffer_m  DOUBLE PRECISION DEFAULT 500,
  p_snap_m    DOUBLE PRECISION DEFAULT 250)
RETURNS TABLE (
  site_code               TEXT,
  snap_edge_id            TEXT,
  snap_m                  REAL,
  indicator_kind          TEXT,
  indicator_id            TEXT,
  source_id               TEXT,
  source_record_id        TEXT,
  category                TEXT,
  subcategory             TEXT,
  name                    TEXT,
  operator                TEXT,
  status                  TEXT,
  location_confidence     TEXT,
  indicator_evidence_type TEXT,
  indicator_confidence    REAL,
  river_edge_id           TEXT,
  river_name              TEXT,
  along_river_km          REAL,
  offset_m                REAL,
  evidence_type           TEXT,
  confidence              REAL,
  geom                    geometry)
LANGUAGE sql STABLE AS $$
WITH RECURSIVE
site AS (
  SELECT ST_Transform(w.geom, 27700) AS pt
  FROM water_samples w
  WHERE w.site_code = p_site_code
    AND w.geom IS NOT NULL
    AND w.medium = ANY (surface_water_media())
  ORDER BY w.sampled_at DESC
  LIMIT 1
),
snap AS (
  SELECT r.edge_id, r.from_node, r.geom_27700 AS g,
         ST_LineLocatePoint(r.geom_27700, site.pt) AS frac,
         ST_Distance(r.geom_27700, site.pt) AS d
  FROM site, river_network r
  WHERE ST_DWithin(r.geom_27700, site.pt, p_snap_m)
  ORDER BY r.geom_27700 <-> site.pt, r.edge_id
  LIMIT 1
),
-- down_km: river distance from the site to the edge's downstream end. The first edge
-- is cut at the site; a site at the very start of an edge (frac 0) keeps no line (g NULL).
up (edge_id, from_node, g, down_km, path) AS (
  SELECT snap.edge_id, snap.from_node,
         CASE WHEN snap.frac > 0 THEN ST_LineSubstring(snap.g, 0, snap.frac) END,
         0::double precision,
         ARRAY[snap.edge_id]
  FROM snap
  UNION ALL
  SELECT r.edge_id, r.from_node, r.geom_27700,
         up.down_km + coalesce(ST_Length(up.g), 0) / 1000,
         up.path || r.edge_id
  FROM up
  JOIN river_network r ON r.to_node = up.from_node
  WHERE up.down_km + coalesce(ST_Length(up.g), 0) / 1000 < p_max_km
    AND r.edge_id <> ALL (up.path)
),
edges AS (
  SELECT DISTINCT ON (up.edge_id) up.edge_id, up.g, up.down_km
  FROM up
  WHERE up.g IS NOT NULL
  ORDER BY up.edge_id, up.down_km
),
hits AS (
  SELECT s.*, e.edge_id AS river_edge_id,
         e.down_km + ST_Length(e.g) / 1000 * (1 - ST_LineLocatePoint(
           e.g, ST_ClosestPoint(e.g, s.geom_27700))) AS along_km,
         ST_Distance(e.g, s.geom_27700) AS off_m
  FROM edges e
  JOIN v_source_indicators s ON ST_DWithin(s.geom_27700, e.g, p_buffer_m)
)
SELECT DISTINCT ON (h.indicator_kind, h.indicator_id)
       p_site_code,
       snap.edge_id,
       snap.d::real,
       h.indicator_kind,
       h.indicator_id,
       h.source_id,
       h.source_record_id,
       h.category,
       h.subcategory,
       h.name,
       h.operator,
       h.status,
       h.location_confidence,
       h.indicator_evidence_type,
       h.indicator_confidence,
       h.river_edge_id,
       r.name,
       round(h.along_km::numeric, 3)::real,
       round(h.off_m::numeric, 1)::real,
       'upstream_co_location'::text,
       round((h.indicator_confidence * location_weight(h.location_confidence))::numeric, 3)::real,
       h.geom
FROM hits h
CROSS JOIN snap
JOIN river_network r ON r.edge_id = h.river_edge_id
WHERE h.along_km <= p_max_km
ORDER BY h.indicator_kind, h.indicator_id, h.along_km
$$;

-- v_upstream_sources for every surface-water sampling site, at the default distances.
-- A table rebuilt by refresh_analysis_views(), not a materialised view: since
-- PostgreSQL 17, CREATE/REFRESH MATERIALIZED VIEW run with search_path = pg_catalog,
-- pg_temp, so PostGIS (installed in public) and these functions are not found there.
CREATE TABLE IF NOT EXISTS site_upstream_sources AS
SELECT u.* FROM v_upstream_sources(NULL) u
WITH NO DATA;
CREATE INDEX IF NOT EXISTS site_upstream_sources_site_idx ON site_upstream_sources (site_code);
CREATE INDEX IF NOT EXISTS site_upstream_sources_ind_idx
  ON site_upstream_sources (indicator_kind, indicator_id);

-- Per site, medium and determinand. Never mixes media (A5). value_ng_l holds the LOD for
-- below-LOD results, so the value columns use detected results only and the LOD range is
-- reported separately. Mass-per-mass media (sediment, biota) have no ng/L values; their
-- units are listed. Measured results: evidence_type 'measurement', confidence 1.
CREATE OR REPLACE VIEW v_pfas_site_summary AS
WITH x AS (
  SELECT w.*,
         row_number() OVER (PARTITION BY w.source_id, w.site_code, w.medium, w.determinand_code
                            ORDER BY w.sampled_at DESC, w.source_record_id DESC) AS rn
  FROM water_samples w
)
SELECT x.source_id,
       x.site_code,
       x.medium,
       x.determinand_code,
       max(x.determinand) FILTER (WHERE x.rn = 1)                       AS determinand,
       max(x.site_name) FILTER (WHERE x.rn = 1)                         AS site_name,
       count(*)                                                        AS n_samples,
       count(*) FILTER (WHERE x.is_below_lod)                          AS n_below_lod,
       round(avg(x.is_below_lod::int)::numeric, 3)                     AS share_below_lod,
       count(*) FILTER (WHERE NOT x.is_below_lod AND x.value_ng_l IS NOT NULL)
                                                                       AS n_detected,
       max(x.value_ng_l) FILTER (WHERE NOT x.is_below_lod)             AS max_detected_ng_l,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY x.value_ng_l)
         FILTER (WHERE NOT x.is_below_lod)                             AS median_detected_ng_l,
       min(x.value_ng_l) FILTER (WHERE x.is_below_lod)                 AS min_lod_ng_l,
       max(x.value_ng_l) FILTER (WHERE x.is_below_lod)                 AS max_lod_ng_l,
       array_agg(DISTINCT x.unit) FILTER (WHERE x.unit IS NOT NULL)    AS units,
       min(x.sampled_at)                                               AS first_sampled_at,
       max(x.sampled_at)                                               AS latest_sampled_at,
       bool_or(x.attrs->>'sampled_at_precision' = 'month')             AS month_precision_dates,
       max(x.value_ng_l) FILTER (WHERE x.rn = 1)                       AS latest_value_ng_l,
       max(x.result_value) FILTER (WHERE x.rn = 1)                     AS latest_result_value,
       max(x.unit) FILTER (WHERE x.rn = 1)                             AS latest_unit,
       bool_or(x.is_below_lod) FILTER (WHERE x.rn = 1)                 AS latest_is_below_lod,
       'measurement'::text                                             AS evidence_type,
       1.0::real                                                       AS confidence,
       (array_agg(x.geom ORDER BY x.sampled_at DESC))[1]               AS geom
FROM x
GROUP BY x.source_id, x.site_code, x.medium, x.determinand_code;

-- Rebuilds the stored part of the analysis layer and returns its row counts.
-- SECURITY DEFINER (owned by the migration role) with a fixed search_path, so the
-- least-privilege ingest role can run it; it needs TRUNCATE, which ingest does not have.
CREATE OR REPLACE FUNCTION refresh_analysis_views()
RETURNS TABLE (view_name TEXT, n_rows BIGINT)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = public, pg_temp AS $$
BEGIN
  TRUNCATE site_upstream_sources;
  INSERT INTO site_upstream_sources
  SELECT u.*
  FROM (SELECT DISTINCT w.site_code
        FROM water_samples w
        WHERE w.site_code IS NOT NULL AND w.medium = ANY (surface_water_media())) s
  CROSS JOIN LATERAL v_upstream_sources(s.site_code) u
  ORDER BY u.site_code, u.along_river_km, u.indicator_kind, u.indicator_id;
  RETURN QUERY SELECT 'site_upstream_sources'::text, count(*) FROM site_upstream_sources;
END
$$;
REVOKE ALL ON FUNCTION refresh_analysis_views() FROM PUBLIC;
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ingest') THEN
    GRANT EXECUTE ON FUNCTION refresh_analysis_views() TO ingest;
  END IF;
END $$;
-- Build it now, so the table is usable straight after the migration.
SELECT * FROM refresh_analysis_views();
