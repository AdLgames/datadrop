"""Load local-authority polygons for the active scope and build scope_areas (Tier 0).

Source: ONS Open Geography ArcGIS FeatureServer layer named in config/scope.yaml.
Writes : admin_areas (one row per LAD), scope_areas (buffered union + bbox per scope).
Archive: the raw GeoJSON pages go to R2 under raw/<source_id>/...

Coordinates are requested as EPSG:4326 GeoJSON and transformed to EPSG:27700 by
PostGIS (see docs/DECISIONS.md).
"""

from __future__ import annotations

import json
import logging
import tempfile
from pathlib import Path
from typing import Any

from agents._common import (
    AgentRun,
    DriftPolicy,
    Http,
    Scope,
    archive_file,
    content_hash,
    entrypoint,
    load_config,
    object_store,
    upsert_rows,
)

log = logging.getLogger("agents.la_boundaries")

DRIFT = DriftPolicy("snapshot")

GEOM_EXPRS = {
    "geom": "ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)))",
    "geom_27700": "ST_Multi(ST_Transform(ST_MakeValid("
    "ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326)), 27700))",
}


def fetch_pages(http: Http, cfg: dict[str, Any], where: str) -> list[tuple[str, dict]]:
    """All pages of the layer query as (url, geojson). Pages by resultOffset."""
    url = cfg["layer_url"].rstrip("/") + "/query"
    size = int(cfg.get("page_size", 200))
    pages, offset = [], 0
    while True:
        params = {
            "where": where,
            "outFields": f"{cfg['code_field']},{cfg['name_field']}",
            "outSR": 4326,
            "f": "geojson",
            "orderByFields": cfg["code_field"],
            "resultOffset": offset,
            "resultRecordCount": size,
        }
        resp = http.get(url, params=params)
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"ArcGIS error: {data['error']}")
        pages.append((str(resp.url), data))
        n = len(data.get("features", []))
        exceeded = (data.get("properties") or {}).get("exceededTransferLimit")
        if n < size and not exceeded:
            break
        offset += n
    return pages


def source_count(http: Http, cfg: dict[str, Any], where: str) -> int:
    url = cfg["layer_url"].rstrip("/") + "/query"
    data = http.get_json(url, params={"where": where, "returnCountOnly": "true", "f": "json"})
    return int(data["count"])


def transform(feature: dict, cfg: dict[str, Any], source_id: str) -> dict[str, Any]:
    props = feature["properties"]
    code = props[cfg["code_field"]]
    name = props[cfg["name_field"]]
    geom = feature["geometry"]
    if geom is None:
        raise ValueError(f"{code} has no geometry")
    geom_json = json.dumps(geom, separators=(",", ":"))
    return {
        "lad_code": code,
        "name": name,
        "vintage": cfg["vintage"],
        "source_id": source_id,
        "geom": geom_json,
        "geom_27700": geom_json,
        "content_hash": content_hash(
            {"code": code, "name": name, "vintage": cfg["vintage"], "geom": geom}
        ),
    }


def rebuild_scope_area(cur, scope: Scope) -> int:
    """Buffered union of the scope's LADs (+ bbox). Returns number of LADs used."""
    codes = [
        c
        for (c,) in cur.execute("SELECT lad_code FROM admin_areas ORDER BY lad_code").fetchall()
        if scope.includes(c)
    ]
    if not codes:
        raise RuntimeError(f"no admin_areas rows for scope {scope.name}")
    cur.execute(
        """
        WITH u AS (
          SELECT ST_Multi(ST_Buffer(ST_Union(geom_27700), %(buf)s)) AS g
          FROM admin_areas WHERE lad_code = ANY(%(codes)s)
        )
        INSERT INTO scope_areas (scope, lad_codes, buffer_m, geom_27700,
                                 bbox_minx, bbox_miny, bbox_maxx, bbox_maxy, updated_at)
        SELECT %(scope)s, %(codes)s, %(buf)s, g,
               ST_XMin(g), ST_YMin(g), ST_XMax(g), ST_YMax(g), now()
        FROM u
        ON CONFLICT (scope) DO UPDATE SET
          lad_codes = EXCLUDED.lad_codes, buffer_m = EXCLUDED.buffer_m,
          geom_27700 = EXCLUDED.geom_27700,
          bbox_minx = EXCLUDED.bbox_minx, bbox_miny = EXCLUDED.bbox_miny,
          bbox_maxx = EXCLUDED.bbox_maxx, bbox_maxy = EXCLUDED.bbox_maxy,
          updated_at = now()
        """,
        {"scope": scope.name, "codes": codes, "buf": int(scope.buffer_m)},
    )
    return len(codes)


def run(scope: Scope | None = None, http: Http | None = None, store=None, conn=None) -> int:
    scope = scope or Scope.from_env()
    cfg = load_config("scope")["boundaries"]
    source_id = cfg["source_id"]
    where = scope.arcgis_where(cfg["code_field"])
    own_http = http is None
    http = http or Http(source_id)
    store = store or object_store()
    try:
        with AgentRun(f"la_boundaries:{scope.name}", drift=DRIFT, conn=conn) as run:
            pages = fetch_pages(http, cfg, where)
            rows = [transform(f, cfg, source_id) for _, data in pages for f in data["features"]]
            run.seen(len(rows))
            expected = source_count(http, cfg, where)
            if len(rows) != expected:
                raise RuntimeError(f"fetched {len(rows)} features but the layer reports {expected}")
            if scope.lad_codes is not None:
                missing = sorted(set(scope.lad_codes) - {r["lad_code"] for r in rows})
                if missing:
                    raise RuntimeError(
                        f"LAD codes in config/scope.yaml not found in {cfg['vintage']}: {missing}"
                    )
            with tempfile.TemporaryDirectory() as tmp, run.tx() as cur:
                for i, (url, data) in enumerate(pages):
                    p = Path(tmp) / f"{cfg['vintage']}_{scope.name}_p{i:03d}.geojson"
                    p.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
                    archive_file(
                        cur, store, source_id=source_id, path=p, kind="boundary", origin_url=url
                    )
                written, _ = upsert_rows(
                    cur, "admin_areas", rows, key_cols=("lad_code",), sql_exprs=GEOM_EXPRS
                )
                run.written(written)
                n = rebuild_scope_area(cur, scope)
                run.checkpoint.set(cur, cfg["vintage"], extra={"lad_count": n})
            run.complete()
            log.info("scope %s: %d LADs (%d changed)", scope.name, n, written)
        return run.exit_code
    finally:
        if own_http:
            http.close()


if __name__ == "__main__":
    raise SystemExit(entrypoint(run))
