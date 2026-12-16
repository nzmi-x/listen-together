from pathlib import Path

import httpx
import pytest

# Warmer retries back off in production; tests must not sleep real seconds per failed job.
import os as _os

_os.environ.setdefault("LISTEN_WARM_BACKOFF_S", "0")
_os.environ.setdefault("LISTEN_MATCH_GAP_S", "0")

FIX = Path(__file__).parent / "fixtures"


@pytest.fixture
def cd_flac() -> bytes:
    return (FIX / "cd_16_44k1.flac").read_bytes()


@pytest.fixture
def hires_flac() -> bytes:
    return (FIX / "hires_24_88k2.flac").read_bytes()


@pytest.fixture
def aac_mp4() -> bytes:
    return (FIX / "aac_320.m4a").read_bytes()


def range_transport(files: dict[str, bytes], seen: list | None = None) -> httpx.MockTransport:
    """Fake upstream: serves `files[path]` honouring a single Range header."""

    def handler(req: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(req)
        body = files.get(req.url.path)
        if body is None:
            return httpx.Response(404)
        rng = req.headers.get("range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a)
            end = min(int(b), len(body) - 1) if b else len(body) - 1
            return httpx.Response(
                206,
                content=body[start : end + 1],
                headers={"content-range": f"bytes {start}-{end}/{len(body)}",
                         "content-type": "application/octet-stream",
                         "accept-ranges": "bytes"},
            )
        return httpx.Response(200, content=body, headers={"content-type": "application/octet-stream",
                                                          "accept-ranges": "bytes"})

    return httpx.MockTransport(handler)
