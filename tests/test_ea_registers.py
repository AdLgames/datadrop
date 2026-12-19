import copy
import csv
import datetime as dt
import io
import json
import zipfile

import httpx
import pytest
import respx
import shapely

from agents import ea_registers as er
from agents import la_boundaries
from agents._common import Http, LocalStore, load_config

from .conftest import FIXTURES
from .test_la_boundaries import SCOPE, _mock_layer

D = FIXTURES / "ea_registers"
CFG = load_config("registers")
API = CFG["api"]
GEO = CFG["geocoder"]
TODAY = dt.date(2026, 12, 19)
PC = json.loads((D / "postcodes.json").read_text())
SLUGS = {name: reg["slug"] for name, reg in CFG["registers"].items()}


def _rows(slug):
    return er.read_register(D / f"{slug}.zip")


def _http():
    return Http(polite_delay_s=0, sleep=lambda s: None)


# --------------------------------------------------------------------------- unit


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("LS12 3AL", "LS12 3AL"),
        ("ls123al", "LS12 3AL"),
        ("  YO10 4EY ", "YO10 4EY"),
        ("S1 2AB", "S1 2AB"),
        ("nonsense", None),
        ("", None),
    ],
)
def test_normalise_postcode(text, expected):
    assert er.normalise_postcode(text) == expected


def test_postcode_from_address_takes_the_last():
    addr = "UNIT 1, YO1 ROAD, ALNE, EASINGWOLD, NORTH YORKSHIRE, YO61 2LU"
    assert er.postcode_from_address(addr) == "YO61 2LU"
    assert er.postcode_from_address("REDACTED") is None


def test_every_register_fixture_has_the_configured_columns():
    for reg in CFG["registers"].values():
        er.check_columns(_rows(reg["slug"]), reg)


def test_missing_column_fails_loudly():
    reg = CFG["registers"]["installations"]
    rows = [{k: v for k, v in r.items() if k != "Easting"} for r in _rows(reg["slug"])]
    with pytest.raises(ValueError, match="Easting"):
        er.check_columns(rows, reg)


@pytest.mark.parametrize(
    ("site_type", "effluent", "out"),
    [
        ("Domestic activities", "Sewage - Secondary Treated Sewage Effluent", True),
        ("Accommodation", "Sewage - Septic Tank Effluent", True),
        ("Accommodation", "Sewage & Trade - Septic Tank Effluent and Trade Effluent", False),
        ("Data unavailable", "Land Spreading - Sheep dip", True),
        ("WwTW/Sewage Treatment Works", "Sewage - Secondary Treated Sewage Effluent", False),
    ],
)
def test_water_discharge_exclusions(site_type, effluent, out):
    reg = CFG["registers"]["water_discharges"]
    assert er.excluded({"Site Type": site_type, "Effluent Type": effluent}, reg) is out


@pytest.mark.parametrize(
    ("activity", "conf", "tags"),
    [
        ("Surface Treating Metals And Plastics; Electrolytic -  2.3 A(1) a)", 0.8,
         ["metal_plastic_surface_treatment"]),
        ("Organic Chemicals; Plastic Materials Eg Polymers - 4.1 A(1) a) (viii)", 0.7,
         ["chemicals"]),
        ("Intensive Farming; > 40,000 Poultry -  6.9 A(1) a) (i)", 0.1, ["intensive_farming"]),
        ("Directly Associated Activity (Included)", 0.3, []),
        # a section number inside another (12.3, 2.31) is not section 2.3
        ("Something - 12.3 A(1)", 0.3, []),
    ],
)  # fmt: skip
def test_installation_confidence(activity, conf, tags):
    reg = CFG["registers"]["installations"]
    assert er.confidence({"Activity Type Description": activity}, reg) == (conf, tags)


def test_status_rules():
    regs = CFG["registers"]
    wo = regs["waste_operations"]
    assert er.status({"Status": "Effective"}, wo, TODAY) == "active"
    assert er.status({"Status": "Closure & Aftercare"}, wo, TODAY) == "closed"
    assert er.status({"Status": "Something New"}, wo, TODAY) is None
    wd = regs["water_discharges"]
    assert er.status({"Revocation Date": "2019-06-12"}, wd, TODAY) == "revoked"
    assert er.status({"Revocation Date": ""}, wd, TODAY) == "active"
    sm = regs["scrap_metal"]
    assert er.status({"Expiry Date": "2020-01-31"}, sm, TODAY) == "expired"
    assert er.status({"Expiry Date": "2027-08-05"}, sm, TODAY) == "active"
    assert er.status({}, regs["enforcement"], TODAY) == "recorded"


def test_record_ids_unique_and_stable():
    reg = CFG["registers"]["water_discharges"]
    rows = _rows(reg["slug"])
    ids = er.record_ids(rows, reg)
    assert len(ids) == len(set(ids))
    dup = [i for i in ids if i.startswith("AN/ANNTS13006/007")]
    assert len(dup) == 2 and all("#" in i for i in dup)
    assert er.record_ids(list(reversed(rows)), reg) == list(reversed(ids))
    assert "NE/127/003" in ids  # unique keys are kept as they are


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        ("CLAXTON SEWAGE TREATMENT WORKS", True),
        ("ROSE COTTAGE, THIRSK YO7 1AB", False),
        ("MR J SMITH YARD", False),
        ("", False),
    ],
)
def test_safe_name(name, kept):
    assert (er.safe_name(name) is not None) is kept


def test_transform_drops_people_and_addresses():
    reg = CFG["registers"]["installations"]
    rows = _rows(reg["slug"])
    person = next(r for r in rows if r["Name"].startswith("J Smith"))
    row = er.transform(person, person["Permission Number"], reg, (460000.0, 452000.0), TODAY)
    assert row["operator"] is None and row["name"] is None
    assert row["attrs"]["holder_redacted"] is True
    text = json.dumps({k: v for k, v in row.items() if k not in ("geom", "geom_27700")})
    assert "Smith" not in text and "REDACTED" not in text
    corp = next(r for r in rows if r["Document URL"])
    row = er.transform(corp, corp["Permission Number"], reg, (460000.0, 452000.0), TODAY)
    assert row["operator"] == corp["Name"] and row["location_confidence"] == "exact"
    assert row["attrs"]["document_url"].startswith("https://www.gov.uk/")
    assert isinstance(row["attrs"]["activities"], list)
    assert row["category"] == "permit" and row["evidence_type"] == "co_location"


def _mock_geocoder():
    def bulk(req):
        pcs = json.loads(req.content)["postcodes"]
        assert len(pcs) <= er.BULK_MAX
        res = []
        for pc in pcs:
            xy = PC["live"].get(pc)
            res.append({"query": pc, "result": {"eastings": xy[0], "northings": xy[1]}
                        if xy else None})  # fmt: skip
        return httpx.Response(200, json={"status": 200, "result": res})

    def terminated(req):
        raw = req.url.path.rsplit("/", 1)[1]
        pc = f"{raw[:-3]} {raw[-3:]}"
        hit = PC["terminated"].get(pc)
        if not hit:
            return httpx.Response(404, json={"status": 404, "error": "not found"})
        return httpx.Response(200, json={"status": 200, "result": hit})

    bulk_route = respx.post(f"{GEO}/postcodes").mock(side_effect=bulk)
    term_route = respx.get(url__startswith=f"{GEO}/terminated_postcodes/").mock(
        side_effect=terminated
    )
    return bulk_route, term_route


@respx.mock
def test_geocode_bulk_and_terminated():
    bulk, term = _mock_geocoder()
    with _http() as http:
        got = er.geocode(http, GEO, ["HU3 2BP", "HU2 0PE", "ZZ9 9ZZ", "HU3 2BP"],
                         want_terminated=lambda pc: pc.startswith("HU"))  # fmt: skip
    assert got["HU3 2BP"] == (508542.0, 427615.0)
    assert abs(got["HU2 0PE"][0] - 509979) < 3 and abs(got["HU2 0PE"][1] - 429779) < 3
    assert "ZZ9 9ZZ" not in got
    assert bulk.call_count == 1 and term.call_count == 1  # ZZ9 9ZZ: not wanted


# --------------------------------------------------------------------------- DB runs


def _mock_downloads(overrides=None):
    overrides = overrides or {}
    for slug in SLUGS.values():
        body = overrides.get(slug) or (D / f"{slug}.zip").read_bytes()
        respx.get(f"{API}/downloads/{slug}").mock(
            return_value=httpx.Response(
                200, content=body, headers={"content-type": "application/octet-stream"}
            )
        )


def _load_scope(conn, tmp_path):
    with respx.mock:
        _mock_layer()
        la_boundaries.run(SCOPE, http=_http(), store=LocalStore(tmp_path / "b"), conn=conn)


def _features(conn):
    return {
        (r[0], r[1]): r[2:]
        for r in conn.execute(
            "SELECT source_id, source_record_id, content_hash, name, operator, status, "
            "confidence, location_confidence, attrs FROM pfas_features"
        ).fetchall()
    }


def _run(conn, tmp_path, **kw):
    kw.setdefault("today", TODAY)
    return er.run(scope=SCOPE, http_factory=lambda sid: _http(), store=LocalStore(tmp_path / "r2"),
                  conn=conn, **kw)  # fmt: skip


def _zip_without(slug, key_field, key):
    z = zipfile.ZipFile(D / f"{slug}.zip")
    text = z.read(f"{slug}.csv").decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(text)))
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0]))
    w.writeheader()
    w.writerows(r for r in rows if r[key_field] != key)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as nz:
        nz.writestr(f"{slug}.csv", buf.getvalue())
    return out.getvalue()


EXPECTED = {
    # in the York + Hull (+5 km) scope; see tests/fixtures/ea_registers
    ("ea_reg_water_discharges", "NE/127/003"),  # Claxton STW
    ("ea_reg_water_discharges", "NE/1282/001"),  # revoked CSO in York
    ("ea_reg_water_discharges", "NE/1750/001"),  # trade process
    ("ea_reg_enforcement", "510"),  # YO10
    ("ea_reg_enforcement", "999001"),  # retired YO1 postcode
    ("ea_reg_scrap_metal", "134602"),
    ("ea_reg_scrap_metal", "SYNTH-EXPIRED"),
}
NOT_EXPECTED = {
    ("ea_reg_water_discharges", "AN/EPRNB3794AY/001"),  # domestic
    ("ea_reg_water_discharges", "NE/1742/001"),  # septic tank
    ("ea_reg_water_discharges", "SYNTH/NOCOORD/001"),  # no grid reference
    ("ea_reg_water_discharges", "AN/AW5NF810/009"),  # Fenland
    ("ea_reg_scrap_metal", "102598"),  # collector
    ("ea_reg_scrap_metal", "105058"),  # individual
    ("ea_reg_scrap_metal", "LEISMS0019"),  # Leicester
    ("ea_reg_enforcement", "83"),  # individual
    ("ea_reg_enforcement", "139"),  # no postcode
    ("ea_reg_enforcement", "10000155"),  # Leicester
}


@pytest.mark.db
def test_all_registers_twice_idempotent_scoped_and_redacted(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock:
        _mock_downloads()
        _mock_geocoder()
        assert _run(conn, tmp_path) == 0
        first = _features(conn)
        assert _run(conn, tmp_path) == 0
    assert _features(conn) == first
    keys = set(first)
    assert keys >= EXPECTED and not (NOT_EXPECTED & keys)
    # Hull scrap licence on two sites: one live postcode, one retired (HU6) -> both found
    assert sum(1 for s, k in keys if k.startswith("120959")) == 2
    runs = conn.execute(
        "SELECT job_key, status, rows_written, detail FROM ingestion_runs "
        "WHERE job_key LIKE 'ea_registers:%' ORDER BY run_id"
    ).fetchall()
    assert len(runs) == 10 and {r[1] for r in runs} == {"ok"}
    assert all(r[2] == 0 for r in runs[5:]), "second run rewrote rows"
    # no person's name and no address anywhere in what was stored
    dump = json.dumps([v[1:] for v in first.values()], default=str)
    assert "Smith" not in dump and "REDACTED" not in dump and "HU3 2BP" not in dump
    wd = first[("ea_reg_water_discharges", "NE/1282/001")]
    assert wd[2] == "YORKSHIRE WATER SERVICES LIMITED" and wd[3] == "revoked"
    assert first[("ea_reg_scrap_metal", "SYNTH-EXPIRED")][3] == "expired"
    assert first[("ea_reg_enforcement", "510")][5] == "approx"
    srid, cat = conn.execute(
        "SELECT max(ST_SRID(geom)), string_agg(DISTINCT category, ',' ORDER BY category) "
        "FROM pfas_features"
    ).fetchone()
    assert srid == 4326 and cat == "enforcement,permit"


@pytest.mark.db
def test_row_gone_from_register_is_pruned(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock:
        _mock_downloads()
        _mock_geocoder()
        _run(conn, tmp_path, registers=["water_discharges"])
    with respx.mock:
        _mock_downloads({"water-discharges": _zip_without("water-discharges", "Permit Number",
                                                          "NE/1750/001")})  # fmt: skip
        _run(conn, tmp_path, registers=["water_discharges"])
    keys = set(_features(conn))
    assert ("ea_reg_water_discharges", "NE/1750/001") not in keys
    assert ("ea_reg_water_discharges", "NE/127/003") in keys


@pytest.mark.db
def test_resume_after_deadline_loads_each_row_once(conn, tmp_path):
    _load_scope(conn, tmp_path)
    t = [0.0]

    def ticking():  # every clock read is 10 s later: the 1-minute deadline hits mid-load
        t[0] += 10
        return t[0]

    cfg = copy.deepcopy(CFG)
    cfg["batch_size"] = 1
    with respx.mock:
        _mock_downloads()
        _mock_geocoder()
        _run(conn, tmp_path, registers=["water_discharges"], cfg=cfg, deadline_min=1,
             clock=ticking)  # fmt: skip
        status, written = conn.execute(
            "SELECT status, rows_written FROM ingestion_runs WHERE job_key = "
            "'ea_registers:water_discharges' ORDER BY run_id DESC LIMIT 1"
        ).fetchone()
        assert status == "partial" and written > 0
        _run(conn, tmp_path, registers=["water_discharges"], cfg=cfg)
    runs = conn.execute(
        "SELECT status, rows_seen, rows_written FROM ingestion_runs WHERE job_key = "
        "'ea_registers:water_discharges' ORDER BY run_id"
    ).fetchall()
    total = sum(1 for s, _ in _features(conn) if s == "ea_reg_water_discharges")
    assert runs[-1][0] == "ok" and runs[-1][1] == total  # seen carried over the resume
    assert runs[0][2] + runs[-1][2] == total  # every row written exactly once


@pytest.mark.db
def test_one_register_failing_does_not_stop_the_others(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock:
        _mock_downloads()
        respx.get(f"{API}/downloads/scrap-metal-dealers").mock(return_value=httpx.Response(404))
        _mock_geocoder()
        assert _run(conn, tmp_path) == 1
    statuses = dict(
        conn.execute(
            "SELECT job_key, status FROM ingestion_runs WHERE job_key LIKE 'ea_registers:%'"
        ).fetchall()  # fmt: skip
    )
    assert statuses["ea_registers:scrap_metal"] == "error"
    assert statuses["ea_registers:enforcement"] == "ok"


def test_scope_clip_matches_fixture_geometry():
    # the York/Hull fixture rows marked in EXPECTED really are near York or Hull
    york_hull = shapely.box(440000, 415000, 525000, 470000)
    for slug in ("water-discharges",):
        for r in _rows(slug):
            if ("ea_reg_water_discharges", r["Permit Number"]) in EXPECTED:
                assert york_hull.contains(shapely.Point(float(r["Easting"]),
                                                        float(r["Northing"])))  # fmt: skip
