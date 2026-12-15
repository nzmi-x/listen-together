import asyncio
import contextlib
import json

import httpx
import pytest

from dj import together
from dj.together import (
    IDENTITY,
    JoinDenied,
    PartyGone,
    TogetherSession,
    header_kwarg,
    join_room,
    map_track,
    obtain_token,
    socket_url,
    translate,
)

from .conftest import FakeWS

TOKEN = "TOPSECRETTOKEN123"
UP1 = {"videoId": "abc123ABC12", "title": "Weird Fishes", "artist": "Radiohead", "album": "In Rainbows",
       "thumbnailUrl": "https://i.example/x.jpg", "durationMs": 318_000, "fromAutoplay": False, "addedBy": "m1"}
UP2 = {"videoId": "def456DEF34", "title": "Lift", "artist": "Radiohead", "album": "OKNOTOK",
       "thumbnailUrl": None, "durationMs": 248_000, "fromAutoplay": True, "addedBy": None}
M1 = {"key": "ytm:track:abc123ABC12", "title": "Weird Fishes", "artist": "Radiohead", "album": "In Rainbows",
      "durationMs": 318_000}
M2 = {"key": "ytm:track:def456DEF34", "title": "Lift", "artist": "Radiohead", "album": "OKNOTOK", "durationMs": 248_000}


def playback(track=UP1, index=0, playing=True, pos=12_000, anchor=5_000, effective=99_999):
    return {"track": track, "queueIndex": index, "isPlaying": playing, "positionMs": pos, "anchorMs": anchor,
            "effectivePositionMs": effective, "seq": 3, "queueSeq": 1}


def welcome(pb=None, items=(UP1, UP2), server_ms=7_000):
    return {"type": "welcome", "you": {"memberId": "me"}, "serverMs": server_ms,
            "party": {"code": "ABC234", "playback": pb or playback(), "members": [],
                      "queue": {"seq": 1, "index": 0, "items": list(items)}}}


# ---- translation -------------------------------------------------------------------------------------------------

def test_track_mapping_uses_ytm_key_only():
    assert map_track(UP1) == M1
    assert map_track({**UP1, "durationMs": None})["durationMs"] is None
    assert map_track({"title": "no id"}) is None and map_track(None) is None and map_track({"videoId": ""}) is None


def test_welcome_maps_queue_and_uses_position_anchor_pair():
    msg, q = translate(welcome(), [])
    assert q == [M1, M2]
    assert msg == {"type": "state", "queue": [M1, M2], "index": 0, "playing": True, "positionMs": 12_000,
                   "at": 5_000, "serverTime": 7_000}  # never effectivePositionMs


def test_state_reuses_cached_queue():
    _, q = translate(welcome(), [])
    msg, q2 = translate({"type": "state", "playback": playback(UP2, index=1, pos=0, anchor=8_000),
                         "serverMs": 8_100}, q)
    assert q2 == q and msg["queue"] == [M1, M2] and msg["index"] == 1 and msg["at"] == 8_000
    assert msg["serverTime"] == 8_100


def test_state_before_any_queue_frame_follows_playback_track():
    msg, q = translate({"type": "state", "playback": playback(UP2, index=4), "serverMs": 1}, [])
    assert q == [] and msg["queue"] == [M2] and msg["index"] == 0 and msg["playing"] is True


def test_paused_and_empty_states_still_reach_follower():
    msg, _ = translate({"type": "state", "playback": playback(playing=False), "serverMs": 1}, [M1, M2])
    assert msg["type"] == "state" and msg["playing"] is False and msg["index"] == 0
    msg, _ = translate({"type": "state", "playback": playback(track=None, index=1), "serverMs": 1}, [M1, M2])
    assert msg["type"] == "state" and msg["index"] == -1  # no track: follower has no current, stops its pipe
    msg, q = translate(welcome(pb=playback(track=None, index=-1, playing=False), items=()), [])
    assert q == [] and msg["queue"] == [] and msg["index"] == -1


def test_queue_pong_error_and_ignored_frames():
    msg, q = translate({"type": "queue", "queue": {"index": 1, "items": [UP2, {"bad": 1}]}, "serverMs": 2}, [M1])
    assert msg == {"type": "queue", "queue": [M2]} and q == [M2]
    assert translate({"type": "pong", "clientMs": 100, "serverMs": 250}, q)[0] == {
        "type": "pong", "t0": 100, "serverTime": 250}
    assert translate({"type": "error", "error": "rate_limited", "message": "slow"}, q)[0] == {
        "type": "error", "code": "rate_limited", "message": "slow"}
    for t in ("members", "activity", "whatever"):
        assert translate({"type": t, "members": []}, q) == (None, q)


async def test_translated_state_drives_follower(rig):
    msg, _ = translate(welcome(pb=playback(pos=0, anchor=rig.clock()), server_ms=rig.clock()), [])
    await rig.f.on_message(msg)
    assert rig.resolves == ["ytm:track:abc123ABC12"] and len(rig.spawned) == 1
    msg, _ = translate({"type": "state", "playback": playback(playing=False), "serverMs": rig.clock()}, [M1, M2])
    await rig.f.on_message(msg)
    assert rig.spawned[0].stopped and rig.f.pipe is None


# ---- wire helpers ------------------------------------------------------------------------------------------------

def test_socket_url_has_no_token():
    assert socket_url("https://together.example/", "ABC234") == "wss://together.example/ws/parties/ABC234"
    assert socket_url("http://localhost:8080", "ABC234") == "ws://localhost:8080/ws/parties/ABC234"


def test_header_kwarg_matches_connect_signature():
    import websockets
    real = header_kwarg(websockets.connect)
    assert real in ("additional_headers", "extra_headers")

    def legacy(uri, *, extra_headers=None, **kw): ...

    def modern(uri, *, additional_headers=None, **kw): ...

    assert header_kwarg(legacy) == "extra_headers" and header_kwarg(modern) == "additional_headers"


class FakeHTTP:
    """Scripted join responses: each entry is (status, body). Records (url, body, auth header)."""

    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    async def post(self, url, json=None, headers=None):
        self.calls.append((url, json, (headers or {}).get("Authorization")))
        status, body = self.responses.pop(0)
        return httpx.Response(status, json=body, request=httpx.Request("POST", url))


def ok(tok):
    return (200, {"code": "ABC234", "token": tok, "you": {}, "party": {}})


async def test_join_sends_stable_identity_and_returns_token():
    http = FakeHTTP(ok(TOKEN))
    assert await join_room(http, "https://t.example/", "ABC234") == TOKEN
    url, body, auth = http.calls[0]
    assert url == "https://t.example/api/parties/ABC234/join" and auth is None
    assert body == IDENTITY == {"userId": "naz-music", "deviceId": "naz-music-lite", "displayName": "Naz Music"}
    assert TOKEN not in url


async def test_rejoin_uses_token_then_one_fresh_join_on_401():
    http = FakeHTTP(ok("same"))
    assert await obtain_token(http, "https://t.example", "ABC234", "same") == "same"
    assert http.calls[0][2] == "Bearer same"
    http = FakeHTTP((401, {"error": "rejoin_denied"}), ok("fresh"))
    assert await obtain_token(http, "https://t.example", "ABC234", "stale") == "fresh"
    assert [c[2] for c in http.calls] == ["Bearer stale", None]
    http = FakeHTTP((401, {"error": "rejoin_denied"}), (401, {"error": "rejoin_denied"}))
    with pytest.raises(JoinDenied):
        await obtain_token(http, "https://t.example", "ABC234", "stale")
    assert len(http.calls) == 2  # exactly one fresh attempt


async def test_join_404_is_party_gone():
    with pytest.raises(PartyGone):
        await join_room(FakeHTTP((404, {"error": "no_such_party", "message": "x"})), "https://t.example", "ZZZZZZ")


# ---- session loop ------------------------------------------------------------------------------------------------

class Connector:
    """Fake websockets.connect: one script (list of frames, or an exception) per connection attempt."""

    def __init__(self, *scripts):
        self.scripts, self.calls, self.sockets = list(scripts), [], []

    def __call__(self, url, *, additional_headers=None):
        self.calls.append((url, additional_headers))
        script = self.scripts.pop(0) if self.scripts else []

        @contextlib.asynccontextmanager
        async def cm():
            if isinstance(script, Exception):
                raise script
            ws = FakeWS(script)
            self.sockets.append(ws)
            yield ws
        return cm()


@pytest.fixture
def fast_sleep():
    """Backoff waits recorded, not slept (only the session's reconnect wait; the ping loop is untouched)."""
    return []


def make_session(rig, http, conn, tokens=None, slept=None):
    gone = []

    async def on_gone():
        gone.append(1)

    async def sleep(s):
        if slept is not None:
            slept.append(s)
        await asyncio.sleep(0)  # yield: an instant fake sleep must not starve the event loop (timeout/cancel)
    s = TogetherSession("https://t.example", "ABC234", rig.f, http, conn, on_gone=on_gone, tokens=tokens)
    s._sleep = sleep
    return s, gone


async def run_until_done(s, timeout=2.0):
    await asyncio.wait_for(s._run(), timeout)
    await asyncio.sleep(0)  # let the on_gone task run


async def test_bye_feeds_follower_then_calls_on_gone_once(rig, fast_sleep):
    pb = playback(pos=0, anchor=rig.clock())
    conn = Connector([welcome(pb=pb, server_ms=rig.clock()), {"type": "members", "members": []},
                      {"type": "bye", "reason": "ended"}, welcome()])
    tokens = {}
    s, gone = make_session(rig, FakeHTTP(ok(TOKEN)), conn, tokens, fast_sleep)
    await run_until_done(s)
    assert gone == [1] and len(conn.calls) == 1
    url, headers = conn.calls[0]
    assert url == "wss://t.example/ws/parties/ABC234" and headers == {"Authorization": f"Bearer {TOKEN}"}
    assert rig.resolves == ["ytm:track:abc123ABC12"]
    assert tokens == {}  # membership over: token dropped
    assert TOKEN not in repr(s)


async def test_reconnect_rejoins_with_stored_token_and_backs_off(rig, fast_sleep):
    conn = Connector(OSError("reset"), OSError("reset"), [welcome()], [{"type": "bye", "reason": "kicked"}])
    http = FakeHTTP(ok(TOKEN), ok(TOKEN), ok(TOKEN), ok(TOKEN))
    s, gone = make_session(rig, http, conn, slept=fast_sleep)
    await run_until_done(s)
    assert [c[2] for c in http.calls] == [None, f"Bearer {TOKEN}", f"Bearer {TOKEN}", f"Bearer {TOKEN}"]
    assert fast_sleep[:3] == [1.0, 2.0, 1.0]  # doubles on failure, resets after a good connect
    assert gone == [1] and len(conn.calls) == 4


async def test_backoff_caps_at_30s(rig, fast_sleep):
    conn = Connector(*[OSError("down")] * 7, [{"type": "bye"}])
    s, _ = make_session(rig, FakeHTTP(*[ok(TOKEN)] * 8), conn, slept=fast_sleep)
    await run_until_done(s)
    assert fast_sleep[:7] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


async def test_404_on_rejoin_calls_on_gone_and_stops(rig, fast_sleep):
    conn = Connector([welcome()])  # closes without bye: transient
    http = FakeHTTP(ok(TOKEN), (404, {"error": "no_such_party", "message": "gone"}), ok("never"))
    s, gone = make_session(rig, http, conn, slept=fast_sleep)
    s.gone_grace_s = 0.5  # first backoff (2s here) already exceeds it: gone on the first 404 after connect
    await run_until_done(s)
    assert gone == [1] and len(conn.calls) == 1 and len(http.calls) == 2


async def test_join_denied_is_retried_not_gone(rig, fast_sleep):
    denied = (401, {"error": "rejoin_denied"})
    conn = Connector([{"type": "bye"}])
    s, gone = make_session(rig, FakeHTTP(denied, ok(TOKEN)), conn, slept=fast_sleep)
    await run_until_done(s)
    assert gone == [1] and fast_sleep[0] == 1.0


async def test_session_pings_with_client_ms(rig):
    ws = FakeWS([])
    s, _ = make_session(rig, FakeHTTP(), Connector())
    task = asyncio.create_task(s._ping(ws))
    orig = together.PING_EVERY_S
    try:
        together.PING_EVERY_S = 0
        await asyncio.sleep(0.01)
    finally:
        together.PING_EVERY_S = orig
        task.cancel()
    assert ws.sent and ws.sent[0] == {"type": "ping", "clientMs": rig.clock()}


async def test_bad_frames_do_not_kill_the_pump(rig, fast_sleep):
    conn = Connector(["not json", json.dumps([1, 2]), {"type": "state", "playback": "junk", "serverMs": "x"},
                      {"type": "bye"}])
    s, gone = make_session(rig, FakeHTTP(ok(TOKEN)), conn, slept=fast_sleep)
    await run_until_done(s)
    assert gone == [1]


# ---- bot commands ------------------------------------------------------------------------------------------------

async def test_botcmd_frame_goes_to_on_botcmd_and_not_the_follower(rig, fast_sleep):
    seen = []

    async def on_botcmd(frame):
        seen.append(frame)
    cmd = {"type": "botcmd", "botAction": "volume", "percent": 40}
    pb = playback(pos=0, anchor=rig.clock())
    conn = Connector([cmd, welcome(pb=pb, server_ms=rig.clock()), {"type": "bye", "reason": "ended"}])
    s, gone = make_session(rig, FakeHTTP(ok(TOKEN)), conn, slept=fast_sleep)
    s.on_botcmd = on_botcmd
    await run_until_done(s)
    await asyncio.gather(*s._side)
    assert seen == [cmd]
    assert rig.resolves == ["ytm:track:abc123ABC12"] and gone == [1]  # later frames still reach the follower


def test_translate_still_ignores_botcmd():
    assert translate({"type": "botcmd", "botAction": "start"}, [UP1]) == (None, [UP1])


async def test_raising_botcmd_handler_does_not_kill_the_session(rig, fast_sleep):
    calls = []

    async def on_botcmd(frame):
        calls.append(frame["botAction"])
        raise RuntimeError("controller blew up")
    pb = playback(pos=0, anchor=rig.clock())
    conn = Connector([{"type": "botcmd", "botAction": "start"}, {"type": "botcmd", "botAction": "stop"},
                      welcome(pb=pb, server_ms=rig.clock()), {"type": "bye", "reason": "ended"}])
    s, gone = make_session(rig, FakeHTTP(ok(TOKEN)), conn, slept=fast_sleep)
    s.on_botcmd = on_botcmd
    await run_until_done(s)
    await asyncio.gather(*s._side)
    assert calls == ["start", "stop"]
    assert rig.resolves == ["ytm:track:abc123ABC12"] and gone == [1]


async def test_botcmd_without_a_handler_is_dropped(rig, fast_sleep):
    conn = Connector([{"type": "botcmd", "botAction": "start"}, {"type": "bye"}])
    s, gone = make_session(rig, FakeHTTP(ok(TOKEN)), conn, slept=fast_sleep)
    await run_until_done(s)
    assert gone == [1] and not [t for t in s._side if t.get_name() == "together-botcmd"]
