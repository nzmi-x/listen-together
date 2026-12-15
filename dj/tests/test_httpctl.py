"""Loopback bot-control HTTP API: auth, request validation and the controller calls each route makes (offline)."""
import logging
import socket

import pytest
from aiohttp import ClientSession
from aiohttp.test_utils import TestClient, TestServer

from dj.bot import normalize_code
from dj.config import ConfigError, load
from dj.httpctl import ControlServer, make_app
from tests.test_config import ENV

TOKEN = "CONTROLSECRET-0123456789"
AUTH = {"X-Bot-Token": TOKEN}
ROUTES = [("POST", "/start", {"code": "abc234"}), ("POST", "/stop", {}), ("POST", "/volume", {"percent": 50}),
          ("POST", "/mute", {"muted": True}), ("GET", "/state", None)]


class FakeController:
    def __init__(self, follower=None, start_result=True, fail=False):
        self.calls: list[tuple] = []
        self.follower, self.start_result, self.fail = follower, start_result, fail
        self.reports = 0

    async def start(self, room=None, channel=None):
        self.calls.append(("start", room, channel))
        if self.fail:
            raise RuntimeError("SECRET-INTERNAL-DETAIL")
        return self.start_result

    async def silence(self):
        self.calls.append(("silence",))
        return True

    async def stop(self):
        self.calls.append(("stop",))
        return True

    async def leave(self):
        self.calls.append(("leave",))
        return True

    def set_volume(self, percent):
        self.calls.append(("volume", percent))

    def set_muted(self, muted):
        self.calls.append(("mute", muted))

    def state(self):
        return {"type": "bot.state", "connected": True, "following": False, "volume": 80, "muted": False,
                "channelId": "111", "channelName": "General", "room": None}

    async def report(self):
        self.reports += 1


@pytest.fixture
async def api():
    clients = []

    async def make(ctl=None):
        ctl = ctl or FakeController()
        client = TestClient(TestServer(make_app(ctl, TOKEN, normalize_code), host="127.0.0.1"))
        await client.start_server()
        clients.append(client)
        return client, ctl
    yield make
    for c in clients:
        await c.close()


# ---- auth ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("headers", [{}, {"X-Bot-Token": ""}, {"X-Bot-Token": "wrong"}, {"X-Bot-Token": TOKEN + "x"},
                                     {"X-Bot-Token": TOKEN.lower()}, {"Authorization": f"Bearer {TOKEN}"}])
@pytest.mark.parametrize("method, path, body", ROUTES)
async def test_every_route_needs_the_token(api, method, path, body, headers):
    client, ctl = await api()
    r = await client.request(method, path, json=body, headers=headers)
    assert r.status == 401 and await r.json() == {"error": "unauthorized"}
    assert ctl.calls == [] and ctl.reports == 0


async def test_token_in_query_string_is_not_accepted(api):
    client, ctl = await api()
    r = await client.post(f"/start?token={TOKEN}", json={"code": "ABC234"})
    assert r.status == 401 and ctl.calls == []


async def test_non_ascii_token_header_is_a_plain_401(api):
    client, ctl = await api()
    r = await client.get("/state", headers={"X-Bot-Token": "tökén"})
    assert r.status == 401 and ctl.calls == []


def test_empty_token_is_refused():
    with pytest.raises(ValueError):
        make_app(FakeController(), "", normalize_code)


# ---- /start ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("raw, code", [("abc234", "ABC234"), ("  AbC234 ", "ABC234"), ("XYZW", "XYZW")])
async def test_start_normalizes_the_code_and_uses_the_configured_channel(api, raw, code):
    client, ctl = await api()
    r = await client.post("/start", json={"code": raw}, headers=AUTH)
    assert r.status == 200 and await r.json() == {"ok": True, "following": True}
    assert ctl.calls == [("start", code, None)] and ctl.reports == 1


async def test_start_reports_following_false_from_the_controller(api):
    client, _ = await api(FakeController(start_result=False))
    r = await client.post("/start", json={"code": "ABC234"}, headers=AUTH)
    assert r.status == 200 and await r.json() == {"ok": True, "following": False}


@pytest.mark.parametrize("body", [{}, {"code": ""}, {"code": "ab"}, {"code": "ABC-234"}, {"code": "A" * 13},
                                  {"code": 1234}, {"code": None}, {"code": ["ABC234"]}])
async def test_start_rejects_bad_codes(api, body):
    client, ctl = await api()
    r = await client.post("/start", json=body, headers=AUTH)
    assert r.status == 422 and "error" in await r.json() and ctl.calls == []


@pytest.mark.parametrize("raw", [b"not json", b"[1,2]", b'"ABC234"', b"\xff\xfe", b"{" * 5000])
async def test_malformed_bodies_are_422(api, raw):
    client, ctl = await api()
    for path in ("/start", "/stop", "/volume", "/mute"):
        r = await client.post(path, data=raw, headers={**AUTH, "Content-Type": "application/json"})
        assert r.status in (413, 422), path
        if r.status == 422:
            assert set(await r.json()) == {"error"}
    assert ctl.calls == []


async def test_controller_failure_is_500_without_exception_text(api, caplog):
    client, _ = await api(FakeController(fail=True))
    caplog.set_level(logging.ERROR)
    r = await client.post("/start", json={"code": "ABC234"}, headers=AUTH)
    assert r.status == 500
    text = await r.text()
    assert "SECRET-INTERNAL-DETAIL" not in text and await r.json() == {"error": "internal error"}


# ---- /stop -----------------------------------------------------------------------------------------------------------
async def test_stop_silences_an_attached_follower_and_never_detaches(api):
    client, ctl = await api(FakeController(follower=object()))
    r = await client.post("/stop", json={}, headers=AUTH)
    assert r.status == 200 and await r.json() == {"ok": True}
    assert ctl.calls == [("silence",)]  # never stop()/leave(): stays a party member and in voice


async def test_stop_without_a_follower_is_a_no_op(api):
    client, ctl = await api(FakeController(follower=None))
    for kw in ({"json": {}}, {}):  # an empty body is fine too
        r = await client.post("/stop", headers=AUTH, **kw)
        assert r.status == 200 and await r.json() == {"ok": True}
    assert ctl.calls == []


async def test_stop_against_the_real_controller_keeps_session_and_voice(api):
    from tests.test_control import START, Env
    e = Env()
    await e.ctl.handle(START)
    f = e.ctl.follower
    client, _ = await api(e.ctl)
    r = await client.post("/stop", json={}, headers=AUTH)
    assert r.status == 200
    assert e.detached == 0 and e.ctl.follower is f and f.active is False and not e.ctl.following
    assert e.voice.connected and e.voice.leaves == 0


# ---- /volume, /mute --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("pct", [0, 1, 50, 100])
async def test_volume_accepts_0_to_100(api, pct):
    client, ctl = await api()
    r = await client.post("/volume", json={"percent": pct}, headers=AUTH)
    assert r.status == 200 and await r.json() == {"ok": True, "volume": pct}
    assert ctl.calls == [("volume", pct)]


@pytest.mark.parametrize("body", [{}, {"percent": -1}, {"percent": 101}, {"percent": 50.0}, {"percent": "50"},
                                  {"percent": True}, {"percent": False}, {"percent": None}, {"percent": [50]}])
async def test_volume_rejects_non_int_or_out_of_range(api, body):
    client, ctl = await api()
    r = await client.post("/volume", json=body, headers=AUTH)
    assert r.status == 422 and "error" in await r.json() and ctl.calls == []


@pytest.mark.parametrize("muted", [True, False])
async def test_mute_accepts_booleans(api, muted):
    client, ctl = await api()
    r = await client.post("/mute", json={"muted": muted}, headers=AUTH)
    assert r.status == 200 and await r.json() == {"ok": True, "muted": muted}
    assert ctl.calls == [("mute", muted)]


@pytest.mark.parametrize("body", [{}, {"muted": 1}, {"muted": 0}, {"muted": "true"}, {"muted": None}, {"muted": [True]}])
async def test_mute_rejects_non_booleans(api, body):
    client, ctl = await api()
    r = await client.post("/mute", json=body, headers=AUTH)
    assert r.status == 422 and "error" in await r.json() and ctl.calls == []


# ---- /state ----------------------------------------------------------------------------------------------------------
async def test_state_returns_the_controller_state(api):
    client, ctl = await api()
    r = await client.get("/state", headers=AUTH)
    assert r.status == 200 and await r.json() == ctl.state()


async def test_state_is_get_only(api):
    client, _ = await api()
    r = await client.post("/state", json={}, headers=AUTH)
    assert r.status == 405


# ---- ControlServer: loopback bind, idempotent start, teardown ---------------------------------------------------------
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_control_server_binds_loopback_once_and_tears_down():
    port = _free_port()
    srv = ControlServer(make_app(FakeController(), TOKEN, normalize_code), port)
    assert srv.host == "127.0.0.1"
    await srv.start()
    await srv.start()  # second call is a no-op, not a second bind
    try:
        async with ClientSession() as s, s.get(f"http://127.0.0.1:{port}/state", headers=AUTH) as r:
            assert r.status == 200
    finally:
        await srv.stop()
    assert not srv.running
    with socket.socket() as s:  # the port is free again
        s.bind(("127.0.0.1", port))


# ---- config ----------------------------------------------------------------------------------------------------------
def test_http_control_is_off_by_default():
    c = load(ENV)
    assert c.http_port is None and c.control_token is None


def test_http_port_and_token_parse_and_token_is_redacted():
    c = load({**ENV, "BOT_HTTP_PORT": " 8790 ", "BOT_CONTROL_TOKEN": TOKEN})
    assert c.http_port == 8790 and c.control_token == TOKEN
    for text in (repr(c), str(c), f"{c}"):
        assert TOKEN not in text
    assert "http_port=8790" in repr(c)


def test_port_without_token_is_an_error():
    with pytest.raises(ConfigError) as e:
        load({**ENV, "BOT_HTTP_PORT": "8790"})
    assert "BOT_CONTROL_TOKEN" in str(e.value)
    with pytest.raises(ConfigError):
        load({**ENV, "BOT_HTTP_PORT": "8790", "BOT_CONTROL_TOKEN": "   "})


@pytest.mark.parametrize("bad", ["0", "65536", "99999", "-1", "abc", "80.5", "123456", "0x50", "８０"])
def test_bad_ports_are_rejected_without_echoing_the_value(bad):
    with pytest.raises(ConfigError) as e:
        load({**ENV, "BOT_HTTP_PORT": bad, "BOT_CONTROL_TOKEN": TOKEN})
    assert TOKEN not in str(e.value)


@pytest.mark.parametrize("port", ["1", "65535", "08790"])
def test_port_bounds(port):
    assert load({**ENV, "BOT_HTTP_PORT": port, "BOT_CONTROL_TOKEN": TOKEN}).http_port == int(port)
