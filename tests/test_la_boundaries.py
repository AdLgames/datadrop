import json

import httpx
import pytest
import respx

from agents import la_boundaries
from agents._common import Http, LocalStore, Scope, load_config

from .conftest import FIXTURES

GEOJSON = json.loads((FIXTURES / "ons_lad_query_york_hull.geojson").read_text())
COUNT = json.loads((FIXTURES / "ons_lad_count_york_hull.json").read_text())
CFG = load_config("scope")["boundaries"]
SCOPE = Scope(name="pilot", lad_codes=["E06000010", "E06000014"], buffer_m=5000)


def test_transform_fixture():
    rows = [la_boundaries.transform(f, CFG, "ons_lad_2026") for f in GEOJSON["features"]]
    assert [r["lad_code"] for r in rows] == ["E06000010", "E06000014"]
    assert rows[1]["name"] == "York"
    assert json.loads(rows[1]["geom"])["type"] in ("Polygon", "MultiPolygon")
    again = [la_boundaries.transform(f, CFG, "ons_lad_2026") for f in GEOJSON["features"]]
    assert [r["content_hash"] for r in rows] == [r["content_hash"] for r in again]


def _mock_layer():
    def handler(request):
        if request.url.params.get("returnCountOnly") == "true":
            return httpx.Response(200, json=COUNT)
        assert request.url.params["f"] == "geojson"
        assert request.url.params["outSR"] == "4326"
        return httpx.Response(200, json=GEOJSON)

    respx.get(url__startswith=CFG["layer_url"]).mock(side_effect=handler)


@pytest.mark.db
@respx.mock
def test_run_twice_is_idempotent_and_builds_scope(conn, tmp_path):
    _mock_layer()
    store = LocalStore(tmp_path / "r2")
    http = Http(polite_delay_s=0, sleep=lambda s: None)
    assert la_boundaries.run(SCOPE, http=http, store=store, conn=conn) == 0
    first = conn.execute(
        "SELECT lad_code, content_hash, first_seen_at FROM admin_areas ORDER BY 1"
    ).fetchall()
    assert la_boundaries.run(SCOPE, http=http, store=store, conn=conn) == 0
    second = conn.execute(
        "SELECT lad_code, content_hash, first_seen_at FROM admin_areas ORDER BY 1"
    ).fetchall()
    assert first == second and len(first) == 2
    assert conn.execute("SELECT count(*) FROM raw_objects").fetchone()[0] == 1
    written = [
        r[0]
        for r in conn.execute("SELECT rows_written FROM ingestion_runs ORDER BY run_id").fetchall()
    ]
    assert written == [2, 0]

    valid, srid, area_km2, codes = conn.execute(
        "SELECT ST_IsValid(geom_27700), ST_SRID(geom_27700), ST_Area(geom_27700)/1e6, lad_codes "
        "FROM scope_areas WHERE scope='pilot'"
    ).fetchone()
    assert valid and srid == 27700 and codes == ["E06000010", "E06000014"]
    raw_area = conn.execute("SELECT sum(ST_Area(geom_27700))/1e6 FROM admin_areas").fetchone()[0]
    assert area_km2 > raw_area + 500  # the 5 km buffer adds a lot of area

    # York city centre is inside the scope's bbox and polygon
    minx, miny, maxx, maxy = SCOPE.bbox_27700(conn)
    assert minx < 460000 < maxx and miny < 452000 < maxy
    assert conn.execute(
        "SELECT ST_Intersects(geom_27700, ST_SetSRID(ST_MakePoint(460300, 451800), 27700)) "
        "FROM scope_areas"
    ).fetchone()[0]


@pytest.mark.db
@respx.mock
def test_missing_lad_code_fails_loudly(conn, tmp_path):
    _mock_layer()
    bad = Scope(name="pilot", lad_codes=["E06000010", "E06000014", "E08000016"])
    with pytest.raises(RuntimeError, match="E08000016|reports"):
        la_boundaries.run(bad, http=Http(polite_delay_s=0), store=LocalStore(tmp_path), conn=conn)
    assert conn.execute("SELECT status FROM ingestion_runs").fetchone()[0] == "error"


@pytest.mark.db
def test_clip_gdf(conn, tmp_path):
    import geopandas as gpd
    from shapely.geometry import Point

    with respx.mock:
        _mock_layer()
        la_boundaries.run(SCOPE, http=Http(polite_delay_s=0), store=LocalStore(tmp_path), conn=conn)
    gdf = gpd.GeoDataFrame(
        {"n": ["york", "london"]},
        geometry=[Point(460300, 451800), Point(530000, 180000)],
        crs=27700,
    )
    assert list(SCOPE.clip_gdf(gdf, conn)["n"]) == ["york"]
