"""The bot's room-less lobby socket: /ws?renderer=bot&key=… takes bot.* commands for any room."""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from session.main import create_app
from session.room import Room, bot_view
from tests.test_bot_renderer import KEY, bot, closes_with, next_state
from tests.test_ws import Clock, drain_until, fresh_state


_LAST: dict[int, dict | None] = {}


@pytest.fixture
def env():
    _LAST.clear()
    app = create_app(Clock(), bot_key=KEY)
    with TestClient(app) as c:
        yield c, app


def lobby(c, key=KEY):
    return c.websocket_connect(f"/ws?renderer=bot&key={key}")


def member(c, code, name, cid):
    return c.websocket_connect(f"/ws?room={code}&name={name}&client={cid}")


def new_room(c):
    return c.post("/rooms").json()["code"]


def state(ws, **kw):
    ws.send_json({"type": "bot.state", "connected": True, "following": True, "volume": 80, "muted": False, **kw})


def until_pong(ws):
    out = []
    ws.send_json({"type": "ping", "t0": 1})
    while (m := ws.receive_json())["type"] != "pong":
        out.append(m)
    return out


def bot_of(ws):
    """The latest `state.bot` this member holds: drains what is queued (up to a ping answer) and remembers it."""
    ws.send_json({"type": "ping", "t0": 9})
    while (m := ws.receive_json())["type"] != "pong":
        if m["type"] == "state":
            _LAST[id(ws)] = m["bot"]
    return _LAST.get(id(ws))


def test_lobby_key_policy(env):
    c, _ = env
    assert closes_with(c, "/ws?renderer=bot&key=wrong") == 4403
    assert closes_with(c, "/ws?renderer=bot") == 4403
    assert closes_with(c, f"/ws?room=new&renderer=bot&key={KEY}") == 4404       # no creating rooms through the bot
    with TestClient(create_app(Clock())) as off:
        assert closes_with(off, f"/ws?renderer=bot&key={KEY}") == 4403            # renderer mode disabled


def test_lobby_receives_start_with_room_and_channel_stop_with_room_and_the_rest_unchanged(env):
    c, _ = env
    code = new_room(c)
    with member(c, code, "Host", "h") as h, lobby(c) as b:
        fresh_state(h)
        assert drain_until(b, "bot.channels.request")
        h.send_json({"type": "bot.start", "channelId": "111"})
        assert drain_until(b, "bot.start") == {"type": "bot.start", "room": code, "channelId": "111"}
        h.send_json({"type": "bot.start"})
        assert drain_until(b, "bot.start") == {"type": "bot.start", "room": code}
        h.send_json({"type": "bot.stop"})
        assert drain_until(b, "bot.stop") == {"type": "bot.stop", "room": code}
        h.send_json({"type": "bot.refresh"})
        assert drain_until(b, "bot.channels.request") == {"type": "bot.channels.request"}
        h.send_json({"type": "bot.volume", "percent": 30})
        assert drain_until(b, "bot.volume") == {"type": "bot.volume", "percent": 30}
        h.send_json({"type": "bot.mute", "muted": True})
        assert drain_until(b, "bot.mute") == {"type": "bot.mute", "muted": True}


def test_a_fresh_room_can_command_the_bot_without_the_bot_being_in_it(env):
    c, _ = env
    with lobby(c) as b:
        drain_until(b, "bot.channels.request")
        code = new_room(c)                                   # created after the bot attached
        with member(c, code, "Host", "h") as h:
            s = fresh_state(h)
            assert s["bot"] == bot()                         # a bot exists, idle: not null, not in any room
            h.send_json({"type": "bot.start"})
            assert drain_until(b, "bot.start")["room"] == code
    # no lobby and no per-room renderer: no_bot, as before
    code2 = new_room(c)
    with member(c, code2, "Host", "h2") as h2:
        fresh_state(h2)
        h2.send_json({"type": "bot.start"})
        assert drain_until(h2, "error")["code"] == "no_bot"


def test_host_only_is_enforced_against_the_commanding_room_not_the_bots_room(env):
    c, _ = env
    a, b_ = new_room(c), new_room(c)
    with member(c, a, "HostA", "ha") as ha, member(c, a, "GuestA", "ga") as ga, \
         member(c, b_, "HostB", "hb") as hb, lobby(c) as bot_ws:
        for ws in (ha, ga, hb):
            fresh_state(ws)
        drain_until(bot_ws, "bot.channels.request")
        ga.send_json({"type": "bot.start", "channelId": "1"})            # a guest of A: not the host of anything
        assert drain_until(ga, "error")["code"] == "not_host"
        ga.send_json({"type": "bot.refresh"})
        assert drain_until(ga, "error")["code"] == "not_host"
        hb.send_json({"type": "bot.start"})                              # B's host may command for room B...
        assert drain_until(bot_ws, "bot.start")["room"] == b_
        ha.send_json({"type": "bot.start"})                              # ...and A's host for room A
        assert drain_until(bot_ws, "bot.start")["room"] == a
        until_pong(bot_ws)                                               # the guest's commands never arrived


def test_state_is_attributed_to_the_named_room_and_other_rooms_see_elsewhere(env):
    c, _ = env
    a, b_ = new_room(c), new_room(c)
    with member(c, a, "HostA", "ha") as ha, member(c, b_, "HostB", "hb") as hb, lobby(c) as bot_ws:
        fresh_state(ha), fresh_state(hb)
        drain_until(bot_ws, "bot.channels.request")
        state(bot_ws, room=a, channelId="111", channelName="General", volume=55)
        assert bot_of(ha) == bot(connected=True, following=True, volume=55, channelId="111", channelName="General",
                                 room=a)
        assert bot_of(hb) == bot(connected=False, following=False, volume=55, room=a, reason="elsewhere")
        # B's host cannot stop or re-volume a bot that is playing for room A, but may take it over with start
        hb.send_json({"type": "bot.stop"})
        e = drain_until(hb, "error")
        assert e["code"] == "bot_elsewhere" and a not in e["message"] and e["reason"] == "elsewhere"
        hb.send_json({"type": "bot.volume", "percent": 10})
        assert drain_until(hb, "error")["code"] == "bot_elsewhere"
        hb.send_json({"type": "bot.start"})
        assert drain_until(bot_ws, "bot.start")["room"] == b_
        state(bot_ws, room=b_, channelId="222", channelName="Music", volume=55)         # the bot switched
        assert bot_of(hb)["room"] == b_ and bot_of(hb)["following"] is True and bot_of(hb)["reason"] is None
        assert bot_of(ha) == bot(volume=55, room=b_, reason="elsewhere")
        state(bot_ws, room=None, connected=False, following=False, volume=55)           # stopped
        assert bot_of(hb) == bot(volume=55) and bot_of(ha) == bot(volume=55)


def test_channels_are_shared_by_every_room_and_errors_go_to_the_host_of_the_named_room(env):
    c, _ = env
    a, b_ = new_room(c), new_room(c)
    ch = {"id": "111", "name": "General", "members": 2, "joinable": True}
    with member(c, a, "HostA", "ha") as ha, member(c, b_, "HostB", "hb") as hb, lobby(c) as bot_ws:
        fresh_state(ha), fresh_state(hb)
        state(bot_ws, room=a)
        bot_ws.send_json({"type": "bot.channels", "channels": [ch]})
        assert bot_of(ha)["channels"] == [ch] and bot_of(hb)["channels"] == [ch]
        bot_ws.send_json({"type": "error", "code": "bad_channel", "message": "nope", "room": b_})
        assert drain_until(hb, "error")["code"] == "bad_channel"
        until_pong(ha)                                                   # A's host never sees B's refusal


def test_second_lobby_replaces_the_first_and_a_reconnect_restores_state(env):
    c, _ = env
    code = new_room(c)
    with member(c, code, "Host", "h") as h:
        fresh_state(h)
        with lobby(c) as old:
            drain_until(old, "bot.channels.request")
            with lobby(c) as new:
                with pytest.raises(WebSocketDisconnect) as e:
                    while True:
                        old.receive_json()
                assert e.value.code == 4000
                drain_until(new, "bot.channels.request")
                state(new, room=code, volume=40)
                assert bot_of(h)["following"] is True and bot_of(h)["volume"] == 40   # old's close did not detach it
                h.send_json({"type": "bot.stop"})
                assert drain_until(new, "bot.stop")["room"] == code
        assert bot_of(h) == bot(volume=40)                                             # lobby gone: detached, settings kept
        with lobby(c) as again:                                                        # the bot reconnects
            drain_until(again, "bot.channels.request")
            state(again, room=code, volume=40)
            assert bot_of(h)["room"] == code and bot_of(h)["following"] is True


def test_in_room_renderer_mode_still_works_without_a_lobby(env):
    c, _ = env
    code = new_room(c)
    with member(c, code, "Host", "h") as h:
        fresh_state(h)
        with c.websocket_connect(f"/ws?room={code}&renderer=bot&key={KEY}") as b:
            drain_until(b, "bot.channels.request")
            h.send_json({"type": "bot.start", "channelId": "5"})
            assert drain_until(b, "bot.start") == {"type": "bot.start", "channelId": "5"}      # no room added


def test_in_room_socket_next_to_a_lobby_listens_but_cannot_change_state(env):
    c, _ = env
    code = new_room(c)
    with member(c, code, "Host", "h") as h, lobby(c) as lb:
        fresh_state(h)
        state(lb, room=code, volume=60)
        with c.websocket_connect(f"/ws?room={code}&renderer=bot&key={KEY}") as rr:
            rr.send_json({"type": "hello"})
            assert drain_until(rr, "state")["bot"]["room"] == code
            rr.send_json({"type": "bot.state", "connected": False, "following": False, "volume": 1, "muted": True})
            until_pong(rr)
            assert bot_of(h)["volume"] == 60 and bot_of(h)["following"] is True          # the lobby's state stands
            h.send_json({"type": "queue.add", "tracks": [{"key": "mono:1", "durationMs": 9000}]})
            h.send_json({"type": "play", "index": 0})
            assert drain_until(rr, "track")["track"]["key"] == "mono:1"                  # it still gets the timeline
            h.send_json({"type": "bot.stop"})
            assert drain_until(lb, "bot.stop")["room"] == code                           # commands go to the lobby
            until_pong(rr)


def test_bot_view_is_pure():
    assert bot_view("A", None) is None
    g = {"attached": True, "connected": True, "following": True, "volume": 7, "muted": True, "channelId": "1",
         "channelName": "x", "channels": [], "room": "A"}
    assert bot_view("A", g)["following"] is True and bot_view("B", g)["reason"] == "elsewhere"
    assert bot_view("B", {**g, "attached": False})["room"] is None
