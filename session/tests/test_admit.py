"""C1 admit gate on room sockets, C2 seats for users, H4 knockResult on the lobby socket."""
import pytest

from session.knock import GRANT_TTL_MS, RESULT_TTL_MS


def first(ws):
    return ws.receive_json()


def url(code, user=None, **q):
    base = f"/ws?room={code}"
    if user:
        base += f"&user={user['userId']}&token={user['deviceToken']}"
    return base + "".join(f"&{k}={v}" for k, v in q.items())


def refused(world, u):
    """Connect expecting a close; returns (code, reason)."""
    with pytest.raises(Exception) as e:
        with world.c.websocket_connect(u) as ws:
            ws.receive_json()
    return getattr(e.value, "code", None), getattr(e.value, "reason", "")


@pytest.fixture
def owned(world):
    """A room opened by a registered host who allows nobody by default; yields (world, host, guest, code, host_ws)."""
    host, guest = world.user("Host"), world.user("Guest")
    world.policy(host, guest, "always")
    with world.host_ws(host) as hws:
        first(hws)
        code = next(iter(world.app.state.registry.rooms))
        yield world, host, guest, code, hws


def test_join_without_a_grant_is_rejected_4403(owned):
    world, host, guest, code, _ = owned
    assert refused(world, url(code, guest)) == (4403, "admission required")
    assert refused(world, url(code)) == (4403, "admission required")                      # anonymous too
    assert refused(world, url(code, guest, admit="nonsense")) == (4403, "admission required")
    stranger = world.user("Stranger")
    assert refused(world, url(code, stranger)) == (4403, "admission required")


def test_the_knock_token_is_accepted_once_on_the_socket(owned):
    world, host, guest, code, hws = owned
    tok = world.knock(guest, code).json()["token"]
    with world.c.websocket_connect(url(code, guest, admit=tok)) as g:
        assert first(g)["type"] == "state"
    assert refused(world, url(code, guest, admit=tok))[0] == 4403                          # consumed


def test_a_token_is_bound_to_its_user_and_room(owned):
    world, host, guest, code, hws = owned
    other = world.user("Other")
    tok = world.knock(guest, code).json()["token"]
    assert refused(world, url(code, other, admit=tok))[0] == 4403
    assert refused(world, url(code, admit=tok))[0] == 4403                                 # no user proof, no entry
    with world.c.websocket_connect(url(code, guest, admit=tok)) as g:                      # still valid for its owner
        assert first(g)["type"] == "state"


def test_admit_endpoint_records_a_grant_that_the_next_socket_consumes_once(owned):
    world, host, guest, code, _ = owned
    tok = world.knock(guest, code).json()["token"]
    assert world.c.post(f"/rooms/{code}/admit", json={"token": tok}, headers=guest["h"]).status_code == 200
    with world.c.websocket_connect(url(code, guest)) as g:
        assert first(g)["type"] == "state"
    assert refused(world, url(code, guest))[0] == 4403                                     # the grant was used up


def test_a_grant_expires(owned):
    world, host, guest, code, _ = owned
    world.app.state.knocks.grant(code, guest["userId"], world.clock())
    world.clock.t += GRANT_TTL_MS + 1
    assert refused(world, url(code, guest))[0] == 4403


def test_the_owner_rejoins_after_a_drop_without_a_knock_even_if_the_host_moved_on(world):
    host, guest = world.user("Host"), world.user("Guest")
    with world.host_ws(host) as h:
        code = next(iter(world.app.state.registry.rooms))
        first(h)
        with world.join(guest, code) as g:
            first(g)
            h.close()                                              # the host drops; the guest becomes host
        # the room is now empty of everyone; the owner comes back with no token, no grant, no seat
        with world.c.websocket_connect(url(code, host)) as h2:
            s = first(h2)
            assert s["type"] == "state" and s["you"].startswith("m_") and s["hostId"] == s["you"]
    stranger = world.user("Stranger")
    assert refused(world, url(code, stranger))[0] == 4403


def test_the_owner_rejoins_while_another_member_is_host(world):
    host, guest = world.user("Host"), world.user("Guest")
    with world.host_ws(host) as h:
        code = next(iter(world.app.state.registry.rooms))
        first(h)
        with world.join(guest, code) as g:
            first(g)
            h.close()
            with world.c.websocket_connect(url(code, host)) as h2:
                s = first(h2)
                assert s["hostId"] != s["you"]                      # the guest holds the host role now


def test_a_guest_reconnects_with_the_seat_without_a_new_knock(owned):
    world, host, guest, code, _ = owned
    with world.join(guest, code) as g:
        seat = first(g)["seat"]
    with world.c.websocket_connect(url(code, guest, seat=seat)) as g2:   # dropped and came back: no knock needed
        assert first(g2)["type"] == "state"
    assert refused(world, url(code, guest))[0] == 4403                    # but without the seat it needs admission


def test_same_user_and_seat_replace_the_old_socket(owned):
    world, host, guest, code, _ = owned
    with world.join(guest, code) as old:
        s = first(old)
        with world.c.websocket_connect(url(code, guest, seat=s["seat"])) as new:
            n = first(new)
            assert n["you"] == s["you"] and n["seat"] == s["seat"]
            with pytest.raises(Exception) as e:
                old.receive_json()
            assert getattr(e.value, "code", None) == 4000
            assert len([m for m in n["members"]]) == 2           # host + the guest, once


def test_naming_a_seat_without_its_secret_is_refused_even_for_the_same_user(owned):
    world, host, guest, code, _ = owned
    with world.join(guest, code, "&client=phone1") as old:
        s = first(old)
        for q in ({"client": "phone1"}, {"client": s["you"]}):             # legacy id or public id, no seat
            assert refused(world, url(code, guest, **q)) == (4403, "seat taken")
        old.send_json({"type": "ping", "t0": 1})
        assert old.receive_json()["type"] == "pong"                           # never replaced


def _snapshot(world, code):
    reg = world.app.state.registry
    return (dict(reg.conns[code]), dict(reg.member_user), [m.id for m in reg.rooms[code].members],
            reg.rooms[code].host_id, dict(reg.seats), dict(reg.client_mid))


def test_live_repro_bare_client_mid_is_refused_and_nothing_is_mutated(world):
    """The exact sequence seen on lite: host joins as a user, a thief names the host's member id (no seat)."""
    host, thief = world.user("Host"), world.user("Thief")
    code = world.c.post("/rooms").json()["code"]
    with world.c.websocket_connect(url(code, host, name="A")) as h:
        s = first(h)
        before = _snapshot(world, code)
        # a registered thief who even holds an admission grant, an anonymous one, and the same user without a seat
        world.app.state.knocks.grant(code, thief["userId"], world.clock())
        assert refused(world, url(code, thief, name="Thief", client=s["you"])) == (4403, "seat taken")
        assert refused(world, url(code, name="Thief", client=s["you"])) == (4403, "seat taken")
        assert refused(world, url(code, host, name="A", client=s["you"])) == (4403, "seat taken")
        assert _snapshot(world, code) == before                                # conns/member_user/room untouched
        assert world.app.state.registry.member_user[(code, s["you"])] == host["userId"]
        h.send_json({"type": "ping", "t0": 1})
        assert h.receive_json()["type"] == "pong"                              # the host socket was never closed
        assert world.app.state.registry.rooms[code].host_id == s["you"]


def test_a_stolen_seat_secret_does_not_work_for_another_uid_or_an_anonymous_caller(world):
    host, thief = world.user("Host"), world.user("Thief")
    code = world.c.post("/rooms").json()["code"]
    with world.c.websocket_connect(url(code, host)) as h:
        s = first(h)
        world.app.state.knocks.grant(code, thief["userId"], world.clock())
        before = _snapshot(world, code)
        assert refused(world, url(code, thief, client=s["you"], seat=s["seat"])) == (4403, "seat taken")
        assert refused(world, url(code, client=s["you"], seat=s["seat"])) == (4403, "seat taken")   # anonymous
        assert _snapshot(world, code) == before


def test_a_seat_secret_with_a_client_naming_someone_else_is_refused(world):
    host, guest = world.user("Host"), world.user("Guest")
    code = world.c.post("/rooms").json()["code"]
    with world.c.websocket_connect(url(code, host)) as h:
        hs = first(h)
        with world.join(guest, code) as g:
            gs = first(g)
            assert refused(world, url(code, guest, seat=gs["seat"], client=hs["you"])) == (4403, "seat taken")
            assert world.app.state.registry.rooms[code].host_id == hs["you"]


def test_same_uid_and_seat_still_replace_the_host_socket(world):
    host = world.user("Host")
    code = world.c.post("/rooms").json()["code"]
    with world.c.websocket_connect(url(code, host)) as h:
        s = first(h)
        with world.c.websocket_connect(url(code, host, seat=s["seat"], client=s["you"])) as h2:
            n = first(h2)
            assert n["you"] == s["you"] == n["hostId"] and n["seat"] == s["seat"]
            with pytest.raises(Exception) as e:
                h.receive_json()
            assert getattr(e.value, "code", None) == 4000
            assert world.app.state.registry.member_user[(code, s["you"])] == host["userId"]


def test_a_different_uid_cannot_take_the_seat(owned):
    world, host, guest, code, hws = owned
    mallory = world.user("Mallory")
    world.app.state.knocks.grant(code, mallory["userId"], world.clock())
    with world.join(guest, code) as g:
        s = first(g)
        # the room is gated, mallory is even admitted, but naming someone else's seat is refused
        for q in ({"client": s["you"]}, {"seat": s["seat"]}):
            world.app.state.knocks.grant(code, mallory["userId"], world.clock())
            assert refused(world, url(code, mallory, **q)) == (4403, "seat taken")
        world.app.state.knocks.grant(code, mallory["userId"], world.clock())
        assert refused(world, url(code, mallory, client=s["hostId"])) == (4403, "seat taken")   # nor the host's
        g.send_json({"type": "ping", "t0": 1})
        assert g.receive_json()["type"] in ("pong", "state")      # the victim's socket is untouched


def test_an_anonymous_room_stays_open_as_before(world):
    code = world.c.post("/rooms").json()["code"]
    with world.c.websocket_connect(f"/ws?room={code}&name=A") as a, world.c.websocket_connect(f"/ws?room={code}&name=B") as b:
        assert first(a)["type"] == "state" and first(b)["type"] == "state"
    other = world.user("U")
    with world.c.websocket_connect(url(code, other)) as u:       # a registered user may join an ownerless room too
        assert first(u)["type"] == "state"


def test_a_room_made_by_a_user_is_gated_even_when_it_is_empty(world):
    host = world.user("Host")
    with world.host_ws(host) as h:
        code = next(iter(world.app.state.registry.rooms))
        first(h)
    stranger = world.user("S")
    assert refused(world, url(code, stranger))[0] == 4403
    assert refused(world, url(code))[0] == 4403


def test_friends_list_still_shows_the_room_code_but_joining_needs_a_grant(world):
    host, viewer = world.user("Host"), world.user("Viewer")
    with world.host_ws(host) as h:
        first(h)
        code = next(iter(world.app.state.registry.rooms))
        row = world.friends(viewer)[host["userId"]]
        assert row["listening"] is None or row["listening"]["roomCode"] == code
        assert refused(world, url(code, viewer)) == (4403, "admission required")


# ---- H4: knockResult is delivered on the lobby socket -------------------------------------------------------------
def test_knock_result_arrives_on_the_lobby_socket_and_still_on_room_sockets(world):
    host, guest = world.user("Host"), world.user("Guest")
    with world.host_ws(host) as h:
        first(h)
        code = next(iter(world.app.state.registry.rooms))
        with world.lobby(guest) as lobby:
            assert world.knock(guest, code).json()["status"] == "pending"
            while h.receive_json()["type"] != "knock":
                pass
            h.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": True, "once": True})
            res = lobby.receive_json()
            assert res["type"] == "knockResult" and res["status"] == "admitted" and res["token"]
            with world.c.websocket_connect(url(code, guest, admit=res["token"])) as g:   # the token opens the door
                assert first(g)["type"] == "state"


def test_a_result_that_arrives_before_the_lobby_socket_opens_is_held_for_it(world):
    host, guest = world.user("Host"), world.user("Guest")
    with world.host_ws(host) as h:
        first(h)
        code = next(iter(world.app.state.registry.rooms))
        world.knock(guest, code)
        while h.receive_json()["type"] != "knock":
            pass
        h.send_json({"type": "knockAnswer", "to": guest["userId"], "allow": False})
        h.send_json({"type": "ping", "t0": 1})
        while h.receive_json()["type"] != "pong":
            pass
        with world.lobby(guest) as lobby:                               # opened late
            assert lobby.receive_json() == {"type": "knockResult", "status": "denied"}


def test_a_stale_held_result_is_dropped(world):
    host, guest = world.user("Host"), world.user("Guest")
    world.app.state.knocks.stash(guest["userId"], {"type": "knockResult", "status": "denied"}, world.clock())
    world.clock.t += RESULT_TTL_MS + 1
    assert world.app.state.knocks.drain(guest["userId"], world.clock()) == []
