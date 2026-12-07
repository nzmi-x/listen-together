import re

import pytest
from fastapi.testclient import TestClient

from session.main import ALPHABET, create_app

T = {"key": "qobuz:9140031", "durationMs": 369000}


class Clock:
    t = 1_000_000

    def __call__(self):
        return self.t


@pytest.fixture
def env():
    clock = Clock()
    app = create_app(clock, bot_key="s3cret-bot-key")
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
    """A refreshed snapshot. The first hello after joining is a no-op (the join already sent a state), so say hello
    twice; then ping as a sentinel: the last state before the pong is the reply to the second hello."""
    ws.send_json({"type": "hello"})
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


def test_reconnect_with_the_seat_returns_identical_timeline_and_the_same_member(env):
    c, clock, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host") as h:
        first = h.receive_json()
        seat = first["seat"]
        with c.websocket_connect(f"/ws?room={code}&name=Guest") as g:  # keeps the room occupied
            gid = g.receive_json()["you"]
            h.send_json({"type": "queue.add", "tracks": [T]})
            h.send_json({"type": "play", "index": 0})
            h.send_json({"type": "seek", "positionMs": 12_000})
            before = fresh_state(h)
            h.close()
            clock.t += 30_000
            with c.websocket_connect(f"/ws?room={code}&name=Host&seat={seat}") as h2:
                again = h2.receive_json()
                after = fresh_state(h2)
    assert before["playing"] is True
    for k in ("queue", "index", "playing", "positionMs", "at"):
        assert before[k] == after[k]
    assert after["hostId"] == gid and after["you"] == first["you"]  # same member id; host moved on while away
    assert again["seat"] == seat
    assert after["serverTime"] == before["serverTime"] + 30_000


def test_same_seat_reconnect_replaces_the_old_socket(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host") as old:
        first = old.receive_json()
        with c.websocket_connect(f"/ws?room={code}&name=Host&seat={first['seat']}") as new:  # replaces old socket
            s = new.receive_json()
            assert s["hostId"] == first["hostId"] == s["you"] and len(s["members"]) == 1
            new.send_json({"type": "queue.add", "tracks": [T]})
            assert drain_until(new, "queue")
            with pytest.raises(Exception) as e:
                old.receive_json()                       # the old socket was closed with 4000
            assert getattr(e.value, "code", None) == 4000


def test_a_stranger_cannot_take_a_seat_by_naming_it(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as h:
        first = h.receive_json()
        for url in (f"client={first['you']}",           # the public member id from a broadcast
                    "client=h",                          # the legacy client id (anonymous: no proof of who you are)
                    f"seat=s_wrong&client={first['you']}"):
            with pytest.raises(Exception) as e:
                with c.websocket_connect(f"/ws?room={code}&name=G&{url}") as g:
                    g.receive_json()
            assert getattr(e.value, "code", None) == 4403, url
        h.send_json({"type": "ping", "t0": 1})
        assert drain_until(h, "pong")                    # the host was never replaced


def test_seat_is_private_to_its_owner_and_never_broadcast(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=A") as a:
        sa = a.receive_json()
        with c.websocket_connect(f"/ws?room={code}&name=B") as b:
            sb = b.receive_json()
            ja = a.receive_json()                         # A's state about B joining
            frames = [sa, sb, ja, fresh_state(a), fresh_state(b)]
    secrets_ = {sa["seat"], sb["seat"]}
    assert sa["seat"].startswith("s_") and sb["seat"] != sa["seat"] and "seat" not in ja
    for f in (ja, frames[3], frames[4]):
        assert not secrets_ & set(str(f).replace("'", " ").split())
        assert "seat" not in f
    for f in frames:
        assert f["you"].startswith("m_") and all(m["id"].startswith("m_") for m in f["members"])
        assert f["hostId"].startswith("m_")


def test_empty_room_freezes_timeline_and_keeps_queue(env):
    c, clock, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}") as h:
        h.send_json({"type": "queue.add", "tracks": [T]})
        h.send_json({"type": "play", "index": 0})
        h.send_json({"type": "hello"})
        drain_until(h, "state")
        clock.t += 5_000
    clock.t += 60_000
    with c.websocket_connect(f"/ws?room={code}") as h2:
        h2.send_json({"type": "hello"})
        s = drain_until(h2, "state")
    assert s["playing"] is False and s["positionMs"] == 5_000 and len(s["queue"]) == 1 and s["hostId"] == s["you"]


def test_host_leaves_and_earliest_member_is_promoted(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=A") as a, c.websocket_connect(f"/ws?room={code}&name=B") as b:
        bs = fresh_state(b)
        assert [m["name"] for m in bs["members"]] == ["A", "B"]
        a.close()
        s = drain_until(b, "state")  # leave broadcast
        assert s["hostId"] == bs["you"] and [m["name"] for m in s["members"]] == ["B"]


def test_garbage_frames_do_not_kill_connection(env):
    c, _, _ = env
    with c.websocket_connect("/ws?room=new") as ws:
        assert ws.receive_json()["type"] == "state"          # the join snapshot
        ws.send_text("not json")
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_text("[1]")
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "play"})  # missing index
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "hello"})
        ws.send_json({"type": "hello"})                      # the first one was answered by the join snapshot
        assert ws.receive_json()["type"] == "state"


# ---- live member list ---------------------------------------------------------------------
def names(s):
    return [m["name"] for m in s["members"]]


def until_pong(ws):
    """Everything the server sends before it answers a ping: proves nothing extra is queued."""
    ws.send_json({"type": "ping", "t0": 0})
    out = []
    while (m := ws.receive_json())["type"] != "pong":
        out.append(m)
    return out


def hello(ws):
    """hello -> the state reply. Asserts that it is the only message produced."""
    ws.send_json({"type": "hello"})
    m = ws.receive_json()
    assert m["type"] == "state", m
    return m


def test_exact_event_sequence_for_one_socket_and_a_joiner(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Ann") as a:
        s = a.receive_json()                               # connecting alone answers with the state
        assert s["type"] == "state" and names(s) == ["Ann"] and s["you"] == s["hostId"]
        assert until_pong(a) == []
        a.send_json({"type": "hello"})                     # the join already answered: no duplicate
        assert until_pong(a) == []
        a.send_json({"type": "queue.add", "tracks": [T]})  # queue.add -> queue, not state
        q = a.receive_json()
        assert q["type"] == "queue" and len(q["queue"]) == 1 and q["queue"][0]["key"] == T["key"]
        a.send_json({"type": "queue.remove", "index": 0})  # queue.remove -> queue (empty), nothing else
        q = a.receive_json()
        assert q["type"] == "queue" and q["queue"] == []
        assert until_pong(a) == []                         # no stale state, no stray timeline

        with c.websocket_connect(f"/ws?room={code}&name=Bob") as b:
            ja = a.receive_json()                          # first client: state with 2 members
            assert ja["type"] == "state" and names(ja) == ["Ann", "Bob"] and ja["you"] == s["you"]
            sb = b.receive_json()                          # the joiner: its one state, from the join itself
            assert sb["type"] == "state" and names(sb) == ["Ann", "Bob"] and sb["you"] != ja["you"]
            b.send_json({"type": "hello"})                 # well-behaved hello: still no second state
            assert until_pong(b) == []
            assert until_pong(a) == []                     # hello did not echo to the first client
            assert "seat" in sb and "seat" not in ja                  # the credential goes to its owner only
            assert {k: v for k, v in ja.items() if k not in ("you", "serverTime")} == \
                {k: v for k, v in sb.items() if k not in ("you", "serverTime", "seat")}
            b.send_json({"type": "hello"})                 # a later hello is a refresh: the same snapshot again
            again = drain_until(b, "state")
            assert names(again) == ["Ann", "Bob"] and again["you"] == sb["you"]
        left = a.receive_json()                            # Bob leaves: exactly one state to Ann
        assert left["type"] == "state" and names(left) == ["Ann"] and left["you"] == s["you"]
        assert until_pong(a) == []


def test_a_client_that_connects_and_says_nothing_still_gets_the_state(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Quiet") as q:
        s = q.receive_json()
        assert s["type"] == "state" and len(s["members"]) == 1 and s["you"] == s["hostId"] and s["bot"] is None


def test_hello_does_not_produce_a_second_state(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Polite") as q:
        q.send_json({"type": "hello", "name": "Polite"})
        q.send_json({"type": "ping", "t0": 0})
        seen = []
        while (m := q.receive_json())["type"] != "pong":
            seen.append(m["type"])
        assert seen == ["state"]


def test_queue_mutations_never_answer_with_state(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Ann") as a, c.websocket_connect(f"/ws?room={code}&name=Bob") as b:
        hello(a)
        hello(b)
        until_pong(a), until_pong(b)
        a.send_json({"type": "queue.add", "tracks": [T, {**T, "key": "qobuz:2"}]})
        a.send_json({"type": "queue.remove", "index": 1})
        a.send_json({"type": "play", "index": 0})
        seen_a = until_pong(a)
        seen_b = until_pong(b)
        for seen in (seen_a, seen_b):  # both members see identical queue/track events and no state
            assert [m["type"] for m in seen] == ["queue", "queue", "track"]
            assert [len(m["queue"]) for m in seen[:2]] == [2, 1]


def test_removing_the_current_track_only_emits_timeline_when_it_changes_anything(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Ann") as a:
        hello(a)
        a.send_json({"type": "queue.add", "tracks": [T]})
        a.send_json({"type": "play", "index": 0})
        a.send_json({"type": "queue.remove", "index": 0})  # was playing: the room stops, so say so
        types = [m["type"] for m in until_pong(a)]
        assert types == ["queue", "track", "queue", "timeline"]


def test_three_members_every_join_and_leave_reaches_the_others_once(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=A") as a, c.websocket_connect(f"/ws?room={code}&name=B") as b:
        hello(a), hello(b)
        until_pong(a), until_pong(b)
        with c.websocket_connect(f"/ws?room={code}&name=C") as cc:
            assert names(hello(cc)) == ["A", "B", "C"] and until_pong(cc) == []
            for ws in (a, b):  # exactly one state each, already naming the newcomer
                got = until_pong(ws)
                assert [m["type"] for m in got] == ["state"] and names(got[0]) == ["A", "B", "C"]
        for ws in (a, b):  # C left: exactly one state each (the leave is broadcast by another task: wait for it)
            assert names(drain_until(ws, "state")) == ["A", "B"]
            assert until_pong(ws) == []


def test_state_has_room_name_and_host_name(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Naz") as a:
        s = hello(a)
        assert s["name"] == "Naz" and s["hostName"] == "Naz"
        with c.websocket_connect(f"/ws?room={code}&name=Guest") as b:
            sb = hello(b)
            assert sb["name"] == "Naz" and sb["hostName"] == "Naz"  # a guest sees the room's labels
            a.close()
            left = drain_until(b, "state")
            assert left["hostName"] == "Guest" and left["name"] == "Naz"  # label stays, host moves on


def test_state_without_names_stays_valid_for_old_clients():
    from session import protocol as p
    from session.room import Room
    r = Room(code="X")
    s = r.snapshot(5)
    assert s["name"] is None and s["hostName"] is None  # empty room: optional fields are just null
    p.State.model_validate({k: v for k, v in s.items() if k not in ("name", "hostName")})  # old payload shape


def test_rename_via_hello_updates_host_name_for_everyone(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=guest") as a, c.websocket_connect(f"/ws?room={code}&name=Bob") as b:
        hello(a), hello(b)
        until_pong(a), until_pong(b)
        a.send_json({"type": "hello", "name": "Naz"})
        s = a.receive_json()
        assert s["type"] == "state" and s["hostName"] == "Naz" and s["name"] == "guest"  # label fixed at open
        assert names(b.receive_json())[0] == "Naz"  # others hear the rename once
        assert until_pong(a) == [] and until_pong(b) == []


# ---- one state per join, per recipient -----------------------------------------------------------------------------
def test_a_join_sends_exactly_one_state_to_the_joiner_and_one_to_each_existing_member(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=A") as a, c.websocket_connect(f"/ws?room={code}&name=B") as b:
        until_pong(a), until_pong(b)                             # drain the earlier joins' states
        with c.websocket_connect(f"/ws?room={code}&name=C") as cc:
            for ws, who in ((a, "A"), (b, "B")):
                got = until_pong(ws)
                states = [m for m in got if m["type"] == "state"]
                assert [m["type"] for m in got] == ["state"] and names(states[0]) == ["A", "B", "C"]
                assert states[0]["you"] == next(m["id"] for m in states[0]["members"] if m["name"] == who)
                assert "seat" not in states[0]
            got = until_pong(cc)
            assert [m["type"] for m in got] == ["state"] and names(got[0]) == ["A", "B", "C"]
            assert got[0]["you"] == next(m["id"] for m in got[0]["members"] if m["name"] == "C")
            assert got[0]["seat"].startswith("s_")


# ---- rejections are logged (and never log the credential) ---------------------------------------------------------------
@pytest.fixture
def logs(caplog):
    import logging
    log = logging.getLogger("session")
    log.addHandler(caplog.handler)          # the service logger owns its handler and does not propagate
    caplog.set_level(logging.INFO, logger="session")
    yield caplog
    log.removeHandler(caplog.handler)


def rejects(logs):
    return [r.getMessage() for r in logs.records if r.getMessage().startswith("reject ")]


def test_bad_device_token_is_logged_with_room_user_token_presence_and_code_but_not_the_token(env, logs):
    c, _, _ = env
    code = new_room(c)
    secret = "SUPER-SECRET-DEVICE-TOKEN"
    with pytest.raises(Exception):
        with c.websocket_connect(f"/ws?room={code}&name=x&user=u-123&token={secret}") as ws:
            ws.receive_json()
    with pytest.raises(Exception):
        with c.websocket_connect(f"/ws?room={code}&name=x&user=u-123") as ws:
            ws.receive_json()
    bad, missing = rejects(logs)
    assert "code=4401" in bad and f"room='{code}'" in bad and "user='u-123'" in bad and "token_present=True" in bad
    assert "token_present=False" in missing and "no device token" in missing and "code=4401" in missing
    assert secret not in logs.text


def test_unknown_room_and_bad_renderer_key_are_logged_without_the_key(env, logs):
    c, _, _ = env
    code = new_room(c)
    with pytest.raises(Exception):
        with c.websocket_connect("/ws?room=BCDFGH&name=x") as ws:
            ws.receive_json()
    with pytest.raises(Exception):
        with c.websocket_connect(f"/ws?room={code}&renderer=bot&key=WRONG-KEY-VALUE") as ws:
            ws.receive_json()
    with pytest.raises(Exception):
        with c.websocket_connect("/ws?room=BCDFGH&renderer=bot&key=s3cret-bot-key") as ws:   # right key, no room
            ws.receive_json()
    room_msg, key_msg, norom_msg = rejects(logs)
    assert "code=4404" in room_msg and "room='BCDFGH'" in room_msg
    assert "code=4403" in key_msg and f"room='{code}'" in key_msg and "key_present=True" in key_msg
    assert "code=4404" in norom_msg and "renderer=" in norom_msg
    assert "WRONG-KEY-VALUE" not in logs.text and "s3cret-bot-key" not in logs.text
