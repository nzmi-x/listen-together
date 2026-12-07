import asyncio
import hashlib

import httpx
import pytest
from fastapi.testclient import TestClient

from origin import flac
from origin.app import create_app
from origin.cache import Cache
from origin.library import Library
from origin.resolver import (ArcodProvider, NoProvider, ProviderError, Resolved, Resolver, Track, base_title,
                             fallback_candidates)
from tests.conftest import range_transport

sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731


def trk(provider, id, title="Get Lucky (Radio Edit)", artist="Daft Punk", dur=247_000, isrc="ISRC1"):
    return Track(key=f"{provider}:{id}", provider=provider, id=str(id), title=title, artist=artist, album="",
                 duration_ms=dur, isrc=isrc)


def http_error(status, code=None):
    req = httpx.Request("GET", "http://x/secret-token")
    body = {"code": code} if code else {}
    return httpx.HTTPStatusError("boom", request=req, response=httpx.Response(status, json=body, request=req))


class Stub:
    """A provider double. `dead` ids raise `error`; everything else resolves to http://up/<name>/<id>."""

    def __init__(self, name, tracks=(), dead=(), error=None):
        self.name, self.tracks, self.dead = name, list(tracks), set(dead)
        self.error = error or http_error(404, "TRACK_UNAVAILABLE")
        self.resolved: list[str] = []
        self.queries: list[str] = []

    async def search(self, q):
        self.queries.append(q)
        return list(self.tracks)

    async def resolve(self, id):
        self.resolved.append(id)
        if id in self.dead or "*" in self.dead:
            raise self.error
        return Resolved(url=f"http://up/{self.name}/{id}", headers={"X-P": self.name})


Q = trk("qobuz", "1")                                              # what Arcod lists but will not serve
M = trk("mono", "m1", title="Get Lucky (Radio Edit) [feat. Pharrell]", dur=247_632)


def pair(**kw):
    q = Stub("qobuz", [Q], dead={"1"}, **kw)
    m = Stub("mono", [M])
    return q, m, Resolver([q, m])


# ---- resolver ------------------------------------------------------------------------------------------------
async def test_primary_404_falls_back_to_the_other_provider_using_search_metadata():
    q, m, r = pair()
    await r.search("daft punk")                                    # remembers qobuz:1's metadata
    got = await r.resolve("qobuz:1")
    assert (got.provider, got.key, got.url) == ("mono", "mono:m1", "http://up/mono/m1")
    assert got.headers == {"X-P": "mono"} and q.resolved == ["1"] and m.resolved == ["m1"]
    assert m.queries[:2] == ["daft punk", "ISRC1"]                 # aggregate search hit it too; then fallback: ISRC first


async def test_fallback_works_from_a_hint_without_any_prior_search():
    q, m, r = pair()
    got = await r.resolve("qobuz:1", hint=Q)
    assert got.provider == "mono" and got.url.endswith("/mono/m1")


async def test_a_working_primary_is_used_as_is_and_reports_itself():
    q = Stub("qobuz", [Q])
    r = Resolver([q, Stub("mono", [M])])
    got = await r.resolve("qobuz:1")
    assert (got.provider, got.key, got.url) == ("qobuz", "qobuz:1", "http://up/qobuz/1")


async def test_falls_back_on_5xx_and_on_a_reply_without_url_too():
    q, m, r = pair(error=http_error(503))
    assert (await r.resolve("qobuz:1", hint=Q)).provider == "mono"
    seen = []

    def h(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={"mimeType": "audio/flac"})   # 200 but no "url"

    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        with pytest.raises(ProviderError):
            await ArcodProvider(c).resolve("1")
        r2 = Resolver([ArcodProvider(c), Stub("mono", [M])])
        assert (await r2.resolve("qobuz:1", hint=Q)).provider == "mono"


async def test_both_fail_gives_no_provider_with_a_tried_list_and_no_leaked_urls():
    q = Stub("qobuz", [Q], dead={"1"})
    m = Stub("mono", [M], dead={"m1"}, error=http_error(500))
    r = Resolver([q, m])
    with pytest.raises(NoProvider) as e:
        await r.resolve("qobuz:1", hint=Q)
    body = e.value.body()
    assert body["error"] == "no provider can serve qobuz:1"
    assert body["tried"] == [{"provider": "qobuz", "error": "HTTP 404 TRACK_UNAVAILABLE"},
                             {"provider": "mono", "error": "HTTP 500"}]
    assert "secret-token" not in str(body)


async def test_no_metadata_means_no_fallback_search_and_says_so():
    q, m, r = pair()
    with pytest.raises(NoProvider) as e:
        await r.resolve("qobuz:1")
    assert [t["provider"] for t in e.value.tried] == ["qobuz", "*"] and m.queries == []


async def test_no_match_on_the_fallback_provider_is_reported():
    q = Stub("qobuz", [Q], dead={"1"})
    m = Stub("mono", [trk("mono", "x", title="Something Else", isrc=None)])
    with pytest.raises(NoProvider) as e:
        await Resolver([q, m]).resolve("qobuz:1", hint=Q)
    assert e.value.tried[-1]["provider"] == "mono" and "no match" in e.value.tried[-1]["error"]


async def test_cached_provider_choice_means_the_dead_primary_is_not_retried():
    q, m, r = pair()
    for _ in range(3):
        assert (await r.resolve("qobuz:1", hint=Q)).provider == "mono"
    assert q.resolved == ["1"]                    # tried once, ever
    assert m.resolved == ["m1"] * 3               # but the fallback URL is re-resolved each time (signed URLs expire)


async def test_cache_expires_so_a_recovered_primary_is_picked_up_again():
    now = [1000.0]
    q = Stub("qobuz", [Q], dead={"1"})
    r = Resolver([q, Stub("mono", [M])], clock=lambda: now[0])
    await r.resolve("qobuz:1", hint=Q)
    now[0] += 599
    await r.resolve("qobuz:1")
    assert q.resolved == ["1"]
    q.dead.clear()
    now[0] += 2
    assert (await r.resolve("qobuz:1")).provider == "qobuz" and q.resolved == ["1", "1"]


async def test_a_cached_fallback_that_then_fails_falls_through_the_whole_chain_again():
    q, m, r = pair()
    await r.resolve("qobuz:1", hint=Q)
    m.dead.add("m1")
    q.dead.clear()
    assert (await r.resolve("qobuz:1")).provider == "qobuz"


@pytest.mark.parametrize("dur,ok", [(247_000, True), (249_000, True), (245_000, True), (249_001, False), (244_999, False)])
async def test_fallback_respects_the_2000ms_duration_rule(dur, ok):
    q = Stub("qobuz", [Q], dead={"1"})
    m = Stub("mono", [trk("mono", "d", title="Get Lucky", dur=dur, isrc=None)])
    r = Resolver([q, m])
    if ok:
        assert (await r.resolve("qobuz:1", hint=Q)).key == "mono:d"
    else:
        with pytest.raises(NoProvider):
            await r.resolve("qobuz:1", hint=Q)


def test_fallback_candidates_ranking_and_safety():
    cands = [
        trk("mono", "wrong-song", title="Instant Crush", dur=247_100, isrc="OTHER"),     # same length, other song
        trk("mono", "remix", title="Get Lucky - Daft Punk Remix", dur=247_500, isrc="OTHER"),  # core title matches
        trk("mono", "far", title="Get Lucky", dur=252_000, isrc=None),                   # too long
        trk("mono", "isrc", title="Totally Different Name", dur=246_500, isrc="isrc1"),  # same ISRC: identity proven
        trk("mono", "exact", title="Get Lucky (Radio Edit)", dur=247_900, isrc=None),
    ]
    assert [t.id for t in fallback_candidates(cands, Q)] == ["isrc", "exact", "remix"]
    assert base_title("Get Lucky (Radio Edit - feat. P) [X]") == "get lucky" == base_title("GET LUCKY - 2013 Remaster")


async def test_unknown_provider_prefix_still_falls_back_with_a_hint():
    q = Stub("qobuz", [Q])
    m = Stub("mono", [M])
    r = Resolver([q, m])
    got = await r.resolve("foreign:9", hint=trk("foreign", "9"))
    assert got.provider == "qobuz"                 # first provider that has it


# ---- app: /stream, /audio ------------------------------------------------------------------------------------------
@pytest.fixture
def app_env(cd_flac, aac_mp4):
    q, m, r = pair()
    files = {"/mono/m1": cd_flac}
    client = httpx.AsyncClient(transport=range_transport(files))
    app = create_app(resolver=r, client=client, token="t")
    return TestClient(app), q, m, files


def test_stream_serves_via_fallback_and_says_which_provider(app_env):
    c, q, m, _ = app_env
    c.get("/addon/t/search", params={"q": "daft punk"})            # the client searched first, as Melo does
    j = c.get("/addon/t/stream/qobuz:1").json()
    assert j["provider"] == "mono" and j["format"] == "flac" and j["url"] == "http://up/mono/m1"
    assert j["bitDepth"] == 16 and j["sampleRate"] == 44100 and j["headers"] == {"X-P": "mono"}
    assert set(j) == {"url", "format", "quality", "audioQuality", "sampleRate", "bitDepth", "headers", "provider"}
    assert j["audioQuality"] == "16-bit/44.1kHz"


def test_stream_accepts_metadata_hints_for_keys_the_server_never_saw(app_env):
    c, *_ = app_env
    bare = c.get("/addon/t/stream/qobuz:1")
    assert bare.status_code == 404 and bare.json()["tried"][-1]["provider"] == "*"
    hint = {"title": "Get Lucky (Radio Edit)", "artist": "Daft Punk", "durationMs": 247000}
    ok = c.get("/addon/t/stream/qobuz:1", params=hint)
    assert ok.status_code == 200 and ok.json()["provider"] == "mono"
    assert c.head("/addon/t/stream/qobuz:1", params=hint).status_code == 200


def test_a_working_primary_reports_its_own_provider(cd_flac):
    q = Stub("qobuz", [Q])
    client = httpx.AsyncClient(transport=range_transport({"/qobuz/1": cd_flac}))
    c = TestClient(create_app(resolver=Resolver([q, Stub("mono", [M])]), client=client, token="t"))
    assert c.get("/addon/t/stream/qobuz:1").json()["provider"] == "qobuz"


def test_nothing_can_serve_it_is_404_with_error_and_tried(app_env):
    c, q, m, files = app_env
    m.dead.add("m1")
    m.error = http_error(404)
    c.get("/addon/t/search", params={"q": "x"})
    for path in ("stream", "audio"):
        r = c.get(f"/addon/t/{path}/qobuz:1")
        assert r.status_code == 404
        assert r.json() == {"error": "no provider can serve qobuz:1",
                            "tried": [{"provider": "qobuz", "error": "HTTP 404 TRACK_UNAVAILABLE"},
                                      {"provider": "mono", "error": "HTTP 404"}]}
        assert r.headers["cache-control"] == "no-store"
    assert c.get("/addon/nope/stream/qobuz:1").status_code == 404 and "tried" not in c.get("/addon/nope/stream/qobuz:1").text


def test_audio_relay_uses_the_same_fallback_with_range(app_env, cd_flac):
    c, q, m, _ = app_env
    c.get("/addon/t/search", params={"q": "x"})
    r = c.get("/addon/t/audio/qobuz:1", headers={"Range": "bytes=4-13"})
    assert r.status_code == 206 and r.content == cd_flac[4:14] and r.headers["content-type"] == "audio/flac"
    full = c.get("/addon/t/audio/qobuz:1")
    assert full.content == cd_flac
    h = c.head("/addon/t/audio/qobuz:1")
    assert h.status_code == 200 and int(h.headers["content-length"]) == len(cd_flac)
    assert q.resolved == ["1"]                                     # the dead primary was asked exactly once


def test_fallback_that_serves_lossy_bytes_is_never_labelled_flac(aac_mp4):
    q, m, r = pair()
    client = httpx.AsyncClient(transport=range_transport({"/mono/m1": aac_mp4}))
    c = TestClient(create_app(resolver=r, client=client, token="t"))
    h = {"title": "Get Lucky (Radio Edit)", "artist": "Daft Punk", "durationMs": 247000}
    s = c.get("/addon/t/stream/qobuz:1", params=h)
    assert s.status_code == 502 and s.json()["detected"] == "mp4" and "provider" not in s.json()
    a = c.get("/addon/t/audio/qobuz:1", params=h)
    assert a.headers["content-type"] == "audio/mp4"


# ---- ingest -------------------------------------------------------------------------------------------------------------
BODY = {"title": "Get Lucky (Radio Edit)", "artist": "Daft Punk", "album": "RAM", "durationMs": 247_000, "isrc": "ISRC1"}


def ingest_env(tmp_path, upstream):
    q, m, r = pair()
    cache = Cache(tmp_path / "c", max_bytes=10**9)
    lib = Library(tmp_path / "lib.json")
    app = create_app(resolver=r, client=httpx.AsyncClient(transport=range_transport(upstream)), token="t",
                     cache=cache, library=lib)
    return TestClient(app), q, m, cache, lib


def test_ingest_uses_the_fallback_when_the_qobuz_copy_is_blocked(tmp_path, cd_flac):
    c, q, m, cache, lib = ingest_env(tmp_path, {"/mono/m1": cd_flac})
    j = c.post("/addon/t/ingest", json=BODY).json()
    assert j == {"status": "ingested", "quality": {"bitDepth": 16, "sampleRate": 44100}, "key": "qobuz:1"}
    e = lib.get("qobuz:1")
    assert e["digest"] == sha(cd_flac) and e["lossy"] is False and e["source"] == "isrc:qobuz:1@mono"
    assert c.get("/addon/t/library/qobuz:1").content == cd_flac


def test_lossy_only_fallback_is_still_marked_lossy(tmp_path, aac_mp4):
    c, q, m, cache, lib = ingest_env(tmp_path, {"/mono/m1": aac_mp4})
    j = c.post("/addon/t/ingest", json=BODY).json()
    assert j == {"status": "lossy", "quality": None, "key": "qobuz:1"}
    e = lib.get("qobuz:1")
    assert e["lossy"] is True and e["quality"] is None and cache.blob(e["digest"]).read_bytes() == aac_mp4
    got = c.get("/addon/t/library/qobuz:1")
    assert got.content == aac_mp4 and got.headers["content-type"] == "audio/mp4"   # never audio/flac
    again = c.post("/addon/t/ingest", json=BODY).json()                              # idempotent for lossy
    assert again["status"] == "lossy" and lib.get("qobuz:1") == e


def test_a_flac_source_url_beats_a_lossy_provider_copy(tmp_path, aac_mp4, cd_flac):
    c, q, m, cache, lib = ingest_env(tmp_path, {"/mono/m1": aac_mp4, "/src.flac": cd_flac})
    j = c.post("/addon/t/ingest", json={**BODY, "key": "qobuz:1", "sourceUrl": "http://up/src.flac"}).json()
    assert j["status"] == "ingested" and lib.get("qobuz:1")["source"] == "sourceUrl"


def test_ingest_with_no_provider_able_to_serve_is_not_found(tmp_path, cd_flac):
    c, q, m, cache, lib = ingest_env(tmp_path, {"/mono/m1": cd_flac})
    m.dead.add("m1")
    m.error = http_error(404)
    r = c.post("/addon/t/ingest", json=BODY)
    assert r.status_code == 404 and r.json()["status"] == "not_found" and lib.all() == {}


def test_sniff_detects_other_lossy_containers():
    assert flac.sniff(b"ID3\x04\x00") == "mp3" and flac.sniff(b"\xff\xfb\x90\x00") == "mp3"
    assert flac.sniff(b"fLaC") == "flac" and flac.sniff(b"OggS") == "ogg"


# ---- real upstreams, skipped by default (`uv run pytest -m network`) -----------------------------------------------------
@pytest.mark.network
async def test_real_qobuz_8767428_is_served_via_monochrome_and_is_real_flac():
    async with httpx.AsyncClient(follow_redirects=True, timeout=60) as http:
        r = Resolver.default(http)
        primary = r.providers[0]
        try:
            await primary.resolve("8767428")
            pytest.skip("Arcod serves qobuz:8767428 now; the fallback is not exercised")
        except (httpx.HTTPError, ProviderError):
            pass
        tracks = await r.search("daft punk get lucky")
        if "qobuz:8767428" not in {t.key for t in tracks}:  # search results drift; use what it returned before
            print("search did not list qobuz:8767428; using its known metadata")
            r.remember(Track(key="qobuz:8767428", provider="qobuz", id="8767428", album="",
                             title="Get Lucky (Radio Edit - feat. Pharrell Williams and Nile Rodgers)",
                             artist="Daft Punk ft. Pharrell Williams", duration_ms=247_000, isrc="USQX91300809"))
        got = await r.resolve("qobuz:8767428")
        print("served by", got.provider, got.key, got.url)
        assert got.provider == "mono"
        for attempt in range(4):  # Monochrome intermittently hangs/times out; the resolve above is what is under test
            v = await flac.verify(got.url, got.headers, client=http)
            if v.ok:
                break
            print(f"verify attempt {attempt + 1} failed ({v.format}); retrying")
            await asyncio.sleep(3)
        assert v.ok and v.format == "flac"
        print("fallback bits:", v.info.bit_depth, "/", v.info.sample_rate)
        # Measured 2026-12-07: Monochrome serves this one as 24/44.1, not CD 16/44.1. Assert "at least CD".
        assert v.info.bit_depth >= 16 and v.info.sample_rate >= 44100
