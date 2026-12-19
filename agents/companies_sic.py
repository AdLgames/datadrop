"""A8: Companies House SIC filter -> companies (CLAUDE.md §6 A8).

Two jobs, one after the other, sharing one deadline:

companies_sic:bulk
  1. read the download page for the current snapshot's part files (the snapshot is
     split into ~7 ZIPs of ~70 MB; a part is the resume unit)
  2. load Code-Point Open (OS, 14 MB) into memory: postcode -> (easting, northing, LAD),
     only for postcodes inside the scope polygon
  3. for each part: download to /tmp, stream the CSV row by row (rows split by a stray
     newline are rejoined), keep companies with a configured SIC code (any of the four)
     whose registered office postcode is in scope; upsert them with last_seen = the
     snapshot date; companies already stored that no longer match (SIC changed, office
     moved away) are deleted. The part's SIC-matched rows (all of GB, without address
     lines) are archived to R2 as gzip CSV; the 470 MB ZIP is never archived.
     Each part commits with its checkpoint.
  4. after the last part: stored companies not seen in this snapshot become
     status = 'missing_from_bulk' (the file holds live companies only)

companies_sic:confirm
  Asks the Companies House REST API (CH_API_KEY) about missing_from_bulk companies,
  under 600 requests per 5 minutes and at most `max_per_run` a run: a closed status
  (dissolved, converted-closed, removed, closed) or 404 sets 'dissolved' (with the
  date of cessation); a live status sets 'active' again. last_seen is kept.
  Without a key the job logs that and does nothing.

Location: the registered office postcode's Code-Point Open point,
location_confidence = 'registered_office' (often not the operating site).
Drift: bulk = snapshot (companies in scope); confirm = none.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import io
import logging
import os
import re
import tempfile
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
import numpy as np
import shapely
from psycopg.types.json import Jsonb

from agents._common import (
    DEFAULT_DEADLINE_MIN,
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
    md5_file,
    object_store,
    os_download,
)

log = logging.getLogger("agents.companies_sic")

JOB_BULK = "companies_sic:bulk"
JOB_CONFIRM = "companies_sic:confirm"
DRIFT_BULK = DriftPolicy("snapshot")
SIC_RE = re.compile(r"^\s*(\d{5})\b")
POSTCODE_RE = re.compile(r"^([A-Z]{1,2}[0-9][A-Z0-9]?)([0-9][A-Z]{2})$")
ARCHIVE_COLS = [
    "CompanyName",
    "CompanyNumber",
    "RegAddress.PostCode",
    "CompanyCategory",
    "CompanyStatus",
    "IncorporationDate",
    "SICCode.SicText_1",
    "SICCode.SicText_2",
    "SICCode.SicText_3",
    "SICCode.SicText_4",
    "URI",
]


# --------------------------------------------------------------------------- parsing


def find_parts(page_html: str, pattern: str) -> tuple[str, list[str]]:
    """(snapshot date, part file names in part order) from the download page."""
    rx = re.compile(pattern)
    found: dict[str, list[tuple[int, int, str]]] = {}
    for href in re.findall(r'href="([^"]+)"', page_html):
        m = rx.match(href.rsplit("/", 1)[-1])
        if m:
            found.setdefault(m.group(1), []).append((int(m.group(2)), int(m.group(3)), href))
    if not found:
        raise RuntimeError("no BasicCompanyData part files on the download page")
    snapshot = max(found)
    parts = sorted(found[snapshot])
    total = parts[0][1]
    if [p[0] for p in parts] != list(range(1, total + 1)) or any(p[1] != total for p in parts):
        raise RuntimeError(f"incomplete part list for {snapshot}: {[p[2] for p in parts]}")
    return snapshot, [p[2] for p in parts]


def compact_postcode(text: str | None) -> str | None:
    """'yo1 7hh ' -> 'YO17HH' (valid outward + inward code), else None."""
    if not text:
        return None
    pc = re.sub(r"\s+", "", text.upper())
    return pc if POSTCODE_RE.match(pc) else None


def display_postcode(compact: str) -> str:
    return f"{compact[:-3]} {compact[-3:]}"


def sic_rules(cfg: dict[str, Any]) -> tuple[dict[str, float], dict[str, float]]:
    return (
        {str(k): float(v) for k, v in (cfg.get("prefixes") or {}).items()},
        {str(k): float(v) for k, v in (cfg.get("codes") or {}).items()},
    )


def sic_codes_of(row: dict[str, str]) -> list[str]:
    out = []
    for i in range(1, 5):
        m = SIC_RE.match(row.get(f"SICCode.SicText_{i}") or "")
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def sic_weight(codes: list[str], rules: tuple[dict[str, float], dict[str, float]]):
    """(highest weight among matched codes, matched codes), or (None, [])."""
    prefixes, exact = rules
    matched: list[tuple[str, float]] = []
    for c in codes:
        if c in exact:
            matched.append((c, exact[c]))
            continue
        w = [v for p, v in prefixes.items() if c.startswith(p)]
        if w:
            matched.append((c, max(w)))
    if not matched:
        return None, []
    return max(w for _, w in matched), [c for c, _ in matched]


def parse_date(text: str | None) -> dt.date | None:
    if not text:
        return None
    try:
        return dt.datetime.strptime(text.strip(), "%d/%m/%Y").date()
    except ValueError:
        return None


def iter_rows(zip_path: str | os.PathLike[str], stats: Counter) -> Iterator[dict[str, str]]:
    """Stream the part's CSV as dicts (header names stripped). A row broken in two by a
    newline inside a field (seen in previous-name fields) is joined back together."""
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
        if len(names) != 1:
            raise RuntimeError(f"expected one CSV in {Path(zip_path).name}, found {names}")
        with zf.open(names[0]) as raw:
            reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8", newline=""))
            header = [h.strip() for h in next(reader)]
            width = len(header)
            pending: list[str] | None = None
            for row in reader:
                if not row:
                    continue
                if pending is not None:
                    if len(pending) + len(row) - 1 == width:
                        row = pending[:-1] + [pending[-1] + " " + row[0]] + row[1:]
                        stats["rows_rejoined"] += 1
                    else:
                        stats["rows_malformed"] += 1
                    pending = None
                if len(row) < width:
                    pending = row
                    continue
                if len(row) != width:
                    stats["rows_malformed"] += 1
                    continue
                yield {h: v.strip() for h, v in zip(header, row, strict=True)}
            if pending is not None:
                stats["rows_malformed"] += 1


def check_columns(header: list[str], expected: list[str]) -> None:
    missing = [c for c in expected if c not in header]
    if missing:
        raise ValueError(f"Companies House file is missing columns: {missing}")


def load_postcodes(zip_path: str | os.PathLike[str], clip: Any) -> dict[str, tuple[int, int, str]]:
    """Code-Point Open: compact postcode -> (easting, northing, LAD code), for postcodes
    whose point lies inside `clip` (EPSG:27700)."""
    minx, miny, maxx, maxy = clip.bounds
    shapely.prepare(clip)
    out: dict[str, tuple[int, int, str]] = {}
    with zipfile.ZipFile(zip_path) as zf:
        for name in sorted(zf.namelist()):
            if not (name.lower().startswith("data/csv/") and name.lower().endswith(".csv")):
                continue
            pcs, xs, ys, lads = [], [], [], []
            with zf.open(name) as raw:
                for row in csv.reader(io.TextIOWrapper(raw, encoding="utf-8", newline="")):
                    if len(row) < 9 or not row[2].isdigit() or not row[3].isdigit():
                        continue
                    x, y = int(row[2]), int(row[3])
                    if x == 0 or not (minx <= x <= maxx and miny <= y <= maxy):
                        continue
                    pc = compact_postcode(row[0])
                    if pc:
                        pcs.append(pc)
                        xs.append(x)
                        ys.append(y)
                        lads.append(row[8])
            if not pcs:
                continue
            inside = shapely.contains_xy(clip, np.array(xs, float), np.array(ys, float))
            for pc, x, y, lad, ok in zip(pcs, xs, ys, lads, inside, strict=True):
                if ok:
                    out[pc] = (x, y, lad)
    return out


def transform(
    row: dict[str, str],
    rules: tuple[dict[str, float], dict[str, float]],
    postcodes: dict[str, tuple[int, int, str]],
    stats: Counter,
) -> dict[str, Any] | None:
    """A companies row, or None (not a configured SIC code, or office out of scope)."""
    codes = sic_codes_of(row)
    weight, matched = sic_weight(codes, rules)
    if weight is None:
        return None
    stats["sic_match"] += 1
    pc = compact_postcode(row.get("RegAddress.PostCode"))
    if pc is None:
        stats["no_postcode"] += 1
        return None
    hit = postcodes.get(pc)
    if hit is None:
        stats["outside_scope_or_unknown_postcode"] += 1
        return None
    x, y, lad = hit
    record = {
        "company_no": row["CompanyNumber"],
        "name": row["CompanyName"],
        "sic_codes": codes,
        "sic_weight": weight,
        "postcode": display_postcode(pc),
        "lad_code": lad,
        "status": "active",
        "incorporated_on": parse_date(row.get("IncorporationDate")),
        "location_confidence": "registered_office",
        "x": x,
        "y": y,
        "attrs": {
            "ch_status": row.get("CompanyStatus") or None,
            "ch_category": row.get("CompanyCategory") or None,
            "sic_matched": matched,
        },
    }
    record["content_hash"] = content_hash(record)
    stats["in_scope"] += 1
    return record


# --------------------------------------------------------------------------- database

_UPSERT = """
INSERT INTO companies (company_no, name, sic_codes, sic_weight, postcode, lad_code, status,
  incorporated_on, first_seen, last_seen, location_confidence, geom, geom_27700, attrs,
  content_hash, dissolved_on, status_checked_at)
VALUES (%(company_no)s, %(name)s, %(sic_codes)s, %(sic_weight)s, %(postcode)s, %(lad_code)s,
  %(status)s, %(incorporated_on)s, %(seen)s, %(seen)s, %(location_confidence)s,
  ST_Transform(ST_SetSRID(ST_MakePoint(%(x)s, %(y)s), 27700), 4326),
  ST_SetSRID(ST_MakePoint(%(x)s, %(y)s), 27700), %(attrs)s, %(content_hash)s, NULL, NULL)
ON CONFLICT (company_no) DO UPDATE SET
  name = EXCLUDED.name, sic_codes = EXCLUDED.sic_codes, sic_weight = EXCLUDED.sic_weight,
  postcode = EXCLUDED.postcode, lad_code = EXCLUDED.lad_code, status = EXCLUDED.status,
  incorporated_on = EXCLUDED.incorporated_on, last_seen = EXCLUDED.last_seen,
  location_confidence = EXCLUDED.location_confidence, geom = EXCLUDED.geom,
  geom_27700 = EXCLUDED.geom_27700, attrs = EXCLUDED.attrs,
  content_hash = EXCLUDED.content_hash, dissolved_on = NULL, status_checked_at = NULL
"""


def upsert_companies(cur, rows: list[dict[str, Any]], seen: dt.date) -> int:
    """Write new or changed companies; every row gets last_seen = `seen` (first_seen is
    set on insert only). Returns the number written."""
    if not rows:
        return 0
    nos = [r["company_no"] for r in rows]
    existing = dict(
        cur.execute(
            "SELECT company_no, content_hash FROM companies WHERE company_no = ANY(%s)", (nos,)
        ).fetchall()
    )
    changed = [r for r in rows if existing.get(r["company_no"]) != r["content_hash"]]
    if changed:
        cur.executemany(_UPSERT, [{**r, "attrs": Jsonb(r["attrs"]), "seen": seen} for r in changed])
    cur.execute(
        "UPDATE companies SET last_seen = %s WHERE company_no = ANY(%s) "
        "AND last_seen IS DISTINCT FROM %s",
        (seen, nos, seen),
    )
    return len(changed)


def _archive_matches(
    cur, store, source_id: str, matches: list[dict[str, str]], name: str, url: str
) -> None:
    if store is None:
        return
    with tempfile.TemporaryDirectory(prefix="ch_") as tmp:
        path = Path(tmp) / name
        # mtime=0 so an unchanged part gives the same bytes (and sha256) again
        with (
            gzip.GzipFile(path, "wb", mtime=0) as gz,
            io.TextIOWrapper(gz, encoding="utf-8", newline="") as fh,
        ):
            w = csv.writer(fh)
            w.writerow(ARCHIVE_COLS)
            for r in matches:
                w.writerow([r.get(c, "") for c in ARCHIVE_COLS])
        archive_file(cur, store, source_id=source_id, path=path, kind="ch_sic_rows",
                     origin_url=url)  # fmt: skip


# --------------------------------------------------------------------------- jobs


def _postcode_index(cfg, scope, conn, store, tmp: Path) -> dict[str, tuple[int, int, str]]:
    pc_cfg = cfg["postcodes"]
    with Http(pc_cfg["source_id"]) as http:
        url, fname, md5 = os_download(
            http, pc_cfg["os_downloads_api"], pc_cfg["os_product"], pc_cfg["os_format"]
        )
        path, _, _ = http.download(url, tmp / fname)
    if md5 and md5_file(path) != md5:
        raise RuntimeError(f"{fname}: md5 mismatch")
    with conn.cursor() as cur:
        archive_file(cur, store, source_id=pc_cfg["source_id"], path=path, kind="postcode_zip",
                     origin_url=url)  # fmt: skip
    clip = shapely.from_wkb(scope.clip_wkb_27700(conn))
    index = load_postcodes(path, clip)
    path.unlink(missing_ok=True)
    log.info("Code-Point Open: %d postcodes in scope %s", len(index), scope.name)
    return index


def run_bulk(
    *,
    scope: Scope,
    cfg: dict[str, Any],
    http: Http,
    store: Any,
    conn=None,
    deadline_min: float | None = None,
    clock: Callable[[], float] | None = None,
    postcode_index: Callable[..., dict[str, tuple[int, int, str]]] = _postcode_index,
) -> int:
    rules = sic_rules(load_config(cfg["sic_config"]))
    source_id = cfg["source_id"]
    kw: dict[str, Any] = {"deadline_min": deadline_min, "drift": DRIFT_BULK, "conn": conn}
    if clock is not None:
        kw["clock"] = clock
    with AgentRun(JOB_BULK, **kw) as run_, tempfile.TemporaryDirectory(prefix="ch_") as td:
        tmp = Path(td)
        page = http.get(cfg["download_page"]).text
        snapshot, parts = find_parts(page, cfg["part_pattern"])
        state = run_.checkpoint.get()
        prev = state["extra"] or {}
        run_.detail.update({"snapshot": snapshot, "parts": len(parts)})
        if prev.get("snapshot") == snapshot and prev.get("complete"):
            log.info("snapshot %s already loaded", snapshot)
            run_.rows_seen = int(prev.get("seen", 0))
            run_.detail["skipped"] = "snapshot already loaded"
            run_.complete()
            return run_.exit_code
        done = int(prev.get("done_parts", 0)) if prev.get("snapshot") == snapshot else 0
        if done:
            run_.rows_seen = int(prev.get("seen", 0))
            log.info("resuming snapshot %s after part %d of %d", snapshot, done, len(parts))
        seen_date = dt.date.fromisoformat(snapshot)
        postcodes = postcode_index(cfg, scope, run_.conn, store, tmp)
        known = {r[0] for r in run_.conn.execute("SELECT company_no FROM companies")}
        stats: Counter = Counter()
        for i, fname in enumerate(parts[done:], start=done + 1):
            if run_.out_of_time(margin_s=90):
                log.warning("deadline: stopping before part %d of %d", i, len(parts))
                break
            url = urljoin(cfg["download_page"], fname)
            path, _, nbytes = http.download(url, tmp / fname)
            rows, matches, gone = [], [], []
            first = True
            for row in iter_rows(path, stats):
                if first:
                    check_columns(list(row), cfg["expected_columns"])
                    first = False
                stats["rows"] += 1
                rec = transform(row, rules, postcodes, stats)
                if rec is not None:
                    rows.append(rec)
                elif row["CompanyNumber"] in known:
                    gone.append(row["CompanyNumber"])
                if sic_weight(sic_codes_of(row), rules)[0] is not None:
                    matches.append(row)
            path.unlink(missing_ok=True)
            with run_.tx() as cur:
                written = 0
                for b in range(0, len(rows), int(cfg.get("batch_size", 1000))):
                    written += upsert_companies(
                        cur, rows[b : b + int(cfg["batch_size"])], seen_date
                    )
                if gone:
                    cur.execute("DELETE FROM companies WHERE company_no = ANY(%s)", (gone,))
                    stats["deleted_no_longer_matching"] += len(gone)
                _archive_matches(cur, store, source_id, matches,
                                 f"companies_sic_{snapshot}_part{i}.csv.gz", url)  # fmt: skip
                run_.seen(len(rows))
                run_.written(written)
                last = i == len(parts)
                if last:
                    cur.execute(
                        "UPDATE companies SET status = 'missing_from_bulk' "
                        "WHERE status = 'active' AND last_seen < %s",
                        (seen_date,),
                    )
                    stats["marked_missing_from_bulk"] = cur.rowcount
                run_.checkpoint.set(
                    cur,
                    f"{snapshot}|{i}",
                    extra={"snapshot": snapshot, "done_parts": i, "seen": run_.rows_seen,
                           "complete": last},
                )  # fmt: skip
            log.info("part %d/%d (%.0f MB): %d in scope, %d written", i, len(parts),
                     nbytes / 1e6, len(rows), written)  # fmt: skip
            if last:
                run_.complete()
        run_.detail["counts"] = dict(stats)
        log.info("bulk %s: %s", snapshot, dict(stats))
    return run_.exit_code


def run_confirm(
    *,
    cfg: dict[str, Any],
    http: Http,
    conn=None,
    deadline_min: float | None = None,
    clock: Callable[[], float] | None = None,
    api_key: str | None = None,
) -> int:
    api = cfg["api"]
    kw: dict[str, Any] = {"deadline_min": deadline_min, "conn": conn}
    if clock is not None:
        kw["clock"] = clock
    with AgentRun(JOB_CONFIRM, **kw) as run_:
        todo = [
            r[0]
            for r in run_.conn.execute(
                "SELECT company_no FROM companies WHERE status = 'missing_from_bulk' "
                "AND (status_checked_at IS NULL "
                "     OR status_checked_at < now() - make_interval(days => %s)) "
                "ORDER BY status_checked_at NULLS FIRST, company_no LIMIT %s",
                (int(api["recheck_after_days"]), int(api["max_per_run"])),
            )
        ]
        run_.detail["pending"] = len(todo)
        if not todo:
            run_.complete()
            return run_.exit_code
        if not api_key:
            log.warning("CH_API_KEY not set: %d companies left as missing_from_bulk", len(todo))
            run_.detail["skipped"] = "no CH_API_KEY"
            return run_.exit_code
        closed = set(api["closed_statuses"])
        stats: Counter = Counter()
        for no in todo:
            if run_.out_of_time(margin_s=10):
                break
            try:
                prof = http.get_json(f"{api['base']}/company/{no}", auth=(api_key, ""))
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404:
                    raise
                prof = None
            if prof is None:
                status, api_status, ceased = "dissolved", "not_found", None
            else:
                api_status = prof.get("company_status")
                ceased = prof.get("date_of_cessation")
                status = "dissolved" if api_status in closed else "active"
            stats[api_status or "unknown"] += 1
            with run_.tx() as cur:
                cur.execute(
                    "UPDATE companies SET status = %s, dissolved_on = %s, "
                    "status_checked_at = now(), "
                    "attrs = coalesce(attrs, '{}'::jsonb) "
                    "        || jsonb_build_object('api_status', %s::text) "
                    "WHERE company_no = %s",
                    (status, ceased if status == "dissolved" else None, api_status, no),
                )
            run_.seen(1)
            run_.written(1)
        else:
            run_.complete()
        run_.detail["api_status"] = dict(stats)
        log.info("confirmed %d of %d: %s", run_.rows_written, len(todo), dict(stats))
    return run_.exit_code


def run(
    jobs: list[str] | None = None,
    *,
    scope: Scope | None = None,
    http_factory: Callable[[str], Http] = Http,
    store: Any = "auto",
    conn=None,
    deadline_min: float | None = None,
    clock: Callable[[], float] | None = None,
    cfg: dict[str, Any] | None = None,
    api_key: str | None = "env",
    postcode_index: Callable[..., dict[str, tuple[int, int, str]]] = _postcode_index,
) -> int:
    cfg = cfg or load_config("companies")
    jobs = jobs or ["bulk", "confirm"]
    scope = scope or Scope.from_env()
    store = object_store() if store == "auto" else store
    if api_key == "env":
        api_key = os.environ.get(cfg["api"]["key_env"]) or None
    if deadline_min is None:
        env = os.environ.get("DEADLINE_MIN")
        deadline_min = float(env) if env else DEFAULT_DEADLINE_MIN
    now = clock or time.monotonic
    t0 = now()
    codes = []
    for job in jobs:
        remaining = deadline_min - (now() - t0) / 60.0
        if remaining <= 0.1:
            log.warning("deadline reached; %s left for the next run", job)
            break
        try:
            if job == "bulk":
                with http_factory(cfg["source_id"]) as http:
                    codes.append(run_bulk(scope=scope, cfg=cfg, http=http, store=store,
                                          conn=conn, deadline_min=remaining, clock=clock,
                                          postcode_index=postcode_index))  # fmt: skip
            elif job == "confirm":
                with http_factory(cfg["api"]["source_id"]) as http:
                    codes.append(run_confirm(cfg=cfg, http=http, conn=conn,
                                             deadline_min=remaining, clock=clock,
                                             api_key=api_key))  # fmt: skip
            else:
                raise SystemExit(f"unknown job {job!r}")
        except SystemExit:
            raise
        except Exception:
            log.exception("job %s failed", job)
            codes.append(EXIT_ERROR)
    return max(codes, default=EXIT_OK)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--only", action="append", choices=["bulk", "confirm"])
    ap.add_argument("--deadline-min", type=float, default=None)
    args = ap.parse_args()
    return run(args.only, deadline_min=args.deadline_min)


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
