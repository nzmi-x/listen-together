"""FastAPI session service: room registry + /ws fan-out."""
from __future__ import annotations

import asyncio
import json
import hmac
import logging
import os
import secrets
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from . import protocol as p
from .friends import FriendError, Friends
from .identity import Identity
from .knock import Knocks
from .ownerrooms import OwnerRooms
from .presence import Presence
from .room import CHANNELS_REQUEST, MAX_MEMBERS, Room, bot_view
from .store import JsonStore

log = logging.getLogger("session")
if not log.handlers:  # uvicorn's dictConfig disables loggers made at import; own the handler
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(levelname)s:     [session] %(message)s"))
    log.addHandler(_h)
    log.setLevel(logging.INFO)
    log.propagate = False

# Room codes: 6 chars, no vowels (can't spell words), no look-alikes.
ALPHABET = "BCDFGHJKLMNPQRSTVWXZ23456789"
CODE_LEN = 6
EMPTY_TTL_MS = 10 * 60 * 1000  # empty rooms (queue intact) linger so people can come back
MAX_FRAME_BYTES = 64 * 1024
MAX_ROOMS = 1000
SEAT_TTL_MS = 30 * 60 * 1000  # a left seat's reconnect credential stays valid this long


def now_ms() -> int:
    return time.time_ns() // 1_000_000


class Registry:
    def __init__(self, clock: Callable[[], int] = now_ms):
        self.clock = clock
        self.rooms: dict[str, Room] = {}
        self.conns: dict[str, dict[str, WebSocket]] = {}  # code -> member id -> socket
        self.bots: dict[str, WebSocket] = {}  # code -> the room's bot renderer socket (not a member)
        self.lobby: WebSocket | None = None  # the bot's room-less socket: takes commands for any room
        self.bot_global: dict | None = None  # the lobby bot's own state; None until one ever attached
        self.empty_since: dict[str, int] = {}
        self.member_user: dict[tuple[str, str], str] = {}  # (room code, member id) -> userId
        # Seats: the member id is server-assigned and public ("m_<hex>"); the reconnect credential is a separate
        # secret ("s_<token>") that only its owner ever receives.
        self.seats: dict[tuple[str, str], dict] = {}       # (room code, secret) -> {mid, uid, exp|None}
        self.mid_seat: dict[tuple[str, str], str] = {}     # (room code, member id) -> secret
        self.client_mid: dict[tuple[str, str], str] = {}   # (room code, legacy client=) -> member id
        self.owners: dict[str, str] = {}                   # room code -> the user who owns it (first user host)
        self.permanent: dict[str, str] = {}                # room code -> owner: every user's own permanent room
        self.policy_of: Callable[[str], str | None] = lambda owner: None  # set by create_app: owner -> room policy

    def owner_of(self, room: Room) -> str | None:
        """The user behind the room's current host (None for an anonymous host)."""
        return self.member_user.get((room.code, room.host_id)) if room.host_id else None

    def room_owner(self, room: Room) -> str | None:
        """Who admits people: a permanent room's owner, else the current host's user, else the first user host."""
        return self.permanent.get(room.code) or self.owner_of(room) or self.owners.get(room.code)

    def seat(self, code: str, secret: str | None) -> dict | None:
        rec = self.seats.get((code, secret)) if secret else None
        if rec is None or (rec["exp"] is not None and rec["exp"] <= self.clock()):
            return None
        return rec

    def drop_mid(self, code: str, mid: str) -> WebSocket | None:
        """Take one member out of the registry's books (seat, user link, legacy client id). -> its live socket."""
        for key, rec in list(self.seats.items()):
            if key[0] == code and rec["mid"] == mid:
                del self.seats[key]
        self.mid_seat.pop((code, mid), None)
        self.member_user.pop((code, mid), None)
        for k in [k for k, v in self.client_mid.items() if k[0] == code and v == mid]:
            del self.client_mid[k]
        return self.conns.get(code, {}).pop(mid, None)

    def drop_user(self, code: str, uid: str) -> list[tuple[str, WebSocket | None]]:
        """Remove `uid`'s seats and live memberships from room `code`, and nobody else's. -> [(member id, socket)]."""
        mids = {m for (c, m), u in self.member_user.items() if c == code and u == uid}
        mids |= {rec["mid"] for (c, _s), rec in self.seats.items() if c == code and rec["uid"] == uid}
        return [(m, self.drop_mid(code, m)) for m in mids]

    def rooms_of(self, uid: str) -> list[str]:
        return [c for (c, _m), u in self.member_user.items() if u == uid]

    def _reap(self) -> None:
        now = self.clock()
        for code, since in list(self.empty_since.items()):
            if now - since > EMPTY_TTL_MS:
                self.rooms.pop(code, None)
                self.conns.pop(code, None)
                self.bots.pop(code, None)
                for k in [k for k in self.member_user if k[0] == code]:
                    del self.member_user[k]
                for d in (self.seats, self.mid_seat, self.client_mid):
                    for k in [k for k in d if k[0] == code]:
                        del d[k]
                self.owners.pop(code, None)
                del self.empty_since[code]
        for k in [k for k, v in self.seats.items() if v["exp"] is not None and v["exp"] <= now]:
            self.mid_seat.pop((k[0], self.seats[k]["mid"]), None)
            del self.seats[k]

    def create(self) -> Room:
        self._reap()
        if len(self.rooms) >= MAX_ROOMS:
            raise HTTPException(503, "too many rooms")
        return self._open(self.new_code())

    def new_code(self) -> str:
        while True:
            code = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
            if code not in self.rooms and code not in self.permanent:
                return code

    def _open(self, code: str) -> Room:
        owner = self.permanent.get(code)
        self.rooms[code] = Room(code=code, bot=bot_view(code, self.bot_global), bot_lobby=self.lobby is not None,
                                policy=self.policy_of(owner) if owner else None)
        self.conns[code] = {}
        self.empty_since[code] = self.clock()
        return self.rooms[code]

    def get(self, code: str) -> Room | None:
        self._reap()
        code = code.upper()
        if code not in self.rooms and code in self.permanent:  # a permanent room was reaped while empty: bring it back
            return self._open(code)
        return self.rooms.get(code)


def _tag(v: str | None) -> str:
    """A client-supplied value, safe and short for a log line."""
    return repr((v or "")[:40])


async def _reject(ws: WebSocket, code: int, reason: str, **ctx) -> None:
    """Close a socket and say why. Context values are booleans or short tags: never a token or key."""
    log.info("reject code=%s reason=%r %s", code, reason, " ".join(f"{k}={v}" for k, v in ctx.items()))
    await ws.close(code=code, reason=reason)


async def _send(ws: WebSocket, msg: dict) -> None:
    try:
        await ws.send_text(json.dumps(msg))
    except Exception:  # peer already gone; its own handler cleans up
        pass


async def _dispatch(reg: Registry, room: Room, sender: str, events: list, seats: dict | None = None) -> None:
    """Targets: sender | others (every member but the sender, plus the bot) | members (humans only) |
    bot (the lobby bot if connected, else the room's renderer; only commands) | all (every member and the room's bot)."""
    conns = reg.conns[room.code]
    for target, msg in events:
        bot = reg.bots.get(room.code)
        if target == "sender":
            ids, to_bot = [sender], False
        elif target == "others":
            ids, to_bot = [i for i in conns if i != sender], True
        elif target == "members":
            ids, to_bot = list(conns), False
        elif target == "bot":
            ids, to_bot = [], True
        elif target == "host":
            ids, to_bot = [room.host_id] if room.host_id else [], False
        else:
            ids, to_bot = list(conns), True
        for i in ids:
            if i in conns:
                out = {**msg, "you": i} if msg.get("type") == "state" else msg
                if seats and i in seats and msg.get("type") == "state":
                    out = {**out, "seat": seats[i]}  # the reconnect credential: to its owner only, never broadcast
                await _send(conns[i], out)
        if target == "bot" and reg.lobby is not None:
            # commands go to the lobby bot, which serves every room, so say which room asked
            await _send(reg.lobby, {**msg, "room": room.code} if msg.get("type") in ("bot.start", "bot.stop") else msg)
        elif to_bot and bot is not None:
            await _send(bot, msg)


class IdentityBody(BaseModel):
    name: str = Field(min_length=1, max_length=32)


class AcceptBody(BaseModel):
    code: str = Field(min_length=1, max_length=32)


class PolicyBody(BaseModel):
    policy: p.Policy


class RoomPolicyBody(BaseModel):
    policy: p.RoomPolicy


class InviteBody(BaseModel):
    userId: str = Field(min_length=1, max_length=64)


class AdmitBody(BaseModel):
    token: str = Field(min_length=1, max_length=128)


ADVANCE_TICK_S = 0.5


def create_app(clock: Callable[[], int] = now_ms, users_path=None, bot_key: str | None = None) -> FastAPI:
    reg = Registry(clock)
    bot_key = bot_key if bot_key is not None else (os.environ.get("LISTEN_BOT_KEY") or None)  # None: renderer mode off

    async def advance_rooms() -> None:
        """One pass of the server clock over live rooms: Room.maybe_advance decides, this only broadcasts."""
        for room in list(reg.rooms.values()):
            if room.code not in reg.conns:
                continue
            events = room.maybe_advance(clock())
            if events:
                await _dispatch(reg, room, "", events)

    async def advance_loop() -> None:
        while True:
            await asyncio.sleep(ADVANCE_TICK_S)
            try:
                await advance_rooms()
            except Exception:  # one bad pass must not stop auto-advance for every room
                log.exception("auto-advance pass failed")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        task = asyncio.create_task(advance_loop())
        try:
            yield
        finally:
            task.cancel()

    app = FastAPI(title="listen-together session", lifespan=lifespan)
    app.state.advance_rooms = advance_rooms
    store = JsonStore(users_path)
    identity = Identity(store, clock)
    friends = Friends(store, clock)
    knocks = Knocks()
    presence = Presence()
    ownrooms = OwnerRooms(store)
    reg.permanent.update(ownrooms.by_code())
    reg.policy_of = lambda owner: ownrooms.policy(owner) if ownrooms.get(owner) else None
    app.state.ownrooms = ownrooms
    app.state.registry, app.state.identity, app.state.friends = reg, identity, friends
    app.state.knocks, app.state.presence = knocks, presence

    def authed(x_device_token: str | None = Header(default=None)) -> str:
        uid = identity.authenticate(x_device_token)
        if uid is None:
            raise HTTPException(401, "missing or invalid X-Device-Token")
        identity.touch(uid)
        return uid

    @app.exception_handler(FriendError)
    async def _friend_error(_req, e: FriendError):
        return JSONResponse({"detail": e.detail}, status_code=e.status)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True, "rooms": len(reg.rooms)}

    @app.post("/rooms", status_code=201)
    async def new_room():
        return {"code": reg.create().code}

    # ---- identity ---------------------------------------------------------------
    @app.post("/identity")
    async def make_identity(body: IdentityBody, x_device_token: str | None = Header(default=None)):
        name = body.name.strip()
        if not name:
            raise HTTPException(422, "name must not be blank")
        if x_device_token is not None:  # repeat call: same user, name refreshed
            uid = identity.authenticate(x_device_token)
            if uid is None:
                raise HTTPException(401, "invalid X-Device-Token")
            identity.rename(uid, name)
            identity.touch(uid)
            return {"userId": uid, "deviceToken": x_device_token, "name": name}
        user, token = identity.create(name)
        return {"userId": user["userId"], "deviceToken": token, "name": user["name"]}

    # ---- permanent rooms: every user has one, addressed by its owner ------------------------------
    def open_room(owner: str) -> tuple[dict, Room]:
        """The owner's permanent room (record created on first use) and its live Room object."""
        rec = ownrooms.ensure(owner, reg.new_code)
        reg.permanent[rec["code"]] = owner
        return rec, reg.get(rec["code"])

    def entry(owner: str, viewer: str | None) -> str:
        """How `viewer` gets into `owner`'s permanent room: own | open | knock | invite | closed.

        private: invited only. Otherwise an invite walks in without a knock, the owner's per-person "never" keeps
        a person out, "always" lets them in without a knock, and the room's own policy decides the rest."""
        if viewer is not None and viewer == owner:
            return "own"
        pol = ownrooms.policy(owner)
        invited = ownrooms.is_invited(owner, viewer)
        if pol == "private":
            return "invite" if invited else "closed"
        if invited:
            return "invite" if pol == "ask" else "open"
        pp = friends.policy(owner, viewer) if viewer else "ask"
        if pp == "never":
            return "closed"
        if pol == "public" or pp == "always":
            return "open"
        return "knock"

    def room_ref(x: str) -> tuple[str | None, Room]:
        """`x` is an owner's userId (their permanent room) or a room code: -> (owner or None, live room)."""
        if x in store.data["users"]:
            return x, open_room(x)[1]  # a lookup that may create the owner's room: only for callers that must have it
        room = reg.get(x)
        if room is None:
            raise HTTPException(404, "unknown room")
        return reg.permanent.get(room.code), room

    def room_view(owner: str, viewer: str | None, now: int) -> dict:
        """What `viewer` sees of `owner`'s room: {joinable, policy, members, listening, invited}. No room code in it."""
        rec = ownrooms.get(owner)
        room = reg.rooms.get(rec["code"]) if rec else None  # never creates a room just to describe it
        joinable = entry(owner, viewer)
        n = len(room.members) if room else 0
        if joinable in ("open", "invite") and n >= MAX_MEMBERS:
            joinable = "closed"
        t = room.current_track() if room else None
        listening = None
        if joinable != "closed" and room and room.members and t:
            listening = {"title": t.title, "artist": t.artist, "album": t.album,
                         "positionMs": room.current_position(now), "playing": room.playing}
        return {"joinable": joinable, "policy": ownrooms.policy(owner), "members": n, "listening": listening,
                "invited": ownrooms.is_invited(owner, viewer)}

    @app.get("/rooms/mine")
    async def rooms_mine(me: str = Depends(authed)):
        rec, room = open_room(me)
        now = clock()
        t = room.current_track()
        return {"code": rec["code"], "policy": rec["policy"], "members": len(room.members),
                "listening": ({"title": t.title, "artist": t.artist, "album": t.album,
                               "positionMs": room.current_position(now), "playing": room.playing}
                              if t and room.members else None)}

    @app.post("/rooms/mine/policy")
    async def rooms_mine_policy(body: RoomPolicyBody, me: str = Depends(authed)):
        rec = ownrooms.set_policy(me, body.policy, reg.new_code)
        reg.permanent[rec["code"]] = me
        if (live := reg.rooms.get(rec["code"])) is not None:
            live.policy = rec["policy"]
            if live.members:
                await _dispatch(reg, live, "", [("members", live.snapshot(clock()))])  # the lock shows at once
            if rec["policy"] == "private":  # a private room holds only its owner and invited users
                for m in list(live.members):
                    uid = reg.member_user.get((live.code, m.id))
                    if uid != me and not ownrooms.is_invited(me, uid):
                        await eject(live, [(m.id, reg.drop_mid(live.code, m.id))], "room is private")
        return {"ok": True, "policy": rec["policy"]}

    async def eject(room: Room, gone: list[tuple[str, WebSocket | None]], reason: str) -> None:
        """Close `gone` sockets and take their members out of the room; the rest are told. The registry has already
        forgotten them, so a late close from their handler cannot evict anyone."""
        for mid, ws in gone:
            if ws is not None:
                try:
                    await ws.close(code=4403, reason=reason)
                except Exception:
                    pass
            leave = room.apply({"type": "leave"}, clock(), mid)
            if not room.members:
                reg.empty_since[room.code] = clock()
            await _dispatch(reg, room, mid, leave)

    def owner_only(owner_id: str, me: str) -> None:
        if owner_id not in store.data["users"]:
            raise HTTPException(404, "unknown owner")
        if owner_id != me:
            raise HTTPException(403, "only the room's host can manage invites")

    @app.post("/rooms/{owner_id}/invite")
    async def room_invite(owner_id: str, body: InviteBody, me: str = Depends(authed)):
        owner_only(owner_id, me)
        if body.userId not in store.data["users"]:
            raise HTTPException(404, "unknown user")
        if body.userId == me:
            raise HTTPException(400, "you cannot invite yourself")
        rec = ownrooms.ensure(me, reg.new_code)
        reg.permanent[rec["code"]] = me
        if not ownrooms.invite(me, body.userId, reg.new_code):
            raise HTTPException(409, "invite list is full")
        return {"ok": True, "invites": ownrooms.invites(me)}

    @app.get("/rooms/{owner_id}/invite")
    async def room_invites(owner_id: str, me: str = Depends(authed)):
        owner_only(owner_id, me)
        return {"invites": [identity.get(u) for u in ownrooms.invites(me) if identity.get(u)]}

    @app.delete("/rooms/{owner_id}/invite/{user_id}")
    async def room_uninvite(owner_id: str, user_id: str, me: str = Depends(authed)):
        owner_only(owner_id, me)
        ownrooms.uninvite(me, user_id)
        if rec := ownrooms.get(me):
            knocks.revoke(rec["code"], user_id)  # grants, unspent admit tokens and any pending knock
            if rec["policy"] == "private":  # no door left: seats and live sockets of that user go too
                if (live := reg.rooms.get(rec["code"])) is not None:
                    await eject(live, reg.drop_user(rec["code"], user_id), "invite revoked")
                else:
                    reg.drop_user(rec["code"], user_id)
        return {"ok": True, "invites": ownrooms.invites(me)}

    # ---- friends ----------------------------------------------------------------
    @app.post("/friends/invite")
    async def friends_invite(me: str = Depends(authed)):
        code, exp = friends.invite(me)
        return {"code": code, "expiresAt": exp}

    @app.post("/friends/accept")
    async def friends_accept(body: AcceptBody, me: str = Depends(authed)):
        return {"friend": identity.get(friends.accept(me, body.code))}

    def listening_for(viewer: str, fid: str, now: int) -> dict | None:
        """What `viewer` may see of friend `fid`'s room. Room codes are only ever disclosed here, so
        every rule must fail closed: a "never" on either side, a stranger host, or a stale socket -> None."""
        if friends.policy(viewer, fid) == "never" or not presence.online(fid, now):
            return None
        codes = reg.rooms_of(fid)
        codes.sort(key=lambda c: reg.owner_of(reg.rooms[c]) != fid)  # a room they host first
        for code in codes:
            room = reg.rooms.get(code)
            owner = reg.owner_of(room) if room else None
            if owner is None or owner == viewer:
                continue
            if friends.policy(owner, viewer) == "never":  # the room's owner decides who sees it
                continue
            t = room.current_track()
            return {"roomCode": code, "title": t.title if t else None, "artist": t.artist if t else None,
                    "album": t.album if t else None, "positionMs": room.current_position(now)}
        return None

    @app.get("/friends")
    async def friends_list(me: str = Depends(authed)):
        """Everyone registered on this server except the caller. There is no friendship step."""
        now = clock()
        out = []
        for fid in list(store.data["users"]):
            u = identity.get(fid)
            if fid == me or u is None:
                continue
            out.append({"userId": fid, "name": u["name"], "online": presence.online(fid, now),
                        "policy": friends.policy(me, fid), "listening": listening_for(me, fid, now),
                        "room": room_view(fid, me, now)})
        out.sort(key=lambda f: (not f["online"], f["name"].casefold()))
        return {"friends": out, "room": {"policy": ownrooms.policy(me), "invited": ownrooms.invites(me)}}

    @app.post("/friends/{friend_id}/policy")
    async def friends_policy(friend_id: str, body: PolicyBody, me: str = Depends(authed)):
        friends.set_policy(me, friend_id, body.policy)
        return {"ok": True}

    @app.delete("/friends/{friend_id}")
    async def friends_delete(friend_id: str, me: str = Depends(authed)):
        if friends.remove(me, friend_id):
            knocks.purge_pair(me, friend_id)
        return {"ok": True}

    # ---- knock / admit ----------------------------------------------------------
    async def to_user(uid: str, msg: dict) -> None:
        """Deliver to the user's lobby sockets (the documented place for knockResult) and, for one more release,
        to their room sockets too. A result nobody was connected to receive waits for the next lobby socket."""
        delivered = False
        for (code, mid), u in list(reg.member_user.items()):
            if u == uid and (ws := reg.conns.get(code, {}).get(mid)) is not None:
                await _send(ws, msg)
                delivered = True
        for ws in list(lobby.get(uid, {}).values()):
            await _send(ws, msg)
            delivered = True
        if not delivered and msg.get("type") == "knockResult":
            knocks.stash(uid, msg, clock())

    lobby: dict[str, dict[int, WebSocket]] = {}  # userId -> room-less sockets

    def host_can_answer(room: Room, owner: str) -> bool:
        """An Ask-first knock is only worth sending when the owner sits in their room with a live socket."""
        return reg.owner_of(room) == owner and reg.conns.get(room.code, {}).get(room.host_id) is not None

    @app.post("/rooms/{code}/knock")
    async def knock(code: str, me: str = Depends(authed)):
        """`code` is a room code or the owner's userId. A permanent room follows its room policy (public: in,
        private: only invited, ask: the host answers); other rooms use the host's per-person policy."""
        now = clock()
        if code in store.data["users"] and ownrooms.get(code) is None and code != me:
            # Nobody has ever opened this room, so nobody can answer: look, don't create. A person who is let in
            # without asking (per-person "always"; their room is created below) is the only way past here.
            e = entry(code, me)
            if e in ("knock", "closed"):
                if not knocks.allow((me, code), now):
                    raise HTTPException(429, "too many knocks", headers={"Retry-After": "60"})
                return {"status": "denied", "token": None,
                        **({"reason": "host_offline"} if e == "knock" else {})}
        perm_owner, room = room_ref(code)
        host = reg.room_owner(room)
        if not knocks.allow((me, host or f"room:{room.code}"), now):
            raise HTTPException(429, "too many knocks", headers={"Retry-After": "60"})
        if host == me:
            return {"status": "admitted", "token": knocks.issue(room.code, me, me, now)}
        if perm_owner is not None:
            e = entry(perm_owner, me)
            if e == "closed":
                return {"status": "denied", "token": None}
            if e in ("open", "invite"):
                return {"status": "admitted", "token": knocks.issue(room.code, me, host, now)}
            policy = "ask"
            if policy == "ask" and not host_can_answer(room, perm_owner):
                return {"status": "denied", "token": None, "reason": "host_offline"}
        else:
            # Any registered identity may knock; the host's policy for that person decides (default "ask").
            # An anonymous host (no user=) has no policies and admits nobody.
            policy = friends.policy(host, me) if host else "never"
        if policy == "never":
            return {"status": "denied", "token": None}
        if policy == "always":
            return {"status": "admitted", "token": knocks.issue(room.code, me, host, now)}
        if knocks.add_pending(room.code, me, host, now):  # "ask": prompt the host once
            u = identity.get(me)
            hws = reg.conns[room.code].get(room.host_id) if reg.owner_of(room) == host else None
            if hws is not None:
                await _send(hws, p.Knock(from_=p.UserRef(**u)).model_dump(by_alias=True))
        return {"status": "pending", "token": None}

    @app.post("/rooms/{code}/admit")
    async def admit(code: str, body: AdmitBody, me: str = Depends(authed)):
        _owner, room = room_ref(code)
        if not knocks.consume(body.token, room.code, me, clock()):
            raise HTTPException(403, "invalid, expired or already used token")
        knocks.grant(room.code, me, clock())  # the user's next room socket is let in, once
        return room.snapshot(clock())

    async def answer_knock(r: Room, host_mid: str, msg: p.KnockAnswer) -> list[dict]:
        """Host's knockAnswer. Returns error messages for the host (empty on success)."""
        def err(code: str, text: str):
            return [p.Error(code=code, message=text).model_dump()]

        host_user = reg.owner_of(r)
        if host_user is None:
            return err("no_user", "connect with user= to answer knocks")
        now = clock()
        state = knocks.pop_pending(r.code, msg.to, host_user, now)
        if state == "expired":
            return err("knock_expired", "that knock timed out")
        if state == "none":
            return err("no_knock", "no pending knock from that user")
        if not msg.allow:
            await to_user(msg.to, p.KnockResult(status="denied").model_dump(exclude_none=True))
            return []
        if not msg.once:  # "always allow": persist before admitting
            try:
                friends.set_policy(host_user, msg.to, "always")
            except FriendError:  # the knocker no longer exists
                await to_user(msg.to, p.KnockResult(status="denied").model_dump(exclude_none=True))
                return []
        tok = knocks.issue(r.code, msg.to, host_user, now)
        await to_user(msg.to, p.KnockResult(status="admitted", token=tok).model_dump(exclude_none=True))
        return []

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket, room: str | None = None, name: str = "guest",
                          client: str | None = None, user: str | None = None, token: str | None = None,
                          renderer: str | None = None, key: str | None = None, seat: str | None = None,
                          admit: str | None = None, owner: str | None = None):
        """`room=CODE` joins an existing room, `room=new` creates one.

        The server assigns the member id (public, opaque `m_<hex>`) and returns the reconnect credential as `seat`
        in that member's own first `state`; present it as `seat=` to keep the member and host role. A room with an
        owner (a registered user is, or was, its host) lets a socket in only with `admit=<knock token>`, an /admit
        grant, the owner's own uid, or a live `seat=` of that user; otherwise it closes 4403 "admission required".
        `owner=<userId>` joins that user's permanent room (created on first use) instead of `room=<code>`: public
        rooms admit at once, "ask" rooms need the knock flow, "private" rooms admit only invited users (else 4403
        "invite only"). `client=<id>` is the legacy way to name a seat: it only works for the same proven user, else 4403 "seat taken".

        `user=<userId>` maps the socket to a user for presence and knocks. It must be proven with the
        device token (X-Device-Token header or `token=` query); a bad or missing proof closes with 4401.
        With `user` and no `room` the socket is a lobby socket: presence + knockResult only. The lobby socket is where a
        knocker waits for `knockResult` (it is also still sent to room sockets, for one more release)."""
        await ws.accept()
        if renderer is not None:
            await _renderer(ws, room, renderer, key)
            return
        uid = None
        if user is not None:
            proof = ws.headers.get("x-device-token") or token
            uid = identity.authenticate(proof)
            if uid is None or uid != user:
                why = "no device token" if not proof else ("unknown device token" if uid is None else "token belongs to another user")
                await _reject(ws, 4401, "bad device token", room=_tag(room), user=_tag(user),
                              token_present=bool(proof), why=repr(why))
                return
            identity.touch(uid)
            if name == "guest":
                name = identity.get(uid)["name"]
        sid = id(ws)
        if owner is not None:
            if owner not in store.data["users"]:
                await _reject(ws, 4404, "unknown owner", owner=_tag(owner), user=_tag(user), authed=bool(uid))
                return
            room = open_room(owner)[1].code  # their permanent room, created on first use
        if room is None:
            if uid is None:
                await _reject(ws, 4400, "room or user required", user=_tag(user))
                return
            await _lobby(ws, uid, sid)
            return
        r = reg.create() if room == "new" else reg.get(room)
        if r is None:
            await _reject(ws, 4404, "unknown room", room=_tag(room), user=_tag(user), authed=bool(uid))
            return
        now = clock()
        client_id = (client or "")[:64] or None
        # A seat is claimed ONLY by presenting its secret together with the user that owns it. Naming a member
        # (by its public id or a legacy client id) without that secret never takes it over, whoever asks.
        rec = reg.seat(r.code, seat)
        named = None
        if client_id:
            cand = reg.client_mid.get((r.code, client_id)) or client_id
            named = cand if r.has_member(cand) else None
        claimed, why = None, ""
        if rec is not None:
            if rec["uid"] != uid:
                why = "seat belongs to another user"
            elif named is not None and named != rec["mid"]:
                why = "client names another member's seat"
            else:
                claimed = rec["mid"]
        elif named is not None:
            why = "seat is held by another member (its secret is required)"
        if why:  # refused before anything is touched: reg.conns, member_user and the room are unchanged
            await _reject(ws, 4403, "seat taken", room=r.code, user=_tag(user), authed=bool(uid), why=repr(why))
            return
        perm_owner = reg.permanent.get(r.code)
        if perm_owner is not None:  # a user's permanent room: the room policy decides
            e = entry(perm_owner, uid)
            ok = e in ("own", "open", "invite") or (rec is not None and e != "closed")  # a seat never outranks "closed"
            if not ok and e == "knock" and uid is not None:
                ok = bool(admit and knocks.consume(admit, r.code, uid, now)) or knocks.take_grant(r.code, uid, now)
            if not ok:
                await _reject(ws, 4403, "invite only" if e == "closed" else "admission required", room=r.code,
                              user=_tag(user), authed=bool(uid), joinable=e, admit_present=bool(admit))
                return
        elif (owner_uid := reg.room_owner(r)) is not None:
            own = uid is not None and uid in (owner_uid, reg.owners.get(r.code))
            ok = own or rec is not None  # a live seat of this user (or of an anonymous member already inside)
            if not ok and uid is not None:
                ok = bool(admit and knocks.consume(admit, r.code, uid, now)) or knocks.take_grant(r.code, uid, now)
            if not ok:
                await _reject(ws, 4403, "admission required", room=r.code, user=_tag(user), authed=bool(uid),
                              admit_present=bool(admit))
                return
        mid = claimed or "m_" + secrets.token_hex(6)
        secret = (rec and seat) or reg.mid_seat.get((r.code, mid)) or "s_" + secrets.token_urlsafe(18)
        log.info("open room=%s mid=%s user=%s ua=%r", r.code, mid, bool(uid),
                 (ws.headers.get("user-agent") or "")[:60])
        conns = reg.conns[r.code]
        if (old := conns.get(mid)) is not None:  # stale socket of the same seat
            conns[mid] = ws
            try:
                await old.close(code=4000, reason="replaced by newer connection")
            except Exception:
                pass
        else:
            conns[mid] = ws
        reg.empty_since.pop(r.code, None)
        reg.seats[(r.code, secret)] = {"mid": mid, "uid": uid if uid else (rec or {}).get("uid"), "exp": None}
        reg.mid_seat[(r.code, mid)] = secret
        if client_id:
            reg.client_mid[(r.code, client_id)] = mid

        events = r.apply({"type": "join", "name": name}, clock(), mid)
        if events and events[0][1].get("type") == "error":  # room_full
            await _send(ws, events[0][1])
            conns.pop(mid, None)
            await _reject(ws, 4403, "room is full", room=r.code, user=_tag(user))
            return
        if uid:
            reg.member_user[(r.code, mid)] = uid
            presence.register(uid, sid, clock())
            if r.host_id == mid and r.code not in reg.owners:
                reg.owners[r.code] = uid  # the first user to host owns the room, even after they drop
            if reg.permanent.get(r.code) == uid and r.host_id != mid:
                r.host_id = mid  # the owner is always host of their own room when present
                events = [("all", r.snapshot(clock()))]  # the join's one state, now naming the owner as host
        log.info("joined room=%s mid=%s members=%d events=%s", r.code, mid, len(r.members),
                 [e[1].get("type") for e in events])
        await _dispatch(reg, r, mid, events, seats={mid: secret})
        try:
            while True:
                raw = await ws.receive_text()
                if len(raw) > MAX_FRAME_BYTES:
                    await _send(ws, p.Error(code="too_large", message="frame too large").model_dump())
                    continue
                try:
                    msg = json.loads(raw)
                    assert isinstance(msg, dict)
                except (ValueError, AssertionError):
                    await _send(ws, p.Error(code="bad_message", message="expected a JSON object").model_dump())
                    continue
                if msg.get("type") != "ping":
                    log.info("recv room=%s mid=%s type=%s", r.code, mid[:12], msg.get("type"))
                if uid:  # any well-formed frame proves the client is alive, not only `ping`
                    presence.touch(uid, sid, clock())
                if msg.get("type") == "knockAnswer":
                    try:
                        ka = p.client_message.validate_python(msg)
                    except ValidationError as e:
                        await _send(ws, p.Error(code="bad_message", message=e.errors()[0]["msg"]).model_dump())
                        continue
                    if mid != r.host_id:
                        await _send(ws, p.Error(code="not_host", message="only the host can answer knocks").model_dump())
                        continue
                    for e in await answer_knock(r, mid, ka):
                        await _send(ws, e)
                    continue
                await _dispatch(reg, r, mid, r.apply(msg, clock(), mid))
        except WebSocketDisconnect:
            pass
        finally:
            log.info("close room=%s mid=%s code=%s reason=%r", r.code, mid[:12],
                     getattr(ws, "close_code", None), getattr(ws, "close_reason", "") or "")
            if uid:
                presence.drop(uid, sid)
            if conns.get(mid) is ws:  # a replaced socket must not evict the new one
                del conns[mid]
                reg.member_user.pop((r.code, mid), None)
                if (live := reg.seats.get((r.code, secret))) is not None:  # the credential outlives the socket a while
                    live["exp"] = clock() + SEAT_TTL_MS
                if client_id and reg.client_mid.get((r.code, client_id)) == mid:
                    del reg.client_mid[(r.code, client_id)]
                leave = r.apply({"type": "leave"}, clock(), mid)
                if not r.members:  # before any await: a cancelled handler must still leave the room reapable
                    reg.empty_since[r.code] = clock()
                await asyncio.shield(_dispatch(reg, r, mid, leave))  # see _renderer

    async def push_bot() -> None:
        """The lobby bot changed: recompute what every room shows and tell the members of rooms where it changed."""
        for r in list(reg.rooms.values()):
            events = r.set_bot_view(bot_view(r.code, reg.bot_global), reg.lobby is not None, clock())
            if events and r.code in reg.conns:
                await _dispatch(reg, r, "", events)

    async def _lobby_bot(ws: WebSocket) -> None:
        """`renderer=bot&key=…` with no room: the bot's process-wide socket. Commands for any room arrive here;
        its `bot.state` names the room it follows and is shown in that room's snapshot (others see "elsewhere")."""
        if (old := reg.lobby) is not None:  # one per process: the newer socket wins
            reg.lobby = ws
            try:
                await old.close(code=4000, reason="replaced by newer connection")
            except Exception:
                pass
        else:
            reg.lobby = ws
        g = reg.bot_global or {"volume": 80, "muted": False, "channels": []}
        reg.bot_global = {**g, "attached": True, "connected": False, "following": False, "channelId": None,
                          "channelName": None, "room": None}  # a fresh socket reports before we believe anything
        log.info("lobby bot attached")
        await push_bot()
        await _send(ws, dict(CHANNELS_REQUEST))
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw) if len(raw) <= MAX_FRAME_BYTES else None
                    assert isinstance(msg, dict)
                except (ValueError, AssertionError):
                    await _send(ws, p.Error(code="bad_message", message="expected a JSON object").model_dump())
                    continue
                kind = msg.get("type")
                if kind == "ping" and isinstance(msg.get("t0"), (int, float)):
                    await _send(ws, p.Pong(t0=msg["t0"], serverTime=clock()).model_dump())
                elif kind in ("bot.state", "bot.channels", "error"):
                    try:
                        m = p.renderer_message.validate_python(msg)
                    except ValidationError as e:
                        await _send(ws, p.Error(code="bad_message", message=e.errors()[0]["msg"]).model_dump())
                        continue
                    if reg.lobby is not ws:
                        continue  # replaced while this frame was in flight
                    if isinstance(m, p.BotState):
                        reg.bot_global.update(
                            connected=m.connected, following=m.following, volume=m.volume, muted=m.muted,
                            channelId=m.channelId, channelName=m.channelName,
                            room=m.room.upper() if m.room else None)
                        await push_bot()
                    elif isinstance(m, p.BotChannels):
                        reg.bot_global["channels"] = [c.model_dump() for c in m.channels]
                        await push_bot()
                    else:  # the bot refused a command: tell the host of the room that issued it
                        target = reg.get(m.room) if m.room else None
                        if target is not None and target.code in reg.conns:
                            await _dispatch(reg, target, "", [("host", p.Error(code=m.code, message=m.message).model_dump())])
                else:
                    await _send(ws, p.Error(code="unsupported",
                                            message="the lobby socket accepts ping, bot.state, bot.channels and error").model_dump())
        except WebSocketDisconnect:
            pass
        finally:
            if reg.lobby is ws:  # a replaced socket must not evict its successor
                reg.lobby = None
                reg.bot_global["attached"] = False
                log.info("lobby bot detached")
                await asyncio.shield(push_bot())

    async def _renderer(ws: WebSocket, room: str | None, role: str, key: str | None) -> None:
        """`renderer=bot&key=<LISTEN_BOT_KEY>`: the room's audio renderer. Not a member (can't be host, doesn't keep
        the room alive); receives every room event, answers ping/hello, reports `bot.state`."""
        if role != "bot":
            await _reject(ws, 4400, "unknown renderer", room=_tag(room), renderer=_tag(role))
            return
        if not bot_key or not hmac.compare_digest((key or "").encode(), bot_key.encode()):
            why = "renderer mode disabled" if not bot_key else ("no renderer key" if not key else "bad renderer key")
            await _reject(ws, 4403, "bad renderer key", room=_tag(room), key_present=bool(key),
                          why=repr(why))  # the client sees the same close when the mode is disabled
            return
        if room is None:
            await _lobby_bot(ws)
            return
        r = reg.get(room) if room and room != "new" else None
        if r is None:
            await _reject(ws, 4404, "unknown room", room=_tag(room), renderer="bot")
            return
        if (old := reg.bots.get(r.code)) is not None:  # one renderer per room: the newer socket wins
            reg.bots[r.code] = ws
            try:
                await old.close(code=4000, reason="replaced by newer connection")
            except Exception:
                pass
        else:
            reg.bots[r.code] = ws
        if reg.lobby is None:  # with a lobby bot, this socket only listens: the lobby socket owns the state
            await _dispatch(reg, r, "", r.bot_attach(True, clock()))
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw) if len(raw) <= MAX_FRAME_BYTES else None
                    assert isinstance(msg, dict)
                except (ValueError, AssertionError):
                    await _send(ws, p.Error(code="bad_message", message="expected a JSON object").model_dump())
                    continue
                kind = msg.get("type")
                if kind == "ping" and isinstance(msg.get("t0"), (int, float)):
                    await _send(ws, p.Pong(t0=msg["t0"], serverTime=clock()).model_dump())
                elif kind == "hello":
                    await _send(ws, r.snapshot(clock()))
                elif kind in ("bot.state", "bot.channels", "error"):
                    try:
                        m = p.renderer_message.validate_python(msg)
                    except ValidationError as e:
                        await _send(ws, p.Error(code="bad_message", message=e.errors()[0]["msg"]).model_dump())
                        continue
                    if reg.lobby is not None and not isinstance(m, p.BotError):
                        continue  # the lobby bot's state wins over a per-room report
                    if isinstance(m, p.BotState):
                        events = r.bot_report(m, clock())
                    elif isinstance(m, p.BotChannels):
                        events = r.bot_channels(m, clock())
                    else:  # the bot refused a command: tell the host who sent it
                        events = [("host", p.Error(code=m.code, message=m.message).model_dump())]
                    await _dispatch(reg, r, "", events)
                else:
                    await _send(ws, p.Error(code="unsupported",
                                            message="renderer sockets accept hello, ping, bot.state, bot.channels and error").model_dump())
        except WebSocketDisconnect:
            pass
        finally:
            if reg.bots.get(r.code) is ws:  # a replaced socket must not evict its successor
                del reg.bots[r.code]
                # shielded: a cancelled handler must not drop the "bot left" broadcast half-way through the members
                if reg.lobby is None:
                    await asyncio.shield(_dispatch(reg, r, "", r.bot_attach(False, clock())))

    async def _lobby(ws: WebSocket, uid: str, sid: int) -> None:
        lobby.setdefault(uid, {})[sid] = ws
        presence.register(uid, sid, clock())
        for pending in knocks.drain(uid, clock()):  # an answer that arrived before this socket opened
            await _send(ws, pending)
        try:
            while True:
                try:
                    msg = json.loads(await ws.receive_text())
                except ValueError:
                    msg = None
                if not isinstance(msg, dict):
                    await _send(ws, p.Error(code="bad_message", message="expected a JSON object").model_dump())
                elif msg.get("type") == "ping" and isinstance(msg.get("t0"), (int, float)):
                    presence.touch(uid, sid, clock())
                    await _send(ws, p.Pong(t0=msg["t0"], serverTime=clock()).model_dump())
                else:
                    await _send(ws, p.Error(code="unsupported", message="lobby sockets only accept ping").model_dump())
        except WebSocketDisconnect:
            pass
        finally:
            presence.drop(uid, sid)
            lobby.get(uid, {}).pop(sid, None)
            if uid in lobby and not lobby[uid]:
                del lobby[uid]

    return app


def factory() -> FastAPI:
    """uvicorn --factory session.main:factory"""
    return create_app()
