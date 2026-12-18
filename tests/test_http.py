import httpx
import pytest
import respx

from agents._common import Http, user_agent

URL = "https://example.test/api"


def make(**kw):
    sleeps = []
    return Http(polite_delay_s=0, sleep=sleeps.append, **kw), sleeps


@respx.mock
def test_retries_503_then_succeeds():
    route = respx.get(URL).mock(
        side_effect=[httpx.Response(503), httpx.Response(503), httpx.Response(200, json={"ok": 1})]
    )
    http, sleeps = make()
    assert http.get_json(URL) == {"ok": 1}
    assert route.call_count == 3
    assert len(sleeps) == 2


@respx.mock
def test_honours_retry_after_seconds():
    respx.get(URL).mock(
        side_effect=[httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200)]
    )
    http, sleeps = make()
    http.get(URL)
    assert sleeps == [7.0]


@respx.mock
def test_gives_up_after_five_attempts():
    route = respx.get(URL).mock(return_value=httpx.Response(502))
    http, _ = make()
    with pytest.raises(httpx.HTTPStatusError):
        http.get(URL)
    assert route.call_count == 5


@respx.mock
def test_retries_connection_errors():
    route = respx.get(URL).mock(side_effect=[httpx.ConnectError("boom"), httpx.Response(200)])
    http, _ = make()
    http.get(URL)
    assert route.call_count == 2


@respx.mock
def test_no_retry_on_404():
    route = respx.get(URL).mock(return_value=httpx.Response(404))
    http, _ = make()
    with pytest.raises(httpx.HTTPStatusError):
        http.get(URL)
    assert route.call_count == 1


@respx.mock
def test_polite_delay_between_requests():
    respx.get(URL).mock(return_value=httpx.Response(200))
    sleeps = []
    http = Http(polite_delay_s=5, sleep=sleeps.append)
    http.get(URL)
    http.get(URL)
    assert len(sleeps) == 1 and 4 < sleeps[0] <= 5


@respx.mock
def test_user_agent(monkeypatch):
    route = respx.get(URL).mock(return_value=httpx.Response(200))
    http, _ = make()
    http.get(URL)
    assert route.calls[0].request.headers["User-Agent"].startswith("UK-PFAS-Research-Bot/1.0")
    monkeypatch.setenv("BOT_CONTACT", "bot@example.org")
    assert user_agent() == "UK-PFAS-Research-Bot/1.0 (+mailto:bot@example.org)"


@respx.mock
def test_download_streams_to_disk_with_sha(tmp_path):
    body = b"x" * 3_000_000
    respx.get(URL).mock(side_effect=[httpx.Response(503), httpx.Response(200, content=body)])
    http, _ = make()
    path, sha, n = http.download(URL, tmp_path / "f.bin")
    import hashlib

    assert n == len(body) and path.read_bytes() == body
    assert sha == hashlib.sha256(body).hexdigest()
    assert not (tmp_path / "f.bin.part").exists()
