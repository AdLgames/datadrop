"""A2: EA historic and authorised landfill boundaries -> pfas_features (CLAUDE.md §6).

For each layer in config/landfills.yaml (one AgentRun, job key "ea_landfills:<layer>"):
  1. find the current GeoPackage ZIP on the data.gov.uk CKAN record (package_show)
  2. stream it to a temp dir and archive it to R2 (sha256-deduped)
  3. read it with pyogrio straight from the ZIP (/vsizip/), bbox-filtered to the
     scope's buffered EPSG:27700 bounds, then keep features intersecting the scope
     polygon (whole polygons are kept, not cut)
  4. make_valid(), keep polygonal parts, dissolve repeated ids into one MultiPolygon
  5. upsert in id order, in batches; each batch commits with its checkpoint

Resume: the checkpoint holds the file's sha256 and the last id written. A rerun on
the same file skips ids already written; a new file starts again from the top.
Drift: snapshot (rows in scope vs the median of the last 5 complete runs).
Personal data: operator/holder names go through redact_operator(); address columns
are never read; the site name is dropped when a named operator was redacted.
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

import pyogrio
import shapely
from shapely.geometry import MultiPolygon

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
    object_store,
    polygonal,
    redact_operator,
)

log = logging.getLogger("agents.ea_landfills")
_clean = clean_value

JOB_PREFIX = "ea_landfills"
DRIFT = DriftPolicy("snapshot")
CATEGORY = "landfill"
GEOM_EXPRS = {
    "geom": "ST_Transform(ST_SetSRID(ST_GeomFromWKB(%s), 27700), 4326)",
    "geom_27700": "ST_SetSRID(ST_GeomFromWKB(%s), 27700)",
}


# --------------------------------------------------------------------------- discovery


def resolve_download(http: Http, ckan_api: str, layer: dict[str, Any]) -> tuple[str, str]:
    """(url, filename) of the layer's GeoPackage ZIP from its CKAN record."""
    return ckan_resource(http, ckan_api, layer["ckan_package"], layer["resource_suffix"])


# --------------------------------------------------------------------------- geometry


def read_layer(path: str, bbox: tuple[float, float, float, float] | None):
    gdf = pyogrio.read_dataframe(path, bbox=bbox)
    if gdf.crs is None or gdf.crs.to_epsg() != 27700:
        raise RuntimeError(f"{path} is not EPSG:27700 (got {gdf.crs})")
    return gdf


# --------------------------------------------------------------------------- transform


def transform(props: dict[str, Any], geom: MultiPolygon, layer: dict[str, Any]) -> dict[str, Any]:
    """One pfas_features row from a feature's properties and its (valid) geometry."""
    rid = _clean(props[layer["id_field"]])
    if rid is None:
        raise ValueError("feature without an id")
    rid = str(rid)

    named, redacted_any = None, False
    for f in layer.get("operator_fields", []):
        raw = _clean(props.get(f))
        if raw is None:
            continue
        kept = redact_operator(str(raw))
        if kept is None:
            redacted_any = True
        elif named is None:
            named = kept

    name = _clean(props.get(layer["name_field"]))
    if redacted_any:  # a person ran the site: their name may be in the site name too
        name = None

    if "status_field" in layer:
        raw_status = _clean(props.get(layer["status_field"]))
        status = layer["status_map"].get(raw_status) if raw_status else None
        if raw_status and status is None:
            log.warning("unmapped status %r on %s; storing NULL", raw_status, rid)
    else:
        status = layer["status"]

    attrs: dict[str, Any] = {}
    for out, f in layer.get("redacted_attrs", {}).items():
        v = _clean(props.get(f))
        v = redact_operator(str(v)) if v is not None else None
        if v is not None:
            attrs[out] = v
    for out, f in layer.get("attrs", {}).items():
        v = _clean(props.get(f))
        if v is not None:
            attrs[out] = v
    for out, flags in layer.get("flag_lists", {}).items():
        attrs[out] = [
            label for label, f in flags.items() if str(props.get(f) or "").strip().lower() == "yes"
        ]

    wkb = shapely.to_wkb(geom, hex=False)
    row = {
        "source_id": layer["source_id"],
        "source_record_id": rid,
        "category": CATEGORY,
        "subcategory": layer["subcategory"],
        "name": name,
        "operator": named,
        "status": status,
        "evidence_type": "co_location",
        "confidence": float(layer["confidence"]),
        "location_confidence": "exact",
        "attrs": attrs,
    }
    row["content_hash"] = content_hash({**row, "geom_sha256": hashlib.sha256(wkb).hexdigest()})
    row["geom"] = wkb
    row["geom_27700"] = wkb
    return row


def build_rows(gdf, layer: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows sorted by id; repeated ids are dissolved into one MultiPolygon."""
    id_field = layer["id_field"]
    props_cols = [c for c in gdf.columns if c != gdf.geometry.name]
    groups: dict[str, list[int]] = {}
    for i, v in enumerate(gdf[id_field].tolist()):
        key = _clean(v)
        if key is None:
            log.warning("skipping a feature with no %s", id_field)
            continue
        groups.setdefault(str(key), []).append(i)
    rows = []
    geoms = gdf.geometry.values
    for rid in sorted(groups):
        idx = groups[rid]
        geom = polygonal(
            shapely.union_all([g for g in geoms[idx] if g is not None])
            if len(idx) > 1
            else geoms[idx[0]]
        )
        if geom is None:
            log.warning("%s %s has no polygon geometry; skipped", layer["subcategory"], rid)
            continue
        props = gdf.iloc[idx[0]][props_cols].to_dict()
        rows.append(transform(props, geom, layer))
    return rows


# --------------------------------------------------------------------------- run


def run_layer(
    name: str,
    *,
    scope: Scope,
    cfg: dict[str, Any],
    http: Http,
    store=None,
    conn=None,
    deadline_min: float | None = None,
    clock: Callable[[], float] | None = None,
    workdir: Path | None = None,
) -> int:
    layer = cfg["layers"][name]
    kw: dict[str, Any] = {"deadline_min": deadline_min, "drift": DRIFT, "conn": conn}
    if clock is not None:
        kw["clock"] = clock
    with (
        tempfile.TemporaryDirectory(dir=workdir) as tmp,
        AgentRun(f"{JOB_PREFIX}:{name}", **kw) as run,
    ):
        url, filename = resolve_download(http, cfg["ckan_api"], layer)
        zip_path, sha, nbytes = http.download(url, Path(tmp) / Path(filename).name)
        log.info("%s: downloaded %s (%.1f MB)", name, filename, nbytes / 1e6)
        with run.tx() as cur:
            archive_file(
                cur,
                store,
                source_id=layer["source_id"],
                path=zip_path,
                filename=Path(filename).name,
                kind="landfill_gpkg",
                origin_url=url,
                sha256=sha,
                nbytes=nbytes,
            )

        gdf = read_layer(gpkg_path_in_zip(zip_path), scope.bbox_27700(run.conn))
        gdf = scope.clip_gdf(gdf, run.conn)
        rows = build_rows(gdf, layer)
        log.info("%s: %d features in scope %s", name, len(rows), scope.name)

        load_snapshot(
            run,
            rows,
            file_sha=sha,
            table="pfas_features",
            batch_size=int(cfg.get("batch_size", 500)),
            sql_exprs=GEOM_EXPRS,
            extra={"file": filename, "url": url},
        )
        run.detail.update({"file": filename, "sha256": sha, "in_scope": len(rows)})
    return run.exit_code


def run(
    layers: list[str] | None = None,
    *,
    scope: Scope | None = None,
    http_factory: Callable[[str], Http] = Http,
    store: Any = "auto",
    conn=None,
    deadline_min: float | None = None,
    clock: Callable[[], float] | None = None,
) -> int:
    """Run every layer (or `layers`). store="auto" picks R2/local/skip from the env."""
    cfg = load_config("landfills")
    names = layers or list(cfg["layers"])
    unknown = set(names) - set(cfg["layers"])
    if unknown:
        raise SystemExit(f"unknown layer(s): {', '.join(sorted(unknown))}")
    scope = scope or Scope.from_env()
    store = object_store() if store == "auto" else store
    # One deadline for the whole process, shared by the layers in order.
    if deadline_min is None:
        env = os.environ.get("DEADLINE_MIN")
        deadline_min = float(env) if env else DEFAULT_DEADLINE_MIN
    now = clock or time.monotonic
    t0 = now()
    codes = []
    for name in names:
        remaining = deadline_min - (now() - t0) / 60.0
        if remaining <= 0.1:
            log.warning("deadline reached; layer %s left for the next run", name)
            break
        try:
            with http_factory(cfg["layers"][name]["source_id"]) as http:
                codes.append(
                    run_layer(
                        name,
                        scope=scope,
                        cfg=cfg,
                        http=http,
                        store=store,
                        conn=conn,
                        deadline_min=remaining,
                        clock=clock,
                    )
                )
        except Exception:
            log.exception("layer %s failed", name)
            codes.append(EXIT_ERROR)
    if EXIT_ERROR in codes:
        return EXIT_ERROR
    return EXIT_DRIFT if EXIT_DRIFT in codes else EXIT_OK


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--layer", action="append", help="only this layer (repeatable)")
    ap.add_argument("--deadline-min", type=float, default=None)
    args = ap.parse_args()
    return run(args.layer, deadline_min=args.deadline_min)


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
