import copy
import json

import httpx
import pyogrio
import pytest
import respx
import shapely
from shapely.geometry import Polygon

from agents import ea_landfills as lf
from agents import la_boundaries
from agents._common import Http, LocalStore, load_config

from .conftest import FIXTURES
from .test_la_boundaries import SCOPE, _mock_layer

CFG = load_config("landfills")
HIST_ZIP = FIXTURES / "Historic_Landfill_Sites.gpkg.zip"
PERM_ZIP = FIXTURES / "Permitted_Waste_Sites_Authorised_Landfill_Site_Boundaries.gpkg.zip"
CKAN = {
    "historic": json.loads((FIXTURES / "ckan_package_show_historic_landfill.json").read_text()),
    "permitted": json.loads((FIXTURES / "ckan_package_show_authorised_landfill.json").read_text()),
}
ZIPS = {"historic": HIST_ZIP, "permitted": PERM_ZIP}


def _gdf(layer):
    return lf.read_layer(lf.gpkg_path_in_zip(ZIPS[layer]), None)


def _rows(layer):
    return {r["source_record_id"]: r for r in lf.build_rows(_gdf(layer), CFG["layers"][layer])}


# --------------------------------------------------------------------------- unit


def test_resolve_download_from_ckan_fixture():
    class FakeHttp:
        def get_json(self, url, params):
            assert params["id"] == CFG["layers"]["historic"]["ckan_package"]
            return CKAN["historic"]

    url, name = lf.resolve_download(FakeHttp(), CFG["ckan_api"], CFG["layers"]["historic"])
    assert name == "Historic_Landfill_Sites.gpkg.zip"
    assert url.startswith("https://environment.data.gov.uk/api/file/download?fileDataSetId=")
    assert url.endswith("fileName=Historic_Landfill_Sites.gpkg.zip")


def test_resolve_download_missing_resource():
    data = copy.deepcopy(CKAN["permitted"])
    data["result"]["resources"] = [r for r in data["result"]["resources"] if "gpkg" not in r["url"]]

    class FakeHttp:
        def get_json(self, url, params):
            return data

    with pytest.raises(RuntimeError, match="no \\*.gpkg.zip resource"):
        lf.resolve_download(FakeHttp(), CFG["ckan_api"], CFG["layers"]["permitted"])


def test_polygonal_makes_invalid_geometry_valid():
    bowtie = Polygon([(0, 0), (2, 2), (2, 0), (0, 2), (0, 0)])
    assert not bowtie.is_valid
    g = lf.polygonal(bowtie)
    assert g.is_valid and g.geom_type == "MultiPolygon" and g.area == pytest.approx(2.0)
    assert lf.polygonal(None) is None


def test_historic_transform_fixture():
    rows = _rows("historic")
    assert len(rows) == 29
    r = rows["EAHLD05033"]
    assert r["category"] == "landfill" and r["subcategory"] == "historic_landfill"
    assert r["status"] == "historic" and r["evidence_type"] == "co_location"
    assert r["operator"] == "Humberside County Council" and r["name"] == "Church Road"
    assert r["location_confidence"] == "exact"
    # the invalid bow-tie test feature is repaired
    test = rows["EAHLDTEST1"]
    assert shapely.from_wkb(test["geom"]).is_valid
    assert {"inert", "special"} <= set(test["attrs"]["waste_types"])


def test_historic_dates_and_flags():
    gdf = _gdf("historic")
    src = gdf[gdf.hld_ref == "EAHLD00876"].iloc[0]
    r = _rows("historic")["EAHLD00876"]
    if src.firstinput is not None and str(src.firstinput) != "NaT":
        assert r["attrs"]["first_input"] == str(src.firstinput)[:10]
    assert isinstance(r["attrs"]["waste_types"], list)
    assert all(isinstance(v, (str, int, float, list)) for v in r["attrs"].values())


def test_redaction_drops_people_and_their_site_names():
    for layer in ("historic", "permitted"):
        rows = _rows(layer)
        blob = json.dumps(
            [{k: v for k, v in r.items() if k not in ("geom", "geom_27700")} for r in rows.values()]
        )
        assert "Smith" not in blob and "REDACTED" not in blob  # no person, no address field
        assert "Synthetic Farm Tip" not in blob
    hist = _rows("historic")
    # person as licence holder, company as operator: operator kept, site name dropped
    r = hist["EAHLD01569"]
    assert r["operator"] == "Blyth Tile Man Limited" and r["name"] is None
    assert "licence_holder" not in r["attrs"] and r["attrs"]["site_operator"] == r["operator"]


def test_permitted_transform_fixture():
    rows = _rows("permitted")
    assert len(rows) == 22  # 23 features, one id split in two
    dup = rows["EPR/TEST/DUP"]
    g = shapely.from_wkb(dup["geom"])
    assert g.geom_type == "MultiPolygon" and len(g.geoms) == 2
    assert dup["operator"] == "Example Waste Limited" and dup["status"] == "active"
    r = rows["EA/EPR/BP3890ND"]
    assert r["operator"] == "YORK CITY COUNCIL" and r["status"] == "closed"
    assert r["attrs"]["permit_status"] == "Closure" and r["name"] == "St Nicholas Fields"
    assert rows["EA/EPR/DP3099ZC"]["status"] == "closed"  # Expired
    assert rows["EA/EPR/YP3595NQ"]["operator"] is None


def test_unmapped_status_is_null(caplog):
    layer = CFG["layers"]["permitted"]
    gdf = _gdf("permitted")
    props = gdf.iloc[0].drop(gdf.geometry.name).to_dict()
    props["status"] = "Something New"
    row = lf.transform(props, lf.polygonal(gdf.geometry.iloc[0]), layer)
    assert row["status"] is None and "unmapped status" in caplog.text


def test_hash_is_stable_and_geometry_sensitive():
    a, b = _rows("permitted"), _rows("permitted")
    assert {k: r["content_hash"] for k, r in a.items()} == {
        k: r["content_hash"] for k, r in b.items()
    }
    layer = CFG["layers"]["permitted"]
    gdf = _gdf("permitted")
    props = gdf.iloc[0].drop(gdf.geometry.name).to_dict()
    g = lf.polygonal(gdf.geometry.iloc[0])
    moved = lf.polygonal(shapely.affinity.translate(g, 1, 0))
    assert (
        lf.transform(props, g, layer)["content_hash"]
        != lf.transform(props, moved, layer)["content_hash"]
    )


# --------------------------------------------------------------------------- DB runs


def _load_scope(conn, tmp_path):
    with respx.mock:
        _mock_layer()
        la_boundaries.run(
            SCOPE, http=Http(polite_delay_s=0), store=LocalStore(tmp_path / "b"), conn=conn
        )


def _mock_sources(zips=None):
    zips = zips or ZIPS
    for layer, data in CKAN.items():
        respx.get(CFG["ckan_api"], params={"id": CFG["layers"][layer]["ckan_package"]}).mock(
            return_value=httpx.Response(200, json=data)
        )
        url, _ = lf.resolve_download(
            type("H", (), {"get_json": lambda self, u, params, d=data: d})(),
            CFG["ckan_api"],
            CFG["layers"][layer],
        )
        respx.get(url).mock(return_value=httpx.Response(200, content=zips[layer].read_bytes()))


def _http(source_id):
    return Http(source_id, polite_delay_s=0, sleep=lambda s: None)


def _features(conn):
    return {
        (r[0], r[1]): r[2]
        for r in conn.execute(
            "SELECT source_id, source_record_id, content_hash FROM pfas_features"
        ).fetchall()
    }


@pytest.mark.db
def test_run_twice_is_idempotent_and_clips_to_scope(conn, tmp_path):
    _load_scope(conn, tmp_path)
    store = LocalStore(tmp_path / "r2")
    with respx.mock:
        _mock_sources()
        assert lf.run(scope=SCOPE, http_factory=_http, store=store, conn=conn) == 0
        first = _features(conn)
        assert lf.run(scope=SCOPE, http_factory=_http, store=store, conn=conn) == 0
    assert _features(conn) == first
    by_source = {}
    for sid, _ in first:
        by_source[sid] = by_source.get(sid, 0) + 1
    # 3 far-away features per layer are dropped by the scope clip
    assert by_source == {"ea_historic_landfill": 26, "ea_authorised_landfill": 19}
    assert ("ea_historic_landfill", "EAHLD00381") not in first  # Cambridgeshire
    runs = conn.execute(
        "SELECT job_key, status, rows_seen, rows_written FROM ingestion_runs "
        "WHERE job_key LIKE 'ea_landfills:%' ORDER BY run_id"
    ).fetchall()
    assert runs == [
        ("ea_landfills:historic", "ok", 26, 26),
        ("ea_landfills:permitted", "ok", 19, 19),
        ("ea_landfills:historic", "ok", 26, 0),
        ("ea_landfills:permitted", "ok", 19, 0),
    ]
    raw = conn.execute(
        "SELECT source_id, kind FROM raw_objects WHERE kind = 'landfill_gpkg' ORDER BY 1"
    ).fetchall()
    assert raw == [
        ("ea_authorised_landfill", "landfill_gpkg"),
        ("ea_historic_landfill", "landfill_gpkg"),
    ]
    valid, srid4326, srid27700, types = conn.execute(
        "SELECT bool_and(ST_IsValid(geom_27700)), max(ST_SRID(geom)), max(ST_SRID(geom_27700)), "
        "array_agg(DISTINCT GeometryType(geom)) FROM pfas_features"
    ).fetchone()
    assert valid and srid4326 == 4326 and srid27700 == 27700 and types == ["MULTIPOLYGON"]
    # York city centre is in degrees in geom and metres in geom_27700
    lon, lat = conn.execute(
        "SELECT ST_X(ST_Centroid(geom)), ST_Y(ST_Centroid(geom)) FROM pfas_features "
        "WHERE source_record_id = 'EA/EPR/BP3890ND'"
    ).fetchone()
    assert -1.3 < lon < -0.9 and 53.8 < lat < 54.1
    assert not conn.execute(
        "SELECT count(*) FROM pfas_features "
        "WHERE operator ILIKE '%smith%' OR name ILIKE '%synthetic%'"
    ).fetchone()[0]


@pytest.mark.db
def test_resume_after_deadline_skips_nothing_and_repeats_nothing(
    conn, tmp_path, clock, monkeypatch
):
    _load_scope(conn, tmp_path)
    cfg = copy.deepcopy(CFG)
    cfg["batch_size"] = 5
    seen_ids: list[str] = []
    import agents._common as common

    real = common.upsert_rows

    def tracking(cur, table, rows, **kw):
        seen_ids.extend(r["source_record_id"] for r in rows)
        clock.advance(25)  # each batch "takes" 25 s; deadline 1 min -> 3 batches
        return real(cur, table, rows, **kw)

    monkeypatch.setattr(common, "upsert_rows", tracking)
    with respx.mock:
        _mock_sources()
        with _http("ea_historic_landfill") as http:
            code = lf.run_layer(
                "historic", scope=SCOPE, cfg=cfg, http=http, conn=conn, deadline_min=1, clock=clock
            )
        assert code == 0
        status, seen = conn.execute(
            "SELECT status, rows_seen FROM ingestion_runs WHERE job_key='ea_landfills:historic'"
        ).fetchone()
        assert status == "partial" and seen == 15
        assert len(seen_ids) == 15
        with _http("ea_historic_landfill") as http:
            assert lf.run_layer("historic", scope=SCOPE, cfg=cfg, http=http, conn=conn) == 0
    assert len(seen_ids) == 26 and len(set(seen_ids)) == 26  # nothing skipped or repeated
    assert seen_ids == sorted(seen_ids)
    last = conn.execute(
        "SELECT status, rows_seen FROM ingestion_runs WHERE job_key='ea_landfills:historic' "
        "ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    assert last == ("ok", 26)  # the resumed run counts the whole snapshot
    state = conn.execute(
        "SELECT cursor_val, last_hash FROM sync_state WHERE job_key='ea_landfills:historic'"
    ).fetchone()
    assert state[0] is None and state[1]


@pytest.mark.db
def test_snapshot_drift_warns(conn, tmp_path):
    _load_scope(conn, tmp_path)
    for _ in range(3):
        conn.execute(
            "INSERT INTO ingestion_runs (job_key, status, rows_seen, finished_at) "
            "VALUES ('ea_landfills:permitted', 'ok', 100, now())"
        )
    with respx.mock:
        _mock_sources()
        code = lf.run(["permitted"], scope=SCOPE, http_factory=_http, store=None, conn=conn)
    assert code == 2
    status, detail = conn.execute(
        "SELECT status, detail FROM ingestion_runs ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    assert status == "drift_warn" and detail["median_last"] == 100 and detail["rows_seen"] == 19


@pytest.mark.db
def test_layer_error_fails_run_but_other_layer_runs(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock:
        _mock_sources()
        respx.get(CFG["ckan_api"], params={"id": CFG["layers"]["historic"]["ckan_package"]}).mock(
            return_value=httpx.Response(404)
        )
        code = lf.run(scope=SCOPE, http_factory=_http, store=None, conn=conn)
    assert code == 1
    statuses = dict(
        conn.execute(
            "SELECT job_key, status FROM ingestion_runs WHERE job_key LIKE 'ea_%'"
        ).fetchall()
    )
    assert statuses == {"ea_landfills:historic": "error", "ea_landfills:permitted": "ok"}


def test_fixture_has_no_personal_data():
    """The committed fixtures are scrubbed: only synthetic people and no addresses."""
    for z in ZIPS.values():
        df = pyogrio.read_dataframe(lf.gpkg_path_in_zip(z))
        for col in ("site_add", "licholdadd", "siteopadd", "site_strt", "site_pcode", "site_town"):
            if col in df:
                assert set(df[col].dropna()) <= {"REDACTED"}
