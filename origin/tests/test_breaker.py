"""Per-provider circuit breaker (429 / connection failure), /match fall-through. Offline, fake clock."""
import httpx
import pytest
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.resolver import BREAKER_TTL_S, RETRY_429_S, NoProvider, Resolver
from origin.tracks import TrackIndex
from tests.conftest import range_transport
from tests.test_fallback import Stub, http_error, trk


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


def mk(providers, clk):
    return Resolver(providers, clock=clk, sleep=clk.sleep)


async def test_429_retries_once_then_opens_and_skips_without_a_request():
    clk = Clock()
    n = Stub("netease", [trk("netease", "9")], dead={"*"}, error=http_error(429))
    r = mk([n], clk)
    with pytest.raises(NoProvider):
        await r.resolve("netease:9")
    assert len(n.resolved) == 2 and clk.slept == [RETRY_429_S]        # one retry, then the breaker opens
    assert r.circuit_open("netease") == "HTTP 429"
    with pytest.raises(NoProvider) as e2:
        await r.resolve("netease:9")
    assert len(n.resolved) == 2                                       # skipped: no new request
    assert await r.search("x") == [] and n.queries == []
    assert {"provider": "netease", "error": "circuit open: HTTP 429"} in e2.value.body()["tried"]


async def test_breaker_closes_after_ttl_and_a_success_clears_it():
    clk = Clock()
    n = Stub("netease", [trk("netease", "9")], dead={"9"}, error=http_error(429))
    r = mk([n], clk)
    with pytest.raises(NoProvider):
        await r.resolve("netease:9")
    clk.t += BREAKER_TTL_S - 1
    assert r.circuit_open("netease")
    clk.t += 1
    assert r.circuit_open("netease") is None                          # TTL elapsed
    n.dead.clear()
    assert (await r.resolve("netease:9")).provider == "netease"
    assert r.open_providers() == {} and not r.suspect("netease")


async def test_a_429_that_clears_on_retry_does_not_open_the_breaker():
    clk = Clock()

    class Flaky(Stub):
        async def resolve(self, id):
            if not self.resolved:
                self.resolved.append(id)
                raise http_error(429)
            return await super().resolve(id)

    r = mk([Flaky("netease")], clk)
    assert (await r.resolve("netease:9")).provider == "netease"
    assert r.circuit_open("netease") is None and clk.slept == [RETRY_429_S]


async def test_connection_failure_opens_without_retry_but_a_404_does_not():
    clk = Clock()
    dead = Stub("qobuz", [], dead={"*"}, error=httpx.ConnectError("refused"))
    nf = Stub("mono", [], dead={"*"})                                  # 404
    r = mk([dead, nf], clk)
    for key in ("qobuz:1", "mono:1"):
        with pytest.raises(NoProvider):
            await r.resolve(key)
    assert r.circuit_open("qobuz") == "ConnectError" and r.circuit_open("mono") is None
    assert clk.slept == []


def match_env(tmp_path, cd_flac, clk, q_error=None):
    q = Stub("qobuz", [trk("qobuz", "1", title="Get Lucky", dur=248_000, isrc=None)], dead={"*"} if q_error else (),
             error=q_error)
    n = Stub("netease", [trk("netease", "7", title="Get Lucky", dur=None, isrc=None)])
    idx = TrackIndex(tmp_path / "tracks.json")
    client = httpx.AsyncClient(transport=range_transport({"/qobuz/1": cd_flac, "/netease/7": cd_flac}))
    app = create_app(resolver=mk([q, n], clk), client=client, token="t", index=idx)
    return TestClient(app), q, n


BODY = {"title": "Get Lucky", "artist": "Daft Punk", "durationMs": 248_000}


def test_match_falls_through_qobuz_to_netease_when_qobuz_is_open(tmp_path, cd_flac):
    clk = Clock()
    c, q, n = match_env(tmp_path, cd_flac, clk, q_error=http_error(429))
    c.get("/addon/t/stream/qobuz:1")                                   # a real 429 opens qobuz's breaker
    assert q.resolved                                                  # (it was asked, and answered 429)
    calls = len(q.resolved) + len(q.queries)
    j = c.post("/addon/t/match", json=BODY).json()
    assert j["key"] == "netease:7"
    assert len(q.resolved) + len(q.queries) == calls                   # qobuz not contacted again


def test_match_does_not_trust_a_cached_row_whose_provider_went_bad(tmp_path, cd_flac):
    clk = Clock()
    c, q, _n = match_env(tmp_path, cd_flac, clk)
    assert c.post("/addon/t/match", json=BODY).json()["key"] == "qobuz:1"   # healthy: qobuz wins, row cached
    q.dead, q.error = {"*"}, http_error(404, "TRACK_UNAVAILABLE")           # then qobuz stops serving (not a 429)
    c.get("/addon/t/stream/qobuz:1")                                        # the failure is observed on /stream
    j = c.post("/addon/t/match", json=BODY).json()
    assert j["key"] == "netease:7"                                          # stale row re-verified and dropped


def test_no_match_404_body_names_the_skipped_provider(tmp_path, cd_flac):
    clk = Clock()
    c, q, n = match_env(tmp_path, cd_flac, clk)
    n.tracks = []
    q.tracks = []
    q.dead, q.error = {"*"}, http_error(429)
    # trip qobuz via a stream request, then ask /match for something nobody has
    assert c.get("/addon/t/stream/qobuz:1").status_code == 404
    out = c.post("/addon/t/match", json=BODY)
    assert out.status_code == 404
    assert out.json()["skipped"] == [{"provider": "qobuz", "error": "circuit open: HTTP 429"}]
    s = c.get("/addon/t/stream/qobuz:1")
    assert {"provider": "qobuz", "error": "circuit open: HTTP 429"} in s.json()["tried"]
