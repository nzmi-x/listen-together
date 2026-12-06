#!/usr/bin/env python3
"""Smoke test against already-running servers (starts nothing).

    origin  http://localhost:8099   (needs network: it searches the real providers)
    session http://localhost:8100

Run from the session project so `websockets` is available:
    cd session && uv run python ../scripts/smoke.py

Env: ORIGIN (default http://localhost:8099), SESSION (default http://localhost:8100),
LISTEN_TOKEN (default "dev"), SMOKE_QUERY (default "daft punk get lucky").
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

from websockets.sync.client import connect

ORIGIN = os.environ.get("ORIGIN", "http://localhost:8099").rstrip("/")
SESSION = os.environ.get("SESSION", "http://localhost:8100").rstrip("/")
TOKEN = os.environ.get("LISTEN_TOKEN", "dev")
QUERY = os.environ.get("SMOKE_QUERY", "daft punk get lucky")
step_no = 0


def ok(msg):
    global step_no
    step_no += 1
    print(f"PASS {step_no}. {msg}", flush=True)


def fail(msg):
    print(f"FAIL {step_no + 1}. {msg}", flush=True)
    sys.exit(1)


def check(cond, msg):
    if not cond:
        fail(msg)


def http_json(url, method="GET"):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def recv(ws, typ, timeout=5.0):
    """Next message of type `typ`; other types are skipped."""
    end = time.time() + timeout
    while True:
        left = end - time.time()
        check(left > 0, f"timed out waiting for {typ!r}")
        try:
            m = json.loads(ws.recv(timeout=left))
        except TimeoutError:
            fail(f"timed out waiting for {typ!r}")
        if m["type"] == typ:
            return m
        check(m["type"] != "error", f"server error while waiting for {typ!r}: {m}")


def position(state, now_ms):
    return state["positionMs"] + (now_ms - state["at"]) if state["playing"] else state["positionMs"]


def fresh_state(ws):
    """hello + ping sentinel: the last state before the pong is the reply to hello."""
    ws.send(json.dumps({"type": "hello"}))
    ws.send(json.dumps({"type": "ping", "t0": 0}))
    last = None
    while True:
        m = json.loads(ws.recv(timeout=5))
        if m["type"] == "state":
            last = m
        elif m["type"] == "pong":
            return last


def main():
    check(http_json(f"{ORIGIN}/healthz").get("ok"), "origin /healthz")
    check(http_json(f"{SESSION}/healthz").get("ok"), "session /healthz")
    ok(f"origin {ORIGIN} and session {SESSION} are up")

    res = http_json(f"{ORIGIN}/addon/{TOKEN}/search?q={urllib.parse.quote(QUERY)}")["tracks"]
    check(len(res) >= 2, f"origin search returned {len(res)} tracks for {QUERY!r}")
    tracks = [{k: t[k] for k in ("key", "title", "artist", "album", "durationMs", "isrc", "cover")
               if t.get(k) is not None} for t in res[:2]]
    ok(f"origin search -> {[t['key'] for t in tracks]}")

    code = http_json(f"{SESSION}/rooms", "POST")["code"]
    ok(f"created room {code}")

    ws_url = SESSION.replace("http", "ws", 1) + f"/ws?room={code}"
    with connect(ws_url + "&name=Host", open_timeout=5) as a, connect(ws_url + "&name=Guest", open_timeout=5) as b:
        sa, sb = fresh_state(a), fresh_state(b)
        check(sa["hostId"] == sa["you"] and sb["you"] != sb["hostId"], "first client is host, second is not")
        check([m["name"] for m in sb["members"]] == ["Host", "Guest"], "both members listed")
        ok("two websocket clients joined; host assigned")

        a.send(json.dumps({"type": "queue.add", "tracks": tracks}))
        qa, qb = recv(a, "queue"), recv(b, "queue")
        check(qa == qb and [t["key"] for t in qa["queue"]] == [t["key"] for t in tracks], "queue differs")
        ok("both clients see the same 2-track queue")

        a.send(json.dumps({"type": "play", "index": 0}))
        ta, tb = recv(a, "track"), recv(b, "track")
        check(ta == tb and ta["index"] == 0 and ta["track"]["key"] == tracks[0]["key"], f"track events differ: {ta} {tb}")
        ok(f"both clients got the same track event ({ta['track']['key']}, at={ta['at']})")

        s0 = fresh_state(b)
        p0 = position(s0, s0["serverTime"])
        time.sleep(2)
        s1 = fresh_state(b)
        p1 = position(s1, s1["serverTime"])
        check(s1["playing"] and 1500 <= p1 - p0 <= 3500, f"position did not advance ~2s: {p0} -> {p1}")
        ok(f"position advanced {p0} -> {p1} ms over 2 s")

        a.send(json.dumps({"type": "pause"}))
        la, lb = recv(a, "timeline"), recv(b, "timeline")
        check(la == lb and la["playing"] is False, f"pause not seen by both: {la} {lb}")
        time.sleep(0.5)
        s2 = fresh_state(b)
        check(not s2["playing"] and position(s2, s2["serverTime"]) == la["positionMs"], "position not frozen")
        ok(f"pause seen by both and position frozen at {la['positionMs']} ms")
    print("ALL PASS")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # connection refused, bad JSON, ...
        fail(f"{type(e).__name__}: {e}")
