import logging
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock

import pytest
from catt.error import CastError

import castyt
import navidrome
import storage

_REAL_STREAM_URL = navidrome.stream_url


@pytest.fixture(autouse=True)
def _fake_navidrome_urls(monkeypatch):
    monkeypatch.setattr(navidrome, "stream_url", lambda song_id, fmt=None: f"http://nav/{song_id}")
    monkeypatch.setattr(navidrome, "cover_url", lambda album_id: f"http://nav/art/{album_id}")


def _fake_entries():
    return [
        {"id": "low", "title": "Low views", "view_count": 10},
        {"id": "high", "title": "High views", "view_count": 1000},
        {"id": "mid", "title": "Mid views", "view_count": 500},
    ]


def test_search_youtube_picks_top_count_by_view_count(monkeypatch):
    monkeypatch.setattr(castyt, "_fetch_live", lambda query, fetch_count: _fake_entries())
    monkeypatch.setattr(castyt.random, "shuffle", lambda seq: None)

    results = castyt.search_youtube("query", count=2)

    assert {e["id"] for e in results} == {"high", "mid"}


def test_search_youtube_excludes_ids(monkeypatch):
    monkeypatch.setattr(castyt, "_fetch_live", lambda query, fetch_count: _fake_entries())

    results = castyt.search_youtube("query", count=3, exclude_ids={"high"})

    assert "high" not in {e["id"] for e in results}


def test_search_youtube_uses_cache_on_second_call(monkeypatch):
    pool_size = len(_fake_entries())
    monkeypatch.setattr(castyt, "SEARCH_POOL_SIZE", pool_size)
    calls = []

    def fake_fetch(query, fetch_count):
        calls.append(query)
        return _fake_entries()

    monkeypatch.setattr(castyt, "_fetch_live", fake_fetch)

    castyt.search_youtube("query", count=pool_size)
    castyt.search_youtube("query", count=pool_size)

    assert calls == ["query"]


def test_search_youtube_uses_cache_for_sparse_query(monkeypatch):
    """A query with fewer results than SEARCH_POOL_SIZE should still hit cache
    on repeat calls, as long as it has enough rows for the requested count."""
    calls = []

    def fake_fetch(query, fetch_count):
        calls.append(query)
        return _fake_entries()  # fewer than SEARCH_POOL_SIZE

    monkeypatch.setattr(castyt, "_fetch_live", fake_fetch)

    castyt.search_youtube("query", count=2)
    castyt.search_youtube("query", count=2)

    assert calls == ["query"]


def test_search_youtube_refetches_when_exclusions_exhaust_cache(monkeypatch):
    """If exclude_ids filters the cached pool down below count, search_youtube
    must fall back to a live fetch instead of returning too few results."""
    calls = []

    def fake_fetch(query, fetch_count):
        calls.append(fetch_count)
        return _fake_entries()

    monkeypatch.setattr(castyt, "_fetch_live", fake_fetch)

    castyt.search_youtube("query", count=2)
    results = castyt.search_youtube("query", count=2, exclude_ids={"high", "mid"})

    assert len(calls) == 2
    assert {e["id"] for e in results} == {"low"}


def test_search_youtube_returns_urls(monkeypatch):
    monkeypatch.setattr(castyt, "_fetch_live", lambda query, fetch_count: _fake_entries())

    results = castyt.search_youtube("query", count=1)

    assert results[0]["url"] == f"https://www.youtube.com/watch?v={results[0]['id']}"


def test_search_youtube_raises_when_no_results(monkeypatch):
    def raise_no_results(query, fetch_count):
        raise ValueError(f"No YouTube results for {query!r}")

    monkeypatch.setattr(castyt, "_fetch_live", raise_no_results)

    with pytest.raises(ValueError):
        castyt.search_youtube("nonexistent query")


class _FakeDevice:
    def __init__(self):
        self.controller = Mock()
        self._cast = Mock()
        self._cast.cast_info = "fake-cast-info"
        self.stop = Mock()


class _FakeStreamInfo:
    def __init__(self, url, cast_info=None):
        self.url = url
        self.video_url = url
        self.video_title = "Title"
        self.guessed_content_type = "audio/mpeg"
        self.video_thumbnail = None
        self.stream_type = "BUFFERED"


def _media_status(content_id=None, state="PLAYING", idle_reason=None):
    return SimpleNamespace(
        player_state=state,
        idle_reason=idle_reason,
        content_id=content_id,
    )


_FINISHED_STATUS = _media_status(state="IDLE", idle_reason="FINISHED")


def test_new_media_status_ignores_non_finished_status():
    player = castyt.Player()
    player._play_next_locked = Mock()

    player.new_media_status(SimpleNamespace(player_state="BUFFERING", idle_reason=None))

    player._play_next_locked.assert_not_called()


def test_new_media_status_ignores_idle_with_non_finished_reason():
    # Stopping media by hand reports CANCELLED/INTERRUPTED, not FINISHED; it must
    # not advance the queue (even with an active one).
    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._play_next_locked = Mock()

    player.new_media_status(
        SimpleNamespace(player_state="IDLE", idle_reason="CANCELLED", content_id="x")
    )

    player._play_next_locked.assert_not_called()


def test_new_media_status_ignores_finished_without_active_queue():
    # A FINISHED status from media the user started directly on the device (or a
    # stale session) must not make the bot start casting on its own.
    player = castyt.Player()
    player._play_next_locked = Mock()

    player.new_media_status(_FINISHED_STATUS)

    player._play_next_locked.assert_not_called()


def test_new_media_status_advances_queue_when_not_announcing():
    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"
    player._play_next_locked = Mock()

    player.new_media_status(
        SimpleNamespace(player_state="IDLE", idle_reason="FINISHED", content_id="u")
    )

    player._play_next_locked.assert_called_once()


def test_new_media_status_ignores_finished_without_content_id():
    # Without a content id there is no proof the finished media is ours.
    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"
    player._play_next_locked = Mock()

    player.new_media_status(_FINISHED_STATUS)  # content_id is None

    player._play_next_locked.assert_not_called()


def test_new_media_status_ignores_foreign_media_when_queue_active():
    # Even with an active queue, a finished session that isn't the track we
    # loaded (e.g. the user's news) must not be treated as ours to advance.
    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "https://www.youtube.com/watch?v=ours"
    player._play_next_locked = Mock()

    player.new_media_status(
        SimpleNamespace(
            player_state="IDLE", idle_reason="FINISHED", content_id="https://news.example/other"
        )
    )

    player._play_next_locked.assert_not_called()


def test_new_media_status_advances_when_content_id_matches():
    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "https://www.youtube.com/watch?v=ours"
    player._play_next_locked = Mock()

    player.new_media_status(
        SimpleNamespace(
            player_state="IDLE",
            idle_reason="FINISHED",
            content_id="https://www.youtube.com/watch?v=ours",
        )
    )

    player._play_next_locked.assert_called_once()


def _player_with_device(monkeypatch):
    fake_device = _FakeDevice()
    monkeypatch.setattr(castyt, "_get_device", lambda: fake_device)
    player = castyt.Player()
    player._ensure_device()
    listener = fake_device._cast.media_controller.register_status_listener.call_args.args[0]
    return player, listener


def test_media_status_listener_does_not_block_on_playback_lock(monkeypatch):
    # play_search/announce hold _lock while blocked on socket responses, and the
    # listener runs on that same socket thread, so handling a status inline would
    # stall the load it is waiting for.
    player, listener = _player_with_device(monkeypatch)
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"
    player._play_next_locked = Mock()

    player._lock.acquire()
    try:
        caller = threading.Thread(
            target=listener.new_media_status,
            args=(_media_status(content_id="u", state="IDLE", idle_reason="FINISHED"),),
            daemon=True,
        )
        caller.start()
        caller.join(1.0)
        assert not caller.is_alive(), "status handling blocked on the playback lock"
        player._play_next_locked.assert_not_called()
    finally:
        player._lock.release()

    player._status_dispatcher.drain()
    player._play_next_locked.assert_called_once()


def test_status_dispatcher_snapshots_status_before_handling(monkeypatch):
    # pychromecast rewrites one MediaStatus in place and fires listeners with it,
    # so a queued reference would change under the worker while it waits for the
    # lock, losing the status it was queued for.
    player, listener = _player_with_device(monkeypatch)
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"
    player._play_next_locked = Mock()

    status = _media_status(content_id="u", state="IDLE", idle_reason="FINISHED")
    player._lock.acquire()
    try:
        listener.new_media_status(status)
        status.content_id = "other"  # the device's next update, same object
    finally:
        player._lock.release()

    player._status_dispatcher.drain()
    player._play_next_locked.assert_called_once()


def test_new_media_status_resumes_after_announcement():
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=first"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._interrupted_at_seconds = 12.3
    player._play_current_locked = Mock()
    player._play_next_locked = Mock()

    player.new_media_status(
        _media_status(
            content_id="http://host/announce.mp3?t=first", state="IDLE", idle_reason="FINISHED"
        )
    )

    player._play_current_locked.assert_called_once_with(current_time=12.3)
    assert player._announcing_content_id is None
    player._play_next_locked.assert_not_called()


def test_new_media_status_ignores_finish_of_replaced_announcement(monkeypatch):
    # A replaced announcement's FINISHED can arrive after the replacement loaded.
    # Its URL differs, so it must neither resume nor clear the new announcement.
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=second"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._interrupted_at_seconds = 12.3
    player._play_current_locked = Mock()
    player._try_play_locked = Mock()

    player.new_media_status(
        _media_status(
            content_id="http://host/announce.mp3?t=first", state="IDLE", idle_reason="FINISHED"
        )
    )

    player._play_current_locked.assert_not_called()
    player._try_play_locked.assert_not_called()
    assert player._announcing_content_id == "http://host/announce.mp3?t=second"


def test_new_media_status_ignores_finish_of_media_while_announcing():
    # The user replaced the announcement with their own media, so the interrupted
    # track must not resume over it.
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=first"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._interrupted_at_seconds = 12.3
    player._play_current_locked = Mock()
    player._try_play_locked = Mock()

    player.new_media_status(
        SimpleNamespace(
            player_state="IDLE",
            idle_reason="FINISHED",
            content_id="http://news.example/other",
        )
    )

    player._play_current_locked.assert_not_called()
    player._try_play_locked.assert_not_called()


def test_new_media_status_resets_device_on_cast_error_resuming():
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._interrupted_at_seconds = 0.0
    player._play_current_locked = Mock(side_effect=CastError("fail"))
    player._reset_cast_device_locked = Mock()
    player._try_play_locked = Mock()

    player.new_media_status(
        SimpleNamespace(
            player_state="IDLE", idle_reason="FINISHED", content_id="http://host/announce.mp3"
        )
    )

    player._reset_cast_device_locked.assert_called_once()
    assert player.index == 1
    player._try_play_locked.assert_called_once()


def test_new_media_status_falls_back_without_reset_on_generic_error_resuming():
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._interrupted_at_seconds = 0.0
    player._play_current_locked = Mock(side_effect=RuntimeError("boom"))
    player._reset_cast_device_locked = Mock()
    player._try_play_locked = Mock()

    player.new_media_status(
        SimpleNamespace(
            player_state="IDLE", idle_reason="FINISHED", content_id="http://host/announce.mp3"
        )
    )

    player._reset_cast_device_locked.assert_not_called()
    assert player.index == 1
    player._try_play_locked.assert_called_once()


def test_playing_a_track_is_logged(monkeypatch, caplog):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)
    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "Da Funk", "url": "u"}]
    player.index = 0

    with caplog.at_level(logging.INFO, logger="castyt"):
        player._try_play_locked()

    assert "Playing 'Da Funk'" in caplog.text


def test_resume_after_announcement_is_logged(caplog):
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=first"
    player.queue = [{"id": "a", "title": "Da Funk", "url": "u"}]
    player.index = 0
    player._interrupted_at_seconds = 12.3
    player._play_current_locked = Mock()

    with caplog.at_level(logging.INFO, logger="castyt"):
        player.new_media_status(
            _media_status(
                content_id="http://host/announce.mp3?t=first", state="IDLE", idle_reason="FINISHED"
            )
        )

    assert "Resumed 'Da Funk' at 12.3s" in caplog.text


def test_idle_status_while_announcing_is_logged(caplog):
    # An idle status with no terminal meaning is otherwise invisible, and it is the
    # only clue when an announcement ends early.
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=first"

    with caplog.at_level(logging.INFO, logger="castyt"):
        player.new_media_status(
            _media_status(content_id="http://host/x.mp3", state="IDLE", idle_reason="INTERRUPTED")
        )

    assert "Idle (INTERRUPTED) while announcing" in caplog.text


def test_announce_logs_the_track_it_interrupts(monkeypatch, caplog):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    player = castyt.Player()
    player.queue = [{"id": "a", "title": "Da Funk", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"

    with caplog.at_level(logging.INFO, logger="castyt"):
        player.announce("http://host/announce.mp3?t=first")

    assert "Announcing over 'Da Funk'" in caplog.text


def test_failed_announcement_resumes_the_track():
    # A media the device gives up on never sends FINISHED, so the queue would stay
    # interrupted forever.
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=first"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._interrupted_at_seconds = 12.3
    player._play_current_locked = Mock()

    player.new_media_status(
        _media_status(
            content_id="http://host/announce.mp3?t=first", state="IDLE", idle_reason="ERROR"
        )
    )

    player._play_current_locked.assert_called_once_with(current_time=12.3)
    assert player._announcing_content_id is None


def test_failed_media_of_other_content_does_not_resume():
    # The ERROR may belong to media we never loaded, so it is not ours to end.
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=first"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._play_current_locked = Mock()

    player.new_media_status(
        _media_status(content_id="http://news.example/other", state="IDLE", idle_reason="ERROR")
    )

    player._play_current_locked.assert_not_called()
    assert player._announcing_content_id == "http://host/announce.mp3?t=first"


def test_live_zeroconf_is_stubbed_offline():
    # conftest swaps in a stand-in; a real Zeroconf opens multicast sockets
    # even when nothing is ever browsed.
    assert getattr(castyt.zeroconf.Zeroconf, "offline", False)


def test_ensure_device_injects_live_zeroconf(monkeypatch):
    fake_device = _FakeDevice()
    sentinel_zconf = object()
    monkeypatch.setattr(castyt, "_get_device", lambda: fake_device)
    monkeypatch.setattr(castyt.zeroconf, "Zeroconf", lambda: sentinel_zconf)
    player = castyt.Player()

    player._ensure_device()

    assert player._device is fake_device
    assert fake_device._cast.socket_client.zconf is sentinel_zconf
    fake_device._cast.media_controller.register_status_listener.assert_called_once_with(
        player._status_dispatcher
    )


def test_ensure_device_reuses_zeroconf_after_reset(monkeypatch):
    devices = [_FakeDevice(), _FakeDevice()]
    first_zconf = object()
    second_zconf = object()
    call_count = 0

    def fake_zeroconf():
        nonlocal call_count
        call_count += 1
        return first_zconf if call_count == 1 else second_zconf

    monkeypatch.setattr(castyt, "_get_device", Mock(side_effect=devices))
    monkeypatch.setattr(castyt.zeroconf, "Zeroconf", fake_zeroconf)
    player = castyt.Player()

    player._ensure_device()
    player._reset_cast_device_locked()
    player._ensure_device()

    assert devices[1]._cast.socket_client.zconf is first_zconf
    assert call_count == 1


def test_announce_captures_interrupted_position_and_plays_url(monkeypatch):
    player = castyt.Player()
    fake_device = _FakeDevice()
    monkeypatch.setattr(castyt, "_get_device", lambda: fake_device)
    monkeypatch.setattr(castyt.time, "monotonic", lambda: 105.0)
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"
    player._track_started_at = 100.0

    player.announce("http://host/audio.mp3")

    assert player._interrupted_at_seconds == 5.0
    assert player._announcing_content_id == "http://host/audio.mp3"
    fake_device.controller.play_media_url.assert_called_once_with(
        "http://host/audio.mp3", content_type="audio/mpeg", stream_type="BUFFERED"
    )


def test_announce_clears_announcing_flag_on_failure(monkeypatch):
    player = castyt.Player()
    fake_device = _FakeDevice()
    fake_device.controller.play_media_url.side_effect = RuntimeError("boom")
    monkeypatch.setattr(castyt, "_get_device", lambda: fake_device)

    player.announce("http://host/audio.mp3")

    assert player._announcing_content_id is None


def test_announce_clears_state_and_reraises_on_device_unavailable(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", Mock(side_effect=castyt.DeviceUnavailable("nope")))
    player = castyt.Player()
    player._announcing_content_id = "old"

    with pytest.raises(castyt.DeviceUnavailable):
        player.announce("http://host/audio.mp3")

    assert player._announcing_content_id is None


def test_try_play_locked_records_play_on_success(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)
    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0

    entry = player._try_play_locked()

    assert entry["id"] == "a"
    assert storage.recent_ids("daft punk") == {"a"}


def test_try_play_locked_skips_entry_on_cast_error(monkeypatch):
    devices = [_FakeDevice(), _FakeDevice()]
    devices[0].controller.play_media_url.side_effect = CastError("fail")
    monkeypatch.setattr(castyt, "_get_device", Mock(side_effect=devices))
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)

    player = castyt.Player()
    player.query = "q"
    player.queue = [
        {"id": "a", "title": "A", "url": "u1"},
        {"id": "b", "title": "B", "url": "u2"},
    ]
    player.index = 0

    entry = player._try_play_locked()

    assert entry["id"] == "b"
    assert player.index == 1
    devices[0]._cast.disconnect.assert_called_once_with(timeout=0)


def test_try_play_locked_skips_entry_on_generic_error_without_reset(monkeypatch):
    # A generic exception (unlike CastError) doesn't reset the device, so the
    # same device instance is reused for the next attempt.
    device = _FakeDevice()
    device.controller.play_media_url.side_effect = [RuntimeError("boom"), None]
    monkeypatch.setattr(castyt, "_get_device", lambda: device)
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)

    player = castyt.Player()
    player.query = "q"
    player.queue = [
        {"id": "a", "title": "A", "url": "u1"},
        {"id": "b", "title": "B", "url": "u2"},
    ]
    player.index = 0

    entry = player._try_play_locked()

    assert entry["id"] == "b"
    assert player.index == 1
    device._cast.disconnect.assert_not_called()


def test_try_play_locked_returns_none_when_exhausted(monkeypatch):
    fake_device = _FakeDevice()
    fake_device.controller.play_media_url.side_effect = RuntimeError("boom")
    monkeypatch.setattr(castyt, "_get_device", lambda: fake_device)
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)

    player = castyt.Player()
    player.query = "q"
    player.queue = [
        {"id": "a", "title": "A", "url": "u1"},
        {"id": "b", "title": "B", "url": "u2"},
    ]
    player.index = 0
    player._grow_queue_locked = Mock()

    result = player._try_play_locked(max_attempts=5)

    assert result is None
    player._grow_queue_locked.assert_called_once()


def test_grow_queue_locked_excludes_queued_and_recent_ids(monkeypatch):
    storage.record_play("q", "recent-1")
    calls = []

    def fake_search_youtube(query, count, exclude_ids=frozenset()):
        calls.append((query, count, exclude_ids))
        return [{"id": "new", "title": "New", "url": "u"}]

    monkeypatch.setattr(castyt, "search_youtube", fake_search_youtube)

    player = castyt.Player()
    player.query = "q"
    player.queue = [{"id": "already-queued", "title": "X", "url": "u"}]

    player._grow_queue_locked()

    assert len(calls) == 1
    _, count, exclude_ids = calls[0]
    assert count == castyt.SEARCH_RESULT_COUNT
    assert exclude_ids == {"already-queued", "recent-1"}
    assert player.queue[-1]["id"] == "new"


def test_grow_queue_locked_swallows_search_errors(monkeypatch):
    def raise_error(query, count, exclude_ids=frozenset()):
        raise RuntimeError("network down")

    monkeypatch.setattr(castyt, "search_youtube", raise_error)

    player = castyt.Player()
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]

    player._grow_queue_locked()  # must not raise

    assert len(player.queue) == 1


def test_grow_queue_locked_noop_without_query(monkeypatch):
    # A None/empty query must never become a live "ytsearchN:None" search.
    calls = []

    def fake_search_youtube(query, count, exclude_ids=frozenset()):
        calls.append(query)
        return [{"id": "new", "title": "New", "url": "u"}]

    monkeypatch.setattr(castyt, "search_youtube", fake_search_youtube)

    player = castyt.Player()
    player.query = None
    player.queue = []

    player._grow_queue_locked()

    assert calls == []
    assert player.queue == []


def test_play_current_locked_records_content_id(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)
    player = castyt.Player()
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u1"}]
    player.index = 0

    player._play_current_locked()

    assert player._current_content_id == "u1"


def test_play_current_locked_clears_ownership_id_on_failure(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", Mock(side_effect=castyt.DeviceUnavailable("nope")))
    player = castyt.Player()
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "stale"

    with pytest.raises(castyt.DeviceUnavailable):
        player._play_current_locked()

    assert player._current_content_id is None


def test_play_search_raises_when_nothing_playable(monkeypatch):
    monkeypatch.setattr(
        castyt, "search_youtube", lambda query, count=0, exclude_ids=frozenset(): _fake_entries()
    )
    player = castyt.Player()
    player._try_play_locked = Mock(return_value=None)

    with pytest.raises(RuntimeError):
        player.play_search("some query")


def test_stop_resets_player_state(monkeypatch):
    fake_device = _FakeDevice()
    monkeypatch.setattr(castyt, "_get_device", lambda: fake_device)

    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=abc"
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0

    player.stop()

    assert player.query is None
    assert player.queue == []
    assert player.index == -1
    assert player._announcing_content_id is None
    fake_device.stop.assert_called_once()


def test_get_device_uses_the_configured_name(monkeypatch):
    monkeypatch.setenv("NEST_DEVICE_NAME", "Cucinino")
    monkeypatch.setattr(castyt, "CattDevice", Mock(return_value=Mock()))

    castyt._get_device()

    castyt.CattDevice.assert_called_once_with("Cucinino")


def test_get_device_discovers_a_cast_when_no_name_is_set(monkeypatch):
    monkeypatch.delenv("NEST_DEVICE_NAME", raising=False)
    monkeypatch.setattr(
        castyt,
        "get_cast_infos",
        lambda: [
            SimpleNamespace(friendly_name="Cucinino", host="192.168.1.50"),
            SimpleNamespace(friendly_name="Salotto", host="192.168.1.60"),
        ],
    )
    monkeypatch.setattr(castyt, "CattDevice", Mock(return_value=Mock()))

    castyt._get_device()

    castyt.CattDevice.assert_called_once_with(ip_addr="192.168.1.50")


def test_get_device_raises_device_unavailable_when_no_cast_is_found(monkeypatch):
    monkeypatch.delenv("NEST_DEVICE_NAME", raising=False)
    monkeypatch.setattr(castyt, "DISCOVERY_RETRIES", 1)
    monkeypatch.setattr(castyt, "get_cast_infos", lambda: [])

    with pytest.raises(castyt.DeviceUnavailable):
        castyt._get_device()


def test_get_device_raises_device_unavailable(monkeypatch):
    monkeypatch.setenv("NEST_DEVICE_NAME", "Cucinino")
    monkeypatch.setattr(castyt, "DISCOVERY_RETRIES", 2)
    monkeypatch.setattr(castyt.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(castyt, "CattDevice", Mock(side_effect=CastError("nope")))

    with pytest.raises(castyt.DeviceUnavailable):
        castyt._get_device()


def test_try_play_locked_aborts_on_device_unavailable(monkeypatch):
    # A discovery/transport failure must not be mistaken for an unplayable track:
    # no index advance, no per-entry rediscovery, just abort.
    player = castyt.Player()
    player.query = "q"
    player.queue = [
        {"id": "a", "title": "A", "url": "u1"},
        {"id": "b", "title": "B", "url": "u2"},
    ]
    player.index = 0
    player._play_current_locked = Mock(side_effect=castyt.DeviceUnavailable("nope"))
    player._reset_cast_device_locked = Mock()
    player._grow_queue_locked = Mock()

    with pytest.raises(castyt.DeviceUnavailable):
        player._try_play_locked()

    assert player.index == 0
    player._reset_cast_device_locked.assert_not_called()
    player._grow_queue_locked.assert_not_called()


def test_new_media_status_swallows_device_unavailable():
    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"
    player._play_next_locked = Mock(side_effect=castyt.DeviceUnavailable("nope"))

    player.new_media_status(
        SimpleNamespace(player_state="IDLE", idle_reason="FINISHED", content_id="u")
    )  # must not raise into the callback thread

    player._play_next_locked.assert_called_once()


def test_stop_clears_state_when_device_unavailable(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", Mock(side_effect=castyt.DeviceUnavailable("nope")))
    player = castyt.Player()
    player._announcing_content_id = "http://host/announce.mp3?t=abc"
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0

    player.stop()  # must not raise

    assert player.query is None
    assert player.queue == []
    assert player.index == -1


def test_poll_heartbeat_detects_external_stop(monkeypatch):
    # When the device has stopped externally (reboot, crash, etc.), the
    # heartbeat must clear the queue so the bot doesn't resume the old track
    # on the next announcement.
    device = _FakeDevice()
    device.controller.info = {"player_state": "IDLE", "content_id": None}
    monkeypatch.setattr(castyt, "_get_device", lambda: device)

    player = castyt.Player()
    player.query = "daft punk"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._track_started_at = 100.0
    player._current_content_id = "u"
    player._ensure_device()

    player._poll_heartbeat()

    assert player.query is None
    assert player.queue == []
    assert player.index == -1


@pytest.mark.parametrize("idle_reason", ["FINISHED", "ERROR"])
def test_poll_heartbeat_leaves_a_track_that_ended_to_the_status_listener(idle_reason):
    # The device reports IDLE for the track that finished or failed until the
    # status listener has loaded the next one, or a new link for the same one.
    device = _FakeDevice()
    device.controller.info = {
        "player_state": "IDLE",
        "idle_reason": idle_reason,
        "content_id": "u",
    }
    player = castyt.Player()
    player._device = device
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"

    player._poll_heartbeat()

    assert player.query == "q"
    assert len(player.queue) == 1


@pytest.mark.parametrize("idle_reason", ["CANCELLED", "INTERRUPTED"])
def test_poll_heartbeat_clears_the_queue_when_the_track_was_stopped(idle_reason):
    # The receiver keeps the content id when someone stops our track, so a
    # matching id alone means nothing.
    device = _FakeDevice()
    device.controller.info = {
        "player_state": "IDLE",
        "idle_reason": idle_reason,
        "content_id": "u",
    }
    player = castyt.Player()
    player._device = device
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"

    player._poll_heartbeat()

    assert player.query is None
    assert player.queue == []
    assert player.index == -1


def test_poll_heartbeat_keeps_the_queue_right_after_resuming(monkeypatch):
    # Until the receiver reports the resumed load, its cached status is still
    # the finished announcement's, which looks like an external stop.
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)
    device = _FakeDevice()
    device.controller.info = {
        "player_state": "IDLE",
        "idle_reason": "FINISHED",
        "content_id": "http://host/a.mp3?t=1",
    }
    player = castyt.Player()
    player._device = device
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._announcing_content_id = "http://host/a.mp3?t=1"
    player._interrupted_at_seconds = 91.9

    player.new_media_status(
        _media_status(content_id="http://host/a.mp3?t=1", state="IDLE", idle_reason="FINISHED")
    )
    player._poll_heartbeat()

    assert player.query == "q"
    assert player.queue == [{"id": "a", "title": "A", "url": "u"}]
    assert player.index == 0


def test_poll_heartbeat_skips_while_announcing():
    device = _FakeDevice()
    device.controller.info = {"player_state": "IDLE", "content_id": "http://host/a.mp3"}
    player = castyt.Player()
    player._device = device
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._current_content_id = "u"
    player._announcing_content_id = "http://host/a.mp3"

    player._poll_heartbeat()

    assert player.query == "q"
    assert player._announcing_content_id == "http://host/a.mp3"


def test_poll_heartbeat_does_nothing_when_playing():
    device = _FakeDevice()
    device.controller.info = {"player_state": "PLAYING", "content_id": "u"}
    player = castyt.Player()
    player._device = device
    player.query = "q"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._track_started_at = 100.0

    player._poll_heartbeat()

    assert player.query == "q"
    assert player.index == 0


def test_poll_heartbeat_does_nothing_without_queue():
    player = castyt.Player()
    player.query = None
    player.queue = []
    player.index = -1

    player._poll_heartbeat()

    assert player.index == -1


def test_start_polling_starts_the_worker():
    player = castyt.Player()

    player._start_polling()
    try:
        assert player._poll_thread is not None
        assert player._poll_thread.is_alive()
    finally:
        player._stop_polling()


def test_start_polling_keeps_a_single_worker():
    player = castyt.Player()

    player._start_polling()
    worker = player._poll_thread
    player._start_polling()
    try:
        assert player._poll_thread is worker
    finally:
        player._stop_polling()


def test_stop_polling_interrupts_the_wait_between_checks():
    player = castyt.Player()

    player._start_polling()
    worker = player._poll_thread
    player._stop_polling()

    assert not worker.is_alive()
    assert player._poll_thread is None


def test_play_search_starts_polling_on_success(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)
    monkeypatch.setattr(
        castyt,
        "search_youtube",
        lambda query, count=0, exclude_ids=frozenset(): [{"id": "a", "title": "A", "url": "u"}],
    )

    player = castyt.Player()
    try:
        player.play_search("daft punk")
        assert player._poll_thread is not None
    finally:
        player._stop_polling()


def test_stop_stops_polling(monkeypatch, caplog):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())

    player = castyt.Player()
    player._start_polling()
    worker = player._poll_thread

    with caplog.at_level(logging.INFO, logger="castyt"):
        player.stop()

    assert not worker.is_alive()
    assert player._poll_thread is None


def test_resume_after_announcement_when_device_reports_idle():
    # The receiver reports IDLE for the announcement it has just finished, so the
    # device state alone cannot tell a normal ending from an external stop.
    device = _FakeDevice()
    device.controller.info.get.return_value = "IDLE"
    player = castyt.Player()
    player._device = device
    player._announcing_content_id = "http://host/announce.mp3?t=first"
    player.queue = [{"id": "a", "title": "A", "url": "u"}]
    player.index = 0
    player._interrupted_at_seconds = 12.3
    player._play_current_locked = Mock()

    player.new_media_status(
        _media_status(
            content_id="http://host/announce.mp3?t=first",
            state="IDLE",
            idle_reason="FINISHED",
        )
    )

    player._play_current_locked.assert_called_once_with(current_time=12.3)
    assert player._announcing_content_id is None


_NAVIDROME_STREAM = "http://navidrome/rest/stream.view?id=s1&u=me&t=secrettoken&s=salt"
_NAVIDROME_ENTRY = {
    "id": "s1",
    "title": "One More Time",
    "content_type": "audio/mpeg",
    "cast_metadata": {
        "metadataType": 3,
        "title": "One More Time",
        "artist": "Daft Punk",
        "albumName": "Discovery",
    },
    "album_id": "a1",
}


def _navidrome_player(index=0):
    player = castyt.Player()
    player.queue = [dict(_NAVIDROME_ENTRY)]
    player.index = index
    return player


def test_play_entries_plays_a_direct_url_without_yt_dlp(monkeypatch):
    device = _FakeDevice()
    monkeypatch.setattr(castyt, "_get_device", lambda: device)
    monkeypatch.setattr(castyt, "StreamInfo", Mock(side_effect=AssertionError("used yt-dlp")))
    entries = [dict(_NAVIDROME_ENTRY)]
    player = castyt.Player()
    try:
        track = player.play_entries(entries, "Discovery")
    finally:
        player._stop_polling()

    assert track == castyt.Track("One More Time", None, "a1")
    assert player.query is None
    assert player.queue == entries
    assert player.index == 0
    assert player._current_content_id == "http://nav/s1"
    device.controller.play_media_url.assert_called_once_with(
        "http://nav/s1",
        title="One More Time",
        content_type="audio/mpeg",
        thumb="http://nav/art/a1",
        stream_type="BUFFERED",
        current_time=None,
        media_info={"metadata": _NAVIDROME_ENTRY["cast_metadata"]},
    )
    sent = device.controller.play_media_url.call_args.kwargs["media_info"]["metadata"]
    assert sent is not entries[0]["cast_metadata"]


def test_play_entries_rejects_an_empty_queue():
    player = castyt.Player()

    with pytest.raises(RuntimeError):
        player.play_entries([], "Empty album")


def test_play_entries_raises_when_nothing_plays(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", Mock(side_effect=castyt.DeviceUnavailable("nope")))
    player = castyt.Player()

    with pytest.raises(castyt.DeviceUnavailable):
        player.play_entries([dict(_NAVIDROME_ENTRY)], "Discovery")


def test_try_play_locked_clears_the_queue_at_the_end_of_a_navidrome_album():
    player = _navidrome_player(index=1)

    assert player._try_play_locked() is None

    assert player.queue == []
    assert player.index == -1


def test_finished_navidrome_track_at_the_end_clears_the_queue():
    player = _navidrome_player()
    player._current_content_id = _NAVIDROME_STREAM

    player.new_media_status(
        _media_status(content_id=_NAVIDROME_STREAM, state="IDLE", idle_reason="FINISHED")
    )

    assert player.queue == []
    assert player.index == -1


def test_skip_past_the_end_stops_the_device_and_clears_state():
    device = _FakeDevice()
    player = _navidrome_player()
    player._device = device

    with pytest.raises(RuntimeError, match="No more tracks"):
        player.skip()

    device.stop.assert_called_once()
    assert player.queue == []
    assert player.index == -1


def test_now_playing_hides_navidrome_stream_urls():
    device = _FakeDevice()
    device.controller.info = {"player_state": "PLAYING"}
    player = _navidrome_player()
    player._device = device

    assert player.now_playing() == (("One More Time", None, "a1"), "PLAYING")


def test_now_playing_keeps_youtube_urls():
    player = castyt.Player()
    player.queue = [{"id": "a", "title": "A", "url": "https://youtube/watch"}]
    player.index = 0

    assert player.now_playing() == (("A", "https://youtube/watch", None), None)


def test_play_search_keeps_the_query_to_grow_the_queue(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    monkeypatch.setattr(castyt, "StreamInfo", _FakeStreamInfo)
    monkeypatch.setattr(
        castyt,
        "search_youtube",
        lambda query, count=0, exclude_ids=frozenset(): [{"id": "a", "title": "A", "url": "u"}],
    )
    player = castyt.Player()
    try:
        player.play_search("daft punk")
        assert player.query == "daft punk"
    finally:
        player._stop_polling()


def test_resume_seeks_into_a_navidrome_track_after_announcement(monkeypatch):
    device = _FakeDevice()
    monkeypatch.setattr(castyt, "_get_device", lambda: device)
    player = _navidrome_player()
    player._announcing_content_id = "http://host/announce.mp3?t=first"
    player._interrupted_at_seconds = 120.0

    player.new_media_status(
        _media_status(
            content_id="http://host/announce.mp3?t=first", state="IDLE", idle_reason="FINISHED"
        )
    )

    assert device.controller.play_media_url.call_args.kwargs["current_time"] == 120.0


def test_navidrome_plays_are_not_recorded_in_youtube_history(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    player = castyt.Player()
    try:
        player.play_entries([dict(_NAVIDROME_ENTRY)], "Discovery")
    finally:
        player._stop_polling()

    assert storage.recent_ids("Discovery") == set()
    assert storage.recent_ids(None) == set()


def test_content_id_logs_hide_stream_credentials(caplog):
    player = _navidrome_player()
    player._current_content_id = "http://navidrome/rest/stream.view?id=s0&t=othertoken"
    caplog.set_level(logging.INFO, logger="castyt")

    player.new_media_status(
        _media_status(content_id=_NAVIDROME_STREAM, state="IDLE", idle_reason="FINISHED")
    )
    player._announcing_content_id = "http://host/announce.mp3?t=first"
    player.new_media_status(
        _media_status(content_id=_NAVIDROME_STREAM, state="IDLE", idle_reason="FINISHED")
    )
    player.new_media_status(
        _media_status(content_id=_NAVIDROME_STREAM, state="IDLE", idle_reason="CANCELLED")
    )

    assert "navidrome/rest/stream.view" in caplog.text
    assert "secrettoken" not in caplog.text


def test_skip_reports_the_album_of_the_next_track(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    player = castyt.Player()
    player.queue = [
        dict(_NAVIDROME_ENTRY),
        {**_NAVIDROME_ENTRY, "id": "s2", "title": "Aerodynamic"},
    ]
    player.index = 0

    assert player.skip() == ("Aerodynamic", None, "a1")


def _nav_entry(id):
    return {"id": id, "title": id.upper(), "content_type": "audio/mpeg"}


def _device_reporting(**info):
    device = _FakeDevice()
    device.controller.info = info
    return device


def _restored_player(monkeypatch, saved_content_id="http://nav/a", **info):
    """A player with a saved two-track queue to restore, the speaker reporting `info`."""
    storage.save_queue(None, [_nav_entry("a"), _nav_entry("b")], 0, saved_content_id)
    device = _device_reporting(**info)
    monkeypatch.setattr(castyt, "_get_device", lambda: device)
    player = castyt.Player()
    start_polling = Mock()
    monkeypatch.setattr(player, "_start_polling", start_polling)
    return player, device, start_polling


def test_playing_saves_the_queue_and_stop_clears_it(monkeypatch):
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    player = castyt.Player()
    monkeypatch.setattr(player, "_start_polling", Mock())
    entries = [_nav_entry("a"), _nav_entry("b")]

    player.play_entries(entries, "album")
    player.skip()

    assert storage.load_queue() == {
        "query": None,
        "entries": entries,
        "index": 1,
        "content_hash": storage.content_hash("http://nav/b"),
    }

    player.stop()

    assert storage.load_queue() is None


def test_restore_without_a_saved_queue_does_not_connect(monkeypatch):
    get_device = Mock()
    monkeypatch.setattr(castyt, "_get_device", get_device)

    castyt.Player().restore()

    get_device.assert_not_called()


def test_restore_reattaches_to_the_track_still_playing(monkeypatch):
    player, device, start_polling = _restored_player(
        monkeypatch, player_state="PLAYING", content_id="http://nav/a", current_time=30
    )

    player.restore()

    start_polling.assert_called_once()
    device.controller.play_media_url.assert_not_called()
    player.new_media_status(_media_status("http://nav/a", state="IDLE", idle_reason="FINISHED"))
    assert device.controller.play_media_url.call_args.args[0] == "http://nav/b"


def test_restore_keeps_the_queue_quiet_when_the_speaker_is_idle(monkeypatch):
    player, device, start_polling = _restored_player(
        monkeypatch, player_state="IDLE", content_id=None
    )

    player.restore()

    device.controller.play_media_url.assert_not_called()
    player.skip()
    assert device.controller.play_media_url.call_args.args[0] == "http://nav/b"


def test_restore_keeps_the_queue_when_the_speaker_is_unreachable(monkeypatch):
    storage.save_queue("daft punk", [_nav_entry("a"), _nav_entry("b")], 0, "http://nav/a")
    monkeypatch.setattr(castyt, "_get_device", Mock(side_effect=castyt.DeviceUnavailable("nope")))
    player = castyt.Player()

    player.restore()

    assert player.query == "daft punk"
    assert [entry["id"] for entry in player.queue] == ["a", "b"]
    assert player.index == 0


def _player_at_volume(monkeypatch, level):
    fake_device = _FakeDevice()
    fake_device.volume = Mock()
    fake_device._cast.status = SimpleNamespace(volume_level=level)
    monkeypatch.setattr(castyt, "_get_device", lambda: fake_device)
    return castyt.Player(), fake_device


def test_volume_reads_the_device_level_as_a_percentage(monkeypatch):
    player, _ = _player_at_volume(monkeypatch, 0.42)

    assert player.volume() == 42


def test_set_volume_sets_the_device_level(monkeypatch):
    player, device = _player_at_volume(monkeypatch, 0.5)

    assert player.set_volume(30) == 30
    device.volume.assert_called_once_with(0.3)


@pytest.mark.parametrize(
    ("level", "delta", "expected"), [(0.95, 10, 100), (0.05, -10, 0), (0.4, 10, 50)]
)
def test_change_volume_clamps_to_the_valid_range(monkeypatch, level, delta, expected):
    player, device = _player_at_volume(monkeypatch, level)

    assert player.change_volume(delta) == expected
    device.volume.assert_called_once_with(expected / 100)


def test_set_volume_clamps_out_of_range_levels(monkeypatch):
    player, device = _player_at_volume(monkeypatch, 0.5)

    assert player.set_volume(150) == 100
    device.volume.assert_called_once_with(1.0)


def test_restore_waits_for_the_first_media_status(monkeypatch):
    storage.save_queue(None, [_nav_entry("a"), _nav_entry("b")], 0, "http://nav/a")
    device = _FakeDevice()
    type(device.controller).info = PropertyMock(
        side_effect=[
            {"player_state": "UNKNOWN", "content_id": None},
            {"player_state": "PLAYING", "content_id": "http://nav/a", "current_time": 30},
        ]
    )
    monkeypatch.setattr(castyt, "_get_device", lambda: device)
    monkeypatch.setattr(castyt, "RESTORE_STATUS_POLL_SECONDS", 0)
    player = castyt.Player()
    start_polling = Mock()
    monkeypatch.setattr(player, "_start_polling", start_polling)

    player.restore()

    start_polling.assert_called_once()
    assert player._current_content_id == "http://nav/a"


def test_restore_stops_waiting_for_a_status_that_never_comes(monkeypatch):
    monkeypatch.setattr(castyt, "RESTORE_STATUS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(castyt, "RESTORE_STATUS_POLL_SECONDS", 0.01)
    player, device, start_polling = _restored_player(
        monkeypatch, player_state="UNKNOWN", content_id=None
    )

    player.restore()

    start_polling.assert_not_called()
    assert [entry["id"] for entry in player.queue] == ["a", "b"]


def _broken_db(monkeypatch, name):
    monkeypatch.setattr(
        storage, name, Mock(side_effect=sqlite3.OperationalError("database is locked"))
    )


def test_stop_reaches_the_speaker_when_the_database_fails(monkeypatch):
    device = _FakeDevice()
    monkeypatch.setattr(castyt, "_get_device", lambda: device)
    _broken_db(monkeypatch, "clear_queue")
    player = castyt.Player()
    player.queue = [_nav_entry("a")]
    player.index = 0

    player.stop()

    device.stop.assert_called_once()
    assert player.queue == []


def test_a_database_failure_does_not_skip_a_playing_track(monkeypatch):
    device = _FakeDevice()
    monkeypatch.setattr(castyt, "_get_device", lambda: device)
    _broken_db(monkeypatch, "save_queue")
    player = castyt.Player()
    monkeypatch.setattr(player, "_start_polling", Mock())

    track = player.play_entries([_nav_entry("a"), _nav_entry("b")], "album")

    assert track.title == "A"
    assert player.index == 0
    device.controller.play_media_url.assert_called_once()


def test_next_on_a_quietly_restored_queue_starts_the_heartbeat(monkeypatch):
    player, device, start_polling = _restored_player(
        monkeypatch, player_state="IDLE", content_id=None
    )
    player.restore()

    player.skip()

    start_polling.assert_called_once()


def test_an_announcement_does_not_start_a_quietly_restored_queue(monkeypatch):
    player, device, start_polling = _restored_player(
        monkeypatch, player_state="IDLE", content_id=None
    )
    player.restore()
    announcement = "http://host/announce.mp3?t=1"

    player.announce(announcement)
    player.new_media_status(_media_status(announcement, state="IDLE", idle_reason="FINISHED"))

    played = [call.args[0] for call in device.controller.play_media_url.call_args_list]
    assert played == [announcement]


def test_the_saved_queue_holds_no_stream_credentials(monkeypatch):
    monkeypatch.setattr(
        navidrome, "stream_url", lambda song_id, fmt=None: f"http://nav/{song_id}?t=secret"
    )
    monkeypatch.setattr(castyt, "_get_device", lambda: _FakeDevice())
    player = castyt.Player()
    monkeypatch.setattr(player, "_start_polling", Mock())

    player.play_entries([_nav_entry("a"), _nav_entry("b")], "album")

    with storage._connect() as conn:
        row = conn.execute("SELECT * FROM queue_state").fetchone()
    assert row is not None
    assert "secret" not in repr(row)


def test_restore_reattaches_to_a_stream_url_with_credentials(monkeypatch):
    playing = "http://nav/a?t=secret"
    player, _, start_polling = _restored_player(
        monkeypatch, saved_content_id=playing, player_state="PLAYING", content_id=playing
    )

    player.restore()

    start_polling.assert_called_once()
    assert player._current_content_id == playing


def test_a_finished_status_without_content_id_does_not_start_a_restored_queue(monkeypatch):
    player, device, start_polling = _restored_player(
        monkeypatch, player_state="IDLE", content_id=None
    )
    player.restore()

    player.new_media_status(_media_status(None, state="IDLE", idle_reason="FINISHED"))

    device.controller.play_media_url.assert_not_called()


class _ClearingLock:
    """Empties the queue right after release, like a /stop racing restore()."""

    def __init__(self, player):
        self._player = player
        self._lock = threading.RLock()

    def __enter__(self):
        self._lock.acquire()

    def __exit__(self, *exc):
        self._lock.release()
        self._player.queue = []


def test_restore_survives_the_queue_being_cleared_once_reattached(monkeypatch):
    player, device, start_polling = _restored_player(
        monkeypatch, player_state="PLAYING", content_id="http://nav/a", current_time=5
    )
    player._lock = _ClearingLock(player)

    player.restore()


def test_a_queued_song_streams_in_the_format_it_was_queued_with(monkeypatch):
    monkeypatch.setenv("NAVIDROME_URL", "http://navidrome")
    monkeypatch.setenv("NAVIDROME_USER", "me")
    monkeypatch.setenv("NAVIDROME_PASSWORD", "pw")
    monkeypatch.setenv("NAVIDROME_FORMAT", "mp3")
    monkeypatch.setattr(navidrome, "stream_url", _REAL_STREAM_URL)
    device = _FakeDevice()
    monkeypatch.setattr(castyt, "_get_device", lambda: device)
    player = castyt.Player()
    monkeypatch.setattr(player, "_start_polling", Mock())
    queued_as_raw = {**_nav_entry("a"), "content_type": "audio/flac", "format": "raw"}

    player.play_entries([queued_as_raw], "album")

    url = device.controller.play_media_url.call_args.args[0]
    assert "format=raw" in url


_YOUTUBE_STREAM = (
    "https://rr3---sn-u1hpa5-53.googlevideo.com/videoplayback"
    "?expire=1&ip=203.0.113.7&c=TVHTML5&itag=251&mime=audio%2Fwebm&sig=secretsig"
)


class _FakeYoutubeStreamInfo(_FakeStreamInfo):
    def __init__(self, url, cast_info=None):
        super().__init__(url, cast_info)
        self.video_url = _YOUTUBE_STREAM
        self.guessed_content_type = None


def _playing_youtube(monkeypatch):
    monkeypatch.setattr(castyt, "StreamInfo", _FakeYoutubeStreamInfo)
    player, listener = _player_with_device(monkeypatch)
    player.queue = [{"id": "9OHE71sGjiU", "title": "Da Funk", "url": "u"}]
    player.index = 0
    player._try_play_locked()
    return player, listener


def test_a_youtube_load_logs_the_stream_details(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="castyt")

    _playing_youtube(monkeypatch)

    line = next((m for m in caplog.messages if "9OHE71sGjiU" in m), "")
    assert "rr3---sn-u1hpa5-53.googlevideo.com" in line
    assert "itag 251" in line
    assert "client TVHTML5" in line
    assert "audio/webm" in line
    assert "203.0.113.7" not in caplog.text
    assert "secretsig" not in caplog.text


def test_a_track_the_speaker_refuses_is_logged(monkeypatch, caplog):
    player, listener = _playing_youtube(monkeypatch)
    player._loaded_at = castyt.time.monotonic() - 100
    caplog.clear()

    listener.new_media_status(
        _media_status(content_id=_YOUTUBE_STREAM, state="IDLE", idle_reason="ERROR")
    )
    player._status_dispatcher.drain()

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "'Da Funk'" in warnings[0]
    assert "9OHE71sGjiU" in warnings[0]
    assert "rr3---sn-u1hpa5-53.googlevideo.com" in warnings[0]
    assert "100." in warnings[0]
    assert "203.0.113.7" not in caplog.text
    assert "secretsig" not in caplog.text


def test_an_error_for_a_reattached_track_is_logged(caplog):
    # restore() learns the content id without loading anything, so there is no load time.
    player = _navidrome_player()
    player._current_content_id = _NAVIDROME_STREAM

    player.new_media_status(
        _media_status(content_id=_NAVIDROME_STREAM, state="IDLE", idle_reason="ERROR")
    )

    assert "unknown time after loading it" in caplog.text
    assert "secrettoken" not in caplog.text


def test_an_error_for_foreign_media_is_not_logged_at_info(monkeypatch, caplog):
    player, _ = _playing_youtube(monkeypatch)
    caplog.clear()
    caplog.set_level(logging.INFO, logger="castyt")

    player.new_media_status(
        _media_status(content_id="http://news.example/other", state="IDLE", idle_reason="ERROR")
    )

    assert caplog.records == []


def test_load_failed_is_logged_off_the_socket_thread(monkeypatch, caplog):
    player, listener = _player_with_device(monkeypatch)
    # pychromecast calls every method of its listener interface.
    assert hasattr(listener, "load_media_failed"), "LOAD_FAILED is not handled"

    listener.load_media_failed(1, 104)
    player._status_dispatcher.drain()

    record = next(r for r in caplog.records if "104" in r.getMessage())
    assert record.levelno == logging.WARNING
    assert record.threadName == "cast-media-status"


class _Speaker:
    """A player on a fake device, where every YouTube resolution gives a new link."""

    def __init__(self, monkeypatch, queue, query=None):
        self.loads = []
        self.resolving = threading.Event()
        self.may_resolve = threading.Event()
        self.may_resolve.set()
        speaker = self

        class StreamInfo(_FakeStreamInfo):
            def __init__(self, url, cast_info=None):
                super().__init__(url, cast_info)
                speaker.resolving.set()
                assert speaker.may_resolve.wait(5)
                speaker.links += 1
                self.video_url = f"http://yt/{url}?link={speaker.links}"

        self.links = 0
        monkeypatch.setattr(castyt, "StreamInfo", StreamInfo)
        self.player, self.listener = _player_with_device(monkeypatch)
        monkeypatch.setattr(self.player, "_start_polling", lambda: None)
        self.controller = self.player._device.controller
        self.controller.play_media_url.side_effect = lambda url, current_time=None, **_: (
            self.loads.append((url, current_time))
        )
        self.player._start_queue(queue, query)

    def report(self, idle_reason=None, content_id=None):
        state = "IDLE" if idle_reason else "PLAYING"
        content_id = content_id or self.loads[-1][0]
        self.listener.new_media_status(_media_status(content_id, state, idle_reason))

    def refuse(self, times=1):
        for _ in range(times):
            self.report("ERROR")
            self.player._status_dispatcher.drain()

    def tracks(self):
        return [url.rpartition("/")[2].partition("?")[0] for url, _ in self.loads]


def _yt(*ids):
    return [{"id": i, "title": i.upper(), "url": i} for i in ids]


def test_a_refused_youtube_track_is_retried_with_a_new_link(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="castyt")
    speaker = _Speaker(monkeypatch, _yt("a", "b"))

    speaker.refuse()

    assert [url for url, _ in speaker.loads] == ["http://yt/a?link=1", "http://yt/a?link=2"]
    assert speaker.player.index == 0
    assert "attempt 2 of 5" in caplog.text


def test_a_track_refused_five_times_is_skipped(monkeypatch, caplog):
    speaker = _Speaker(monkeypatch, _yt("a", "b"))

    speaker.refuse(times=5)

    assert speaker.tracks() == ["a"] * 5 + ["b"]
    assert "Giving up on 'A' after 5 attempts" in caplog.text


def test_the_next_track_gets_its_own_attempts(monkeypatch):
    speaker = _Speaker(monkeypatch, _yt("a", "b", "c"))
    speaker.refuse(times=3)

    speaker.player.skip()
    speaker.refuse(times=5)

    assert speaker.tracks() == ["a"] * 4 + ["b"] * 5 + ["c"]


def test_a_refused_navidrome_track_is_skipped_at_once(monkeypatch, caplog):
    speaker = _Speaker(monkeypatch, [dict(_NAVIDROME_ENTRY, id="n1"), dict(_NAVIDROME_ENTRY)])

    speaker.refuse()

    assert speaker.tracks() == ["n1", "s1"]
    assert "Giving up on 'One More Time'" in caplog.text


def test_repeated_track_failures_clear_a_queue_that_could_grow_forever(monkeypatch, caplog):
    speaker = _Speaker(monkeypatch, _yt("a"), query="q")
    monkeypatch.setattr(
        castyt, "search_youtube", lambda *a, **k: _yt(f"grown{len(speaker.player.queue)}")
    )

    speaker.refuse(times=castyt.MAX_FAILED_TRACKS * castyt.MAX_LOAD_ATTEMPTS)

    assert len(set(speaker.tracks())) == castyt.MAX_FAILED_TRACKS
    assert len(speaker.loads) == castyt.MAX_FAILED_TRACKS * castyt.MAX_LOAD_ATTEMPTS
    assert speaker.player.queue == []
    assert speaker.player.query is None
    assert "clearing the queue" in caplog.text


@pytest.mark.parametrize("recover", ["finish", "skip"])
def test_the_failed_track_count_restarts_when_playback_recovers(monkeypatch, recover):
    ids = [f"t{n}" for n in range(8)]
    speaker = _Speaker(monkeypatch, _yt(*ids))
    failures = castyt.MAX_FAILED_TRACKS - 1
    speaker.refuse(times=failures * castyt.MAX_LOAD_ATTEMPTS)

    if recover == "finish":
        speaker.report("FINISHED")
        speaker.player._status_dispatcher.drain()
    else:
        speaker.player.skip()
    speaker.refuse(times=failures * castyt.MAX_LOAD_ATTEMPTS)

    assert speaker.tracks()[-1] == ids[2 * failures + 1]


def test_a_late_error_for_an_older_link_is_ignored(monkeypatch):
    speaker = _Speaker(monkeypatch, _yt("a", "b"))
    speaker.refuse()

    speaker.report("ERROR", content_id="http://yt/a?link=1")
    speaker.player._status_dispatcher.drain()

    assert len(speaker.loads) == 2


def test_an_error_without_content_id_does_not_restart_the_track():
    player = castyt.Player()
    player.queue = _yt("a")
    player.index = 0
    player._interrupted_at_seconds = 12.3
    player._play_current_locked = Mock()

    player.new_media_status(_media_status(state="IDLE", idle_reason="ERROR"))

    player._play_current_locked.assert_not_called()


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (lambda player: player.stop(), ["a"]),
        (lambda player: player.skip(), ["a", "n"]),
        (lambda player: player.play_entries([dict(_NAVIDROME_ENTRY)], "x"), ["a", "s1"]),
        (lambda player: player.announce("http://host/hi.mp3"), ["a", "hi.mp3"]),
    ],
    ids=["stop", "skip", "play", "announce"],
)
def test_a_command_during_a_retry_does_not_wait_and_wins(monkeypatch, command, expected):
    speaker = _Speaker(monkeypatch, _yt("a") + [dict(_NAVIDROME_ENTRY, id="n")])
    speaker.resolving.clear()
    speaker.may_resolve.clear()
    speaker.report("ERROR")
    assert speaker.resolving.wait(5), "the refused track was not resolved again"

    caller = threading.Thread(target=command, args=(speaker.player,), daemon=True)
    caller.start()
    caller.join(2)
    blocked = caller.is_alive()
    speaker.may_resolve.set()
    caller.join(5)
    speaker.player._status_dispatcher.drain()

    assert not blocked, "the command waited for yt-dlp"
    assert speaker.tracks() == expected


def test_a_refused_resume_is_retried_from_the_same_position(monkeypatch):
    speaker = _Speaker(monkeypatch, _yt("a"))
    speaker.report()
    speaker.player._status_dispatcher.drain()
    speaker.player._track_started_at -= 60
    speaker.player.announce("http://host/hi.mp3")
    speaker.report("FINISHED")
    speaker.player._status_dispatcher.drain()
    resumed_at = speaker.loads[-1][1]

    speaker.refuse(times=2)

    assert resumed_at == pytest.approx(60, abs=1)
    assert [position for _, position in speaker.loads[-2:]] == [resumed_at, resumed_at]


def test_an_error_mid_track_continues_from_where_it_stopped(monkeypatch):
    speaker = _Speaker(monkeypatch, _yt("a", "b"))
    speaker.report()
    speaker.player._status_dispatcher.drain()
    speaker.player._track_started_at -= 60

    speaker.refuse()

    assert speaker.tracks() == ["a", "a"]
    assert speaker.loads[-1][1] == pytest.approx(60, abs=1)


def test_a_track_that_keeps_breaking_mid_play_runs_out_of_attempts(monkeypatch):
    speaker = _Speaker(monkeypatch, _yt("a", "b"))

    for _ in range(castyt.MAX_LOAD_ATTEMPTS):
        speaker.report()
        speaker.refuse()

    assert speaker.tracks() == ["a"] * castyt.MAX_LOAD_ATTEMPTS + ["b"]


def test_retries_record_one_play(monkeypatch):
    recorded = []
    monkeypatch.setattr(storage, "record_play", lambda query, id: recorded.append(id))
    speaker = _Speaker(monkeypatch, _yt("a"), query="q")

    speaker.refuse(times=3)

    assert len(speaker.loads) == 4
    assert recorded == ["a"]


def test_a_retry_that_cannot_be_resolved_moves_on(monkeypatch):
    speaker = _Speaker(monkeypatch, _yt("a") + [dict(_NAVIDROME_ENTRY)])
    monkeypatch.setattr(castyt, "StreamInfo", Mock(side_effect=CastError("gone")))

    speaker.refuse()

    assert speaker.tracks() == ["a", "s1"]


def test_an_unreachable_speaker_during_a_retry_keeps_the_queue(monkeypatch):
    speaker = _Speaker(monkeypatch, _yt("a", "b"))
    speaker.player._device = None
    monkeypatch.setattr(castyt, "_get_device", Mock(side_effect=castyt.DeviceUnavailable("nope")))

    speaker.refuse()

    assert len(speaker.loads) == 1
    assert speaker.player.index == 0
    assert len(speaker.player.queue) == 2
