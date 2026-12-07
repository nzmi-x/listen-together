"""POST /match: metadata (e.g. from a YouTube key) -> verified lossless provider key."""
import json

import httpx
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.resolver import Resolver
from origin.tracks import TrackIndex
from tests.conftest import range_transport
from tests.test_fallback import Stub, trk

Q = dict(title="Get Lucky", artist="Daft Punk", durationMs=248_000)


def env(tmp_path, cd_flac, q_tracks, m_tracks=(), q_dead=()):
    q, m = Stub("qobuz", q_tracks, dead=q_dead), Stub("mono", m_tracks)
    idx = TrackIndex(tmp_path / "tracks.json")
    client = httpx.AsyncClient(transport=range_transport({"/qobuz/1": cd_flac, "/qobuz/2": cd_flac,
                                                          "/mono/m1": cd_flac}))
    app = create_app(resolver=Resolver([q, m], index=idx), client=client, token="t", index=idx)
    return TestClient(app), q, m, idx


def test_isrc_match_wins(tmp_path, cd_flac):
    wrong = trk("qobuz", "2", title="Get Lucky", dur=248_000, isrc="OTHER")
    right = trk("qobuz", "1", title="Get Lucky (Radio Edit)", dur=247_000, isrc="ISRC1")
    c, q, *_ = env(tmp_path, cd_flac, [wrong, right])
    j = c.post("/addon/t/match", json={**Q, "isrc": "isrc1"}).json()
    assert j["key"] == "qobuz:1" and j["matchedBy"] == "isrc" and j["score"] == 1.0
    assert j["quality"] == {"bitDepth": 16, "sampleRate": 44100}
    assert q.queries[0] == "isrc1"  # ISRC searched first


def test_title_artist_duration_match(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac, [trk("qobuz", "1", title="Get Lucky", dur=247_000, isrc=None)])
    j = c.post("/addon/t/match", json={"title": "Get Lucky", "artist": "Daft Punk - Topic", "durationMs": 248_500}).json()
    assert j["key"] == "qobuz:1" and j["matchedBy"] == "title" and 0.7 <= j["score"] < 1


def test_guards_reject_wrong_artist_and_wrong_duration(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac, [trk("qobuz", "1", title="Get Lucky", artist="Cover Band", dur=248_000, isrc=None),
                                    trk("qobuz", "2", title="Get Lucky", dur=300_000, isrc=None)])
    r = c.post("/addon/t/match", json=Q)
    assert r.status_code == 404 and r.json() == {"error": "no match"}


def test_no_match_is_404(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac, [])
    r = c.post("/addon/t/match", json=Q)
    assert r.status_code == 404 and r.json() == {"error": "no match"}


def test_unservable_candidate_is_skipped(tmp_path, cd_flac):
    a = trk("qobuz", "1", title="Get Lucky", dur=248_000, isrc=None)
    b = trk("qobuz", "2", title="Get Lucky", dur=248_100, isrc=None)
    c, *_ = env(tmp_path, cd_flac, [a, b], q_dead={"1"})
    assert c.post("/addon/t/match", json=Q).json()["key"] == "qobuz:2"


def test_falls_to_the_second_provider(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac, [], [trk("mono", "m1", title="Get Lucky", dur=248_000, isrc=None)])
    assert c.post("/addon/t/match", json=Q).json()["key"] == "mono:m1"


def test_mapping_is_cached_across_calls_and_restarts(tmp_path, cd_flac):
    c, q, *_ = env(tmp_path, cd_flac, [trk("qobuz", "1", title="Get Lucky", dur=248_000, isrc=None)])
    first = c.post("/addon/t/match", json=Q).json()
    n = len(q.queries)
    assert c.post("/addon/t/match", json={**Q, "title": " get  LUCKY "}).json() == first
    assert len(q.queries) == n and len(q.resolved) == 1           # no search, no resolve
    c2, q2, *_ = env(tmp_path, cd_flac, [])                       # new process, empty providers
    assert c2.post("/addon/t/match", json=Q).json() == first and q2.queries == []


def test_track_index_gains_the_matched_and_the_callers_key(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac, [trk("qobuz", "1", title="Get Lucky", dur=247_000, isrc="I1")])
    c.post("/addon/t/match", json={**Q, "key": "ytm:track:abc"})
    rows = json.loads((tmp_path / "tracks.json").read_text())
    assert rows["qobuz:1"]["title"] == "Get Lucky" and rows["qobuz:1"]["artist"] == "Daft Punk"
    assert rows["ytm:track:abc"]["title"] == "Get Lucky" and rows["ytm:track:abc"]["durationMs"] == 248_000


def test_auth_required(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac, [])
    assert c.post("/addon/bad/match", json=Q).status_code == 404
