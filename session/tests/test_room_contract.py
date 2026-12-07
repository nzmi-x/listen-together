"""Client/server contract for per-user rooms, on isolated local fixtures only (tmp users.json, in-process app, no
network, no live identities). The golden payload shapes in tests/fixtures/*.json are captured from this app by
`UPDATE_FIXTURES=1 pytest tests/test_room_contract.py`, and every run compares the live payloads with them."""
import json
import os
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

from session.main import create_app
from fastapi.testclient import TestClient
from tests.conftest import Clock

FIX = Path(__file__).parent / "fixtures"
T = {"key": "qobuz:1", "title": "Weird Fishes", "artist": "Radiohead", "album": "In Rainbows", "durationMs": 300000}


def shape(x):
    """A payload reduced to its keys and value types, so a fixture pins the contract and not the data."""
    if isinstance(x, dict):
        return {k: shape(v) for k, v in sorted(x.items())}
    if isinstance(x, list):
        return [shape(x[0])] if x else []
    return "null" if x is None else type(x).__name__


def golden(name, payload):
    path, got = FIX / f"{name}.json", shape(payload)
    if os.environ.get("UPDATE_FIXTURES"):
        path.write_text(json.dumps(got, indent=2) + "\n")
    assert json.loads(path.read_text()) == got, f"{name} no longer matches {path}"


def owner_url(owner, user=None, **q):
    u = f"/ws?owner={owner['userId']}"
    if user:
        u += f"&user={user['userId']}&token={user['deviceToken']}"
    return u + "".join(f"&{k}={v}" for k, v in q.items())


def policy(world, u, value):
    assert world.c.post("/rooms/mine/policy", json={"policy": value}, headers=u["h"]).status_code == 200


def invite(world, owner, guest):
    r = world.c.post(f"/rooms/{owner['userId']}/invite", json={"userId": guest["userId"]}, headers=owner["h"])
    assert r.status_code == 200, r.text


def revoke(world, owner, guest):
    r = world.c.delete(f"/rooms/{owner['userId']}/invite/{guest['userId']}", headers=owner["h"])
    assert r.status_code == 200, r.text


def refused(world, url):
    with pytest.raises(WebSocketDisconnect) as e:
        with world.c.websocket_connect(url) as ws:
            ws.receive_json()
    return e.value.code, e.value.reason


def state_of(ws):
    while (m := ws.receive_json())["type"] != "state":
        pass
    return m


def until(ws, kind):
    while (m := ws.receive_json())["type"] != kind:
        pass
    return m


def closed_with(ws):
    with pytest.raises(WebSocketDisconnect) as e:
        while True:
            ws.receive_json()
    return e.value.code, e.value.reason


# ---- /friends: the caller's own room block and each friend's policy --------------------------------------------
def test_friends_has_usable_room_defaults_before_any_room_exists_and_creates_nothing(world):
    a, b = world.user("A"), world.user("B")
    j = world.c.get("/friends", headers=a["h"]).json()
    assert j["room"] == {"policy": "ask", "invited": []}
    assert j["friends"][0]["room"]["policy"] == "ask"
    assert world.app.state.ownrooms.get(a["userId"]) is None and not world.app.state.registry.rooms
    golden("friends_cold", j)


def test_friends_reads_back_policy_and_invites_and_survives_a_cold_restart(world, tmp_path):
    a, b, c = world.user("A"), world.user("B"), world.user("C")
    policy(world, a, "private")
    invite(world, a, b)
    invite(world, a, c)
    j = world.c.get("/friends", headers=a["h"]).json()
    assert j["room"] == {"policy": "private", "invited": [b["userId"], c["userId"]]}
    revoke(world, a, b)
    assert world.c.get("/friends", headers=a["h"]).json()["room"]["invited"] == [c["userId"]]
    # what B sees of A's room: the policy is part of the row
    row = world.friends(b)[a["userId"]]["room"]
    assert row["policy"] == "private" and row["joinable"] == "closed" and row["invited"] is False
    # a fresh process reading the same users.json gives the same answer
    with TestClient(create_app(Clock(), users_path=world.users_path)) as c2:
        again = c2.get("/friends", headers=a["h"]).json()
        assert again["room"] == {"policy": "private", "invited": [c["userId"]]}
        golden("friends_warm", again)


# ---- the permanent room's state carries its policy -----------------------------------------------------------------
def test_permanent_state_includes_policy_and_a_change_reaches_members(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    policy(world, owner, "public")
    with world.c.websocket_connect(owner_url(owner, owner)) as oh:
        s = state_of(oh)
        assert s["policy"] == "public" and s["hostName"] == "Owner"
        golden("state_permanent", s)
        with world.c.websocket_connect(owner_url(owner, guest)) as gh:
            assert state_of(gh)["policy"] == "public"
            until(oh, "state")
            policy(world, owner, "ask")
            assert state_of(oh)["policy"] == "ask" and state_of(gh)["policy"] == "ask"


def test_ordinary_rooms_keep_their_legacy_state_shape(world):
    with world.c.websocket_connect("/ws?room=new&name=H") as ws:
        assert "policy" not in state_of(ws)


# ---- knock / admit by owner ------------------------------------------------------------------------------------------
def test_knock_on_an_owner_who_never_opened_a_room_is_rejected_and_creates_nothing(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    r = world.c.post(f"/rooms/{owner['userId']}/knock", headers=guest["h"])
    assert r.status_code == 200 and r.json() == {"status": "denied", "token": None, "reason": "host_offline"}
    assert world.app.state.ownrooms.get(owner["userId"]) is None and world.app.state.registry.permanent == {}
    assert not world.app.state.registry.rooms


def test_knock_on_an_ask_room_whose_owner_is_away_is_rejected_promptly_with_no_pending_state(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    code = world.c.get("/rooms/mine", headers=owner["h"]).json()["code"]
    r = world.c.post(f"/rooms/{owner['userId']}/knock", headers=guest["h"])
    assert r.json() == {"status": "denied", "token": None, "reason": "host_offline"}
    assert not world.app.state.knocks.pending
    # also when only a lobby socket (which cannot answer) is up
    with world.lobby(owner):
        assert world.c.post(f"/rooms/{code}/knock", headers=guest["h"]).json()["status"] == "denied"


def test_knock_reaches_an_owner_who_is_present_and_admit_works_by_owner(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    with world.c.websocket_connect(owner_url(owner, owner)) as oh, world.lobby(guest) as lobby:
        state_of(oh)
        assert world.c.post(f"/rooms/{owner['userId']}/knock", headers=guest["h"]).json() == {"status": "pending", "token": None}
        k = until(oh, "knock")
        oh.send_json({"type": "knockAnswer", "to": k["from"]["userId"], "allow": True, "once": True})
        res = until(lobby, "knockResult")
        assert res["status"] == "admitted"
        assert world.c.post(f"/rooms/{owner['userId']}/admit", json={"token": res["token"]}, headers=guest["h"]).status_code == 200
        with world.c.websocket_connect(owner_url(owner, guest)) as gh:
            assert state_of(gh)["hostName"] == "Owner"


def test_public_and_per_person_always_still_admit_an_offline_owners_room(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    policy(world, owner, "public")
    assert world.c.post(f"/rooms/{owner['userId']}/knock", headers=guest["h"]).json()["status"] == "admitted"


# ---- owner-only management ----------------------------------------------------------------------------------------------
def test_invite_routes_need_the_real_owner_uid_and_only_the_owner(world):
    owner, guest, other = world.user("Owner"), world.user("Guest"), world.user("Other")
    body = {"userId": guest["userId"]}
    assert world.c.post("/rooms/mine/invite", json=body, headers=owner["h"]).status_code == 404   # no `mine` alias
    assert world.c.post(f"/rooms/{owner['userId']}/invite", json=body, headers=owner["h"]).status_code == 200
    for who in (guest, other):
        assert world.c.post(f"/rooms/{owner['userId']}/invite", json={"userId": other["userId"]}, headers=who["h"]).status_code == 403
        assert world.c.get(f"/rooms/{owner['userId']}/invite", headers=who["h"]).status_code == 403
        assert world.c.delete(f"/rooms/{owner['userId']}/invite/{guest['userId']}", headers=who["h"]).status_code == 403
    assert world.c.post(f"/rooms/{owner['userId']}/invite", json=body).status_code == 401
    assert world.app.state.ownrooms.invites(owner["userId"]) == [guest["userId"]]


def test_a_guest_cannot_change_the_owners_policy(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    policy(world, guest, "private")                       # that is the guest's own room
    assert world.c.get("/rooms/mine", headers=owner["h"]).json()["policy"] == "ask"
    assert world.friends(owner)[guest["userId"]]["room"]["policy"] == "private"


# ---- revocation: two clients ---------------------------------------------------------------------------------------------
def test_revoke_ends_a_private_guests_access_at_once_and_spares_everyone_else(world):
    owner, g1, g2 = world.user("Owner"), world.user("G1"), world.user("G2")
    policy(world, owner, "private")
    invite(world, owner, g1)
    invite(world, owner, g2)
    with world.c.websocket_connect(owner_url(owner, owner)) as oh:
        o_state = state_of(oh)
        with world.c.websocket_connect(owner_url(owner, g1)) as h1:
            s1 = state_of(h1)
            with world.c.websocket_connect(owner_url(owner, g2)) as h2:
                s2 = state_of(h2)
                until(oh, "state"), until(oh, "state")
                revoke(world, owner, g1)
                assert closed_with(h1) == (4403, "invite revoked")                # socket membership ends now
                left = until(oh, "state")
                assert [m["name"] for m in left["members"]] == ["Owner", "G2"]       # the others are told
                # g1's own seat and a fresh try are both refused; no grant or token survives
                assert refused(world, owner_url(owner, g1, seat=s1["seat"])) == (4403, "invite only")
                assert refused(world, owner_url(owner, g1)) == (4403, "invite only")
                code = world.app.state.ownrooms.get(owner["userId"])["code"]
                assert (code, g1["userId"]) not in world.app.state.knocks.grants
                # unrelated seats are untouched: G2 stays connected and the owner can reconnect on theirs
                h2.send_json({"type": "ping", "t0": 1})
                assert until(h2, "pong")
        with world.c.websocket_connect(owner_url(owner, g2, seat=s2["seat"])) as h2b:      # a legitimate reconnect
            assert state_of(h2b)["you"] == s2["you"]
    with world.c.websocket_connect(owner_url(owner, owner, seat=o_state["seat"])) as ob:
        assert state_of(ob)["you"] == o_state["you"]


def test_revoke_drops_a_spent_grant_an_unspent_token_and_a_seat_of_a_guest_who_already_left(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    policy(world, owner, "private")
    invite(world, owner, guest)
    with world.c.websocket_connect(owner_url(owner, guest)) as gh:
        seat = state_of(gh)["seat"]
    reg, knocks = world.app.state.registry, world.app.state.knocks
    code = world.app.state.ownrooms.get(owner["userId"])["code"]
    knocks.grant(code, guest["userId"], world.clock())
    tok = knocks.issue(code, guest["userId"], owner["userId"], world.clock())
    assert any(k[0] == code and v["uid"] == guest["userId"] for k, v in reg.seats.items())
    revoke(world, owner, guest)
    assert not any(k[0] == code and v["uid"] == guest["userId"] for k, v in reg.seats.items())
    assert not knocks.grants and tok not in knocks.tokens
    assert refused(world, owner_url(owner, guest, seat=seat)) == (4403, "invite only")


def test_revoke_in_a_public_room_leaves_a_sitting_guest_alone(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    policy(world, owner, "public")
    invite(world, owner, guest)
    with world.c.websocket_connect(owner_url(owner, guest)) as gh:
        state_of(gh)
        revoke(world, owner, guest)
        gh.send_json({"type": "ping", "t0": 1})
        assert until(gh, "pong")                                 # public: still allowed in


def test_switching_to_private_removes_uninvited_guests_but_keeps_the_invited(world):
    owner, kept, out = world.user("Owner"), world.user("Kept"), world.user("Out")
    policy(world, owner, "public")
    invite(world, owner, kept)
    with world.c.websocket_connect(owner_url(owner, owner)) as oh:
        state_of(oh)
        with world.c.websocket_connect(owner_url(owner, kept)) as hk, world.c.websocket_connect(owner_url(owner, out)) as ho:
            state_of(hk), state_of(ho)
            policy(world, owner, "private")
            assert closed_with(ho) == (4403, "room is private")
            hk.send_json({"type": "ping", "t0": 1})
            assert until(hk, "pong")
            assert refused(world, owner_url(owner, out)) == (4403, "invite only")


def test_a_revoked_guest_who_was_host_in_an_empty_room_hands_it_back(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    policy(world, owner, "private")
    invite(world, owner, guest)
    with world.c.websocket_connect(owner_url(owner, guest)) as gh:
        assert state_of(gh)["hostName"] == "Guest"               # owner away: the invited guest hosts
        revoke(world, owner, guest)
        assert closed_with(gh) == (4403, "invite revoked")
    room = world.app.state.registry.rooms[world.app.state.ownrooms.get(owner["userId"])["code"]]
    assert room.members == [] and room.host_id is None


# ---- the bot error is code-free -------------------------------------------------------------------------------------------
def test_bot_elsewhere_error_has_a_machine_reason_and_no_room_code():
    from session.room import Room
    r = Room(code="ABC123", bot_lobby=True)
    r.apply({"type": "join", "name": "H"}, 1, "m1")
    r.bot = {"reason": "elsewhere", "room": "ZZZ999"}
    (_, e), = r.apply({"type": "bot.stop"}, 2, "m1")
    assert e["code"] == "bot_elsewhere" and e["reason"] == "elsewhere"
    assert "ZZZ999" not in e["message"] and "ABC123" not in e["message"]


def test_a_seat_never_outranks_a_closed_door_even_if_the_invite_vanished_some_other_way(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    policy(world, owner, "private")
    invite(world, owner, guest)
    with world.c.websocket_connect(owner_url(owner, guest)) as gh:
        seat = state_of(gh)["seat"]
    world.app.state.ownrooms.uninvite(owner["userId"], guest["userId"])      # bypasses the endpoint: seat survives
    assert refused(world, owner_url(owner, guest, seat=seat)) == (4403, "invite only")
