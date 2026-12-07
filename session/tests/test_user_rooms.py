"""Every user has one permanent room, addressed by owner: /rooms/mine, room policy, invites, join by owner."""
import time

import pytest
from fastapi.testclient import TestClient

from session.main import create_app
from tests.conftest import Clock

T = {"key": "qobuz:1", "title": "Weird Fishes", "artist": "Radiohead", "album": "In Rainbows", "durationMs": 300000}


def mine(world, u):
    r = world.c.get("/rooms/mine", headers=u["h"])
    assert r.status_code == 200, r.text
    return r.json()


def set_policy(world, u, policy):
    r = world.c.post("/rooms/mine/policy", json={"policy": policy}, headers=u["h"])
    assert r.status_code == 200, r.text


def row_of(world, viewer, owner):
    return world.friends(viewer)[owner["userId"]]["room"]


def by_owner(owner, user=None, **q):
    u = f"/ws?owner={owner['userId']}"
    if user:
        u += f"&user={user['userId']}&token={user['deviceToken']}"
    return u + "".join(f"&{k}={v}" for k, v in q.items())


def refused(world, url):
    with pytest.raises(Exception) as e:
        with world.c.websocket_connect(url) as ws:
            ws.receive_json()
    return getattr(e.value, "code", None), getattr(e.value, "reason", "")


def first(ws):
    return ws.receive_json()


# ---- /rooms/mine ---------------------------------------------------------------------------------------------
def test_room_is_created_on_first_call_and_reused(world):
    a = world.user("A")
    r1, r2 = mine(world, a), mine(world, a)
    assert r1 == r2 and set(r1) == {"code", "policy", "members", "listening"}
    assert r1["policy"] == "ask" and r1["members"] == 0 and r1["listening"] is None and len(r1["code"]) == 6
    assert world.c.get("/rooms/mine").status_code == 401                      # authed
    other = mine(world, world.user("B"))
    assert other["code"] != r1["code"]


def test_the_code_and_policy_survive_a_restart(world, tmp_path):
    a = world.user("A")
    code = mine(world, a)["code"]
    set_policy(world, a, "private")
    app2 = create_app(Clock(), users_path=world.users_path)
    with TestClient(app2) as c2:
        r = c2.get("/rooms/mine", headers=a["h"]).json()
    assert r["code"] == code and r["policy"] == "private"


def test_policy_validation(world):
    a = world.user("A")
    assert world.c.post("/rooms/mine/policy", json={"policy": "secret"}, headers=a["h"]).status_code == 422
    assert world.c.post("/rooms/mine/policy", json={"policy": "public"}).status_code == 401


def test_mine_reports_members_and_what_is_playing(world):
    a = world.user("A")
    with world.c.websocket_connect(by_owner(a, a)) as ws:
        first(ws)
        ws.send_json({"type": "queue.add", "tracks": [T]})
        ws.send_json({"type": "play", "index": 0})
        ws.send_json({"type": "ping", "t0": 1})
        while ws.receive_json()["type"] != "pong":
            pass
        m = mine(world, a)
        assert m["members"] == 1 and m["listening"]["title"] == "Weird Fishes" and m["listening"]["playing"] is True


# ---- friends payload: open / knock / invite / closed ---------------------------------------------------------
def test_policy_changes_show_up_in_the_friends_payload(world):
    owner, viewer = world.user("Owner"), world.user("Viewer")
    assert row_of(world, viewer, owner) == {"joinable": "knock", "policy": "ask", "members": 0, "listening": None, "invited": False}
    set_policy(world, owner, "public")
    assert row_of(world, viewer, owner)["joinable"] == "open"
    set_policy(world, owner, "private")
    assert row_of(world, viewer, owner) == {"joinable": "closed", "policy": "private", "members": 0, "listening": None, "invited": False}
    assert world.c.post(f"/rooms/{owner['userId']}/invite", json={"userId": viewer["userId"]},
                        headers=owner["h"]).status_code == 200
    assert row_of(world, viewer, owner)["joinable"] == "invite" and row_of(world, viewer, owner)["invited"] is True
    set_policy(world, owner, "ask")
    assert row_of(world, viewer, owner)["joinable"] == "invite"             # an invite skips the knock
    world.c.delete(f"/rooms/{owner['userId']}/invite/{viewer['userId']}", headers=owner["h"])
    assert row_of(world, viewer, owner) == {"joinable": "knock", "policy": "ask", "members": 0, "listening": None, "invited": False}


def test_per_person_policy_still_applies(world):
    owner, viewer = world.user("Owner"), world.user("Viewer")
    world.policy(owner, viewer, "always")
    assert row_of(world, viewer, owner)["joinable"] == "open"
    world.policy(owner, viewer, "never")
    assert row_of(world, viewer, owner)["joinable"] == "closed"
    set_policy(world, owner, "private")
    assert row_of(world, viewer, owner)["joinable"] == "closed"


def test_a_full_room_is_not_open(world, monkeypatch):
    import session.main as m
    monkeypatch.setattr(m, "MAX_MEMBERS", 1)
    owner, viewer = world.user("Owner"), world.user("Viewer")
    set_policy(world, owner, "public")
    with world.c.websocket_connect(by_owner(owner, owner)) as ws:
        first(ws)
        assert row_of(world, viewer, owner)["joinable"] == "closed" and row_of(world, viewer, owner)["members"] == 1


def test_friends_payload_never_discloses_a_room_code_and_hides_listening_when_closed(world):
    owner, viewer = world.user("Owner"), world.user("Viewer")
    code = mine(world, owner)["code"]
    set_policy(world, owner, "public")
    with world.c.websocket_connect(by_owner(owner, owner)) as ws:
        first(ws)
        ws.send_json({"type": "queue.add", "tracks": [T]})
        ws.send_json({"type": "play", "index": 0})
        ws.send_json({"type": "ping", "t0": 1})
        while ws.receive_json()["type"] != "pong":
            pass
        r = row_of(world, viewer, owner)
        assert r["joinable"] == "open" and r["members"] == 1 and r["listening"]["title"] == "Weird Fishes"
        assert "roomCode" not in r["listening"] and code not in str(r)
        set_policy(world, owner, "private")
        r = row_of(world, viewer, owner)
        assert r["joinable"] == "closed" and r["listening"] is None


def test_friends_works_for_a_user_whose_room_was_never_opened_and_creates_nothing(world):
    a, b = world.user("A"), world.user("B")
    row = world.friends(a)[b["userId"]]
    assert row["room"] == {"joinable": "knock", "policy": "ask", "members": 0, "listening": None, "invited": False}
    assert world.app.state.ownrooms.get(b["userId"]) is None and world.app.state.registry.permanent == {}
    assert len(world.app.state.registry.rooms) == 0                          # viewing a friend made no room


# ---- join by owner honours all four -----------------------------------------------------------------------------
def test_join_by_owner_public_is_granted_immediately(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    set_policy(world, owner, "public")
    with world.c.websocket_connect(by_owner(owner, guest)) as g:
        s = first(g)
        assert s["type"] == "state" and s["seat"].startswith("s_")
    with world.c.websocket_connect(by_owner(owner)) as anon:                 # even without an account
        assert first(anon)["type"] == "state"


def test_join_by_owner_ask_needs_the_knock_flow(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    mine(world, owner)
    assert refused(world, by_owner(owner, guest)) == (4403, "admission required")
    assert refused(world, by_owner(owner)) == (4403, "admission required")
    with world.c.websocket_connect(by_owner(owner, owner)) as h:             # the owner is in: knocks reach them
        first(h)
        r = world.c.post(f"/rooms/{owner['userId']}/knock", headers=guest["h"])      # by owner id, no code
        assert r.json() == {"status": "pending", "token": None}
        while h.receive_json()["type"] != "knock":
            pass
        with world.lobby(guest) as lobby:
            h.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True, "once": True})
            tok = lobby.receive_json()["token"]
        with world.c.websocket_connect(by_owner(owner, guest, admit=tok)) as g:
            assert first(g)["type"] == "state"
        assert refused(world, by_owner(owner, guest, admit=tok))[0] == 4403             # single use


def test_join_by_owner_always_policy_skips_the_knock(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    world.policy(owner, guest, "always")
    with world.c.websocket_connect(by_owner(owner, guest)) as g:
        assert first(g)["type"] == "state"
    assert world.c.post(f"/rooms/{owner['userId']}/knock", headers=guest["h"]).json()["status"] == "admitted"


def test_join_by_owner_private_admits_only_the_invited(world):
    owner, friend, stranger = world.user("Owner"), world.user("Friend"), world.user("Stranger")
    set_policy(world, owner, "private")
    assert refused(world, by_owner(owner, stranger)) == (4403, "invite only")
    assert refused(world, by_owner(owner)) == (4403, "invite only")
    world.c.post(f"/rooms/{owner['userId']}/invite", json={"userId": friend["userId"]}, headers=owner["h"])
    with world.c.websocket_connect(by_owner(owner, friend)) as f:            # no knock, no token
        assert first(f)["type"] == "state"
    assert refused(world, by_owner(owner, stranger))[1] == "invite only"
    assert world.c.post(f"/rooms/{owner['userId']}/knock", headers=stranger["h"]).json()["status"] == "denied"
    assert world.c.post(f"/rooms/{owner['userId']}/knock", headers=friend["h"]).json()["status"] == "admitted"


def test_the_owner_always_gets_in_and_is_host_of_their_own_room(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    set_policy(world, owner, "public")
    with world.c.websocket_connect(by_owner(owner, guest)) as g:             # a guest gets there first and is host
        gs = first(g)
        assert gs["hostId"] == gs["you"]
        set_policy(world, owner, "private")
        with world.c.websocket_connect(by_owner(owner, owner)) as o:         # private, but it is their room
            os_ = first(o)
            assert os_["hostId"] == os_["you"] != gs["you"]                    # and they are the host now


def test_unknown_owner_is_404(world):
    guest = world.user("Guest")
    assert refused(world, by_owner({"userId": "no-such-user"}, guest)) == (4404, "unknown owner")
    assert world.c.post("/rooms/no-such-user/knock", headers=guest["h"]).status_code == 404
    assert world.c.post("/rooms/no-such-user/invite", json={"userId": guest["userId"]},
                        headers=guest["h"]).status_code == 404


def test_the_room_code_still_works_and_follows_the_same_rules(world):
    owner, guest = world.user("Owner"), world.user("Guest")
    code = mine(world, owner)["code"]
    set_policy(world, owner, "public")
    with world.c.websocket_connect(f"/ws?room={code}&user={guest['userId']}&token={guest['deviceToken']}") as g:
        assert first(g)["type"] == "state"
    set_policy(world, owner, "private")
    assert refused(world, f"/ws?room={code}&user={guest['userId']}&token={guest['deviceToken']}") == (4403, "invite only")


def test_a_permanent_room_comes_back_after_it_was_reaped(world):
    from session.main import EMPTY_TTL_MS
    owner = world.user("Owner")
    set_policy(world, owner, "public")
    code = mine(world, owner)["code"]
    with world.c.websocket_connect(by_owner(owner, owner)) as ws:
        first(ws)
    reg = world.app.state.registry
    for _ in range(200):                                                      # the server's leave runs after the close
        if code in reg.empty_since:
            break
        time.sleep(0.01)
    assert code in reg.empty_since
    world.clock.t += EMPTY_TTL_MS + 1
    assert world.app.state.registry.get("ZZZZZZ") is None                    # reap runs on lookups
    assert code not in world.app.state.registry.rooms
    with world.c.websocket_connect(by_owner(owner, owner)) as ws:            # same code, a fresh live room
        assert first(ws)["type"] == "state"
    assert mine(world, owner)["code"] == code


# ---- invites ------------------------------------------------------------------------------------------------
def test_invites_list_add_remove_and_persist_across_a_restart(world):
    owner, a, b = world.user("Owner"), world.user("A"), world.user("B")
    oid = owner["userId"]
    for u in (a, b):
        assert world.c.post(f"/rooms/{oid}/invite", json={"userId": u["userId"]}, headers=owner["h"]).status_code == 200
    world.c.post(f"/rooms/{oid}/invite", json={"userId": a["userId"]}, headers=owner["h"])         # idempotent
    got = world.c.get(f"/rooms/{oid}/invite", headers=owner["h"]).json()["invites"]
    assert sorted(x["userId"] for x in got) == sorted([a["userId"], b["userId"]]) and {x["name"] for x in got} == {"A", "B"}
    world.c.delete(f"/rooms/{oid}/invite/{b['userId']}", headers=owner["h"])
    app2 = create_app(Clock(), users_path=world.users_path)                   # "restart"
    with TestClient(app2) as c2:
        got2 = c2.get(f"/rooms/{oid}/invite", headers=owner["h"]).json()["invites"]
        assert [x["userId"] for x in got2] == [a["userId"]]
        rows = {f["userId"]: f for f in c2.get("/friends", headers=a["h"]).json()["friends"]}
        assert rows[oid]["room"]["invited"] is True                           # a is still on the list after the restart
        rows_b = {f["userId"]: f for f in c2.get("/friends", headers=b["h"]).json()["friends"]}
        assert rows_b[oid]["room"]["invited"] is False                        # b was removed before it


def test_only_the_host_can_manage_invites(world):
    owner, other, victim = world.user("Owner"), world.user("Other"), world.user("V")
    oid = owner["userId"]
    assert world.c.post(f"/rooms/{oid}/invite", json={"userId": victim["userId"]}, headers=other["h"]).status_code == 403
    assert world.c.get(f"/rooms/{oid}/invite", headers=other["h"]).status_code == 403
    assert world.c.delete(f"/rooms/{oid}/invite/{victim['userId']}", headers=other["h"]).status_code == 403
    assert world.c.post(f"/rooms/{oid}/invite", json={"userId": victim["userId"]}).status_code == 401
    assert world.c.post(f"/rooms/{oid}/invite", json={"userId": "ghost"}, headers=owner["h"]).status_code == 404
    assert world.c.post(f"/rooms/{oid}/invite", json={"userId": oid}, headers=owner["h"]).status_code == 400
    assert world.c.get(f"/rooms/{oid}/invite", headers=owner["h"]).json() == {"invites": []}


def test_removing_an_invite_closes_the_door_again(world):
    owner, friend = world.user("Owner"), world.user("Friend")
    oid = owner["userId"]
    set_policy(world, owner, "private")
    world.c.post(f"/rooms/{oid}/invite", json={"userId": friend["userId"]}, headers=owner["h"])
    world.c.delete(f"/rooms/{oid}/invite/{friend['userId']}", headers=owner["h"])
    assert refused(world, by_owner(owner, friend)) == (4403, "invite only")
