import hashlib

import httpx

from origin.cache import Cache
from origin.resolver import Track
from tests.conftest import range_transport


def _track(i: str) -> Track:
    return Track(key=f"mono:{i}", provider="mono", id=i, title="t", artist="a", album="", duration_ms=1000)


class FakeResolver:
    async def resolve(self, key):
        from origin.resolver import Resolved
        return Resolved(url=f"http://up/{key.split(':')[1]}", headers={})


async def test_prefetch_content_addressed_and_idempotent(tmp_path, cd_flac):
    c = Cache(tmp_path, max_bytes=10**9)
    async with httpx.AsyncClient(transport=range_transport({"/1": cd_flac})) as http:
        p = await c.prefetch(_track("1"), FakeResolver(), client=http)
    assert p.read_bytes() == cd_flac
    assert p.name == hashlib.sha256(cd_flac).hexdigest()
    assert c.get("mono:1") == p


async def test_prefetch_refuses_non_flac(tmp_path, aac_mp4):
    c = Cache(tmp_path, max_bytes=10**9)
    async with httpx.AsyncClient(transport=range_transport({"/1": aac_mp4})) as http:
        assert await c.prefetch(_track("1"), FakeResolver(), client=http) is None
    assert c.get("mono:1") is None


def test_lru_eviction(tmp_path):
    c = Cache(tmp_path, max_bytes=250)
    for i, k in enumerate("abc"):
        c.put(f"k:{k}", bytes([i]) * 100)
    # 300 > 250: oldest (a) evicted
    assert c.get("k:a") is None and c.get("k:b") and c.get("k:c")
    c.get("k:b")  # touch b -> c is now LRU
    c.put("k:d", b"d" * 100)
    assert c.get("k:c") is None and c.get("k:b") and c.get("k:d")
    assert c.size() <= 250


def test_default_ceiling_and_location(monkeypatch, tmp_path):
    from origin import cache
    assert cache.DEFAULT_MAX_BYTES == 20 * 1024**3
    monkeypatch.setenv("HOME", str(tmp_path))
    assert str(cache.default_root()).endswith(".cache/listen-together")
