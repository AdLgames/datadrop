import copy
import datetime as dt

import pytest

from agents import fidra_tfa_seed as ft
from agents import la_boundaries
from agents._common import Http, LocalStore, load_config, sha256_file

from .conftest import FIXTURES
from .test_la_boundaries import SCOPE, _mock_layer

# Pages of the Stanforth et al. (2026) SI (doi:10.1039/d6em00715e, CC BY): field blanks
# (Table S1), the Table S3 caption, Northern Ireland, Glasgow (wrapped "Kilmarnock
# Water"), West Yorkshire, York, the Table S4 caption and Table S7 (sample ids after
# the table). 65 of the 214 samples.
PDF = FIXTURES / "fidra_tfa" / "stanforth2026_si_subset.pdf"
SHA = sha256_file(PDF)[0]
BASE = load_config("fidra_tfa")


def _cfg(**over):
    cfg = copy.deepcopy(BASE)
    cfg.update({"expected_sha256": SHA, "expected_rows": 65, **over})
    return cfg


def _parsed():
    return ft.parse_rows(
        ft.table_lines(PDF, BASE["table_start"], BASE["table_end"]), BASE["regions"]
    )


# --------------------------------------------------------------------------- parse


def test_parse_fixture_table_only():
    rows = _parsed()
    ft.validate(rows, 65)
    ids = {r["sample_id"] for r in rows}
    assert not any(i.endswith("_FB") for i in ids)  # Table S1 field blanks are not samples
    assert {r["region"] for r in rows} == {
        "Northern Ireland", "Yorkshire", "Northeast Scotland", "Central Scotland",
        "Southwest Scotland",
    }  # fmt: skip
    by_id = {r["sample_id"]: r for r in rows}
    assert by_id["UK_NI_SU_1"] == {
        "sample_id": "UK_NI_SU_1", "lat": 54.34796, "lon": -6.412578, "river": "River Cusher",
        "region": "Northern Ireland", "season": "Summer", "conc": "<LOD", "imputed": 9.61,
        "discharge": 1.66,
    }  # fmt: skip
    assert by_id["UK_NI_SU_5"]["discharge"] is None  # "–": no plausible discharge
    assert by_id["UK_WY_AU_2"]["conc"] == "2,830"
    # wrapped cells continue the river name
    assert by_id["UK_Y_SP_11"]["river"] == "River Derwent York"
    assert any(r["river"] == "Kilmarnock Water" for r in rows)
    assert sum(r["conc"] == "<LOD" for r in rows) == 9


def test_parse_errors():
    with pytest.raises(ft.ParseError, match="unknown region"):
        ft.parse_rows(["UK_X_SU_1 54.1 -1.1 River X Atlantis Summer 10 10 1.0"], BASE["regions"])
    with pytest.raises(ft.ParseError, match="unparsed sample row"):
        ft.parse_rows(["UK_Y_SU_1 54.1 -1.1 River Foss"], BASE["regions"])
    with pytest.raises(ft.ParseError, match="not found"):
        ft.table_lines(PDF, "Table S99:", "Table S4:")


def test_validate_catches_bad_tables():
    rows = _parsed()
    with pytest.raises(ft.ParseError, match="expected 214"):
        ft.validate(rows, 214)
    with pytest.raises(ft.ParseError, match="duplicate"):
        ft.validate(rows + rows[:1], None)
    moved = copy.deepcopy(rows)
    moved[0]["lat"] += 0.1  # UK_NI_SU_1 away from UK_NI_AU_1 etc.
    with pytest.raises(ft.ParseError, match="more than one position"):
        ft.validate(moved, None)
    far = copy.deepcopy(rows[:1])
    far[0]["lat"] = 40.0
    with pytest.raises(ft.ParseError, match="outside the UK"):
        ft.validate(far, None)


def test_site_code():
    assert ft.site_code("UK_Y_SU_10") == "UK_Y_10"
    assert ft.site_code("UKS_G_A_1") == "UKS_G_1"
    with pytest.raises(ft.ParseError):
        ft.site_code("UK_Y_10")


# --------------------------------------------------------------------------- transform


def test_transform_values_dates_and_lod():
    rows = {r["source_record_id"]: r for r in ft.transform(_parsed(), _cfg())}
    lod = rows["UK_NI_SU_1"]
    assert lod["is_below_lod"] is True
    assert lod["result_value"] is None and lod["value_ng_l"] == 37.4
    assert lod["attrs"]["imputed_ng_l"] == 9.61 and lod["attrs"]["result_reported"] == "<LOD"
    hit = rows["UK_WY_AU_2"]
    assert hit["result_value"] == hit["value_ng_l"] == 2830.0 and not hit["is_below_lod"]
    assert "imputed_ng_l" not in hit["attrs"]
    assert hit["sampled_at"] == dt.datetime(2022, 10, 1, tzinfo=dt.UTC)
    assert hit["attrs"]["sampled_at_precision"] == "month"
    assert rows["UK_WY_WI_1"]["sampled_at"] == dt.datetime(2023, 1, 1, tzinfo=dt.UTC)
    assert rows["UK_Y_SP_9"]["sampled_at"] == dt.datetime(2023, 4, 1, tzinfo=dt.UTC)
    york = rows["UK_Y_SP_11"]
    assert york["site_name"] == "River Derwent" and york["site_code"] == "UK_Y_11"
    assert york["attrs"]["river_name_reported"] == "River Derwent York"
    assert {r["determinand"] for r in rows.values()} == {"TFA"}
    assert {r["determinand_code"] for r in rows.values()} == {"2872"}
    assert {r["unit"] for r in rows.values()} == {"ng/L"}
    assert {r["medium"] for r in rows.values()} == {"river"}
    # quantified but under the LOQ (74.9 ng/L) is flagged, the rest is not
    for r in rows.values():
        if not r["is_below_lod"]:
            assert r["attrs"].get("below_loq", False) == (r["value_ng_l"] < 74.9)


def test_transform_medium_override_and_stable_hash():
    row = {
        "sample_id": "UK_W_SU_1", "lat": 51.46, "lon": -3.17, "river": "Cardiff Bay Wetlands",
        "region": "South Wales", "season": "Summer", "conc": "120", "imputed": 120.0,
        "discharge": None,
    }  # fmt: skip
    (a,) = ft.transform([row], _cfg())
    (b,) = ft.transform([copy.deepcopy(row)], _cfg())
    assert a["medium"] == "wetland"
    assert a["content_hash"] == b["content_hash"]
    assert "modelled_discharge_m3_s" not in a["attrs"]


# --------------------------------------------------------------------------- store


def test_local_store_list_and_get(tmp_path):
    store = LocalStore(tmp_path / "r2")
    store.put_file(PDF, "seed/fidra_tfa/si.pdf")
    store.put_file(PDF, "seed/other/x.pdf")
    assert store.list_keys("seed/fidra_tfa/") == ["seed/fidra_tfa/si.pdf"]
    assert store.list_keys("nothing/") == []
    out = store.get_file("seed/fidra_tfa/si.pdf", tmp_path / "copy.pdf")
    assert sha256_file(out)[0] == SHA


# --------------------------------------------------------------------------- DB runs


def _load_scope(conn, tmp_path):
    import respx

    with respx.mock:
        _mock_layer()
        la_boundaries.run(
            SCOPE, http=Http(polite_delay_s=0), store=LocalStore(tmp_path / "b"), conn=conn
        )


def _seeded_store(tmp_path):
    store = LocalStore(tmp_path / "r2")
    store.put_file(PDF, "seed/fidra_tfa/stanforth2026_si.pdf")
    return store


def _samples(conn):
    return dict(
        conn.execute(
            "SELECT source_record_id, content_hash FROM water_samples WHERE source_id = 'fidra_tfa'"
        ).fetchall()
    )


@pytest.mark.db
def test_seed_twice_is_idempotent_and_scoped(conn, tmp_path):
    _load_scope(conn, tmp_path)
    store = _seeded_store(tmp_path)
    assert ft.run(scope=SCOPE, store=store, conn=conn, cfg=_cfg()) == 0
    first = _samples(conn)
    assert ft.run(scope=SCOPE, store=store, conn=conn, cfg=_cfg()) == 0
    assert _samples(conn) == first
    # York + Hull (+5 km): the York-campaign Foss and Ouse sites, nothing from
    # Leeds/Kirklees, Scotland or Northern Ireland
    assert first and all(k.startswith("UK_Y_") for k in first)
    sites = {
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT site_name FROM water_samples WHERE source_id = 'fidra_tfa'"
        )
    }
    assert sites <= {"River Foss", "River Ouse", "River Derwent"} and "River Foss" in sites
    written = [
        w
        for (w,) in conn.execute(
            "SELECT rows_written FROM ingestion_runs WHERE job_key = 'fidra_tfa_seed' "
            "ORDER BY run_id"
        )
    ]
    assert written == [len(first), 0]
    srid, n_pts, lod = conn.execute(
        "SELECT max(ST_SRID(geom)), count(*) FILTER (WHERE GeometryType(geom) = 'POINT'), "
        "count(*) FILTER (WHERE is_below_lod AND value_ng_l = 37.4 AND result_value IS NULL) "
        "FROM water_samples"
    ).fetchone()
    assert srid == 4326 and n_pts == len(first)
    assert (
        conn.execute("SELECT count(*) FROM water_samples WHERE is_below_lod").fetchone()[0] == lod
    )
    kinds = conn.execute(
        "SELECT kind, count(*) FROM raw_objects WHERE source_id = 'fidra_tfa' GROUP BY 1"
    ).fetchall()
    assert kinds == [("seed_pdf", 1)]


@pytest.mark.db
def test_local_file_without_store(conn, tmp_path):
    _load_scope(conn, tmp_path)
    assert ft.run(PDF, scope=SCOPE, store=None, conn=conn, cfg=_cfg()) == 0
    assert _samples(conn)
    assert (
        conn.execute("SELECT count(*) FROM raw_objects WHERE source_id = 'fidra_tfa'").fetchone()[0]
        == 0
    )


@pytest.mark.db
def test_unpinned_file_is_refused(conn, tmp_path):
    _load_scope(conn, tmp_path)
    store = _seeded_store(tmp_path)
    with pytest.raises(RuntimeError, match="not the pinned file"):
        ft.run(scope=SCOPE, store=store, conn=conn, cfg=_cfg(expected_sha256="0" * 64))
    assert not _samples(conn)
    status, detail = conn.execute(
        "SELECT status, detail FROM ingestion_runs WHERE job_key = 'fidra_tfa_seed'"
    ).fetchone()
    assert status == "error" and "expected_sha256" in detail["error"]


@pytest.mark.db
def test_missing_seed_names_the_prefix(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with pytest.raises(RuntimeError, match="seed/fidra_tfa/"):
        ft.run(scope=SCOPE, store=LocalStore(tmp_path / "empty"), conn=conn, cfg=_cfg())


@pytest.mark.db
def test_row_count_change_fails_the_run(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with pytest.raises(ft.ParseError, match="expected 214"):
        ft.run(PDF, scope=SCOPE, store=None, conn=conn, cfg=_cfg(expected_rows=214))
    assert not _samples(conn)
