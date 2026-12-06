# listen-together

- `origin/` — lossless origin: provider chain (Qobuz via Arcod, Monochrome fallback), FLAC verification, relay, cache.
- `session/` — session service: rooms, queue, server-authoritative timeline over WebSocket.
- `scripts/smoke.py` — end-to-end check across both.

Tests: `cd origin && uv run pytest -q` and `cd session && uv run pytest -q`.

## Local smoke test

Start the two services (two terminals), then run the script. The origin search needs network access.

```sh
cd origin  && LISTEN_TOKEN=dev uv run uvicorn origin.app:factory --factory --port 8099
cd session && uv run uvicorn session.main:factory --factory --port 8100
cd session && uv run python ../scripts/smoke.py
```

The script starts nothing itself. It creates a room, joins two websocket clients, queues two tracks from the
origin search, plays, checks both clients get the same `track` event and the position advances over 2 s, then
pauses and checks both see it. It prints one `PASS` line per step and exits non-zero on the first failure.
Override with `ORIGIN`, `SESSION`, `LISTEN_TOKEN`, `SMOKE_QUERY`.
