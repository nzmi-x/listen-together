"""Provider layer: priority list, aggregate search, strict FLAC resolve, LISTEN_PROVIDERS."""
import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from origin import flac
from origin.app import create_app
from origin.cache import Cache
from origin.resolver import (ArcodProvider, MonochromeAddonProvider, NoProvider, Resolver, Track, build_providers,
                             merge_rows, same_song)
from tests.conftest import range_transport
from tests.test_fallback import Stub, trk

GL_Q = Track(key="qobuz:1", provider="qobuz", id="1", title="Get Lucky (Radio Edit)", artist="Daft Punk", album="",
             duration_ms=247_000, isrc="USQX91300809", bit_depth=24, sample_rate=96000)
GL_M = Track(key="mono:m1", provider="mono", id="m1", title="Get Lucky (Radio Edit) [feat. Pharrell Williams]",
             artist="Daft Punk, Pharrell Williams, Nile Rodgers", album="", duration_ms=247_632,
             isrc="USQX91300809", bit_depth=16, sample_rate=44100)
REMIX = Track(key="mono:m2", provider="mono", id="m2", title="Get Lucky - Daft Punk Remix", artist="Daft Punk",
              album="", duration_ms=632_690)


class Slow(Stub):
    def __init__(self, name, delay, tracks=()):
        super().__init__(name, tracks)
        self.delay = delay

    async def search(self, q):
        await asyncio.sleep(self.delay)
        return await super().search(q)


# ---- aggregate search --------------------------------------------------------------------------------------------
async def test_aggregate_search_dedupes_the_same_song_and_keeps_the_best_copy():
    r = Resolver([Stub("qobuz", [GL_Q]), Stub("mono", [GL_M, REMIX])])
    rows = await r.search("get lucky")
    assert [t.key for t in rows] == ["qobuz:1", "mono:m2"]          # same song merged, the remix is a different song
    best = rows[0]
    assert best.provider == "qobuz" and best.also == ("mono:m1",)    # hi-res copy wins, other source is listed
    assert best.to_json()["sources"] == ["qobuz:1", "mono:m1"] and best.to_json()["bitDepth"] == 24


def test_merge_prefers_higher_quality_even_from_a_lower_priority_provider_and_ties_go_to_priority():
    hires_mono = Track(**{**GL_M.__dict__, "bit_depth": 24, "sample_rate": 192000})
    assert merge_rows([[GL_Q], [hires_mono]])[0].key == "mono:m1"
    unknown = Track(**{**GL_Q.__dict__, "bit_depth": 0, "sample_rate": 0})
    unknown_m = Track(**{**GL_M.__dict__, "bit_depth": 0, "sample_rate": 0})
    assert merge_rows([[unknown], [unknown_m]])[0].key == "qobuz:1"


def test_same_song_rules():
    assert same_song(GL_Q, GL_M)
    assert not same_song(GL_Q, REMIX)                                          # duration
    other = Track(**{**GL_M.__dict__, "isrc": None, "artist": "Someone Else", "key": "mono:z"})
    assert not same_song(Track(**{**GL_Q.__dict__, "isrc": None}), other)      # different lead artist
    assert not same_song(GL_Q, Track(**{**GL_M.__dict__, "duration_ms": 251_000, "isrc": None}))


async def test_a_slow_provider_does_not_delay_the_merge_past_the_timeout():
    r = Resolver([Stub("qobuz", [GL_Q]), Slow("mono", 30, [GL_M])], search_timeout=0.2)
    t0 = time.monotonic()
    rows = await r.search("get lucky")
    assert time.monotonic() - t0 < 1.5 and [t.key for t in rows] == ["qobuz:1"] and rows[0].also == ()


async def test_failing_provider_contributes_nothing_and_parallel_not_serial():
    class Boom(Stub):
        async def search(self, q):
            raise httpx.ConnectError("down")

    r = Resolver([Boom("qobuz"), Slow("mono", 0.3, [GL_M])])
    t0 = time.monotonic()
    rows = await r.search("x")
    assert [t.key for t in rows] == ["mono:m1"]
    r2 = Resolver([Slow("qobuz", 0.3, [GL_Q]), Slow("mono", 0.3, [GL_M])])
    t0 = time.monotonic()
    await r2.search("y")
    assert time.monotonic() - t0 < 0.55                                         # ran concurrently


async def test_merged_search_is_cached_for_60_seconds_keyed_by_the_query():
    now = [0.0]
    q = Stub("qobuz", [GL_Q])
    r = Resolver([q], clock=lambda: now[0])
    await r.search("Get  Lucky")
    await r.search("get lucky")
    assert len(q.queries) == 1
    now[0] = 61
    await r.search("get lucky")
    assert len(q.queries) == 2
    empty = Stub("qobuz", [])
    r2 = Resolver([empty], clock=lambda: now[0])
    await r2.search("z")
    await r2.search("z")
    assert len(empty.queries) == 2                                               # empty answers are not pinned


# ---- config -------------------------------------------------------------------------------------------------------
def test_listen_providers_selects_order_and_ignores_unknown_and_duplicates(monkeypatch):
    c = httpx.AsyncClient()
    assert [p.name for p in build_providers(c)] == ["netease", "qobuz", "mono"]  # default "netease,qobuz,monochrome"
    assert [type(p) for p in build_providers(c)][1:] == [ArcodProvider, MonochromeAddonProvider]
    assert [p.name for p in build_providers(c, "monochrome, qobuz")] == ["mono", "qobuz"]   # order = priority
    assert [p.name for p in build_providers(c, "qobuz,nope,,QOBUZ")] == ["qobuz"]
    assert [p.name for p in build_providers(c, "monochrome,monochrome-direct")] == ["mono"]
    monkeypatch.setenv("LISTEN_PROVIDERS", "qobuz")
    assert [p.name for p in Resolver.default(c).providers] == ["qobuz"]


async def test_a_disabled_provider_is_never_contacted(monkeypatch):
    hosts = []

    def h(req: httpx.Request):
        hosts.append(req.url.host)
        return httpx.Response(200, json={"data": {"tracks": {"items": []}}})

    monkeypatch.setenv("LISTEN_PROVIDERS", "qobuz")
    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        r = Resolver.default(c)
        await r.search("anything")
        with pytest.raises(NoProvider):
            await r.resolve("mono:1")
    assert set(hosts) == {"arcod.xyz"}


async def test_monochrome_addon_provider_parses_search_and_stream_reply():
    def h(req: httpx.Request):
        if req.url.path == "/search":
            return httpx.Response(200, json={"tracks": [
                {"id": "158233189067153408", "title": "Get Lucky (Radio Edit)", "artist": "Daft Punk, Pharrell",
                 "duration": 247.63, "isrc": "USQX91300809", "format": "flac", "audioQuality": "LOSSLESS",
                 "artworkURL": "http://a/x.jpg"},
                {"id": "9", "title": "AAC only", "artist": "x", "duration": 1, "format": "aac"}]})
        assert req.url.path == "/stream/158233189067153408"
        return httpx.Response(200, json={"url": "https://tracks.monochrome.st/track/1582", "format": "flac",
                                         "sampleRate": 44100, "bitDepth": 16, "headers": {"User-Agent": "UA"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        p = MonochromeAddonProvider(c, "https://addon.example/")
        [t] = await p.search("q")
        assert (t.key, t.duration_ms, t.bit_depth, t.sample_rate, t.isrc) == ("mono:158233189067153408", 247_630,
                                                                             16, 44100, "USQX91300809")
        r = await p.resolve(t.id)
        assert r.url.endswith("/track/1582") and r.headers == {"User-Agent": "UA"}


# ---- strict stream: fallthrough, magic bytes, cache -----------------------------------------------------------------
def app_env(tmp_path, files, q_tracks, m_tracks, q_dead=(), cache=True):
    q, m = Stub("qobuz", q_tracks, dead=q_dead), Stub("mono", m_tracks)
    calls = []
    inner = range_transport(files).handler

    def handler(req):
        calls.append(req.url.path)
        return inner(req)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    kw = {"cache": Cache(tmp_path / "c", max_bytes=10**10)} if cache else {}
    resolver = Resolver([q, m])
    app = create_app(resolver=resolver, client=client, token="t", **kw)
    app.state.resolver, app.state.client = resolver, client
    return TestClient(app), q, m, calls, app


def test_stream_falls_through_to_the_next_provider_when_the_first_fails(tmp_path, cd_flac):
    c, q, m, *_ = app_env(tmp_path, {"/mono/m1": cd_flac}, [GL_Q], [GL_M], q_dead={"1"})
    c.get("/addon/t/search", params={"q": "get lucky"})
    j = c.get("/addon/t/stream/qobuz:1").json()
    assert j["provider"] == "mono" and j["url"] == "http://up/mono/m1" and q.resolved == ["1"]


def test_mp4_labelled_flac_is_rejected_and_the_next_provider_serves(tmp_path, cd_flac, aac_mp4):
    c, q, m, calls, _ = app_env(tmp_path, {"/qobuz/1": aac_mp4, "/mono/m1": cd_flac}, [GL_Q], [GL_M])
    c.get("/addon/t/search", params={"q": "get lucky"})
    j = c.get("/addon/t/stream/qobuz:1").json()
    assert j["provider"] == "mono" and j["format"] == "flac"                 # qobuz's mp4 never reached the client
    assert "/qobuz/1" in calls and q.resolved == ["1"] and m.resolved == ["m1"]


def test_only_mp4_available_is_502_and_nothing_is_cached(tmp_path, aac_mp4):
    c, q, m, calls, app = app_env(tmp_path, {"/qobuz/1": aac_mp4, "/mono/m1": aac_mp4}, [GL_Q], [GL_M])
    c.get("/addon/t/search", params={"q": "get lucky"})
    r = c.get("/addon/t/stream/qobuz:1")
    assert r.status_code == 502 and r.json()["detected"] == "mp4" and "url" not in r.json()
    assert c.get("/addon/t/prefetch/qobuz:1").status_code == 202
    time.sleep(0.2)
    assert app.state.cache.count() == 0 and not [f for f in app.state.cache.blobs.iterdir()]


def _verified(app):
    app.state.resolver.verifier = lambda u, h: flac.verify(u, h, client=app.state.client)


async def test_prefetch_skips_a_provider_serving_mp4_and_caches_the_verified_flac(tmp_path, cd_flac, aac_mp4):
    c, q, m, calls, app = app_env(tmp_path, {"/qobuz/1": aac_mp4, "/mono/m1": cd_flac}, [GL_Q], [GL_M])
    c.get("/addon/t/search", params={"q": "get lucky"})
    _verified(app)  # the app does this when it serves a request; here we call the cache directly
    cache = app.state.cache
    p = await cache.prefetch(GL_Q, app.state.resolver, client=app.state.client)
    assert p is not None and p.read_bytes() == cd_flac and cache.count() == 1


# ---- /match across providers ------------------------------------------------------------------------------------
def test_match_uses_a_track_only_a_secondary_provider_has(tmp_path, cd_flac):
    c, q, m, *_ = app_env(tmp_path, {"/mono/m1": cd_flac}, [], [GL_M])
    j = c.post("/addon/t/match", json={"title": "Get Lucky (Radio Edit)", "artist": "Daft Punk",
                                       "durationMs": 247_000, "isrc": "USQX91300809"}).json()
    assert j["key"] == "mono:m1" and j["matchedBy"] == "isrc" and j["quality"]["bitDepth"] == 16
    assert q.queries == ["USQX91300809"] and m.queries == ["USQX91300809"]       # both searched, ISRC first


def test_match_prefers_the_primary_when_both_have_it_and_skips_the_title_query_after_an_isrc_hit(tmp_path, cd_flac):
    c, q, m, *_ = app_env(tmp_path, {"/qobuz/1": cd_flac, "/mono/m1": cd_flac}, [GL_Q], [GL_M])
    j = c.post("/addon/t/match", json={"title": "Get Lucky (Radio Edit)", "artist": "Daft Punk",
                                       "durationMs": 247_000, "isrc": "USQX91300809"}).json()
    assert j["key"] == "qobuz:1" and q.queries == ["USQX91300809"]
