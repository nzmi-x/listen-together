"""Pure room state machine. No I/O, no clock: every call is handed `now_ms`.

Timeline model (same math both renderers use):
    position(now) = anchor_pos_ms + (now - anchor_at_ms)   while playing
                  = anchor_pos_ms                           while paused
Snapshots and `timeline` events expose the *anchors* (positionMs, at), not a
position sampled at send time, so a reconnect receives the identical timeline.

`apply` returns a list of events `(target, message_dict)` with target one of
"all", "others" (every member but the sender), "sender". Failures are `error` events, never exceptions.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import logging

from pydantic import ValidationError

from . import protocol as p

log = logging.getLogger("session")
MAX_QUEUE = 500
MAX_MEMBERS = 50
ADVANCE_EARLY_MS = 250  # hand over this long before the end so renderers never run off the track

Event = tuple[str, dict]
CHANNELS_REQUEST = {"type": "bot.channels.request"}
BOT_IDLE = {"connected": False, "following": False, "volume": 80, "muted": False, "channelId": None,
            "channelName": None, "channels": [], "room": None, "reason": None}


def bot_view(code: str, g: dict | None) -> dict | None:
    """What room `code` should show for the process-wide (lobby) bot state `g`, or None if no bot ever attached.

    The bot follows one room at a time. That room sees the real state; every other room sees it idle, with
    reason "elsewhere" and the code of the room the bot is in, so the app can say "bot is in room ABC123"."""
    if g is None:
        return None
    base = {"volume": g["volume"], "muted": g["muted"]}
    off = {"connected": False, "following": False, "channelId": None, "channelName": None}
    if not g.get("attached"):
        return {**base, **off, "channels": [], "room": None, "reason": None}
    if g.get("room") == code:
        return {**base, "connected": g["connected"], "following": g["following"], "channelId": g["channelId"],
                "channelName": g["channelName"], "channels": g["channels"], "room": code, "reason": None}
    if g.get("room"):
        return {**base, **off, "channels": g["channels"], "room": g["room"], "reason": "elsewhere"}
    return {**base, "connected": g["connected"], "following": False, "channelId": g["channelId"],
            "channelName": g["channelName"], "channels": g["channels"], "room": None, "reason": None}


@dataclass
class Member:
    id: str
    name: str


@dataclass
class Room:
    code: str = ""
    name: str = ""  # room label: the display name of whoever opened it (first joiner)
    queue: list[p.TrackRef] = field(default_factory=list)
    index: int = 0
    playing: bool = False
    anchor_pos_ms: int = 0
    anchor_at_ms: int = 0
    host_id: str | None = None
    members: list[Member] = field(default_factory=list)  # join order: earliest first
    bot: dict | None = None  # {connected (in voice), following, volume, muted}; None until a renderer first attaches
    fresh: set[str] = field(default_factory=set)  # members sent their join snapshot whose first hello is still due
    bot_attached: bool = False  # a bot renderer socket is connected to this room right now
    policy: str | None = None  # a permanent room's entry policy, mirrored from the owner record; None otherwise
    bot_lobby: bool = False  # the process-wide lobby bot is connected: it can be commanded from any room

    # ---- reads -------------------------------------------------------------
    def current_track(self) -> p.TrackRef | None:
        return self.queue[self.index] if 0 <= self.index < len(self.queue) else None

    def current_position(self, now_ms: int) -> int:
        pos = self.anchor_pos_ms + (now_ms - self.anchor_at_ms) if self.playing else self.anchor_pos_ms
        pos = max(pos, 0)
        t = self.current_track()
        if t is not None and t.durationMs:
            pos = min(pos, t.durationMs)
        return pos

    def snapshot(self, now_ms: int, viewer: str | None = None) -> dict:
        s = p.State(
            queue=self.queue, index=self.index, playing=self.playing,
            positionMs=self.anchor_pos_ms, at=self.anchor_at_ms, serverTime=now_ms,
            hostId=self.host_id, members=[p.Member(id=m.id, name=m.name) for m in self.members],
            you=viewer, name=self.name or None, hostName=self._host_name(), bot=self.bot, policy=self.policy,
        ).model_dump()
        if s["policy"] is None:
            del s["policy"]  # only a user's permanent room carries one: other rooms keep their exact legacy shape
        return s

    def _host_name(self) -> str | None:
        return next((m.name for m in self.members if m.id == self.host_id), None)

    def has_member(self, mid: str) -> bool:
        return any(m.id == mid for m in self.members)

    # ---- helpers -----------------------------------------------------------
    def _timeline(self) -> Event:
        return "all", p.Timeline(playing=self.playing, positionMs=self.anchor_pos_ms, at=self.anchor_at_ms).model_dump()

    def _start(self, index: int, now_ms: int) -> Event:
        self.index, self.playing = index, True
        self.anchor_pos_ms, self.anchor_at_ms = 0, now_ms
        return "all", p.Track(track=self.queue[index], index=index, at=now_ms).model_dump()

    def _stop(self, now_ms: int) -> None:
        self.playing, self.anchor_pos_ms, self.anchor_at_ms = False, 0, now_ms

    def _state_to_all(self, now_ms: int) -> Event:
        return "all", self.snapshot(now_ms)

    @staticmethod
    def _err(code: str, message: str, reason: str | None = None) -> Event:
        return "sender", p.Error(code=code, message=message, reason=reason).model_dump(exclude_none=True)

    # ---- the one mutator ----------------------------------------------------
    def apply(self, msg: dict | p.BaseModel, now_ms: int, sender: str = "") -> list[Event]:
        if isinstance(msg, dict) and msg.get("type") in ("join", "leave"):
            return self._join(msg, sender, now_ms) if msg["type"] == "join" else self._leave(sender, now_ms)
        try:
            m = p.client_message.validate_python(msg) if isinstance(msg, dict) else msg
        except ValidationError as e:
            for err in e.errors():
                if err["loc"] and err["loc"][-1] == "key":  # diagnosable from the journal; never a token
                    log.info("reject frame room=%s type=%s bad key=%r", self.code,
                             msg.get("type") if isinstance(msg, dict) else "?", str(err.get("input"))[:60])
            return [self._err("bad_message", e.errors()[0]["msg"])]
        if not self.has_member(sender):
            return [self._err("not_member", "join the room first")]

        t = m.type
        if t == "hello":
            return self._hello(m, sender, now_ms)
        if t == "ping":
            return [("sender", p.Pong(t0=m.t0, serverTime=now_ms).model_dump())]
        if t == "claimHost":
            return self._claim(sender, now_ms)
        if t in p.DEFERRED:
            return [self._err("unsupported", f"{t} is not available in this server version")]
        if sender != self.host_id:
            return [self._err("not_host", "only the host can control playback and the queue")]
        if t in p.BOT_COMMANDS:
            if not (self.bot_attached or self.bot_lobby):
                return [self._err("no_bot", "no bot is connected")]
            if t in ("bot.stop", "bot.volume", "bot.mute") and self.bot and self.bot.get("reason") == "elsewhere":
                return [self._err("bot_elsewhere", "the bot is in another room; start it here first", reason="elsewhere")]
            # state changes only when the bot answers (bot.state / bot.channels); bot.refresh is a channel-list request
            return [("bot", CHANNELS_REQUEST if t == "bot.refresh" else m.model_dump(exclude_unset=True))]

        if t == "queue.add":
            if len(self.queue) + len(m.tracks) > MAX_QUEUE:
                return [self._err("queue_full", f"queue is limited to {MAX_QUEUE} tracks")]
            self.queue.extend(m.tracks)
            return [("all", p.Queue(queue=self.queue, index=self.index).model_dump())]
        if t == "queue.remove":
            return self._remove(m.index, now_ms)
        if t == "play":
            if not 0 <= m.index < len(self.queue):
                return [self._err("bad_index", "index out of range")]
            return [self._start(m.index, now_ms)]
        if t == "skip":
            if not self.queue:
                return [self._err("empty_queue", "nothing to skip")]
            if self.index + 1 < len(self.queue):
                return [self._start(self.index + 1, now_ms)]
            self._stop(now_ms)  # ran off the end: stop on the last track
            return [self._timeline()]
        if self.current_track() is None:
            return [self._err("empty_queue", "queue is empty")]
        if t == "pause":
            if self.playing:
                self.anchor_pos_ms, self.anchor_at_ms = self.current_position(now_ms), now_ms
                self.playing = False
            return [self._timeline()]
        if t == "resume":
            if not self.playing:
                self.anchor_at_ms, self.playing = now_ms, True
            return [self._timeline()]
        if t == "seek":
            dur = self.current_track().durationMs
            self.anchor_pos_ms = min(m.positionMs, dur) if dur else m.positionMs
            self.anchor_at_ms = now_ms
            return [self._timeline()]
        return [self._err("unsupported", f"unknown message {t}")]

    # ---- bot renderer -------------------------------------------------------
    def bot_attach(self, attached: bool, now_ms: int) -> list[Event]:
        """The renderer socket attached/detached. `bot.connected` (in voice) is the bot's own report, so attaching
        leaves it as it was and asks for the channel list; a detached bot is not in voice, not following and has no
        channel list to offer. Volume/mute are kept."""
        prev = self.bot or dict(BOT_IDLE)
        self.bot_attached = attached
        if attached:
            self.bot = prev
            return [("members", self.snapshot(now_ms)), ("bot", dict(CHANNELS_REQUEST))]
        self.bot = {**prev, "connected": False, "following": False, "channelId": None, "channelName": None,
                    "channels": [], "room": None}
        return [("members", self.snapshot(now_ms))]

    def bot_report(self, msg: p.BotState, now_ms: int) -> list[Event]:
        """The bot said what it is doing; store it (the channel list is kept) and tell every member."""
        self.bot = {**(self.bot or BOT_IDLE), "connected": msg.connected, "following": msg.following,
                    "volume": msg.volume, "muted": msg.muted, "channelId": msg.channelId,
                    "channelName": msg.channelName, "room": self.code if msg.following else None, "reason": None}
        return [("members", self.snapshot(now_ms))]

    def set_bot_view(self, view: dict | None, lobby: bool, now_ms: int) -> list[Event]:
        """Apply the lobby bot's state as seen from this room; a state broadcast only if something changed."""
        changed = view != self.bot or lobby != self.bot_lobby
        self.bot, self.bot_lobby = view, lobby
        return [("members", self.snapshot(now_ms))] if changed else []

    def bot_channels(self, msg: p.BotChannels, now_ms: int) -> list[Event]:
        """Replace the stored channel list with the one the bot just reported."""
        self.bot = {**(self.bot or BOT_IDLE), "channels": [c.model_dump() for c in msg.channels]}
        return [("members", self.snapshot(now_ms))]

    # ---- clock-driven auto-advance ------------------------------------------
    def maybe_advance(self, now_ms: int) -> list[Event]:
        """Move on when the playing track is within ADVANCE_EARLY_MS of its end. Pure: no I/O, no sleeping.

        Idempotent: advancing re-anchors to (0, now), so a second call at the same instant sees position 0 and
        emits nothing. The last track ends the queue: stop frozen at the end (positionMs == durationMs).
        Tracks with no/zero duration never advance (their end is unknown); a paused room never advances."""
        t = self.current_track()
        if not self.playing or t is None or not t.durationMs:
            return []
        raw = self.anchor_pos_ms + (now_ms - self.anchor_at_ms)  # unclamped, unlike current_position
        if raw < t.durationMs - ADVANCE_EARLY_MS:
            return []
        if self.index + 1 < len(self.queue):
            return [self._start(self.index + 1, now_ms)]
        self.playing, self.anchor_pos_ms, self.anchor_at_ms = False, t.durationMs, now_ms
        return [self._timeline()]

    # ---- membership ---------------------------------------------------------
    def _join(self, msg: dict, sender: str, now_ms: int) -> list[Event]:
        name = str(msg.get("name", "")).strip()[:32] or "guest"
        if self.has_member(sender):  # rejoin keeps seat, host role and order
            for mem in self.members:
                if mem.id == sender:
                    mem.name = name
        else:
            if len(self.members) >= MAX_MEMBERS:
                return [self._err("room_full", "room is full")]
            self.members.append(Member(sender, name))
        if self.host_id is None or not self.has_member(self.host_id):
            self.host_id = sender
        if not self.name:
            self.name = name
        # The joiner gets its snapshot right away (a client that never says hello must not hang) and so do the
        # others; the joiner's first `hello` is then a no-op, so everyone sees exactly one state per change.
        # One event, one state per recipient: the dispatcher sets `you` for each receiver.
        self.fresh.add(sender)
        return [("all", self.snapshot(now_ms))]

    def _leave(self, sender: str, now_ms: int) -> list[Event]:
        if not self.has_member(sender):
            return []
        self.members = [m for m in self.members if m.id != sender]
        self.fresh.discard(sender)
        if self.host_id == sender:
            self.host_id = self.members[0].id if self.members else None
        if not self.members and self.playing:  # nobody listening: freeze, queue survives
            self.anchor_pos_ms, self.anchor_at_ms, self.playing = self.current_position(now_ms), now_ms, False
        return [self._state_to_all(now_ms)] if self.members else []

    def _hello(self, m: p.Hello, sender: str, now_ms: int) -> list[Event]:
        out: list[Event] = []
        name = m.name.strip()[:32]
        renamed = False
        for mem in self.members:
            if mem.id == sender and name and name != mem.name:
                mem.name, renamed = name, True
                out.append(("others", self.snapshot(now_ms)))
        first = sender in self.fresh
        self.fresh.discard(sender)
        if first and not renamed:  # the join snapshot already answered this hello
            return []
        return [("sender", self.snapshot(now_ms, viewer=sender)), *out]

    def _claim(self, sender: str, now_ms: int) -> list[Event]:
        if self.host_id is not None and self.has_member(self.host_id):
            return [self._err("host_present", "room already has a host")]
        self.host_id = sender
        return [self._state_to_all(now_ms)]

    def _remove(self, index: int, now_ms: int) -> list[Event]:
        if not 0 <= index < len(self.queue):
            return [self._err("bad_index", "index out of range")]
        del self.queue[index]
        before = self.index
        extra: list[Event] = []
        if index < self.index:
            self.index -= 1
        elif index == self.index:  # removed the current track
            moved = self.playing or self.anchor_pos_ms != 0  # does anyone's timeline change?
            if self.index < len(self.queue):
                if self.playing:
                    extra.append(self._start(self.index, now_ms))
                else:
                    self.anchor_pos_ms, self.anchor_at_ms = 0, now_ms
                    if moved:
                        extra.append(self._timeline())
            else:
                self.index = max(len(self.queue) - 1, 0)
                self._stop(now_ms)
                if moved:
                    extra.append(self._timeline())
        out: list[Event] = [("all", p.Queue(queue=self.queue, index=self.index).model_dump()), *extra]
        if self.index != before:  # the current index moved: one authoritative state so no phone keeps the old one
            out.append(self._state_to_all(now_ms))
        return out
