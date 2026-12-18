"""Shared fixtures.

DB tests need TEST_DATABASE_URL pointing at a PostGIS server where the user may
CREATE DATABASE (CI uses a postgis service container). A throwaway database is
created for the session and dropped afterwards; tables are truncated per test.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import conninfo, sql

from agents import migrate

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def db_url():
    admin = os.environ.get("TEST_DATABASE_URL")
    if not admin:
        pytest.skip("TEST_DATABASE_URL not set")
    name = f"pfas_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = conninfo.make_conninfo(admin, dbname=name)
    with psycopg.connect(url, autocommit=True) as c:
        migrate.migrate(c)
    yield url
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def conn(db_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_url)
    with psycopg.connect(db_url, autocommit=True) as c:
        tables = [
            r[0]
            for r in c.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                "AND tablename NOT IN ('spatial_ref_sys', 'schema_migrations')"
            ).fetchall()
        ]
        c.execute(
            sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(
                sql.SQL(", ").join(sql.Identifier(t) for t in tables)
            )
        )
        yield c


@pytest.fixture(autouse=True)
def _no_github(monkeypatch):
    for k in ("GH_TOKEN", "GITHUB_TOKEN", "GITHUB_REPOSITORY", "DEADLINE_MIN", "RUN_SCOPE"):
        monkeypatch.delenv(k, raising=False)


class FakeClock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@pytest.fixture
def clock():
    return FakeClock()
