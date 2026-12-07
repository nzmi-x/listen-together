"""FLAC container sniffing and STREAMINFO parsing.

A label of "flac" must only ever be attached to bytes that start with the
`fLaC` magic and carry a sane STREAMINFO block. ISO-BMFF (`ftyp`, as used by
AAC/ALAC in MP4) is detected explicitly and rejected.
"""
from __future__ import annotations

from dataclasses import dataclass

import httpx

PROBE_BYTES = 64 * 1024
MAGIC = b"fLaC"
_STREAMINFO_LEN = 34


@dataclass(frozen=True)
class StreamInfo:
    sample_rate: int
    bit_depth: int
    channels: int
    total_samples: int

    @property
    def duration_ms(self) -> int:
        return round(self.total_samples * 1000 / self.sample_rate) if self.sample_rate else 0


@dataclass(frozen=True)
class Verdict:
    ok: bool
    format: str  # "flac" | "mp4" | "mp3" | "ogg" | "unknown"
    info: StreamInfo | None = None


def sniff(data: bytes) -> str:
    """Return "flac", "mp4", "mp3", "ogg" or "unknown" from the first bytes of a file."""
    if data[:4] == MAGIC:
        return "flac"
    if data[4:8] == b"ftyp":
        return "mp4"
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "mp3"
    if data[:4] == b"OggS":
        return "ogg"
    return "unknown"


def parse_streaminfo(data: bytes) -> StreamInfo | None:
    """Parse the mandatory first metadata block. Never raises; None if not valid FLAC."""
    if len(data) < 8 + _STREAMINFO_LEN or data[:4] != MAGIC:
        return None
    if data[4] & 0x7F != 0 or int.from_bytes(data[5:8], "big") != _STREAMINFO_LEN:
        return None
    packed = int.from_bytes(data[18:26], "big")
    rate = packed >> 44
    channels = ((packed >> 41) & 0x7) + 1
    depth = ((packed >> 36) & 0x1F) + 1
    total = packed & ((1 << 36) - 1)
    if rate == 0 or depth < 4:
        return None
    return StreamInfo(rate, depth, channels, total)


async def verify(url: str, headers: dict[str, str] | None = None, *,
                 client: httpx.AsyncClient | None = None) -> Verdict:
    """Fetch the first 64 KB of `url` and decide whether it really is FLAC."""
    own = client is None
    http = client or httpx.AsyncClient(follow_redirects=True, timeout=20)
    try:
        req_headers = {**(headers or {}), "Range": f"bytes=0-{PROBE_BYTES - 1}"}
        buf = b""
        async with http.stream("GET", url, headers=req_headers) as r:
            if r.status_code not in (200, 206):
                return Verdict(False, "unknown")
            async for chunk in r.aiter_bytes():
                buf += chunk
                if len(buf) >= PROBE_BYTES:
                    break
        buf = buf[:PROBE_BYTES]
    except httpx.HTTPError:
        return Verdict(False, "unknown")
    finally:
        if own:
            await http.aclose()
    fmt = sniff(buf)
    if fmt != "flac":
        return Verdict(False, fmt)
    info = parse_streaminfo(buf)
    return Verdict(info is not None, "flac" if info else "unknown", info)


def quality_text(bit_depth: int, sample_rate: int) -> str | None:
    """"16-bit/44.1kHz" (one decimal) from a real depth and rate; None when either is unknown."""
    if not bit_depth or not sample_rate:
        return None
    return f"{bit_depth}-bit/{sample_rate / 1000:.1f}kHz"


def quality_fields(bit_depth: int, sample_rate: int) -> dict:
    """The textual fields a client needs to call a row lossless: format + audioQuality, derived from a known
    depth and rate. Empty when the quality is unknown: we never claim flac without it."""
    text = quality_text(bit_depth, sample_rate)
    return {"format": "flac", "audioQuality": text} if text else {}
