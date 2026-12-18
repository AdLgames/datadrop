"""A3: receptor polygons and the river network (CLAUDE.md §6).

Polygon layers (config/receptors.yaml "layers"; job key "receptor_zones:<layer>"):
  SPZ (merged), WFD Cycle 4 river water body catchments, groundwater bodies and
  surface water operational catchments -> receptor_zones.
Rivers ("rivers"; job key "receptor_zones:rivers"):
  OS Open Rivers watercourse links -> river_network, with from_node -> to_node always
  pointing downstream.

Per layer: discover the current file (CKAN package_show / OS Downloads API), stream it
to a temp dir, archive it to R2, read it in place with pyogrio (scope bbox in
EPSG:27700), keep features intersecting the scope polygon, then load the snapshot in
resumable batches (agents._common.load_snapshot). Polygons are make_valid()-ed and
simplified to 5 m in EPSG:27700 before storage; the unsimplified in-scope originals
go to R2 as GeoParquet. When a snapshot completes, rows of that source it didn't
touch are pruned (receptor layers have no status column). Drift: snapshot.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import geopandas as gpd
import pyogrio
import shapely
from shapely.geometry import LineString

from agents._common import (
    DEFAULT_DEADLINE_MIN,
    EXIT_DRIFT,
    EXIT_ERROR,
    EXIT_OK,
    AgentRun,
    DriftPolicy,
    Http,
    Scope,
    archive_file,
    ckan_resource,
    clean_value,
    content_hash,
    entrypoint,
    gpkg_path_in_zip,
    load_config,
    load_snapshot,
    md5_file,
    object_store,
    os_download,
    polygonal,
)

log = logging.getLogger("agents.receptor_zones")

JOB_PREFIX = "receptor_zones"
DRIFT = DriftPolicy("snapshot")
POLY_EXPRS = {
    "geom": "ST_Multi(ST_Transform(ST_SetSRID(ST_GeomFromWKB(%s), 27700), 4326))",
    "geom_27700": "ST_Multi(ST_SetSRID(ST_GeomFromWKB(%s), 27700))",
}
LINE_EXPRS = {
    "geom": "ST_Transform(ST_Force2D(ST_SetSRID(ST_GeomFromWKB(%s), 27700)), 4326)",
    "geom_27700": "ST_Force2D(ST_SetSRID(ST_GeomFromWKB(%s), 27700))",
}


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# --------------------------------------------------------------------------- reading


def read_scope(path: str, scope: Scope, conn, layer: str | None = None):
    gdf = pyogrio.read_dataframe(path, layer=layer, bbox=scope.bbox_27700(conn))
    if gdf.crs is None or gdf.crs.to_epsg() != 27700:
        raise RuntimeError(f"{path} is not EPSG:27700 (got {gdf.crs})")
    return scope.clip_gdf(gdf, conn)


# --------------------------------------------------------------------------- polygons


def zone_type_of(props: dict[str, Any], layer: dict[str, Any]) -> str | None:
    if "zone_type" in layer:
        return layer["zone_type"]
    raw = clean_value(props.get(layer["zone_type_field"]))
    return layer["zone_type_map"].get(str(raw)) if raw is not None else None


def polygon_rows(gdf, layer: dict[str, Any], tolerance_m: float) -> tuple[list[dict], Any]:
    """(rows for receptor_zones, GeoDataFrame of the unsimplified originals kept)."""
    geom_col = gdf.geometry.name
    rows: dict[str, dict[str, Any]] = {}
    originals: dict[str, tuple[dict[str, Any], Any]] = {}
    for props, geom in zip(
        gdf.drop(columns=geom_col).to_dict("records"), gdf.geometry.values, strict=True
    ):
        zone_type = zone_type_of(props, layer)
        if zone_type is None:
            log.warning("%s: unmapped zone type %r; skipped", layer["source_id"], props)
            continue
        orig = polygonal(geom)
        if orig is None:
            continue
        orig_wkb = shapely.to_wkb(orig)
        if layer.get("id_field"):
            rid = clean_value(props.get(layer["id_field"]))
            if rid is None:
                log.warning(
                    "%s: feature without %s; skipped", layer["source_id"], layer["id_field"]
                )
                continue
            rid = str(rid)
        else:  # no ids in the source: the geometry is the identity
            rid = f"{zone_type}:{_sha(orig_wkb)[:20]}"
        if rid in rows:
            # repeated id: merge the parts (SPZ duplicates are identical and collapse)
            merged = polygonal(shapely.union_all([originals[rid][1], orig]))
            originals[rid] = (originals[rid][0], merged)
            orig, orig_wkb = merged, shapely.to_wkb(merged)
        else:
            originals[rid] = (props, orig)
        simple = polygonal(orig.simplify(tolerance_m, preserve_topology=True)) or orig
        attrs = {}
        for out, col in (layer.get("attrs") or {}).items():
            v = clean_value(props.get(col))
            if v is not None:
                attrs[out] = v
        name = clean_value(props.get(layer["name_field"])) if layer.get("name_field") else None
        row = {
            "source_id": layer["source_id"],
            "source_record_id": rid,
            "zone_type": zone_type,
            "name": name,
            "attrs": attrs,
        }
        # hash the unsimplified geometry: a change in the source, not in our simplifier
        row["content_hash"] = content_hash({**row, "geom_sha256": _sha(orig_wkb)})
        wkb = shapely.to_wkb(simple)
        row["geom"] = wkb
        row["geom_27700"] = wkb
        rows[rid] = row
    orig_gdf = gpd.GeoDataFrame(
        [
            {"source_record_id": k, **{c: clean_value(v) for c, v in p.items()}}
            for k, (p, _) in originals.items()
        ],
        geometry=[g for _, g in originals.values()],
        crs=27700,
    )
    return list(rows.values()), orig_gdf


def write_geoparquet(gdf, path: Path) -> Path:
    gdf = gdf.sort_values("source_record_id").reset_index(drop=True)
    gdf.to_parquet(path, index=False, compression="zstd")
    return path


# --------------------------------------------------------------------------- rivers


def river_rows(gdf, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    geom_col = gdf.geometry.name
    rows = []
    for props, geom in zip(
        gdf.drop(columns=geom_col).to_dict("records"), gdf.geometry.values, strict=True
    ):
        if geom is None or geom.is_empty:
            continue
        if geom.geom_type == "MultiLineString":  # OS Open Rivers links are single lines
            merged = shapely.line_merge(geom)
            if not isinstance(merged, LineString):
                log.warning("river link %s is not one line; skipped", props.get(cfg["id_field"]))
                continue
            geom = merged
        a, b = str(props[cfg["from_field"]]), str(props[cfg["to_field"]])
        flow = clean_value(props.get(cfg["flow_field"]))
        if flow in cfg.get("reverse_values", []):
            a, b = b, a
            geom = geom.reverse()
        name = next((n for n in (clean_value(props.get(f)) for f in cfg["name_fields"]) if n), None)
        wkb = shapely.to_wkb(geom)
        row = {
            "edge_id": str(props[cfg["id_field"]]),
            "from_node": a,
            "to_node": b,
            "name": name,
            "flow_dir": flow,
            "form": clean_value(props.get(cfg["form_field"])),
            "source_id": cfg["source_id"],
        }
        row["content_hash"] = content_hash({**row, "geom_sha256": _sha(wkb)})
        row["geom"] = wkb
        row["geom_27700"] = wkb
        rows.append(row)
    return rows


# --------------------------------------------------------------------------- run


def _agent_run(job: str, conn, deadline_min, clock) -> AgentRun:
    kw: dict[str, Any] = {"deadline_min": deadline_min, "drift": DRIFT, "conn": conn}
    if clock is not None:
        kw["clock"] = clock
    return AgentRun(f"{JOB_PREFIX}:{job}", **kw)


def _fetch(http: Http, url: str, filename: str, tmp: str, md5: str | None = None):
    path, sha, nbytes = http.download(url, Path(tmp) / Path(filename).name)
    if md5 and md5_file(path) != md5:
        raise RuntimeError(f"md5 mismatch for {filename}")
    log.info("downloaded %s (%.1f MB)", filename, nbytes / 1e6)
    return path, sha, nbytes


def run_polygons(
    name: str, *, scope: Scope, cfg: dict, http: Http, store=None, conn=None,
    deadline_min: float | None = None, clock=None,
) -> int:  # fmt: skip
    layer = cfg["layers"][name]
    with tempfile.TemporaryDirectory() as tmp, _agent_run(name, conn, deadline_min, clock) as run:
        url, filename = ckan_resource(
            http, cfg["ckan_api"], layer["ckan_package"], layer["resource_suffix"]
        )
        zip_path, sha, nbytes = _fetch(http, url, filename, tmp)
        gdf = read_scope(gpkg_path_in_zip(zip_path), scope, run.conn)
        rows, originals = polygon_rows(gdf, layer, float(cfg["simplify_tolerance_m"]))
        log.info("%s: %d zones in scope %s", name, len(rows), scope.name)
        parquet = write_geoparquet(originals, Path(tmp) / f"{name}_{scope.name}_original.parquet")
        with run.tx() as cur:
            archive_file(cur, store, source_id=layer["source_id"], path=zip_path,
                         filename=Path(filename).name, kind="receptor_gpkg", origin_url=url,
                         sha256=sha, nbytes=nbytes)  # fmt: skip
            archive_file(cur, store, source_id=layer["source_id"], path=parquet,
                         kind="geoparquet_original", origin_url=url)  # fmt: skip
        load_snapshot(
            run,
            rows,
            file_sha=sha,
            table="receptor_zones",
            batch_size=int(cfg.get("batch_size", 500)),
            sql_exprs=POLY_EXPRS,
            prune_where=("source_id = %s", [layer["source_id"]]),
            extra={"file": filename, "url": url},
        )
        run.detail.update({"file": filename, "sha256": sha, "in_scope": len(rows)})
    return run.exit_code


def run_rivers(
    *, scope: Scope, cfg: dict, http: Http, store=None, conn=None,
    deadline_min: float | None = None, clock=None,
) -> int:  # fmt: skip
    rcfg = cfg["rivers"]
    with (
        tempfile.TemporaryDirectory() as tmp,
        _agent_run("rivers", conn, deadline_min, clock) as run,
    ):
        url, filename, md5 = os_download(
            http, cfg["os_downloads_api"], rcfg["os_product"], rcfg["os_format"]
        )
        zip_path, sha, nbytes = _fetch(http, url, filename, tmp, md5)
        with run.tx() as cur:
            archive_file(cur, store, source_id=rcfg["source_id"], path=zip_path,
                         filename=filename, kind="river_gpkg", origin_url=url,
                         sha256=sha, nbytes=nbytes)  # fmt: skip
        gdf = read_scope(
            gpkg_path_in_zip(zip_path, rcfg.get("gpkg_member")), scope, run.conn, rcfg["layer"]
        )
        rows = river_rows(gdf, rcfg)
        log.info("rivers: %d links in scope %s", len(rows), scope.name)
        load_snapshot(
            run,
            rows,
            file_sha=sha,
            table="river_network",
            key_col="edge_id",
            key_cols=("edge_id",),
            batch_size=int(cfg.get("batch_size", 500)) * 4,
            sql_exprs=LINE_EXPRS,
            prune_where=("source_id = %s", [rcfg["source_id"]]),
            extra={"file": filename, "url": url},
        )
        run.detail.update({"file": filename, "sha256": sha, "in_scope": len(rows)})
    return run.exit_code


def jobs(cfg: dict) -> list[str]:
    """Enabled jobs in run order: polygon layers, then rivers."""
    return [n for n, layer in cfg["layers"].items() if layer.get("enabled", True)] + ["rivers"]


def run(
    only: list[str] | None = None,
    *,
    scope: Scope | None = None,
    http_factory: Callable[[str], Http] = Http,
    store: Any = "auto",
    conn=None,
    deadline_min: float | None = None,
    clock: Callable[[], float] | None = None,
) -> int:
    """Run every enabled job (or `only`). store="auto" picks R2/local/skip from the env."""
    cfg = load_config("receptors")
    names = only or jobs(cfg)
    unknown = set(names) - set(jobs(cfg))
    if unknown:
        raise SystemExit(f"unknown or disabled job(s): {', '.join(sorted(unknown))}")
    scope = scope or Scope.from_env()
    store = object_store() if store == "auto" else store
    if deadline_min is None:
        env = os.environ.get("DEADLINE_MIN")
        deadline_min = float(env) if env else DEFAULT_DEADLINE_MIN
    now = clock or time.monotonic
    t0 = now()
    codes = []
    for name in names:
        remaining = deadline_min - (now() - t0) / 60.0
        if remaining <= 0.1:
            log.warning("deadline reached; %s left for the next run", name)
            break
        source_id = (
            cfg["rivers"]["source_id"] if name == "rivers" else cfg["layers"][name]["source_id"]
        )
        kw = {"scope": scope, "cfg": cfg, "store": store, "conn": conn,
              "deadline_min": remaining, "clock": clock}  # fmt: skip
        try:
            with http_factory(source_id) as http:
                if name == "rivers":
                    codes.append(run_rivers(http=http, **kw))
                else:
                    codes.append(run_polygons(name, http=http, **kw))
        except Exception:
            log.exception("%s failed", name)
            codes.append(EXIT_ERROR)
    if EXIT_ERROR in codes:
        return EXIT_ERROR
    return EXIT_DRIFT if EXIT_DRIFT in codes else EXIT_OK


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", action="append", help="only this job (repeatable): spz, wfd_river, "
                    "wfd_gw, op_catchment, rivers")  # fmt: skip
    ap.add_argument("--deadline-min", type=float, default=None)
    args = ap.parse_args()
    return run(args.only, deadline_min=args.deadline_min)


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
