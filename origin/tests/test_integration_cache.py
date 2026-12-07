import pytest
import httpx
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.cache import Cache
from tests.conftest import range_transport
from tests.test_app import FakeResolver


def _app(tmp_path, files, hits):
    inner = range_transport(files)

    def handler(req):
        if req.headers.get("range") != "bytes=0-65535":  # not a verify probe
            hits.append(req.url.path)
        return inner.handler(req)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cache = Cache(tmp_path, max_bytes=10**9)
    return create_app(resolver=FakeResolver(), client=client, token="t", cache=cache), cache


def test_second_audio_call_served_from_cache(tmp_path, cd_flac):
    upstream = []
    app, cache = _app(tmp_path, {"/flac": cd_flac}, upstream)
    c = TestClient(app)
    r1 = c.get("/addon/t/audio/mono:flac")
    assert r1.content == cd_flac and r1.headers["x-cache"] == "miss"
    assert cache.get("mono:flac") is not None  # background warm finished
    n = len(upstream)
    r2 = c.get("/addon/t/audio/mono:flac")
    assert r2.content == cd_flac and r2.headers["x-cache"] == "hit"
    assert r2.headers["content-type"] == "audio/flac"
    assert app.state.stats == {"cache_hits": 1, "cache_misses": 1}
    assert len(upstream) == n  # no upstream traffic on the hit
    r3 = c.get("/addon/t/audio/mono:flac", headers={"Range": "bytes=10-19"})
    assert r3.status_code == 206 and r3.content == cd_flac[10:20] and r3.headers["x-cache"] == "hit"


def test_prefetch_populates_cache(tmp_path, cd_flac):
    app, cache = _app(tmp_path, {"/hires": cd_flac}, [])
    c = TestClient(app)
    assert cache.get("mono:hires") is None
    assert c.get("/addon/t/prefetch/mono:hires").json() == {"status": "queued"}
    assert cache.get("mono:hires") is not None
    assert c.get("/addon/t/prefetch/mono:hires").json() == {
        "status": "cached", "bitDepth": 16, "sampleRate": 44100, "format": "flac", "audioQuality": "16-bit/44.1kHz"}
    assert c.get("/addon/t/audio/mono:hires").headers["x-cache"] == "hit"
    assert c.get("/addon/nope/prefetch/mono:hires").status_code == 404


def test_non_flac_is_never_cached(tmp_path, aac_mp4):
    app, cache = _app(tmp_path, {"/mp4": aac_mp4}, [])
    c = TestClient(app)
    c.get("/addon/t/audio/mono:mp4")
    c.get("/addon/t/prefetch/mono:mp4")
    assert cache.get("mono:mp4") is None


def test_head_audio_on_cache_hit(tmp_path, cd_flac):
    app, cache = _app(tmp_path, {"/flac": cd_flac}, [])
    c = TestClient(app)
    c.get("/addon/t/audio/mono:flac")
    h = c.head("/addon/t/audio/mono:flac")
    assert h.status_code == 200 and h.content == b"" and h.headers["x-cache"] == "hit"
    assert int(h.headers["content-length"]) == len(cd_flac) and h.headers["accept-ranges"] == "bytes"


# ---- /audio access log --------------------------------------------------------------------------------------------
def _audio_env(tmp_path, cd_flac):
    from origin.app import create_app
    from origin.cache import Cache
    from tests.test_app import FakeResolver
    client = httpx.AsyncClient(transport=range_transport({"/flac": cd_flac}))
    app = create_app(resolver=FakeResolver(), client=client, token="tok", cache=Cache(tmp_path, max_bytes=10**9))
    return TestClient(app)


def test_audio_requests_are_logged_one_line_each(tmp_path, cd_flac, caplog):
    c = _audio_env(tmp_path, cd_flac)
    with caplog.at_level("INFO", logger="origin.audio"):
        r = c.get("/addon/tok/audio/mono:flac", headers={"Range": "bytes=0-99", "User-Agent": "ExoPlayer/1.2",
                                                       "X-Request-Id": "abc123"})
        assert r.status_code == 206
        c.get("/addon/tok/audio/mono:flac", headers={"Range": "bytes=10-"})
    lines = [m for m in caplog.messages if m.startswith("audio rid")]
    assert len(lines) == 2
    a = lines[0]
    assert "rid=abc123" in a and "GET key=mono:flac" in a and "range=bytes=0-99" in a and "ua=ExoPlayer/1.2" in a
    assert "-> 206" in a and "sent=100 len=100" in a and f"total={len(cd_flac)}" in a and "cache=miss" in a
    assert "tok" not in a.replace("ExoPlayer", "").replace("total", "")                  # the token is never logged
    assert "cache=hit" in lines[1] and f"sent={len(cd_flac) - 10}" in lines[1]
    assert not [m for m in caplog.messages if "DROPPED" in m]


def test_other_paths_are_not_logged_and_behaviour_is_unchanged(tmp_path, cd_flac, caplog):
    c = _audio_env(tmp_path, cd_flac)
    with caplog.at_level("INFO", logger="origin.audio"):
        assert c.get("/healthz").json() == {"ok": True}
        assert c.get("/addon/tok/search", params={"q": "x"}).status_code == 200
    assert not [m for m in caplog.messages if m.startswith("audio")]


async def test_a_client_that_drops_mid_body_is_logged_as_dropped(caplog):
    from origin.accesslog import AudioLog

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 206, "headers": [
            (b"content-length", b"1000"), (b"content-range", b"bytes 0-999/5000"), (b"x-cache", b"hit")]})
        await send({"type": "http.response.body", "body": b"x" * 300, "more_body": True})
        raise ConnectionResetError("client went away")

    sent = []

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "method": "GET", "path": "/addon/tok/audio/qobuz:42",
             "headers": [(b"range", b"bytes=0-999"), (b"user-agent", b"Dalvik")]}
    with caplog.at_level("INFO", logger="origin.audio"), pytest.raises(ConnectionResetError):
        await AudioLog(app)(scope, lambda: None, send)
    msgs = caplog.messages
    assert any("-> 206 cache=hit sent=300 len=1000 total=5000" in m for m in msgs)
    d = next(m for m in msgs if "DROPPED" in m)
    assert "key=qobuz:42" in d and "range=bytes=0-999" in d and "sent=300 of 1000" in d and "ConnectionResetError" in d
