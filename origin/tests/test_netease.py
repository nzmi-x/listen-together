"""NetEase via gdstudio: offline, recorded JSON fixtures, MockTransport only (no network, no subprocess)."""
import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.resolver import (
    NETEASE_UA,
    NeatProvider,
    ProviderError,
    Resolver,
    build_providers,
    fallback_candidates,
    match_candidates,
    score_match,
)
from tests.conftest import range_transport
from tests.test_fallback import Stub, trk
from tests.test_ytdlp import KEY, VID, FakeRunner, ytdlp

FIX = Path(__file__).parent / "fixtures" / "netease"
load = lambda n: json.loads((FIX / n).read_text())
FLAC_PATH = "/2026/abc/x.flac"


def gd_transport(url_fixture="url_flac.json", files=None, seen=None):
    audio = range_transport(files or {})

    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(req)
        if req.url.host == "music-api.gdstudio.xyz":
            t = req.url.params.get("types")
            return httpx.Response(200, json=load("search.json") if t == "search" else load(url_fixture))
        return audio.handle_request(req)

    return httpx.MockTransport(handler)


def provider(**kw):
    return NeatProvider(httpx.AsyncClient(transport=gd_transport(**kw)))


# ---- provider ----------------------------------------------------------------------------------------------------

async def test_search_maps_rows_and_sends_the_documented_query():
    seen = []
    rows = await provider(seen=seen).search("out of time")
    q = seen[0].url.params
    assert (q["types"], q["source"], q["name"]) == ("search", "netease", "out of time")
    a, b = rows
    assert (a.key, a.provider, a.id, a.title, a.artist, a.album) == (
        "netease:1909926053", "netease", "1909926053", "Out of Time", "The Weeknd", "Dawn FM")
    assert a.duration_ms is None and a.cover is None and a.isrc is None
    assert b.artist == "A, B" and a.to_json()["durationMs"] is None


async def test_resolve_returns_url_and_desktop_ua():
    seen = []
    r = await provider(seen=seen).resolve("1909926053")
    assert r.url.endswith("/x.flac") and r.headers == {"User-Agent": NETEASE_UA}
    assert "Mozilla/5.0" in NETEASE_UA and "X11" in NETEASE_UA
    q = seen[0].url.params
    assert (q["types"], q["source"], q["id"], q["br"]) == ("url", "netease", "1909926053", "999000")


@pytest.mark.parametrize("fixture,why", [("url_lossy.json", "br 320"), ("url_missing.json", "no url")])
async def test_resolve_rejects_lossy_or_missing(fixture, why):
    with pytest.raises(ProviderError, match=why):
        await provider(url_fixture=fixture).resolve("1")


async def test_resolve_rejects_non_object_and_http_error():
    t = httpx.MockTransport(lambda r: httpx.Response(200, json=[]))
    with pytest.raises(ProviderError):
        await NeatProvider(httpx.AsyncClient(transport=t)).resolve("1")
    t = httpx.MockTransport(lambda r: httpx.Response(500))
    with pytest.raises(httpx.HTTPStatusError):
        await NeatProvider(httpx.AsyncClient(transport=t)).resolve("1")


async def test_timeouts_are_15s_and_a_hang_becomes_a_provider_error():
    p = provider()
    assert p.search_timeout == p.resolve_timeout == 15.0

    async def hang(req):
        await asyncio.sleep(5)

    class Hang(httpx.AsyncBaseTransport):
        handle_async_request = staticmethod(hang)

    fast = NeatProvider(httpx.AsyncClient(transport=Hang()), timeout=0.05)
    with pytest.raises(ProviderError, match="timeout"):
        await fast.resolve("1")
    with pytest.raises(ProviderError, match="timeout"):
        await fast.search("x")


async def test_resolver_gives_netease_its_own_search_bound_not_the_4s_default():
    seen = []

    class Slow(Stub):
        search_timeout = 0.5

        async def search(self, q):
            seen.append(q)
            await asyncio.sleep(0.1)
            return [trk("slow", "1")]

    r = Resolver([Slow("slow")], search_timeout=0.01)
    assert len(await r.search_all("x")) == 1 and [len(x) for x in await r.search_all("x")] == [1] and seen


# ---- order -------------------------------------------------------------------------------------------------------

def test_default_order_is_qobuz_monochrome_netease_then_ytdlp_last_resort(monkeypatch):
    monkeypatch.delenv("LISTEN_PROVIDERS", raising=False)
    r = Resolver.default(httpx.AsyncClient())
    assert [p.name for p in r.providers] == ["qobuz", "mono", "netease"]
    assert [type(p) for p in r.providers][-1] is NeatProvider and r.lossy.name == "ytdlp"
    assert [p.name for p in build_providers(httpx.AsyncClient(), "netease")] == ["netease"]


# ---- unknown durations -------------------------------------------------------------------------------------------

def nrow(dur=None, **kw):
    return trk("netease", "9", title="Get Lucky", dur=dur, isrc=None, **kw)


@pytest.mark.parametrize("dur", [None, 0])
def test_unknown_duration_is_tolerated_everywhere(dur):
    t = nrow(dur)
    assert match_candidates([t], duration_ms=248_000, title="Get Lucky") == [t]
    assert fallback_candidates([t], trk("qobuz", "1", title="Get Lucky", dur=248_000)) == [t]
    assert fallback_candidates([trk("qobuz", "1", title="Get Lucky", dur=248_000)], nrow(dur)) != []
    kind, score = score_match(t, title="Get Lucky", artist="Daft Punk", duration_ms=248_000, isrc=None)
    assert kind == "title" and 0.7 <= score < 1.0          # usable, but never beats a close known duration
    known = score_match(nrow(248_000), title="Get Lucky", artist="Daft Punk", duration_ms=248_000, isrc=None)
    assert known[1] > score


def test_known_durations_keep_the_tolerance():
    far = nrow(300_000)
    assert match_candidates([far], duration_ms=248_000) == []
    assert fallback_candidates([far], trk("qobuz", "1", title="Get Lucky", dur=248_000)) == []
    assert score_match(far, title="Get Lucky", artist="Daft Punk", duration_ms=248_000, isrc=None) is None
    assert score_match(nrow(251_500), title="Get Lucky", artist="Daft Punk", duration_ms=248_000, isrc=None) is None
    assert score_match(nrow(250_900), title="Get Lucky", artist="Daft Punk", duration_ms=248_000, isrc=None)


# ---- /match end to end -------------------------------------------------------------------------------------------

def test_match_serves_a_netease_row_with_unknown_duration(tmp_path, cd_flac):
    q, m = Stub("qobuz", [], dead={"*"}), Stub("mono", [])
    seen = []
    client = httpx.AsyncClient(transport=gd_transport(files={FLAC_PATH: cd_flac}, seen=seen))
    # the fixture search row is "Out of Time" by The Weeknd; duration unknown
    r = Resolver([q, m, NeatProvider(client)])
    c = TestClient(create_app(resolver=r, client=client, token="t"))
    j = c.post("/addon/t/match", json={"title": "Out of Time", "artist": "The Weeknd", "durationMs": 214_000}).json()
    assert j["key"] == "netease:1909926053" and j["matchedBy"] == "title" and j["score"] >= 0.7
    assert j["quality"] == {"bitDepth": 16, "sampleRate": 44100}      # proven from the real bytes
    ranges = [x for x in seen if x.url.path == FLAC_PATH]
    assert ranges and all(x.headers["user-agent"] == NETEASE_UA for x in ranges)


def test_match_rejects_netease_when_the_bytes_are_not_flac(tmp_path, aac_mp4):
    client = httpx.AsyncClient(transport=gd_transport(files={FLAC_PATH: aac_mp4}))
    r = Resolver([NeatProvider(client)])
    c = TestClient(create_app(resolver=r, client=client, token="t"))
    resp = c.post("/addon/t/match", json={"title": "Out of Time", "artist": "The Weeknd", "durationMs": 214_000})
    assert resp.status_code == 404


# ---- yt-dlp stays last -------------------------------------------------------------------------------------------

async def test_ytdlp_runs_only_after_netease_also_failed():
    same = {"title": "Out of Time", "artist": "The Weeknd", "dur": 214_000, "isrc": None}
    q = Stub("qobuz", [trk("qobuz", "1", **same)], dead={"*"})
    m = Stub("mono", [trk("mono", "m1", **same)], dead={"*"})
    run = FakeRunner()
    ne = provider(url_fixture="url_missing.json")
    hint = trk("ytm", f"track:{VID}", title="Out of Time", artist="The Weeknd", dur=214_000, isrc=None)
    r = Resolver([q, m, ne], lossy=ytdlp(run))
    got = await r.resolve(KEY, hint=hint, allow_lossy=True)
    assert got.provider == "ytdlp" and len(run.calls) == 1
    assert q.resolved == ["1"] and m.resolved == ["m1"]           # both lossless providers were tried first


async def test_ytdlp_is_skipped_when_netease_serves():
    q, m = Stub("qobuz", [], dead={"*"}), Stub("mono", [])
    run = FakeRunner()
    hint = trk("ytm", f"track:{VID}", title="Out of Time", artist="The Weeknd", dur=214_000, isrc=None)
    r = Resolver([q, m, provider()], lossy=ytdlp(run))
    got = await r.resolve(KEY, hint=hint, allow_lossy=True)
    assert (got.provider, got.key) == ("netease", "netease:1909926053") and run.calls == []
