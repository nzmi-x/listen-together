# Naz Music

A standalone Discord music bot that renders a **Listen Together** room into a voice channel. It is a separate
bot application and a separate process: it contains no agent code and shares nothing with the Hermes gateway.

```
Listen Together room (session service)  --ws-->  Naz Music  --ffmpeg-->  Discord voice (Opus, DAVE/E2EE)
origin (/stream/<key> -> signed FLAC URL)  <--http--
```

It joins the room as a passive listener named `Naz Music` (client id `naz-music-<random>`), follows `state` / `track` / `timeline` / `queue`
events, resolves the current track through the origin, decodes it with ffmpeg and keeps the pipe within
300 ms of the room clock (restarting ffmpeg at the room position on a new track, seek or resume).

## Commands

| Command | What it does |
|---|---|
| `/music join <code>` | Join **your** current voice channel and follow that room |
| `/music leave` | Stop following and disconnect |
| `/music now` | Show the room's current track and position |
| `/music volume <0-100>` | Linear PCM gain, default 80 |

## 1. Create the bot in the Discord Developer Portal

1. Open <https://discord.com/developers/applications> and click **New Application**. Name it `Naz Music`
   and accept the terms.
2. Copy the **Application ID** from *General Information* (you need it for the invite URL).
3. Open the **Bot** tab.
   - Click **Reset Token**, confirm, and copy the token. It is shown **once**; treat it like a password.
   - Turn **Public Bot** off so nobody else can add it.
   - Leave all three **Privileged Gateway Intents** off. The bot needs none.
4. Invite it to your server. Open this URL (replace `APPLICATION_ID`):

   ```
   https://discord.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot%20applications.commands&permissions=3146752
   ```

   - **Scopes:** `bot` and `applications.commands`
   - **Bot permissions (3146752):** View Channels (1024), Connect (1048576), Speak (2097152)

   You can build the same URL in *OAuth2 → URL Generator* by ticking those two scopes and those three permissions.
5. In Discord, enable *User Settings → Advanced → Developer Mode*, then right-click your server → **Copy Server ID**
   (`GUILD_ID`). Optionally right-click a voice channel → **Copy Channel ID** (`CHANNEL_ID`).

## 2. Requirements

- Python 3.13 and [uv](https://docs.astral.sh/uv/)
- `ffmpeg` on `PATH` and the Opus library (Fedora: `sudo dnf install ffmpeg-free libopus`; Debian: `apt install ffmpeg libopus0`)
- `discord.py[voice]==2.7.1` and `davey` (installed by `uv sync`). Discord requires DAVE end-to-end encryption for voice;
  without `davey` the bot refuses to start.

## 3. Configure

Create `~/.config/naz-music/env` and lock it down (it holds the bot token):

```sh
mkdir -p ~/.config/naz-music
install -m 600 /dev/null ~/.config/naz-music/env
$EDITOR ~/.config/naz-music/env
```

```ini
DISCORD_TOKEN=paste-the-bot-token-here
GUILD_ID=123456789012345678
SESSION_BASE=https://listen.tinymong.dev
ORIGIN_BASE=https://origin.tinymong.dev/addon/<token>
# Optional: voice channel to use when the caller is not in one (also where `bot.start` from the room joins)
CHANNEL_ID=123456789012345678
# Optional: same value as LISTEN_BOT_KEY on the session service. With it the bot attaches to the room as its
# renderer, so the room's host can start/stop it and set volume/mute from the app.
BOT_KEY=long-random-string
```

systemd `EnvironmentFile` takes plain `KEY=value` lines (no `export`, no quotes needed). `ORIGIN_BASE` contains the addon
token, so it is secret too. Neither value is ever logged: the startup line prints only the guild id and the origin *host*.

## 4. Run

```sh
cd dj
uv sync
set -a; . ~/.config/naz-music/env; set +a
uv run python -m dj          # foreground, for a first test
```

As a systemd **user** service:

```sh
mkdir -p ~/.config/systemd/user
cp naz-music.service ~/.config/systemd/user/
# edit WorkingDirectory= if the repo is not at ~/Documents/listen-together
systemctl --user daemon-reload
systemctl --user enable --now naz-music
loginctl enable-linger "$USER"      # keep it running after you log out
journalctl --user -u naz-music -f     # one line per state change: track, position, target, drift
```

Journal lines look like:

```
INFO [naz-music] naz-music.follower: track track=qobuz:8767428 playing=True position=0ms target=0ms drift=n/a vol=80%
INFO [naz-music] naz-music.follower: restart reason=seek track=qobuz:8767428 start=40000ms strategy=input
INFO [naz-music] naz-music.follower: first_frame_at=2710ms track=qobuz:8767428 strategy=output
INFO [naz-music] naz-music.follower: tick track=qobuz:8767428 playing=True position=0ms target=18432ms drift=+12ms vol=80%
```

## Controlled from the app (lobby socket)

With `BOT_KEY` set, the bot keeps ONE room-less socket (`/ws?renderer=bot&key=…`) connected for as long as the service
runs. The host of *any* room can command it through that socket: the server forwards
`bot.start {room, channelId}` and `bot.stop {room}` (and `bot.volume`, `bot.mute`, `bot.channels.request` unchanged).
`bot.start` joins the channel, then opens (or reuses) the in-room renderer session for that room so the bot receives its
timeline; if the bot was following another room it closes that session first. `bot.state` now carries `room`; the
server shows it in that room's snapshot and shows other rooms `reason: "elsewhere"` plus the code it is in.

## Controlled from the room (renderer mode)

With `BOT_KEY` set, `/music join CODE` opens the room socket as `renderer=bot&key=…`. The room's **host** can then send
`bot.start`, `bot.stop`, `bot.volume {percent}` and `bot.mute {muted}`; the bot answers each with
`bot.state {connected, following, volume, muted}` (also on connect and after joining/leaving voice), and the session
service shows it to every member in `state.bot`. `connected` means "in a voice channel".

- `bot.start {channelId?}` joins that voice channel (checked against the list the bot reports), else `CHANNEL_ID`, else
  stays where it is, and follows the room from its current position. An unknown channel, or one where the bot lacks
  View Channel + Connect + Speak, sends `error` (`bad_channel` / `no_permission`, relayed to the host) and leaves
  `bot.state` unchanged. `bot.state` also carries `channelId` / `channelName` (null when not in voice).
- On connect and on `bot.channels.request` (sent by the server on attach and when the host sends `bot.refresh`) the bot
  reports `bot.channels`: every voice/stage channel with its member count; `joinable` needs a plain voice channel plus
  View Channel, Connect and Speak.
- `bot.stop` stops following the room (and playing) but **stays in voice** and keeps the socket, so the host can
  `bot.start` again. The same goes for a room that disappears. Only `/music leave` leaves voice, and only `bot.start`
  with another `channelId` or `/music join` moves it.
- Voice lifetime: on start the bot joins `CHANNEL_ID` if set, else the channel it was in before the restart (kept in
  `$XDG_STATE_HOME/naz-music/channel`, default `~/.local/state/naz-music/channel`) if still joinable, else nothing (one
  log line, no retry). If Discord drops voice, it rejoins the same channel (3 attempts, 1s/3s/8s, then one warning).
- Volume is the same linear PCM gain as `/music volume`; mute is gain 0 while the pipe keeps being consumed, so unmuting
  continues at the room position. A bad command is logged and ignored; `bot.state` is sent regardless.
- `/music leave` still drops the room entirely (socket included).
- Without `BOT_KEY` the bot joins as an ordinary member, as before.

## Loopback control API (optional)

With `BOT_HTTP_PORT` (1-65535) set, the bot serves a small JSON API on `127.0.0.1:<port>` only. `BOT_CONTROL_TOKEN` is
then required (startup fails without it) and every request must send it as `X-Bot-Token`; anything else is
`401 {"error":"unauthorized"}`. Neither value is logged. Expose it to the app through your own tunnel/proxy.

| Route | Body | Response |
|---|---|---|
| `POST /start` | `{"code": "ABC234"}` | `{"ok":true,"following":bool}`: follow that party in `CHANNEL_ID` |
| `POST /stop` | `{}` | `{"ok":true}`: silence only, stays a party member and in voice |
| `POST /volume` | `{"percent": 0-100}` | `{"ok":true,"volume":n}` |
| `POST /mute` | `{"muted": bool}` | `{"ok":true,"muted":bool}` |
| `GET /state` | | the `bot.state` object |

A malformed body is `422 {"error": "..."}`.

## Behaviour notes

- **Seeking:** ffmpeg runs without `-re` (it fills a 1 s ring and blocks, so the first frame is not rate-limited). A
  seek starts with `-ss` as an *input* option for 1.5 s (fast, HTTP Range). Some signed streams (Qobuz) answer that with
  zero bytes, so if no audio arrives in the window, or ffmpeg exits silently, the bot respawns once with `-ss` as an
  *output* option (slow first frame, but reliable) and remembers per host to go straight to output seek.
  Logs show which `strategy=` worked and `first_frame_at=…ms`.
- **Alignment:** output seeks can take several seconds to the first frame, so instead of guessing a lead time the bot
  stays silent until the pipe is within 40 ms of the room clock, skipping buffered frames to catch up. A pipe more than
  300 ms off after that is restarted (at most every 3 s). The follower ticks at 4 Hz.
- **Start-up watchdog:** 20 s without a first frame counts as a failed attempt (retried up to 3 times).
- **Bad URLs never crash the bot:** a failed resolve or ffmpeg start is logged and skipped; a failed track is tried 3
  times in total, then the bot sends `{"type":"error","code":"unplayable","message":"cannot resolve <key>"}` once
  (relayed to the host) and stays idle until the room changes track (seeks and resumes do not revive it). A new track
  event gets a fresh budget.
- The room has no "track ended" event, so the bot goes quiet at the end of a track and waits for the host to advance.
- Only `http(s)` URLs are passed to ffmpeg (protocol whitelist), and the bot only responds in the configured server.

## Tests

```sh
cd dj && uv run pytest -q     # no Discord, no network, no ffmpeg
```
