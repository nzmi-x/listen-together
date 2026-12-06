import hashlib
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.cache import Cache
from origin.library import Library
from origin.resolver import Resolved, Track
from tests.conftest import range_transport

sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731


def trk(id, dur, title="Song", artist="Band", isrc=None):
    return Track(key=f"qobuz:{id}", provider="qobuz", id=str(id), title=title, artist=artist, album="",
                 duration_ms=dur, isrc=isrc)


class StubResolver:
    """`searches[q]` -> tracks the primary (Qobuz) provider returns; `files[id]` -> upstream path."""

    def __init__(self):
        self.searches: dict[str, list[Track]] = {}
        self.files: dict[str, str] = {}
        self.queries: list[str] = []
        self.remembered: list[Track] = []

    def remember(self, *tracks):
        self.remembered.extend(tracks)

    async def search_primary(self, q):
        self.queries.append(q)
        return self.searches.get(q, [])

    async def search(self, q):
        return await self.search_primary(q)

    async def resolve(self, key, hint=None):
        return Resolved(url="http://up" + self.files[key.split(":")[1]], headers={})


BODY = {"title": "Song", "artist": "Band", "album": "LP", "durationMs": 200_000, "isrc": "ISRC1"}


@pytest.fixture
def env(tmp_path, cd_flac, hires_flac, aac_mp4):
    files = {"/cd": cd_flac, "/hires": hires_flac, "/aac": aac_mp4, "/src.flac": cd_flac}
    r = StubResolver()
    r.files = {"cd": "/cd", "hires": "/hires", "wrong": "/hires", "near": "/cd", "exact": "/hires",
               "a": "/cd", "b": "/hires"}
    cache = Cache(tmp_path / "c", max_bytes=10**9)
    lib = Library(tmp_path / "lib.json")
    cache.protected = lib.digests
    client = httpx.AsyncClient(transport=range_transport(files))
    app = create_app(resolver=r, client=client, token="t", cache=cache, library=lib)
    return TestClient(app), r, cache, lib, files


def ingest(c, **kw):
    return c.post("/addon/t/ingest", json={**BODY, **kw})


def test_isrc_ingest_picks_the_exact_duration_match(env, cd_flac, hires_flac):
    c, r, cache, lib, _ = env
    # "wrong" is 9 s off (rejected even though it is hi-res); "cd" is within 2 s.
    r.searches["ISRC1"] = [trk("wrong", 209_000, isrc="ISRC1"), trk("cd", 201_500, isrc="ISRC1")]
    res = ingest(c)
    assert res.status_code == 200
    j = res.json()
    assert j["status"] == "ingested" and j["quality"] == {"bitDepth": 16, "sampleRate": 44100}
    assert j["key"] == "qobuz:cd"
    e = lib.get("qobuz:cd")
    assert e["digest"] == sha(cd_flac) and e["lossy"] is False and e["source"] == "isrc:qobuz:cd"
    assert cache.blob(e["digest"]).read_bytes() == cd_flac


def test_isrc_candidate_with_other_isrc_is_rejected(env):
    c, r, *_ = env
    r.searches["ISRC1"] = [trk("cd", 200_000, isrc="OTHER")]
    assert ingest(c).status_code == 404


def test_title_artist_fallback_prefers_exact_title_within_tolerance(env, hires_flac):
    c, r, _, lib, _ = env
    r.searches["ISRC1"] = []
    r.searches["Band Song"] = [
        trk("near", 200_100, title="Song (Live)"),   # closer, but not the exact title
        trk("exact", 201_900, title="song"),          # exact title (case-insensitive), inside 2000 ms
        trk("wrong", 203_000, title="Song"),          # exact title but outside tolerance
    ]
    j = ingest(c).json()
    assert j["key"] == "qobuz:exact" and j["quality"]["bitDepth"] == 24
    assert lib.get("qobuz:exact")["digest"] == sha(hires_flac)
    assert "Band Song" in r.queries


def test_title_fallback_without_isrc_and_closest_duration_when_no_exact_title(env):
    c, r, *_ = env
    r.searches["Band Song"] = [trk("a", 201_800, title="Song - Remastered"), trk("b", 200_300, title="Song - 2011")]
    body = {k: v for k, v in BODY.items() if k != "isrc"}
    assert c.post("/addon/t/ingest", json=body).json()["key"] == "qobuz:b"


def test_nothing_matches_and_no_source_is_404(env):
    c, r, _, lib, _ = env
    r.searches["ISRC1"] = [trk("cd", 205_000, isrc="ISRC1")]
    res = ingest(c)
    assert res.status_code == 404 and res.json()["status"] == "not_found"
    assert lib.all() == {}


def test_source_url_flac_is_used_last(env, cd_flac):
    c, r, _, lib, _ = env
    r.searches["ISRC1"] = []
    j = ingest(c, key="foreign:42", sourceUrl="http://up/src.flac", headers={"X-A": "1"}).json()
    assert j["status"] == "ingested" and j["key"] == "foreign:42" and j["quality"]["sampleRate"] == 44100
    assert lib.get("foreign:42")["source"] == "sourceUrl" and lib.get("foreign:42")["lossy"] is False


def test_qobuz_beats_source_url(env, hires_flac):
    c, r, _, lib, _ = env
    r.searches["ISRC1"] = [trk("exact", 200_000, isrc="ISRC1")]
    j = ingest(c, key="foreign:42", sourceUrl="http://up/src.flac").json()
    assert j["key"] == "foreign:42"  # caller's key is the library key...
    assert lib.get("foreign:42")["digest"] == sha(hires_flac)  # ...but the Qobuz copy was stored
    assert lib.get("foreign:42")["source"].startswith("isrc:")


def test_lossy_source_is_stored_and_marked_lossy(env, aac_mp4):
    c, r, cache, lib, files = env
    files["/aac"] = aac_mp4
    j = ingest(c, key="foreign:7", sourceUrl="http://up/aac").json()
    assert j["status"] == "lossy" and j["key"] == "foreign:7"
    e = lib.get("foreign:7")
    assert e["lossy"] is True and cache.blob(e["digest"]).read_bytes() == aac_mp4
    got = c.get("/addon/t/library/foreign:7")
    assert got.content == aac_mp4 and got.headers["content-type"] != "audio/flac"
    assert got.headers["content-type"] == "audio/mp4"


def test_unreachable_source_url_is_an_error_not_an_entry(env):
    c, r, _, lib, _ = env
    res = ingest(c, key="foreign:9", sourceUrl="http://up/missing")
    assert res.status_code in (404, 502) and lib.get("foreign:9") is None


def test_ingest_existing_lossless_is_idempotent(env):
    c, r, cache, lib, _ = env
    r.searches["ISRC1"] = [trk("cd", 200_000, isrc="ISRC1")]
    assert ingest(c).json()["status"] == "ingested"
    before, blobs = lib.get("qobuz:cd"), sorted(p.name for p in cache.blobs.iterdir())
    assert ingest(c).json()["status"] == "exists"  # no key given: found via search, nothing re-stored
    assert lib.get("qobuz:cd") == before and sorted(p.name for p in cache.blobs.iterdir()) == blobs
    n = len(r.queries)
    assert ingest(c, key="qobuz:cd").json()["status"] == "exists" and len(r.queries) == n  # key given: no search


def test_ingest_validation_and_auth(env):
    c, *_ = env
    assert c.post("/addon/t/ingest", json={"title": "x"}).status_code == 422
    assert c.post("/addon/nope/ingest", json=BODY).status_code == 404
    assert c.get("/addon/nope/library").status_code == 404
    assert c.post("/addon/nope/upgrade/qobuz:1").status_code == 404


def test_library_list_and_file_with_range(env, cd_flac):
    c, r, *_ = env
    r.searches["ISRC1"] = [trk("cd", 200_000, isrc="ISRC1")]
    ingest(c)
    lst = c.get("/addon/t/library").json()["entries"]
    assert [e["key"] for e in lst] == ["qobuz:cd"]
    assert lst[0]["quality"] == {"bitDepth": 16, "sampleRate": 44100} and lst[0]["lossy"] is False
    full = c.get("/addon/t/library/qobuz:cd")
    assert full.status_code == 200 and full.content == cd_flac and full.headers["content-type"] == "audio/flac"
    part = c.get("/addon/t/library/qobuz:cd", headers={"Range": "bytes=4-13"})
    assert part.status_code == 206 and part.content == cd_flac[4:14]
    assert part.headers["content-range"] == f"bytes 4-13/{len(cd_flac)}"
    assert c.head("/addon/t/library/qobuz:cd").headers["accept-ranges"] == "bytes"
    assert c.get("/addon/t/library/qobuz:nope").status_code == 404


def test_upgrade_replaces_16_44_with_24_88_and_never_downgrades(env, cd_flac, hires_flac):
    c, r, cache, lib, _ = env
    r.searches["ISRC1"] = [trk("cd", 200_000, isrc="ISRC1")]
    ingest(c, key="lib:song")
    assert lib.get("lib:song")["digest"] == sha(cd_flac)
    # Qobuz now has a hi-res copy
    r.searches["ISRC1"] = [trk("cd", 200_000, isrc="ISRC1"), trk("hires", 200_400, isrc="ISRC1")]
    j = c.post("/addon/t/upgrade/lib:song").json()
    assert j == {"upgraded": True, "from": {"bitDepth": 16, "sampleRate": 44100},
                 "to": {"bitDepth": 24, "sampleRate": 88200}}
    assert lib.get("lib:song")["digest"] == sha(hires_flac)
    assert c.get("/addon/t/library/lib:song").content == hires_flac
    # best copy now only offers 16/44.1: must not downgrade
    r.searches["ISRC1"] = [trk("cd", 200_000, isrc="ISRC1")]
    j = c.post("/addon/t/upgrade/lib:song").json()
    assert j["upgraded"] is False and j["from"] == {"bitDepth": 24, "sampleRate": 88200}
    assert lib.get("lib:song")["digest"] == sha(hires_flac)
    # equal quality is not an upgrade either
    r.searches["ISRC1"] = [trk("hires", 200_000, isrc="ISRC1")]
    assert c.post("/addon/t/upgrade/lib:song").json()["upgraded"] is False


def test_upgrade_lossy_to_flac_and_not_found_cases(env, cd_flac, aac_mp4):
    c, r, _, lib, files = env
    files["/aac"] = aac_mp4
    r.searches["ISRC1"] = []
    ingest(c, key="foreign:7", sourceUrl="http://up/aac")
    assert lib.get("foreign:7")["lossy"] is True
    # nothing better yet
    j = c.post("/addon/t/upgrade/foreign:7").json()
    assert j["upgraded"] is False and j["from"] is None and j["to"] is None
    r.searches["ISRC1"] = [trk("cd", 200_000, isrc="ISRC1")]
    j = c.post("/addon/t/upgrade/foreign:7").json()
    assert j["upgraded"] is True and j["from"] is None and j["to"] == {"bitDepth": 16, "sampleRate": 44100}
    e = lib.get("foreign:7")
    assert e["lossy"] is False and e["digest"] == sha(cd_flac)
    assert c.get("/addon/t/library/foreign:7").headers["content-type"] == "audio/flac"
    assert c.post("/addon/t/upgrade/foreign:unknown").status_code == 404


def test_upgrade_without_isrc_uses_title_artist_duration(env, hires_flac):
    c, r, _, lib, _ = env
    body = {k: v for k, v in BODY.items() if k != "isrc"}
    r.searches["Band Song"] = [trk("cd", 200_000)]
    c.post("/addon/t/ingest", json=body)
    r.searches["Band Song"] = [trk("cd", 200_000), trk("hires", 200_500)]
    assert c.post("/addon/t/upgrade/qobuz:cd").json()["upgraded"] is True
    assert lib.get("qobuz:cd")["digest"] == sha(hires_flac)


def test_library_blobs_survive_lru_eviction(env, cd_flac):
    c, r, cache, lib, _ = env
    r.searches["ISRC1"] = [trk("cd", 200_000, isrc="ISRC1")]
    ingest(c)
    cache.max_bytes = 100  # far below the library blob
    cache.put("other", b"x" * 80)
    cache.put("other2", b"y" * 80)
    assert cache.blob(lib.get("qobuz:cd")["digest"]).read_bytes() == cd_flac


# ---- Library index -------------------------------------------------------------------
def test_library_persists_atomically_and_reloads(tmp_path):
    p = tmp_path / "sub" / "lib.json"
    lib = Library(p)
    lib.put("k:1", {"digest": "d1", "quality": {"bitDepth": 16, "sampleRate": 44100}, "source": "s",
                    "at": 1, "lossy": False})
    assert json.loads(p.read_text())["k:1"]["digest"] == "d1"
    assert not list(p.parent.glob("*.tmp"))
    assert Library(p).get("k:1")["source"] == "s" and Library(p).digests() == {"d1"}
    p.write_text("{corrupt")
    assert Library(p).all() == {}  # corrupt index doesn't crash startup


def test_library_default_path_env(monkeypatch, tmp_path):
    from origin import library
    monkeypatch.setenv("LISTEN_LIBRARY", str(tmp_path / "x.json"))
    assert library.default_path() == tmp_path / "x.json"
    monkeypatch.delenv("LISTEN_LIBRARY")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert str(library.default_path()).endswith(".cache/listen-together/library.json")


# ---- real upstreams, skipped by default (`uv run pytest -m network`) ---------------------
@pytest.mark.network
def test_real_ingest_and_upgrade(tmp_path):
    import asyncio

    async def go():
        async with httpx.AsyncClient(follow_redirects=True, timeout=120) as http:
            from origin.resolver import Resolver
            app = create_app(resolver=Resolver.default(http), client=http, token="t",
                             cache=Cache(tmp_path / "c"), library=Library(tmp_path / "l.json"))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://o",
                                         timeout=300) as c:
                body = {"key": "qobuz:8767428", "title": "Get Lucky", "artist": "Daft Punk", "album": "Get Lucky",
                        "durationMs": 247_000, "isrc": "USQX91300809"}
                r = await c.post("/addon/t/ingest", json=body)
                print(r.status_code, r.text)
                assert r.status_code == 200 and r.json()["status"] == "ingested"
                u = await c.post("/addon/t/upgrade/qobuz:8767428")
                print(u.text)
                assert u.status_code == 200 and "upgraded" in u.json()
                f = await c.get("/addon/t/library/qobuz:8767428", headers={"Range": "bytes=0-3"})
                assert f.status_code == 206 and f.content == b"fLaC"
    asyncio.run(go())
