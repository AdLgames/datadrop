import copy
import hashlib
import json

import httpx
import pytest
import respx
import shapely

from agents import receptor_zones as rz
from agents._common import Http, LocalStore, gpkg_path_in_zip, load_config

from .conftest import FIXTURES
from .test_la_boundaries import SCOPE, _mock_layer

D = FIXTURES / "receptors"
CFG = load_config("receptors")
POLY = ["spz", "wfd_river", "wfd_gw", "op_catchment"]
ZIPS = {
    "spz": D / "Source_Protection_Zones_Merged.gpkg.zip",
    "wfd_river": D
    / "WFD_River_Water_Body_Catchments_Cycle_4_Classification_2025_Full_Resolution.gpkg.zip",
    "wfd_gw": D / "WFD_Groundwater_Bodies_Cycle_4_Classification_2025_Full_Resolution.gpkg.zip",
    "op_catchment": D / "WFD_Surface_Water_Operational_Catchments_Cycle_4.gpkg.zip",
    "rivers": D / "oprvrs_gpkg_gb.zip",
}
CKAN = {n: json.loads((D / f"ckan_{n}.json").read_text()) for n in POLY}
OS_LIST = json.loads((D / "os_downloads_openrivers.json").read_text())


def _gdf(name):
    import pyogrio

    member = CFG["rivers"]["gpkg_member"] if name == "rivers" else None
    layer = CFG["rivers"]["layer"] if name == "rivers" else None
    return pyogrio.read_dataframe(gpkg_path_in_zip(ZIPS[name], member), layer=layer)


# --------------------------------------------------------------------------- unit


def test_jobs_skip_disabled_aquifer_layers():
    assert rz.jobs(CFG) == ["spz", "wfd_river", "wfd_gw", "op_catchment", "rivers"]


def test_spz_rows_have_derived_ids_and_zone_types():
    gdf = _gdf("spz")
    rows, originals = rz.polygon_rows(gdf, CFG["layers"]["spz"], 5)
    assert len(gdf) == 17 and len(rows) == 16  # the exact duplicate collapses
    assert {r["zone_type"] for r in rows} <= {
        "spz1",
        "spz2",
        "spz3",
        "spz4",
        "spz1c",
        "spz2c",
        "spz3c",
    }
    for r in rows:
        assert r["source_record_id"].startswith(r["zone_type"] + ":")
        assert r["name"] is None and r["attrs"]["spz_number"]
        assert shapely.from_wkb(r["geom"]).is_valid
    assert len(originals) == 16 and originals.crs.to_epsg() == 27700
    again, _ = rz.polygon_rows(gdf, CFG["layers"]["spz"], 5)
    assert [r["source_record_id"] for r in again] == [r["source_record_id"] for r in rows]
    assert [r["content_hash"] for r in again] == [r["content_hash"] for r in rows]


def test_wfd_rows_use_water_body_ids():
    rows, _ = rz.polygon_rows(_gdf("wfd_river"), CFG["layers"]["wfd_river"], 5)
    assert len(rows) == 6
    r = rows[0]
    assert r["source_record_id"].startswith("GB1") and r["zone_type"] == "wfd_river"
    assert r["name"] and r["attrs"]["river_basin_district"] and r["attrs"]["opcat_id"]
    assert "export_date" not in json.dumps(r["attrs"])  # changes every export
    gw, _ = rz.polygon_rows(_gdf("wfd_gw"), CFG["layers"]["wfd_gw"], 5)
    assert all(r["source_record_id"].startswith("GB4") for r in gw)
    oc, _ = rz.polygon_rows(_gdf("op_catchment"), CFG["layers"]["op_catchment"], 5)
    assert all(r["source_record_id"].isdigit() and r["name"] for r in oc)


def test_simplify_5m_reduces_vertices_and_keeps_shape():
    gdf = _gdf("wfd_river")
    rows, originals = rz.polygon_rows(gdf, CFG["layers"]["wfd_river"], 50)
    for r in rows:
        simple = shapely.from_wkb(r["geom_27700"])
        orig = originals.set_index("source_record_id").geometry[r["source_record_id"]]
        assert shapely.get_num_coordinates(simple) <= shapely.get_num_coordinates(orig)
        assert simple.is_valid
        assert abs(simple.area - orig.area) / orig.area < 0.02
        assert simple.hausdorff_distance(orig) <= 50.0001


def test_hash_ignores_simplify_tolerance():
    gdf = _gdf("op_catchment")
    a, _ = rz.polygon_rows(gdf, CFG["layers"]["op_catchment"], 5)
    b, _ = rz.polygon_rows(gdf, CFG["layers"]["op_catchment"], 10)
    assert [r["content_hash"] for r in a] == [r["content_hash"] for r in b]


def test_river_rows_point_downstream():
    gdf = _gdf("rivers")
    rows = {r["edge_id"]: r for r in rz.river_rows(gdf, CFG["rivers"])}
    assert len(rows) == len(gdf) == 26
    flipped = gdf[gdf.flow_direction == "in opposite direction"].iloc[0]
    r = rows[flipped.id]
    # stored downstream: from = the published end node, geometry reversed back
    assert r["from_node"] == flipped.end_node and r["to_node"] == flipped.start_node
    assert r["flow_dir"] == "in opposite direction"
    g = shapely.from_wkb(r["geom"])
    assert g.coords[0] == flipped.geometry.coords[-1]
    normal = gdf[gdf.flow_direction == "in direction"].iloc[0]
    assert rows[normal.id]["from_node"] == normal.start_node
    assert {r["form"] for r in rows.values()} <= {"inlandRiver", "lake", "tidalRiver", "canal"}


def test_geoparquet_is_deterministic(tmp_path):
    _, originals = rz.polygon_rows(_gdf("spz"), CFG["layers"]["spz"], 5)
    a = rz.write_geoparquet(originals, tmp_path / "a.parquet").read_bytes()
    b = rz.write_geoparquet(originals.sample(frac=1, random_state=1), tmp_path / "b.parquet")
    assert hashlib.sha256(a).hexdigest() == hashlib.sha256(b.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- DB runs


def _load_scope(conn, tmp_path):
    with respx.mock:
        _mock_layer()
        from agents import la_boundaries

        la_boundaries.run(
            SCOPE, http=Http(polite_delay_s=0), store=LocalStore(tmp_path / "b"), conn=conn
        )


def _os_listing(zip_path):
    listing = copy.deepcopy(OS_LIST)
    for f in listing:
        if f["format"] == "GeoPackage":
            f["md5"] = hashlib.md5(zip_path.read_bytes(), usedforsecurity=False).hexdigest()
    return listing


def _mock_sources(zips=None, ckan=None):
    zips = {**ZIPS, **(zips or {})}
    ckan = {**CKAN, **(ckan or {})}
    for n in POLY:
        respx.get(CFG["ckan_api"], params={"id": CFG["layers"][n]["ckan_package"]}).mock(
            return_value=httpx.Response(200, json=ckan[n])
        )
        res = next(r for r in ckan[n]["result"]["resources"] if r["name"].endswith(".gpkg.zip"))
        respx.get(res["url"]).mock(return_value=httpx.Response(200, content=zips[n].read_bytes()))
    # the file URL shares the listing's path, so register it first (respx: first match)
    gpkg = next(f for f in OS_LIST if f["format"] == "GeoPackage")
    respx.get(gpkg["url"]).mock(
        return_value=httpx.Response(200, content=zips["rivers"].read_bytes())
    )
    respx.get(f"{CFG['os_downloads_api']}/products/OpenRivers/downloads").mock(
        return_value=httpx.Response(200, json=_os_listing(zips["rivers"]))
    )


def _http(source_id):
    return Http(source_id, polite_delay_s=0, sleep=lambda s: None)


def _zones(conn):
    return dict(
        conn.execute(
            "SELECT source_id || '|' || source_record_id, content_hash FROM receptor_zones"
        ).fetchall()
    )


def _edges(conn):
    return dict(conn.execute("SELECT edge_id, content_hash FROM river_network").fetchall())


@pytest.mark.db
def test_run_twice_is_idempotent_and_clipped(conn, tmp_path):
    _load_scope(conn, tmp_path)
    store = LocalStore(tmp_path / "r2")
    with respx.mock:
        _mock_sources()
        assert rz.run(scope=SCOPE, http_factory=_http, store=store, conn=conn) == 0
        zones, edges = _zones(conn), _edges(conn)
        assert rz.run(scope=SCOPE, http_factory=_http, store=store, conn=conn) == 0
    assert _zones(conn) == zones and _edges(conn) == edges
    counts = dict(
        conn.execute("SELECT zone_type LIKE 'spz%', count(*) FROM receptor_zones GROUP BY 1")
    )
    # far-away features are clipped out; the SPZ duplicate collapses
    assert counts[True] == 14
    by_type = dict(conn.execute("SELECT zone_type, count(*) FROM receptor_zones GROUP BY 1"))
    assert by_type["wfd_river"] == 5 and by_type["wfd_gw"] == 3 and by_type["op_catchment"] == 3
    assert len(edges) == 23
    written = conn.execute(
        "SELECT job_key, rows_written FROM ingestion_runs WHERE job_key LIKE 'receptor%' "
        "ORDER BY run_id"
    ).fetchall()
    assert [w for _, w in written[5:]] == [0, 0, 0, 0, 0]
    valid, types, srid = conn.execute(
        "SELECT bool_and(ST_IsValid(geom_27700)), array_agg(DISTINCT GeometryType(geom)), "
        "max(ST_SRID(geom)) FROM receptor_zones"
    ).fetchone()
    assert valid and types == ["MULTIPOLYGON"] and srid == 4326
    # raw ZIPs + GeoParquet originals archived once each
    kinds = dict(
        conn.execute("SELECT kind, count(*) FROM raw_objects WHERE kind <> 'boundary' GROUP BY 1")
    )
    assert kinds == {"receptor_gpkg": 4, "geoparquet_original": 4, "river_gpkg": 1}
    # every downstream edge chain is walkable: to_node of one is from_node of another
    joins = conn.execute(
        "SELECT count(*) FROM river_network a JOIN river_network b ON a.to_node = b.from_node"
    ).fetchone()[0]
    assert joins > 10


@pytest.mark.db
def test_vanished_features_are_pruned(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock:
        _mock_sources()
        rz.run(["wfd_river"], scope=SCOPE, http_factory=_http, store=None, conn=conn)
    before = _zones(conn)
    assert len(before) == 5
    # a new file with one water body missing (still >= 70 % of the last snapshot)
    import pyogrio

    gdf = _gdf("wfd_river")
    keep = gdf[gdf.water_body_id != sorted(gdf.water_body_id)[0]]
    gpkg = tmp_path / ZIPS["wfd_river"].name.removesuffix(".zip")
    pyogrio.write_dataframe(keep, gpkg, layer="WFD_River_Water_Body_Catchments", driver="GPKG")
    import zipfile

    z = tmp_path / ZIPS["wfd_river"].name
    with zipfile.ZipFile(z, "w") as zf:
        zf.write(gpkg, gpkg.name)
    with respx.mock:
        _mock_sources(zips={"wfd_river": z})
        rz.run(["wfd_river"], scope=SCOPE, http_factory=_http, store=None, conn=conn)
    after = _zones(conn)
    assert len(after) == 4 and set(after) < set(before)
    detail = conn.execute(
        "SELECT detail FROM ingestion_runs WHERE job_key = 'receptor_zones:wfd_river' "
        "ORDER BY run_id DESC LIMIT 1"
    ).fetchone()[0]
    assert detail["pruned"] == 1


@pytest.mark.db
def test_prune_skipped_when_snapshot_collapses(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock:
        _mock_sources()
        for _ in range(3):  # enough history for the snapshot drift check
            assert rz.run(["spz"], scope=SCOPE, http_factory=_http, store=None, conn=conn) == 0
    import zipfile

    import pyogrio

    gdf = _gdf("spz").head(3)  # 3 of 14 in scope: a broken file, not real change
    gpkg = tmp_path / "Source_Protection_Zones_Merged.gpkg"
    pyogrio.write_dataframe(gdf, gpkg, layer="Source_Protection_Zones_Merged", driver="GPKG")
    z = tmp_path / ZIPS["spz"].name
    with zipfile.ZipFile(z, "w") as zf:
        zf.write(gpkg, gpkg.name)
    with respx.mock:
        _mock_sources(zips={"spz": z})
        code = rz.run(["spz"], scope=SCOPE, http_factory=_http, store=None, conn=conn)
    assert code == 2  # drift warning: 3 rows vs a median of 14
    assert conn.execute("SELECT count(*) FROM receptor_zones").fetchone()[0] == 14
    status, detail = conn.execute(
        "SELECT status, detail FROM ingestion_runs ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    assert status == "drift_warn" and "prune_skipped" in detail


@pytest.mark.db
def test_rivers_resume_after_deadline(conn, tmp_path, clock, monkeypatch):
    _load_scope(conn, tmp_path)
    cfg = copy.deepcopy(CFG)
    cfg["batch_size"] = 2  # rivers use 4x -> 8 links per batch
    seen: list[str] = []
    import agents._common as common

    real = common.upsert_rows

    def tracking(cur, table, rows, **kw):
        seen.extend(r["edge_id"] for r in rows)
        clock.advance(40)
        return real(cur, table, rows, **kw)

    monkeypatch.setattr(common, "upsert_rows", tracking)
    with respx.mock:
        _mock_sources()
        with _http("os_open_rivers") as http:
            rz.run_rivers(scope=SCOPE, cfg=cfg, http=http, conn=conn, deadline_min=1, clock=clock)
        assert conn.execute("SELECT count(*) FROM river_network").fetchone()[0] == 16
        assert (
            conn.execute(
                "SELECT status FROM ingestion_runs WHERE job_key='receptor_zones:rivers'"
            ).fetchone()[0]
            == "partial"
        )
        with _http("os_open_rivers") as http:
            assert rz.run_rivers(scope=SCOPE, cfg=cfg, http=http, conn=conn) == 0
    assert len(seen) == 23 and len(set(seen)) == 23 and seen == sorted(seen)
    last = conn.execute(
        "SELECT status, rows_seen, detail FROM ingestion_runs ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    assert last[0] == "ok" and last[1] == 23 and last[2]["pruned"] == 0


@pytest.mark.db
def test_md5_mismatch_fails_rivers_only(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock:
        _mock_sources()
        bad = _os_listing(ZIPS["rivers"])
        for f in bad:
            f["md5"] = "0" * 32
        respx.get(f"{CFG['os_downloads_api']}/products/OpenRivers/downloads").mock(
            return_value=httpx.Response(200, json=bad)
        )
        code = rz.run(["spz", "rivers"], scope=SCOPE, http_factory=_http, store=None, conn=conn)
    assert code == 1
    status = dict(
        conn.execute(
            "SELECT job_key, status FROM ingestion_runs WHERE job_key LIKE 'receptor%'"
        ).fetchall()
    )
    assert status == {"receptor_zones:spz": "ok", "receptor_zones:rivers": "error"}
