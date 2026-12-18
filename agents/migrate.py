"""Apply sql/NNN_*.sql in order, once each, recorded in schema_migrations.

Run with an owner-level, direct (non -pooler) connection string: MIGRATE_DATABASE_URL,
else DATABASE_URL_UNPOOLED (from `neon deploy` / .env.local), else DATABASE_URL.
The ingest role used by agents should not be able to create tables.
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import re

from psycopg import sql

from agents._common import EXIT_OK, MIGRATE_URL_VARS, ROOT, connect, database_url, entrypoint

log = logging.getLogger("agents.migrate")
SQL_DIR = ROOT / "sql"
_NAME = re.compile(r"^\d{3}_[a-z0-9_]+\.sql$")


def migrate(conn) -> list[str]:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " name TEXT PRIMARY KEY, sha256 TEXT NOT NULL, applied_at TIMESTAMPTZ DEFAULT now())"
    )
    done = dict(conn.execute("SELECT name, sha256 FROM schema_migrations").fetchall())
    applied = []
    for path in sorted(p for p in SQL_DIR.glob("*.sql") if _NAME.match(p.name)):
        body = path.read_text(encoding="utf-8")
        digest = hashlib.sha256(body.encode()).hexdigest()
        if path.name in done:
            if done[path.name] != digest:
                log.warning(
                    "%s changed after it was applied; write a new migration instead", path.name
                )
            continue
        with conn.transaction():
            conn.execute(body)
            conn.execute(
                "INSERT INTO schema_migrations (name, sha256) VALUES (%s, %s)",
                (path.name, digest),
            )
        log.info("applied %s", path.name)
        applied.append(path.name)
    return applied


ROLES_DIR = SQL_DIR / "roles"


def apply_roles(conn) -> list[str]:
    """Apply sql/roles/*.sql (idempotent: create-if-missing + grants)."""
    done = []
    for path in sorted(ROLES_DIR.glob("*.sql")):
        with conn.transaction():
            conn.execute(path.read_text(encoding="utf-8"))
        log.info("applied roles/%s", path.name)
        done.append(path.name)
    return done


def enable_login(conn, role: str) -> None:
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", role):
        raise ValueError(f"bad role name {role!r}")
    conn.execute(sql.SQL("ALTER ROLE {} LOGIN").format(sql.Identifier(role)))
    log.info("role %s can log in", role)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="agents.migrate")
    ap.add_argument("--roles", action="store_true", help="also apply sql/roles/*.sql")
    ap.add_argument("--enable-login", metavar="ROLE", help="only run ALTER ROLE ... LOGIN")
    args = ap.parse_args(argv)
    url = database_url(MIGRATE_URL_VARS)
    if "-pooler." in url:
        raise RuntimeError("run migrations over a direct Neon connection, not a -pooler one")
    with connect(url) as conn:
        if args.enable_login:
            enable_login(conn, args.enable_login)
            return EXIT_OK
        applied = migrate(conn)
        log.info("%d migration(s) applied", len(applied))
        if args.roles:
            apply_roles(conn)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
