"""Raw ytm keys with no known metadata: one yt-dlp -J lookup, then the normal lossless chain. Offline."""
import json
from pathlib import Path

from origin.resolver import NoProvider, Resolver
from origin.ytdlp import YtDlpProvider
from tests.test_fallback import Stub, trk
from tests.test_ytdlp import GV, KEY, VID, Clock

FIX = Path(__file__).parent / "fixtures" / "ytdlp"
INFO = (FIX / "info_topic.json").read_text()


class Runner:
    """-J -> `info` (or an error); audio (-g) -> a googlevideo URL."""

    def __init__(self, info=INFO, code=0, error=None):
        self.info, self.code, self.error = info, code, error
        self.calls: list[list[str]] = []

    async def __call__(self, argv, timeout):
        self.calls.append(argv)
        if "-J" in argv:
            if self.error:
                raise self.error
            return self.code, self.info, ""
        return 0, GV + "\n", ""

    def meta_calls(self):
        return [c for c in self.calls if "-J" in c]


def setup(runner, tracks=None, clock=None):
    ne = Stub("netease", [trk("netease", "n1", dur=248_000)] if tracks is None else tracks)
    q = Stub("qobuz", [], dead={"*"})
    yt = YtDlpProvider(bin="/opt/yt-dlp", runner=runner, clock=clock or Clock())
    return ne, q, Resolver([ne, q], lossy=yt)


async def test_unknown_ytm_key_does_one_metadata_lookup_then_netease_hit():
    run = Runner()
    ne, _q, r = setup(run)
    got = await r.resolve(KEY, allow_lossy=True)
    assert (got.provider, got.url) == ("netease", "http://up/netease/n1")
    assert len(run.meta_calls()) == 1 and len(run.calls) == 1        # no audio extraction
    assert run.calls[0][-1] == f"https://music.youtube.com/watch?v={VID}"
    assert ne.queries[-1] == "Daft Punk Get Lucky (Radio Edit)"      # " - Topic" stripped, uploader not needed
    m = r.known(KEY)
    assert (m.title, m.artist, m.duration_ms) == ("Get Lucky (Radio Edit)", "Daft Punk", 248_000)


async def test_lossless_hit_is_never_labelled_lossy():
    _ne, _q, r = setup(Runner())
    got = await r.resolve(KEY, allow_lossy=True)
    assert got.provider != r.lossy.name


async def test_second_call_runs_no_subprocess_and_no_search():
    run = Runner()
    ne, _q, r = setup(run)
    await r.resolve(KEY, allow_lossy=True)
    n_calls, n_q = len(run.calls), len(ne.queries)
    got = await r.resolve(KEY, allow_lossy=True)
    assert got.provider == "netease" and len(run.calls) == n_calls and len(ne.queries) == n_q


async def test_metadata_failure_still_ends_in_lossy_fallback_and_is_negative_cached():
    clock = Clock()
    run = Runner(code=1, info="")
    ne, _q, r = setup(run, clock=clock)
    got = await r.resolve(KEY, allow_lossy=True)
    assert got.provider == "ytdlp" and got.url == GV
    assert len(run.meta_calls()) == 1 and ne.queries == []
    await r.resolve(KEY, allow_lossy=True)
    assert len(run.meta_calls()) == 1                                # negative cache: no second -J
    clock.t += 601
    await r.resolve(KEY, allow_lossy=True)
    assert len(run.meta_calls()) == 2                                # retried after 10 min


async def test_timeout_and_garbage_json_are_failures():
    for run in (Runner(error=TimeoutError()), Runner(info="not json")):
        _ne, _q, r = setup(run)
        assert (await r.resolve(KEY, allow_lossy=True)).provider == "ytdlp"


async def test_no_lossless_match_keeps_lossy_fallback():
    _ne, _q, r = setup(Runner(), tracks=[])
    got = await r.resolve(KEY, allow_lossy=True)
    assert got.provider == "ytdlp"


async def test_no_lookup_without_allow_lossy_or_when_metadata_known():
    run = Runner()
    _ne, _q, r = setup(run)
    try:
        await r.resolve(KEY)
    except NoProvider:
        pass
    assert run.calls == []
    r.remember(trk("ytm", f"track:{VID}", dur=248_000))
    await r.resolve(KEY, allow_lossy=True)
    assert run.meta_calls() == []


async def test_artist_fallbacks_and_missing_artist():
    for fx, artist in (("info_uploader_only.json", "Daft Punk"), ("info_no_artist.json", "")):
        yt = YtDlpProvider(bin="/x", runner=Runner(info=(FIX / fx).read_text()), clock=Clock())
        t = await yt.fetch_metadata(KEY)
        assert (t.title, t.artist, t.duration_ms) == ("Get Lucky (Radio Edit)", artist, 248_000)


async def test_missing_title_is_a_failure():
    yt = YtDlpProvider(bin="/x", runner=Runner(info=json.dumps({"id": VID})), clock=Clock())
    assert await yt.fetch_metadata(KEY) is None
