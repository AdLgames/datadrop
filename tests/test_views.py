"""Analysis layer (sql/004_views.sql) against a small synthetic world in EPSG:27700.

River: a main channel flowing east along y=500000 from x=400000 to x=420000 in 1 km
edges (n0 -> n1 -> ... -> n20), and a tributary flowing south from (410000, 505000)
into n10. Sampling site S is on the main channel at x=415300.
"""

from __future__ import annotations

import pytest

from agents import refresh_views

Y = 500000


def _src(cur, source_id="test_src"):
    cur.execute(
        "INSERT INTO sources (source_id, name, licence) VALUES (%s, %s, 'OGL v3') "
        "ON CONFLICT DO NOTHING",
        (source_id, source_id),
    )


def _edge(cur, edge_id, frm, to, coords, name="Test Beck"):
    wkt = "LINESTRING(" + ", ".join(f"{x} {y}" for x, y in coords) + ")"
    cur.execute(
        "INSERT INTO river_network (edge_id, from_node, to_node, name, geom_27700, geom) "
        "VALUES (%s, %s, %s, %s, ST_GeomFromText(%s, 27700), "
        "ST_Transform(ST_GeomFromText(%s, 27700), 4326))",
        (edge_id, frm, to, name, wkt, wkt),
    )


def _feature(cur, rid, wkt, *, category="permit", conf=0.5, loc="exact"):
    cur.execute(
        "INSERT INTO pfas_features (source_id, source_record_id, category, subcategory, "
        "name, confidence, location_confidence, geom_27700, geom, content_hash) "
        "VALUES ('test_src', %s, %s, 'test', %s, %s, %s, ST_GeomFromText(%s, 27700), "
        "ST_Transform(ST_GeomFromText(%s, 27700), 4326), 'h') RETURNING feature_id",
        (rid, category, rid, conf, loc, wkt, wkt),
    )
    return str(cur.fetchone()[0])


def _box(x0, y0, x1, y1):
    return f"MULTIPOLYGON((({x0} {y0}, {x1} {y0}, {x1} {y1}, {x0} {y1}, {x0} {y0})))"


def _zone(cur, rid, zone_type, wkt):
    cur.execute(
        "INSERT INTO receptor_zones (source_id, source_record_id, zone_type, geom_27700, "
        "geom, content_hash) VALUES ('test_src', %s, %s, ST_GeomFromText(%s, 27700), "
        "ST_Transform(ST_GeomFromText(%s, 27700), 4326), 'h')",
        (rid, zone_type, wkt, wkt),
    )


def _sample(cur, rid, site, medium, x, y, when, value, below=False, det="PFOS", code="9999"):
    wkt = f"POINT({x} {y})"
    cur.execute(
        "INSERT INTO water_samples (source_id, source_record_id, site_code, site_name, medium, "
        "sampled_at, determinand, determinand_code, result_value, unit, value_ng_l, "
        "is_below_lod, geom, content_hash) VALUES ('test_src', %s, %s, %s, %s, %s, %s, %s, "
        "%s, 'ng/l', %s, %s, ST_Transform(ST_GeomFromText(%s, 27700), 4326), 'h')",
        (rid, site, site, medium, when, det, code, value, value, below, wkt),
    )


@pytest.fixture
def world(conn):
    ids = {}
    with conn.cursor() as cur:
        _src(cur)
        for i in range(20):
            x = 400000 + i * 1000
            _edge(cur, f"e{i}", f"n{i}", f"n{i + 1}", [(x, Y), (x + 1000, Y)], "Main River")
        _edge(cur, "tA", "t0", "t1", [(410000, 505000), (410000, 502500)], "Side Brook")
        _edge(cur, "tB", "t1", "n10", [(410000, 502500), (410000, Y)], "Side Brook")
        # a loop (braid drawn against the flow): must not make the walk run forever
        _edge(cur, "loop", "n14", "n12", [(414000, Y), (413000, 499900), (412000, Y)])

        ids["F1"] = _feature(cur, "F1", f"POINT(412000 {Y + 200})", conf=0.8)  # 3.3 km up
        ids["F2"] = _feature(cur, "F2", f"POINT(418000 {Y + 100})")  # downstream
        ids["F3"] = _feature(cur, "F3", f"POINT(412000 {Y + 1000})")  # 1 km off the river
        ids["F4"] = _feature(cur, "F4", f"POINT(403000 {Y + 100})")  # 12.3 km up
        ids["F5"] = _feature(cur, "F5", "POINT(410100 503000)", loc="approx")  # tributary
        ids["LF"] = _feature(
            cur, "LF", _box(412500, Y + 400, 413500, Y + 1400), category="landfill", conf=0.4
        )
        cur.execute(
            "INSERT INTO companies (company_no, name, sic_weight, status, "
            "location_confidence, geom, geom_27700, content_hash) VALUES ('C1', 'ACME LTD', "
            "0.9, 'active', 'registered_office', "
            f"ST_Transform(ST_GeomFromText('POINT(414000 {Y + 50})', 27700), 4326), "
            f"ST_GeomFromText('POINT(414000 {Y + 50})', 27700), 'h')"
        )

        _zone(cur, "z1", "spz1", _box(411700, Y - 100, 412300, Y + 500))
        _zone(cur, "z2", "spz2", _box(411000, Y - 1000, 413000, Y + 1000))
        _zone(cur, "z3", "spz3", _box(408000, Y - 3000, 416000, Y + 3000))
        _zone(cur, "zw", "wfd_river", _box(400000, Y - 5000, 420000, Y + 5000))

        _sample(cur, "s1", "S", "river", 415300, Y + 20, "2024-01-10T10:00Z", 5)
        _sample(cur, "s2", "S", "river", 415300, Y + 20, "2025-01-10T10:00Z", 9)
        _sample(cur, "s3", "S", "river", 415300, Y + 20, "2026-01-10T10:00Z", 2, below=True)
        _sample(cur, "s4", "S", "sediment", 415300, Y + 20, "2026-01-10T10:00Z", None)
        _sample(cur, "g1", "G", "groundwater", 415300, Y + 30, "2026-01-10T10:00Z", 3)
    return ids


def _upstream(conn, site, *args):
    rows = conn.execute(
        "SELECT * FROM v_upstream_sources(%s" + ", %s" * len(args) + ")", (site, *args)
    ).fetchall()
    cols = [
        d.name for d in conn.execute("SELECT * FROM v_upstream_sources('x') LIMIT 0").description
    ]
    return {r[cols.index("indicator_id")]: dict(zip(cols, r, strict=True)) for r in rows}


def test_sources_in_spz(conn, world):
    rows = conn.execute(
        "SELECT indicator_id, zone_type, innermost, relation, evidence_type, confidence "
        "FROM v_sources_in_spz ORDER BY indicator_id, zone_type"
    ).fetchall()
    f1 = [r for r in rows if r[0] == world["F1"]]
    assert [(r[1], r[2]) for r in f1] == [("spz1", True), ("spz2", False), ("spz3", False)]
    assert {r[3] for r in f1} == {"within"}
    assert {r[4] for r in rows} == {"co_location"}
    assert f1[0][5] == pytest.approx(0.8)  # exact location: weight 1
    # the landfill crosses the SPZ2 edge; it sits wholly inside SPZ3
    lf = {r[1]: r for r in rows if r[0] == world["LF"]}
    assert lf["spz2"][3] == "overlaps" and lf["spz2"][2] is True
    assert lf["spz3"][3] == "within" and lf["spz3"][2] is False
    # the company (registered office) is inside SPZ3 only, with its weight applied
    c1 = [r for r in rows if r[0] == "C1"]
    assert [(r[1], r[5]) for r in c1] == [("spz3", pytest.approx(0.36))]
    # the WFD zone is not an SPZ; F2 and F4 lie outside every SPZ
    assert "wfd_river" not in {r[1] for r in rows}
    assert not {world["F2"], world["F4"]} & {r[0] for r in rows}


def test_upstream_sources(conn, world):
    up = _upstream(conn, "S")
    assert set(up) == {world["F1"], world["F5"], world["LF"], "C1"}
    f1 = up[world["F1"]]
    assert f1["along_river_km"] == pytest.approx(3.3, abs=0.01)
    assert f1["offset_m"] == pytest.approx(200, abs=0.5)
    assert f1["snap_m"] == pytest.approx(20, abs=0.5)
    assert f1["river_name"] == "Main River"
    assert f1["evidence_type"] == "upstream_co_location"
    f5 = up[world["F5"]]
    assert f5["along_river_km"] == pytest.approx(5.3 + 3.0, abs=0.01)
    assert f5["river_name"] == "Side Brook"
    assert f5["confidence"] == pytest.approx(0.3)  # 0.5 x approx weight 0.6
    assert up["C1"]["along_river_km"] == pytest.approx(1.3, abs=0.01)

    # a longer reach finds F4; a narrower buffer drops the landfill (400 m off)
    assert world["F4"] in _upstream(conn, "S", 15)
    narrow = _upstream(conn, "S", 10, 300)
    assert world["LF"] not in narrow and world["F1"] in narrow


def test_upstream_needs_a_surface_water_site(conn, world):
    assert _upstream(conn, "G") == {}  # groundwater point: not snapped to the river
    assert _upstream(conn, "NOPE") == {}
    # a river site further than snap_m from any river edge finds nothing
    with conn.cursor() as cur:
        _sample(cur, "far", "FAR", "river", 415300, Y + 2000, "2026-01-10T10:00Z", 1)
    assert _upstream(conn, "FAR") == {}
    assert _upstream(conn, "FAR", 10, 500, 2500) != {}
    # a site exactly at the top of the tributary (the start of its first edge): no error,
    # nothing upstream
    with conn.cursor() as cur:
        _sample(cur, "top", "TOP", "river", 410000, 505000, "2026-01-10T10:00Z", 1)
    assert _upstream(conn, "TOP") == {}


def test_site_summary(conn, world):
    rows = conn.execute(
        "SELECT site_code, medium, n_samples, n_below_lod, share_below_lod::float, n_detected, "
        "max_detected_ng_l, median_detected_ng_l, min_lod_ng_l, latest_sampled_at::date, "
        "latest_is_below_lod, latest_value_ng_l, evidence_type, confidence "
        "FROM v_pfas_site_summary ORDER BY site_code, medium"
    ).fetchall()
    by = {(r[0], r[1]): r for r in rows}
    assert set(by) == {("G", "groundwater"), ("S", "river"), ("S", "sediment")}
    s = by[("S", "river")]
    assert s[2:9] == (3, 1, pytest.approx(0.333, abs=0.001), 2, 9, 7, 2)
    assert str(s[9]) == "2026-01-10" and s[10] is True and s[11] == 2
    assert s[12:] == ("measurement", 1.0)
    sed = by[("S", "sediment")]
    assert sed[2] == 1 and sed[5] == 0 and sed[6] is None


def test_refresh_agent(conn, world):
    assert refresh_views.run(conn=conn, deadline_min=1) == 0
    detail = conn.execute(
        "SELECT status, rows_seen, detail FROM ingestion_runs WHERE job_key = %s",
        (refresh_views.JOB_KEY,),
    ).fetchone()
    assert detail[0] == "ok" and detail[1] == 4
    assert detail[2]["rows"] == {
        "site_upstream_sources": 4,
        "v_sources_in_spz": 9,  # F1 x3, F3 x2, LF x2, F5, C1
        "v_pfas_site_summary": 3,
        "sites_with_upstream_indicators": 1,
    }
    mv = {
        r[0]
        for r in conn.execute("SELECT indicator_id FROM site_upstream_sources WHERE site_code='S'")
    }
    assert mv == set(_upstream(conn, "S"))
