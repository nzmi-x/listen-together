"""Textual quality fields (format/audioQuality) next to bitDepth/sampleRate, and warm failedSamples."""
import httpx
import pytest
from fastapi.testclient import TestClient

from origin import flac
from origin.app import create_app
from origin.cache import Cache
from origin.resolver import Resolver, Track
from origin.warm import Warmer
from tests.conftest import range_transport
from tests.test_fallback import Stub, trk


def row(provider, id, bits, rate, title="Get Lucky", dur=248_000):
    return Track(key=f"{provider}:{id}", provider=provider, id=str(id), title=title, artist="Daft Punk", album="",
                 duration_ms=dur, isrc=None, bit_depth=bits, sample_rate=rate)


def app_of(q_tracks, m_tracks=(), files=None, cache=None):
    r = Resolver([Stub("qobuz", q_tracks), Stub("mono", m_tracks)])
    client = httpx.AsyncClient(transport=range_transport(files or {}))
    return TestClient(create_app(resolver=r, client=client, token="t", cache=cache))


@pytest.mark.parametrize("bits,rate,text", [(16, 44100, "16-bit/44.1kHz"), (24, 96000, "24-bit/96.0kHz"),
                                            (24, 192000, "24-bit/192.0kHz"), (24, 88200, "24-bit/88.2kHz")])
def test_quality_text_is_derived_from_the_numbers(bits, rate, text):
    assert flac.quality_text(bits, rate) == text
    assert flac.quality_fields(bits, rate) == {"format": "flac", "audioQuality": text}


def test_search_rows_carry_format_and_audio_quality_matching_the_numbers():
    c = app_of([row("qobuz", 1, 24, 96000), row("qobuz", 2, 16, 44100, title="Other Song", dur=100_000)])
    rows = c.get("/addon/t/search", params={"q": "x"}).json()["tracks"]
    assert len(rows) == 2
    for r in rows:
        assert r["format"] == "flac"
        assert r["audioQuality"] == f"{r['bitDepth']}-bit/{r['sampleRate'] / 1000:.1f}kHz"
    assert {r["audioQuality"] for r in rows} == {"24-bit/96.0kHz", "16-bit/44.1kHz"}


def test_a_merged_row_reports_the_winning_copys_quality():
    c = app_of([row("qobuz", 1, 16, 44100)], [row("mono", "m", 24, 192000)])
    [r] = c.get("/addon/t/search", params={"q": "x"}).json()["tracks"]
    assert r["key"] == "mono:m" and r["audioQuality"] == "24-bit/192.0kHz" and r["bitDepth"] == 24


def test_a_row_without_a_known_quality_carries_no_format_or_audio_quality():
    c = app_of([row("qobuz", 1, 0, 0)])                       # e.g. a lossy-only provider row
    [r] = c.get("/addon/t/search", params={"q": "x"}).json()["tracks"]
    assert "format" not in r and "audioQuality" not in r and r["bitDepth"] is None and r["sampleRate"] is None
    half = app_of([row("qobuz", 1, 16, 0)])
    assert "audioQuality" not in half.get("/addon/t/search", params={"q": "y"}).json()["tracks"][0]


async def test_the_addon_provider_gives_no_quality_for_a_lossy_audio_quality_label():
    from origin.resolver import MonochromeAddonProvider

    def h(req):
        return httpx.Response(200, json={"tracks": [
            {"id": "1", "title": "A", "artist": "x", "duration": 100, "format": "flac", "audioQuality": "HIGH"},
            {"id": "2", "title": "B", "artist": "x", "duration": 100, "format": "flac", "audioQuality": "LOSSLESS"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(h)) as c:
        a, b = await MonochromeAddonProvider(c).search("q")
    assert "audioQuality" not in a.to_json() and b.to_json()["audioQuality"] == "16-bit/44.1kHz"


def test_stream_match_and_cached_prefetch_replies_carry_the_text(tmp_path, cd_flac, hires_flac):
    cache = Cache(tmp_path, max_bytes=10**10)
    c = app_of([row("qobuz", 1, 16, 44100)], files={"/qobuz/1": cd_flac}, cache=cache)
    c.get("/addon/t/search", params={"q": "x"})
    s = c.get("/addon/t/stream/qobuz:1").json()
    assert (s["format"], s["audioQuality"], s["bitDepth"], s["sampleRate"]) == ("flac", "16-bit/44.1kHz", 16, 44100)
    m = c.post("/addon/t/match", json={"title": "Get Lucky", "artist": "Daft Punk", "durationMs": 248_000}).json()
    assert (m["format"], m["audioQuality"], m["bitDepth"], m["sampleRate"]) == ("flac", "16-bit/44.1kHz", 16, 44100)
    assert m["quality"] == {"bitDepth": 16, "sampleRate": 44100} and m["key"] == "qobuz:1"
    cache.put("qobuz:1", hires_flac)
    p = c.get("/addon/t/prefetch/qobuz:1").json()
    assert p["status"] == "cached" and p["audioQuality"] == flac.quality_text(p["bitDepth"], p["sampleRate"])
    assert c.get("/addon/t/stream/qobuz:1").json()["provider"] == "cache"      # cache-hit reply has them too
    hit = c.get("/addon/t/stream/qobuz:1").json()
    assert hit["audioQuality"] == p["audioQuality"] and hit["format"] == "flac"


async def test_warm_status_lists_up_to_10_failed_samples_with_reasons(tmp_path):
    async def nomatch(title, artist, d, isrc, exclude_providers=frozenset()):
        return None

    w = Warmer(Cache(tmp_path), nomatch, lambda: None, lambda: None, path=tmp_path / "w.json")
    assert w.status()["failedSamples"] == []
    w.enqueue([{"title": f"Song {i}", "artist": f"Artist {i}"} for i in range(14)])
    while w.pending:
        await w.run_job(w.pending.popleft())
    st = w.status()
    assert st["failed"] == 14 and len(st["failedSamples"]) == 10
    assert st["failedSamples"][0] == {"title": "Song 13", "artist": "Artist 13", "reason": "no match"}   # newest first
    assert all(set(f) == {"title", "artist", "reason"} and f["reason"] for f in st["failedSamples"])


def test_status_endpoint_includes_failed_samples(tmp_path):
    app = app_of([], cache=Cache(tmp_path))
    app.app.state.warmer.failed["h1"] = {"job": {"title": "Love Life", "artist": "Stephen Sanchez", "h": "h1"},
                                         "reason": "timeout: body stalled for 60s (bytes=0 ms=60001 host=x)"}
    j = app.get("/addon/t/warm/status").json()
    assert j["failed"] == 1 and j["failedSamples"] == [{"title": "Love Life", "artist": "Stephen Sanchez",
                                                       "reason": "timeout: body stalled for 60s (bytes=0 ms=60001 host=x)"}]
