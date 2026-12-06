"""Persistent key -> metadata index: /search and /ingest record what a key is, so a later bare /stream falls back."""
import json
import os

import httpx
import pytest
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.cache import Cache
from origin.library import Library
from origin.resolver import Resolver
from origin.tracks import TrackIndex, default_path
from tests.conftest import range_transport
from tests.test_fallback import BODY, M, Q, Stub, sha, trk  # noqa: F401


def env(tmp_path, cd_flac, *, with_library=False):
    q = Stub("qobuz", [Q], dead={"1"})
    m = Stub("mono", [M])
    idx = TrackIndex(tmp_path / "tracks.json")
    r = Resolver([q, m], index=idx)
    client = httpx.AsyncClient(transport=range_transport({"/mono/m1": cd_flac}))
    kw = {}
    if with_library:
        kw = {"cache": Cache(tmp_path / "c", max_bytes=10**9), "library": Library(tmp_path / "lib.json")}
    return TestClient(create_app(resolver=r, client=client, token="t", index=idx, **kw)), q, m, idx


def test_search_then_stream_of_a_restricted_key_falls_back_via_recorded_metadata(tmp_path, cd_flac):
    c, q, m, idx = env(tmp_path, cd_flac)
    c.get("/addon/t/search", params={"q": "get lucky"})
    row = json.loads((tmp_path / "tracks.json").read_text())["qobuz:1"]
    assert row == {"title": Q.title, "artist": "Daft Punk", "album": "", "durationMs": 247_000, "isrc": "ISRC1",
                   "provider": "qobuz"}
    j = c.get("/addon/t/stream/qobuz:1").json()                    # bare key, no hint
    assert j["provider"] == "mono" and j["url"] == "http://up/mono/m1"


def test_unknown_key_still_404s_with_the_tried_list(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac)
    r = c.get("/addon/t/stream/qobuz:1")
    assert r.status_code == 404
    assert r.json() == {"error": "no provider can serve qobuz:1",
                        "tried": [{"provider": "qobuz", "error": "HTTP 404 TRACK_UNAVAILABLE"},
                                  {"provider": "*", "error": "no title/artist/duration known for fallback search"}]}


def test_index_survives_a_restart(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac)
    c.get("/addon/t/search", params={"q": "get lucky"})
    # new process: fresh resolver + index object reading the same file, no search this time
    c2, q2, m2, idx2 = env(tmp_path, cd_flac)
    assert len(idx2) >= 1 and "qobuz:1" not in Resolver([], index=None).meta
    j = c2.get("/addon/t/stream/qobuz:1").json()
    assert j["provider"] == "mono"


def test_ingest_records_the_same_metadata(tmp_path, cd_flac):
    c, q, m, idx = env(tmp_path, cd_flac, with_library=True)
    c.post("/addon/t/ingest", json={**BODY, "key": "qobuz:77"})
    row = json.loads((tmp_path / "tracks.json").read_text())["qobuz:77"]
    assert row == {"title": BODY["title"], "artist": BODY["artist"], "album": "RAM", "durationMs": 247_000,
                   "isrc": "ISRC1", "provider": "qobuz"}


def test_writes_are_atomic_and_skipped_when_unchanged(tmp_path):
    p = tmp_path / "sub" / "tracks.json"
    idx = TrackIndex(p)
    idx.put(Q)
    mtime = p.stat().st_mtime_ns
    idx.put(Q)
    assert p.stat().st_mtime_ns == mtime and not (tmp_path / "sub" / "tracks.json.tmp").exists()
    p.write_text("{not json")
    assert len(TrackIndex(p)) == 0                                  # corrupt file => empty, never a crash


def test_path_comes_from_listen_tracks_else_sits_next_to_the_library(tmp_path, monkeypatch):
    monkeypatch.delenv("LISTEN_TRACKS", raising=False)
    assert default_path(tmp_path / "lib.json") == tmp_path / "tracks.json"
    monkeypatch.setenv("LISTEN_TRACKS", str(tmp_path / "x.json"))
    assert default_path(tmp_path / "lib.json") == tmp_path / "x.json"


# ---- the live case, skipped unless ORIGIN_BASE (https://.../addon/<token>) is set ---------------------------------------
@pytest.mark.network
async def test_deployed_origin_serves_the_restricted_qobuz_key_via_mono():
    base = os.environ.get("ORIGIN_BASE", "").rstrip("/")
    if not base:
        pytest.skip("set ORIGIN_BASE=https://<origin>/addon/<token> to run against the deployed origin")
    from origin import flac
    async with httpx.AsyncClient(follow_redirects=True, timeout=90) as http:
        rows = (await http.get(f"{base}/search", params={"q": "Get Lucky Radio Edit"})).json()["tracks"]
        key = next((t["key"] for t in rows if t["key"].startswith("qobuz:")), None)
        assert key, "search returned no qobuz row"
        r = await http.get(f"{base}/stream/{key}")
        assert r.status_code == 200, r.text
        j = r.json()
        print("served", key, "via", j["provider"], j["quality"])
        assert j["provider"] == "mono"
        v = None
        for _ in range(4):  # Monochrome intermittently hangs
            v = await flac.verify(j["url"], j["headers"], client=http)
            if v.ok:
                break
        assert v.ok and v.format == "flac" and v.info.bit_depth >= 16 and v.info.sample_rate >= 44100
