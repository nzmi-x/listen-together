"""Melo Together (upstream Go server) glue: join a party as a passive member, translate its frames into the
legacy room messages the Follower already understands, reconnect with backoff.

The bot never sends control/sync/report frames: it only listens (and pings for clock sync).
The membership token lives in memory only. It goes in the Authorization header, never in a URL or a log line.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections import deque
from urllib.parse import quote, urlsplit

import httpx

from .branding import LOG_TAG
from .follower import Follower
from .session import PING_EVERY_S, tick_loop

log = logging.getLogger(f"{LOG_TAG}.together")

IDENTITY = {"userId": "naz-music", "deviceId": "naz-music-lite", "displayName": "Naz Music"}
BACKOFF_START_S = 1.0
BACKOFF_MAX_S = 30.0


class PartyGone(Exception):
    """404 no_such_party: the code does not resolve (never existed, or the host ended it)."""


class JoinDenied(Exception):
    """401 on a fresh join: this device is still a member under a token we no longer hold (e.g. after a bot
    restart). Upstream only frees the slot once the stale member expires, so this is retried with backoff."""


# ---- pure translation (no sockets, no I/O) -------------------------------------------------------------------

def track_key(video_id: str) -> str:
    return f"ytm:track:{video_id}"


_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_SPOTIFY_RE = re.compile(r"^spotify:track:[A-Za-z0-9]{22}$")
_bad_vids_seen: set[str] = set()


def map_track(t) -> dict | None:
    """Upstream track wire -> the follower's track dict. YouTube ids gain the ytm: key origin
    recovers metadata for; spotify: ids pass through (origin matches them from the hints)."""
    if not isinstance(t, dict):
        return None
    vid = t.get("videoId")
    if not isinstance(vid, str) or not vid:
        return None
    if _VIDEO_ID_RE.fullmatch(vid):
        key = track_key(vid)
    elif _SPOTIFY_RE.fullmatch(vid):
        key = vid
    elif vid.startswith("ytm:track:") and _VIDEO_ID_RE.fullmatch(vid[len("ytm:track:"):]):
        key = vid
    else:
        if vid not in _bad_vids_seen:
            _bad_vids_seen.add(vid)
            log.warning("ignoring track with unmappable videoId")
        return None
    dur = t.get("durationMs")
    return {"key": key, "title": t.get("title") or "", "artist": t.get("artist") or "",
            "album": t.get("album") or "", "durationMs": int(dur) if isinstance(dur, (int, float)) and dur > 0 else None}


def map_queue(queue) -> list[dict]:
    """Upstream queue wire {index, items, seq} (or a bare item list) -> mapped tracks, unmappable items dropped."""
    items = queue.get("items") if isinstance(queue, dict) else queue
    if not isinstance(items, list):
        return []
    return [m for m in (map_track(t) for t in items) if m is not None]


def _int(v, default: int = 0) -> int:
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default


def state_msg(playback, queue: list[dict], server_ms) -> dict:
    """welcome/state playback -> legacy `state`. Uses the positionMs/anchorMs pair (the follower extrapolates);
    never effectivePositionMs. A party with no track, or paused, still yields a state so the follower stops."""
    pb = playback if isinstance(playback, dict) else {}
    index = _int(pb.get("queueIndex"), -1)
    track = map_track(pb.get("track"))
    if track is None:
        index = -1  # playback.track is authoritative: nothing is playing, whatever queueIndex says
    elif not (0 <= index < len(queue)) or queue[index]["key"] != track["key"]:
        # State frames carry no queue; if the cache disagrees with what is actually playing (queue frame not
        # seen yet, or raced), follow playback.track rather than the stale cache.
        queue, index = [track], 0
    return {"type": "state", "queue": list(queue), "index": index, "playing": bool(pb.get("isPlaying")),
            "positionMs": _int(pb.get("positionMs")), "at": _int(pb.get("anchorMs")),
            "serverTime": _int(server_ms)}


def translate(frame, queue: list[dict]) -> tuple[dict | None, list[dict]]:
    """One upstream frame + the cached mapped queue -> (legacy message or None, new cached queue).
    `bye` is not handled here (the session ends on it)."""
    if not isinstance(frame, dict):
        return None, queue
    t = frame.get("type")
    if t == "welcome":
        party = frame.get("party") if isinstance(frame.get("party"), dict) else {}
        queue = map_queue(party.get("queue"))
        server_ms = frame.get("serverMs", party.get("serverMs"))
        return state_msg(party.get("playback"), queue, server_ms), queue
    if t == "state":
        return state_msg(frame.get("playback"), queue, frame.get("serverMs")), queue
    if t == "queue":
        queue = map_queue(frame.get("queue"))
        return {"type": "queue", "queue": list(queue)}, queue
    if t == "pong":
        return {"type": "pong", "t0": frame.get("clientMs"), "serverTime": frame.get("serverMs")}, queue
    if t == "error":
        return {"type": "error", "code": frame.get("error"), "message": frame.get("message")}, queue
    return None, queue  # members, activity, anything new


# ---- wire helpers ---------------------------------------------------------------------------------------------

def socket_url(base: str, code: str) -> str:
    """No credentials in here: the token travels in the Authorization header."""
    u = urlsplit(base)
    scheme = "wss" if u.scheme == "https" else "ws"
    return f"{scheme}://{u.netloc}{u.path.rstrip('/')}/ws/parties/{quote(code, safe='')}"


def header_kwarg(connect) -> str:
    """The kwarg `connect` takes request headers under: websockets>=14 (asyncio client) names it
    `additional_headers`; the legacy client (<14) names it `extra_headers`. The new client also takes **kwargs
    and forwards unknown ones to loop.create_connection, so guessing wrong fails at connect time."""
    try:
        params = inspect.signature(connect).parameters
    except (TypeError, ValueError):
        return "additional_headers"
    if "additional_headers" in params:
        return "additional_headers"
    if "extra_headers" in params:
        return "extra_headers"
    return "additional_headers"


async def join_room(http: httpx.AsyncClient, base: str, code: str, token: str | None = None,
                    bot_secret: str | None = None) -> str:
    """POST join with the bot's stable identity; with `token`, reclaims that membership. Returns the token.
    Raises PartyGone on 404, JoinDenied on 401, httpx.HTTPStatusError on anything else non-2xx.
    `bot_secret` (TOGETHER_BOT_SECRET) goes in X-Bot-Secret when configured; never logged."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    if bot_secret:
        headers["X-Bot-Secret"] = bot_secret
    r = await http.post(f"{base.rstrip('/')}/api/parties/{quote(code, safe='')}/join", json=IDENTITY, headers=headers)
    if r.status_code == 404:
        raise PartyGone(_err_code(r))
    if r.status_code == 401:
        raise JoinDenied(_err_code(r))
    r.raise_for_status()
    tok = r.json().get("token")
    if not isinstance(tok, str) or not tok:
        raise ValueError("join response carried no token")
    return tok


async def obtain_token(http: httpx.AsyncClient, base: str, code: str, token: str | None,
                       bot_secret: str | None = None) -> str:
    """Rejoin with the held token first; if it is refused (401), one fresh join."""
    if token:
        try:
            return await join_room(http, base, code, token, bot_secret)
        except JoinDenied:
            log.info("stored membership refused; joining fresh")
    return await join_room(http, base, code, bot_secret=bot_secret)


def _err_code(r) -> str:
    try:
        j = r.json()
        return str(j.get("error") or r.status_code) if isinstance(j, dict) else str(r.status_code)
    except ValueError:
        return str(r.status_code)


def _handshake_status(e: Exception) -> int | None:
    """HTTP status of a refused websocket handshake (websockets InvalidStatus / legacy InvalidStatusCode)."""
    resp = getattr(e, "response", None)
    code = getattr(resp, "status_code", None) or getattr(e, "status_code", None)
    return code if isinstance(code, int) else None


GONE_GRACE_S = 180.0  # a previously-connected party that 404s is retried this long before on_gone


class _FrameQueue:
    """Producer/consumer queue where a still-queued state frame is replaced by the newest state (coalescing):
    a slow resolve must not make the pump work through superseded states serially. Other frames FIFO."""

    def __init__(self):
        self._items: deque = deque()
        self._event = asyncio.Event()

    def put(self, item) -> None:
        if item is not None and item[0].get("type") == "state":
            self._items = deque(x for x in self._items if x is None or x[0].get("type") != "state")
        self._items.append(item)
        self._event.set()

    async def get(self):
        while not self._items:
            self._event.clear()
            await self._event.wait()
        item = self._items.popleft()
        if not self._items:
            self._event.clear()
        return item

    def __len__(self) -> int:
        return len(self._items)


# ---- the session ----------------------------------------------------------------------------------------------

class TogetherSession:
    """Keeps a follower attached to one Together party, rejoining/reconnecting with backoff until stopped.
    Same surface as session.RoomSession (start/stop/send/controller) so the bot can hold either."""

    def __init__(self, base: str, code: str, follower: Follower, http: httpx.AsyncClient, connect,
                 on_gone=None, tokens: dict | None = None, on_botcmd=None, bot_secret: str | None = None):
        self.base, self.code, self.follower, self.http, self.connect = base.rstrip("/"), code, follower, http, connect
        self.on_gone = on_gone
        self.on_botcmd = on_botcmd  # async (frame) -> None, for the host's {"type":"botcmd",...} frames
        self.bot_secret = bot_secret  # TOGETHER_BOT_SECRET -> X-Bot-Secret on join; never logged
        self._ever_connected = False
        self._gone_waited = 0.0  # accumulated backoff seconds spent retrying a 404 after a connect (grace budget)
        self.gone_grace_s = GONE_GRACE_S
        self.controller = None  # Together has no bot.* command channel
        self.tokens = tokens if tokens is not None else {}  # (base, code) -> token; in memory only
        self.url = socket_url(self.base, code)
        self.queue: list[dict] = []
        self.ws = None
        self._gone_fired = False
        self._tasks: list[asyncio.Task] = []
        self._side: set[asyncio.Task] = set()
        self._sleep = asyncio.sleep  # the reconnect backoff wait (tests swap it)

    def __repr__(self) -> str:
        return f"TogetherSession(url={self.url!r}, code={self.code!r})"  # never the token

    @property
    def _key(self) -> tuple[str, str]:
        return (self.base, self.code)

    async def send(self, msg: dict) -> None:
        if self.ws is None:
            raise ConnectionError("party socket is not connected")
        await self.ws.send(json.dumps(msg))

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._run(), name="together-ws"),
                       asyncio.create_task(tick_loop(self.follower), name="together-tick")]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        side = list(self._side)
        for t in side:
            t.cancel()
        # Bounded: a task stuck past cancellation (a drain awaiting a slow resolve, a side task
        # waiting on a lock the caller holds) must not wedge the caller's lock forever.
        try:
            await asyncio.wait_for(asyncio.gather(*self._tasks, *side, return_exceptions=True), timeout=5)
        except TimeoutError:
            log.warning("together session stop: tasks outlived cancel; abandoning them")
        try:
            await asyncio.wait_for(self.follower.aclose(), timeout=5)
        except TimeoutError:
            log.warning("together session stop: follower close timed out")

    def _gone(self, why: str) -> None:
        if self._gone_fired:
            return
        self._gone_fired = True
        log.warning("party %s gone (%s); stop following", self.code, why)
        if self.on_gone is not None:
            t = asyncio.create_task(self.on_gone())
            self._side.add(t)
            t.add_done_callback(self._side.discard)

    def _botcmd(self, frame: dict) -> None:
        """Hand a bot command to on_botcmd in its own task: a command may stop this very session (which cancels
        the pump), so it must not run inside the pump. A failing handler is logged, never raised."""
        if self.on_botcmd is None:
            return

        async def run():
            try:
                await self.on_botcmd(frame)
            except Exception:  # the handler is the caller's; log it, keep the pump
                log.exception("bot command failed botAction=%s", frame.get("botAction"))
        t = asyncio.create_task(run(), name="together-botcmd")
        self._side.add(t)
        t.add_done_callback(self._side.discard)

    async def _run(self) -> None:
        delay = BACKOFF_START_S
        kw = header_kwarg(self.connect)
        while True:
            try:
                token = await obtain_token(self.http, self.base, self.code, self.tokens.get(self._key), self.bot_secret)
                self.tokens[self._key] = token
                async with self.connect(self.url, **{kw: {"Authorization": f"Bearer {token}"}}) as ws:
                    log.info("connected to together party %s", self.code)
                    self._ever_connected = True
                    self._gone_waited = 0.0
                    delay = BACKOFF_START_S
                    self.ws = ws
                    pinger = asyncio.create_task(self._ping(ws))
                    try:
                        bye = await self._pump(ws)
                    finally:
                        pinger.cancel()
                        self.ws = None
                if bye is not None:
                    self.tokens.pop(self._key, None)  # the membership is over
                    self._gone(f"bye reason={bye}")
                    return
                log.warning("party socket closed (code=%s); reconnecting in %.0fs",
                            getattr(ws, "close_code", None), delay)
            except PartyGone as e:
                self.tokens.pop(self._key, None)
                if self._ever_connected and self._gone_waited + delay <= self.gone_grace_s:
                    self._gone_waited += delay
                    log.warning("party %s 404 after connect; retrying within %.0fs grace", self.code, self.gone_grace_s)
                    await self._sleep(delay)
                    delay = min(delay * 2, BACKOFF_MAX_S)
                    continue
                self._gone(str(e) or "no_such_party")
                return
            except asyncio.CancelledError:
                raise
            except JoinDenied as e:
                if str(e) == "bad_secret":
                    # Our bot secret is wrong/missing server-side: retrying forever changes nothing,
                    # and the app has already been told "started". Say gone instead.
                    log.error("join refused (bad_secret): bot secret mismatch; giving up on %s", self.code)
                    self.tokens.pop(self._key, None)
                    self._gone("bad_secret")
                    return
                log.warning("join refused (%s): this device is still a member under a lost token; "
                            "retrying in %.0fs", e, delay)
            except Exception as e:  # noqa: BLE001  any failure reconnects: network error, 5xx, refused handshake, abnormal close ...
                log.warning("party socket error: %s status=%s; reconnecting in %.0fs",
                            type(e).__name__, _handshake_status(e), delay)
            await self._sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX_S)

    async def _drain(self, q: _FrameQueue) -> None:
        """Run follower.on_message work off the socket loop: a slow resolve must not stall frame reads."""
        while True:
            item = await q.get()
            if item is None:
                return
            msg, arrived_ms = item
            try:
                await self.follower.on_message(msg, arrived_ms)
            except Exception:  # a bad frame must not take the party down
                log.exception("frame handling failed type=%s", msg.get("type"))

    async def _pump(self, ws) -> str | None:
        """Feed translated frames to the follower until the socket ends. Returns the bye reason, or None.
        State frames coalesce in the drain queue (newest wins); the ping loop is unaffected."""
        q = _FrameQueue()
        drain = asyncio.create_task(self._drain(q), name="together-drain")
        bye = None
        try:
            async for raw in ws:
                arrived_ms = self.follower.clock()  # frame ARRIVAL time, stamped when read off the socket
                try:
                    frame = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("type") == "bye":
                    bye = str(frame.get("reason") or "bye")
                    break
                if frame.get("type") == "error" and frame.get("code") in ("bad_token", "no_such_party"):
                    # The server refused our frames: this membership is dead even if the socket lives.
                    bye = str(frame.get("code"))
                    break
                if frame.get("type") == "botcmd":
                    self._botcmd(frame)
                    continue
                try:
                    msg, self.queue = translate(frame, self.queue)
                except Exception:
                    log.exception("frame handling failed type=%s", frame.get("type"))
                    continue
                if msg is not None:
                    q.put((msg, arrived_ms))
        finally:
            q.put(None)
            try:
                await asyncio.wait_for(drain, timeout=5)
            except TimeoutError:
                drain.cancel()
                log.warning("together drain outlived the socket; cancelled")
        return bye

    async def _ping(self, ws) -> None:
        while True:
            await asyncio.sleep(PING_EVERY_S)
            await ws.send(json.dumps({"type": "ping", "clientMs": self.follower.clock()}))
