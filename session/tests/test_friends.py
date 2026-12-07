import json
import os
import re
import stat

import pytest
from fastapi.testclient import TestClient

from session.friends import INVITE_TTL_MS
from session.main import create_app

# ---- identity ---------------------------------------------------------------------------
def test_identity_issues_uuid_and_32_hex_token(world):
    j = world.c.post("/identity", json={"name": "Naz"}).json()
    assert set(j) == {"userId", "deviceToken", "name"} and j["name"] == "Naz"
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", j["userId"])
    assert re.fullmatch(r"[0-9a-f]{32}", j["deviceToken"])


def test_repeat_identity_with_token_returns_same_user(world):
    a = world.c.post("/identity", json={"name": "Naz"}).json()
    b = world.c.post("/identity", json={"name": "Naz"}, headers={"X-Device-Token": a["deviceToken"]}).json()
    assert b == a
    c = world.c.post("/identity", json={"name": "Nazmi"}, headers={"X-Device-Token": a["deviceToken"]}).json()
    assert c["userId"] == a["userId"] and c["deviceToken"] == a["deviceToken"] and c["name"] == "Nazmi"
    # no token -> a brand new user
    assert world.c.post("/identity", json={"name": "Naz"}).json()["userId"] != a["userId"]


def test_identity_rejects_bad_token_and_bad_names(world):
    assert world.c.post("/identity", json={"name": "x"}, headers={"X-Device-Token": "0" * 32}).status_code == 401
    assert world.c.post("/identity", json={"name": ""}).status_code == 422
    assert world.c.post("/identity", json={"name": "   "}).status_code == 422
    assert world.c.post("/identity", json={"name": "x" * 33}).status_code == 422
    assert world.c.post("/identity", json={}).status_code == 422


@pytest.mark.parametrize("method,path,body", [
    ("post", "/friends/invite", None), ("post", "/friends/accept", {"code": "ABCDEFGH"}),
    ("get", "/friends", None), ("post", "/friends/x/policy", {"policy": "never"}),
    ("delete", "/friends/x", None), ("post", "/rooms/BCDFGH/knock", None),
    ("post", "/rooms/BCDFGH/admit", {"token": "t"})])
def test_device_token_auth_rejects_missing_and_bad_token(world, method, path, body):
    for h in ({}, {"X-Device-Token": "f" * 32}, {"X-Device-Token": ""}):
        r = getattr(world.c, method)(path, headers=h, **({"json": body} if body else {}))
        assert r.status_code == 401, (path, h, r.status_code)


def test_one_user_cannot_use_anothers_userid_as_credential(world):
    a, b = world.user("A"), world.user("B")
    r = world.c.get("/friends", headers={"X-Device-Token": a["userId"]})  # uuid is not a token
    assert r.status_code == 401
    assert world.c.get("/friends", headers=b["h"]).status_code == 200


def test_state_persists_atomically_hashed_and_private(world, tmp_path):
    a, b = world.user("A"), world.user("B")
    world.befriend(a, b)
    world.policy(a, b, "always")
    code = world.c.post("/friends/invite", headers=a["h"]).json()["code"]
    p = world.users_path
    raw = p.read_text()
    assert a["deviceToken"] not in raw and b["deviceToken"] not in raw  # only hashes at rest
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert not list(p.parent.glob("*.tmp"))
    # a fresh process reading the same file sees users, friendship, policy and the open invite
    with TestClient(create_app(world.clock, users_path=p)) as c2:
        fr = c2.get("/friends", headers=a["h"]).json()["friends"]
        assert [(f["userId"], f["policy"]) for f in fr] == [(b["userId"], "always")]
        c_tok = c2.post("/identity", json={"name": "C"}).json()["deviceToken"]
        assert c2.post("/friends/accept", json={"code": code}, headers={"X-Device-Token": c_tok}).status_code == 200
    assert json.loads(raw)["invites"][code]["inviter"] == a["userId"]


def test_corrupt_store_starts_empty(tmp_path):
    p = tmp_path / "u.json"
    p.write_text("{not json")
    with TestClient(create_app(users_path=p)) as c:
        assert c.post("/identity", json={"name": "A"}).status_code == 200


def test_default_store_path_from_env(monkeypatch, tmp_path):
    from session import store
    monkeypatch.setenv("LISTEN_USERS", str(tmp_path / "e.json"))
    assert store.default_path() == tmp_path / "e.json"
    monkeypatch.delenv("LISTEN_USERS")
    assert str(store.default_path()) == "users.json"


# ---- invites / accept ---------------------------------------------------------------------
def test_invite_accept_makes_friends_both_ways(world):
    a, b = world.user("Ann"), world.user("Bob")
    inv = world.c.post("/friends/invite", headers=a["h"]).json()
    assert re.fullmatch(r"[A-Z2-9]{8}", inv["code"]) and inv["expiresAt"] == world.clock.t + INVITE_TTL_MS
    r = world.c.post("/friends/accept", json={"code": inv["code"]}, headers=b["h"])
    assert r.json() == {"friend": {"userId": a["userId"], "name": "Ann"}}
    fa, fb = world.friends(a), world.friends(b)
    assert set(fa) == {b["userId"]} and set(fb) == {a["userId"]}
    row = fa[b["userId"]]
    assert set(row) == {"userId", "name", "online", "policy", "listening", "room"}
    assert row["name"] == "Bob" and row["online"] is False and row["policy"] == "ask" and row["listening"] is None


def test_invite_code_is_single_use(world):
    a, b, c = world.user("A"), world.user("B"), world.user("C")
    code = world.c.post("/friends/invite", headers=a["h"]).json()["code"]
    assert world.c.post("/friends/accept", json={"code": code}, headers=b["h"]).status_code == 200
    assert world.c.post("/friends/accept", json={"code": code}, headers=c["h"]).status_code == 404
    assert not world.app.state.friends.is_friend(c["userId"], a["userId"])   # no edge (and none needed to be listed)


def test_invite_code_expires_after_24h(world):
    a, b = world.user("A"), world.user("B")
    inv = world.c.post("/friends/invite", headers=a["h"]).json()
    world.clock.t = inv["expiresAt"] - 1
    code2 = world.c.post("/friends/invite", headers=a["h"]).json()["code"]  # fresh one still fine
    assert world.c.post("/friends/accept", json={"code": inv["code"]}, headers=b["h"]).status_code == 200
    world.clock.t = inv["expiresAt"] + 1_000
    d = world.user("D")
    assert world.c.post("/friends/accept", json={"code": code2}, headers=d["h"]).status_code == 200  # +24h-1ms+1s?
    # a code created now, accepted 24h later, is dead
    code3 = world.c.post("/friends/invite", headers=a["h"]).json()
    world.clock.t = code3["expiresAt"]
    e = world.user("E")
    assert world.c.post("/friends/accept", json={"code": code3["code"]}, headers=e["h"]).status_code == 404


def test_accept_unknown_code_is_404(world):
    b = world.user("B")
    for code in ("ZZZZZZZZ", "x", "a" * 8):
        assert world.c.post("/friends/accept", json={"code": code}, headers=b["h"]).status_code == 404
    assert world.c.post("/friends/accept", json={"code": ""}, headers=b["h"]).status_code == 422


def test_accept_is_case_insensitive_and_self_accept_keeps_code(world):
    a, b = world.user("A"), world.user("B")
    code = world.c.post("/friends/invite", headers=a["h"]).json()["code"]
    assert world.c.post("/friends/accept", json={"code": code}, headers=a["h"]).status_code == 400
    assert world.c.post("/friends/accept", json={"code": f" {code.lower()} "}, headers=b["h"]).status_code == 200


def test_active_invites_are_capped(world):
    a = world.user("A")
    codes = [world.c.post("/friends/invite", headers=a["h"]) for _ in range(11)]
    assert [r.status_code for r in codes] == [200] * 10 + [429]
    world.clock.t += INVITE_TTL_MS + 1  # expired ones are purged, so inviting works again
    assert world.c.post("/friends/invite", headers=a["h"]).status_code == 200


# ---- policy / delete --------------------------------------------------------------------
def test_policy_is_per_direction_and_validated_with_no_friendship(world):
    a, b = world.user("A"), world.user("B")
    world.policy(a, b, "never")                                   # no invite, no accept
    assert world.friends(a)[b["userId"]]["policy"] == "never"
    assert world.friends(b)[a["userId"]]["policy"] == "ask"      # B's own policy for A is untouched
    for bad in ("sometimes", "", None):
        assert world.c.post(f"/friends/{b['userId']}/policy", json={"policy": bad}, headers=a["h"]).status_code == 422
    unknown = world.c.post("/friends/00000000-0000-0000-0000-000000000000/policy", json={"policy": "always"},
                           headers=a["h"])
    assert unknown.status_code == 404
    assert world.c.post(f"/friends/{a['userId']}/policy", json={"policy": "always"}, headers=a["h"]).status_code == 404  # self


def test_delete_removes_my_policy_for_that_person_and_they_fall_back_to_ask(world):
    a, b = world.user("A"), world.user("B")
    world.policy(a, b, "never")
    world.policy(b, a, "always")
    assert world.c.delete(f"/friends/{b['userId']}", headers=a["h"]).json() == {"ok": True}
    assert world.friends(a)[b["userId"]]["policy"] == "ask"       # still listed, back to the default
    assert world.friends(b)[a["userId"]]["policy"] == "always"    # B's setting is B's own
    assert world.c.delete(f"/friends/{b['userId']}", headers=a["h"]).json() == {"ok": True}   # idempotent
    world.policy(a, b, "ask")                                      # setting the default needs no stored row
    assert world.app.state.friends.store.data["policies"].get(a["userId"]) is None


def test_friends_lists_every_other_registered_user_with_default_ask_and_never_the_caller(world):
    me, ann, bob = world.user("Me"), world.user("Ann"), world.user("Bob")
    rows = world.c.get("/friends", headers=me["h"]).json()["friends"]
    assert {r["userId"] for r in rows} == {ann["userId"], bob["userId"]} and me["userId"] not in {r["userId"] for r in rows}
    assert all(set(r) == {"userId", "name", "online", "policy", "listening", "room"} for r in rows)
    assert all(r["policy"] == "ask" and r["online"] is False and r["listening"] is None for r in rows)
    assert {r["userId"] for r in world.c.get("/friends", headers=ann["h"]).json()["friends"]} == {me["userId"], bob["userId"]}
    assert world.c.get("/friends").status_code == 401                # still needs a registered identity


def test_a_user_id_that_does_not_exist_is_not_listed_or_settable(world):
    me, ann = world.user("Me"), world.user("Ann")
    world.app.state.friends.store.data["policies"][me["userId"]] = {"ghost-id": "never"}   # stale row for a gone user
    ids = {r["userId"] for r in world.c.get("/friends", headers=me["h"]).json()["friends"]}
    assert ids == {ann["userId"]} and "ghost-id" not in ids
    assert world.c.post("/friends/ghost-id/policy", json={"policy": "always"}, headers=me["h"]).status_code == 404


def test_old_stores_keep_their_policies_when_they_move_to_the_per_person_table(tmp_path):
    from session.friends import Friends
    from session.store import JsonStore
    st = JsonStore(tmp_path / "u.json")
    st.data["users"] = {"a": {"name": "A"}, "b": {"name": "B"}}
    st.data["edges"] = {"a|b": {"since": 1, "policy": {"a": "never", "b": "always"}}}
    f = Friends(st, lambda: 0)
    assert f.policy("a", "b") == "never" and f.policy("b", "a") == "always" and f.policy("a", "zzz") == "ask"
    assert JsonStore(tmp_path / "u.json").data["policies"] == {"a": {"b": "never"}, "b": {"a": "always"}}
    f.remove("a", "b")                                              # the edge going away must not erase B's policy
    assert f.policy("b", "a") == "always" and f.policy("a", "b") == "ask"


def test_friends_list_sorted_online_first_then_name(world):
    me = world.user("Me")
    users = [world.user(n) for n in ("Zed", "amy", "Bob")]
    assert [f["name"] for f in world.c.get("/friends", headers=me["h"]).json()["friends"]] == ["amy", "Bob", "Zed"]
    with world.lobby(users[0]):
        names = [f["name"] for f in world.c.get("/friends", headers=me["h"]).json()["friends"]]
        assert names == ["Zed", "amy", "Bob"]
