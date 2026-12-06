import re

import pytest
from fastapi.testclient import TestClient

from session.main import ALPHABET, create_app

T = {"key": "qobuz:9140031", "addonBase": "http://o/addon/t", "addonTrackId": "9140031", "durationMs": 369000}


class Clock:
    t = 1_000_000

    def __call__(self):
        return self.t


@pytest.fixture
def env():
    clock = Clock()
    app = create_app(clock)
    with TestClient(app) as c:
        yield c, clock, app


def new_room(c):
    return c.post("/rooms").json()["code"]


def drain_until(ws, typ):
    while True:
        m = ws.receive_json()
        if m["type"] == typ:
            return m


def fresh_state(ws):
    """hello, then ping as a sentinel: the last state before the pong is the reply to hello."""
    ws.send_json({"type": "hello"})
    ws.send_json({"type": "ping", "t0": 0})
    last = None
    while (m := ws.receive_json())["type"] != "pong":
        if m["type"] == "state":
            last = m
    return last


def test_room_codes_six_chars_no_vowels(env):
    c, _, _ = env
    for _ in range(30):
        code = new_room(c)
        assert re.fullmatch(r"[A-Z2-9]{6}", code) and not set("AEIOU") & set(code)
    assert not set("AEIOU01") & set(ALPHABET)


def test_unknown_room_rejected(env):
    c, _, _ = env
    with pytest.raises(Exception):
        with c.websocket_connect("/ws?room=BCDFGH&name=x") as ws:
            ws.receive_json()


def test_hello_returns_state(env):
    c, _, _ = env
    with c.websocket_connect("/ws?room=new&name=Ann") as ws:
        ws.send_json({"type": "hello", "name": "Ann"})
        s = ws.receive_json()
        assert s["type"] == "state" and s["hostId"] == s["you"] and s["queue"] == []
        assert [m["name"] for m in s["members"]] == ["Ann"]
        assert s["serverTime"] == 1_000_000


def test_two_clients_see_same_state_and_host_control(env):
    c, clock, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host") as h, \
            c.websocket_connect(f"/ws?room={code}&name=Guest") as g:
        h.send_json({"type": "hello", "name": "Host"})
        hs = drain_until(h, "state")
        g.send_json({"type": "hello", "name": "Guest"})
        gs = drain_until(g, "state")
        assert gs["hostId"] == hs["hostId"] == hs["you"] and gs["you"] != hs["you"]
        assert [m["name"] for m in gs["members"]] == ["Host", "Guest"]

        h.send_json({"type": "queue.add", "tracks": [T]})
        assert drain_until(h, "queue")["queue"][0]["key"] == "qobuz:9140031"
        assert drain_until(g, "queue")["queue"][0]["key"] == "qobuz:9140031"

        clock.t += 1_000
        h.send_json({"type": "play", "index": 0})
        tr_h, tr_g = drain_until(h, "track"), drain_until(g, "track")
        assert tr_h == tr_g and tr_g["at"] == 1_001_000 and tr_g["index"] == 0

        clock.t += 4_000
        g.send_json({"type": "pause"})  # guest is rejected
        assert drain_until(g, "error")["code"] == "not_host"
        h.send_json({"type": "pause"})
        tl_h, tl_g = drain_until(h, "timeline"), drain_until(g, "timeline")
        assert tl_h == tl_g and tl_g["playing"] is False and tl_g["positionMs"] == 4_000

        g.send_json({"type": "ping", "t0": 5.5})
        assert drain_until(g, "pong") == {"type": "pong", "t0": 5.5, "serverTime": clock.t}


def test_reconnect_returns_identical_timeline_and_host_survives(env):
    c, clock, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=host1") as h:
        with c.websocket_connect(f"/ws?room={code}&name=Guest&client=g1"):  # keeps the room occupied
            h.send_json({"type": "queue.add", "tracks": [T]})
            h.send_json({"type": "play", "index": 0})
            h.send_json({"type": "seek", "positionMs": 12_000})
            before = fresh_state(h)
            h.close()
            clock.t += 30_000
            with c.websocket_connect(f"/ws?room={code}&name=Host&client=host1") as h2:
                after = fresh_state(h2)
    assert before["playing"] is True
    for k in ("queue", "index", "playing", "positionMs", "at"):
        assert before[k] == after[k]
    assert after["hostId"] == "g1" and after["you"] == "host1"  # host moved on while away
    assert after["serverTime"] == before["serverTime"] + 30_000


def test_same_client_reconnect_keeps_seat_and_host(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as old:
        with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as new:  # replaces old socket
            new.send_json({"type": "hello"})
            s = drain_until(new, "state")
            assert s["hostId"] == "h" and len(s["members"]) == 1
            new.send_json({"type": "queue.add", "tracks": [T]})
            assert drain_until(new, "queue")


def test_empty_room_freezes_timeline_and_keeps_queue(env):
    c, clock, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&client=h") as h:
        h.send_json({"type": "queue.add", "tracks": [T]})
        h.send_json({"type": "play", "index": 0})
        h.send_json({"type": "hello"})
        drain_until(h, "state")
        clock.t += 5_000
    clock.t += 60_000
    with c.websocket_connect(f"/ws?room={code}&client=h") as h2:
        h2.send_json({"type": "hello"})
        s = drain_until(h2, "state")
    assert s["playing"] is False and s["positionMs"] == 5_000 and len(s["queue"]) == 1 and s["hostId"] == "h"


def test_host_leaves_and_earliest_member_is_promoted(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=A") as a, c.websocket_connect(f"/ws?room={code}&name=B") as b:
        b.send_json({"type": "hello"})
        bs = drain_until(b, "state")
        a.close()
        s = drain_until(b, "state")
        assert s["hostId"] == bs["you"] and [m["name"] for m in s["members"]] == ["B"]


def test_garbage_frames_do_not_kill_connection(env):
    c, _, _ = env
    with c.websocket_connect("/ws?room=new") as ws:
        ws.send_text("not json")
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_text("[1]")
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "play"})  # missing index
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "hello"})
        assert ws.receive_json()["type"] == "state"
