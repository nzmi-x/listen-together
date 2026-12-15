"""fix-svc brief items 13-20: focused guards (offline fakes only)."""
import asyncio
import json
import time

import httpx
import pytest

from origin.resolver import Resolver, Track, fallback_candidates, score_match
from origin.warm import qhash, clean, Warmer
from origin.ytdlp import YtDlpProvider
from tests.test_fallback import Stub, trk

VID = "hX9S94XsySk"
KEY = f"ytm:track:{VID}"


def T(provider, id, title, artist, dur=None, isrc=None):
    return Track(key=f"{provider}:{id}", provider=provider, id=str(id), title=title, artist=artist,
                 album="", duration_ms=dur, isrc=isrc)


# ---- 13 wrong-song guards ------------------------------------------------------------------------------------
def test_fallback_rejects_wrong_artist_same_title_and_duration():
    meta = T("qobuz", "1", "Stay", "Rihanna", dur=240_000)
    wrong = T("mono", "w", "Stay", "Ariana Grande", dur=240_100)
    right = T("mono", "r", "Stay", "Rihanna", dur=240_200)
    assert [t.id for t in fallback_candidates([wrong, right], meta)] == ["r"]


def test_fallback_no_artist_unknown_duration_variant_rejected():
    meta = T("qobuz", "1", "Stay (Live)", "", dur=240_000)
    variant_unknown = T("mono", "v", "Stay", "Anyone", dur=None)
    exact_unknown = T("mono", "e", "Stay (Live)", "Anyone", dur=None)
    exact_known = T("mono", "k", "Stay (Live)", "Anyone", dur=240_050)
    assert [t.id for t in fallback_candidates([variant_unknown, exact_unknown, exact_known], meta)] == ["k"]


def test_score_match_unknown_duration_requires_full_title():
    cand = T("mono", "v", "Stay - Remix", "Rihanna", dur=None)
    assert score_match(cand, title="Stay", artist="Rihanna", duration_ms=240_000, isrc=None) is None
    exact = T("mono", "e", "Stay", "Rihanna", dur=None)
    got = score_match(exact, title="Stay", artist="Rihanna", duration_ms=240_000, isrc=None)
    assert got is not None and got[0] == "title"


# ---- 15 breaker on read/pool timeout -----------------------------------------------------------------------
async def test_read_timeout_opens_breaker():
    req = httpx.Request("GET", "http://x/")
    slow = Stub("qobuz", [], dead={"*"}, error=httpx.ReadTimeout("slow", request=req))
    r = Resolver([slow])
    with pytest.raises(httpx.ReadTimeout):
        await r._call(slow, slow.resolve, "1")
    assert r.circuit_open("qobuz")


async def test_pool_timeout_opens_breaker():
    req = httpx.Request("GET", "http://x/")
    slow = Stub("mono", [], dead={"*"}, error=httpx.PoolTimeout("pool", request=req))
    r = Resolver([slow])
    with pytest.raises(httpx.PoolTimeout):
        await r._call(slow, slow.resolve, "1")
    assert r.circuit_open("mono")


async def test_search_other_is_bounded():
    class Slow(Stub):
        search_timeout = 0.05
        async def search(self, q):
            await asyncio.sleep(5)
            return []
    r = Resolver([Slow("mono", [])], search_timeout=0.05)
    meta = T("qobuz", "1", "Stay", "Rihanna", dur=240_000)
    out = await asyncio.wait_for(r._search_other(r.providers[0], meta), timeout=2)
    assert out == []


# ---- 18 verify memo keying/expiry --------------------------------------------------------------------------
async def test_verify_memo_headers_and_expiry():
    calls = []
    async def fake_verifier(url, headers):
        from origin.flac import Verdict
        calls.append((url, dict(headers)))
        return Verdict(False, "flac")
    now = [1000.0]
    r = Resolver([], clock=lambda: now[0])
    r.verifier = fake_verifier
    await r.verify("http://x/a", {"A": "1"})
    await r.verify("http://x/a", {"A": "1"})
    assert len(calls) == 1
    await r.verify("http://x/a", {"A": "2"})
    assert len(calls) == 2
    now[0] += 601
    await r.verify("http://x/a", {"A": "1"})
    assert len(calls) == 3


# ---- 17 ytdlp -------------------------------------------------------------------------------------------------
class Runner:
    def __init__(self, error=None, delay=0.0):
        self.error, self.delay, self.calls = error, delay, []
    async def __call__(self, argv, timeout):
        self.calls.append(argv)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        vid = argv[-1].split("=")[-1]
        body = {"title": "Stay", "artist": "Rihanna", "duration": 240}
        return 0, json.dumps(body), ""


async def test_fetch_metadata_oserror_is_failure_not_raise():
    p = YtDlpProvider(runner=Runner(error=OSError("boom")))
    assert await p.fetch_metadata(KEY) is None


async def test_fetch_metadata_dedups_inflight_and_id_is_video_id():
    p = YtDlpProvider(runner=Runner(delay=0.05))
    a, b = await asyncio.gather(p.fetch_metadata(KEY), p.fetch_metadata(KEY))
    assert a is not None and b is not None and a.id == VID and a.key == KEY
    assert len(p._meta_inflight) == 0


# ---- 19 warmer ------------------------------------------------------------------------------------------------
def test_qhash_includes_duration_and_isrc():
    assert qhash("Stay", "Rihanna", 240_000, "ABC") != qhash("Stay", "Rihanna", 241_000, "ABC")
    assert qhash("Stay", "Rihanna", 240_000, "ABC") != qhash("Stay", "Rihanna", 240_000, "DEF")
    assert qhash("Stay", "Rihanna", 240_000, "ABC") == qhash("stay", "rihanna", 240_000, "abc")
    j = clean({"title": "Stay", "artist": "Rihanna", "durationMs": 240_000, "isrc": "ABC"})
    assert j["h"] == qhash("Stay", "Rihanna", 240_000, "ABC")


def test_failed_expires_after_24h(tmp_path):
    cache = type("C", (), {"get": lambda self, k: None, "count": lambda self: 0, "max_bytes": 0})()
    w = Warmer(cache, lambda *a: None, lambda: None, lambda: None, path=tmp_path / "warm.json", limit=10)
    job = clean({"title": "Stay", "artist": "Rihanna", "durationMs": 240_000})
    w.failed[job["h"]] = {"job": job, "reason": "x", "at": time.time() - 25 * 3600}
    r = w.enqueue([{"title": "Stay", "artist": "Rihanna", "durationMs": 240_000}])
    assert r["queued"] == 1


def test_batch_never_overshoots_limit(tmp_path):
    cache = type("C", (), {"get": lambda self, k: None, "count": lambda self: 0, "max_bytes": 0})()
    w = Warmer(cache, lambda *a: None, lambda: None, lambda: None, path=tmp_path / "warm.json", limit=2)
    with pytest.raises(Exception):
        w.enqueue([{"title": f"T{i}", "artist": "A", "durationMs": 1} for i in range(5)])
    assert len(w.pending) == 2
