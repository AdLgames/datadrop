import httpx
import respx

from agents._common import due_source_reviews, open_or_update_issue

API = "https://api.github.com/repos/o/r"


def _env(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")


@respx.mock
def test_comments_on_existing_issue(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{API}/issues").mock(
        return_value=httpx.Response(
            200, json=[{"number": 7, "title": "⚠️ Neon storage above 800 MB (x)", "html_url": "u7"}]
        )
    )
    comment = respx.post(f"{API}/issues/7/comments").mock(return_value=httpx.Response(201))
    create = respx.post(f"{API}/issues").mock(return_value=httpx.Response(201))
    url = open_or_update_issue(
        title="⚠️ Neon storage above 800 MB (y)", match="Neon storage above 800 MB", body="b"
    )
    assert url == "u7" and comment.called and not create.called


@respx.mock
def test_creates_issue_when_none_open(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{API}/issues").mock(
        return_value=httpx.Response(
            200,
            json=[
                {"number": 1, "title": "other", "html_url": "u1"},
                {
                    "number": 2,
                    "title": "Neon storage above 800 MB",
                    "html_url": "u2",
                    "pull_request": {},
                },
            ],
        )
    )
    create = respx.post(f"{API}/issues").mock(
        return_value=httpx.Response(201, json={"html_url": "new"})
    )
    assert (
        open_or_update_issue(title="Neon storage above 800 MB", body="b", labels=["storage"])
        == "new"
    )
    assert create.calls[0].request.content and b"storage" in create.calls[0].request.content


def test_no_token_is_a_noop():
    assert open_or_update_issue(title="t", body="b") is None


@respx.mock
def test_api_failure_never_raises(monkeypatch):
    _env(monkeypatch)
    respx.get(f"{API}/issues").mock(return_value=httpx.Response(500))
    assert open_or_update_issue(title="t", body="b") is None


def test_due_source_reviews():
    import datetime as dt

    due = due_source_reviews(dt.date(2027, 6, 1))
    assert ("ons_lad_2026", dt.date(2027, 6, 30)) in due
    assert all(d <= dt.date(2027, 7, 1) for _, d in due)
    assert due_source_reviews(dt.date(2027, 1, 1)) == []
