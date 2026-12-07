import pytest
from fastapi.testclient import TestClient

from session.main import create_app


class Clock:
    t = 1_000_000

    def __call__(self):
        return self.t


class World:
    """App + fake clock + helpers for making users, friendships and rooms."""

    def __init__(self, c: TestClient, clock: Clock, app, users_path):
        self.c, self.clock, self.app, self.users_path = c, clock, app, users_path

    def user(self, name):
        j = self.c.post("/identity", json={"name": name}).json()
        j["h"] = {"X-Device-Token": j["deviceToken"]}
        return j

    def befriend(self, a, b):
        code = self.c.post("/friends/invite", headers=a["h"]).json()["code"]
        r = self.c.post("/friends/accept", json={"code": code}, headers=b["h"])
        assert r.status_code == 200, r.text
        return r.json()

    def policy(self, owner, other, policy):
        r = self.c.post(f"/friends/{other['userId']}/policy", json={"policy": policy}, headers=owner["h"])
        assert r.status_code == 200, r.text

    def friends(self, me):
        return {f["userId"]: f for f in self.c.get("/friends", headers=me["h"]).json()["friends"]}

    def host_ws(self, user, extra=""):
        """Open a room as `user` (becomes host). Returns (ctx manager, code) via helper below."""
        return self.c.websocket_connect(f"/ws?room=new&user={user['userId']}&token={user['deviceToken']}{extra}")

    def code_of(self, ws):
        ws.send_json({"type": "hello"})
        ws.send_json({"type": "ping", "t0": 0})
        while (m := ws.receive_json())["type"] != "pong":
            pass
        return next(iter(self.app.state.registry.rooms))

    def join(self, user, code, extra=""):
        """Join an existing room as `user`, admitted (as if the host had let them in)."""
        self.app.state.knocks.grant(code, user["userId"], self.clock())
        return self.c.websocket_connect(f"/ws?room={code}&user={user['userId']}&token={user['deviceToken']}{extra}")

    def lobby(self, user):
        return self.c.websocket_connect(f"/ws?user={user['userId']}&token={user['deviceToken']}")

    def knock(self, user, code):
        return self.c.post(f"/rooms/{code}/knock", headers=user["h"])


@pytest.fixture
def world(tmp_path):
    clock = Clock()
    app = create_app(clock, users_path=tmp_path / "users.json")
    with TestClient(app) as c:
        yield World(c, clock, app, tmp_path / "users.json")
