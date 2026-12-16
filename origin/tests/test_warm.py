"""POST /warm + GET /warm/status + the background warmer."""
import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.cache import Cache
from origin.library import Library
from origin.resolver import Resolver
from origin.tracks import TrackIndex
from origin.warm import MAX_TRIES, Warmer, clean
from tests.conftest import range_transport
from tests.test_fallback import Stub, trk


def test_clean_strips_youtube_byline_junk():
    job = clean({"title": "Soft Spot (Official Music Video)", "artist": "keshi · 49M views · 208K likes"})
    assert job["title"] == "Soft Spot" and job["artist"] == "keshi"
    job = clean({"title": "Song (Lyric Video) [HD]", "artist": "Alphaville · 253K views"})
    assert job["title"] == "Song" and job["artist"] == "Alphaville"
    job = clean({"title": "Plain Song", "artist": "Plain Artist"})
    assert job["title"] == "Plain Song" and job["artist"] == "Plain Artist"


def tr(title="Get Lucky", artist="Daft Punk", **kw):
    return {"title": title, "artist": artist, "durationMs": 248_000, **kw}


def env(tmp_path, cd_flac, q_tracks=None, workers=True, **kw):
    q_tracks = [trk("qobuz", "1", title="Get Lucky", dur=248_000, isrc=None)] if q_tracks is None else q_tracks
    q = Stub("qobuz", q_tracks)
    idx = TrackIndex(tmp_path / "tracks.json")
    transport = range_transport({"/qobuz/1": cd_flac})
    calls: list[str] = []
    inner = transport.handler

    def handler(req):
        calls.append(req.url.path)
        return inner(req)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    lib = Library(tmp_path / "library.json")
    app = create_app(resolver=Resolver([q, Stub("mono", [])], index=idx), client=client, token="t", index=idx,
                     cache=Cache(tmp_path / "c", max_bytes=10**10), library=lib, **kw)
    return app, calls, q


def wait_until(c, pred, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        s = c.get("/addon/t/warm/status").json()
        if pred(s):
            return s
        time.sleep(0.02)
    raise AssertionError(f"timeout, status={c.get('/addon/t/warm/status').json()}")


def test_enqueue_dedupes_and_rejects(tmp_path, cd_flac):
    app, *_ = env(tmp_path, cd_flac)
    c = TestClient(app)  # no lifespan: the worker is not running, jobs stay queued
    r = c.post("/addon/t/warm", json={"tracks": [tr(), tr(title=" get  LUCKY ", artist="daft punk"), tr("Other"),
                                                 {"title": "x"}, {"title": "k", "artist": "a", "key": "qobuz:1"},
                                                 {"title": "u", "artist": "a", "url": "http://x"}, "junk"]})
    assert r.status_code == 202
    assert r.json() == {"queued": 2, "skipped_same": 1, "rejected": 4}
    assert c.post("/addon/t/warm", json={"tracks": [tr()]}).json() == {"queued": 0, "skipped_same": 1, "rejected": 0}
    assert c.get("/addon/t/warm/status").json()["queued"] == 2


def test_more_than_200_per_call_is_refused_and_auth_needed(tmp_path, cd_flac):
    app, *_ = env(tmp_path, cd_flac)
    c = TestClient(app)
    assert c.post("/addon/t/warm", json={"tracks": [tr(f"t{i}") for i in range(201)]}).status_code == 422
    assert c.post("/addon/t/warm", json={"tracks": [tr()]}).status_code == 202
    assert c.post("/addon/bad/warm", json={"tracks": [tr()]}).status_code == 404
    assert c.get("/addon/bad/warm/status").status_code == 404


def test_queue_cap_returns_429(tmp_path, cd_flac, monkeypatch):
    monkeypatch.setenv("LISTEN_WARM_MAX", "3")
    app, *_ = env(tmp_path, cd_flac)
    c = TestClient(app)
    assert c.post("/addon/t/warm", json={"tracks": [tr(f"t{i}") for i in range(3)]}).json()["queued"] == 3
    r = c.post("/addon/t/warm", json={"tracks": [tr("new")]})
    assert r.status_code == 429 and c.get("/addon/t/warm/status").json()["queued"] == 3


def test_warm_downloads_then_stream_is_a_cache_hit_with_no_upstream_call(tmp_path, cd_flac):
    app, calls, q = env(tmp_path, cd_flac)
    with TestClient(app) as c:
        assert c.post("/addon/t/warm", json={"tracks": [tr()]}).status_code == 202
        s = wait_until(c, lambda s: s["done"] == 1)
        assert s["bytes"] == len(cd_flac) and s["cachedTracks"] == 1 and s["failed"] == 0
        assert s["queued"] == 0 and s["active"] == 0 and s["cacheCapBytes"] == 10**10
        assert json.loads((tmp_path / "tracks.json").read_text())["qobuz:1"]["title"] == "Get Lucky"
        calls.clear()
        resolved = len(q.resolved)
        j = c.get("/addon/t/stream/qobuz:1").json()
        assert calls == [] and len(q.resolved) == resolved                    # nothing went upstream
        assert j["provider"] == "cache" and j["url"].endswith("/addon/t/audio/qobuz:1")
        assert j["bitDepth"] == 16 and j["sampleRate"] == 44100 and j["format"] == "flac"
        a = c.get("/addon/t/audio/qobuz:1")
        assert a.content == cd_flac and a.headers["x-cache"] == "hit" and calls == []


def test_already_cached_keys_are_skipped_not_downloaded_again(tmp_path, cd_flac):
    app, calls, q = env(tmp_path, cd_flac)
    app.state.warmer.cache.put("qobuz:1", cd_flac)
    with TestClient(app) as c:
        c.post("/addon/t/warm", json={"tracks": [tr()]})
        wait_until(c, lambda s: s["queued"] == 0 and s["active"] == 0 and s["cachedTracks"] == 1 and
                   app.state.warmer.skipped_cached == 1)
        assert calls == ["/qobuz/1"]                                   # only match's 64 KB probe, no download
        assert app.state.warmer.status()["done"] == 0 and app.state.warmer.status()["bytes"] == 0
        # a different spelling that matches the same key is skipped too
        c.post("/addon/t/warm", json={"tracks": [tr(title="Get Lucky ", artist="Daft Punk - Topic")]})
        wait_until(c, lambda s: app.state.warmer.skipped_cached == 2)
        assert calls == ["/qobuz/1"]


def test_three_failures_stop_retries_and_status_counts_are_right(tmp_path, cd_flac):
    app, calls, q = env(tmp_path, cd_flac, q_tracks=[])          # nothing matches -> every try fails
    with TestClient(app) as c:
        r = c.post("/addon/t/warm", json={"tracks": [tr("Ghost"), tr("Ghost 2")]})
        assert r.json()["queued"] == 2
        s = wait_until(c, lambda s: s["failed"] == 2)
        assert s["queued"] == 0 and s["active"] == 0 and s["done"] == 0
        n = len(q.queries)
        assert n >= 2 * MAX_TRIES                                    # every job was tried MAX_TRIES times
        time.sleep(0.3)
        assert len(q.queries) == n                                   # nothing more happens
        assert c.post("/addon/t/warm", json={"tracks": [tr("Ghost")]}).json()["skipped_same"] == 1


def test_queue_survives_a_restart(tmp_path, cd_flac):
    app, calls, q = env(tmp_path, cd_flac)
    c = TestClient(app)  # never started: jobs sit in the queue and in warm.json
    c.post("/addon/t/warm", json={"tracks": [tr(), tr("Other")]})
    saved = json.loads((tmp_path / "warm.json").read_text())
    assert [j["title"] for j in saved["queue"]] == ["Get Lucky", "Other"]
    app2, calls2, _ = env(tmp_path, cd_flac)                         # "restart": new process, same files
    assert app2.state.warmer.status()["queued"] == 2
    with TestClient(app2) as c2:
        s = wait_until(c2, lambda s: s["queued"] + s["active"] == 0 and s["done"] + s["failed"] == 2)
        assert s["done"] == 1 and s["failed"] == 1                    # Get Lucky warmed; "Other" has no match


async def test_cancel_mid_download_requeues_and_leaves_no_partial_blob(tmp_path, cd_flac):
    gate = asyncio.Event()

    async def slow_match(title, artist, d, isrc, exclude_providers=frozenset()):
        await gate.wait()
        return {"key": "qobuz:1"}

    cache = Cache(tmp_path / "c")
    w = Warmer(cache, slow_match, lambda: Resolver([Stub("qobuz")]), lambda: None, path=tmp_path / "warm.json")
    w.enqueue([tr()])
    w.start()
    await asyncio.sleep(0.05)
    assert w.status()["active"] == 1
    await w.stop()
    assert w.status() == {**w.status(), "queued": 1, "active": 0}
    assert json.loads((tmp_path / "warm.json").read_text())["queue"][0]["title"] == "Get Lucky"
    assert not list(cache.blobs.glob("*.part"))
    w2 = Warmer(cache, slow_match, lambda: None, lambda: None, path=tmp_path / "warm.json")
    assert w2.status()["queued"] == 1


def test_stale_partial_downloads_are_swept_on_start(tmp_path):
    (tmp_path / "c" / "blobs").mkdir(parents=True)
    (tmp_path / "c" / "blobs" / ".qobuz_1.part").write_bytes(b"x" * 10)
    Cache(tmp_path / "c")
    assert not list((tmp_path / "c" / "blobs").glob("*.part"))
