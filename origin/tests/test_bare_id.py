"""Rows expose id == key; a bare id is served only when exactly one known track owns it."""
import httpx
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.cache import Cache
from origin.library import Library
from origin.resolver import Resolver, Track
from origin.tracks import TrackIndex
from tests.conftest import range_transport
from tests.test_fallback import Stub


def row(provider, id, title="Take Me Home", artist="Benson Boone", dur=200_000):
    return Track(key=f"{provider}:{id}", provider=provider, id=str(id), title=title, artist=artist, album="",
                 duration_ms=dur, isrc=None, bit_depth=16, sample_rate=44100)


def env(tmp_path, cd_flac, q_tracks, m_tracks=(), **kw):
    q, m = Stub("qobuz", q_tracks), Stub("mono", m_tracks)
    idx = TrackIndex(tmp_path / "tracks.json")
    files = {f"/{p}/{i}": cd_flac for p, i in (("qobuz", "330669909"), ("mono", "330669909"), ("qobuz", "5"), ("mono", "m1"))}
    client = httpx.AsyncClient(transport=range_transport(files))
    app = create_app(resolver=Resolver([q, m], index=idx), client=client, token="t", index=idx, **kw)
    return TestClient(app), q, m, idx


def test_search_rows_expose_id_equal_to_key_and_keep_provider(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac, [row("qobuz", "330669909")], [row("mono", "m1", title="Other", dur=99_000)])
    rows = c.get("/addon/t/search", params={"q": "take me home"}).json()["tracks"]
    assert {r["key"] for r in rows} == {"qobuz:330669909", "mono:m1"}
    for r in rows:
        assert r["id"] == r["key"] and ":" in r["id"] and r["provider"] == r["key"].split(":")[0]
        assert r["id"] != r["key"].split(":")[1]                          # never the bare number


def test_match_and_library_rows_carry_the_composite_id_too(tmp_path, cd_flac):
    lib = Library(tmp_path / "lib.json")
    lib.put("qobuz:330669909", {"digest": "d", "quality": None, "source": "x", "at": 1, "lossy": False, "meta": {}})
    c, *_ = env(tmp_path, cd_flac, [row("qobuz", "330669909")], cache=Cache(tmp_path / "c", max_bytes=10**9), library=lib)
    m = c.post("/addon/t/match", json={"title": "Take Me Home", "artist": "Benson Boone", "durationMs": 200_000}).json()
    assert m["key"] == m["id"] == "qobuz:330669909"
    [e] = c.get("/addon/t/library").json()["entries"]
    assert e["key"] == e["id"] == "qobuz:330669909"


def test_a_unique_bare_id_is_served_as_that_track(tmp_path, cd_flac):
    c, q, m, _ = env(tmp_path, cd_flac, [row("qobuz", "330669909")])
    c.get("/addon/t/search", params={"q": "take me home"})
    r = c.get("/addon/t/stream/330669909", params={"quality": "LOSSLESS"})
    assert r.status_code == 200 and r.json()["url"] == "http://up/qobuz/330669909" and q.resolved == ["330669909"]
    assert c.get("/addon/t/audio/330669909").status_code == 200
    assert c.head("/addon/t/stream/330669909").status_code == 200


def test_a_bare_id_owned_by_two_providers_is_404_ambiguous_with_the_list(tmp_path, cd_flac):
    c, q, m, _ = env(tmp_path, cd_flac, [row("qobuz", "330669909")],
                     [row("mono", "330669909", title="A Different Song", artist="Someone", dur=111_000)],
                     cache=Cache(tmp_path / "c", max_bytes=10**9))
    c.get("/addon/t/search", params={"q": "x"})
    for path in ("stream", "audio", "prefetch"):
        r = c.get(f"/addon/t/{path}/330669909")
        assert r.status_code == 404 and r.json() == {"error": "ambiguous id", "providers": ["mono", "qobuz"]}, path
    assert q.resolved == [] and m.resolved == []                           # nothing was guessed or fetched


def test_an_unknown_bare_id_is_404_with_no_providers(tmp_path, cd_flac):
    c, q, m, _ = env(tmp_path, cd_flac, [])
    r = c.get("/addon/t/stream/999")
    assert r.status_code == 404 and r.json() == {"error": "ambiguous id", "providers": []} and q.resolved == []


def test_the_composite_key_still_works_for_both_owners(tmp_path, cd_flac):
    c, q, m, _ = env(tmp_path, cd_flac, [row("qobuz", "330669909")],
                     [row("mono", "330669909", title="A Different Song", artist="Someone", dur=111_000)])
    c.get("/addon/t/search", params={"q": "x"})
    assert c.get("/addon/t/stream/qobuz:330669909").json()["url"] == "http://up/qobuz/330669909"
    assert c.get("/addon/t/stream/mono:330669909").json()["url"] == "http://up/mono/330669909"


def test_ownership_comes_from_the_persistent_index_after_a_restart(tmp_path, cd_flac):
    c, *_ = env(tmp_path, cd_flac, [row("qobuz", "330669909")])
    c.get("/addon/t/search", params={"q": "x"})
    c2, q2, *_ = env(tmp_path, cd_flac, [])                                # new process: no searches seen
    assert c2.get("/addon/t/stream/330669909").json()["url"] == "http://up/qobuz/330669909"
    assert q2.queries == []                                                 # resolved from the index, not a search


def test_ids_with_a_colon_are_never_treated_as_bare(tmp_path, cd_flac):
    c, q, *_ = env(tmp_path, cd_flac, [row("qobuz", "5")])
    assert c.get("/addon/t/stream/qobuz:5").status_code == 200
