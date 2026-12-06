import httpx
import pytest
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.resolver import Resolved, Track
from tests.conftest import range_transport


class FakeResolver:
    def __init__(self):
        self.t = {"mono:flac": "/flac", "mono:mp4": "/mp4", "mono:hires": "/hires"}

    async def search(self, q):
        return [Track(key=k, provider="mono", id=k.split(":")[1], title=k, artist="a", album="", duration_ms=1)
                for k in self.t]

    async def resolve(self, key, hint=None):
        return Resolved(url="http://up" + self.t[key], headers={"X-Up": "1"})


@pytest.fixture
def env(cd_flac, hires_flac, aac_mp4):
    seen = []
    client = httpx.AsyncClient(transport=range_transport(
        {"/flac": cd_flac, "/hires": hires_flac, "/mp4": aac_mp4}, seen))
    app = create_app(resolver=FakeResolver(), client=client, token="tok", cache=None)
    return TestClient(app), seen


def test_manifest_shape(env):
    c, _ = env
    r = c.get("/addon/tok/manifest.json")
    assert r.status_code == 200
    m = r.json()
    assert m["id"] and m["name"]
    assert {x if isinstance(x, str) else x["name"] for x in m["resources"]} == {"search", "stream"}
    assert m["allowDownloads"] == 1 and m["checkValidLossless"] == 0
    assert "bitchordAuth" not in m


def test_token_enforced(env):
    c, _ = env
    for p in ("manifest.json", "search?q=x", "stream/mono:flac", "audio/mono:flac"):
        assert c.get(f"/addon/nope/{p}").status_code == 404


def test_default_token_is_dev(monkeypatch):
    monkeypatch.delenv("LISTEN_TOKEN", raising=False)
    assert TestClient(create_app(resolver=FakeResolver())).get("/addon/dev/manifest.json").status_code == 200


def test_healthz(env):
    assert env[0].get("/healthz").json() == {"ok": True}


def test_search(env):
    r = env[0].get("/addon/tok/search", params={"q": "x"})
    assert r.status_code == 200
    assert {t["key"] for t in r.json()["tracks"]} == {"mono:flac", "mono:mp4", "mono:hires"}


def test_stream_hires(env):
    r = env[0].get("/addon/tok/stream/mono:hires").json()
    assert r["format"] == "flac" and r["sampleRate"] == 88200 and r["bitDepth"] == 24
    assert r["url"] == "http://up/hires" and r["headers"] == {"X-Up": "1"} and r["quality"]


def test_stream_never_labels_mp4_as_flac(env):
    r = env[0].get("/addon/tok/stream/mono:mp4")
    body = r.json()
    assert body.get("format") != "flac"
    assert "flac" not in r.text.lower()
    assert body.get("sampleRate") is None or body["format"] != "flac"


def test_audio_relay_forwards_range_and_headers(env, cd_flac):
    c, seen = env
    r = c.get("/addon/tok/audio/mono:flac", headers={"Range": "bytes=10-19"})
    assert r.status_code == 206 and r.content == cd_flac[10:20]
    assert r.headers["content-range"] == f"bytes 10-19/{len(cd_flac)}"
    relayed = [s for s in seen if s.headers.get("range") == "bytes=10-19"]
    assert relayed and relayed[0].headers["x-up"] == "1"
    assert r.headers["content-type"] == "audio/flac"


def test_audio_relay_full(env, cd_flac):
    r = env[0].get("/addon/tok/audio/mono:flac")
    assert r.status_code == 200 and r.content == cd_flac and r.headers["content-type"] == "audio/flac"


def test_audio_relay_never_flac_for_mp4(env, aac_mp4):
    c, _ = env
    for hdr in ({}, {"Range": "bytes=100-199"}):
        r = c.get("/addon/tok/audio/mono:mp4", headers=hdr)
        assert r.headers["content-type"] != "audio/flac"
        assert r.headers["content-type"] in ("audio/mp4", "application/octet-stream")


def test_head_stream_matches_get(env):
    c, _ = env
    g = c.get("/addon/tok/stream/mono:hires")
    h = c.head("/addon/tok/stream/mono:hires")
    assert h.status_code == g.status_code == 200 and h.content == b""
    assert h.headers["content-type"] == g.headers["content-type"]
    assert int(h.headers["content-length"]) == len(g.content)
    assert c.head("/addon/tok/stream/mono:mp4").status_code == 502
    assert c.head("/addon/nope/stream/mono:hires").status_code == 404


def test_head_audio_matches_get(env, cd_flac):
    c, _ = env
    g = c.get("/addon/tok/audio/mono:flac")
    h = c.head("/addon/tok/audio/mono:flac")
    assert h.status_code == 200 and h.content == b""
    assert h.headers["content-type"] == "audio/flac" == g.headers["content-type"]
    assert h.headers["accept-ranges"] == "bytes"
    assert int(h.headers["content-length"]) == len(cd_flac)
    hr = c.head("/addon/tok/audio/mono:flac", headers={"Range": "bytes=0-9"})
    assert hr.status_code == 206 and hr.content == b""
    assert hr.headers["content-range"] == f"bytes 0-9/{len(cd_flac)}"
    assert int(hr.headers["content-length"]) == 10


def test_head_audio_mp4_never_flac_and_token_enforced(env):
    c, _ = env
    assert c.head("/addon/tok/audio/mono:mp4").headers["content-type"] != "audio/flac"
    assert c.head("/addon/nope/audio/mono:flac").status_code == 404
