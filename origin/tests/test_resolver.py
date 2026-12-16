import json

import httpx

from origin.resolver import ArcodProvider, MonochromeProvider, Resolver, Track

ARCOD_SEARCH = {"success": True, "data": {"albums": {"items": []}, "tracks": {"items": [
    {"id": 9140031, "title": "Get Lucky", "duration": 369, "isrc": "X1",
     "performer": {"name": "Daft Punk"}, "album": {"title": "RAM", "image": {"large": "http://c/l.jpg"}},
     "maximum_bit_depth": 24, "maximum_sampling_rate": 88.2, "streamable": True}]}}}
MONO_SEARCH = {"tracks": [{"id": "154", "title": "Weird Fishes", "artistNames": ["Radiohead"],
                           "duration": 318186, "isrc": "G1", "artwork": "http://a/x.jpg", "playable": True}]}


def mk(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_arcod_search_and_resolve():
    def h(r: httpx.Request):
        if r.url.path == "/api/search":
            return httpx.Response(200, json=ARCOD_SEARCH)
        if r.url.path == "/api/player/stream/9140031":
            assert r.url.params["quality"] == "27"
            return httpx.Response(200, json={"url": "https://api.arcod.xyz/v2/stream/play?t=x", "mimeType": "audio/flac"})
        return httpx.Response(404)

    async with mk(h) as c:
        p = ArcodProvider(c)
        [t] = await p.search("q")
        assert t.key == "qobuz:9140031" and t.duration_ms == 369000 and t.artist == "Daft Punk"
        r = await p.resolve("9140031")
        assert r.url.endswith("t=x") and r.headers == {}


async def test_monochrome_search_and_resolve():
    def h(r: httpx.Request):
        return httpx.Response(200, json=MONO_SEARCH)

    async with mk(h) as c:
        p = MonochromeProvider(c)
        [t] = await p.search("q")
        assert t == Track(key="mono:154", provider="mono", id="154", title="Weird Fishes", artist="Radiohead",
                          album="", duration_ms=318186, isrc="G1", cover="http://a/x.jpg")
        assert (await p.resolve("154")).url == "https://tracks.monochrome.st/track/154"


async def test_chain_falls_back_when_primary_fails_or_empty():
    def h(r: httpx.Request):
        if r.url.host == "arcod.xyz":
            return httpx.Response(503)
        return httpx.Response(200, json=MONO_SEARCH)

    async with mk(h) as c:
        res = Resolver([ArcodProvider(c), MonochromeProvider(c)])
        tracks = await res.search("q")
        assert [t.key for t in tracks] == ["mono:154"]
        assert (await res.resolve("mono:154")).url.endswith("/track/154")


async def test_mono_resolve_carries_playback_session(monkeypatch):
    monkeypatch.delenv("MONO_SESSION", raising=False)
    async with httpx.AsyncClient() as c:
        plain = await MonochromeProvider(c).resolve("42")
        assert plain.url.endswith("/track/42") and "?s=" not in plain.url
        withsess = await MonochromeProvider(c, session="S3SS").resolve("42")
        assert withsess.url.endswith("/track/42?s=S3SS")
        monkeypatch.setenv("MONO_SESSION", "ENV1")
        envsess = await MonochromeProvider(c).resolve("42")
        assert envsess.url.endswith("/track/42?s=ENV1")
