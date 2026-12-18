"""Apply sql/NNN_*.sql in order, once each, recorded in schema_migrations.

Run with an owner-level, direct (non -pooler) connection string: MIGRATE_DATABASE_URL,
else DATABASE_URL_UNPOOLED (from `neon deploy` / .env.local), else DATABASE_URL.
The ingest role used by agents should not be able to create tables.
"""

from __future__ import annotations

import hashlib
import logging
import re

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


def main() -> int:
    url = database_url(MIGRATE_URL_VARS)
    if "-pooler." in url:
        raise RuntimeError("run migrations over a direct Neon connection, not a -pooler one")
    with connect(url) as conn:
        applied = migrate(conn)
    log.info("%d migration(s) applied", len(applied))
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
