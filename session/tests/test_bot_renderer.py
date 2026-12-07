"""Bot renderer role: /ws?room=CODE&renderer=bot&key=... and the host-only bot.* commands."""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from session import protocol as p
from session.main import create_app
from session.room import Room
from tests.test_ws import Clock, drain_until, fresh_state

KEY = "s3cret-bot-key"


@pytest.fixture
def env():
    clock = Clock()
    app = create_app(clock, bot_key=KEY)
    with TestClient(app) as c:
        yield c, clock, app


def new_room(c):
    return c.post("/rooms").json()["code"]


def bot_ws(c, code, key=KEY):
    return c.websocket_connect(f"/ws?room={code}&name=Naz+Music&renderer=bot&key={key}")


def closes_with(c, url):
    with pytest.raises(WebSocketDisconnect) as e:
        with c.websocket_connect(url) as ws:
            ws.receive_json()
    return e.value.code


def bot(**kw):
    """The full `state.bot` object: defaults for everything the bot has not reported."""
    return {"connected": False, "following": False, "volume": 80, "muted": False, "channelId": None,
            "channelName": None, "channels": [], "room": None, "reason": None, **kw}


def _until_pong(ws):
    out = []
    while (m := ws.receive_json())["type"] != "pong":
        out.append(m)
    return out


def report(ws, **kw):
    ws.send_json({"type": "bot.state", **{"connected": True, "following": False, "volume": 80, "muted": False, **kw}})


def next_state(ws):
    return drain_until(ws, "state")


# ---- the room model, no sockets -------------------------------------------------------------------------------------
def room():
    r = Room(code="X")
    r.apply({"type": "join", "name": "H"}, 0, "host")
    r.apply({"type": "join", "name": "G"}, 0, "guest")
    return r


def test_snapshot_bot_is_null_until_a_bot_ever_attached():
    r = room()
    assert r.snapshot(0)["bot"] is None


def test_host_commands_are_forwarded_to_the_bot_and_not_applied_until_it_answers():
    r = room()
    r.bot_attach(True, 1)
    for msg in ({"type": "bot.start"}, {"type": "bot.stop"}, {"type": "bot.volume", "percent": 30},
                {"type": "bot.mute", "muted": True}):
        assert r.apply(msg, 2, "host") == [("bot", msg)]
    assert r.snapshot(3)["bot"] == bot(connected=False, following=False, volume=80, muted=False)


def test_non_host_gets_not_host_even_with_a_bot_and_no_bot_gets_no_bot():
    r = room()
    assert r.apply({"type": "bot.start"}, 0, "host")[0][1]["code"] == "no_bot"
    r.bot_attach(True, 0)
    assert r.apply({"type": "bot.start"}, 0, "guest") == [("sender", {"type": "error", "code": "not_host",
                                                                      "message": "only the host can control playback and the queue"})]
    r.bot_attach(False, 1)
    assert r.apply({"type": "bot.mute", "muted": True}, 2, "host")[0][1]["code"] == "no_bot"   # detached again


def test_bad_bot_payloads_are_bad_message_and_bot_state_is_not_a_client_message():
    r = room()
    r.bot_attach(True, 0)
    for bad in ({"type": "bot.volume", "percent": 101}, {"type": "bot.volume", "percent": -1},
                {"type": "bot.volume"}, {"type": "bot.mute"},
                {"type": "bot.state", "connected": True, "following": True, "volume": 5, "muted": False}):
        assert r.apply(bad, 0, "host")[0][1]["code"] == "bad_message", bad


def test_detach_keeps_volume_and_mute_but_clears_following():
    r = room()
    r.bot_attach(True, 0)
    r.bot_report(p.BotState(type="bot.state", connected=True, following=True, volume=35, muted=True), 1)
    assert r.bot["connected"] is True
    r.bot_attach(False, 2)
    assert r.bot == bot(connected=False, following=False, volume=35, muted=True)
    assert r.bot["room"] is None


# ---- over websockets ----------------------------------------------------------------------------------------------------
def test_renderer_key_policy_closes_4403_and_disabled_mode_too(env):
    c, _, app = env
    code = new_room(c)
    assert closes_with(c, f"/ws?room={code}&renderer=bot&key=wrong") == 4403
    assert closes_with(c, f"/ws?room={code}&renderer=bot") == 4403
    assert closes_with(c, f"/ws?room={code}&renderer=bot&key=") == 4403
    assert closes_with(c, f"/ws?room={code}&renderer=tv&key={KEY}") == 4400
    assert closes_with(c, f"/ws?room=BCDFGH&renderer=bot&key={KEY}") == 4404
    with TestClient(create_app(Clock())) as off:                       # LISTEN_BOT_KEY unset: renderer mode disabled
        c2code = off.post("/rooms").json()["code"]
        assert closes_with(off, f"/ws?room={c2code}&renderer=bot&key={KEY}") == 4403
        assert closes_with(off, f"/ws?room={c2code}&renderer=bot&key=") == 4403


def test_bot_state_reaches_every_member_inside_state_and_non_hosts_see_it(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as h, \
         c.websocket_connect(f"/ws?room={code}&name=Guest&client=g") as g:
        assert fresh_state(h)["bot"] is None
        assert fresh_state(g)["bot"] is None
        with bot_ws(c, code) as b:
            for ws in (h, g):
                # attached but not in voice yet: `connected` is the bot's own "in a voice channel" report
                assert next_state(ws)["bot"] == bot(connected=False, following=False, volume=80, muted=False)
            report(b, following=True, volume=55, muted=True)
            for ws in (h, g):
                s = next_state(ws)
                assert s["bot"] == bot(connected=True, following=True, volume=55, muted=True, room=code)
                assert s["you"] in {m["id"] for m in s["members"]}
            late = fresh_state(g)                                       # a fresh hello sees it too
            assert late["bot"]["volume"] == 55
        for ws in (h, g):                                                # socket closed: disconnected, settings kept
            assert next_state(ws)["bot"] == bot(connected=False, following=False, volume=55, muted=True)


def test_host_drives_the_bot_and_guest_cannot(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as h, \
         c.websocket_connect(f"/ws?room={code}&name=Guest&client=g") as g:
        fresh_state(h), fresh_state(g)
        h.send_json({"type": "bot.start"})
        assert drain_until(h, "error")["code"] == "no_bot"
        with bot_ws(c, code) as b:
            fresh_state(h)
            h.send_json({"type": "bot.volume", "percent": 40})
            assert drain_until(b, "bot.volume") == {"type": "bot.volume", "percent": 40}
            h.send_json({"type": "bot.mute", "muted": True})
            assert drain_until(b, "bot.mute") == {"type": "bot.mute", "muted": True}
            h.send_json({"type": "bot.start"})
            assert drain_until(b, "bot.start") == {"type": "bot.start"}
            h.send_json({"type": "bot.stop"})
            assert drain_until(b, "bot.stop") == {"type": "bot.stop"}
            g.send_json({"type": "bot.start"})
            assert drain_until(g, "error")["code"] == "not_host"
            g.send_json({"type": "ping", "t0": 1})                      # nothing was forwarded for the guest
            drain_until(g, "pong")
            b.send_json({"type": "ping", "t0": 2})
            seen = []
            while (m := b.receive_json())["type"] != "pong":
                seen.append(m["type"])
            assert "bot.start" not in seen


def test_a_second_renderer_replaces_the_first_and_the_old_one_does_not_evict_it(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as h:
        fresh_state(h)
        with bot_ws(c, code) as old:
            next_state(h)
            with bot_ws(c, code) as new:
                with pytest.raises(WebSocketDisconnect) as e:
                    while True:
                        old.receive_json()
                assert e.value.code == 4000
                report(new, following=True)
                s = h.receive_json()
                while s["type"] != "state" or not s["bot"]["following"]:
                    s = h.receive_json()
                assert s["bot"]["connected"] is True
                h.send_json({"type": "ping", "t0": 3})                   # the old socket's close must not detach the new
                assert all(m.get("bot", {"connected": True})["connected"] for m in _until_pong(h))
                h.send_json({"type": "bot.stop"})
                assert drain_until(new, "bot.stop")["type"] == "bot.stop"


def test_renderer_gets_room_events_answers_ping_and_hello_and_is_not_a_member(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as h:
        fresh_state(h)
        with bot_ws(c, code) as b:
            b.send_json({"type": "hello"})
            s = drain_until(b, "state")
            assert [m["id"] for m in s["members"]] == [s["hostId"]] and s["bot"]["connected"] is False
            b.send_json({"type": "ping", "t0": 5})
            assert drain_until(b, "pong")["t0"] == 5
            h.send_json({"type": "queue.add", "tracks": [{"key": "mono:1", "durationMs": 9000}]})
            h.send_json({"type": "play", "index": 0})
            assert drain_until(b, "track")["track"]["key"] == "mono:1"
            b.send_json({"type": "play", "index": 0})                   # a renderer can't drive the room
            assert drain_until(b, "error")["code"] == "unsupported"
            b.send_json({"type": "bot.state", "connected": True, "following": True, "volume": 500, "muted": False})
            assert drain_until(b, "error")["code"] == "bad_message"


def test_clients_that_never_use_bot_see_only_the_extra_field(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as h:
        s = fresh_state(h)
        assert set(s) == {"type", "queue", "index", "playing", "positionMs", "at", "serverTime", "hostId", "members",
                          "you", "name", "hostName", "bot"} and s["bot"] is None


# ---- voice channels chosen in the app --------------------------------------------------------------------------------
CH1 = {"id": "111111111111111111", "name": "General", "members": 3, "joinable": True}
CH2 = {"id": "222222222222222222", "name": "AFK", "members": 0, "joinable": False}


def channels_msg(*chs):
    return {"type": "bot.channels", "channels": list(chs)}


def test_room_stores_channels_replaces_them_on_re_report_and_clears_them_on_detach():
    r = room()
    assert r.snapshot(0)["bot"] is None
    ev = r.bot_attach(True, 1)
    assert ev[1] == ("bot", {"type": "bot.channels.request"})              # the server asks on attach
    assert r.snapshot(1)["bot"]["channels"] == []                           # empty list until reported
    r.bot_channels(p.renderer_message.validate_python(channels_msg(CH1, CH2)), 2)
    assert r.snapshot(2)["bot"]["channels"] == [CH1, CH2]
    r.bot_channels(p.renderer_message.validate_python(channels_msg(CH2)), 3)  # replaced, not merged
    assert r.snapshot(3)["bot"]["channels"] == [CH2]
    r.bot_report(p.renderer_message.validate_python(
        {"type": "bot.state", "connected": True, "following": True, "volume": 70, "muted": False,
         "channelId": CH1["id"], "channelName": "General"}), 4)
    assert r.bot["channels"] == [CH2] and r.bot["channelId"] == CH1["id"] and r.bot["channelName"] == "General"
    r.bot_attach(False, 5)
    assert r.bot["channels"] == [] and r.bot["channelId"] is None and r.bot["connected"] is False


def test_bot_start_forwards_channel_id_verbatim_and_refresh_becomes_a_channel_request():
    r = room()
    r.bot_attach(True, 0)
    assert r.apply({"type": "bot.start", "channelId": CH1["id"]}, 1, "host") == \
        [("bot", {"type": "bot.start", "channelId": CH1["id"]})]
    assert r.apply({"type": "bot.start"}, 1, "host") == [("bot", {"type": "bot.start"})]   # no channelId: untouched
    assert r.apply({"type": "bot.refresh"}, 1, "host") == [("bot", {"type": "bot.channels.request"})]


def test_guests_cannot_start_refresh_or_switch_channels_and_no_bot_is_reported():
    r = room()
    for msg in ({"type": "bot.start", "channelId": CH1["id"]}, {"type": "bot.refresh"}):
        assert r.apply(msg, 0, "host")[0][1]["code"] == "no_bot"
    r.bot_attach(True, 0)
    for msg in ({"type": "bot.start", "channelId": CH1["id"]}, {"type": "bot.refresh"}, {"type": "bot.start"}):
        assert r.apply(msg, 1, "guest")[0][1]["code"] == "not_host"
    assert r.apply({"type": "bot.start", "channelId": 5}, 1, "host")[0][1]["code"] == "bad_message"


def test_channels_over_websockets_request_on_attach_refresh_and_error_relay_to_host(env):
    c, _, _ = env
    code = new_room(c)
    with c.websocket_connect(f"/ws?room={code}&name=Host&client=h") as h, \
         c.websocket_connect(f"/ws?room={code}&name=Guest&client=g") as g:
        fresh_state(h), fresh_state(g)
        with bot_ws(c, code) as b:
            assert drain_until(b, "bot.channels.request") == {"type": "bot.channels.request"}
            b.send_json(channels_msg(CH1, CH2))
            for ws in (h, g):                                   # every member sees the list, guests read-only
                while (s := next_state(ws))["bot"]["channels"] != [CH1, CH2]:
                    pass
            g.send_json({"type": "bot.refresh"})
            assert drain_until(g, "error")["code"] == "not_host"
            g.send_json({"type": "bot.start", "channelId": CH1["id"]})
            assert drain_until(g, "error")["code"] == "not_host"
            h.send_json({"type": "bot.refresh"})
            assert drain_until(b, "bot.channels.request") == {"type": "bot.channels.request"}
            h.send_json({"type": "bot.start", "channelId": CH1["id"]})
            assert drain_until(b, "bot.start") == {"type": "bot.start", "channelId": CH1["id"]}
            b.send_json({"type": "error", "code": "bad_channel", "message": "no such voice channel"})
            e = drain_until(h, "error")
            assert (e["code"], e["message"]) == ("bad_channel", "no such voice channel")
            g.send_json({"type": "ping", "t0": 1})               # the guest never sees the bot's refusal
            assert all(m["type"] != "error" for m in _until_pong(g))
            b.send_json({"type": "bot.channels", "channels": [{"id": "1", "name": "x", "members": -1, "joinable": True}]})
            assert drain_until(b, "error")["code"] == "bad_message"
