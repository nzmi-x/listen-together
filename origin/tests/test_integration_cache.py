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
    assert c.get("/addon/t/prefetch/mono:hires").json() == {"status": "cached"}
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
