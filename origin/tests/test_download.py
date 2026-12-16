"""Cache.fetch_flac / prefetch_checked: precise failure kinds, early magic check, budgets, one retry."""
import asyncio

import httpx
import pytest

from origin.cache import Cache, DownloadError
from origin.resolver import Resolved, Resolver, Track
from origin.warm import Warmer
from tests.test_fallback import Stub, trk


def mk(tmp_path, body_fn, **budgets):
    """A cache + a client whose upstream is `body_fn(request) -> httpx.Response`; counts requests."""
    calls = []

    def handler(req):
        calls.append(req)
        return body_fn(req)

    c = Cache(tmp_path, max_bytes=10**10)
    for k, v in budgets.items():
        setattr(c, k, v)
    c.retry_delay = 0
    return c, httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


class Stream(httpx.AsyncByteStream):
    """A body delivered in pieces with `delay` between them; optionally dies with an error at the end."""

    def __init__(self, data, size=70_000, delay=0.0, then=None):
        self.data, self.size, self.delay, self.then = data, size, delay, then

    async def __aiter__(self):
        for i in range(0, len(self.data), self.size):
            if self.delay:
                await asyncio.sleep(self.delay)
            yield self.data[i:i + self.size]
        if self.then:
            raise self.then


def ok(body, **kw):
    return lambda req: httpx.Response(200, stream=Stream(body, **kw),
                                      headers={"content-length": str(len(body))})


def blobs(c):
    return [f for f in c.blobs.iterdir()]


async def get(c, client, url="http://up/x"):
    return await c.fetch_flac(url, {}, client=client)


async def test_good_body_is_stored_and_hashed(tmp_path, cd_flac):
    c, client, calls = mk(tmp_path, ok(cd_flac))
    digest, path, n = await get(c, client)
    assert n == len(cd_flac) == path.stat().st_size and path.name == digest and len(calls) == 1


async def test_wrong_magic_fails_fast_with_its_reason_and_is_not_stored(tmp_path, aac_mp4, cd_flac):
    big = aac_mp4 + b"\0" * 5_000_000          # a long body: we must not read it all
    read = []

    class Counting(Stream):
        async def __aiter__(self):
            async for chunk in super().__aiter__():
                read.append(len(chunk))
                yield chunk

    c, client, _ = mk(tmp_path, lambda r: httpx.Response(200, stream=Counting(big, size=32_000),
                                                         headers={"content-length": str(len(big))}))
    with pytest.raises(DownloadError) as e:
        await get(c, client)
    assert e.value.kind == "not_flac" and not e.value.transient and "mp4" in e.value.detail
    assert sum(read) < 200_000 and blobs(c) == []                      # stopped after ~64 KiB, nothing left behind


async def test_small_non_flac_body_is_rejected_too(tmp_path):
    c, client, _ = mk(tmp_path, ok(b"<html>not audio</html>"))
    with pytest.raises(DownloadError) as e:
        await get(c, client)
    assert e.value.kind == "not_flac" and blobs(c) == []


@pytest.mark.parametrize("resp,kind,transient", [
    (lambda r: httpx.Response(200, content=b""), "empty", True),
    (lambda r: httpx.Response(404), "http", False),
    (lambda r: httpx.Response(429), "http", True),
    (lambda r: httpx.Response(503), "http", True),
])
async def test_failure_kinds(tmp_path, resp, kind, transient):
    c, client, _ = mk(tmp_path, resp)
    with pytest.raises(DownloadError) as e:
        await get(c, client)
    assert (e.value.kind, e.value.transient) == (kind, transient) and blobs(c) == []


async def test_truncated_body_is_discarded_and_never_cached(tmp_path, cd_flac):
    body = cd_flac * 3
    c, client, _ = mk(tmp_path, lambda r: httpx.Response(200, stream=Stream(body[:len(body) // 2]),
                                                         headers={"content-length": str(len(body))}))
    with pytest.raises(DownloadError) as e:
        await get(c, client)
    assert e.value.kind == "truncated" and "of" in e.value.detail and e.value.transient
    assert blobs(c) == [] and c.count() == 0


async def test_connection_cut_mid_body_is_truncated_and_discarded(tmp_path, cd_flac):
    c, client, _ = mk(tmp_path, ok(cd_flac * 2, then=httpx.RemoteProtocolError("peer closed connection")))
    with pytest.raises(DownloadError) as e:
        await get(c, client)
    assert e.value.kind == "truncated" and blobs(c) == []


async def test_network_error_kind(tmp_path):
    def boom(req):
        raise httpx.ConnectError("refused")

    c, client, _ = mk(tmp_path, boom)
    with pytest.raises(DownloadError) as e:
        await get(c, client)
    assert (e.value.kind, e.value.transient) == ("network", True)


async def test_a_slow_but_good_body_under_the_cap_succeeds(tmp_path, cd_flac):
    c, client, _ = mk(tmp_path, ok(cd_flac * 4, size=len(cd_flac) // 2, delay=0.05), total_timeout=5, read_timeout=1)
    _d, path, n = await get(c, client)
    assert n == len(cd_flac) * 4 and path.exists()


async def test_a_body_slower_than_the_cap_fails_with_a_timeout_reason(tmp_path, cd_flac):
    c, client, _ = mk(tmp_path, ok(cd_flac * 4, size=len(cd_flac) // 2, delay=0.1), total_timeout=0.25, read_timeout=5)
    with pytest.raises(DownloadError) as e:
        await get(c, client)
    assert e.value.kind == "timeout" and "not complete after" in e.value.detail and e.value.bytes > 0
    assert blobs(c) == []


async def test_a_stalled_body_times_out(tmp_path, cd_flac):
    c, client, _ = mk(tmp_path, ok(cd_flac * 4, size=len(cd_flac) // 2, delay=0.3), total_timeout=10, read_timeout=0.1)
    with pytest.raises(DownloadError) as e:
        await get(c, client)
    assert e.value.kind == "timeout" and "stalled" in e.value.detail and blobs(c) == []


def test_default_budgets_fit_reality(tmp_path):
    c = Cache(tmp_path)
    assert c.connect_timeout == 10 and c.read_timeout >= 60 and c.total_timeout >= 60


# ---- prefetch_checked: one retry, fresh resolve, never on wrong magic ----------------------------------------------
class Prov(Stub):
    def __init__(self, files):
        super().__init__("qobuz", [trk("qobuz", "1")])
        self.files = files


def res(tmp_path, upstream):
    c, client, calls = mk(tmp_path, upstream)
    stub = Stub("qobuz", [trk("qobuz", "1")])
    return c, client, calls, stub, Resolver([stub])


async def test_a_transient_failure_is_retried_exactly_once_with_a_fresh_resolve(tmp_path, cd_flac):
    state = {"n": 0}

    def up(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(200, stream=Stream(cd_flac[:100]), headers={"content-length": str(len(cd_flac))})
        return httpx.Response(200, stream=Stream(cd_flac), headers={"content-length": str(len(cd_flac))})

    c, client, calls, stub, r = res(tmp_path, up)
    path = await c.prefetch_checked(trk("qobuz", "1"), r, client=client)
    assert path.read_bytes() == cd_flac and len(calls) == 2 and stub.resolved == ["1", "1"] and c.count() == 1


async def test_two_transient_failures_give_up_after_one_retry(tmp_path):
    c, client, calls, stub, r = res(tmp_path, lambda req: httpx.Response(503))
    with pytest.raises(DownloadError) as e:
        await c.prefetch_checked(trk("qobuz", "1"), r, client=client)
    assert e.value.kind == "http" and len(calls) == 2 and e.value.host == "up" and c.count() == 0


async def test_wrong_magic_is_never_retried(tmp_path, aac_mp4):
    c, client, calls, stub, r = res(tmp_path, ok(aac_mp4))
    with pytest.raises(DownloadError) as e:
        await c.prefetch_checked(trk("qobuz", "1"), r, client=client)
    assert e.value.kind == "not_flac" and len(calls) == 1 and c.count() == 0 and blobs(c) == []


async def test_prefetch_keeps_returning_none_on_failure(tmp_path, aac_mp4):
    c, client, *_ , r = res(tmp_path, ok(aac_mp4))
    assert await c.prefetch(trk("qobuz", "1"), r, client=client) is None


# ---- the warmer reports the real reason and stops retrying a wrong-format track ---------------------------------
async def test_warmer_records_a_specific_reason_and_gives_up_at_once_on_wrong_magic(tmp_path, aac_mp4):
    c, client, calls, stub, r = res(tmp_path, ok(aac_mp4))

    async def match(title, artist, d, isrc, exclude_providers=frozenset()):
        return None if "qobuz" in exclude_providers else {"key": "qobuz:1"}

    w = Warmer(c, match, lambda: r, lambda: client, path=tmp_path / "w.json")
    w.enqueue([{"title": "Love Life", "artist": "Stephen Sanchez"}])
    await w.run_job(w.pending.popleft())
    [(h, f)] = w.failed.items()
    assert f["reason"].startswith("not_flac:") and "bytes=" in f["reason"] and "host=up" in f["reason"]
    assert len(w.pending) == 0 and len(calls) == 1                     # not retried: wrong format is permanent


async def test_warmer_retries_a_transient_failure_then_gives_up_with_the_timeout_reason(tmp_path, cd_flac):
    c, client, calls, stub, r = res(tmp_path, ok(cd_flac * 4, size=len(cd_flac) // 2, delay=0.1))
    c.total_timeout = 0.15

    async def match(title, artist, d, isrc, exclude_providers=frozenset()):
        return None if "qobuz" in exclude_providers else {"key": "qobuz:1"}

    w = Warmer(c, match, lambda: r, lambda: client, path=tmp_path / "w.json")
    w.enqueue([{"title": "T", "artist": "A"}])
    for _ in range(3):
        await w.run_job(w.pending.popleft())
    assert len(w.pending) == 0 and next(iter(w.failed.values()))["reason"].startswith("timeout:")
    assert w.status()["done"] == 0 and w.status()["bytes"] == 0 and c.count() == 0


async def test_warmer_falls_through_to_another_provider_when_the_download_dies(tmp_path, aac_mp4, cd_flac):
    state = {"n": 0}

    def up(req):
        state["n"] += 1
        body = aac_mp4 if state["n"] == 1 else cd_flac  # first provider's copy is not FLAC at all
        return httpx.Response(200, stream=Stream(body), headers={"content-length": str(len(body))})

    c, client, calls = mk(tmp_path, up)
    r = Resolver([Stub("qobuz", [trk("qobuz", "1")]), Stub("netease", [trk("netease", "2")])])

    async def match(title, artist, d, isrc, exclude_providers=frozenset()):
        return {"key": "netease:2"} if "qobuz" in exclude_providers else {"key": "qobuz:1"}

    w = Warmer(c, match, lambda: r, lambda: client, path=tmp_path / "w.json", retry_backoff_s=0)
    w.enqueue([{"title": "Love Life", "artist": "Stephen Sanchez"}])
    await w.run_job(w.pending.popleft())
    assert w.status()["done"] == 1 and w.status()["failed"] == 0 and c.count() == 1


async def test_warmer_waits_out_open_circuits_instead_of_burning_the_job(tmp_path, cd_flac):
    def up(req):
        return httpx.Response(200, stream=Stream(cd_flac), headers={"content-length": str(len(cd_flac))})

    c, client, calls = mk(tmp_path, up)
    r = Resolver([Stub("qobuz", [trk("qobuz", "1")])])
    state = {"n": 0}

    def circuit_open(name):  # open for the first polls, then the TTL lapses
        state["n"] += 1
        return "HTTP 429" if state["n"] < 4 else None

    r.circuit_open = circuit_open

    async def match(title, artist, d, isrc, exclude_providers=frozenset()):
        assert state["n"] >= 4, "matched while every circuit was still open"
        return {"key": "qobuz:1"}

    w = Warmer(c, match, lambda: r, lambda: client, path=tmp_path / "w.json", retry_backoff_s=0)
    w._breaker_poll_s = 0.01
    key, size, why = await w.process({"title": "T", "artist": "A"})
    assert why == "" and size == len(cd_flac) and c.count() == 1
