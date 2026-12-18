import copy
import datetime as dt
import json

import httpx
import pytest
import respx

from agents import ea_daily_watcher as w
from agents._common import Http, load_config

from .conftest import FIXTURES

CFG = load_config("watcher")
WATCHES = CFG["watches"]
CKAN = json.loads((FIXTURES / "ckan_package_search_pfas.json").read_text())
GOVUK = json.loads((FIXTURES / "govuk_search_pfas.json").read_text())
HTML = (FIXTURES / "ea_engagement_pfas.html").read_text()
GH = "https://api.github.com/repos/o/r"
TODAY = dt.date(2026, 12, 18)


# --------------------------------------------------------------------------- transforms


def test_ckan_items_from_fixture():
    items = w.ckan_items(CKAN["result"]["results"], WATCHES["ckan"])
    assert len(items) == CKAN["result"]["count"] == 7
    it = items["457674d4-f6f1-4731-ad69-f5b970f0bd0d"]
    assert it["v"].startswith("2026-11-04")
    assert it["url"] == (
        "https://www.data.gov.uk/dataset/457674d4-f6f1-4731-ad69-f5b970f0bd0d/"
        "freshwater-fish-per-and-polyfluoroalkyl-substances-pfas-analysis-2022"
    )
    assert not any("@" in json.dumps(v) for v in items.values())  # no contact emails kept


def test_govuk_items_from_fixture():
    items = w.govuk_items(GOVUK["results"], WATCHES["govuk"])
    assert len(items) == GOVUK["total"] == 210
    it = items["/guidance/health-information-for-the-public-on-pfas"]
    assert it["url"] == "https://www.gov.uk/guidance/health-information-for-the-public-on-pfas"
    assert it["v"] == "2026-12-15T09:30:05Z" and it["format"] == "detailed_guide"


def test_html_items_from_fixture():
    items = w.html_items(HTML, WATCHES["ea_engagement"])
    texts = [v["title"] for v in items.values() if v["kind"] == "text"]
    links = {v["url"]: v["title"] for v in items.values() if v["kind"] == "link"}
    assert len(texts) > 50
    assert "What are PFAS?" in texts
    # safelinks wrappers are unwrapped to the real GOV.UK URL
    assert links[
        "https://www.gov.uk/government/publications/pfas-sources-pathways-and-environmental-data-2026"
    ].startswith("PFAS sources, pathways")
    assert not any("safelinks" in u for u in links)
    # the truncated copy and page chrome (nav, cookie banner, footer) are not included
    assert not any("cookie" in t.lower() for t in texts)
    contacts = "https://www.gov.uk/government/organisations/environment-agency#org-contacts"
    assert contacts not in links
    # an image link and a text link to the same URL keep the text label
    assert "Read more about PFAS" in links.values()


def test_html_fingerprint_ignores_csrf_dates_and_whitespace():
    cfg = WATCHES["ea_engagement"]
    base = w.fingerprint(w.html_items(HTML, cfg))
    noisy = (
        HTML.replace('name="csrf-token" content="', 'name="csrf-token" content="X')
        .replace("What are PFAS</span>", "What   are\n PFAS</span>")
        .replace("Chemicals of concern</strong>", "Chemicals of concern 18 December 2026</strong>")
    )
    assert w.fingerprint(w.html_items(noisy, cfg)) == base
    changed = HTML.replace("What are PFAS</span>", "What are PFAS and TFA</span>")
    assert w.fingerprint(w.html_items(changed, cfg)) != base


def test_normalise_text_strips_dates_and_times():
    s = "Updated 3rd March 2026 at 10:15am, 2026-12-18T09:30:05Z and 18/12/2026. Dec 5, 2025"
    out = w.normalise_text(s)
    assert not any(ch.isdigit() for ch in out)
    assert out.startswith("Updated at ,") and "  " not in out


def test_html_redacts_personal_data():
    html = """<html><body><div class="full-description">
      <p>Contact the PFAS team at jane.doe@example.com or 01632 960123.</p>
      <p>Tel: 0113 496 0000</p>
      <p><a href="mailto:jane.doe@example.com">Email Jane</a></p>
      <p><a href="/news">News</a></p>
    </div></body></html>"""
    cfg = {**WATCHES["ea_engagement"], "url": "https://example.org/page"}
    items = w.html_items(html, cfg)
    blob = json.dumps(items)
    assert "jane.doe" not in blob and "01632" not in blob and "0113" not in blob
    assert "[email removed]" in blob
    assert {v.get("url") for v in items.values() if v["kind"] == "link"} == {
        "https://example.org/news"
    }


def test_html_missing_content_element_raises():
    with pytest.raises(RuntimeError, match="not found"):
        w.html_items("<html><body><p>hi</p></body></html>", WATCHES["ea_engagement"])


def test_fingerprint_and_diff():
    old = {"a": {"v": "1", "title": "A"}, "b": {"v": "1", "title": "B"}}
    retitled = {"a": {"v": "1", "title": "A!"}, "b": {"v": "1", "title": "B"}}
    assert w.fingerprint(old) == w.fingerprint(retitled)
    new = {"a": {"v": "2", "title": "A"}, "c": {"v": "1", "title": "C"}}
    d = w.diff(old, new)
    assert [k for k, _ in d.added] == ["c"] and [k for k, _ in d.updated] == ["a"]
    assert d.removed == 1 and d
    assert not w.diff(new, new)


def test_issue_body_lists_items_and_framing():
    d = w.Diff(added=[("x", {"v": "2026-12-18T10:00:00Z", "title": "New [PFAS] data", "url": "u"})])
    body = w.issue_body({"govuk": (WATCHES["govuk"], d)}, TODAY)
    assert "### GOV.UK search" in body and "- [New (PFAS) data](u) — 2026-12-18" in body
    assert "not evidence of contamination" in body


# --------------------------------------------------------------------------- full runs


def _http(source_id):
    return Http(source_id, polite_delay_s=0, sleep=lambda s: None)


def _mock_sources(ckan=CKAN, govuk=GOVUK, html=HTML, html_status=200, ckan_status=200):
    respx.get(WATCHES["ckan"]["url"]).mock(
        return_value=httpx.Response(ckan_status, json=ckan if ckan_status == 200 else {})
    )

    def gov(request):
        start = int(request.url.params["start"])
        assert request.url.params["q"] == "PFAS"
        return httpx.Response(200, json={**govuk, "results": govuk["results"][start:]})

    respx.get(WATCHES["govuk"]["url"]).mock(side_effect=gov)
    respx.get(WATCHES["ea_engagement"]["url"]).mock(
        return_value=httpx.Response(html_status, text=html)
    )


def _mock_github(post_status=201):
    respx.get(f"{GH}/issues").mock(return_value=httpx.Response(200, json=[]))
    return respx.post(f"{GH}/issues").mock(
        return_value=httpx.Response(post_status, json={"html_url": "https://gh/issue/1"})
    )


def _token(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")


def _state(conn):
    return {
        r[0].split(":", 1)[1]: (r[1], r[2])
        for r in conn.execute(
            "SELECT job_key, last_hash, extra FROM sync_state ORDER BY job_key"
        ).fetchall()
    }


def _run(conn, **kw):
    return w.run_watcher(conn=conn, http_factory=_http, today=TODAY, **kw)


def _ckan_with_new_dataset():
    data = copy.deepcopy(CKAN)
    new = copy.deepcopy(data["result"]["results"][0])
    new.update(
        id="00000000-0000-0000-0000-000000000001",
        name="pfas-in-groundwater-2026",
        title="PFAS in groundwater 2026",
        metadata_modified="2026-12-18T08:00:00.000000",
    )
    data["result"]["results"].insert(0, new)
    data["result"]["count"] += 1
    return data


@pytest.mark.db
@respx.mock
def test_baseline_then_idempotent_rerun(conn, monkeypatch):
    _token(monkeypatch)
    _mock_sources()
    create = _mock_github()
    assert _run(conn) == 0
    first = _state(conn)
    assert set(first) == {"ckan", "govuk", "ea_engagement"}
    assert all(h for h, _ in first.values())
    assert first["govuk"][1]["count"] == 210
    assert not create.called  # a baseline alerts nothing

    assert _run(conn) == 0
    assert _state(conn) == first
    assert not create.called
    runs = conn.execute(
        "SELECT status, rows_written FROM ingestion_runs ORDER BY run_id"
    ).fetchall()
    assert runs == [("ok", 3), ("ok", 0)]


@pytest.mark.db
@respx.mock
def test_new_dataset_opens_issue_with_the_diff(conn, monkeypatch):
    _token(monkeypatch)
    _mock_sources()
    create = _mock_github()
    _run(conn)
    respx.reset()
    _mock_sources(ckan=_ckan_with_new_dataset())
    create = _mock_github()
    assert _run(conn) == 0
    assert create.call_count == 1
    sent = json.loads(create.calls[0].request.content)
    assert sent["title"] == "🚨 New UK PFAS data detected (2026-12-18)"
    assert "PFAS in groundwater 2026" in sent["body"] and "**New** (1)" in sent["body"]
    assert "GOV.UK" not in sent["body"]  # unchanged watches are not listed
    assert sent["labels"] == ["new-data"]
    assert "00000000-0000-0000-0000-000000000001" in _state(conn)["ckan"][1]["items"]
    # the change is now the baseline
    respx.reset()
    _mock_sources(ckan=_ckan_with_new_dataset())
    create = _mock_github()
    assert _run(conn) == 0 and not create.called


@pytest.mark.db
@respx.mock
def test_failed_alert_keeps_state_for_retry(conn, monkeypatch):
    _token(monkeypatch)
    _mock_sources()
    _mock_github()
    _run(conn)
    before = _state(conn)["ckan"]
    respx.reset()
    _mock_sources(ckan=_ckan_with_new_dataset())
    _mock_github(post_status=500)
    with pytest.raises(RuntimeError, match="alert issue"):
        _run(conn)
    assert _state(conn)["ckan"] == before
    respx.reset()
    _mock_sources(ckan=_ckan_with_new_dataset())
    create = _mock_github()
    assert _run(conn) == 0 and create.call_count == 1


@pytest.mark.db
@respx.mock
def test_without_token_changed_state_is_not_committed(conn):
    _mock_sources()
    _run(conn)  # baseline is fine without a token
    before = _state(conn)
    respx.reset()
    _mock_sources(ckan=_ckan_with_new_dataset())
    assert _run(conn) == 0
    assert _state(conn) == before


@pytest.mark.db
@respx.mock
def test_blocked_page_is_recorded_and_skipped(conn, monkeypatch):
    _token(monkeypatch)
    _mock_sources()
    create = _mock_github()
    _run(conn)
    good = _state(conn)["ea_engagement"]
    respx.reset()
    _mock_sources(html_status=403, html="Forbidden")
    create = _mock_github()
    assert _run(conn) == 0
    h, extra = _state(conn)["ea_engagement"]
    assert extra["status"] == "blocked" and extra["http_status"] == 403
    assert h == good[0] and extra["items"] == good[1]["items"]  # last good items kept
    assert not create.called
    # unblocked again with the same content: no alert, status back to ok
    respx.reset()
    _mock_sources()
    create = _mock_github()
    assert _run(conn) == 0 and not create.called
    assert _state(conn)["ea_engagement"][1]["status"] == "ok"


@pytest.mark.db
@respx.mock
def test_source_error_fails_run_but_keeps_other_watches(conn, monkeypatch):
    _token(monkeypatch)
    _mock_sources(ckan_status=404)
    _mock_github()
    with pytest.raises(RuntimeError, match="ckan: HTTP 404"):
        _run(conn)
    assert set(_state(conn)) == {"govuk", "ea_engagement"}
    assert conn.execute("SELECT status FROM ingestion_runs").fetchone()[0] == "error"
    # resume: the next run baselines ckan and doesn't re-process the others as changes
    respx.reset()
    _mock_sources()
    create = _mock_github()
    assert _run(conn) == 0 and not create.called
    assert set(_state(conn)) == {"ckan", "govuk", "ea_engagement"}


@pytest.mark.db
@respx.mock
def test_deadline_stops_between_watches_and_resumes(conn, clock):
    _mock_sources()
    calls = {"n": 0}
    real = w.FETCHERS["ckan"]

    def slow_ckan(http, cfg):
        calls["n"] += 1
        clock.advance(120)  # past a 1-minute deadline
        return real(http, cfg)

    w.FETCHERS["ckan"] = slow_ckan
    try:
        assert _run(conn, deadline_min=1, clock=clock) == 0
    finally:
        w.FETCHERS["ckan"] = real
    assert set(_state(conn)) == {"ckan"}
    assert conn.execute("SELECT status FROM ingestion_runs").fetchone()[0] == "partial"
    assert _run(conn, watches=["govuk", "ea_engagement"]) == 0
    assert set(_state(conn)) == {"ckan", "govuk", "ea_engagement"}
