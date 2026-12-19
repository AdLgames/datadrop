import copy
import datetime as dt
import json
from zoneinfo import ZoneInfo

import httpx
import pyproj
import pytest
import respx
import shapely

from agents import ea_water_quality as wq
from agents import la_boundaries
from agents._common import Http, LocalStore, load_config

from .conftest import FIXTURES
from .test_la_boundaries import SCOPE, _mock_layer

D = FIXTURES / "ea_wq"
CFG = load_config("water_quality")
RULES = load_config("determinands")
API = CFG["api"]
TZ = ZoneInfo("Europe/London")
# 40 real observations (POST /data/observation, March 2025, 10 PFAS codes, pilot polygon);
# groundwater point names are scrubbed (private boreholes are named after farms)
OBS = [json.loads(line) for line in (D / "observations_page.jsonl").read_text().splitlines()]
CODELIST = [json.loads((D / f"determinand_page{i}.json").read_text()) for i in (1, 2)]
TODAY = dt.date(2025, 12, 31)
TO_LONLAT = pyproj.Transformer.from_crs(27700, 4326, always_xy=True)


def _http():
    return Http(polite_delay_s=0, sleep=lambda s: None)


def _cfg(**over):
    cfg = copy.deepcopy(CFG)
    cfg.update({"backfill_from": "2024-06-01", **over})
    return cfg


# --------------------------------------------------------------------------- determinands


@pytest.mark.parametrize(
    ("code", "label", "alt", "expected"),
    [
        ("2872", "Trifluoroacetic acid", "TFA", True),
        ("2859", "Perfluorohexanesulphonic acid - linear", "PFHxSA-L WW", True),
        ("9276", "Perfluorooctylsulphonate anion", "PFOS", True),
        ("2905", "Hexafluoropropylene oxide dimer acid (Gen X): wet wt", "HFPO-DA ww", True),
        ("2982", "9-chlorohexadecafluoro-3-oxanonane-1-sulfonic acid", "9Cl-PF3ONS", True),
        ("9154", "Intact faeces", "IntactFaeces", False),  # "tFa" inside a word
        ("1178", "3-Chloro-4-fluoroaniline", "3....Aniline", False),
        ("2878", "Difluoroacetic acid", "DFA", False),
        ("9999", "Something", "XTFA", False),  # acronym inside a longer word
        ("9998", "Something", "TFA-total", True),
    ],
)
def test_is_pfas(code, label, alt, expected):
    assert wq.is_pfas(code, label, alt, RULES) is expected


@respx.mock
def test_resolve_determinands_pages_the_codelist():
    route = respx.get(f"{API}/codelist/determinand").mock(
        side_effect=lambda req: httpx.Response(
            200, json=CODELIST[0 if req.url.params["skip"] == "0" else 1]
        )
    )
    with _http() as http:
        dets = wq.resolve_determinands(http, API, RULES)
    assert route.call_count == 2
    codes = [d["code"] for d in dets]
    assert codes == ["2871", "2872", "2893", "2905", "2958", "2959", "2960", "2972", "2982",
                     "2995", "8888", "8890", "9276"]  # fmt: skip
    assert "9154" not in codes and "1178" not in codes
    assert dets[1] == {"code": "2872", "label": "Trifluoroacetic acid", "alt": "TFA"}


def test_resolved_snapshot_matches_rules():
    snap = RULES["resolved"]
    assert len(snap) >= 150
    assert all(wq.is_pfas(d["code"], d["label"], d["alt"], RULES) for d in snap)
    assert {"2872", "2958", "9276", "8890", "2871", "2982"} <= {d["code"] for d in snap}


def test_code_chunks_respect_query_length():
    codes = [d["code"] for d in RULES["resolved"]]
    chunks = wq.code_chunks(codes, 450)
    assert [c for ch in chunks for c in ch] == codes
    assert all(len(",".join(ch)) <= 450 for ch in chunks)
    assert len(chunks) == 2


def test_windows_cover_range_within_a_year():
    ws = list(wq.windows(dt.date(2023, 3, 1), dt.date(2025, 12, 31)))
    assert ws[0] == (dt.date(2023, 3, 1), dt.date(2024, 2, 28))
    assert ws[-1][1] == dt.date(2025, 12, 31)
    assert all((b - a).days <= 364 for a, b in ws)
    assert all(ws[i][1] + dt.timedelta(days=1) == ws[i + 1][0] for i in range(len(ws) - 1))
    assert list(wq.windows(dt.date(2025, 1, 2), dt.date(2025, 1, 1))) == []


# --------------------------------------------------------------------------- transform


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<0.0005", (0.0005, "<")),
        ("0.012", (0.012, None)),
        (">5", (5.0, ">")),
        ("1.2E-3", (0.0012, None)),
        (0.3, (0.3, None)),
        ("NOT FOUND", (None, None)),
        (None, (None, None)),
    ],
)
def test_parse_result(raw, expected):
    assert wq.parse_result(raw) == expected


def test_transform_fixture_observation():
    obs = next(o for o in OBS if o["result"].startswith("<"))
    row = wq.transform(obs, CFG, TZ)
    assert row["source_id"] == "ea_water_quality"
    assert row["source_record_id"] == wq.record_id(obs)
    assert row["source_record_id"].count("/") == 2
    assert row["site_code"] == obs["samplingPoint"]["notation"]
    assert row["is_below_lod"] is True
    assert row["result_value"] == float(obs["result"][1:])
    assert row["unit"] == "MICROGRAM PER LITRE"
    assert row["value_ng_l"] == pytest.approx(row["result_value"] * 1000)
    assert row["attrs"]["qualifier"] == "<" and "result_reported" not in row["attrs"]
    assert set(row["attrs"]) <= {"qualifier", "sample_material", "sampling_purpose",
                                 "point_type"}  # fmt: skip
    assert shapely.from_wkb(row["geom"]).x == obs["samplingPoint"]["easting"]
    # March: GMT, so UTC == local
    assert row["sampled_at"] == dt.datetime.fromisoformat(obs["phenomenonTime"]).replace(
        tzinfo=dt.UTC
    )


def test_transform_summer_time_media_and_units():
    obs = copy.deepcopy(OBS[0])
    obs["phenomenonTime"] = "2025-05-27T10:16:00"
    obs["result"] = "0.012"
    obs["sampleMaterialType"] = "RIVER / RUNNING SURFACE WATER"
    row = wq.transform(obs, CFG, TZ)
    assert row["sampled_at"] == dt.datetime(2025, 5, 27, 9, 16, tzinfo=dt.UTC)  # BST
    assert row["medium"] == "river" and not row["is_below_lod"]
    assert row["value_ng_l"] == pytest.approx(12.0)
    obs["unit"] = "MICROGRAM PER KILOGRAM"
    obs["sampleMaterialType"] = "RUNNING SURFACE WATER SEDIMENT"
    row = wq.transform(obs, CFG, TZ)
    assert row["medium"] == "sediment" and row["value_ng_l"] is None
    assert row["result_value"] == 0.012
    obs["result"] = "NOT DETECTED"
    row = wq.transform(obs, CFG, TZ)
    assert row["result_value"] is None and row["attrs"]["result_reported"] == "NOT DETECTED"


@pytest.mark.parametrize(
    ("material", "medium"),
    [
        ("GROUNDWATER", "groundwater"),
        ("GROUNDWATER - PURGED/PUMPED/REFILLED", "groundwater"),
        ("ESTUARINE WATER", "estuarine"),
        ("POND / LAKE / RESERVOIR WATER", "lake"),
        ("FINAL SEWAGE EFFLUENT", "effluent"),
        ("TRADE EFFLUENT - FRESHWATER RETURNED ABSTRACTED", "trade_effluent"),
        ("ESTUARY SEDIMENT - SUB TIDAL", "sediment"),
        ("SALMO TRUTTA - BROWN TROUT - MUSCLE", "biota"),
        ("ANY LEACHATE", "leachate"),
        ("SOMETHING NEW", "other"),
    ],
)
def test_medium_rules(material, medium):
    assert wq.medium_of(material, CFG) == medium


@pytest.mark.parametrize(
    ("label", "ptype", "kept"),
    [
        ("HUMBER  NEAR HESSLE SAND", "SALINE WATER - ESTUARINE SITES - NON BATHING", True),
        ("RIVER CALDER AT WHALLEY", "FRESHWATER - RIVERS", True),
        ("LEVEN AT WINLEY HILL FARM", "FRESHWATER - RIVERS", True),
        ("KNOSTROP STW FINAL EFFLUENT",
         "SEWAGE DISCHARGES - FINAL/TREATED EFFLUENT - WATER COMPANY", True),
        # private boreholes and springs are named after the farm or house
        ("EXAMPLE FARM SOMEWHERE 1234", "GROUNDWATER - BOREHOLE", False),
        ("EXAMPLE FARM SPRING SD00/00", "GROUNDWATER - SPRING", False),
        ("BH1 HOUSE", "GROUNDWATER - PRIVATE SUPPLY", False),
        ("SOME SITE", None, False),
        # an address on a surface-water point is still dropped
        ("BECK AT ROSE COTTAGE, THIRSK YO7 1AB", "FRESHWATER - RIVERS", False),
        ("MR J SMITH FARM DITCH", "FRESHWATER - UNSPECIFIED", False),
    ],
)  # fmt: skip
def test_site_names_kept_only_for_public_points(label, ptype, kept):
    point = {"prefLabel": label, "samplingPointType": ptype}
    assert wq.site_name(point, CFG) == (" ".join(label.split()) if kept else None)


def test_fixture_groundwater_points_have_no_names():
    rows = [wq.transform(o, CFG, TZ) for o in OBS]
    assert {r["medium"] for r in rows if r["site_name"] is None} == {"groundwater"}
    assert all(r["site_name"] for r in rows if r["medium"] == "estuarine")


# --------------------------------------------------------------------------- DB runs


class FakeApi:
    """POST /data/observation over the fixture: filters by polygon, codes, dates; pages."""

    def __init__(self, obs=OBS, total_factor: float = 1.0):
        self.obs = obs
        self.calls: list[tuple[str, str, int]] = []
        self.total_factor = total_factor

    def __call__(self, req: httpx.Request) -> httpx.Response:
        p = req.url.params
        frm, to = dt.date.fromisoformat(p["dateFrom"]), dt.date.fromisoformat(p["dateTo"])
        assert (to - frm).days <= 365, "API refuses multi-point windows over a year"
        assert len(p["determinand"]) <= 450, "API answers 502 to long code lists"
        codes = set(p["determinand"].split(","))
        poly = shapely.geometry.shape(json.loads(req.content))
        hits = []
        for o in self.obs:
            day = dt.date.fromisoformat(o["phenomenonTime"][:10])
            sp = o["samplingPoint"]
            lon, lat = TO_LONLAT.transform(sp["easting"], sp["northing"])
            if (
                frm <= day <= to
                and o["determinand"]["notation"] in codes
                and poly.contains(shapely.Point(lon, lat))
            ):
                hits.append(o)
        skip, limit = int(p["skip"]), int(p["limit"])
        self.calls.append((p["dateFrom"], p["determinand"][:9], skip))
        body = "".join(json.dumps(o) + "\n" for o in hits[skip : skip + limit])
        return httpx.Response(
            200,
            text=body,
            headers={
                "content-type": "application/x-jsonlines",
                "content-crs": wq.CRS_27700,
                "x-total-items": str(int(len(hits) * self.total_factor)),
            },
        )


# the DB tests exercise the live codelist path: without `resolved_on` the snapshot is
# only a fallback, whatever today's date is
NOSNAP = {k: v for k, v in RULES.items() if k not in ("resolved_on", "resolved_rules")}


def _run(**kw):
    kw.setdefault("rules", NOSNAP)
    return wq.run(**kw)


_LAST_RUN = (
    "SELECT status, detail FROM ingestion_runs WHERE job_key = 'ea_water_quality' "
    "ORDER BY run_id DESC LIMIT 1"
)


def _load_scope(conn, tmp_path):
    with respx.mock:
        _mock_layer()
        la_boundaries.run(
            SCOPE, http=Http(polite_delay_s=0), store=LocalStore(tmp_path / "b"), conn=conn
        )


def _mock(api=None, codelist_ok=True, side_effect=None):
    api = api or FakeApi()
    respx.post(f"{API}/data/observation").mock(side_effect=side_effect or api)
    if codelist_ok:
        codelist = respx.get(f"{API}/codelist/determinand").mock(
            side_effect=lambda req: httpx.Response(
                200, json=CODELIST[0 if req.url.params["skip"] == "0" else 1]
            )
        )
    else:
        codelist = respx.get(f"{API}/codelist/determinand").mock(return_value=httpx.Response(404))
    return api, codelist


def _samples(conn):
    return dict(
        conn.execute(
            "SELECT source_record_id, content_hash FROM water_samples "
            "WHERE source_id = 'ea_water_quality'"
        ).fetchall()
    )


def _in_scope_expected(conn):
    clip = shapely.from_wkb(SCOPE.clip_wkb_27700(conn))
    return {
        wq.record_id(o)
        for o in OBS
        if clip.intersects(shapely.Point(o["samplingPoint"]["easting"],
                                         o["samplingPoint"]["northing"]))
    }  # fmt: skip


@pytest.mark.db
def test_backfill_twice_is_idempotent_and_scoped(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock, _http() as http:
        api, codelist = _mock()
        assert _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg()) == 0
        first = _samples(conn)
        assert set(first) == _in_scope_expected(conn) and first
        # second run: determinands cached, only the lookback period is read again
        n_codelist = codelist.call_count
        api.calls.clear()
        assert _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg()) == 0
        assert codelist.call_count == n_codelist
        assert {c[0] for c in api.calls} == {"2025-09-02"}  # today - 120 days
    assert _samples(conn) == first
    runs = conn.execute(
        "SELECT status, rows_written, detail FROM ingestion_runs "
        "WHERE job_key = 'ea_water_quality' ORDER BY run_id"
    ).fetchall()
    assert [r[0] for r in runs] == ["ok", "ok"]
    assert runs[0][1] == len(first) and runs[1][1] == 0
    assert runs[0][2]["source_total"] == runs[0][2]["db_total"] == len(first)
    srid, lod = conn.execute(
        "SELECT max(ST_SRID(geom)), bool_and(value_ng_l = result_value * 1000) "
        "FROM water_samples WHERE unit = 'MICROGRAM PER LITRE'"
    ).fetchone()
    assert srid == 4326 and lod


@pytest.mark.db
def test_resume_after_deadline_pages_once_each(conn, tmp_path, clock):
    _load_scope(conn, tmp_path)
    api = FakeApi()
    real = api.__call__

    def slow(req):
        clock.advance(40)  # the 60 s deadline is hit after the second request
        return real(req)

    with respx.mock, _http() as http:
        _mock(api, side_effect=slow)
        cfg = _cfg(page_limit=1)
        _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=cfg, deadline_min=1,
               clock=clock)  # fmt: skip
        status, detail = conn.execute(_LAST_RUN).fetchone()
        assert status == "partial" and "stopped_at" in detail
        part = _samples(conn)
        assert _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=cfg) == 0
    assert set(_samples(conn)) == _in_scope_expected(conn) and len(part) < len(_samples(conn))
    pages = [c for c in api.calls]
    assert len(pages) == len(set(pages)), "a page was fetched twice"
    # within each window/chunk, skips run 0, 1, 2, ... with no gaps
    by_chunk: dict = {}
    for frm, chunk, skip in pages:
        by_chunk.setdefault((frm, chunk), []).append(skip)
    assert all(s == list(range(len(s))) for s in by_chunk.values())


@pytest.mark.db
def test_codelist_down_falls_back_to_snapshot(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock, _http() as http:
        _mock(codelist_ok=False)
        assert _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg()) == 0
    detail = conn.execute(_LAST_RUN).fetchone()[1]
    assert "determinands_stale" in detail
    assert detail["determinands"] == len(RULES["resolved"])
    assert set(_samples(conn)) == _in_scope_expected(conn)


@pytest.mark.db
def test_new_determinand_set_restarts_backfill(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock, _http() as http:
        api, _ = _mock()
        _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg())
        # rules change -> determinand cache is stale and the code set differs
        rules = copy.deepcopy(NOSNAP)
        rules["include_codes"] = {**rules["include_codes"], "2878": "test"}
        codelist = copy.deepcopy(CODELIST)
        api.calls.clear()
        assert _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg(),
                      rules=rules) == 0  # fmt: skip
        assert min(c[0] for c in api.calls) == "2024-06-01"
        assert codelist  # unchanged fixtures
    detail = conn.execute(_LAST_RUN).fetchone()[1]
    assert detail["determinands_added"] == ["2878"]


@pytest.mark.db
def test_source_total_mismatch_is_drift(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock, _http() as http:
        _mock(FakeApi(total_factor=3))
        assert _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg()) == 2
    status, detail = conn.execute(_LAST_RUN).fetchone()
    assert status == "drift_warn" and detail["drift"] == "incremental"


@pytest.mark.db
def test_no_new_rows_is_not_drift(conn, tmp_path):
    _load_scope(conn, tmp_path)
    with respx.mock, _http() as http:
        _mock(FakeApi(obs=[]))
        assert _run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg()) == 0
    assert not _samples(conn)


@pytest.mark.db
@pytest.mark.parametrize(("age_days", "rules_match", "uses_snapshot"),
                         [(3, True, True), (45, True, False), (3, False, False)])  # fmt: skip
def test_first_run_starts_from_recent_snapshot(conn, tmp_path, age_days, rules_match,
                                               uses_snapshot):  # fmt: skip
    _load_scope(conn, tmp_path)
    rules = copy.deepcopy(RULES)
    rules["resolved_on"] = (dt.date.today() - dt.timedelta(days=age_days)).isoformat()
    rules["resolved_rules"] = wq._rules_hash(rules) if rules_match else "0000"
    with respx.mock, _http() as http:
        _, codelist = _mock()
        assert wq.run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg(),
                      rules=rules) == 0  # fmt: skip
        assert (codelist.call_count == 0) is uses_snapshot
        # the cache now holds the set: a second run needs no codelist either way
        n = codelist.call_count
        wq.run(scope=SCOPE, http=http, conn=conn, today=TODAY, cfg=_cfg(), rules=rules)
        assert codelist.call_count == n
    detail = conn.execute(_LAST_RUN.replace("DESC", "ASC")).fetchone()[1]
    assert ("determinands_from" in detail) is uses_snapshot
    assert set(_samples(conn)) == _in_scope_expected(conn)


def test_snapshot_metadata_matches_rules():
    assert RULES["resolved_rules"] == wq._rules_hash(RULES), (
        "rules changed: re-run python -m agents.ea_water_quality --resolve-determinands"
    )
