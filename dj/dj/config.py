"""Environment configuration. Secrets never appear in repr/str/logs."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit

DEFAULT_SESSION_BASE = "https://listen.tinymong.dev"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    guild_id: int
    session_base: str
    origin_base: str = field(repr=False)  # contains the addon token
    channel_id: int | None = None
    bot_key: str | None = field(default=None, repr=False)  # LISTEN_BOT_KEY on the session service
    together_base: str | None = None  # Melo Together server; set = follow Together rooms instead of SESSION_BASE

    def __repr__(self) -> str:  # explicit: nothing secret, even if a field's repr is changed later
        host = urlsplit(self.origin_base).netloc
        return (f"Config(guild_id={self.guild_id}, session_base={self.session_base!r}, "
                f"origin_host={host!r}, channel_id={self.channel_id}, token=<redacted>, "
                f"bot_key={'<redacted>' if self.bot_key else None}, together_base={self.together_base!r})")

    __str__ = __repr__


def _int(env, name: str, required: bool) -> int | None:
    raw = (env.get(name) or "").strip()
    if not raw:
        if required:
            raise ConfigError(f"{name} is required")
        return None
    if not re.fullmatch(r"\d{5,25}", raw):
        raise ConfigError(f"{name} must be a Discord snowflake (digits only)")
    return int(raw)


def _base(env, name: str, default: str | None, required: bool = True) -> str | None:
    raw = (env.get(name) or default or "").strip().rstrip("/")
    if not raw:
        if not required:
            return None
        raise ConfigError(f"{name} is required")
    u = urlsplit(raw)
    if u.scheme not in ("http", "https") or not u.netloc:
        raise ConfigError(f"{name} must be an http(s) URL")
    return raw


def load(env=None) -> Config:
    env = os.environ if env is None else env
    token = (env.get("DISCORD_TOKEN") or "").strip()
    if not token:
        raise ConfigError("DISCORD_TOKEN is required")
    return Config(
        token=token,
        guild_id=_int(env, "GUILD_ID", True),
        session_base=_base(env, "SESSION_BASE", DEFAULT_SESSION_BASE),
        origin_base=_base(env, "ORIGIN_BASE", None),
        channel_id=_int(env, "CHANNEL_ID", False),
        bot_key=(env.get("BOT_KEY") or "").strip() or None,
        together_base=_base(env, "TOGETHER_BASE", None, required=False),
    )
