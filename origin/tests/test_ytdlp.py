"""yt-dlp last resort for YouTube Music keys: offline, injected runner, never a subprocess or network."""
import asyncio
import logging

import httpx
import pytest
from fastapi.testclient import TestClient

from origin.app import create_app
from origin.resolver import NoProvider, Resolver
from origin.ytdlp import UA, YtDlpProvider, audio_format, video_id
from tests.conftest import range_transport
from tests.test_fallback import Stub, trk

VID = "hX9S94XsySk"
KEY = f"ytm:track:{VID}"
GV = f"https://rr1---sn-abc.googlevideo.com/videoplayback?expire=1&id={VID}&mime=audio%2Fwebm&sig=SECRET"


class FakeRunner:
    """Records every argv; answers with `result` (rc, stdout, stderr) or raises `error`."""

    def __init__(self, result=(0, GV + "\n", ""), error=None, delay=0.0):
        self.result, self.error, self.delay = result, error, delay
        self.calls: list[list[str]] = []

    async def __call__(self, argv, timeout):
        self.calls.append(argv)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def ytdlp(runner=None, clock=None):
    return YtDlpProvider(bin="/opt/yt-dlp", runner=runner or FakeRunner(), clock=clock or Clock())


def lossless_pair():
    q = Stub("qobuz", [trk("qobuz", "1")], dead={"*"})
    m = Stub("mono", [trk("mono", "m1")], dead={"*"})
    return q, m


# ---- key parsing -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("key,want", [
    (f"ytm:track:{VID}", VID), (f"ytm:{VID}", VID), ("ytm:track:short", None), (f"ytm:track:{VID}x", None),
    ("ytm:track:hX9S94Xs/Sk", None), (f"yt:{VID}", None), (f"qobuz:{VID}", None), ("ytm:track:", None)])
def test_video_id(key, want):
    assert video_id(key) == want


def test_audio_format_from_mime_param():
    assert audio_format(GV) == "webm"
    assert audio_format(GV.replace("audio%2Fwebm", "audio%2Fmp4")) == "mp4"
    assert audio_format("https://x/y") == "unknown"


# ---- provider ----------------------------------------------------------------------------------------------------

async def test_resolves_with_url_ua_and_exact_command():
    run = FakeRunner()
    r = await ytdlp(run).resolve_key(KEY)
    assert r.url == GV and r.headers == {"User-Agent": UA} and r.provider == "ytdlp" and r.key == KEY
    assert run.calls == [["/opt/yt-dlp", "-q", "--no-warnings", "--no-playlist", "-f", "bestaudio", "-g",
                          f"https://music.youtube.com/watch?v={VID}"]]


@pytest.mark.parametrize("key", ["ytm:track:nope", "ytm:track:hX9S94XsySk;rm", "qobuz:1", f"ytm:album:{VID}"])
async def test_invalid_id_rejected_without_running_ytdlp(key):
    run = FakeRunner()
    with pytest.raises(NoProvider) as e:
        await ytdlp(run).resolve_key(key)
    assert run.calls == [] and e.value.tried[0]["provider"] == "ytdlp"


async def test_nonzero_exit_is_no_provider_with_stderr_tail():
    err = "x" * 1000 + "\nERROR: [youtube] hX9S94XsySk: Video unavailable\n"
    with pytest.raises(NoProvider) as e:
        await ytdlp(FakeRunner(result=(1, "", err))).resolve_key(KEY)
    reason = e.value.tried[-1]["error"]
    assert reason.startswith("yt-dlp exit 1: ") and reason.endswith("Video unavailable") and len(reason) < 400


async def test_timeout_is_no_provider():
    with pytest.raises(NoProvider) as e:
        await ytdlp(FakeRunner(error=TimeoutError())).resolve_key(KEY)
    assert "timed out" in e.value.tried[-1]["error"]


async def test_no_url_in_output_is_no_provider():
    with pytest.raises(NoProvider) as e:
        await ytdlp(FakeRunner(result=(0, "\n", ""))).resolve_key(KEY)
    assert "no URL" in e.value.tried[-1]["error"]


async def test_missing_binary_is_unavailable_not_a_crash(tmp_path):
    p = YtDlpProvider(bin=str(tmp_path / "no-such-yt-dlp"))  # default runner: refuses before spawning anything
    with pytest.raises(NoProvider) as e:
        await p.resolve_key(KEY)
    assert e.value.tried[-1]["error"] == "yt-dlp unavailable"


async def test_non_executable_binary_is_unavailable(tmp_path):
    f = tmp_path / "yt-dlp"
    f.write_text("#!/bin/sh\n")
    f.chmod(0o644)
    with pytest.raises(NoProvider) as e:
        await YtDlpProvider(bin=str(f)).resolve_key(KEY)
    assert e.value.tried[-1]["error"] == "yt-dlp unavailable"


def test_bin_from_env(monkeypatch):
    monkeypatch.setenv("YTDLP_BIN", "/srv/bin/yt-dlp")
    assert YtDlpProvider().bin == "/srv/bin/yt-dlp"
    monkeypatch.delenv("YTDLP_BIN")
    assert YtDlpProvider().bin.endswith("/.local/bin/yt-dlp") and not YtDlpProvider().bin.startswith("~")


async def test_url_cache_hit_does_not_rerun_and_expires_after_30_min():
    run, clock = FakeRunner(), Clock()
    p = ytdlp(run, clock)
    await p.resolve_key(KEY)
    clock.t += 29 * 60
    assert (await p.resolve_key(f"ytm:{VID}")).url == GV  # same video id, other key form: still a hit
    assert len(run.calls) == 1
    clock.t += 2 * 60
    await p.resolve_key(KEY)
    assert len(run.calls) == 2


async def test_failures_are_not_cached():
    run = FakeRunner(result=(1, "", "boom"))
    p = ytdlp(run)
    for _ in range(2):
        with pytest.raises(NoProvider):
            await p.resolve_key(KEY)
    assert len(run.calls) == 2


async def test_concurrent_resolves_of_one_id_share_one_run():
    run = FakeRunner(delay=0.01)
    p = ytdlp(run)
    a, b = await asyncio.gather(p.resolve_key(KEY), p.resolve_key(KEY))
    assert a.url == b.url == GV and len(run.calls) == 1


async def test_one_info_log_line_with_key_ms_and_host_only(caplog):
    caplog.set_level(logging.INFO, logger="origin.ytdlp")
    await ytdlp().resolve_key(KEY)
    lines = [r.getMessage() for r in caplog.records if r.name == "origin.ytdlp"]
    assert len(lines) == 1
    assert KEY in lines[0] and "ms=" in lines[0] and "host=rr1---sn-abc.googlevideo.com" in lines[0]
    assert "videoplayback" not in lines[0] and "SECRET" not in lines[0]


# ---- resolver ordering -------------------------------------------------------------------------------------------

async def test_ytm_key_resolves_through_the_fallback_after_lossless_fails():
    q, m = lossless_pair()
    run = FakeRunner()
    r = Resolver([q, m], lossy=ytdlp(run))
    got = await r.resolve(KEY, hint=trk("ytm", f"track:{VID}"), allow_lossy=True)
    assert got.url == GV and got.headers == {"User-Agent": UA} and got.provider == "ytdlp"
    assert q.queries and m.queries  # the lossless chain was tried first
    assert len(run.calls) == 1


async def test_lossless_success_never_invokes_the_fallback():
    q = Stub("qobuz", [trk("qobuz", "1")], dead={"*"})
    m = Stub("mono", [trk("mono", "m1")])  # mono can serve the recording
    run = FakeRunner()
    r = Resolver([q, m], lossy=ytdlp(run))
    got = await r.resolve(KEY, hint=trk("ytm", f"track:{VID}"), allow_lossy=True)
    assert got.provider == "mono" and run.calls == []


async def test_fallback_is_not_consulted_without_allow_lossy():
    q, m = lossless_pair()
    run = FakeRunner()
    r = Resolver([q, m], lossy=ytdlp(run))
    with pytest.raises(NoProvider):
        await r.resolve(KEY, hint=trk("ytm", f"track:{VID}"))
    with pytest.raises(NoProvider):
        await r.resolve(KEY, hint=trk("ytm", f"track:{VID}"), require_flac=True)
    assert run.calls == []


async def test_non_ytm_keys_never_reach_the_fallback():
    q, m = lossless_pair()
    run = FakeRunner()
    with pytest.raises(NoProvider):
        await Resolver([q, m], lossy=ytdlp(run)).resolve("qobuz:1", hint=trk("qobuz", "1"), allow_lossy=True)
    assert run.calls == []


async def test_both_fail_gives_one_tried_list_lossless_then_ytdlp():
    q, m = lossless_pair()
    r = Resolver([q, m], lossy=ytdlp(FakeRunner(result=(1, "", "ERROR: Sign in to confirm"))))
    with pytest.raises(NoProvider) as e:
        await r.resolve(KEY, allow_lossy=True)
    assert e.value.key == KEY
    assert [t["provider"] for t in e.value.tried] == ["ytm", "*", "ytdlp"]
    assert "Sign in to confirm" in e.value.tried[-1]["error"]


# ---- app ---------------------------------------------------------------------------------------------------------

def app_with(run, files=None):
    q, m = lossless_pair()
    r = Resolver([q, m], lossy=ytdlp(run))
    client = httpx.AsyncClient(transport=range_transport(files or {}))
    return TestClient(create_app(resolver=r, client=client, token="t")), q, m


def test_stream_serves_the_ytm_key_as_lossy_never_flac():
    run = FakeRunner()
    c, _q, _m = app_with(run)
    resp = c.get(f"/addon/t/stream/{KEY}")
    assert resp.status_code == 200
    j = resp.json()
    assert j == {"url": "http://testserver/addon/t/audio/ytm:track:hX9S94XsySk", "format": "webm", "lossless": False, "headers": {"User-Agent": UA}, "provider": "ytdlp"}
    assert resp.headers["cache-control"] == "no-store"


def test_stream_ytdlp_failure_is_404_with_reason():
    c, _q, _m = app_with(FakeRunner(error=TimeoutError()))
    resp = c.get(f"/addon/t/stream/{KEY}")
    assert resp.status_code == 404 and resp.json()["tried"][-1]["provider"] == "ytdlp"


def test_audio_relays_the_lossy_url_with_ua_and_never_as_flac():
    body = b"\x1aE\xdf\xa3webm-bytes"
    seen: list = []
    q, m = lossless_pair()
    r = Resolver([q, m], lossy=ytdlp(FakeRunner()))
    client = httpx.AsyncClient(transport=range_transport({"/videoplayback": body}, seen))
    c = TestClient(create_app(resolver=r, client=client, token="t"))
    resp = c.get(f"/addon/t/audio/{KEY}")
    assert resp.status_code == 200 and resp.content == body
    assert resp.headers["content-type"].startswith("audio/webm")
    assert len(seen) == 1 and seen[0].headers["user-agent"] == UA  # no probe request, just the relay


def test_match_never_invokes_the_fallback():
    run = FakeRunner()
    c, _q, _m = app_with(run)
    resp = c.post("/addon/t/match", json={"title": "Get Lucky (Radio Edit)", "artist": "Daft Punk",
                                          "durationMs": 247_000, "key": KEY})
    assert resp.status_code == 404 and run.calls == []


def test_default_resolver_has_the_ytdlp_last_resort(monkeypatch):
    monkeypatch.setenv("YTDLP_BIN", "/nonexistent/yt-dlp")
    r = Resolver.default(httpx.AsyncClient())
    assert isinstance(r.lossy, YtDlpProvider) and r.lossy.bin == "/nonexistent/yt-dlp"
    assert all(p.name != "ytdlp" for p in r.providers)  # not in the lossless chain, so never searched
