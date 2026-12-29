# CucinaCast

Telegram bot that plays music on a Nest Mini (Chromecast). It looks for albums and
tracks on a Navidrome server first and falls back to searching YouTube. It can also
speak a custom announcement on demand, and with an ONVIF camera configured, play a
sound effect when it detects motion (person/animal/vehicle) automatically.

Named after "cucina" (Italian for kitchen) — the Nest Mini it talks to lives in the
kitchen.

## Quickstart

```
git clone <this repo> && cd cucinacast
./setup.sh
```

Fill in the scaffolded `.env` (at minimum `TELEGRAM_BOT_TOKEN` and `OWNER_USER_ID`,
see [Setup](#setup) below), then:

```
sudo systemctl start cucinacast
sudo journalctl -u cucinacast -f
```

Message the bot on Telegram to confirm it replies, then send it a song name to
play it on the Nest Mini.

## Setup

```
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
```

Create a `.env` file in the project root (loaded automatically by `bot.py` via
`python-dotenv`):

```
TELEGRAM_BOT_TOKEN=
NEST_DEVICE_NAME=Cucinino
OWNER_USER_ID=
ALLOWED_USER_IDS=
NAVIDROME_URL=
NAVIDROME_USER=
NAVIDROME_PASSWORD=
```

Environment variables:

Bot / casting:

- `TELEGRAM_BOT_TOKEN` — required, from @BotFather.
- `NEST_DEVICE_NAME` — Chromecast friendly name to cast to (e.g. `Cucinino`, found via
  `./.venv/bin/catt scan`). If unset, the first Chromecast found on the network by
  discovery is used.
- `OWNER_USER_ID` — required, your Telegram user id (send `/whoami` to the bot to find
  it). Always allowed to use the bot regardless of `ALLOWED_USER_IDS`, and gets a
  Telegram message whenever another user's `/play` or `/stop` is denied (with that
  user's id and name), so you can decide whether to add them to `ALLOWED_USER_IDS`.
- `ALLOWED_USER_IDS` — optional, comma-separated Telegram user ids allowed to use
  `/play`/`/stop` in addition to the owner. If unset, anyone can use the bot.
- `LOG_LEVEL` — optional, overall log level for the bot (default `INFO`).
- `HTTPX_LOG_LEVEL` — optional, log level for the `httpx` library (used internally by
  `python-telegram-bot` for polling). Defaults to `WARNING` to avoid flooding the logs
  with a line per poll request; set to `INFO` or `DEBUG` for verbose HTTP logging.

Navidrome (optional, the feature is disabled unless all three connection variables
are set):

- `NAVIDROME_URL` — Navidrome base URL, for example `http://192.168.1.10:4533`. Use
  the LAN address, not `localhost` or a Docker service name: the Nest Mini also
  fetches the audio and cover art from it. A loopback address works for the bot but
  not for the speaker.
- `NAVIDROME_USER` / `NAVIDROME_PASSWORD` — a Navidrome user allowed to stream.
- `NAVIDROME_TIMEOUT` — seconds to wait for a search or album before falling back to
  YouTube (default `3`). Keep it short so a stopped server doesn't delay `/play`.
- `NAVIDROME_FORMAT` — stream format requested from Navidrome (default `mp3`). Set to
  `raw` to stream original files; the content type is then derived from each file's
  suffix. `mp3` is the safest choice for the Nest Mini and needs Navidrome's
  transcoding (the official Docker image ships ffmpeg).

Motion detection / doorbell alerts (see below — all optional, and the
feature is entirely disabled unless `ONVIF_USER` and `ONVIF_PASS` are both set):

- `ONVIF_USER` / `ONVIF_PASS` — ONVIF camera credentials. If either is unset,
  motion detection is disabled and the bot behaves exactly as without a camera.
- `ONVIF_HOST` / `ONVIF_PORT` — the camera's address. If `ONVIF_HOST` is unset, the
  camera is auto-discovered via WS-Discovery on the LAN.
- `MOTION_DEBOUNCE_SECONDS` — how many seconds the scene must stay still after a
  sound effect before the next one can play (default `30`). Motion during that
  time restarts the wait.
- `MOTION_CLASSIFICATION_TIMEOUT_SECONDS` — how long to wait for the camera's
  object classification after a motion event before treating it as unclassified
  (default `10`). The classification often arrives a few seconds after the motion
  alarm, so a short wait would drop it; raise this for slower cameras.
- `ANNOUNCE_PORT` — local port used to serve announcement audio (both `/announce`
  speech and motion sound effects) to the Chromecast (default `8765`).
- `ANNOUNCE_HOST` — override the LAN IP advertised to the Chromecast for fetching
  announcement audio (auto-detected by default; only needed on multi-NIC
  machines).
- `TTS_LANG` — language for `/announce` speech (default `en`). Any `gTTS`-supported
  language code works.
- `QUIET_HOURS_START` / `QUIET_HOURS_END` — local-time hours (0-23) defining a window
  in which motion-triggered sound effects are suppressed (default `22`/`8`, i.e.
  10pm-8am). Only affects automatic alerts from motion detection;
  the manual `/announce` command always works.

## Run the bot

```
./.venv/bin/python bot.py
```

## Run as a systemd service

After cloning the repo, run:

```
./setup.sh
```

This creates the venv, installs dependencies, scaffolds a `.env` (if missing), and
installs/enables a system-wide `cucinacast.service` unit (requires `sudo`) running as
the user who cloned the repo. Fill in `.env`, then:

```
sudo systemctl start cucinacast
sudo journalctl -u cucinacast -f
```

## Development

The repo ships a `.devcontainer/` (Python 3.14, host networking so mDNS
Chromecast discovery and the ONVIF camera are reachable from the container).
Opening it runs the setup below automatically — it creates the `.venv`, installs
dev dependencies plus `pre-commit`, and registers the git hooks.

```
./.venv/bin/pip install -r requirements-dev.txt
./.venv/bin/python -m pytest
```

`requirements-dev.txt` pulls in `requirements.txt` plus `pytest`. The test suite
covers search/casting, the Navidrome client, the bot handlers, motion detection,
announcements/TTS and storage, with network, device and Telegram I/O mocked. Nothing exercises the real
speaker automatically, so verify casting changes by running the bot against the
Nest Mini.

## Bot commands

- `/start` — explains what the bot does and lists the commands below.
- `/play <query>` — with Navidrome configured, search it first. If albums or tracks
  match, reply with buttons for up to five albums, up to five tracks, and a
  `Search YouTube` button. Album buttons show 💿 with the track count and year, track
  buttons show ♪. An album plays in track order and then stops. A track plays its
  whole album, starting from that track and wrapping round to the ones before it. With no Navidrome match, or if the server can't be reached, the search goes
  straight to YouTube without asking. Also triggered by sending any plain text message
  (no need for the `/play` prefix). YouTube results auto-advance, fetching more for the
  same query when the queue runs out and going until `/stop`. Unplayable results
  (private/removed videos) are skipped automatically. If the speaker refuses a YouTube stream, the bot tries up to five links before moving on to the next track, and it stops after three failed tracks in a row. Sent with no query, `/play` asks what to play and shows buttons for the last eight albums, tracks and YouTube searches you played, so one tap plays them again.
- `/announce <text>` — speak a custom message on the Nest Mini, interrupting current
  playback, then resume it from approximately where it left off. Same two-step prompt
  as `/play` if sent with no text.
- `/nowplaying` — show the current track and its playback state.
- `/next` — play the next queued result.
- `/stop` — stop playback and clear the queue.
- `/volume` — show the speaker volume with −10/+10 buttons. `/volume 30` sets it to 30%,
  `/volume +10` or `/volume -10` changes it. Works whether or not something is playing.
- `/menu` — show the button menu again if it was hidden.
- `/whoami` — reply with your Telegram user id, to put in `OWNER_USER_ID` /
  `ALLOWED_USER_IDS`.

`/start` and `/whoami` are intentionally left out of the bot's `/`-menu (only the
casting commands show there) but still work when typed.

`/start` also shows a button menu under the message box: Play, Announce, Volume,
Now playing, Next and Stop. A tap does the same as the command; Play and Announce ask
for the query or text in a second message.

### Restarts

The queue is saved in `cucinacast.db`, so restarting the bot doesn't lose it. If the
speaker is still playing the saved track when the bot comes back, the queue carries on
when that track ends. If the speaker has gone quiet, nothing starts by itself: `/next`
continues the saved queue, and a new `/play` replaces it.

## Navidrome

Set `NAVIDROME_URL`, `NAVIDROME_USER` and `NAVIDROME_PASSWORD` to enable the
Navidrome backend. `/play <query>` searches Navidrome's albums and tracks before
YouTube. A match shows an inline keyboard with the albums, the matching tracks, and
`Search YouTube`; nothing is cast until you pick one. An album is queued in track
order and playback stops after the last track. A track queues its album starting from
that track, then the tracks before it, so each plays once; a track that can't be found
in its album is queued on its own. `/next`
still moves through that queue.

Navidrome is queried through its Subsonic API with token authentication, so the
password itself is not sent. Audio and cover art are handed to the Nest Mini as
plain HTTP URLs, which is why `NAVIDROME_URL` must be an address the speaker can
reach. If the search times out or fails, the bot logs it and searches YouTube
instead; a running bot never waits more than `NAVIDROME_TIMEOUT` seconds for it.

## Motion detection

If `ONVIF_USER` and `ONVIF_PASS` are set, the bot watches the configured ONVIF
camera for motion. Generic motion (wind, shadows, etc.) is ignored — an alert only
happens when the camera's object classification identifies a person, animal, or
vehicle, and a short sound effect is played on the Nest Mini (a different sound per
category, bundled under `assets/`). Motion events are debounced: after a sound, the next one needs 30s without any
motion, so someone lingering in view triggers only one.
The bot waits for the camera's object classification (up to
`MOTION_CLASSIFICATION_TIMEOUT_SECONDS`, default 10s) instead of reading it after a
fixed short delay, so a classification that arrives late is still counted.
Once the sound finishes, the interrupted track resumes from approximately where it
was interrupted (within a few seconds, not frame-exact). Sounds are skipped entirely
during quiet hours (`QUIET_HOURS_START`/`QUIET_HOURS_END`, default 10pm-8am local
time). Drop your own `assets/person.mp3`, `assets/animal.mp3`, and
`assets/vehicle.mp3` to customize the sounds.

## Known limitation

Live YouTube streams (e.g. 24/7 lofi radio streams) resolve to an HLS manifest whose
content type `yt-dlp`/`catt` can't always detect, which the Nest Mini fails to play.
Regular (non-live) videos work reliably.

## Credits

The bundled motion-alert sound effects under `assets/` come from
[BigSoundBank](https://bigsoundbank.com) by Joseph Sardin and are released under
[CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) (public domain), so they
are not covered by this project's Apache-2.0 license. Attribution isn't required under
CC0, but is given here as a courtesy:

- `person.mp3` — Doorbell house (`#0159`)
- `animal.mp3` — Meow Cat (`#1898`)
- `vehicle.mp3` — Recent Car Horn (`#0258`)

Each was trimmed and loudness-normalized from the original recording.
