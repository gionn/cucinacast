"""Search YouTube and cast search results to a Chromecast device via catt, auto-advancing."""

import logging
import os
import queue
import random
import threading
import time
from collections import namedtuple
from functools import partial
from urllib.parse import parse_qs, urlsplit

import zeroconf
from catt.api import CattDevice
from catt.discovery import get_cast_infos
from catt.error import CastError
from catt.stream_info import StreamInfo
from pychromecast.controllers.media import MEDIA_PLAYER_ERROR_CODES
from yt_dlp import YoutubeDL

import navidrome
import storage

logger = logging.getLogger(__name__)

SEARCH_RESULT_COUNT = 5
SEARCH_POOL_SIZE = 20

DISCOVERY_RETRIES = 3
DISCOVERY_RETRY_DELAY_SECONDS = 3

HEARTBEAT_INTERVAL_SECONDS = 60
# Until the receiver reports a load, its cached status still describes the previous media.
HEARTBEAT_LOAD_GRACE_SECONDS = 15
# A link the speaker refuses is refused every time, so each attempt resolves a new one.
MAX_LOAD_ATTEMPTS = 5
MAX_FAILED_TRACKS = 3
RESTORE_STATUS_TIMEOUT_SECONDS = 5
RESTORE_STATUS_POLL_SECONDS = 0.2


class DeviceUnavailable(Exception):
    """The speaker could not be reached, as opposed to a track that failed."""


def _nest_device_name():
    return os.environ.get("NEST_DEVICE_NAME")


def _discover_cast():
    """Return the host of the first Chromecast found on the LAN, for installs that
    don't pin NEST_DEVICE_NAME. Sorted so several speakers always resolve to the
    same one."""
    infos = sorted(get_cast_infos(), key=lambda info: info.friendly_name)
    if not infos:
        raise CastError("No Chromecast found on the network")
    return infos[0].host


def _get_device():
    last_error = None
    for attempt in range(DISCOVERY_RETRIES):
        try:
            name = _nest_device_name()
            if name:
                return CattDevice(name)
            return CattDevice(ip_addr=_discover_cast())
        except CastError as exc:
            last_error = exc
            if attempt < DISCOVERY_RETRIES - 1:
                time.sleep(DISCOVERY_RETRY_DELAY_SECONDS)
    name = _nest_device_name()
    target = f"Chromecast {name!r}" if name else "Chromecast"
    raise DeviceUnavailable(f"{target} could not be found on the network") from last_error


# The fields `Player` reads from a status, copied out of pychromecast's mutable one.
Track = namedtuple("Track", "title url album_id")

_MediaStatus = namedtuple("_MediaStatus", "player_state idle_reason content_id")


def _track(entry):
    return Track(entry["title"], entry.get("url"), entry.get("album_id"))


def _loggable(content_id):
    """Drop the query string: Navidrome stream URLs carry auth parameters."""
    return content_id.partition("?")[0] if isinstance(content_id, str) else content_id


def _log_youtube_load(video_id, url, content_type):
    parts = urlsplit(url)
    params = parse_qs(parts.query)
    logger.info(
        "Loading YouTube video %s from %s: client %s, itag %s, stream type %s, content type %s",
        video_id,
        parts.hostname,
        params.get("c", ["unknown"])[0],
        params.get("itag", ["unknown"])[0],
        params.get("mime", ["unknown"])[0],
        content_type or "not set (catt default)",
    )


def _resolve_youtube(entry, cast_info):
    """The stream URL and `play_media_url` arguments; the link differs on every call."""
    stream = StreamInfo(entry["url"], cast_info=cast_info)
    url = stream.video_url
    media = {
        "title": stream.video_title,
        "content_type": stream.guessed_content_type,
        "thumb": stream.video_thumbnail,
        "stream_type": stream.stream_type,
    }
    _log_youtube_load(entry["id"], url, media["content_type"])
    return url, media


def _snapshot_status(status):
    return _MediaStatus(
        getattr(status, "player_state", None),
        getattr(status, "idle_reason", None),
        getattr(status, "content_id", None),
    )


class _StatusDispatcher:
    """Runs media-status handling on a worker instead of pychromecast's socket
    thread.

    The handler takes `Player._lock`, and play_search/skip/announce hold that lock
    while blocked on responses only the socket thread can deliver, so handling a
    status inline would stall the load it is waiting for. A single worker keeps
    statuses in arrival order, each copied out because pychromecast rewrites one
    `MediaStatus` object in place.
    """

    def __init__(self, player):
        self._player = player
        self._pending = queue.Queue()
        self._worker = None

    def new_media_status(self, status):
        self._dispatch(partial(self._player.new_media_status, _snapshot_status(status)))

    def load_media_failed(self, queue_item_id, error_code):
        self._dispatch(partial(self._player.load_media_failed, queue_item_id, error_code))

    def _dispatch(self, handle):
        if self._worker is None:
            self._worker = threading.Thread(target=self._run, name="cast-media-status", daemon=True)
            self._worker.start()
        self._pending.put((handle, None))

    def drain(self, timeout=5.0):
        """Return once every status queued so far has been handled."""
        if self._worker is None:
            return
        handled = threading.Event()
        self._pending.put((None, handled))
        if not handled.wait(timeout):
            raise TimeoutError("media status worker did not catch up")

    def _run(self):
        while True:
            handle, handled = self._pending.get()
            if handled is not None:
                handled.set()
                continue
            try:
                handle()
            except Exception:
                logger.exception("Error handling media status")


def _fetch_live(query, fetch_count):
    opts = {"quiet": True, "extract_flat": True}
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{fetch_count}:{query}", download=False)
        entries = info.get("entries") or []
        if not entries:
            raise ValueError(f"No YouTube results for {query!r}")
    return [
        {"id": e["id"], "title": e["title"], "view_count": e.get("view_count")} for e in entries
    ]


def search_youtube(query, count=SEARCH_RESULT_COUNT, exclude_ids=frozenset()):
    fetch_count = max(count, SEARCH_POOL_SIZE) + len(exclude_ids)
    entries = storage.cached_pool(query, count)
    candidates = [e for e in (entries or []) if e["id"] not in exclude_ids]
    if entries is None or len(candidates) < count:
        entries = _fetch_live(query, fetch_count)
        storage.store_pool(query, entries)
        candidates = [e for e in entries if e["id"] not in exclude_ids]
    candidates.sort(key=lambda e: e.get("view_count") or 0, reverse=True)
    top = candidates[:count]
    random.shuffle(top)
    return [
        {
            "id": e["id"],
            "title": e["title"],
            "url": f"https://www.youtube.com/watch?v={e['id']}",
        }
        for e in top
    ]


def _persist(save, *args):
    """Saving the queue is best effort: a database error must not affect playback."""
    try:
        save(*args)
    except Exception:
        logger.exception("Failed to save the queue")


class Player:
    """Holds one persistent Chromecast connection and auto-advances through a queue."""

    def __init__(self):
        self._device = None
        self._zconf = None
        self._lock = threading.Lock()
        self._status_dispatcher = _StatusDispatcher(self)
        self.query = None
        self.queue = []
        self.index = -1
        self._announcing_content_id = None
        self._track_started_at = 0
        self._loaded_at = None
        self._load_position = None
        self._load_attempts = 0
        self._track_played = False
        self._failed_tracks = 0
        self._interrupted_at_seconds = None
        self._current_content_id = None
        self._poll_guard = threading.Lock()
        self._poll_stop_event = None
        self._poll_thread = None

    def _clear_announcing(self):
        self._announcing_content_id = None

    def _live_zconf(self):
        """Return a persistent zeroconf instance, created once and never
        closed. catt hands each Chromecast the browser's shared zeroconf and
        then stops it, so pychromecast's reconnect thread would resolve
        services against a dead loop and spin forever."""
        if self._zconf is None:
            self._zconf = zeroconf.Zeroconf()
        return self._zconf

    def _ensure_device(self):
        if self._device is None:
            self._device = _get_device()
            self._device._cast.socket_client.zconf = self._live_zconf()
            self._device._cast.media_controller.register_status_listener(self._status_dispatcher)
        return self._device

    def _reset_cast_device_locked(self):
        """Drop the current connection so the next play attempt rediscovers
        the device from scratch."""
        if self._device is not None:
            try:
                self._device._cast.disconnect(timeout=0)
            except Exception:
                logger.exception("Error disconnecting stale Chromecast device")
            self._device = None

    def _clear_queue_locked(self):
        self.query = None
        self.queue = []
        self.index = -1
        self._failed_tracks = 0
        self._clear_announcing()
        _persist(storage.clear_queue)

    def _cleanup_external_stop(self):
        """Reset the player's playback state because the device stopped
        externally (reboot, crash, network dropout)."""
        logger.info("Device stopped externally; clearing playback state")
        self._clear_queue_locked()

    def _poll_heartbeat(self):
        """Clear the playback state when the speaker has stopped on its own.

        A device that reboots or falls off the network never reports a final
        status, so without this the next announcement would resume a track that
        is no longer playing."""
        with self._lock:
            if not self.queue or self.index < 0:
                return
            if self._announcing_content_id is not None:
                # The speaker is playing our announcement, not the queue.
                return
            if not self._device:
                return
            if (
                self._loaded_at is not None
                and time.monotonic() - self._loaded_at < HEARTBEAT_LOAD_GRACE_SECONDS
            ):
                return
            try:
                info = self._device.controller.info
            except Exception:
                return
            if info.get("player_state") not in (None, "IDLE"):
                return
            idle_content_id = info.get("content_id")
            if (
                info.get("idle_reason") in ("FINISHED", "ERROR")
                and idle_content_id is not None
                and idle_content_id == self._current_content_id
            ):
                # Our track ended or failed; the status listener advances or retries.
                return
            self._cleanup_external_stop()

    def _start_polling(self):
        """Start a background thread that checks device state periodically
        while music is playing."""
        with self._poll_guard:
            if self._poll_thread is not None:
                return
            stop_event = threading.Event()
            self._poll_stop_event = stop_event
            self._poll_thread = threading.Thread(
                target=self._poll_loop,
                args=(stop_event,),
                name="cast-heartbeat",
                daemon=True,
            )
            self._poll_thread.start()

    def _stop_polling(self):
        """Stop the background polling thread and wait for it to exit."""
        with self._poll_guard:
            stop_event = self._poll_stop_event
            thread = self._poll_thread
            self._poll_stop_event = None
            self._poll_thread = None
        if stop_event is not None:
            stop_event.set()
        if thread is not None:
            thread.join()

    def _poll_loop(self, stop_event):
        # The first check waits a full interval: right after a load the cached
        # status can still describe the track that just ended.
        while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
            self._poll_heartbeat()

    def _end_announcement_locked(self):
        """The announcement is over, however it ended; bring the queue back."""
        self._clear_announcing()
        if self._interrupted_at_seconds is None or not 0 <= self.index < len(self.queue):
            return
        title = self.queue[self.index].get("title")
        try:
            self._play_current_locked(current_time=self._interrupted_at_seconds)
            logger.info("Resumed %r at %.1fs", title, self._interrupted_at_seconds or 0)
            return
        except DeviceUnavailable:
            logger.warning("Speaker unavailable; not resuming %r after announcement", title)
            return
        except CastError:
            logger.exception("Failed to resume %r after announcement", title)
            self._reset_cast_device_locked()
            self.index += 1
        except Exception:
            logger.exception("Failed to resume %r after announcement", title)
            self.index += 1
        try:
            self._try_play_locked()
        except DeviceUnavailable:
            logger.warning("Speaker unavailable; not resuming queue")

    def load_media_failed(self, queue_item_id, error_code):
        """Log a LOAD_FAILED; pychromecast reports only those with an error code."""
        logger.warning(
            "Speaker failed to load media: error %s (%s), queue item %s",
            error_code,
            MEDIA_PLAYER_ERROR_CODES.get(error_code, "unknown code"),
            queue_item_id,
        )

    def _log_media_error_locked(self, content_id):
        if content_id is None or content_id != self._current_content_id:
            logger.debug("Speaker reported an error for other media %r", _loggable(content_id))
            return
        entry = self.queue[self.index] if 0 <= self.index < len(self.queue) else {}
        # A track reattached to after a restart was not loaded by this process.
        elapsed = (
            "unknown time"
            if self._loaded_at is None
            else f"{time.monotonic() - self._loaded_at:.1f}s"
        )
        logger.warning(
            "Speaker reported an error for %r (id %s) from %s, %s after loading it",
            entry.get("title"),
            entry.get("id"),
            urlsplit(content_id).hostname,
            elapsed,
        )

    def _failed_entry_locked(self, content_id):
        """The queue entry to retry or skip after an error, or None when the media
        is not the track we are playing (any more)."""
        if content_id is None or content_id != self._current_content_id:
            return None
        if self._announcing_content_id is not None or not 0 <= self.index < len(self.queue):
            # The end of the announcement loads a new link by itself.
            return None
        return self.queue[self.index]

    def _handle_media_error(self, content_id):
        """Retry a failed YouTube track with a new link, or move on to the next track."""
        with self._lock:
            if content_id is not None and content_id == self._announcing_content_id:
                # A media the device gave up on never reaches FINISHED, which would
                # leave an announcement in flight and the queue interrupted.
                logger.warning("Announcement failed to play; resuming")
                self._end_announcement_locked()
                return
            self._log_media_error_locked(content_id)
            entry = self._failed_entry_locked(content_id)
            if entry is None:
                return
            try:
                if entry.get("content_type") or self._load_attempts >= MAX_LOAD_ATTEMPTS:
                    self._give_up_on_track_locked()
                    return
                cast_info = self._ensure_device()._cast.cast_info
            except DeviceUnavailable:
                logger.warning("Speaker unavailable; not retrying %r", entry.get("title"))
                return
            position = self._load_position
            if self._track_played:
                position = time.monotonic() - self._track_started_at
            attempt = self._load_attempts + 1
        logger.info(
            "Retrying %r with a new link, attempt %d of %d",
            entry.get("title"),
            attempt,
            MAX_LOAD_ATTEMPTS,
        )
        # Resolved without the lock: it takes seconds, and stop or skip must not wait.
        try:
            resolved = _resolve_youtube(entry, cast_info)
        except Exception:
            logger.exception("Failed to get a new link for %r", entry.get("title"))
            resolved = None
        with self._lock:
            if self._failed_entry_locked(content_id) is not entry:
                return
            try:
                if resolved is None:
                    self._give_up_on_track_locked()
                else:
                    self._retry_load_locked(resolved, position, attempt)
            except DeviceUnavailable:
                logger.warning("Speaker unavailable; not retrying %r", entry.get("title"))

    def _retry_load_locked(self, resolved, position, attempt):
        url, media = resolved
        try:
            self._load_locked(url, media, position)
            self._load_attempts = attempt
            return
        except DeviceUnavailable:
            raise
        except CastError:
            logger.exception("Failed to load the new link")
            self._reset_cast_device_locked()
        except Exception:
            logger.exception("Failed to load the new link")
        self._give_up_on_track_locked()

    def _give_up_on_track_locked(self):
        logger.warning(
            "Giving up on %r after %d attempts",
            self.queue[self.index].get("title"),
            self._load_attempts,
        )
        self._failed_tracks += 1
        if self._failed_tracks >= MAX_FAILED_TRACKS:
            logger.warning("%d tracks failed in a row; clearing the queue", self._failed_tracks)
            self._clear_queue_locked()
            return
        self._play_next_locked()

    def new_media_status(self, status):
        if status.player_state == "PLAYING":
            with self._lock:
                if status.content_id == self._current_content_id:
                    self._track_played = True
            return
        if status.player_state != "IDLE":
            return
        if status.idle_reason == "ERROR":
            self._handle_media_error(status.content_id)
            return
        if status.idle_reason != "FINISHED":
            if self._announcing_content_id is not None:
                logger.info(
                    "Idle (%s) while announcing, content %r",
                    status.idle_reason,
                    _loggable(status.content_id),
                )
            return
        with self._lock:
            finished_content_id = getattr(status, "content_id", None)
            if self._announcing_content_id is not None:
                if finished_content_id != self._announcing_content_id:
                    # Either an announcement we replaced or the user's own media.
                    # Neither may resume the queue.
                    logger.info(
                        "Ignoring finished content %r while announcing %r",
                        _loggable(finished_content_id),
                        _loggable(self._announcing_content_id),
                    )
                    return
                self._end_announcement_locked()
                return
            if not self.queue:
                # new_media_status sees every session on the device, not just
                # ours, so a FINISHED can belong to media the user started.
                logger.info("No active playback queue; ignoring finished media")
                return
            if finished_content_id is None or finished_content_id != self._current_content_id:
                # The finished media isn't the one we loaded, so it isn't ours to
                # advance.
                logger.info(
                    "Finished content %r is not the track we are playing",
                    _loggable(finished_content_id),
                )
                return
            self._failed_tracks = 0
            try:
                self._play_next_locked()
            except DeviceUnavailable:
                logger.warning("Speaker unavailable; not advancing queue")

    def announce(self, url, content_type="audio/mpeg"):
        """Interrupt current playback (if any) to play a one-off announcement URL;
        the current queue entry resumes from roughly where it was interrupted
        once the announcement finishes (approximated via wall-clock elapsed
        time, not the device's actual playback position, so it can drift by a
        few seconds)."""
        with self._lock:
            self._announcing_content_id = url
            # A queue restored while the speaker was quiet has no current content id.
            active = self._current_content_id is not None and 0 <= self.index < len(self.queue)
            playing = self.queue[self.index] if active else None
            self._interrupted_at_seconds = (
                time.monotonic() - self._track_started_at if playing else None
            )
            logger.info("Announcing over %r", playing.get("title") if playing else None)
            try:
                device = self._ensure_device()
                device.controller.prep_app()
                device.controller.play_media_url(
                    url, content_type=content_type, stream_type="BUFFERED"
                )
            except DeviceUnavailable:
                self._clear_announcing()
                raise
            except Exception:
                logger.exception("Failed to play announcement")
                self._clear_announcing()

    def _play_current_locked(self, current_time=None):
        entry = self.queue[self.index]
        # A failed attempt must not leave the previous track's id looking like ours.
        self._current_content_id = None
        device = self._ensure_device()
        if entry.get("content_type"):
            # A Navidrome stream is already a plain audio URL; resolving it
            # through yt-dlp would fail.
            url = navidrome.stream_url(entry["id"], entry.get("format"))
            album_id = entry.get("album_id")
            media = {
                "title": entry["title"],
                "content_type": entry["content_type"],
                "thumb": navidrome.cover_url(album_id) if album_id else None,
                "stream_type": "BUFFERED",
            }
            if "cast_metadata" in entry:
                # Copied because pychromecast appends the thumb to it.
                metadata = dict(entry["cast_metadata"])
                media.update(title=metadata["title"], media_info={"metadata": metadata})
        else:
            url, media = _resolve_youtube(entry, device._cast.cast_info)
        self._load_locked(url, media, current_time)
        self._load_attempts = 1

    def _load_locked(self, url, media, current_time):
        self._current_content_id = None
        device = self._ensure_device()
        device.controller.prep_app()
        device.controller.play_media_url(url, current_time=current_time, **media)
        self._current_content_id = url
        self._loaded_at = time.monotonic()
        self._load_position = current_time
        self._track_played = False
        self._track_started_at = self._loaded_at - (current_time or 0)
        _persist(
            storage.save_queue,
            self.query,
            self.queue,
            self.index,
            url,
        )

    def _play_next_locked(self):
        self.index += 1
        self._try_play_locked()

    def _try_play_locked(self, max_attempts=20):
        """Try to play the entry at self.index, skipping unplayable ones and
        growing the queue as needed. Returns the entry that started playing,
        or None if nothing playable was found."""
        for _ in range(max_attempts):
            if self.index >= len(self.queue):
                self._grow_queue_locked()
                if self.index >= len(self.queue):
                    if not self.query:
                        self._clear_queue_locked()
                    return None
            entry = self.queue[self.index]
            try:
                self._play_current_locked()
                if self.query:
                    storage.record_play(self.query, entry["id"])
                logger.info("Playing %r", entry.get("title"))
                return entry
            except DeviceUnavailable:
                # An unreachable speaker isn't a bad track; don't skip through
                # the queue rediscovering for every entry.
                logger.warning("Speaker unavailable, aborting playback attempt")
                raise
            except CastError:
                logger.exception("Skipping unplayable track %r", entry.get("title"))
                self._reset_cast_device_locked()
                self.index += 1
            except Exception:
                logger.exception("Skipping unplayable track %r", entry.get("title"))
                self.index += 1
        return None

    def _grow_queue_locked(self):
        if not self.query:
            # Only a YouTube search can grow; an album queue ends with its last track.
            return
        seen_ids = {e["id"] for e in self.queue}
        exclude_ids = seen_ids | storage.recent_ids(self.query)
        try:
            entries = search_youtube(self.query, count=SEARCH_RESULT_COUNT, exclude_ids=exclude_ids)
        except Exception:
            logger.exception("Failed to fetch more search results for %r", self.query)
            return
        self.queue.extend(entries)

    def play_search(self, query):
        entries = search_youtube(
            query, count=SEARCH_POOL_SIZE, exclude_ids=storage.recent_ids(query)
        )
        played = self._start_queue(entries, query)
        if not played:
            raise RuntimeError(f"No playable YouTube results for {query!r}")
        return played

    def play_entries(self, entries, label):
        """Play an already-resolved, finite queue, such as a Navidrome album."""
        played = self._start_queue(entries, None)
        if not played:
            raise RuntimeError(f"No playable tracks for {label!r}")
        return played

    def _start_queue(self, entries, query):
        """Replace the queue; a None query marks it finite (no YouTube growth)."""
        with self._lock:
            self.query = query
            self.queue = list(entries)
            self.index = 0
            self._failed_tracks = 0
            self._clear_announcing()  # a fresh play supersedes any in-flight announcement
            played = self._try_play_locked()
        if not played:
            return None
        self._start_polling()
        return _track(played)

    def skip(self):
        with self._lock:
            if not (0 <= self.index < len(self.queue)):
                raise RuntimeError("Nothing is playing.")
            self._clear_announcing()
            self._failed_tracks = 0
            self.index += 1
            played = self._try_play_locked()
            if not played and self._device is not None:
                try:
                    self._device.stop()
                except Exception:
                    logger.exception("Failed to stop playback at the end of the queue")
        if not played:
            raise RuntimeError("No more tracks to play.")
        self._start_polling()
        return _track(played)

    def now_playing(self):
        with self._lock:
            if not (0 <= self.index < len(self.queue)):
                return None
            entry = self.queue[self.index]
            device = self._device
        state = None
        if device is not None:
            try:
                state = device.controller.info.get("player_state")
            except Exception:
                logger.exception("Failed to read player state")
        return _track(entry), state

    def stop(self):
        self._stop_polling()
        with self._lock:
            self._clear_queue_locked()
            try:
                self._ensure_device().stop()
            except DeviceUnavailable:
                # Always clear our own state, even if the speaker can't be reached.
                logger.warning("Speaker unavailable while stopping; cleared queue state")

    def restore(self):
        """Pick up the queue saved before a restart: reattach if the speaker is
        still playing its track, otherwise keep it quiet for skip() to continue."""
        try:
            reattached_title = self._restore_queue()
        except Exception:
            logger.exception("Failed to restore the saved queue")
            return
        if reattached_title is not None:
            logger.info("Reattached to %r after restart", reattached_title)
            self._start_polling()

    @staticmethod
    def _first_media_info(device):
        """The device's media info once known: a fresh connection reports UNKNOWN
        until its first media status arrives."""
        deadline = time.monotonic() + RESTORE_STATUS_TIMEOUT_SECONDS
        info = device.controller.info
        while info.get("player_state") in (None, "UNKNOWN") and time.monotonic() < deadline:
            time.sleep(RESTORE_STATUS_POLL_SECONDS)
            info = device.controller.info
        return info

    def _restore_queue(self):
        """The title of the track reattached to, or None when nothing is playing."""
        with self._lock:
            # Loaded under the lock so a /play during discovery isn't overwritten.
            saved = storage.load_queue()
            if saved is None:
                return None
            self.query = saved["query"]
            self.queue = saved["entries"]
            self.index = saved["index"]
            try:
                info = self._first_media_info(self._ensure_device())
            except DeviceUnavailable:
                logger.warning("Speaker unavailable; keeping the saved queue for later")
                return None
            content_id = info.get("content_id")
            playing = info.get("player_state") in ("PLAYING", "BUFFERING", "PAUSED")
            if not (
                playing and content_id and storage.content_hash(content_id) == saved["content_hash"]
            ):
                logger.info("Saved queue restored; the speaker is not playing it")
                return None
            self._current_content_id = content_id
            self._load_attempts = 1
            self._track_played = True
            self._track_started_at = time.monotonic() - (info.get("current_time") or 0)
            return self.queue[self.index].get("title")

    def volume(self):
        """The speaker volume, 0-100."""
        with self._lock:
            return self._volume_locked()

    def set_volume(self, percent):
        with self._lock:
            return self._apply_volume_locked(percent)

    def change_volume(self, delta):
        with self._lock:
            return self._apply_volume_locked(self._volume_locked() + delta)

    def _volume_locked(self):
        return round(self._ensure_device()._cast.status.volume_level * 100)

    def _apply_volume_locked(self, percent):
        level = max(0, min(100, percent))
        # The status update lags, so report the level we set rather than re-read it.
        self._ensure_device().volume(level / 100)
        return level


player = Player()
