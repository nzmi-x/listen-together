# AGENTS.md — listen-together

Two services for listening to music together: `origin/` (lossless origin: provider
chain Qobuz via Arcod, Monochrome fallback, FLAC verification, relay, cache) and
`session/` (rooms, queue, server-authoritative timeline over WebSocket).

## Commands

```
just setup     # uv sync in both services
just test      # origin/ then session/ pytest suites (scripts/dev/test.sh)
just lint      # ruff check in both
just doctor    # tool versions + repo state
```

Suites are separate per service; run one with `cd origin && uv run pytest -q`.

## Layout

- `origin/` — provider chain, verification, relay, cache
- `session/` — rooms, queue, timeline, WebSocket server
- `scripts/smoke.py` — end-to-end check across both (needs network)
- `deploy/` — service units and deployment notes

## Ownership

- Code owner: Prime. Human merges; no agent merges its own PR.
- Reviewers read-only. Hermes reads and runs commands, never edits source.

## Rules

- The session service owns time; clients follow. Do not add client-side clock authority.
- Provider-chain changes keep the fallback order explicit and are tested with fixtures,
  never against a live provider in unit tests.
- No credentials in the repo; provider keys come from the environment.

## Gotchas

- `scripts/smoke.py` needs network and real providers — it is not a unit test.
- Two venvs, one repo: run `uv` from inside each service directory.

## Definition of done

1. `just test` green (both suites).
2. PR names which service changed and whether the wire format moved.
