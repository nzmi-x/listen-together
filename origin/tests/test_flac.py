import pytest

from origin import flac
from tests.conftest import range_transport
import httpx


def test_cd_flac_accepted(cd_flac):
    info = flac.parse_streaminfo(cd_flac[: 64 * 1024])
    assert (info.sample_rate, info.bit_depth, info.channels) == (44100, 16, 2)
    assert info.duration_ms > 0


def test_hires_flac_accepted(hires_flac):
    info = flac.parse_streaminfo(hires_flac[: 64 * 1024])
    assert (info.sample_rate, info.bit_depth, info.channels) == (88200, 24, 2)
    assert info.duration_ms > 0


def test_aac_mp4_rejected(aac_mp4):
    assert flac.sniff(aac_mp4) == "mp4"
    assert flac.parse_streaminfo(aac_mp4) is None


@pytest.mark.parametrize("n", [0, 1, 3, 4, 5, 8, 20, 30, 41])
def test_truncated_streaminfo_does_not_crash(cd_flac, n):
    assert flac.parse_streaminfo(cd_flac[:n]) is None


def test_garbage_and_corrupt_header_do_not_crash(cd_flac):
    assert flac.parse_streaminfo(b"\x00" * 100) is None
    assert flac.parse_streaminfo(b"fLaC" + b"\xff" * 60) is None  # first block not STREAMINFO-sized
    zero_rate = bytearray(cd_flac[:64])
    zero_rate[18:21] = b"\x00\x00\x00"
    assert flac.parse_streaminfo(bytes(zero_rate)) is None


def test_sniff():
    assert flac.sniff(b"fLaC\x00") == "flac"
    assert flac.sniff(b"\x00\x00\x00\x1cftypisom") == "mp4"
    assert flac.sniff(b"\x00\x00\x00\x1cftypM4A ") == "mp4"
    assert flac.sniff(b"ID3\x03") == "mp3"
    assert flac.sniff(b"OggS\x00") == "ogg" and flac.sniff(b"\x00\x00\x00\x00") == "unknown"


async def _verify(body: bytes):
    seen = []
    async with httpx.AsyncClient(transport=range_transport({"/t": body}, seen)) as c:
        res = await flac.verify("http://up/t", {"X-A": "1"}, client=c)
    return res, seen


async def test_verify_flac(hires_flac):
    res, seen = await _verify(hires_flac)
    assert res.ok and res.format == "flac"
    assert (res.info.sample_rate, res.info.bit_depth) == (88200, 24)
    assert seen[0].headers["range"] == "bytes=0-65535"
    assert seen[0].headers["x-a"] == "1"


async def test_verify_rejects_mp4(aac_mp4):
    res, _ = await _verify(aac_mp4)
    assert not res.ok and res.format == "mp4" and res.info is None


async def test_verify_unreachable():
    async with httpx.AsyncClient(transport=range_transport({})) as c:
        res = await flac.verify("http://up/missing", {}, client=c)
    assert not res.ok and res.format == "unknown"
