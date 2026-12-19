"""A4: seed water_samples with the Fidra / University of York TFA survey (CLAUDE.md §6).

Source: Stanforth et al. (2026), Environ. Sci.: Processes Impacts,
doi:10.1039/d6em00715e, supplementary information Table S3: 214 river samples from 54
UK sites (July 2022 - April 2023), each with latitude/longitude, river, region, season
and the TFA result. Licence CC BY (article); see config/sources.yaml and
docs/DECISIONS.md.

The publisher refuses automated downloads, so the SI PDF is uploaded by hand to R2
under seed/fidra_tfa/ (or passed with --file). The agent checks its pinned sha256,
archives it to raw/, parses Table S3 with pdfplumber, keeps samples inside the scope
polygon and loads them into water_samples (determinand 'TFA', source 'fidra_tfa').

Values: result_value / value_ng_l are the reported ng/L. "<LOD" gives
is_below_lod = TRUE, result_value NULL and value_ng_l = the LOD (37.4 ng/L). The
study's statistically imputed value for <LOD samples is kept in attrs only: it is a
model estimate, not a measurement. Drift: snapshot.
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import re
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

import geopandas as gpd
import shapely

from agents._common import (
    AgentRun,
    DriftPolicy,
    Scope,
    archive_file,
    content_hash,
    entrypoint,
    load_config,
    load_snapshot,
    object_store,
    sha256_file,
)

log = logging.getLogger("agents.fidra_tfa_seed")

JOB_KEY = "fidra_tfa_seed"
DRIFT = DriftPolicy("snapshot")
GEOM_EXPRS = {"geom": "ST_SetSRID(ST_GeomFromWKB(%s), 4326)"}

SAMPLE_ID = re.compile(r"^(?P<campaign>UKS?_[A-Z]+)_(?P<season>[A-Z]{1,2})_(?P<n>\d+)$")
NUM = r"[\d,]+(?:\.\d+)?"
ROW = re.compile(
    rf"^\s*(?P<id>UKS?_[A-Z]+_[A-Z]{{1,2}}_\d+)\s+(?P<lat>-?\d+\.\d+)\s+(?P<lon>-?\d+\.\d+)\s+"
    rf"(?P<rest>.+?)\s+(?P<season>Summer|Autumn|Winter|Spring)\s+"
    rf"(?P<conc><LOD|{NUM})\s+(?P<imputed>{NUM})\s+(?P<discharge>{NUM}|–|-)\s*$"
)
HEADER_LINES = ("Sample ID", "concentration", "(ng/L)")
CONTINUATION = re.compile(r"^[A-Za-z][A-Za-z' -]{0,30}$")


class ParseError(RuntimeError):
    pass


# --------------------------------------------------------------------------- parsing


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def table_lines(pdf_path: str | Path, start: str, end: str) -> list[str]:
    """Text lines of the table between the `start` and `end` captions."""
    import pdfplumber

    lines: list[str] = []
    inside = False
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            for line in (page.extract_text() or "").splitlines():
                if not inside and line.startswith(start):
                    inside = True
                    continue
                if inside and line.startswith(end):
                    return lines
                if inside:
                    lines.append(line)
    if not inside:
        raise ParseError(f"caption {start!r} not found")
    raise ParseError(f"caption {end!r} not found after {start!r}")


def parse_rows(lines: list[str], regions: list[str]) -> list[dict[str, Any]]:
    """Table S3 rows. A short alphabetic line after a row continues its river name
    (wrapped cells such as "River Derwent / York", "Kilmarnock / Water")."""
    by_len = sorted(regions, key=len, reverse=True)
    rows: list[dict[str, Any]] = []
    last: dict[str, Any] | None = None
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith(HEADER_LINES):
            last = None
            continue
        m = ROW.match(line)
        if m:
            rest = m["rest"]
            region = next((r for r in by_len if rest.endswith(" " + r)), None)
            if region is None:
                raise ParseError(f"unknown region in row: {line!r}")
            last = {
                "sample_id": m["id"],
                "lat": float(m["lat"]),
                "lon": float(m["lon"]),
                "river": rest[: -len(region)].strip(),
                "region": region,
                "season": m["season"],
                "conc": m["conc"],
                "imputed": _num(m["imputed"]),
                "discharge": None if m["discharge"] in ("–", "-") else _num(m["discharge"]),
            }
            rows.append(last)
        elif last is not None and CONTINUATION.match(line):
            last["river"] = f"{last['river']} {line}"
        elif line.startswith("UK"):
            raise ParseError(f"unparsed sample row: {line!r}")
        else:
            last = None
    return rows


def site_code(sample_id: str) -> str:
    """Sample ID without its season part: UK_Y_SU_10 -> UK_Y_10 (same site every season)."""
    m = SAMPLE_ID.match(sample_id)
    if not m:
        raise ParseError(f"bad sample id {sample_id!r}")
    return f"{m['campaign']}_{m['n']}"


def validate(rows: list[dict[str, Any]], expected_rows: int | None) -> None:
    ids = [r["sample_id"] for r in rows]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ParseError(f"duplicate sample ids: {dupes}")
    if expected_rows is not None and len(rows) != expected_rows:
        raise ParseError(f"parsed {len(rows)} samples, expected {expected_rows}")
    coords: dict[str, set] = defaultdict(set)
    for r in rows:
        coords[site_code(r["sample_id"])].add((r["lat"], r["lon"]))
    moved = sorted(s for s, c in coords.items() if len(c) > 1)
    if moved:
        raise ParseError(f"sites with more than one position: {moved}")
    for r in rows:
        if not (49 < r["lat"] < 61 and -9 < r["lon"] < 2):
            raise ParseError(f"{r['sample_id']} lies outside the UK: {r['lat']}, {r['lon']}")


# --------------------------------------------------------------------------- transform


def transform(rows: list[dict[str, Any]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Parsed Table S3 rows -> water_samples rows."""
    out = []
    lod = float(cfg["lod_ng_l"])
    for r in rows:
        below = r["conc"] == "<LOD"
        value = None if below else _num(r["conc"])
        river = cfg.get("river_name_fixes", {}).get(r["river"], r["river"])
        month = dt.datetime.strptime(cfg["season_months"][r["season"]], "%Y-%m")
        attrs = {
            "season": r["season"],
            "sampled_at_precision": "month",
            "region": r["region"],
            "river_name_reported": r["river"],
            "result_reported": r["conc"],
            "lod_ng_l": lod,
            "loq_ng_l": cfg.get("loq_ng_l"),
            "imputed_ng_l": r["imputed"] if below else None,
            "modelled_discharge_m3_s": r["discharge"],
            "lat": r["lat"],
            "lon": r["lon"],
        }
        if value is not None and cfg.get("loq_ng_l") and value < float(cfg["loq_ng_l"]):
            attrs["below_loq"] = True
        row = {
            "source_id": cfg["source_id"],
            "source_record_id": r["sample_id"],
            "site_code": site_code(r["sample_id"]),
            "site_name": river,
            "medium": cfg.get("medium_overrides", {}).get(river, cfg["medium"]),
            "sampled_at": month.replace(tzinfo=dt.UTC),
            "determinand": cfg["determinand"],
            "determinand_code": cfg.get("determinand_code"),
            "result_value": value,
            "unit": cfg["unit"],
            "value_ng_l": lod if below else value,
            "is_below_lod": below,
            "attrs": {k: v for k, v in attrs.items() if v is not None},
        }
        row["content_hash"] = content_hash(row)
        row["geom"] = shapely.Point(r["lon"], r["lat"]).wkb
        out.append(row)
    return out


def in_scope(rows: list[dict[str, Any]], scope: Scope, conn) -> list[dict[str, Any]]:
    """Samples whose point lies inside the (buffered) scope polygon."""
    if not rows:
        return rows
    gdf = gpd.GeoDataFrame(
        {"i": range(len(rows))},
        geometry=[shapely.from_wkb(r["geom"]) for r in rows],
        crs="EPSG:4326",
    ).to_crs(27700)
    keep = scope.clip_gdf(gdf, conn)["i"].tolist()
    return [rows[i] for i in keep]


# --------------------------------------------------------------------------- run


def fetch_seed(store, cfg: dict[str, Any], tmp: str) -> tuple[Path, str]:
    """Download the one seed file under seed_prefix. Returns (path, key)."""
    if store is None:
        raise RuntimeError("no object store (ARCHIVE_MODE=skip): pass --file instead")
    keys = [k for k in store.list_keys(cfg["seed_prefix"]) if k.endswith(cfg["seed_suffix"])]
    if len(keys) != 1:
        raise RuntimeError(
            f"expected one {cfg['seed_suffix']} under {cfg['seed_prefix']} in the object "
            f"store, found {keys or 'none'}; upload the Stanforth et al. (2026) SI PDF there"
        )
    path = Path(tmp) / Path(keys[0]).name
    store.get_file(keys[0], path)
    return path, keys[0]


def run(
    path: str | Path | None = None,
    *,
    scope: Scope | None = None,
    store: Any = "auto",
    conn=None,
    deadline_min: float | None = None,
    clock=None,
    cfg: dict[str, Any] | None = None,
) -> int:
    cfg = cfg or load_config("fidra_tfa")
    scope = scope or Scope.from_env()
    store = object_store() if store == "auto" else store
    kw: dict[str, Any] = {"drift": DRIFT, "conn": conn}
    if deadline_min is not None:
        kw["deadline_min"] = deadline_min
    if clock is not None:
        kw["clock"] = clock
    with tempfile.TemporaryDirectory() as tmp, AgentRun(JOB_KEY, **kw) as run_:
        origin = str(path) if path else None
        if path is None:
            path, origin = fetch_seed(store, cfg, tmp)
        sha, nbytes = sha256_file(path)
        if sha != cfg["expected_sha256"]:
            raise RuntimeError(
                f"{Path(path).name}: sha256 {sha} is not the pinned file "
                f"({cfg['expected_sha256']}). Check the new file, then update "
                "expected_sha256 and expected_rows in config/fidra_tfa.yaml."
            )
        with run_.tx() as cur:
            archive_file(cur, store, source_id=cfg["source_id"], path=path, kind="seed_pdf",
                         origin_url=origin, sha256=sha, nbytes=nbytes)  # fmt: skip
        parsed = parse_rows(table_lines(path, cfg["table_start"], cfg["table_end"]), cfg["regions"])
        validate(parsed, cfg.get("expected_rows"))
        rows = in_scope(transform(parsed, cfg), scope, run_.conn)
        log.info("%d of %d samples in scope %s", len(rows), len(parsed), scope.name)
        load_snapshot(
            run_,
            rows,
            file_sha=sha,
            table="water_samples",
            sql_exprs=GEOM_EXPRS,
            prune_where=("source_id = %s", [cfg["source_id"]]),
            extra={"file": Path(path).name},
        )
        run_.detail.update({"sha256": sha, "parsed": len(parsed), "in_scope": len(rows)})
    return run_.exit_code


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--file", help="read this SI PDF instead of the R2 seed/ copy")
    ap.add_argument("--deadline-min", type=float, default=None)
    args = ap.parse_args()
    return run(args.file, deadline_min=args.deadline_min)


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
