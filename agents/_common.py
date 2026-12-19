"""Shared core for every ingestion agent (CLAUDE.md §4).

Contents
--------
- config loading            load_config()
- exit codes / errors       EXIT_OK, EXIT_ERROR, EXIT_DRIFT, StorageFull
- run lifecycle             AgentRun (deadline, atomic checkpoint, drift, storage guard)
- drift detection           DriftPolicy
- hashing                   canonical_json(), content_hash()
- upserts                   upsert_rows()
- HTTP                      Http (retries, Retry-After, polite delay, streaming download)
- object store / archive    object_store(), archive_file()
- bulk geodata              ckan_resource(), os_download(), gpkg_path_in_zip(), polygonal(),
                            load_snapshot()
- scope                     Scope
- redaction                 redact_operator(), redact_personal()
- GitHub issues             open_or_update_issue()
- entry point               entrypoint()
"""

from __future__ import annotations

import contextlib
import datetime as dt
import decimal
import email.utils
import functools
import hashlib
import json
import logging
import math
import os
import random
import re
import shutil
import statistics
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
import psycopg
import tenacity
import yaml
from psycopg import sql
from psycopg.types.json import Jsonb

log = logging.getLogger("agents")

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = Path(os.environ.get("PFAS_CONFIG_DIR", ROOT / "config"))

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DRIFT = 2

STORAGE_WARN_BYTES = 800 * 1024 * 1024
STORAGE_REFUSE_BYTES = 950 * 1024 * 1024
STORAGE_RECHECK_EVERY_TX = 100

DEFAULT_DEADLINE_MIN = 20.0


# --------------------------------------------------------------------------- config


@functools.cache
def load_config(name: str) -> dict[str, Any]:
    """Load config/<name>.yaml (cached for the life of the process)."""
    path = CONFIG_DIR / f"{name}.yaml"
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def source_config(source_id: str) -> dict[str, Any]:
    sources = load_config("sources")["sources"]
    if source_id not in sources:
        raise KeyError(f"source_id {source_id!r} is not declared in config/sources.yaml")
    return sources[source_id]


# --------------------------------------------------------------------------- errors


class StorageFull(RuntimeError):
    """Raised when the database is above STORAGE_REFUSE_BYTES: no more writes."""


class DriftWarning(RuntimeError):
    pass


# --------------------------------------------------------------------------- hashing

VOLATILE_FIELDS: frozenset[str] = frozenset(
    {
        "fetched_at",
        "etag",
        "request_id",
        "requestid",
        "x_request_id",
        "last_seen_at",
        "first_seen_at",
        "retrieved_at",
        "last_modified_header",
    }
)

_FLOAT_DIGITS = 9


def _normalise(obj: Any, exclude: frozenset[str]) -> Any:
    if obj is None or isinstance(obj, bool | str):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float | decimal.Decimal):
        f = float(obj)
        if math.isnan(f) or math.isinf(f):
            return None
        r = round(f, _FLOAT_DIGITS)
        if r == int(r) and abs(r) < 2**53:
            return int(r)
        return r
    if isinstance(obj, dt.datetime):
        if obj.tzinfo is None:
            obj = obj.replace(tzinfo=dt.UTC)  # naive timestamps are taken as UTC
        return obj.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")
    if isinstance(obj, dt.date):
        return obj.isoformat()
    if isinstance(obj, Mapping):
        return {
            str(k): _normalise(v, exclude) for k, v in obj.items() if str(k).lower() not in exclude
        }
    if hasattr(obj, "__geo_interface__"):
        return _normalise(obj.__geo_interface__, exclude)
    if isinstance(obj, bytes | bytearray | memoryview):
        return bytes(obj).hex()
    if isinstance(obj, Iterable):
        return [_normalise(v, exclude) for v in obj]
    raise TypeError(f"cannot canonicalise {type(obj).__name__}")


def canonical_json(record: Any, exclude: Iterable[str] = VOLATILE_FIELDS) -> str:
    """Sorted keys, no whitespace, floats rounded to 9 dp (integral floats -> int),
    datetimes as UTC ISO-8601 with 'Z'. Keys in `exclude` are dropped at every level."""
    ex = frozenset(k.lower() for k in exclude)
    return json.dumps(
        _normalise(record, ex), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def content_hash(record: Any, exclude: Iterable[str] = VOLATILE_FIELDS) -> str:
    return hashlib.sha256(canonical_json(record, exclude).encode("utf-8")).hexdigest()


def sha256_file(path: str | os.PathLike[str], chunk: int = 1 << 20) -> tuple[str, int]:
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as fh:
        while block := fh.read(chunk):
            h.update(block)
            n += len(block)
    return h.hexdigest(), n


# --------------------------------------------------------------------------- database


ENV_FILES = (".env.local", ".env")


def load_env_files(root: Path = ROOT, files: Sequence[str] = ENV_FILES) -> list[str]:
    """Load KEY=value lines from .env.local then .env (as written by `neon deploy` /
    `neon env pull`). Variables already in the environment are never overridden, so
    GitHub Actions secrets always win. Returns the names that were set."""
    loaded = []
    for name in files:
        path = root / name
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.removeprefix("export ").partition("=")
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) and key not in os.environ:
                os.environ[key] = value
                loaded.append(key)
    return loaded


# Agents and migrations use a DIRECT (non -pooler) Neon connection: one long-lived
# session per run, multi-statement migrations, transactions spanning a page of work.
DATABASE_URL_VARS = ("DATABASE_URL_UNPOOLED", "DATABASE_URL")
MIGRATE_URL_VARS = ("MIGRATE_DATABASE_URL", "DATABASE_URL_UNPOOLED", "DATABASE_URL")


def database_url(names: Sequence[str] = DATABASE_URL_VARS) -> str:
    for n in names:
        if os.environ.get(n):
            return os.environ[n]
    raise RuntimeError(f"no database URL: set one of {', '.join(names)}")


def _is_pooled(url: str) -> bool:
    return "-pooler." in url


def connect(url: str | None = None) -> psycopg.Connection:
    url = url or database_url()
    if _is_pooled(url):
        log.warning("using a pooled (-pooler) Neon URL; agents should use the direct one")
    kwargs: dict[str, Any] = {"autocommit": True, "application_name": "uk-pfas-ingest"}
    if "connect_timeout" not in url:
        kwargs["connect_timeout"] = 30  # covers a Neon compute waking from scale-to-zero
    return psycopg.connect(url, **kwargs)


def database_size(conn: psycopg.Connection) -> int:
    return conn.execute("SELECT pg_database_size(current_database())").fetchone()[0]


def sync_sources(cur: psycopg.Cursor) -> None:
    """Upsert config/sources.yaml into the `sources` table."""
    for source_id, s in load_config("sources")["sources"].items():
        cur.execute(
            """
            INSERT INTO sources (source_id, name, url, licence, attribution, review_by, notes)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_id) DO UPDATE SET
              name = EXCLUDED.name, url = EXCLUDED.url, licence = EXCLUDED.licence,
              attribution = EXCLUDED.attribution, review_by = EXCLUDED.review_by,
              notes = EXCLUDED.notes
            """,
            (
                source_id,
                s["name"],
                s.get("url"),
                s["licence"],
                s.get("attribution"),
                s.get("review_by"),
                s.get("notes"),
            ),
        )


def due_source_reviews(
    today: dt.date | None = None, warn_days: int = 30
) -> list[tuple[str, dt.date]]:
    """Sources whose licence review date is within `warn_days` (or already past)."""
    today = today or dt.date.today()
    out = []
    for sid, s in load_config("sources")["sources"].items():
        rb = s.get("review_by")
        if rb is None:
            continue
        if isinstance(rb, str):
            rb = dt.date.fromisoformat(rb)
        if rb - today <= dt.timedelta(days=warn_days):
            out.append((sid, rb))
    return out


def _adapt(v: Any) -> Any:
    if isinstance(v, dict) or (isinstance(v, list) and v and isinstance(v[0], dict)):
        return Jsonb(v)
    return v


def _column_types(cur: psycopg.Cursor, table: str, cols: Sequence[str]) -> list[str]:
    rows = dict(
        cur.execute(
            "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
            "WHERE attrelid = %s::regclass AND attname = ANY(%s) AND NOT attisdropped",
            (table, list(cols)),
        ).fetchall()
    )
    return [rows[c] for c in cols]


def _unnest_arrays(cur: psycopg.Cursor, table: str, key_cols: Sequence[str]) -> sql.Composable:
    """unnest(%s::type1[], %s::type2[], ...) for a composite key IN (...) match."""
    return sql.SQL(", ").join(
        sql.SQL("{}::{}[]").format(sql.Placeholder(), sql.SQL(t))
        for t in _column_types(cur, table, key_cols)
    )


def upsert_rows(
    cur: psycopg.Cursor,
    table: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    key_cols: Sequence[str] = ("source_id", "source_record_id"),
    hash_col: str = "content_hash",
    touch_col: str | None = "last_seen_at",
    sql_exprs: Mapping[str, str] | None = None,
) -> tuple[int, int]:
    """Insert or update `rows`, skipping rows whose content_hash is unchanged.

    Unchanged rows only get `touch_col = now()`, in one batched UPDATE (§4.3).
    `sql_exprs` maps a column to an SQL expression containing exactly one `%s`,
    e.g. {"geom": "ST_GeomFromWKB(%s, 4326)"}.

    Returns (written, unchanged).
    """
    if not rows:
        return 0, 0
    sql_exprs = dict(sql_exprs or {})
    cols = list(rows[0].keys())
    if hash_col not in cols:
        raise ValueError(f"rows must carry {hash_col}")
    for k in key_cols:
        if k not in cols:
            raise ValueError(f"rows must carry key column {k}")

    tbl = sql.Identifier(table)
    key_ids = sql.SQL(", ").join(sql.Identifier(k) for k in key_cols)

    # 1. find existing hashes for this batch
    keys = [tuple(r[k] for k in key_cols) for r in rows]
    existing: dict[tuple, str] = {}
    if len(key_cols) == 1:
        q = sql.SQL("SELECT {k}, {h} FROM {t} WHERE {k} = ANY(%s)").format(
            k=sql.Identifier(key_cols[0]), h=sql.Identifier(hash_col), t=tbl
        )
        for k, h in cur.execute(q, ([k[0] for k in keys],)).fetchall():
            existing[(k,)] = h
    else:
        q = sql.SQL(
            "SELECT {keys}, {h} FROM {t} WHERE ({keys}) IN (SELECT * FROM unnest({arrs}))"
        ).format(
            keys=key_ids,
            h=sql.Identifier(hash_col),
            t=tbl,
            arrs=_unnest_arrays(cur, table, key_cols),
        )
        params = [list(col) for col in zip(*keys, strict=True)]
        for row in cur.execute(q, params).fetchall():
            existing[tuple(row[:-1])] = row[-1]

    changed = [r for r, k in zip(rows, keys, strict=True) if existing.get(k) != r[hash_col]]
    unchanged = [k for r, k in zip(rows, keys, strict=True) if existing.get(k) == r[hash_col]]

    # 2. upsert the changed/new rows
    if changed:
        values = sql.SQL(", ").join(
            sql.SQL(sql_exprs[c]) if c in sql_exprs else sql.Placeholder() for c in cols
        )
        updates = [
            sql.SQL("{c} = EXCLUDED.{c}").format(c=sql.Identifier(c))
            for c in cols
            if c not in key_cols
        ]
        if touch_col and touch_col not in cols:
            updates.append(sql.SQL("{c} = now()").format(c=sql.Identifier(touch_col)))
        stmt = sql.SQL(
            "INSERT INTO {t} ({cols}) VALUES ({vals}) ON CONFLICT ({keys}) DO UPDATE SET {upd}"
        ).format(
            t=tbl,
            cols=sql.SQL(", ").join(sql.Identifier(c) for c in cols),
            vals=values,
            keys=key_ids,
            upd=sql.SQL(", ").join(updates),
        )
        cur.executemany(stmt, [[_adapt(r[c]) for c in cols] for r in changed])

    # 3. batch-touch the unchanged rows
    if unchanged and touch_col:
        if len(key_cols) == 1:
            q = sql.SQL("UPDATE {t} SET {tc} = now() WHERE {k} = ANY(%s)").format(
                t=tbl, tc=sql.Identifier(touch_col), k=sql.Identifier(key_cols[0])
            )
            cur.execute(q, ([k[0] for k in unchanged],))
        else:
            q = sql.SQL(
                "UPDATE {t} SET {tc} = now() WHERE ({keys}) IN (SELECT * FROM unnest({arrs}))"
            ).format(
                t=tbl,
                tc=sql.Identifier(touch_col),
                keys=key_ids,
                arrs=_unnest_arrays(cur, table, key_cols),
            )
            cur.execute(q, [list(col) for col in zip(*unchanged, strict=True)])

    return len(changed), len(unchanged)


# --------------------------------------------------------------------------- drift


@dataclass(frozen=True)
class DriftPolicy:
    """How a job decides that its source looks wrong (§4.2).

    snapshot    : rows_seen vs the median of the last `window` successful complete runs
    incremental : source total vs DB total, reported with AgentRun.report_totals()
    none        : no check (watchers)
    """

    kind: Literal["snapshot", "incremental", "none"]
    low: float = 0.7
    high: float = 1.5
    window: int = 5
    min_history: int = 3

    def evaluate(self, run: AgentRun) -> dict[str, Any] | None:
        """Return a detail dict if drift is detected, else None."""
        if self.kind == "none":
            return None
        if self.kind == "snapshot":
            rows = run.conn.execute(
                """
                SELECT rows_seen FROM ingestion_runs
                WHERE job_key = %s AND status = 'ok' AND run_id <> %s
                ORDER BY started_at DESC LIMIT %s
                """,
                (run.job_key, run.run_id, self.window),
            ).fetchall()
            history = [r[0] for r in rows]
            if len(history) < self.min_history:
                return None
            median = statistics.median(history)
            if median == 0:
                return None
            ratio = run.rows_seen / median
            if ratio < self.low or ratio > self.high:
                return {
                    "drift": "snapshot",
                    "rows_seen": run.rows_seen,
                    "median_last": median,
                    "history": history,
                    "ratio": round(ratio, 3),
                    "bounds": [self.low, self.high],
                }
            return None
        if self.kind == "incremental":
            src, db = run.source_total, run.db_total
            if src is None or db is None or src == 0:
                return None
            ratio = db / src
            if ratio < self.low or ratio > self.high:
                return {
                    "drift": "incremental",
                    "source_total": src,
                    "db_total": db,
                    "ratio": round(ratio, 3),
                    "bounds": [self.low, self.high],
                }
            return None
        raise ValueError(self.kind)


# --------------------------------------------------------------------------- run lifecycle


class Checkpoint:
    """Per-job resume state in `sync_state`. set() must be called inside run.tx()
    so the checkpoint commits atomically with the data it describes."""

    def __init__(self, conn: psycopg.Connection, job_key: str):
        self._conn = conn
        self.job_key = job_key

    def get(self) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT cursor_val, last_date, last_hash, extra FROM sync_state WHERE job_key = %s",
            (self.job_key,),
        ).fetchone()
        if row is None:
            return {"cursor_val": None, "last_date": None, "last_hash": None, "extra": {}}
        return {
            "cursor_val": row[0],
            "last_date": row[1],
            "last_hash": row[2],
            "extra": row[3] or {},
        }

    def set(
        self,
        cur: psycopg.Cursor,
        cursor_val: str | None = None,
        *,
        last_date: dt.datetime | None = None,
        last_hash: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        cur.execute(
            """
            INSERT INTO sync_state (job_key, cursor_val, last_date, last_hash, extra, updated_at)
            VALUES (%s, %s, %s, %s, %s, now())
            ON CONFLICT (job_key) DO UPDATE SET
              cursor_val = EXCLUDED.cursor_val, last_date = EXCLUDED.last_date,
              last_hash = EXCLUDED.last_hash, extra = EXCLUDED.extra, updated_at = now()
            """,
            (self.job_key, cursor_val, last_date, last_hash, Jsonb(extra or {})),
        )

    def clear(self, cur: psycopg.Cursor) -> None:
        cur.execute("DELETE FROM sync_state WHERE job_key = %s", (self.job_key,))


def _gh_run_url() -> str | None:
    server, repo, run_id = (
        os.environ.get("GITHUB_SERVER_URL"),
        os.environ.get("GITHUB_REPOSITORY"),
        os.environ.get("GITHUB_RUN_ID"),
    )
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


# Ping the connection before use when it has been idle this long (Neon suspends at 5 min).
IDLE_RECHECK_S = 120.0


class AgentRun:
    """Run lifecycle (§4.1).

        with AgentRun("ea_registers:installations", drift=DriftPolicy("incremental")) as run:
            state = run.checkpoint.get()
            for page in pages(state["cursor_val"]):
                if run.out_of_time():
                    break
                with run.tx() as cur:
                    upsert_rows(cur, ...)
                    run.checkpoint.set(cur, next_cursor)
                run.seen(len(page))
            else:
                run.complete()          # the job reached the end of its source
        sys.exit(run.exit_code)

    A run that stops at its own deadline is recorded as status='partial' with
    detail.reason='deadline' and exits 0; the next run resumes from the checkpoint.
    """

    def __init__(
        self,
        job_key: str,
        *,
        deadline_min: float | None = None,
        drift: DriftPolicy | None = None,
        conn: psycopg.Connection | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.job_key = job_key
        env_deadline = os.environ.get("DEADLINE_MIN")
        if deadline_min is None:
            deadline_min = float(env_deadline) if env_deadline else DEFAULT_DEADLINE_MIN
        self.deadline_s = float(deadline_min) * 60.0
        self.drift = drift or DriftPolicy("none")
        self._conn = conn
        self._owns_conn = conn is None
        self._clock = clock
        self.run_id: int | None = None
        self.rows_seen = 0
        self.rows_written = 0
        self.source_total: int | None = None
        self.db_total: int | None = None
        self.detail: dict[str, Any] = {}
        self.exit_code = EXIT_OK
        self.status: str = "running"
        self._started = 0.0
        self._deadline_hit = False
        self._completed = False
        self._refuse_writes = False
        self._tx_count = 0
        self._last_db_use = time.monotonic()
        self.checkpoint: Checkpoint

    # -- lifecycle
    @property
    def conn(self) -> psycopg.Connection:
        assert self._conn is not None, "AgentRun is not active"
        now = time.monotonic()
        if self._owns_conn and now - self._last_db_use > IDLE_RECHECK_S:
            self._revive_conn()
        self._last_db_use = time.monotonic()
        return self._conn

    def _revive_conn(self) -> None:
        """Reconnect if the server closed our connection while it sat idle.

        Neon suspends an idle compute (5 min) and terminates its connections; an agent that
        spends minutes on HTTP between writes (rate-limited APIs) would otherwise fail on
        its next write. Only between transactions, and only for a connection we own.
        """
        conn = self._conn
        assert conn is not None
        if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE and not conn.closed:
            return
        try:
            if not conn.closed:
                conn.execute("SELECT 1")
                return
        except psycopg.OperationalError as e:
            log.warning("database connection was closed while idle (%s); reconnecting", e)
        with contextlib.suppress(Exception):
            conn.close()
        self._conn = connect()
        self.detail["reconnects"] = self.detail.get("reconnects", 0) + 1
        if hasattr(self, "checkpoint"):
            self.checkpoint._conn = self._conn

    def __enter__(self) -> AgentRun:
        self._started = self._clock()
        if self._conn is None:
            self._conn = connect()
        with self.conn.transaction():
            sync_sources(self.conn.cursor())
            self.run_id = self.conn.execute(
                "INSERT INTO ingestion_runs (job_key, status, gh_run_url) "
                "VALUES (%s, 'running', %s) RETURNING run_id",
                (self.job_key, _gh_run_url()),
            ).fetchone()[0]
        self.checkpoint = Checkpoint(self.conn, self.job_key)
        try:
            self._check_storage(initial=True)
        except StorageFull as e:
            self.__exit__(type(e), e, None)
            raise
        log.info(
            "run %s started: %s (deadline %.2f min)",
            self.run_id,
            self.job_key,
            self.deadline_s / 60,
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc is not None:
                self.status = "error"
                self.exit_code = EXIT_ERROR
                self.detail["error"] = f"{exc_type.__name__}: {exc}"[:2000]
            else:
                self._finalise_ok()
            self._write_run_row()
        finally:
            if self._owns_conn and self._conn is not None:
                self._conn.close()
                self._conn = None
        log.info(
            "run %s finished: status=%s seen=%d written=%d",
            self.run_id,
            self.status,
            self.rows_seen,
            self.rows_written,
        )
        return False  # never swallow exceptions

    def _finalise_ok(self) -> None:
        self._check_storage()
        if self.detail.get("storage") == "warn":
            self.status = "partial"
        elif self._deadline_hit and not self._completed:
            self.status = "partial"
            self.detail["reason"] = "deadline"
        else:
            self.status = "ok"
        # Drift is only meaningful for a run that saw the whole source.
        if self.status == "ok" or (self._completed and self.status == "partial"):
            drift = self.drift.evaluate(self)
            if drift:
                self.status = "drift_warn"
                self.detail.update(drift)
                self.exit_code = EXIT_DRIFT
                log.warning("drift detected: %s", drift)

    def _write_run_row(self) -> None:
        try:
            self._update_run_row()
        except psycopg.OperationalError:
            if not self._owns_conn:
                raise
            # the connection died under us (e.g. Neon restarted the compute): record the
            # outcome on a fresh one rather than lose the run row
            log.warning("database connection lost; reconnecting to record the run")
            with contextlib.suppress(Exception):
                self.conn.close()
            self._conn = connect()
            self.detail["reconnects"] = self.detail.get("reconnects", 0) + 1
            self._update_run_row()

    def _update_run_row(self) -> None:
        self.conn.execute(
            """
            UPDATE ingestion_runs SET finished_at = now(), status = %s, rows_seen = %s,
              rows_written = %s, detail = %s
            WHERE run_id = %s
            """,
            (self.status, self.rows_seen, self.rows_written, Jsonb(self.detail), self.run_id),
        )

    # -- time
    def elapsed_s(self) -> float:
        return self._clock() - self._started

    def out_of_time(self, margin_s: float = 0.0) -> bool:
        if self.elapsed_s() + margin_s >= self.deadline_s:
            if not self._deadline_hit:
                log.warning("deadline reached after %.0fs; stopping cleanly", self.elapsed_s())
            self._deadline_hit = True
        return self._deadline_hit

    # -- data
    @contextlib.contextmanager
    def tx(self) -> Iterator[psycopg.Cursor]:
        """One transaction: data + checkpoint commit together or not at all."""
        if self._refuse_writes:
            raise StorageFull("database is above the 950 MB write limit")
        with self.conn.transaction(), self.conn.cursor() as cur:
            yield cur
        self._tx_count += 1
        if self._tx_count % STORAGE_RECHECK_EVERY_TX == 0:
            self._check_storage()

    def seen(self, n: int) -> None:
        self.rows_seen += n

    def written(self, n: int) -> None:
        self.rows_written += n

    def complete(self) -> None:
        """Mark that the job reached the end of its source in this run."""
        self._completed = True

    def report_totals(self, *, source_total: int | None, db_total: int | None) -> None:
        self.source_total, self.db_total = source_total, db_total
        self.detail["source_total"], self.detail["db_total"] = source_total, db_total

    # -- storage guard (§8)
    def _check_storage(self, initial: bool = False) -> None:
        size = database_size(self.conn)
        self.detail["db_bytes"] = size
        if size > STORAGE_REFUSE_BYTES:
            self._refuse_writes = True
            self.detail["storage"] = "refuse"
            if initial:
                raise StorageFull(f"database is {size / 2**20:.0f} MB; refusing writes")
        elif size > STORAGE_WARN_BYTES and self.detail.get("storage") != "warn":
            self.detail["storage"] = "warn"
            open_or_update_issue(
                title=f"⚠️ Neon storage above 800 MB ({self.job_key})",
                match="Neon storage above 800 MB",
                body=f"Database size is {size / 2**20:.0f} MB after `{self.job_key}`. "
                f"Writes stop at 950 MB.\n\nRun: {_gh_run_url() or 'local'}",
                labels=["storage"],
            )


# --------------------------------------------------------------------------- HTTP

RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_S = 120.0


def user_agent() -> str:
    contact = os.environ.get("BOT_CONTACT")
    return (
        f"UK-PFAS-Research-Bot/1.0 (+mailto:{contact})" if contact else "UK-PFAS-Research-Bot/1.0"
    )


class RetryableStatus(Exception):
    def __init__(self, response: httpx.Response):
        super().__init__(f"HTTP {response.status_code} from {response.request.url}")
        self.response = response


def _retry_after_s(resp: httpx.Response) -> float | None:
    v = resp.headers.get("Retry-After")
    if not v:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - dt.datetime.now(dt.UTC)).total_seconds())


class _wait_retry_after_or_backoff(tenacity.wait.wait_base):
    def __init__(self, base: float = 1.0, cap: float = 60.0):
        self.base, self.cap = base, cap

    def __call__(self, retry_state: tenacity.RetryCallState) -> float:
        exc = retry_state.outcome.exception() if retry_state.outcome else None
        if isinstance(exc, RetryableStatus):
            ra = _retry_after_s(exc.response)
            if ra is not None:
                return min(ra, MAX_RETRY_AFTER_S)
        exp = min(self.cap, self.base * 2 ** (retry_state.attempt_number - 1))
        return random.uniform(0, exp) + self.base / 2  # full jitter


class Http:
    """httpx client with retries (§4.4) and a per-source polite delay."""

    def __init__(
        self,
        source_id: str | None = None,
        *,
        polite_delay_s: float | None = None,
        timeout: float = 60.0,
        max_attempts: int | None = None,
        retry_base_s: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ):
        # per-source overrides in sources.yaml: polite_delay_s, max_attempts, retry_base_s
        src = source_config(source_id) if source_id else {}
        if polite_delay_s is None:
            polite_delay_s = float(src.get("polite_delay_s", 0))
        max_attempts = max_attempts or int(src.get("max_attempts", 5))
        retry_base_s = retry_base_s or float(src.get("retry_base_s", 1.0))
        self.polite_delay_s = polite_delay_s
        self._sleep = sleep
        self._last = 0.0
        self.client = httpx.Client(
            timeout=timeout,
            headers={"User-Agent": user_agent()},
            follow_redirects=True,
            transport=transport,
        )
        self._retrying = tenacity.Retrying(
            retry=tenacity.retry_if_exception_type((RetryableStatus, httpx.TransportError)),
            wait=_wait_retry_after_or_backoff(base=retry_base_s),
            stop=tenacity.stop_after_attempt(max_attempts),
            sleep=sleep,
            reraise=True,
            before_sleep=lambda rs: log.warning(
                "retrying after %s (attempt %d)", rs.outcome.exception(), rs.attempt_number
            ),
        )

    def __enter__(self) -> Http:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self.client.close()

    def _polite(self) -> None:
        wait = self.polite_delay_s - (time.monotonic() - self._last)
        if self._last and wait > 0:
            self._sleep(wait)
        self._last = time.monotonic()

    def request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        """Request with retries; raises httpx.HTTPStatusError on a final 4xx/5xx."""

        def once() -> httpx.Response:
            self._polite()
            resp = self.client.request(method, url, **kw)
            if resp.status_code in RETRY_STATUSES:
                raise RetryableStatus(resp)
            return resp

        try:
            resp = self._retrying(once)
        except RetryableStatus as e:
            e.response.raise_for_status()
            raise
        resp.raise_for_status()
        return resp

    def get(self, url: str, **kw: Any) -> httpx.Response:
        return self.request("GET", url, **kw)

    def get_json(self, url: str, **kw: Any) -> Any:
        return self.get(url, **kw).json()

    def download(self, url: str, dest: str | os.PathLike[str], **kw: Any) -> tuple[Path, str, int]:
        """Stream `url` to `dest` without holding it in memory. Returns (path, sha256, bytes)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)

        def once() -> tuple[Path, str, int]:
            self._polite()
            h, n = hashlib.sha256(), 0
            tmp = dest.with_suffix(dest.suffix + ".part")
            with self.client.stream("GET", url, **kw) as resp:
                if resp.status_code in RETRY_STATUSES:
                    resp.read()
                    raise RetryableStatus(resp)
                resp.raise_for_status()
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_bytes(1 << 20):
                        fh.write(chunk)
                        h.update(chunk)
                        n += len(chunk)
            tmp.replace(dest)
            return dest, h.hexdigest(), n

        try:
            return self._retrying(once)
        except RetryableStatus as e:
            e.response.raise_for_status()
            raise


# --------------------------------------------------------------------------- object store


class LocalStore:
    """Filesystem stand-in for R2 (tests and dry runs)."""

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)

    def put_file(self, path: Path, key: str) -> None:
        target = self.root / key
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)

    def exists(self, key: str) -> bool:
        return (self.root / key).exists()

    def get_file(self, key: str, dest: Path) -> Path:
        shutil.copyfile(self.root / key, dest)
        return dest

    def list_keys(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if not base.exists():
            return []
        found = base.rglob("*") if base.is_dir() else [base]
        return sorted(p.relative_to(self.root).as_posix() for p in found if p.is_file())


class R2Store:
    def __init__(self) -> None:
        import boto3  # imported lazily: slow, and unused in most tests
        from boto3.s3.transfer import TransferConfig

        self.bucket = os.environ["R2_BUCKET"]
        self.s3 = boto3.client(
            "s3",
            endpoint_url=os.environ["R2_ENDPOINT"],
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            region_name="auto",
        )
        # multipart in 16 MB parts: streams from disk, never the whole file in memory
        self.transfer = TransferConfig(multipart_chunksize=16 * 2**20, max_concurrency=4)

    def put_file(self, path: Path, key: str) -> None:
        self.s3.upload_file(str(path), self.bucket, key, Config=self.transfer)

    def exists(self, key: str) -> bool:
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except self.s3.exceptions.ClientError:
            return False

    def get_file(self, key: str, dest: Path) -> Path:
        self.s3.download_file(self.bucket, key, str(dest), Config=self.transfer)
        return dest

    def list_keys(self, prefix: str) -> list[str]:
        keys: list[str] = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        ):
            keys.extend(o["Key"] for o in page.get("Contents", []))
        return sorted(keys)


def object_store() -> LocalStore | R2Store | None:
    """R2 when configured; LOCAL_OBJECT_STORE for local runs; None (archiving skipped,
    nothing recorded in raw_objects) when ARCHIVE_MODE=skip, e.g. before R2 exists."""
    if os.environ.get("ARCHIVE_MODE") == "skip":
        log.warning("ARCHIVE_MODE=skip: raw files are NOT archived on this run")
        return None
    if os.environ.get("R2_ENDPOINT"):
        return R2Store()
    local = os.environ.get("LOCAL_OBJECT_STORE")
    if local:
        return LocalStore(local)
    raise RuntimeError("Set R2_* secrets, LOCAL_OBJECT_STORE for a local run, or ARCHIVE_MODE=skip")


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def raw_key(source_id: str, filename: str, when: dt.date | None = None) -> str:
    when = when or dt.datetime.now(dt.UTC).date()
    name = _SAFE_NAME.sub("_", filename).strip("_") or "object"
    return f"raw/{source_id}/{when:%Y}/{when:%m}/{when:%d}/{name}"


def archive_file(
    cur: psycopg.Cursor,
    store: LocalStore | R2Store | None,
    *,
    source_id: str,
    path: str | os.PathLike[str],
    filename: str | None = None,
    kind: str | None = None,
    origin_url: str | None = None,
    sha256: str | None = None,
    nbytes: int | None = None,
) -> tuple[str | None, bool]:
    """Archive a local file to raw/{source_id}/YYYY/MM/DD/{filename} (§4.5).

    Skips the upload if this source already has an object with the same sha256.
    Returns (object_key, uploaded); (None, False) when archiving is off (store=None),
    in which case nothing is recorded, so the file is archived once R2 exists.
    """
    if store is None:
        return None, False
    path = Path(path)
    if sha256 is None or nbytes is None:
        sha256, nbytes = sha256_file(path)
    row = cur.execute(
        "SELECT object_key FROM raw_objects WHERE source_id = %s AND sha256 = %s",
        (source_id, sha256),
    ).fetchone()
    if row:
        return row[0], False
    key = raw_key(source_id, filename or path.name)
    if cur.execute("SELECT 1 FROM raw_objects WHERE object_key = %s", (key,)).fetchone():
        stem, dot, ext = key.rpartition(".")
        key = f"{stem}-{sha256[:12]}.{ext}" if dot else f"{key}-{sha256[:12]}"
    store.put_file(path, key)
    cur.execute(
        "INSERT INTO raw_objects (object_key, source_id, kind, origin_url, sha256, bytes) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (key, source_id, kind, origin_url, sha256, nbytes),
    )
    return key, True


# --------------------------------------------------------------------------- bulk geodata


def clean_value(v: Any) -> Any:
    """JSON-safe attribute value (dates -> ISO, whole floats -> int); None for nulls."""
    import numpy as np
    import pandas as pd

    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    if v is pd.NaT:
        return None
    if isinstance(v, (pd.Timestamp, dt.datetime)):
        return None if pd.isna(v) else v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    if isinstance(v, np.datetime64):
        return None if np.isnat(v) else str(v.astype("datetime64[D]"))
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (float, np.floating)):
        f = float(v)
        return int(f) if f.is_integer() else f
    if isinstance(v, str):
        s = " ".join(v.split())
        return s or None
    return v


def ckan_resource(http: Http, ckan_api: str, package: str, suffix: str) -> tuple[str, str]:
    """(url, filename) of the resource ending in `suffix` on a CKAN record (package_show)."""
    data = http.get_json(ckan_api, params={"id": package})
    if not data.get("success"):
        raise RuntimeError(f"CKAN package_show failed for {package}")
    suffix = suffix.lower()
    for res in data["result"]["resources"]:
        name = (res.get("name") or "").strip()
        url = (res.get("url") or "").strip()
        if name.lower().endswith(suffix):
            return url, name
        if url.lower().endswith(suffix):
            return url, Path(url.split("fileName=")[-1]).name
    raise RuntimeError(f"no *{suffix} resource on CKAN record {package}")


def os_download(http: Http, api: str, product: str, fmt: str) -> tuple[str, str, str | None]:
    """(url, filename, md5) of an OS Downloads API product file in format `fmt`."""
    files = http.get_json(f"{api.rstrip('/')}/products/{product}/downloads")
    for f in files:
        if f.get("format") == fmt and f.get("area", "GB") == "GB":
            return f["url"], f["fileName"], f.get("md5")
    raise RuntimeError(f"OS Downloads: no {fmt!r} file for {product}")


def md5_file(path: str | os.PathLike[str], chunk: int = 1 << 20) -> str:
    h = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as fh:
        while block := fh.read(chunk):
            h.update(block)
    return h.hexdigest()


def gpkg_path_in_zip(zip_path: str | os.PathLike[str], member: str | None = None) -> str:
    """GDAL path to the .gpkg inside a ZIP (read in place, never extracted)."""
    import zipfile

    zip_path = Path(zip_path)
    with zipfile.ZipFile(zip_path) as zf:
        names = [n for n in zf.namelist() if n.lower().endswith(".gpkg")]
    if member is not None:
        names = [n for n in names if n == member or n.endswith("/" + member)]
    if len(names) != 1:
        raise RuntimeError(f"expected one .gpkg in {zip_path.name}, found {names}")
    return f"/vsizip/{zip_path}/{names[0]}"


def polygonal(geom: Any) -> Any:
    """make_valid() and keep only the polygon parts, as a MultiPolygon (or None)."""
    import shapely
    from shapely.geometry import MultiPolygon, Polygon

    if geom is None or geom.is_empty:
        return None
    if not geom.is_valid:
        geom = shapely.make_valid(geom)
    parts: list[Any] = []
    for g in getattr(geom, "geoms", [geom]):
        if isinstance(g, Polygon):
            parts.append(g)
        elif isinstance(g, MultiPolygon):
            parts.extend(g.geoms)
        elif hasattr(g, "geoms"):  # nested collection
            sub = polygonal(g)
            if sub is not None:
                parts.extend(sub.geoms)
    parts = [p for p in parts if not p.is_empty and p.area > 0]
    return MultiPolygon(parts) if parts else None


def load_snapshot(
    run: AgentRun,
    rows: Sequence[Mapping[str, Any]],
    *,
    file_sha: str,
    table: str,
    key_col: str = "source_record_id",
    key_cols: Sequence[str] = ("source_id", "source_record_id"),
    batch_size: int = 500,
    sql_exprs: Mapping[str, str] | None = None,
    prune_where: tuple[str, Sequence[Any]] | None = None,
    prune_min_ratio: float = 0.7,
    extra: Mapping[str, Any] | None = None,
) -> bool:
    """Upsert a full snapshot in `key_col` order, resumably. Returns True if it completed.

    Each batch commits with checkpoint (cursor = last key, extra.sha256 = file_sha). A
    rerun on the same file resumes after the cursor and carries rows_seen forward, so a
    snapshot drift check sees the whole snapshot. A different file starts again.

    prune_where=(sql, params) deletes rows of this source that the completed snapshot
    did not touch: "<sql> AND last_seen_at < <snapshot start>". It is skipped (and noted
    in run.detail) when the snapshot is below prune_min_ratio of the previous one.
    """
    rows = sorted(rows, key=lambda r: r[key_col])
    state = run.checkpoint.get()
    prev = state["extra"] or {}
    if state["cursor_val"] and prev.get("sha256") == file_sha and prev.get("snapshot_started"):
        start_after = state["cursor_val"]
        started = prev["snapshot_started"]
        run.seen(int(prev.get("seen", 0)))
        log.info("%s: resuming after %s", run.job_key, start_after)
    else:
        start_after = None
        started = run.conn.execute("SELECT now()").fetchone()[0].isoformat()
    todo = [r for r in rows if start_after is None or r[key_col] > start_after]
    prev_count = (
        prev.get("count") if prev.get("snapshot_started") is None else prev.get("prev_count")
    )

    for i in range(0, len(todo), batch_size):
        if run.out_of_time():
            return False
        batch = todo[i : i + batch_size]
        with run.tx() as cur:
            written, _ = upsert_rows(cur, table, batch, key_cols=key_cols, sql_exprs=sql_exprs)
            run.seen(len(batch))
            run.written(written)
            run.checkpoint.set(
                cur,
                str(batch[-1][key_col]),
                extra={
                    "sha256": file_sha,
                    "seen": run.rows_seen,
                    "snapshot_started": started,
                    "prev_count": prev_count,
                },
            )

    with run.tx() as cur:
        if prune_where is not None:
            if prev_count and run.rows_seen < prune_min_ratio * float(prev_count):
                run.detail["prune_skipped"] = f"{run.rows_seen} rows vs {prev_count} last time"
                log.warning("%s: prune skipped (%s)", run.job_key, run.detail["prune_skipped"])
            else:
                where, params = prune_where
                cur.execute(
                    sql.SQL("DELETE FROM {} WHERE ").format(sql.Identifier(table))
                    + sql.SQL(where)
                    + sql.SQL(" AND last_seen_at < %s::timestamptz"),
                    [*params, started],
                )
                run.detail["pruned"] = cur.rowcount
                if cur.rowcount:
                    log.info("%s: pruned %d rows not in this snapshot", run.job_key, cur.rowcount)
        run.checkpoint.set(
            cur,
            None,
            last_date=dt.datetime.now(dt.UTC),
            last_hash=file_sha,
            extra={"sha256": file_sha, "count": len(rows), **(extra or {})},
        )
    run.complete()
    return True


# --------------------------------------------------------------------------- scope


@dataclass
class Scope:
    """RUN_SCOPE=pilot|national (§4.6)."""

    name: str
    lad_codes: list[str] | None = None  # explicit list (pilot)
    lad_code_prefixes: list[str] | None = None  # prefix rule (national)
    buffer_m: float = 5000.0
    cfg: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_env(cls, name: str | None = None) -> Scope:
        cfg = load_config("scope")
        name = name or os.environ.get("RUN_SCOPE") or cfg.get("default_scope", "pilot")
        if name not in cfg["scopes"]:
            raise ValueError(f"unknown RUN_SCOPE {name!r}; known: {sorted(cfg['scopes'])}")
        s = cfg["scopes"][name]
        codes = None
        if "lad_codes" in s:
            raw = s["lad_codes"]
            groups = raw.values() if isinstance(raw, dict) else [raw]
            codes = sorted({c for g in groups for c in g})
        return cls(
            name=name,
            lad_codes=codes,
            lad_code_prefixes=s.get("lad_code_prefixes"),
            buffer_m=float(cfg.get("buffer_m", 5000)),
            cfg=cfg,
        )

    def includes(self, lad_code: str) -> bool:
        if self.lad_codes is not None:
            return lad_code in self.lad_codes
        return any(lad_code.startswith(p) for p in self.lad_code_prefixes or [])

    def arcgis_where(self, code_field: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_]+", code_field):
            raise ValueError(code_field)
        if self.lad_codes is not None:
            for c in self.lad_codes:
                if not re.fullmatch(r"[A-Z][0-9]{8}", c):
                    raise ValueError(f"bad LAD code {c!r}")
            return f"{code_field} IN ({', '.join(repr(c) for c in self.lad_codes)})"
        parts = []
        for p in self.lad_code_prefixes or []:
            if not re.fullmatch(r"[A-Z0-9]+", p):
                raise ValueError(p)
            parts.append(f"{code_field} LIKE '{p}%'")
        return " OR ".join(parts)

    def bbox_27700(self, conn: psycopg.Connection) -> tuple[float, float, float, float]:
        """Coarse filter for pyogrio read(bbox=...): buffered LA bounds in EPSG:27700."""
        row = conn.execute(
            "SELECT bbox_minx, bbox_miny, bbox_maxx, bbox_maxy FROM scope_areas WHERE scope = %s",
            (self.name,),
        ).fetchone()
        if row is None:
            raise RuntimeError(
                f"scope {self.name!r} is not loaded; run `python -m agents.la_boundaries`"
            )
        return tuple(float(v) for v in row)  # type: ignore[return-value]

    def clip_wkb_27700(self, conn: psycopg.Connection) -> bytes:
        """Exact clip polygon (buffered LA union) as WKB in EPSG:27700."""
        row = conn.execute(
            "SELECT ST_AsBinary(geom_27700) FROM scope_areas WHERE scope = %s", (self.name,)
        ).fetchone()
        if row is None:
            raise RuntimeError(f"scope {self.name!r} is not loaded")
        return bytes(row[0])

    def clip_gdf(self, gdf: Any, conn: psycopg.Connection) -> Any:
        """Keep features of a GeoDataFrame (EPSG:27700) that intersect the scope polygon."""
        import shapely

        clip = shapely.from_wkb(self.clip_wkb_27700(conn))
        shapely.prepare(clip)
        if gdf.crs is None or gdf.crs.to_epsg() != 27700:
            raise ValueError("clip_gdf expects an EPSG:27700 GeoDataFrame")
        return gdf[shapely.intersects(clip, gdf.geometry.values)]


# --------------------------------------------------------------------------- redaction (§7)


@functools.cache
def _redaction() -> dict[str, Any]:
    c = load_config("redaction")
    return {
        "corporate": [re.compile(p, re.I) for p in c["corporate_patterns"]],
        "personal": [re.compile(p, re.I) for p in c.get("personal_patterns", [])],
        "public": {b.casefold() for b in c.get("public_bodies", [])},
        "signoffs": tuple(s.casefold() for s in c.get("signature_openers", [])),
        "contact_prefixes": tuple(s.casefold() for s in c.get("contact_line_prefixes", [])),
    }


def looks_personal(text: str | None) -> bool:
    """True if `text` matches a personal pattern ("Mr", "t/a", "executors of", ...)."""
    if not text:
        return False
    clean = re.sub(r"\s+", " ", str(text))
    return any(p.search(clean) for p in _redaction()["personal"])


def redact_operator(name: str | None) -> str | None:
    """Keep corporate / public-body operator names; anything else (possibly a person)
    becomes None. Personal patterns ("t/a", "Mr", ...) win over corporate ones."""
    if name is None:
        return None
    clean = re.sub(r"\s+", " ", str(name)).strip()
    if not clean:
        return None
    r = _redaction()
    if any(p.search(clean) for p in r["personal"]):
        return None
    if clean.casefold() in r["public"]:
        return clean
    if any(p.search(clean) for p in r["corporate"]):
        return clean
    return None


_EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_UK_PHONE = re.compile(
    r"(?<![\w])(?:\(?\+44\s?\(?0?\)?|\(?0)"  # +44 / +44 (0) / 0
    r"(?:[\s\-()]*\d){9,10}(?![\w])"
)
_SIGNATURE_MAX_LINES = 6


def redact_personal(text: str | None) -> str | None:
    """Remove emails, UK phone numbers, contact lines and signature blocks.

    Free text from EIR/FOI replies is kept in R2 only (never the DB); this is the
    belt-and-braces pass before anything derived from it is stored.
    """
    if text is None:
        return None
    r = _redaction()
    out: list[str] = []
    skip = 0  # lines of signature block still to drop
    in_block = False  # dropped at least one non-blank signature line
    for line in text.splitlines():
        stripped = line.strip()
        low = stripped.casefold().rstrip(",.:;!")
        if skip:
            if not stripped:
                if in_block:  # a blank line after the name/title ends the block
                    skip, in_block = 0, False
                continue
            skip -= 1
            in_block = True
            continue
        if low in r["signoffs"]:
            skip, in_block = _SIGNATURE_MAX_LINES, False
            continue
        if low.startswith(r["contact_prefixes"]) and re.match(r"^[a-z\- ]+\s*[:.]", low):
            continue
        line = _EMAIL.sub("[email removed]", line)
        line = _UK_PHONE.sub("[phone removed]", line)
        out.append(line)
    return "\n".join(out).strip("\n")


# --------------------------------------------------------------------------- GitHub issues


def open_or_update_issue(
    *, title: str, body: str, match: str | None = None, labels: Sequence[str] = ()
) -> str | None:
    """Comment on an open issue whose title contains `match` (default: title), else open one.

    Needs GITHUB_TOKEN/GH_TOKEN and GITHUB_REPOSITORY (set inside Actions). Never raises:
    alerting must not break ingestion. Returns the issue URL, or None.
    """
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        log.warning("no GitHub token/repo; would have opened issue: %s", title)
        return None
    api = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    match = match or title
    try:
        with httpx.Client(base_url=api, headers=headers, timeout=30) as gh:
            page = 1
            while True:
                r = gh.get(
                    f"/repos/{repo}/issues", params={"state": "open", "per_page": 100, "page": page}
                )
                r.raise_for_status()
                items = r.json()
                for it in items:
                    if "pull_request" not in it and match in it["title"]:
                        gh.post(
                            f"/repos/{repo}/issues/{it['number']}/comments", json={"body": body}
                        ).raise_for_status()
                        return it["html_url"]
                if len(items) < 100:
                    break
                page += 1
            r = gh.post(
                f"/repos/{repo}/issues", json={"title": title, "body": body, "labels": list(labels)}
            )
            r.raise_for_status()
            return r.json()["html_url"]
    except httpx.HTTPError as e:
        log.error("could not open/update GitHub issue %r: %s", title, e)
        return None


# --------------------------------------------------------------------------- entry point


def setup_logging() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # full URLs are noisy


def entrypoint(main: Callable[[], int]) -> int:
    """Run an agent's main(); map uncaught exceptions to EXIT_ERROR."""
    setup_logging()
    loaded = load_env_files()
    if loaded:
        log.info("loaded from env files: %s", ", ".join(sorted(loaded)))
    try:
        return int(main() or EXIT_OK)
    except Exception:
        log.exception("agent failed")
        return EXIT_ERROR
