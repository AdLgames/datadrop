import datetime as dt
import json
from collections import Counter

import httpx
import pytest
import respx
import shapely

from agents import companies_sic as cs
from agents import la_boundaries
from agents._common import Http, LocalStore, load_config

from .conftest import FIXTURES, FakeClock
from .test_la_boundaries import SCOPE, _mock_layer

D = FIXTURES / "companies_sic"
CFG = load_config("companies")
RULES = cs.sic_rules(load_config("sic_codes"))
PAGE = CFG["download_page"]
BASE = PAGE.rsplit("/", 1)[0] + "/"
OS_API = CFG["postcodes"]["os_downloads_api"]
CPO_URL = (
    "https://api.os.uk/downloads/v1/products/CodePointOpen/downloads?area=GB&format=CSV&redirect"
)
API = CFG["api"]["base"]
PROFILES = json.loads((D / "api_profiles.json").read_text())
SNAP_A, SNAP_B = "2026-12-19", "2027-01-02"
IN_SCOPE_A = {"T0000001", "T0000002", "T0000003", "T0000006", "T0000009"}


def _http():
    return Http(polite_delay_s=0, sleep=lambda s: None)


# --------------------------------------------------------------------------- unit


def test_find_parts_on_the_real_page():
    snap, parts = cs.find_parts((D / "en_output_real.html").read_text(), CFG["part_pattern"])
    assert snap == "2026-12-19"
    assert parts == [f"BasicCompanyData-2026-12-19-part{i}_7.zip" for i in range(1, 8)]


def test_find_parts_refuses_an_incomplete_list():
    html = '<a href="BasicCompanyData-2026-12-19-part1_3.zip"></a>'
    html += '<a href="BasicCompanyData-2026-12-19-part3_3.zip"></a>'
    with pytest.raises(RuntimeError, match="incomplete"):
        cs.find_parts(html, CFG["part_pattern"])


@pytest.mark.parametrize(
    ("text", "expected"),
    [("YO1 7HH", "YO17HH"), ("yo10 5dd ", "YO105DD"), ("B1  1AA", "B11AA"), ("S1", None),
     ("", None), (None, None), ("NOT A PC", None)],
)  # fmt: skip
def test_compact_postcode(text, expected):
    assert cs.compact_postcode(text) == expected


@pytest.mark.parametrize(
    ("codes", "weight", "matched"),
    [
        (["20301"], 0.8, ["20301"]),  # exact code beats the 20 prefix (0.5)
        (["13931", "13100"], 0.8, ["13931", "13100"]),
        (["22290", "46900"], 0.4, ["22290"]),
        (["62012"], None, []),
        ([], None, []),
        (["25610", "38320"], 0.8, ["25610", "38320"]),
    ],
)
def test_sic_weight(codes, weight, matched):
    assert cs.sic_weight(codes, RULES) == (weight, matched)


def test_old_four_digit_sic_is_ignored():
    assert cs.sic_codes_of({"SICCode.SicText_1": "1533 - Old SIC 2003 code"}) == []
    row = {"SICCode.SicText_1": "20301 - Paints", "SICCode.SicText_2": "20301 - Paints"}
    assert cs.sic_codes_of(row) == ["20301"]


def test_iter_rows_rejoins_a_row_broken_by_a_newline():
    stats = Counter()
    rows = list(cs.iter_rows(D / "BasicCompanyData-2026-12-19-part2_2.zip", stats))
    assert [r["CompanyNumber"] for r in rows] == ["T0000006", "T0000007", "T0000008", "T0000009"]
    assert rows[0]["PreviousName_1.CompanyName"] == "SYNTHETIC WASTE LTD"
    assert stats == {"rows_rejoined": 1}
    cs.check_columns(list(rows[0]), CFG["expected_columns"])
    with pytest.raises(ValueError, match="URI"):
        cs.check_columns([c for c in rows[0] if c != "URI"], CFG["expected_columns"])


def test_load_postcodes_keeps_points_inside_the_clip():
    york = shapely.box(450000, 440000, 470000, 460000)
    idx = cs.load_postcodes(D / "codepo_fixture.zip", york)
    assert set(idx) == {"YO17HH", "YO105DD"}
    x, y, lad = idx["YO17HH"]
    assert 455000 < x < 465000 and 445000 < y < 455000 and lad == "E06000014"


def test_transform_builds_a_registered_office_row():
    idx = cs.load_postcodes(D / "codepo_fixture.zip", shapely.box(400000, 400000, 520000, 460000))
    rows = list(cs.iter_rows(D / "BasicCompanyData-2026-12-19-part1_2.zip", Counter()))
    stats = Counter()
    out = {r["CompanyNumber"]: cs.transform(r, RULES, idx, stats) for r in rows}
    t1 = out["T0000001"]
    assert t1["postcode"] == "YO1 7HH" and t1["lad_code"] == "E06000014"
    assert t1["sic_weight"] == 0.8 and t1["sic_codes"] == ["20301"]
    assert t1["location_confidence"] == "registered_office" and t1["status"] == "active"
    assert t1["incorporated_on"] == dt.date(2010, 2, 1)
    assert out["T0000003"]["attrs"]["ch_status"] == "Liquidation"
    assert out["T0000004"] is None  # software: no matching SIC
    assert stats["sic_match"] == 4 and stats["in_scope"] == 4  # LS1 is inside this box
    # nothing but the postcode is kept from the address
    assert not any(k.startswith("RegAddress") or "address" in k for k in t1)
    again = cs.transform(rows[0], RULES, idx, Counter())
    assert again["content_hash"] == t1["content_hash"]


# --------------------------------------------------------------------------- DB


def _mock_sources(snapshot):
    respx.get(PAGE).mock(
        return_value=httpx.Response(200, text=(D / f"en_output_{snapshot}.html").read_text())
    )
    for p in D.glob("BasicCompanyData-*.zip"):
        respx.get(BASE + p.name).mock(return_value=httpx.Response(200, content=p.read_bytes()))
    cpo = (D / "codepo_fixture.zip").read_bytes()
    import hashlib

    # the file URL first: respx would match it to the listing route (same path) otherwise
    respx.get(CPO_URL).mock(return_value=httpx.Response(200, content=cpo))
    respx.get(f"{OS_API}/products/CodePointOpen/downloads").mock(
        return_value=httpx.Response(200, json=[{
            "md5": hashlib.md5(cpo, usedforsecurity=False).hexdigest(), "size": len(cpo),
            "url": CPO_URL, "format": "CSV", "area": "GB", "fileName": "codepo_gb.zip"}])
    )  # fmt: skip


def _api(api_key="test-key"):
    def handler(request):
        assert request.headers["authorization"].startswith("Basic ")
        no = request.url.path.rsplit("/", 1)[-1]
        if no in PROFILES:
            return httpx.Response(200, json=PROFILES[no])
        return httpx.Response(404, json={"errors": [{"error": "company-profile-not-found"}]})

    return respx.get(url__startswith=f"{API}/company/").mock(side_effect=handler)


def _scope(conn, tmp_path):
    _mock_layer()
    la_boundaries.run(SCOPE, http=_http(), store=LocalStore(tmp_path / "b"), conn=conn)


def _run(conn, tmp_path, jobs=("bulk",), **kw):
    kw.setdefault("http_factory", lambda sid: _http())
    return cs.run(list(jobs), scope=SCOPE, store=LocalStore(tmp_path / "r2"), conn=conn,
                  deadline_min=kw.pop("deadline_min", 5), api_key=kw.pop("api_key", None),
                  **kw)  # fmt: skip


def _companies(conn):
    return {
        r[0]: dict(zip(("status", "sic_weight", "lad_code", "first_seen", "last_seen",
                        "postcode", "attrs", "dissolved_on"), r[1:], strict=True))
        for r in conn.execute(
            "SELECT company_no, status, sic_weight, lad_code, first_seen, last_seen, postcode, "
            "attrs, dissolved_on FROM companies"
        )
    }  # fmt: skip


@pytest.mark.db
@respx.mock
def test_bulk_twice_then_next_snapshot(conn, tmp_path):
    _scope(conn, tmp_path)
    _mock_sources(SNAP_A)
    assert _run(conn, tmp_path) == 0
    first = _companies(conn)
    assert set(first) == IN_SCOPE_A
    assert first["T0000003"]["status"] == "active"  # in liquidation, still on the register
    assert first["T0000003"]["attrs"]["ch_status"] == "Liquidation"
    assert first["T0000009"]["lad_code"] == "E06000010"
    assert all(c["last_seen"] == dt.date(2026, 12, 19) for c in first.values())
    geo = conn.execute(
        "SELECT count(*) FROM companies WHERE ST_Equals(ST_Transform(geom, 27700), geom_27700) "
        "OR ST_DWithin(ST_Transform(geom, 27700), geom_27700, 0.01)"
    ).fetchone()[0]
    assert geo == 5
    run1 = conn.execute(
        "SELECT status, rows_seen, rows_written, detail FROM ingestion_runs "
        "WHERE job_key = %s ORDER BY run_id",
        (cs.JOB_BULK,),
    ).fetchall()
    assert run1[0][:3] == ("ok", 5, 5)
    counts = run1[0][3]["counts"]
    assert counts["rows"] == 9 and counts["rows_rejoined"] == 1 and counts["no_postcode"] == 1
    objs = dict(conn.execute("SELECT kind, count(*) FROM raw_objects GROUP BY kind").fetchall())
    assert objs == {"ch_sic_rows": 2, "postcode_zip": 1, "boundary": 1}

    # same snapshot again: nothing is downloaded or written, rows_seen carried forward
    assert _run(conn, tmp_path) == 0
    run2 = conn.execute(
        "SELECT status, rows_seen, rows_written, detail->>'skipped' FROM ingestion_runs "
        "WHERE job_key = %s ORDER BY run_id DESC LIMIT 1",
        (cs.JOB_BULK,),
    ).fetchone()
    assert run2 == ("ok", 5, 0, "snapshot already loaded")
    assert _companies(conn) == first

    # next month: T2 gone (-> missing_from_bulk), T3 changed SIC and T9 moved office
    # (-> deleted), T10 new; T1 keeps its first_seen
    _mock_sources(SNAP_B)
    assert _run(conn, tmp_path) == 0
    after = _companies(conn)
    assert set(after) == {"T0000001", "T0000002", "T0000006", "T0000010"}
    assert after["T0000002"]["status"] == "missing_from_bulk"
    assert after["T0000002"]["last_seen"] == dt.date(2026, 12, 19)
    assert after["T0000001"]["first_seen"] == dt.date(2026, 12, 19)
    assert after["T0000001"]["last_seen"] == dt.date(2027, 1, 2)
    assert after["T0000010"]["sic_weight"] == pytest.approx(0.8)
    detail = conn.execute(
        "SELECT detail FROM ingestion_runs WHERE job_key = %s ORDER BY run_id DESC LIMIT 1",
        (cs.JOB_BULK,),
    ).fetchone()[0]
    assert detail["counts"]["deleted_no_longer_matching"] == 2
    assert detail["counts"]["marked_missing_from_bulk"] == 1
    # companies show up in the analysis layer, with their SIC weight as confidence
    ind = dict(conn.execute(
        "SELECT indicator_id, indicator_confidence FROM v_source_indicators "
        "WHERE indicator_kind = 'company'"
    ).fetchall())  # fmt: skip
    assert set(ind) == set(after) and ind["T0000001"] == pytest.approx(0.8)


@pytest.mark.db
@respx.mock
def test_confirm_uses_the_api(conn, tmp_path):
    _scope(conn, tmp_path)
    _mock_sources(SNAP_A)
    assert _run(conn, tmp_path) == 0
    _mock_sources(SNAP_B)
    assert _run(conn, tmp_path) == 0
    conn.execute(
        "INSERT INTO companies (company_no, name, status, content_hash) VALUES "
        "('T0000098', 'GONE LTD', 'missing_from_bulk', 'h'), "
        "('T0000099', 'SYNTHETIC LIVE LTD', 'missing_from_bulk', 'h')"
    )
    # no key: nothing asked, nothing changed
    route = _api()
    assert _run(conn, tmp_path, jobs=["confirm"]) == 0
    assert route.call_count == 0
    assert _companies(conn)["T0000002"]["status"] == "missing_from_bulk"

    assert _run(conn, tmp_path, jobs=["confirm"], api_key="test-key") == 0
    assert route.call_count == 3
    c = _companies(conn)
    assert c["T0000002"]["status"] == "dissolved"
    assert c["T0000002"]["dissolved_on"] == dt.date(2026, 12, 30)
    assert c["T0000002"]["last_seen"] == dt.date(2026, 12, 19)
    assert (
        c["T0000098"]["status"] == "dissolved"
        and c["T0000098"]["attrs"]["api_status"] == "not_found"
    )
    assert c["T0000099"]["status"] == "active"
    # checked companies are not asked again
    assert _run(conn, tmp_path, jobs=["confirm"], api_key="test-key") == 0
    assert route.call_count == 3


@pytest.mark.db
@respx.mock
def test_confirm_with_a_bad_key_fails(conn, tmp_path):
    conn.execute(
        "INSERT INTO companies (company_no, name, status, content_hash) "
        "VALUES ('T0000002', 'X LTD', 'missing_from_bulk', 'h')"
    )
    respx.get(url__startswith=f"{API}/company/").mock(return_value=httpx.Response(401))
    assert _run(conn, tmp_path, jobs=["confirm"], api_key="bad") == 1
    status = conn.execute(
        "SELECT status FROM ingestion_runs WHERE job_key = %s", (cs.JOB_CONFIRM,)
    ).fetchone()[0]
    assert status == "error"


class TickingHttp(Http):
    """Each part download takes 40 s of (fake) time."""

    def __init__(self, clock):
        super().__init__(polite_delay_s=0, sleep=lambda s: None)
        self.clock = clock

    def download(self, url, dest, **kw):
        if "BasicCompanyData" in str(url):
            self.clock.advance(40)
        return super().download(url, dest, **kw)


@pytest.mark.db
@respx.mock
def test_resume_between_parts(conn, tmp_path):
    _scope(conn, tmp_path)
    _mock_sources(SNAP_A)
    clock = FakeClock()
    # 2-minute deadline, 90 s margin before a part: part 1 runs, part 2 is left over
    code = _run(conn, tmp_path, http_factory=lambda sid: TickingHttp(clock), clock=clock,
                deadline_min=2)  # fmt: skip
    assert code == 0
    run1 = conn.execute(
        "SELECT status, rows_seen, detail->>'reason' FROM ingestion_runs WHERE job_key = %s",
        (cs.JOB_BULK,),
    ).fetchone()
    assert run1 == ("partial", 3, "deadline")
    assert set(_companies(conn)) == {"T0000001", "T0000002", "T0000003"}
    part1 = respx.get(BASE + "BasicCompanyData-2026-12-19-part1_2.zip")
    calls_before = part1.call_count

    assert _run(conn, tmp_path) == 0
    assert part1.call_count == calls_before  # part 1 is not read again
    assert set(_companies(conn)) == IN_SCOPE_A
    run2 = conn.execute(
        "SELECT status, rows_seen FROM ingestion_runs WHERE job_key = %s "
        "ORDER BY run_id DESC LIMIT 1",
        (cs.JOB_BULK,),
    ).fetchone()
    assert run2 == ("ok", 5)
