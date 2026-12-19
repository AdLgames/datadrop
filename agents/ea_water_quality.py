"""A5: PFAS results from the EA Water Quality Archive into water_samples (CLAUDE.md §6).

API (checked live 2026-12-19, v1.3.1, no key; see config/water_quality.yaml):
  GET  /codelist/determinand   -> every determinand; PFAS codes are picked by the
                                  label rules in config/determinands.yaml
  POST /data/observation       -> observations inside a GeoJSON polygon (the body),
                                  for a comma list of determinands and a date range of
                                  at most one year; JSON lines, <= 2,500 per page,
                                  total in the x-total-items header

Determinands are re-resolved from the live codelist when the cached set (sync_state
"ea_water_quality:determinands") is older than 30 days or the rules changed. A new
set restarts the backfill so the new codes get their history (unchanged rows are
skipped, so this costs API calls, not writes).

Observations are read in windows of <= 365 days from `backfill_from` to today, each
window in determinand chunks (the query string has a length limit), each chunk in
pages. Every page is written with its checkpoint (window, chunk, skip) in one
transaction, so a run that hits its deadline resumes on the next page. When all
windows are done, the next run starts `lookback_days` before today: late lab results
and corrections are picked up by the content-hash upsert. Drift: incremental (source
x-total-items vs rows in the DB for the same date range); zero new rows is fine.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import re
from collections.abc import Iterator
from typing import Any
from zoneinfo import ZoneInfo

import shapely

from agents._common import (
    AgentRun,
    Checkpoint,
    DriftPolicy,
    Http,
    Scope,
    content_hash,
    entrypoint,
    load_config,
    looks_personal,
    upsert_rows,
)

log = logging.getLogger("agents.ea_water_quality")

SOURCE_ID = "ea_water_quality"
JOB_KEY = "ea_water_quality"
DET_JOB_KEY = "ea_water_quality:determinands"
DRIFT = DriftPolicy("incremental")
GEOM_EXPRS = {"geom": "ST_Transform(ST_SetSRID(ST_GeomFromWKB(%s), 27700), 4326)"}
DET_MAX_AGE = dt.timedelta(days=30)
CRS_27700 = "http://www.opengis.net/def/crs/EPSG/0/27700"


# --------------------------------------------------------------------------- determinands


SNAPSHOT_MARK = "# --- snapshot from the live codelist, written by --resolve-determinands"


def _rules_hash(rules: dict[str, Any]) -> str:
    keys = ("label_patterns", "acronym_patterns", "include_codes", "exclude_codes")
    return content_hash({k: rules.get(k) for k in keys})[:16]


def is_pfas(notation: str, label: str | None, alt: str | None, rules: dict[str, Any]) -> bool:
    """PFAS determinand by the rules in config/determinands.yaml."""
    if notation in {str(c) for c in rules.get("exclude_codes", {})}:
        return False
    if notation in {str(c) for c in rules.get("include_codes", {})}:
        return True
    text = f"{label or ''} | {alt or ''}"
    if any(p.casefold() in text.casefold() for p in rules.get("label_patterns", [])):
        return True
    # acronyms are case-sensitive and must not sit inside a longer word
    return any(
        re.search(rf"(?<![A-Za-z]){re.escape(a)}(?![a-z])", text)
        for a in rules.get("acronym_patterns", [])
    )


def fetch_codelist(http: Http, api: str) -> list[dict[str, Any]]:
    """Every determinand in the codelist (JSON-LD, 250 per page)."""
    members: list[dict[str, Any]] = []
    skip = 0
    while True:
        page = http.get_json(
            f"{api}/codelist/determinand",
            params={"limit": 250, "skip": skip},
            headers={"Accept": "application/ld+json"},
        )
        members.extend(page.get("member", []))
        if not (page.get("view") or {}).get("next"):
            return members
        skip += 250


def resolve_determinands(http: Http, api: str, rules: dict[str, Any]) -> list[dict[str, str]]:
    found = [
        {
            "code": str(m["notation"]),
            "label": " ".join(str(m.get("prefLabel") or "").split()),
            "alt": " ".join(str(m.get("altLabel") or "").split()),
        }  # fmt: skip
        for m in fetch_codelist(http, api)
        if is_pfas(str(m["notation"]), m.get("prefLabel"), m.get("altLabel"), rules)
    ]
    missing = {str(c) for c in rules.get("include_codes", {})} - {d["code"] for d in found}
    if missing:
        log.warning("include_codes not in the live codelist: %s", sorted(missing))
    return sorted(found, key=lambda d: (len(d["code"]), d["code"]))


def determinands(run: AgentRun, http: Http, cfg: dict, rules: dict, now: dt.datetime) -> list:
    """Cached PFAS determinands, re-resolved when stale. Falls back to the cache, then to
    the snapshot in config/determinands.yaml, if the codelist cannot be read."""
    cp = Checkpoint(run.conn, DET_JOB_KEY)
    state = cp.get()
    cached = (state["extra"] or {}).get("determinands")
    rhash = _rules_hash(rules)
    fresh = (
        cached
        and state["last_date"] is not None
        and now - state["last_date"] < DET_MAX_AGE
        and state["last_hash"] == rhash
    )
    if fresh:
        return cached
    snap_on = rules.get("resolved_on")
    if (
        not cached
        and rules.get("resolved")
        and snap_on
        and rules.get("resolved_rules") == rhash
        and now.date() - dt.date.fromisoformat(str(snap_on)) < DET_MAX_AGE
    ):
        # first run: the reviewed snapshot in git is recent and made by these rules, so
        # skip the ~33-page codelist walk (heavily rate-limited) until it goes stale
        dets = rules["resolved"]
        snap_at = dt.datetime.combine(dt.date.fromisoformat(str(snap_on)), dt.time(), dt.UTC)
        with run.tx() as cur:
            cp.set(cur, None, last_date=snap_at, last_hash=rhash, extra={"determinands": dets})
        run.detail["determinands_from"] = f"snapshot {snap_on}"
        return dets
    try:
        dets = resolve_determinands(http, cfg["api"], rules)
    except Exception as e:  # noqa: BLE001 - keep going on the last known set
        log.warning("determinand codelist unavailable (%s); using the cached set", e)
        run.detail["determinands_stale"] = str(e)[:300]
        return cached or rules.get("resolved") or []
    old = {d["code"] for d in cached or rules.get("resolved") or []}
    added = sorted({d["code"] for d in dets} - old)
    removed = sorted(old - {d["code"] for d in dets})
    if added or removed:
        log.info("determinands changed: +%s -%s", added, removed)
        run.detail["determinands_added"], run.detail["determinands_removed"] = added, removed
    with run.tx() as cur:
        cp.set(cur, None, last_date=now, last_hash=rhash, extra={"determinands": dets})
    return dets


def code_chunks(codes: list[str], max_chars: int) -> list[list[str]]:
    """Split codes so each comma-joined chunk stays within max_chars."""
    chunks: list[list[str]] = []
    cur: list[str] = []
    for c in codes:
        if cur and len(",".join([*cur, c])) > max_chars:
            chunks.append(cur)
            cur = []
        cur.append(c)
    if cur:
        chunks.append(cur)
    return chunks


# --------------------------------------------------------------------------- windows


def windows(start: dt.date, end: dt.date, days: int = 365) -> Iterator[tuple[dt.date, dt.date]]:
    """Date windows [from, to] of at most `days` days covering start..end."""
    d = start
    while d <= end:
        to = min(d + dt.timedelta(days=days - 1), end)
        yield d, to
        d = to + dt.timedelta(days=1)


# --------------------------------------------------------------------------- transform

RESULT = re.compile(r"^\s*(?P<q>[<>]=?|~)?\s*(?P<v>[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?)\s*$")


def parse_result(raw: Any) -> tuple[float | None, str | None]:
    """'<0.0005' -> (0.0005, '<'); '0.012' -> (0.012, None); 'NOT FOUND' -> (None, None)."""
    if raw is None:
        return None, None
    if isinstance(raw, int | float):
        return float(raw), None
    m = RESULT.match(str(raw))
    if not m:
        return None, None
    return float(m["v"]), m["q"]


def medium_of(material: str | None, cfg: dict) -> str:
    for pattern, medium in cfg.get("medium_rules", []):
        if material and re.search(pattern, material, re.I):
            return medium
    return cfg.get("default_medium", "other")


def record_id(obs: dict[str, Any]) -> str:
    """'.../sampling-point/NE-400B0037/sample/1776880/observation/2959' ->
    'NE-400B0037/1776880/2959' (the API's own observation key)."""
    m = re.search(r"/sampling-point/([^/]+)/sample/([^/]+)/observation/([^/?#]+)", obs["id"])
    if not m:
        raise ValueError(f"unexpected observation id {obs['id']!r}")
    return "/".join(m.groups())


POSTCODE_RE = re.compile(r"\b[A-Z]{1,2}[0-9][A-Z0-9]? ?[0-9][A-Z]{2}\b", re.I)


def site_name(point: dict[str, Any], cfg: dict) -> str | None:
    """The EA's site name, only for public surface-water and water-company points.

    Groundwater points are mostly private boreholes and springs named after the farm or
    house (often with its postal address), so their names are dropped; site_code and
    the coordinates stay. Any name with a postcode or a personal pattern is dropped too.
    """
    name = " ".join(str(point.get("prefLabel") or "").split()) or None
    ptype = str(point.get("samplingPointType") or "")
    if not name or not any(
        re.search(p, ptype, re.I) for p in cfg.get("named_point_type_patterns", [])
    ):
        return None
    if POSTCODE_RE.search(name) or looks_personal(name):
        return None
    return name


def transform(obs: dict[str, Any], cfg: dict, tz: ZoneInfo) -> dict[str, Any]:
    point = obs.get("samplingPoint") or {}
    det = obs.get("determinand") or {}
    value, qualifier = parse_result(obs.get("result"))
    unit = obs.get("unit")
    factor = (cfg.get("ng_per_l") or {}).get(unit)
    local = dt.datetime.fromisoformat(obs["phenomenonTime"])
    sampled = (local if local.tzinfo else local.replace(tzinfo=tz)).astimezone(dt.UTC)
    below = qualifier is not None and qualifier.startswith("<")
    e, n = point.get("easting"), point.get("northing")
    row = {
        "source_id": SOURCE_ID,
        "source_record_id": record_id(obs),
        "site_code": point.get("notation"),
        "site_name": site_name(point, cfg),
        "medium": medium_of(obs.get("sampleMaterialType"), cfg),
        "sampled_at": sampled,
        "determinand": " ".join(str(det.get("prefLabel") or "").split()),
        "determinand_code": str(det.get("notation")),
        "result_value": value,
        "unit": unit,
        "value_ng_l": value * factor if value is not None and factor else None,
        "is_below_lod": below,
        # kept small: ~70k rows in the pilot. Site-level fields (area, status) are
        # one API call away by site_code; the coordinates are in geom.
        "attrs": {
            k: v
            for k, v in {
                "qualifier": qualifier,
                # the original string, only when it is not just qualifier + number
                "result_reported": None if value is not None else obs.get("result"),
                "sample_material": obs.get("sampleMaterialType"),
                "sampling_purpose": obs.get("samplingPurpose"),
                "point_type": point.get("samplingPointType"),
            }.items()
            if v is not None
        },
    }
    row["content_hash"] = content_hash({**row, "_xy": [e, n]})
    row["geom"] = shapely.Point(e, n).wkb if e is not None and n is not None else None
    return row


# --------------------------------------------------------------------------- fetch


def query_polygon(scope: Scope, conn, simplify_m: float) -> dict[str, Any]:
    """The scope polygon as GeoJSON (lon/lat), simplified to keep the POST body small."""
    row = conn.execute(
        "SELECT ST_AsGeoJSON(ST_Transform(ST_SimplifyPreserveTopology(geom_27700, %s), 4326), 6)"
        " FROM scope_areas WHERE scope = %s",
        (simplify_m, scope.name),
    ).fetchone()
    if row is None:
        raise RuntimeError(f"scope {scope.name!r} is not loaded; run agents.la_boundaries")
    return json.loads(row[0])


def fetch_page(
    http: Http, api: str, polygon: dict, codes: list[str], frm: dt.date, to: dt.date,
    skip: int, limit: int,
) -> tuple[list[dict[str, Any]], int | None]:  # fmt: skip
    resp = http.request(
        "POST",
        f"{api}/data/observation",
        params={
            "determinand": ",".join(codes),
            "dateFrom": frm.isoformat(),
            "dateTo": to.isoformat(),
            "skip": skip,
            "limit": limit,
        },
        headers={"Accept": "application/x-jsonlines", "Accept-Crs": CRS_27700},
        json=polygon,
    )
    crs = resp.headers.get("content-crs")
    if crs and not crs.endswith("/27700"):
        raise RuntimeError(f"unexpected response CRS {crs}")
    total = resp.headers.get("x-total-items")
    records = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    return records, int(total) if total is not None else None


# --------------------------------------------------------------------------- run


def _parse_cursor(cursor: str | None) -> tuple[dt.date, int, int] | None:
    if not cursor:
        return None
    frm, chunk, skip = cursor.split("|")
    return dt.date.fromisoformat(frm), int(chunk), int(skip)


def run(
    *,
    scope: Scope | None = None,
    http: Http | None = None,
    conn=None,
    deadline_min: float | None = None,
    clock=None,
    today: dt.date | None = None,
    cfg: dict | None = None,
    rules: dict | None = None,
) -> int:
    cfg = cfg or load_config("water_quality")
    rules = rules or load_config("determinands")
    scope = scope or Scope.from_env()
    tz = ZoneInfo(cfg.get("local_tz", "Europe/London"))
    now = dt.datetime.now(dt.UTC)
    today = today or now.date()
    backfill_from = dt.date.fromisoformat(str(cfg["backfill_from"]))
    kw: dict[str, Any] = {"drift": DRIFT, "conn": conn}
    if deadline_min is not None:
        kw["deadline_min"] = deadline_min
    if clock is not None:
        kw["clock"] = clock
    own_http = http is None
    http = http or Http(SOURCE_ID)
    try:
        with AgentRun(JOB_KEY, **kw) as run_:
            dets = determinands(run_, http, cfg, rules, now)
            if not dets:
                raise RuntimeError("no PFAS determinands resolved")
            codes = [d["code"] for d in dets]
            chunks = code_chunks(codes, int(cfg.get("max_codes_chars", 450)))
            codes_hash = hashlib.sha256(",".join(codes).encode()).hexdigest()[:16]

            state = run_.checkpoint.get()
            extra = state["extra"] or {}
            resume = _parse_cursor(state["cursor_val"])
            if extra.get("codes_hash") != codes_hash:
                if extra:
                    log.info("determinand set changed: backfilling from %s", backfill_from)
                start, chunk0, skip0 = backfill_from, 0, 0
            elif resume:
                start, chunk0, skip0 = resume
            else:
                start = dt.date.fromisoformat(extra.get("next_from") or str(backfill_from))
                chunk0, skip0 = 0, 0
            run_from = dt.date.fromisoformat(extra.get("run_from") or str(start))
            if not resume or extra.get("codes_hash") != codes_hash:
                run_from = start
            run_.detail.update({"from": start.isoformat(), "to": today.isoformat(),
                                "determinands": len(codes), "chunks": len(chunks)})  # fmt: skip

            polygon = query_polygon(scope, run_.conn, float(cfg.get("query_simplify_m", 250)))
            clip = shapely.from_wkb(scope.clip_wkb_27700(run_.conn))
            shapely.prepare(clip)
            limit = int(cfg.get("page_limit", 2500))
            # per window|chunk: the API's x-total-items, and how many of those records were
            # dropped here (outside the exact scope or no coordinates), so that
            # source_total - dropped is comparable with the DB count
            totals: dict[str, int] = dict(extra.get("totals") or {})
            dropped: dict[str, int] = dict(extra.get("dropped") or {})
            outside = no_coords = 0

            def save(cur, frm: dt.date, ci: int, skip: int) -> None:
                run_.checkpoint.set(
                    cur,
                    f"{frm.isoformat()}|{ci}|{skip}",
                    extra={
                        "codes_hash": codes_hash,
                        "run_from": run_from.isoformat(),
                        "totals": totals,
                        "dropped": dropped,
                        "next_from": extra.get("next_from"),
                    },  # fmt: skip
                )

            for frm, to in windows(start, today):
                for ci in range(chunk0 if frm == start else 0, len(chunks)):
                    skip = skip0 if (frm == start and ci == chunk0) else 0
                    while True:
                        if run_.out_of_time():
                            run_.detail.update({"stopped_at": f"{frm}|{ci}|{skip}",
                                                "outside_scope": outside})  # fmt: skip
                            return run_.exit_code
                        records, total = fetch_page(
                            http, cfg["api"], polygon, chunks[ci], frm, to, skip, limit
                        )
                        key = f"{frm}|{ci}"
                        if total is not None:
                            totals[key] = total
                        rows = []
                        for obs in records:
                            row = transform(obs, cfg, tz)
                            if row["geom"] is None:
                                no_coords += 1
                                continue
                            if not shapely.intersects(clip, shapely.from_wkb(row["geom"])):
                                outside += 1
                                continue
                            rows.append(row)
                        if len(rows) < len(records):
                            dropped[key] = dropped.get(key, 0) + len(records) - len(rows)
                        skip += len(records)
                        done = len(records) < limit or (total is not None and skip >= total)
                        with run_.tx() as cur:
                            written, _ = upsert_rows(cur, "water_samples", rows,
                                                     sql_exprs=GEOM_EXPRS)  # fmt: skip
                            run_.seen(len(records))
                            run_.written(written)
                            if done:
                                nxt = (frm, ci + 1, 0) if ci + 1 < len(chunks) else (
                                    to + dt.timedelta(days=1), 0, 0)  # fmt: skip
                                save(cur, *nxt)
                            else:
                                save(cur, frm, ci, skip)
                        if done:
                            log.info("%s chunk %d done: %s records; %d fetched this run",
                                     frm, ci, totals.get(key, skip), run_.rows_seen)  # fmt: skip
                            break

            # all windows done: next run re-reads the lookback period
            next_from = max(backfill_from, today - dt.timedelta(days=int(cfg["lookback_days"])))

            def since(d: dict[str, int]) -> int:
                return sum(v for k, v in d.items() if k.split("|")[0] >= str(run_from))

            source_total = since(totals) - since(dropped)
            db_total = run_.conn.execute(
                "SELECT count(*) FROM water_samples WHERE source_id = %s AND sampled_at >= %s",
                (SOURCE_ID, dt.datetime.combine(run_from, dt.time(), tz)),
            ).fetchone()[0]
            run_.report_totals(source_total=source_total, db_total=db_total)
            with run_.tx() as cur:
                run_.checkpoint.set(
                    cur,
                    None,
                    last_date=now,
                    extra={"codes_hash": codes_hash, "next_from": next_from.isoformat()},
                )
            run_.detail.update({"outside_scope": outside, "no_coordinates": no_coords,
                                "next_from": next_from.isoformat()})  # fmt: skip
            run_.complete()
        return run_.exit_code
    finally:
        if own_http:
            http.close()


def write_determinands_snapshot(path=None) -> int:
    """Resolve PFAS determinands from the live codelist and store the list in
    config/determinands.yaml (`resolved`), for review in git. Not run on the schedule."""
    from pathlib import Path

    import yaml

    from agents._common import ROOT

    path = Path(path or ROOT / "config" / "determinands.yaml")
    rules = load_config("determinands")
    with Http(SOURCE_ID) as http:
        dets = resolve_determinands(http, load_config("water_quality")["api"], rules)
    text = path.read_text(encoding="utf-8")
    head = text.split(SNAPSHOT_MARK, 1)[0].rstrip() + "\n"
    meta = {"resolved_on": dt.date.today().isoformat(), "resolved_rules": _rules_hash(rules)}
    body = yaml.safe_dump(
        {**meta, "resolved": dets}, sort_keys=False, allow_unicode=True, width=100
    )
    path.write_text(f"{head}\n{SNAPSHOT_MARK} ({len(dets)} determinands)\n{body}", encoding="utf-8")
    log.info("wrote %d determinands to %s", len(dets), path)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--deadline-min", type=float, default=None)
    ap.add_argument(
        "--resolve-determinands",
        action="store_true",
        help="refresh the `resolved` list in config/determinands.yaml and exit",
    )
    args = ap.parse_args()
    if args.resolve_determinands:
        return write_determinands_snapshot()
    return run(deadline_min=args.deadline_min)


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
