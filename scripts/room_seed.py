"""Seed a room with real lossless tracks and stay connected as host.

Used for live bot testing: the room must have a queue and a playing timeline
before the Discord bot joins it, and it must not be garbage-collected while the
bot connects, so this keeps a websocket open until interrupted.

    python3 scripts/room_seed.py [--session URL] [--room CODE]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

import httpx
import websockets

TRACKS = [
    {"key": "qobuz:34129078", "durationMs": 318190, "title": "Weird Fishes / Arpeggi",
     "artist": "Radiohead", "album": "In Rainbows"},
    {"key": "qobuz:63333861", "durationMs": 186160, "title": "Don't Know Why",
     "artist": "Norah Jones", "album": "Come Away With Me"},
]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", default="https://listen.tinymong.dev")
    ap.add_argument("--room", default=None, help="join this room instead of creating one")
    args = ap.parse_args()

    base = args.session.rstrip("/")
    if args.room:
        code = args.room
    else:
        async with httpx.AsyncClient(timeout=20) as c:
            code = (await c.post(f"{base}/rooms")).json()["code"]

    ws_url = base.replace("https://", "wss://").replace("http://", "ws://")
    url = f"{ws_url}/ws?room={code}&name=RoomHost&client=seed-{code}"

    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "hello"}))
        first = json.loads(await ws.recv())
        if not first.get("hostId"):
            print("not host; seeding anyway", file=sys.stderr)
        await ws.send(json.dumps({"type": "queue.add", "tracks": TRACKS}))
        await ws.send(json.dumps({"type": "play", "index": 0}))
        print(f"ROOM {code} playing {TRACKS[0]['title']}", flush=True)
        print(f"join with: /music join {code}", flush=True)
        async for raw in ws:
            event = json.loads(raw)
            if event.get("type") in ("track", "timeline", "error", "knock", "knockResult"):
                print("event", json.dumps(event)[:200], flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
