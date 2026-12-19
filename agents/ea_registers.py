"""A6: EA Public Registers -> pfas_features (CLAUDE.md §6).

For each register in config/registers.yaml (one AgentRun each, job key
"ea_registers:<name>"):
  1. download the register's bulk CSV ZIP ({api}/downloads/{slug}; England, < 10 MB)
     and archive it to R2 (sha256-deduped)
  2. read the CSV, drop excluded rows (domestic sewage, collector licences, ...)
  3. locate each row: the EA's site easting/northing, or for registers without a grid
     reference the postcode, geocoded with postcodes.io (corporate holders only)
  4. keep rows inside the scope polygon; build pfas_features rows (holder names through
     redact_operator(), addresses never stored)
  5. load as a snapshot in key order, batch + checkpoint together; once complete, rows
     of this register no longer in the file are pruned

Resume: the checkpoint holds the file's sha256 and the last key written; a rerun on
the same file skips keys already written, a new file starts again.
Drift: snapshot (rows in scope vs the median of the last 5 complete runs).
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import logging
import os
import re
import tempfile
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pyproj
import shapely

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
    content_hash,
    entrypoint,
    load_config,
    load_snapshot,
    looks_personal,
    object_store,
    redact_operator,
)

log = logging.getLogger("agents.ea_registers")

JOB_PREFIX = "ea_registers"
DRIFT = DriftPolicy("snapshot")
GEOM_EXPRS = {
    "geom": "ST_Transform(ST_SetSRID(ST_GeomFromWKB(%s), 27700), 4326)",
    "geom_27700": "ST_SetSRID(ST_GeomFromWKB(%s), 27700)",
}
POSTCODE_RE = re.compile(r"\b([A-Z]{1,2}[0-9][A-Z0-9]?)\s*([0-9][A-Z]{2})\b")
BULK_MAX = 100  # postcodes.io bulk lookup limit
_TO_27700 = pyproj.Transformer.from_crs(4326, 27700, always_xy=True)


# --------------------------------------------------------------------------- reading


def read_register(zip_path: str | os.PathLike[str]) -> list[dict[str, str]]:
    """Rows of the single CSV inside a register download (values stripped)."""
    with zipfile.ZipFile(zip_path) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".csv")]
        if len(names) != 1:
            raise ValueError(f"expected one CSV in {zip_path}, found {names}")
        with z.open(names[0]) as fh:
            reader = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline=""))
            return [{k.strip(): (v or "").strip() for k, v in r.items() if k} for r in reader]


def check_columns(rows: list[dict[str, str]], reg: dict[str, Any]) -> None:
    """Fail loudly if the register's CSV no longer has the columns the config names."""
    if not rows:
        return
    have = set(rows[0])
    need = {reg["id_field"], *reg.get("holder_fields", []), *reg.get("attrs", {}).values()}
    for k in ("name_field", "easting_field", "northing_field", "postcode_field",
              "postcode_from", "status_field", "revoked_field", "expiry_field",
              "corporate_field"):  # fmt: skip
        if reg.get(k):
            need.add(reg[k])
    need |= set((reg.get("filters") or {}).get("exclude", {}))
    missing = sorted(need - have)
    if missing:
        raise ValueError(f"{reg['slug']}: columns missing from the download: {missing}")


# --------------------------------------------------------------------------- rules


def normalise_postcode(text: str | None) -> str | None:
    if not text:
        return None
    m = POSTCODE_RE.search(text.upper())
    return f"{m.group(1)} {m.group(2)}" if m else None


def postcode_from_address(address: str | None) -> str | None:
    """The last postcode in a free-text address."""
    if not address:
        return None
    found = POSTCODE_RE.findall(address.upper())
    return f"{found[-1][0]} {found[-1][1]}" if found else None


def excluded(row: dict[str, str], reg: dict[str, Any]) -> bool:
    for field, pattern in ((reg.get("filters") or {}).get("exclude") or {}).items():
        if re.search(pattern, row.get(field) or "", re.I):
            return True
    return False


def confidence(row: dict[str, str], reg: dict[str, Any]) -> tuple[float, list[str]]:
    spec = reg.get("confidence") or {}
    fields = spec.get("field") or []
    fields = [fields] if isinstance(fields, str) else fields
    text = " | ".join(row.get(f) or "" for f in fields)
    matched = [r for r in spec.get("rules") or [] if re.search(r["pattern"], text, re.I)]
    if not matched:  # the base applies only when no rule says anything
        return float(spec.get("base", 0.3)), []
    return max(float(r["confidence"]) for r in matched), [r["tag"] for r in matched]


def status(row: dict[str, str], reg: dict[str, Any], today: dt.date) -> str | None:
    if reg.get("status_field"):
        raw = row.get(reg["status_field"]) or ""
        mapped = reg.get("status_map", {}).get(raw)
        if raw and mapped is None:
            log.warning("%s: unmapped status %r; storing NULL", reg["slug"], raw)
        return mapped
    if reg.get("revoked_field"):
        return "revoked" if row.get(reg["revoked_field"]) else "active"
    if reg.get("expiry_field"):
        raw = row.get(reg["expiry_field"])
        try:
            return "expired" if raw and dt.date.fromisoformat(raw[:10]) < today else "active"
        except ValueError:
            return "active"
    return reg.get("status")


def safe_name(name: str | None) -> str | None:
    """A site name, unless it could identify a person (postcode or personal pattern)."""
    name = " ".join((name or "").split()) or None
    if name is None or POSTCODE_RE.search(name.upper()) or looks_personal(name):
        return None
    return name


def record_ids(rows: list[dict[str, str]], reg: dict[str, Any]) -> list[str]:
    """The register key, made unique: a key used by several rows (one permit, several
    outlets) gets a suffix from the row's location, then an ordinal if still equal."""
    key = reg["id_field"]
    counts = Counter(r[key] for r in rows)
    ids: list[str] = []
    seen: Counter[str] = Counter()
    for r in rows:
        k = r[key]
        if counts[k] == 1:
            ids.append(k)
            continue
        loc = "|".join(
            r.get(reg.get(f) or "", "") for f in
            ("easting_field", "northing_field", "postcode_field", "postcode_from", "name_field")
        )  # fmt: skip
        rid = f"{k}#{hashlib.sha256(loc.encode()).hexdigest()[:8]}"
        seen[rid] += 1
        ids.append(rid if seen[rid] == 1 else f"{rid}-{seen[rid]}")
    return ids


def grid_point(row: dict[str, str], reg: dict[str, Any]) -> tuple[float, float] | None:
    try:
        e, n = float(row[reg["easting_field"]]), float(row[reg["northing_field"]])
    except (KeyError, TypeError, ValueError):
        return None
    return (e, n) if 0 < e < 700_000 and 0 < n < 1_300_000 else None


def transform(
    row: dict[str, str],
    rid: str,
    reg: dict[str, Any],
    xy: tuple[float, float],
    today: dt.date,
) -> dict[str, Any]:
    """One pfas_features row. Addresses and postcodes are never copied."""
    operator, redacted_any = None, False
    for f in reg.get("holder_fields", []):
        raw = row.get(f)
        if not raw:
            continue
        kept = redact_operator(raw)
        if kept is None:
            redacted_any = True
        elif operator is None:
            operator = kept
    name = None
    if reg.get("name_field") and not redacted_any:
        name = safe_name(row.get(reg["name_field"]))

    conf, tags = confidence(row, reg)
    attrs: dict[str, Any] = {}
    for out, f in (reg.get("attrs") or {}).items():
        v = row.get(f)
        if not v:
            continue
        attrs[out] = [p.strip() for p in v.split("|") if p.strip()] if out in reg.get(
            "list_attrs", []) else v  # fmt: skip
    if tags:
        attrs["pfas_tags"] = tags
    if redacted_any:
        attrs["holder_redacted"] = True

    point = shapely.Point(*xy)
    wkb = shapely.to_wkb(point, hex=False)
    out = {
        "source_id": reg["source_id"],
        "source_record_id": rid,
        "category": reg["category"],
        "subcategory": reg["subcategory"],
        "name": name,
        "operator": operator,
        "status": status(row, reg, today),
        "evidence_type": reg.get("evidence_type", "co_location"),
        "confidence": conf,
        "location_confidence": "exact"
        if reg["location"] == "grid"
        else reg.get("location_confidence", "approx"),
        "attrs": attrs,
    }
    out["content_hash"] = content_hash({**out, "xy": [round(xy[0], 1), round(xy[1], 1)]})
    out["geom"] = wkb
    out["geom_27700"] = wkb
    return out


# --------------------------------------------------------------------------- geocoding


def geocode(
    http: Http,
    api: str,
    postcodes: Iterable[str],
    *,
    want_terminated: Callable[[str], bool] = lambda pc: True,
) -> dict[str, tuple[float, float]]:
    """postcode -> (easting, northing) via postcodes.io. Live postcodes in bulk (100 a
    call); a postcode not found is looked up as terminated if want_terminated(pc)."""
    pcs = sorted(set(postcodes))
    found: dict[str, tuple[float, float]] = {}
    missing: list[str] = []
    for i in range(0, len(pcs), BULK_MAX):
        chunk = pcs[i : i + BULK_MAX]
        data = http.request("POST", f"{api}/postcodes", json={"postcodes": chunk}).json()
        for item in data.get("result") or []:
            res = item.get("result")
            if res and res.get("eastings") is not None and res.get("northings") is not None:
                found[item["query"]] = (float(res["eastings"]), float(res["northings"]))
            else:
                missing.append(item["query"])
    for pc in missing:
        if not want_terminated(pc):
            continue
        try:
            data = http.get_json(f"{api}/terminated_postcodes/{pc.replace(' ', '')}")
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                continue
            raise
        res = (data or {}).get("result") or {}
        if res.get("longitude") is not None and res.get("latitude") is not None:
            e, n = _TO_27700.transform(float(res["longitude"]), float(res["latitude"]))
            found[pc] = (round(e), round(n))
    return found


def postcode_area(pc: str) -> str:
    """The letters that start a postcode ('HU' for 'HU6 7QH', 'S' for 'S1 2AB')."""
    return re.match(r"[A-Z]+", pc).group(0)


# --------------------------------------------------------------------------- run


def locate(
    rows: list[dict[str, str]],
    ids: list[str],
    reg: dict[str, Any],
    clip,
    geo_http: Http | None,
    geo_api: str,
    counts: Counter[str],
) -> Iterator[tuple[dict[str, str], str, tuple[float, float]]]:
    """(row, id, point) for every loadable row inside the clip polygon."""
    if reg["location"] == "grid":
        for r, rid in zip(rows, ids, strict=True):
            xy = grid_point(r, reg)
            if xy is None:
                counts["no_location"] += 1
            elif not clip.intersects(shapely.Point(*xy)):
                counts["outside_scope"] += 1
            else:
                yield r, rid, xy
        return

    pcs: dict[str, str] = {}
    for r, rid in zip(rows, ids, strict=True):
        pc = normalise_postcode(r.get(reg["postcode_field"])) if reg.get("postcode_field") \
            else postcode_from_address(r.get(reg.get("postcode_from") or ""))  # fmt: skip
        if pc:
            pcs[rid] = pc
        else:
            counts["no_postcode"] += 1
    if geo_http is None:
        raise RuntimeError(f"{reg['slug']} needs the geocoder")
    live = geocode(geo_http, geo_api, pcs.values(), want_terminated=lambda pc: False)
    # retired postcodes are looked up one by one, so only in postcode areas that reach
    # the scope (the area only picks what to look up; the clip still decides)
    near = {postcode_area(pc) for pc, xy in live.items() if clip.intersects(shapely.Point(*xy))}
    retired = geocode(geo_http, geo_api, [p for p in pcs.values() if p not in live],
                      want_terminated=lambda pc: postcode_area(pc) in near)  # fmt: skip
    points = {**live, **retired}
    counts["geocoded_terminated"] += len(retired)
    for r, rid in zip(rows, ids, strict=True):
        pc = pcs.get(rid)
        if pc is None:
            continue
        xy = points.get(pc)
        if xy is None:
            counts["postcode_not_found"] += 1
        elif not clip.intersects(shapely.Point(*xy)):
            counts["outside_scope"] += 1
        else:
            yield r, rid, xy


def build_rows(
    rows: list[dict[str, str]],
    reg: dict[str, Any],
    clip,
    *,
    today: dt.date,
    geo_http: Http | None = None,
    geo_api: str = "",
) -> tuple[list[dict[str, Any]], Counter[str]]:
    counts: Counter[str] = Counter(total=len(rows))
    kept = []
    for r in rows:
        if excluded(r, reg):
            counts["excluded"] += 1
        elif reg.get("corporate_field") and redact_operator(r.get(reg["corporate_field"])) is None:
            counts["not_corporate"] += 1
        else:
            kept.append(r)
    ids = record_ids(kept, reg)
    out = [
        transform(r, rid, reg, xy, today)
        for r, rid, xy in locate(kept, ids, reg, clip, geo_http, geo_api, counts)
    ]
    counts["in_scope"] = len(out)
    counts["holder_redacted"] = sum(1 for o in out if o["attrs"].get("holder_redacted"))
    return sorted(out, key=lambda o: o["source_record_id"]), counts


def run_register(
    name: str,
    *,
    scope: Scope,
    cfg: dict[str, Any],
    http: Http,
    geo_http: Http | None = None,
    store=None,
    conn=None,
    deadline_min: float | None = None,
    clock: Callable[[], float] | None = None,
    today: dt.date | None = None,
    workdir: Path | None = None,
) -> int:
    reg = cfg["registers"][name]
    today = today or dt.date.today()
    kw: dict[str, Any] = {"deadline_min": deadline_min, "drift": DRIFT, "conn": conn}
    if clock is not None:
        kw["clock"] = clock
    url = cfg["api"] + cfg["download_path"].format(slug=reg["slug"])
    filename = f"{reg['slug']}.zip"
    with (
        tempfile.TemporaryDirectory(dir=workdir) as tmp,
        AgentRun(f"{JOB_PREFIX}:{name}", **kw) as run,
    ):
        zip_path, sha, nbytes = http.download(url, Path(tmp) / filename)
        log.info("%s: downloaded %s (%.1f MB)", name, filename, nbytes / 1e6)
        with run.tx() as cur:
            archive_file(cur, store, source_id=reg["source_id"], path=zip_path,
                         filename=filename, kind="register_csv", origin_url=url,
                         sha256=sha, nbytes=nbytes)  # fmt: skip
        rows = read_register(zip_path)
        check_columns(rows, reg)
        clip = shapely.from_wkb(scope.clip_wkb_27700(run.conn))
        shapely.prepare(clip)
        out, counts = build_rows(rows, reg, clip, today=today, geo_http=geo_http,
                                 geo_api=cfg["geocoder"])  # fmt: skip
        log.info("%s: %d of %d rows in scope %s (%s)", name, len(out), len(rows), scope.name,
                 dict(counts))  # fmt: skip
        run.detail.update({"file_sha256": sha, "bytes": nbytes, **counts})
        load_snapshot(
            run,
            out,
            file_sha=sha,
            table="pfas_features",
            batch_size=int(cfg.get("batch_size", 500)),
            sql_exprs=GEOM_EXPRS,
            prune_where=("source_id = %s", [reg["source_id"]]),
            extra={"url": url},
        )
    return run.exit_code


def run(
    registers: list[str] | None = None,
    *,
    scope: Scope | None = None,
    http_factory: Callable[[str], Http] = Http,
    store: Any = "auto",
    conn=None,
    deadline_min: float | None = None,
    clock: Callable[[], float] | None = None,
    today: dt.date | None = None,
    cfg: dict[str, Any] | None = None,
) -> int:
    """Run every register (or `registers`), sharing one deadline, one after another."""
    cfg = cfg or load_config("registers")
    names = registers or list(cfg["registers"])
    unknown = set(names) - set(cfg["registers"])
    if unknown:
        raise SystemExit(f"unknown register(s): {', '.join(sorted(unknown))}")
    scope = scope or Scope.from_env()
    store = object_store() if store == "auto" else store
    if deadline_min is None:
        env = os.environ.get("DEADLINE_MIN")
        deadline_min = float(env) if env else DEFAULT_DEADLINE_MIN
    now = clock or time.monotonic
    t0 = now()
    codes = []
    with http_factory(cfg["geocoder_source_id"]) as geo_http:
        for name in names:
            remaining = deadline_min - (now() - t0) / 60.0
            if remaining <= 0.1:
                log.warning("deadline reached; register %s left for the next run", name)
                break
            reg = cfg["registers"][name]
            try:
                with http_factory(reg["source_id"]) as http:
                    codes.append(run_register(
                        name, scope=scope, cfg=cfg, http=http,
                        geo_http=geo_http if reg["location"] == "postcode" else None,
                        store=store, conn=conn, deadline_min=remaining, clock=clock,
                        today=today,
                    ))  # fmt: skip
            except Exception:
                log.exception("register %s failed", name)
                codes.append(EXIT_ERROR)
    if EXIT_ERROR in codes:
        return EXIT_ERROR
    return EXIT_DRIFT if EXIT_DRIFT in codes else EXIT_OK


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--register", action="append", help="only this register (repeatable)")
    ap.add_argument("--deadline-min", type=float, default=None)
    args = ap.parse_args()
    return run(args.register, deadline_min=args.deadline_min)


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
