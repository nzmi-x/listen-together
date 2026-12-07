"""Wire protocol v1: pydantic models for every message in the session plan.

Field names match the plan verbatim (camelCase on the wire), except TrackRef, which
dropped addonBase/addonTrackId (the origin resolves by key). `TrackRef.key` is
the Phase 0 origin key, "<provider>:<id>" (e.g. "qobuz:9140031", "mono:1540...").
"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

KEY_PATTERN = r"^[A-Za-z0-9_.-]+:[^\s]+$"


class _M(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TrackRef(BaseModel):
    """Canonical track object; stored verbatim, so unknown extra fields are kept.

    `key` is the whole reference: the origin owns resolution, so no addon fields.
    """
    model_config = ConfigDict(extra="allow")

    key: str = Field(pattern=KEY_PATTERN, max_length=256)
    durationMs: int | None = Field(default=None, ge=0)
    title: str | None = Field(default=None, max_length=512)
    artist: str | None = Field(default=None, max_length=512)
    album: str | None = Field(default=None, max_length=512)
    isrc: str | None = None
    cover: str | None = None

    @field_validator("key")
    @classmethod
    def _lower_scheme(cls, v: str) -> str:
        """Store the scheme lowercased and the rest untouched, so lookups are stable."""
        scheme, sep, rest = v.partition(":")
        return scheme.lower() + sep + rest


# ---- client -> server -------------------------------------------------------
class Hello(_M):
    type: Literal["hello"]
    name: str = Field(default="", max_length=64)


class QueueAdd(_M):
    type: Literal["queue.add"]
    tracks: list[TrackRef] = Field(max_length=100)


class QueueRemove(_M):
    type: Literal["queue.remove"]
    index: int


class Play(_M):
    type: Literal["play"]
    index: int


class Pause(_M):
    type: Literal["pause"]


class Resume(_M):
    type: Literal["resume"]


class Seek(_M):
    type: Literal["seek"]
    positionMs: int = Field(ge=0)


class Skip(_M):
    type: Literal["skip"]


class Ping(_M):
    type: Literal["ping"]
    t0: float


class ClaimHost(_M):
    type: Literal["claimHost"]


class BotJoin(_M):
    type: Literal["bot.join"]
    guildId: str
    channelId: str


class BotLeave(_M):
    type: Literal["bot.leave"]


class BotStart(_M):
    """Host: the bot joins voice and follows this room. Forwarded to the renderer verbatim; `channelId` picks the
    voice channel, otherwise the bot uses its configured CHANNEL_ID."""
    type: Literal["bot.start"]
    channelId: str | None = Field(default=None, max_length=32)


class BotRefresh(_M):
    """Host: ask the bot to report its voice channels again (forwarded as `bot.channels.request`)."""
    type: Literal["bot.refresh"]


class BotStop(_M):
    type: Literal["bot.stop"]


class BotVolume(_M):
    type: Literal["bot.volume"]
    percent: int = Field(ge=0, le=100)


class BotMute(_M):
    type: Literal["bot.mute"]
    muted: bool


class BotState(_M):
    """Renderer -> server only (never accepted from a normal client): what the bot is doing right now."""
    type: Literal["bot.state"]
    connected: bool
    following: bool
    volume: int = Field(ge=0, le=100)
    muted: bool
    channelId: str | None = Field(default=None, max_length=32)      # voice channel the bot is in (null: not connected)
    channelName: str | None = Field(default=None, max_length=128)
    room: str | None = Field(default=None, max_length=16)           # room the bot follows (lobby bot); null: none


class BotChannel(_M):
    id: str = Field(max_length=32)
    name: str = Field(max_length=128)
    members: int = Field(ge=0)
    joinable: bool


class BotChannels(_M):
    """Renderer -> server only: the guild voice channels the bot can see."""
    type: Literal["bot.channels"]
    channels: list[BotChannel] = Field(max_length=200)


class BotError(_M):
    """Renderer -> server only: a command could not be carried out; relayed to the host as an `error`."""
    type: Literal["error"]
    code: str = Field(max_length=64)
    message: str = Field(max_length=256)
    room: str | None = Field(default=None, max_length=16)  # the room whose host issued the command (lobby bot)


class BotMuteMusic(_M):
    type: Literal["bot.muteMusic"]
    muted: bool


class LinkDiscord(_M):
    type: Literal["link.discord"]
    code: str


class KnockAnswer(_M):
    """Host's reply to a `knock` event. allow+once admits without touching the stored policy;
    allow without once also sets that friend's policy to "always"."""
    type: Literal["knockAnswer"]
    to: str
    allow: bool
    once: bool = False


ClientMessage = Annotated[
    Hello | QueueAdd | QueueRemove | Play | Pause | Resume | Seek | Skip | Ping | ClaimHost
    | BotStart | BotStop | BotVolume | BotMute | BotRefresh | BotJoin | BotLeave | BotMuteMusic | LinkDiscord | KnockAnswer,
    Field(discriminator="type"),
]
client_message = TypeAdapter(ClientMessage)

# Messages accepted by the protocol but implemented in later phases (pairing, old bot join/leave).
DEFERRED = {"bot.join", "bot.leave", "bot.muteMusic", "link.discord"}
# Host-only commands forwarded to the bot renderer socket.
BOT_COMMANDS = {"bot.start", "bot.stop", "bot.volume", "bot.mute", "bot.refresh"}


# ---- server -> client -------------------------------------------------------
class Member(_M):
    id: str
    name: str


renderer_message = TypeAdapter(Annotated[BotState | BotChannels | BotError, Field(discriminator="type")])


class BotInfo(_M):
    connected: bool           # in a voice channel
    following: bool
    volume: int = Field(ge=0, le=100)
    muted: bool
    channelId: str | None = None
    channelName: str | None = None
    channels: list[BotChannel] = Field(default_factory=list)  # what the bot last reported; [] when none
    room: str | None = None    # room code the bot is following (may be another room than this one)
    reason: str | None = None  # "elsewhere": the bot is following the room named in `room`, not this one


class State(_M):
    type: Literal["state"] = "state"
    queue: list[TrackRef]
    index: int
    playing: bool
    positionMs: int
    at: int
    serverTime: int
    hostId: str | None
    members: list[Member]
    you: str | None = None  # the receiver's own member id (opaque, server-assigned: "m_<hex>")
    # `seat` (the reconnect credential, "s_<token>") is added by the dispatcher to the joining member's own first
    # state only; it is never part of a broadcast. Present it as `seat=` on the next /ws to keep the member and host.
    name: str | None = None      # room label: display name of whoever opened the room
    hostName: str | None = None  # display name of the current host
    bot: BotInfo | None = None   # renderer state; null until a bot has ever attached to this room
    policy: Literal["public", "ask", "private"] | None = None  # a user's permanent room: its entry policy (public|ask|private); null for other rooms


class Track(_M):
    type: Literal["track"] = "track"
    track: TrackRef
    index: int
    at: int


class Timeline(_M):
    type: Literal["timeline"] = "timeline"
    playing: bool
    positionMs: int
    at: int


class Queue(_M):
    type: Literal["queue"] = "queue"
    queue: list[TrackRef]
    index: int | None = None  # the room's current index AFTER this change: clients take it from here


class Pong(_M):
    type: Literal["pong"] = "pong"
    t0: float
    serverTime: int


class Error(_M):
    type: Literal["error"] = "error"
    code: str
    message: str
    reason: str | None = None  # machine-readable cause, e.g. "elsewhere"; `message` is human text and never carries a room code


# ---- friends / knock (Phase 6) ----------------------------------------------------
Policy = Literal["always", "ask", "never"]
RoomPolicy = Literal["public", "ask", "private"]  # a user's own room: visibility + default entry rule


class UserRef(_M):
    userId: str
    name: str


class Knock(_M):
    """To the host: `{"type":"knock","from":{"userId","name"}}`. Dump with by_alias=True."""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    type: Literal["knock"] = "knock"
    from_: UserRef = Field(alias="from")


class KnockResult(_M):
    """To the knocker. Dump with exclude_none=True so a denial carries no `token` key."""
    type: Literal["knockResult"] = "knockResult"
    status: Literal["admitted", "denied"]
    token: str | None = None
