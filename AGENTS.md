# CucinaCast

Telegram bot that plays music from Navidrome or YouTube on a Nest Mini
(Chromecast) on the LAN. It also speaks gTTS announcements on demand and, when
an ONVIF camera is configured, plays a sound effect on classified motion.

`README.md` is the user-facing doc (setup, commands, env vars): update it when a
change affects how people run or use the bot. This file holds internal notes.

In a new worktree, create the venv and install `requirements-dev.txt` before
committing: the pre-commit hook runs the whole suite whenever a `.py` file is
staged, and a missing venv fails the commit.

## Commands

```
python3 -m venv .venv
./.venv/bin/pip install -r requirements-dev.txt

./.venv/bin/python bot.py               # reads .env via python-dotenv
./.venv/bin/python -m pytest            # unit suite, no speaker/network needed
pre-commit run --all-files              # lint, format and pytest; same as CI
./.venv/bin/python tts.py "some text"   # standalone TTS, writes an MP3, no speaker
sudo ./setup.sh                         # venv, deps, .env scaffold, systemd unit
```

`ruff` lives only in pre-commit's environment, so `ruff check`/`ruff format` are
not on `PATH`; the hooks auto-fix, and whatever they rewrite has to be re-staged.
`requirements-dev.txt` is `requirements.txt` plus pytest; the devcontainer
installs pre-commit on top, and `setup.sh`/the systemd service install only
`requirements.txt`.

Only `TELEGRAM_BOT_TOKEN` and `OWNER_USER_ID` are required; everything else is
optional and documented in README. With `NEST_DEVICE_NAME` unset, `_get_device`
discovers the first Chromecast by friendly name (`_discover_cast`) instead of
requiring a configured default device.

## Tests

`tests/` has mocked unit tests covering `castyt`, `storage`, `bot`, `navidrome`,
`motion`, `announce`, `tts`, `phrases` and `sounds`; no hardware or network is
involved.
`tests/conftest.py` repoints `storage.DB_PATH` at a per-test temp directory and
sets fake Telegram env vars, so tests never touch the real `cucinacast.db`. Its
session fixtures also make any non-loopback socket call raise and replace
`zeroconf.Zeroconf` with an inert stand-in, so a test that forgets to stub a call
fails everywhere instead of passing on a machine that is online.

Nothing drives the real speaker, camera or Telegram API automatically. Check
casting and motion changes by running `bot.py` against the Nest Mini. Stop the
service first when you also trigger `/announce`, since both write
`tts.DEFAULT_PATH`.

## Architecture

- `castyt.py` — search and casting, no Telegram dependency.
  - `search_youtube` fetches `max(count, SEARCH_POOL_SIZE=20) + len(exclude_ids)`
    results through yt-dlp's `ytsearchN:` pseudo-URL (no API key), caches the raw
    pool per query, drops excluded ids, ranks the rest by `view_count`, keeps
    `count` and shuffles only that slice. A cached pool is reused only while it
    still yields `count` candidates after exclusions; otherwise it is re-fetched
    and replaces the cache. Callers pass recently played ids
    (`storage.recent_ids`) plus ids already queued as `exclude_ids`.
  - `player` is a module-level singleton holding one `CattDevice` and the queue.
    Every device or queue mutation takes `self._lock`. Status handling therefore
    runs on `_StatusDispatcher`'s worker rather than pychromecast's socket thread:
    inline handling would block that thread while `play_search`/`skip`/`announce`
    wait on its responses while holding the lock. The worker gets a snapshot of
    each status, since pychromecast rewrites one `MediaStatus` object in place.
  - `new_media_status` advances only on `IDLE` + `FINISHED`, and only when the
    content id is the one we loaded: the track's URL, or the announcement URL,
    which `announce.py` gives a fresh token per call so a replaced announcement
    cannot be mistaken for the current one. Media the user started on the
    speaker is never taken over. `LOAD_FAILED` reaches `load_media_failed` only
    when it carries a `detailedErrorCode`, which the Nest Mini often omits.
    `_grow_queue_locked` re-searches the current query when the queue empties. A
    queue without a query is finite: `play_entries` starts one for a Navidrome
    album or track, and it is cleared when its last track ends. Only queries are
    recorded in `plays`.
  - `IDLE` + `ERROR` for our track goes to `_handle_media_error`. The speaker
    refuses about half of the YouTube links, each one consistently, so a YouTube
    track is resolved again for every attempt, up to `MAX_LOAD_ATTEMPTS` loads,
    then skipped. A Navidrome track is skipped at once. An error after the track
    had been `PLAYING` uses the same attempts and continues from where it
    stopped; a refused load keeps its start position. Resuming after an
    announcement starts a new count. yt-dlp runs outside `_lock` during a retry,
    so afterwards `_failed_entry_locked` checks that no stop, skip, play or
    announcement took over. `MAX_FAILED_TRACKS` in a row clear the queue, since
    a query queue would otherwise grow forever; only a `FINISHED` track, `skip`
    or a new play resets that count, as a track can reach `PLAYING` and still
    fail.
  - Entries carrying `content_type` are Navidrome songs. They hold ids, not URLs:
    `_play_current_locked` builds the token-bearing stream and cover URLs at play
    time and casts them directly, since yt-dlp cannot resolve them. Their
    `cast_metadata` goes to the receiver as music-track metadata.
  - Play methods, `skip` and `now_playing` return a `Track(title, url, album_id)`.
    `url` is `None` for Navidrome entries, which have none;
    `album_id` lets the bot upload the cover, which Telegram can't fetch.
  - The queue is saved to `queue_state` at the end of every `_play_current_locked`
    and cleared in `_clear_queue_locked`. `restore()` runs once from `post_init` in
    a background task: it reattaches when the device is still playing the saved
    content id, and otherwise keeps the queue without playing, so `skip` continues
    it. Entries are saved as they are; the content id is saved only as a
    SHA-256 hash.
    `post_stop` awaits the restore task, since its thread cannot be cancelled.
  - Announce-resume state lives on `Player` (`_announcing_content_id`,
    `_interrupted_at_seconds`) and is cleared by `stop()` and by a fresh play. The
    position is approximate: wall-clock elapsed time, captured before speaking,
    passed back as `current_time`. The resume re-resolves the stream, so the
    content id changes. Navidrome's transcoded MP3 streams accept range requests,
    so they resume the same way. If the resume fails, it falls back to
    `_try_play_locked` instead of stopping. Content ids are logged without their
    query string, which carries the Navidrome auth token.
  - A heartbeat thread started by `play_search` samples the device every
    `HEARTBEAT_INTERVAL_SECONDS` to catch a reboot or network dropout, which
    produce no status event; when the device has stopped on its own it clears
    the queue through `_cleanup_external_stop`. It skips while an announcement
    is in flight, for `HEARTBEAT_LOAD_GRACE_SECONDS` after any load (the cached
    status still describes the previous media, e.g. the finished announcement
    right after a resume), and when the idle status names the track it is
    playing with reason `FINISHED` or `ERROR`, because the status listener is
    already advancing or retrying it; a matching content id with any other
    reason is a stop the receiver or the user performed. The worker owns its own
    `Event`, so `_stop_polling` interrupts the wait between checks instead of
    dropping the handle on a thread that is still sleeping.
  - `StreamInfo` must be built with `cast_info=device._cast.cast_info` and played
    with `content_type=stream.guessed_content_type`; otherwise yt-dlp/catt choose
    a video/mp4 format the audio-only device cannot play. Live YouTube streams
    resolve to HLS whose content type is often undetected; known limitation.
  - `_get_device` retries discovery and raises `DeviceUnavailable`, which aborts
    the attempt instead of skipping through the queue; a `CastError` skips only
    that entry. Each connection gets a persistent zeroconf instance injected into
    its socket client: catt stops the discovery browser's shared one, and without
    the replacement pychromecast's reconnect thread spins on
    `AssertionError: Zeroconf instance loop must be running`.
- `navidrome.py` — optional Subsonic-API backend, no Telegram/casting dependency.
  - Disabled unless `NAVIDROME_URL`, `NAVIDROME_USER` and `NAVIDROME_PASSWORD` are
    all set. Uses token auth (a fresh salt per URL) and a short timeout, so a
    stopped server costs at most `NAVIDROME_TIMEOUT` before the YouTube fallback.
  - `search` queries `/rest/search3` for albums and songs, then adds the parent
    albums of song matches, deduped by album id. `song_queue` rotates the song's
    album to start at the song. `album_entries` and `song_entry` return queue entries with ids, the stream format,
    content type and metadata; `stream_url` and `cover_url` build the URLs the
    Nest Mini fetches, each with a fresh token. All failures become `NavidromeUnavailable`.
- `bot.py` — Telegram wiring only. Handler bodies call into `player`,
  `synthesize_and_serve` and `serve_sound` through `asyncio.to_thread`, because
  catt/zeroconf discovery blocks and would stall the event loop.
  - `_do_play` asks Navidrome first when it is enabled. A match sends an inline
    keyboard (albums, then songs, then `Search YouTube`) and casts nothing until a
    button is pressed; no match or a `NavidromeUnavailable` goes straight to
    YouTube. Callback tokens are short random keys into `_choices`, since album
    ids and queries do not fit Telegram's 64-byte callback data.
  - Bare `/play` and `/announce` fall back to a two-step prompt: the user id goes
    into `_awaiting_play_text`/`_awaiting_announce_text`, and `_route_text` (the
    catch-all text handler) consumes the next message before defaulting to `/play`.
    Bare `/play` also offers recent searches as `_choices` buttons. A search is
    recorded in `recent_searches` only after it starts playing: a Navidrome album
    or song, or a YouTube query (replayed as a fresh search, not the exact video).
  - The reply-keyboard menu (`MENU_BUTTONS`, shown by `/start` and `/menu`) sends
    its label as plain text, so `_route_text` dispatches exact labels to their
    command handlers before the pending-prompt and default-`/play` branches.
  - Volume buttons carry their delta in the callback data (`volume:+10`), not a
    `_choices` token, so they keep working on old messages.
  - Access: `OWNER_USER_ID` is always allowed and is DMed about denied attempts;
    an empty `ALLOWED_USER_IDS` opens the bot to everyone.
  - `post_init` starts `motion.run_forever` with plain `asyncio.create_task` (it
    runs before `Application.start()`, where `app.create_task` is not tracked) and
    `post_stop` cancels it, both only when motion detection is enabled.
- `motion.py` — ONVIF pullpoint events, no Telegram/TTS/casting dependency.
  - Motion and object classification arrive as separate events, in either order.
    A motion event creates a future that `_evaluate_motion` waits on for
    `MOTION_CLASSIFICATION_TIMEOUT_SECONDS` (default 10), seeded with a
    classification seen just before the alarm, so late and early classifications
    both count. `pending_tasks` allows one evaluation at a time.
  - Debounce starts only once a category resolves, so unclassified motion (wind,
    shadows) cannot suppress a real alert. Inside the window, every motion event
    (start or end) pushes it out again, so it needs a quiet stretch to expire.
    The end of a motion that alerted or started inside the window restarts it
    even after it expired, since some cameras hold one alarm for as long as the
    motion lasts.
    `run_forever` retries after 30s, and `watch_motion`'s `finally` cancels
    pending evaluations and tears down the subscription.
  - `describe_object` returns a language-neutral category
    ("person"/"animal"/"vehicle"/"unknown"), never wording.
- `announce.py` — a Chromecast can only fetch HTTP(S), so audio is served by a
  stdlib `ThreadingHTTPServer` on `ANNOUNCE_PORT` (default 8765). One fixed file
  (`tts.DEFAULT_PATH`) is overwritten per announcement and the handler 404s
  everything else; back-to-back announcements can race, which is accepted.
  `ANNOUNCE_HOST` overrides LAN IP detection for multi-NIC hosts.
- `tts.py`, `sounds.py`, `phrases.py` — synthesis, category→asset lookup, and
  TTS language plus quiet-hour gating. Each stays separate so `motion.py` stays
  language-neutral and serving stays free of asset knowledge.
- `storage.py` — sqlite (`cucinacast.db`, gitignored). `plays` keeps the last 20
  plays per query for recency exclusion; `recent_searches` keeps the last 8
  searches, one row per (kind, key), each holding the `_choices` dict its
  bare-`/play` button replays; `search_cache` holds the raw pool with a 7-day TTL;
  `queue_state` holds at most one row, the player's queue. Schema and legacy
  cleanup live in `init_db()`, called once from
  `bot.main()`, so `_connect()` stays free of DDL. Query lookups use `IS ?` so a
  `NULL` query compares correctly.
  - Never write secrets to the database: no tokens, passwords, or URLs that carry
    them (Navidrome stream and cover URLs do). Store the ids they are built from
    and rebuild them on read, or store a hash when only equality matters. The
    file has default permissions and may be copied or backed up.
