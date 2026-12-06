import contextlib

import pytest

from session.knock import KNOCK_TTL_MS, RATE_LIMIT, TOKEN_TTL_MS
from session.presence import PRESENCE_WINDOW_MS

T = {"key": "qobuz:1", "title": "Weird Fishes", "artist": "Radiohead", "album": "In Rainbows", "durationMs": 300000}


def drain(ws, typ):
    while (m := ws.receive_json())["type"] != typ:
        assert m["type"] != "error", m
    return m


@contextlib.contextmanager
def _closing(cm):
    """`with ctx:` closes the already-open host socket (must not re-enter it)."""
    try:
        yield
    finally:
        cm.__exit__(None, None, None)


def setup_room(world, host, with_track=True):
    """Host connects (becomes host) and optionally queues+plays a track. Returns ws context + code."""
    cm = world.host_ws(host)
    ws = cm.__enter__()
    code = world.code_of(ws)
    if with_track:
        ws.send_json({"type": "queue.add", "tracks": [T]})
        ws.send_json({"type": "play", "index": 0})
        world.code_of(ws)  # sync point
    return _closing(cm), ws, code


# ---- the 3-policy matrix ------------------------------------------------------------------
@pytest.mark.parametrize("policy,status,has_token", [
    ("always", "admitted", True), ("ask", "pending", False), ("never", "denied", False)])
def test_policy_matrix(world, policy, status, has_token):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    world.policy(host, guest, policy)
    ctx, ws, code = setup_room(world, host)
    with ctx:
        r = world.knock(guest, code)
        assert r.status_code == 200
        j = r.json()
        assert j["status"] == status and (j["token"] is not None) == has_token
        assert set(j) == {"status", "token"}
        if policy == "ask":
            k = drain(ws, "knock")
            assert k == {"type": "knock", "from": {"userId": guest["userId"], "name": "Guest"}}
        if policy == "always":  # host gets no prompt
            ws.send_json({"type": "ping", "t0": 1})
            seen = []
            while (m := ws.receive_json())["type"] != "pong":
                seen.append(m["type"])
            assert "knock" not in seen


@pytest.mark.parametrize("policy,status,has_token", [
    (None, "pending", False), ("always", "admitted", True), ("ask", "pending", False), ("never", "denied", False)])
def test_any_registered_identity_may_knock_and_the_policy_decides_with_no_friendship(world, policy, status,
                                                                                    has_token):
    host, stranger = world.user("Host"), world.user("Stranger")        # never invited, never accepted
    if policy:
        world.policy(host, stranger, policy)
    ctx, ws, code = setup_room(world, host)
    with ctx:
        j = world.knock(stranger, code).json()
        assert j["status"] == status and (j["token"] is not None) == has_token      # unset policy = ask
        if status == "pending":
            assert drain(ws, "knock")["from"] == {"userId": stranger["userId"], "name": "Stranger"}


def test_unknown_room_and_unregistered_callers_are_rejected(world):
    host, stranger = world.user("Host"), world.user("Stranger")
    ctx, ws, code = setup_room(world, host)
    with ctx:
        assert world.knock(stranger, "BCDFGH").status_code == 404
        assert world.c.post(f"/rooms/{code}/knock").status_code == 401
        assert world.c.post(f"/rooms/{code}/knock", headers={"X-Device-Token": "0" * 32}).status_code == 401
        ws.send_json({"type": "ping", "t0": 1})
        types = []
        while (m := ws.receive_json())["type"] != "pong":
            types.append(m["type"])
        assert "knock" not in types


def test_invites_still_work_but_no_longer_gate_knocking(world):
    host, guest = world.user("Host"), world.user("Guest")
    ctx, ws, code = setup_room(world, host)
    with ctx:
        assert world.knock(guest, code).json()["status"] == "pending"            # works without an invite
        world.befriend(host, guest)                                              # the legacy endpoints still succeed
        world.policy(host, guest, "never")
        assert world.knock(guest, code).json() == {"status": "denied", "token": None}   # policy, not the edge, decides


def test_anonymous_host_denies_everyone(world):
    guest = world.user("Guest")
    with world.c.websocket_connect("/ws?room=new") as ws:  # no user=
        code = world.code_of(ws)
        assert world.knock(guest, code).json()["status"] == "denied"


def test_never_friend_cannot_knock_even_with_the_code_after_being_friends(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    world.policy(host, guest, "never")
    ctx, ws, code = setup_room(world, host)
    with ctx:
        for _ in range(3):
            assert world.knock(guest, code).json() == {"status": "denied", "token": None}


# ---- admit -----------------------------------------------------------------------------------
def test_admit_returns_snapshot_and_token_is_single_use(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    world.policy(host, guest, "always")
    ctx, ws, code = setup_room(world, host)
    with ctx:
        tok = world.knock(guest, code).json()["token"]
        r = world.c.post(f"/rooms/{code}/admit", json={"token": tok}, headers=guest["h"])
        assert r.status_code == 200
        s = r.json()
        assert s["type"] == "state" and s["queue"][0]["key"] == "qobuz:1" and s["playing"] is True
        assert set(s) >= {"queue", "index", "playing", "positionMs", "at", "serverTime", "hostId", "members"}
        assert world.c.post(f"/rooms/{code}/admit", json={"token": tok}, headers=guest["h"]).status_code == 403


def test_admit_token_is_bound_to_user_and_room_and_expires(world):
    host, guest, other = world.user("Host"), world.user("Guest"), world.user("Other")
    world.befriend(host, guest)
    world.policy(host, guest, "always")
    ctx, ws, code = setup_room(world, host)
    with ctx:
        tok = world.knock(guest, code).json()["token"]
        assert world.c.post(f"/rooms/{code}/admit", json={"token": tok}, headers=other["h"]).status_code == 403
        assert world.c.post("/rooms/BCDFGH/admit", json={"token": tok}, headers=guest["h"]).status_code == 404
        assert world.c.post(f"/rooms/{code}/admit", json={"token": "nope"}, headers=guest["h"]).status_code == 403
        world.clock.t += TOKEN_TTL_MS  # exactly at expiry: dead
        assert world.c.post(f"/rooms/{code}/admit", json={"token": tok}, headers=guest["h"]).status_code == 403
        tok2 = world.knock(guest, code).json()["token"]
        world.clock.t += TOKEN_TTL_MS - 1  # last valid instant
        assert world.c.post(f"/rooms/{code}/admit", json={"token": tok2}, headers=guest["h"]).status_code == 200


# ---- ask flow over WS ----------------------------------------------------------------------------
def ask_world(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    ctx, ws, code = setup_room(world, host)
    return host, guest, ctx, ws, code


def test_allow_once_admits_without_changing_policy(world):
    host, guest, ctx, ws, code = ask_world(world)
    with ctx, world.lobby(guest) as g:
        assert world.knock(guest, code).json()["status"] == "pending"
        drain(ws, "knock")
        ws.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True, "once": True})
        res = drain(g, "knockResult")
        assert res["status"] == "admitted" and res["token"]
        assert world.friends(host)[guest["userId"]]["policy"] == "ask"
        assert world.c.post(f"/rooms/{code}/admit", json={"token": res["token"]}, headers=guest["h"]).status_code == 200
        # a second knock prompts again
        assert world.knock(guest, code).json()["status"] == "pending"


def test_allow_without_once_sets_always_then_next_knock_is_silent(world):
    host, guest, ctx, ws, code = ask_world(world)
    with ctx, world.lobby(guest) as g:
        world.knock(guest, code)
        drain(ws, "knock")
        ws.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True, "once": False})
        assert drain(g, "knockResult")["status"] == "admitted"
        assert world.friends(host)[guest["userId"]]["policy"] == "always"
        assert world.knock(guest, code).json()["status"] == "admitted"


def test_deny_sends_denied_without_token_and_keeps_policy(world):
    host, guest, ctx, ws, code = ask_world(world)
    with ctx, world.lobby(guest) as g:
        world.knock(guest, code)
        drain(ws, "knock")
        ws.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": False})
        assert drain(g, "knockResult") == {"type": "knockResult", "status": "denied"}
        assert world.friends(host)[guest["userId"]]["policy"] == "ask"


def test_knock_result_reaches_guest_sockets_in_a_room_too(world):
    host, guest, ctx, ws, code = ask_world(world)
    with ctx, world.c.websocket_connect(f"/ws?room=new&user={guest['userId']}&token={guest['deviceToken']}") as g:
        world.knock(guest, code)
        drain(ws, "knock")
        ws.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True, "once": True})
        assert drain(g, "knockResult")["status"] == "admitted"


def test_only_host_can_answer_knocks(world):
    host, guest, ctx, ws, code = ask_world(world)
    other = world.user("Other")
    with ctx, world.c.websocket_connect(
            f"/ws?room={code}&user={other['userId']}&token={other['deviceToken']}") as o:
        world.knock(guest, code)
        drain(ws, "knock")
        o.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True, "once": True})
        assert drain(o, "error")["code"] == "not_host"
        # the knock is still pending and the host can still answer it
        with world.lobby(guest) as g:
            ws.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True, "once": True})
            assert drain(g, "knockResult")["status"] == "admitted"


def test_answer_without_pending_knock_and_malformed_answers(world):
    host, guest, ctx, ws, code = ask_world(world)
    with ctx:
        ws.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True})
        assert drain(ws, "error")["code"] == "no_knock"
        ws.send_json({"type": "knockAnswer", "allow": True})
        assert drain(ws, "error")["code"] == "bad_message"
        ws.send_json({"type": "knockAnswer", "to": "x", "allow": "maybe"})
        assert drain(ws, "error")["code"] == "bad_message"


def test_knock_timeout_expiry(world):
    host, guest, ctx, ws, code = ask_world(world)
    with ctx, world.lobby(guest) as g:
        world.knock(guest, code)
        drain(ws, "knock")
        world.clock.t += KNOCK_TTL_MS  # host answered too late
        ws.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True, "once": True})
        assert drain(ws, "error")["code"] == "knock_expired"
        assert world.friends(host)[guest["userId"]]["policy"] == "ask"  # a late "always" must not stick
        g.send_json({"type": "ping", "t0": 1})
        assert drain(g, "pong")  # nothing else was queued for the guest (no knockResult before the pong)
        # after expiry a fresh knock prompts the host again
        assert world.knock(guest, code).json()["status"] == "pending"
        assert drain(ws, "knock")["from"]["userId"] == guest["userId"]


def test_repeated_knock_while_pending_prompts_host_once(world):
    host, guest, ctx, ws, code = ask_world(world)
    with ctx:
        assert [world.knock(guest, code).json()["status"] for _ in range(3)] == ["pending"] * 3
        drain(ws, "knock")
        ws.send_json({"type": "ping", "t0": 1})
        types = []
        while (m := ws.receive_json())["type"] != "pong":
            types.append(m["type"])
        assert "knock" not in types


def test_deleting_a_policy_cancels_tokens_and_the_person_falls_back_to_ask(world):
    host, guest, ctx, ws, code = ask_world(world)
    world.policy(host, guest, "always")
    with ctx:
        tok = world.knock(guest, code).json()["token"]
        world.c.delete(f"/friends/{guest['userId']}", headers=host["h"])
        assert world.c.post(f"/rooms/{code}/admit", json={"token": tok}, headers=guest["h"]).status_code == 403
        assert world.knock(guest, code).json()["status"] == "pending"          # default ask, not denied


# ---- rate limit --------------------------------------------------------------------------------------
def test_knock_rate_limit_5_per_minute_per_pair(world):
    host, guest, third = world.user("Host"), world.user("Guest"), world.user("Third")
    world.befriend(host, guest)
    world.befriend(host, third)
    world.policy(host, guest, "never")  # denied knocks count too
    world.policy(host, third, "never")
    ctx, ws, code = setup_room(world, host)
    with ctx:
        codes = [world.knock(guest, code).status_code for _ in range(RATE_LIMIT + 2)]
        assert codes == [200] * RATE_LIMIT + [429, 429]
        assert world.knock(guest, code).headers["retry-after"] == "60"
        assert world.knock(third, code).status_code == 200  # other pair unaffected
        world.clock.t += 60_000
        assert world.knock(guest, code).status_code == 200  # window slid


def test_rate_limit_also_covers_strangers_guessing_a_code(world):
    host, stranger = world.user("Host"), world.user("Stranger")
    ctx, ws, code = setup_room(world, host)
    with ctx:
        codes = [world.knock(stranger, code).status_code for _ in range(RATE_LIMIT + 1)]
        assert codes[-1] == 429


# ---- presence ---------------------------------------------------------------------------------------------
def test_presence_online_only_with_live_socket_and_expires_after_90s(world):
    a, b = world.user("A"), world.user("B")
    world.befriend(a, b)
    assert world.friends(a)[b["userId"]]["online"] is False
    with world.lobby(b) as ws:
        assert world.friends(a)[b["userId"]]["online"] is True
        world.clock.t += PRESENCE_WINDOW_MS  # exactly 90 s: still fresh
        assert world.friends(a)[b["userId"]]["online"] is True
        world.clock.t += 1  # 90.001 s without a ping: offline although the socket is still open
        assert world.friends(a)[b["userId"]]["online"] is False
        ws.send_json({"type": "ping", "t0": 1})
        assert ws.receive_json()["type"] == "pong"
        assert world.friends(a)[b["userId"]]["online"] is True
    assert world.friends(a)[b["userId"]]["online"] is False  # socket closed


def test_two_sockets_one_stale_one_fresh_is_online(world):
    a, b = world.user("A"), world.user("B")
    world.befriend(a, b)
    with world.lobby(b) as s1:
        world.clock.t += 80_000
        with world.lobby(b):
            world.clock.t += 80_000  # s1 is 160 s stale, s2 is 80 s old
            assert world.friends(a)[b["userId"]]["online"] is True
            s1.send_json({"type": "ping", "t0": 1})
            s1.receive_json()


def test_room_socket_pings_count_as_presence(world):
    a, b = world.user("A"), world.user("B")
    world.befriend(a, b)
    with world.c.websocket_connect(f"/ws?room=new&user={b['userId']}&token={b['deviceToken']}") as ws:
        world.clock.t += 120_000
        assert world.friends(a)[b["userId"]]["online"] is False
        ws.send_json({"type": "ping", "t0": 1})
        while ws.receive_json()["type"] != "pong":
            pass
        assert world.friends(a)[b["userId"]]["online"] is True


# ---- listening / no room-code leak ----------------------------------------------------------------------------
def test_listening_populated_from_room_snapshot(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    ctx, ws, code = setup_room(world, host)
    with ctx:
        world.clock.t += 7_000
        row = world.friends(guest)[host["userId"]]
        assert row["online"] is True
        assert row["listening"] == {"roomCode": code, "title": "Weird Fishes", "artist": "Radiohead",
                                    "album": "In Rainbows", "positionMs": 7_000}
    assert world.friends(guest)[host["userId"]]["listening"] is None  # host left


def test_never_friend_gets_listening_null_and_no_room_code_anywhere(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    ctx, ws, code = setup_room(world, host)
    with ctx:
        # (1) the host's policy for the guest is "never": the guest must not learn the room code
        world.policy(host, guest, "never")
        r = world.c.get("/friends", headers=guest["h"])
        row = r.json()["friends"][0]
        assert row["online"] is True and row["listening"] is None
        assert code not in r.text and "roomCode" not in r.text
        assert code not in world.c.get("/friends", headers=host["h"]).text
        # (2) the viewer's own row policy is "never" for that friend: listening is null as well
        world.policy(host, guest, "ask")
        world.policy(guest, host, "never")
        r = world.c.get("/friends", headers=guest["h"])
        assert r.json()["friends"][0]["listening"] is None and code not in r.text
        # (3) switching the host's policy back to ask/always reveals it again
        world.policy(guest, host, "ask")
        assert world.friends(guest)[host["userId"]]["listening"]["roomCode"] == code
        world.policy(host, guest, "always")
        assert world.friends(guest)[host["userId"]]["listening"]["roomCode"] == code


def test_never_listening_null_for_viewer_row_policy_never(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    ctx, ws, code = setup_room(world, host)
    with ctx:
        world.policy(host, guest, "never")  # host's view of guest: guest has no room, fine
        row = world.friends(host)[guest["userId"]]
        assert row["policy"] == "never" and row["listening"] is None


def test_listening_follows_the_room_owners_policy_for_the_viewer(world):
    owner, friend, viewer = world.user("Owner"), world.user("Friend"), world.user("Viewer")
    world.policy(owner, viewer, "never")                      # the owner does not want the viewer to see their room
    ctx, ws, code = setup_room(world, owner)
    with ctx, world.c.websocket_connect(f"/ws?room={code}&user={friend['userId']}&token={friend['deviceToken']}"):
        r = world.c.get("/friends", headers=viewer["h"])
        row = next(x for x in r.json()["friends"] if x["userId"] == friend["userId"])
        assert row["online"] is True and row["listening"] is None and code not in r.text
        world.policy(owner, viewer, "ask")                    # back to the default: now it shows
        assert world.friends(viewer)[friend["userId"]]["listening"]["roomCode"] == code


def test_deleting_a_never_restores_the_default_and_listening_shows_again(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.policy(guest, host, "never")                        # the viewer hides the host from themselves
    ctx, ws, code = setup_room(world, host)
    with ctx:
        r = world.c.get("/friends", headers=guest["h"])
        assert world.friends(guest)[host["userId"]]["listening"] is None and code not in r.text
        world.c.delete(f"/friends/{host['userId']}", headers=guest["h"])
        assert world.friends(guest)[host["userId"]]["listening"]["roomCode"] == code


# ---- websocket auth -------------------------------------------------------------------------------------------------
def test_ws_user_requires_valid_device_token(world):
    a, b = world.user("A"), world.user("B")
    bad = [f"/ws?room=new&user={a['userId']}", f"/ws?room=new&user={a['userId']}&token={b['deviceToken']}",
           f"/ws?room=new&user={a['userId']}&token=nope", f"/ws?user={a['userId']}&token=" + "0" * 32]
    for url in bad:
        with world.c.websocket_connect(url) as ws:
            with pytest.raises(Exception):
                ws.receive_json()
    assert world.app.state.presence.sockets == {}
    with world.c.websocket_connect("/ws") as ws:  # neither room nor user
        with pytest.raises(Exception):
            ws.receive_json()


def test_ws_accepts_token_in_header(world):
    a = world.user("A")
    with world.c.websocket_connect(f"/ws?user={a['userId']}", headers=a["h"]) as ws:
        ws.send_json({"type": "ping", "t0": 2})
        assert ws.receive_json()["t0"] == 2
        assert a["userId"] in world.app.state.presence.sockets


def test_lobby_socket_rejects_everything_but_ping(world):
    a = world.user("A")
    with world.lobby(a) as ws:
        ws.send_json({"type": "play", "index": 0})
        assert ws.receive_json()["code"] == "unsupported"
        ws.send_text("zzz")
        assert ws.receive_json()["code"] == "bad_message"
        ws.send_json({"type": "ping"})  # no t0
        assert ws.receive_json()["code"] == "unsupported"


def test_default_name_comes_from_identity(world):
    a = world.user("Naz")
    with world.c.websocket_connect(f"/ws?room=new&user={a['userId']}&token={a['deviceToken']}") as ws:
        ws.send_json({"type": "hello"})
        s = ws.receive_json()
        assert [m["name"] for m in s["members"]] == ["Naz"]


# ---- presence from a room socket alone ------------------------------------------------------
def test_room_socket_alone_is_online_and_listening_without_a_lobby_socket(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    assert world.friends(guest)[host["userId"]]["online"] is False
    ctx, ws, code = setup_room(world, host)  # only a room socket; no lobby socket exists
    with ctx:
        assert world.app.state.presence.sockets.keys() == {host["userId"]}
        row = world.friends(guest)[host["userId"]]
        assert row["online"] is True
        assert row["listening"]["roomCode"] == code and row["listening"]["title"] == "Weird Fishes"
    row = world.friends(guest)[host["userId"]]
    assert row["online"] is False and row["listening"] is None  # leaving the room clears both


def test_any_frame_on_a_room_socket_keeps_presence_fresh(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.befriend(host, guest)
    ctx, ws, code = setup_room(world, host)
    with ctx:
        for _ in range(4):  # a busy client that never sends `ping`: queue/seek traffic is enough
            world.clock.t += 60_000
            ws.send_json({"type": "pause"})
            ws.send_json({"type": "resume"})
            ws.send_json({"type": "hello"})  # round trip (no ping) so the frames are processed
            while ws.receive_json()["type"] != "state":
                pass
            assert world.friends(guest)[host["userId"]]["online"] is True
        world.clock.t += 91_000  # silent for > 90 s: stale
        assert world.friends(guest)[host["userId"]]["online"] is False
