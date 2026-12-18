import pytest

from agents._common import LocalStore, archive_file, content_hash, raw_key, upsert_rows
from agents.migrate import migrate


def _src(conn):
    conn.execute(
        "INSERT INTO sources (source_id, name, licence) VALUES ('s1', 'S1', 'OGL') "
        "ON CONFLICT DO NOTHING"
    )


def _row(rid, name):
    rec = {"source_id": "s1", "source_record_id": rid, "category": "landfill", "name": name}
    return {**rec, "content_hash": content_hash(rec)}


@pytest.mark.db
def test_upsert_skips_unchanged_and_touches_last_seen(conn):
    _src(conn)
    rows = [_row("a", "A"), _row("b", "B")]
    with conn.cursor() as cur:
        assert upsert_rows(cur, "pfas_features", rows) == (2, 0)
        conn.execute("UPDATE pfas_features SET last_seen_at = '2000-01-01'")
        assert upsert_rows(cur, "pfas_features", rows) == (0, 2)
        assert upsert_rows(cur, "pfas_features", [_row("a", "A2"), _row("c", "C")]) == (2, 0)
    got = dict(conn.execute("SELECT source_record_id, name FROM pfas_features").fetchall())
    assert got == {"a": "A2", "b": "B", "c": "C"}
    old = conn.execute(
        "SELECT count(*) FROM pfas_features WHERE last_seen_at < '2001-01-01'"
    ).fetchone()[0]
    assert old == 0
    ids = conn.execute("SELECT count(DISTINCT feature_id) FROM pfas_features").fetchone()[0]
    assert ids == 3


@pytest.mark.db
def test_upsert_with_geometry_expression(conn):
    _src(conn)
    row = _row("g", "G") | {"geom": "POINT(-1.08 53.96)"}
    with conn.cursor() as cur:
        upsert_rows(cur, "pfas_features", [row], sql_exprs={"geom": "ST_GeomFromText(%s, 4326)"})
    assert conn.execute("SELECT ST_AsText(geom) FROM pfas_features").fetchone()[0] == (
        "POINT(-1.08 53.96)"
    )


@pytest.mark.db
def test_archive_dedupes_by_sha(conn, tmp_path):
    _src(conn)
    store = LocalStore(tmp_path / "r2")
    f = tmp_path / "a.zip"
    f.write_bytes(b"hello")
    with conn.cursor() as cur:
        key1, up1 = archive_file(cur, store, source_id="s1", path=f, kind="zip")
        key2, up2 = archive_file(cur, store, source_id="s1", path=f, kind="zip")
        g = tmp_path / "b" / "a.zip"
        g.parent.mkdir()
        g.write_bytes(b"different")
        key3, up3 = archive_file(cur, store, source_id="s1", path=g)
    assert up1 and not up2 and key1 == key2 and up3 and key3 != key1
    assert key1.startswith("raw/s1/") and key1.endswith("/a.zip")
    assert (tmp_path / "r2" / key1).read_bytes() == b"hello"
    assert conn.execute("SELECT count(*) FROM raw_objects").fetchone()[0] == 2


def test_raw_key_format():
    import datetime as dt

    assert (
        raw_key("ea x", "my file?.zip", dt.date(2026, 3, 4)) == "raw/ea x/2026/03/04/my_file_.zip"
    )


@pytest.mark.db
def test_migrate_is_idempotent(conn):
    assert migrate(conn) == []


def test_archive_skip_mode_records_nothing(monkeypatch, tmp_path):
    from agents._common import object_store

    monkeypatch.setenv("ARCHIVE_MODE", "skip")
    monkeypatch.setenv("R2_ENDPOINT", "https://example.invalid")
    store = object_store()
    assert store is None
    f = tmp_path / "x.bin"
    f.write_bytes(b"x")
    assert archive_file(None, store, source_id="s1", path=f) == (None, False)
