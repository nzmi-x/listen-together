"""Server-side auto-advance: Room.maybe_advance is pure, so every case runs on a fake clock without sleeping."""
from fastapi.testclient import TestClient

from session.main import create_app
from session.room import ADVANCE_EARLY_MS, Room
from tests.test_ws import Clock, drain_until, fresh_state

DUR = 200_000


def room(durs=(DUR, DUR, DUR), start=1_000):
    r = Room(code="X")
    r.apply({"type": "join", "name": "A"}, 0, "a")
    r.apply({"type": "join", "name": "B"}, 0, "b")
    r.apply({"type": "queue.add", "tracks": [{"key": f"mono:{i}", "durationMs": d, "title": f"t{i}"}
                                             for i, d in enumerate(durs)]}, 0, "a")
    r.apply({"type": "play", "index": 0}, start, "a")
    return r


def test_advances_at_duration_minus_250_with_exactly_one_track_event_and_resets_position():
    r = room()
    end = 1_000 + DUR - ADVANCE_EARLY_MS
    assert r.maybe_advance(end - 1) == []
    ev = r.maybe_advance(end)
    assert [(t, m["type"], m["index"], m["at"]) for t, m in ev] == [("all", "track", 1, end)]
    assert ev[0][1]["track"]["key"] == "mono:1"
    assert (r.index, r.playing, r.anchor_pos_ms, r.anchor_at_ms) == (1, True, 0, end)


def test_second_call_at_same_instant_or_a_millisecond_later_emits_nothing():
    r = room()
    end = 1_000 + DUR - ADVANCE_EARLY_MS
    assert len(r.maybe_advance(end)) == 1
    assert r.maybe_advance(end) == [] and r.maybe_advance(end + 1) == [] and r.index == 1


def test_end_of_queue_freezes_at_the_end_and_broadcasts_a_timeline():
    r = room(durs=(DUR,))
    end = 1_000 + DUR - ADVANCE_EARLY_MS
    ev = r.maybe_advance(end)
    assert ev == [("all", {"type": "timeline", "playing": False, "positionMs": DUR, "at": end})]
    assert (r.index, r.playing, r.anchor_pos_ms) == (0, False, DUR)
    assert r.maybe_advance(end + 10_000) == []                 # stays frozen: not 0, not advancing
    assert r.current_position(end + 10_000) == DUR


def test_last_track_after_advancing_ends_the_queue():
    r = room(durs=(DUR, 5_000))
    t1 = 1_000 + DUR - ADVANCE_EARLY_MS
    r.maybe_advance(t1)
    ev = r.maybe_advance(t1 + 5_000 - ADVANCE_EARLY_MS)
    assert [m["type"] for _, m in ev] == ["timeline"] and r.anchor_pos_ms == 5_000 and not r.playing


def test_duration_zero_or_missing_never_advances():
    r = room(durs=(0, DUR))
    assert r.maybe_advance(10**12) == [] and r.index == 0 and r.playing
    r2 = Room(code="Y")
    r2.apply({"type": "join", "name": "A"}, 0, "a")
    r2.apply({"type": "queue.add", "tracks": [{"key": "mono:1"}, {"key": "mono:2"}]}, 0, "a")
    r2.apply({"type": "play", "index": 0}, 0, "a")
    assert r2.maybe_advance(10**12) == []


def test_paused_room_and_empty_room_never_advance():
    r = room()
    r.apply({"type": "pause"}, 5_000, "a")
    assert r.maybe_advance(10**12) == [] and r.index == 0
    assert Room(code="Z").maybe_advance(10**12) == []


def test_advance_after_a_seek_counts_from_the_new_anchor():
    r = room()
    r.apply({"type": "seek", "positionMs": 10_000}, 50_000, "a")           # back to 10 s at t=50 s
    assert r.maybe_advance(1_000 + DUR - ADVANCE_EARLY_MS) == []           # the pre-seek anchor would have advanced here
    due = 50_000 + (DUR - ADVANCE_EARLY_MS - 10_000)
    assert r.maybe_advance(due - 1) == []
    ev = r.maybe_advance(due)
    assert [m["type"] for _, m in ev] == ["track"] and r.anchor_at_ms == due and r.anchor_pos_ms == 0


def test_seek_to_the_very_end_advances_on_the_next_pass():
    r = room()
    r.apply({"type": "seek", "positionMs": 10**9}, 5_000, "a")             # clamped to the duration
    assert [m["type"] for _, m in r.maybe_advance(5_000)] == ["track"]


# ---- the server clock actually broadcasts (one pass, driven by hand) ---------------------------------------------------
def test_advance_pass_broadcasts_one_track_event_to_every_member():
    clock = Clock()
    app = create_app(clock)
    with TestClient(app) as c:
        code = c.post("/rooms").json()["code"]
        with c.websocket_connect(f"/ws?room={code}&name=A") as a, c.websocket_connect(f"/ws?room={code}&name=B") as b:
            fresh_state(a), fresh_state(b)
            a.send_json({"type": "queue.add", "tracks": [{"key": "mono:1", "durationMs": 10_000},
                                                         {"key": "mono:2", "durationMs": 10_000}]})
            a.send_json({"type": "play", "index": 0})
            drain_until(a, "track"), drain_until(b, "track")
            clock.t += 10_000 - ADVANCE_EARLY_MS
            c.portal.call(app.state.advance_rooms)
            c.portal.call(app.state.advance_rooms)                       # second pass: nothing more
            for ws in (a, b):
                m = drain_until(ws, "track")
                assert m["index"] == 1 and m["track"]["key"] == "mono:2" and m["at"] == clock.t
                ws.send_json({"type": "ping", "t0": 1})
                seen = []
                while (x := ws.receive_json())["type"] != "pong":
                    seen.append(x["type"])
                assert "track" not in seen
