"""python -m dj"""
from __future__ import annotations

import logging
import sys

import discord

from .branding import APP_NAME, LOG_TAG
from .config import ConfigError, load


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format=f"%(levelname)s [{LOG_TAG}] %(name)s: %(message)s")
    try:
        cfg = load()
    except ConfigError as e:
        print(f"{APP_NAME}: configuration error: {e}", file=sys.stderr)
        return 2
    logging.getLogger(LOG_TAG).info("starting %s", cfg)  # Config's repr is redacted
    if not discord.opus.is_loaded():
        for name in ("libopus.so.0", "libopus.so", "opus"):
            try:
                discord.opus.load_opus(name)
                break
            except OSError:
                continue
    try:
        import davey  # noqa: F401  (DAVE / E2EE for voice is mandatory)
    except ImportError:
        print(f"{APP_NAME}: the `davey` package is required for Discord voice (DAVE)", file=sys.stderr)
        return 2
    from .bot import DJBot
    # log_handler=None: we configured logging; discord.py never logs the token.
    DJBot(cfg).run(cfg.token, log_handler=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
