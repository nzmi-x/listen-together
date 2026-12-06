"""ffmpeg argument builder: one pure function so every (re)start is testable."""
from __future__ import annotations

import re

SAMPLE_RATE = 48000
CHANNELS = 2
FRAME_MS = 20
FRAME_BYTES = SAMPLE_RATE * FRAME_MS // 1000 * CHANNELS * 2  # 3840: s16le stereo, 20 ms
_HDR_NAME = re.compile(r"^[A-Za-z0-9-]+$")


def header_blob(headers: dict[str, str] | None) -> str:
    """`Name: value\\r\\n` lines for -headers. Invalid names and CR/LF in values are dropped, not escaped."""
    out = []
    for k, v in (headers or {}).items():
        v = str(v)
        if _HDR_NAME.match(str(k)) and "\r" not in v and "\n" not in v:
            out.append(f"{k}: {v}\r\n")
    return "".join(out)


def seconds(ms: int) -> str:
    return f"{max(ms, 0) / 1000:.3f}".rstrip("0").rstrip(".")


def build_args(url: str, headers: dict[str, str] | None = None, start_ms: int = 0, *, ffmpeg: str = "ffmpeg",
               seek: str = "output") -> list[str]:
    """Decode `url` to 48 kHz stereo s16le on stdout, starting at `start_ms`.

    No `-re`: pacing comes from backpressure (bounded ring buffer + the Discord reader taking one 20 ms
    frame at a time), so ffmpeg runs ahead and blocks when the buffer is full.

    `seek="output"` (default) puts `-ss` AFTER `-i`: ffmpeg reads from the start and discards up to the
    position. That is slower on deep seeks but works on every server. `seek="input"` puts `-ss` before
    `-i` (HTTP Range seek, fast) but some servers, e.g. the signed Qobuz stream, make ffmpeg emit zero bytes
    with no error, so it is only ever used as a time-boxed first attempt (see follower).
    `-ss` is omitted at 0. Only http(s) may be opened (protocol whitelist): the URL comes from the network.
    """
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("only http(s) URLs are allowed")
    if seek not in ("output", "input"):
        raise ValueError("seek must be 'output' or 'input'")
    args = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-protocol_whitelist", "http,https,tcp,tls,crypto",
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
    if blob := header_blob(headers):
        args += ["-headers", blob]
    ss = ["-ss", seconds(start_ms)] if start_ms > 0 else []
    if seek == "input":
        args += ss
    args += ["-i", url]
    if seek == "output":
        args += ss
    args += ["-vn", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "pipe:1"]
    return args
