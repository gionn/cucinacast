import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import ReplyKeyboardMarkup
from telegram.error import BadRequest, Conflict

import bot
import storage
from castyt import DeviceUnavailable, Track


@pytest.fixture(autouse=True)
def _clear_pending_state():
    bot._awaiting_play_text.clear()
    bot._awaiting_announce_text.clear()
    bot._choices.clear()


def _run(coro):
    return asyncio.run(coro)


def _update(user_id=1, text=None):
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, full_name="Test User"),
        message=SimpleNamespace(text=text, reply_text=AsyncMock()),
    )


def _context(args=None):
    return SimpleNamespace(args=args or [], bot=SimpleNamespace(send_message=AsyncMock()))


def test_is_allowed_allows_everyone_when_allowlist_empty(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USER_IDS", set())
    assert bot._is_allowed(_update(user_id=12345)) is True


def test_is_allowed_allows_owner(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USER_IDS", {999})
    monkeypatch.setattr(bot, "OWNER_USER_ID", 42)
    assert bot._is_allowed(_update(user_id=42)) is True


def test_is_allowed_allows_listed_user(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USER_IDS", {999})
    monkeypatch.setattr(bot, "OWNER_USER_ID", 42)
    assert bot._is_allowed(_update(user_id=999)) is True


def test_is_allowed_denies_unlisted_user(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USER_IDS", {999})
    monkeypatch.setattr(bot, "OWNER_USER_ID", 42)
    assert bot._is_allowed(_update(user_id=1)) is False


def test_deny_notifies_owner_when_different_user(monkeypatch):
    monkeypatch.setattr(bot, "OWNER_USER_ID", 42)
    update = _update(user_id=7)
    context = _context()

    _run(bot._deny(update, context))

    update.message.reply_text.assert_awaited_once()
    context.bot.send_message.assert_awaited_once()
    assert context.bot.send_message.call_args.kwargs["chat_id"] == 42


def test_deny_skips_owner_notification_when_denied_user_is_owner(monkeypatch):
    monkeypatch.setattr(bot, "OWNER_USER_ID", 42)
    update = _update(user_id=42)
    context = _context()

    _run(bot._deny(update, context))

    context.bot.send_message.assert_not_awaited()


def test_do_announce_rejects_empty_text():
    update = _update()
    context = _context()

    _run(bot._do_announce(update, context, "   "))

    update.message.reply_text.assert_awaited_once_with("Nothing to announce.")


def test_do_announce_rejects_too_long_text():
    update = _update()
    context = _context()
    text = "x" * (bot.ANNOUNCE_MAX_LENGTH + 1)

    _run(bot._do_announce(update, context, text))

    reply = update.message.reply_text.call_args.args[0]
    assert "too long" in reply


def test_do_announce_plays_announcement_on_success(monkeypatch):
    monkeypatch.setattr(bot, "synthesize_and_serve", lambda text, lang: "http://host/announce.mp3")
    monkeypatch.setattr(bot.player, "announce", lambda url: None)
    update = _update()
    context = _context()

    _run(bot._do_announce(update, context, "hello"))

    update.message.reply_text.assert_awaited_once_with("Announcing: hello")


def test_route_text_denies_disallowed_user(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: False)
    deny_mock = AsyncMock()
    monkeypatch.setattr(bot, "_deny", deny_mock)
    update = _update(text="hello")
    context = _context()

    _run(bot._route_text(update, context))

    deny_mock.assert_awaited_once_with(update, context)


def test_route_text_routes_pending_announce_user(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    do_announce_mock = AsyncMock()
    monkeypatch.setattr(bot, "_do_announce", do_announce_mock)
    update = _update(user_id=5, text="a message")
    context = _context()
    bot._awaiting_announce_text.add(5)

    _run(bot._route_text(update, context))

    do_announce_mock.assert_awaited_once_with(update, context, "a message")
    assert 5 not in bot._awaiting_announce_text


def test_route_text_routes_pending_play_user(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    do_play_mock = AsyncMock()
    monkeypatch.setattr(bot, "_do_play", do_play_mock)
    update = _update(user_id=6, text="a query")
    context = _context()
    bot._awaiting_play_text.add(6)

    _run(bot._route_text(update, context))

    do_play_mock.assert_awaited_once_with(update, context, "a query")
    assert 6 not in bot._awaiting_play_text


def test_route_text_defaults_to_play(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    do_play_mock = AsyncMock()
    monkeypatch.setattr(bot, "_do_play", do_play_mock)
    update = _update(user_id=7, text="just a search")
    context = _context()

    _run(bot._route_text(update, context))

    do_play_mock.assert_awaited_once_with(update, context, "just a search")


def test_error_handler_sets_conflict_and_stops_on_conflict(monkeypatch):
    monkeypatch.setattr(bot, "conflict_detected", False)
    application = SimpleNamespace(stop_running=Mock())
    context = SimpleNamespace(error=Conflict("conflict"), application=application)

    _run(bot.error_handler(SimpleNamespace(), context))

    assert bot.conflict_detected is True
    context.application.stop_running.assert_called_once()


def test_error_handler_ignores_generic_exception(monkeypatch):
    monkeypatch.setattr(bot, "conflict_detected", False)
    application = SimpleNamespace(stop_running=Mock())
    context = SimpleNamespace(error=ValueError("boom"), application=application)

    _run(bot.error_handler(SimpleNamespace(), context))

    assert bot.conflict_detected is False
    context.application.stop_running.assert_not_called()


def test_on_motion_skips_unknown_category(monkeypatch):
    serve_mock = Mock()
    monkeypatch.setattr(bot, "serve_sound", serve_mock)

    _run(bot._on_motion("unknown"))

    serve_mock.assert_not_called()


def test_on_motion_skips_during_quiet_hours(monkeypatch):
    monkeypatch.setattr(bot.phrases, "in_quiet_hours", lambda: True)
    serve_mock = Mock()
    monkeypatch.setattr(bot, "serve_sound", serve_mock)

    _run(bot._on_motion("person"))

    serve_mock.assert_not_called()


def test_on_motion_plays_category_sound(monkeypatch):
    monkeypatch.setattr(bot.phrases, "in_quiet_hours", lambda: False)
    serve_mock = Mock(return_value="http://host/motion.mp3")
    monkeypatch.setattr(bot, "serve_sound", serve_mock)
    announce_mock = Mock()
    monkeypatch.setattr(bot.player, "announce", announce_mock)

    _run(bot._on_motion("person"))

    serve_mock.assert_called_once_with(bot.sounds.sound_path("person"))
    announce_mock.assert_called_once_with("http://host/motion.mp3")


def test_route_text_cancel_falls_through_outside_device_flow(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    do_play_mock = AsyncMock()
    monkeypatch.setattr(bot, "_do_play", do_play_mock)
    update = _update(user_id=5, text="cancel")
    context = _context()

    _run(bot._route_text(update, context))

    do_play_mock.assert_awaited_once_with(update, context, "cancel")


def _callback_update(user_id=1, data="choice:abc"):
    query = SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
        message=SimpleNamespace(reply_photo=AsyncMock(), delete=AsyncMock()),
    )
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=user_id, full_name="Test User"),
        callback_query=query,
    )


def _navidrome_result(albums=(), songs=()):
    return {"albums": list(albums), "songs": list(songs)}


def _album(id="a1", name="Discovery", artist="Daft Punk", song_count=14, year=2001):
    return {"id": id, "name": name, "artist": artist, "song_count": song_count, "year": year}


def _song(id="s1", title="One More Time", artist="Daft Punk", album="Discovery"):
    return {
        "id": id,
        "title": title,
        "artist": artist,
        "album": album,
        "album_id": "a1",
    }


def test_do_play_skips_navidrome_when_not_configured(monkeypatch):
    monkeypatch.setattr(bot.navidrome, "enabled", lambda: False)
    search = Mock()
    monkeypatch.setattr(bot.navidrome, "search", search)
    play_mock = Mock(return_value=Track("Track", "https://youtube/watch", None))
    monkeypatch.setattr(bot.player, "play_search", play_mock)
    update = _update()
    context = _context()

    _run(bot._do_play(update, context, "daft punk"))

    search.assert_not_called()
    play_mock.assert_called_once_with("daft punk")
    assert update.message.reply_text.await_args_list[-1].args[0] == (
        "Now playing: Track\nhttps://youtube/watch"
    )


def test_do_play_offers_albums_and_songs_from_navidrome(monkeypatch):
    monkeypatch.setattr(bot.navidrome, "enabled", lambda: True)
    monkeypatch.setattr(
        bot.navidrome,
        "search",
        lambda query, **kwargs: _navidrome_result(albums=[_album()], songs=[_song()]),
    )
    play_mock = Mock()
    monkeypatch.setattr(bot.player, "play_search", play_mock)
    update = _update()
    context = _context()

    _run(bot._do_play(update, context, "daft punk"))

    play_mock.assert_not_called()
    reply = update.message.reply_text.await_args_list[-1]
    assert "Found on Navidrome" in reply.args[0]
    rows = reply.kwargs["reply_markup"].inline_keyboard
    assert [row[0].text for row in rows] == [
        "💿 Discovery — Daft Punk (14 tracks, 2001)",
        "♪ One More Time — Daft Punk",
        "Search YouTube",
    ]
    assert all(row[0].callback_data.startswith("choice:") for row in rows)
    assert [choice["kind"] for choice in bot._choices.values()] == [
        "album",
        "song",
        "youtube",
    ]


def test_do_play_falls_back_silently_when_navidrome_has_no_match(monkeypatch):
    monkeypatch.setattr(bot.navidrome, "enabled", lambda: True)
    monkeypatch.setattr(
        bot.navidrome,
        "search",
        lambda query, **kwargs: _navidrome_result(),
    )
    play_mock = Mock(return_value=Track("Track", "https://youtube/watch", None))
    monkeypatch.setattr(bot.player, "play_search", play_mock)
    update = _update()
    context = _context()

    _run(bot._do_play(update, context, "daft punk"))

    play_mock.assert_called_once_with("daft punk")
    assert "Now playing: Track" in update.message.reply_text.await_args_list[-1].args[0]


def test_do_play_falls_back_when_navidrome_is_unavailable(monkeypatch):
    monkeypatch.setattr(bot.navidrome, "enabled", lambda: True)

    def raise_unavailable(query, **kwargs):
        raise bot.navidrome.NavidromeUnavailable("down")

    monkeypatch.setattr(bot.navidrome, "search", raise_unavailable)
    play_mock = Mock(return_value=Track("Track", "https://youtube/watch", None))
    monkeypatch.setattr(bot.player, "play_search", play_mock)
    update = _update()
    context = _context()

    _run(bot._do_play(update, context, "daft punk"))

    play_mock.assert_called_once_with("daft punk")


def test_remember_choice_drops_the_oldest_entries(monkeypatch):
    monkeypatch.setattr(bot, "MAX_PENDING_CHOICES", 2)

    first = bot._remember_choice({"kind": "youtube"})
    second = bot._remember_choice({"kind": "youtube"})
    third = bot._remember_choice({"kind": "youtube"})

    assert first not in bot._choices
    assert second in bot._choices
    assert third in bot._choices


def test_on_choice_plays_the_selected_album(monkeypatch):
    token = bot._remember_choice({"kind": "album", "album": _album(), "query": "daft punk"})
    update = _callback_update(data=f"choice:{token}")
    context = _context()
    entries = [{"id": "s1", "title": "One More Time", "url": "http://nav/1"}]
    album = {**_album(), "entries": entries}
    monkeypatch.setattr(bot.navidrome, "album_entries", lambda album_id: album)
    cover = Mock(return_value=b"jpeg")
    monkeypatch.setattr(bot.navidrome, "cover_art", cover)
    play_mock = Mock(return_value=Track("One More Time", None, "a1"))
    monkeypatch.setattr(bot.player, "play_entries", play_mock)

    _run(bot._on_choice(update, context))

    play_mock.assert_called_once_with(entries, "Discovery")
    cover.assert_called_once_with("a1")
    message = update.callback_query.message
    message.reply_photo.assert_awaited_once()
    sent = message.reply_photo.await_args.kwargs
    assert sent["photo"] == b"jpeg"
    assert "Now playing album: Discovery — Daft Punk" in sent["caption"]
    assert sent["do_quote"] is False
    message.delete.assert_awaited_once()


def test_on_choice_falls_back_to_text_without_a_cover(monkeypatch):
    token = bot._remember_choice({"kind": "album", "album": _album()})
    update = _callback_update(data=f"choice:{token}")
    entries = [{"id": "s1", "title": "One More Time", "url": "http://nav/1"}]
    monkeypatch.setattr(
        bot.navidrome, "album_entries", lambda album_id: {**_album(), "entries": entries}
    )

    def no_cover(album_id):
        raise bot.navidrome.NavidromeUnavailable("no cover")

    monkeypatch.setattr(bot.navidrome, "cover_art", no_cover)
    monkeypatch.setattr(
        bot.player, "play_entries", Mock(return_value=Track("One More Time", None, "a1"))
    )

    _run(bot._on_choice(update, _context()))

    last_edit = update.callback_query.edit_message_text.await_args_list[-1]
    assert "Now playing album" in last_edit.args[0]
    update.callback_query.message.reply_photo.assert_not_awaited()


def test_on_choice_plays_the_selected_song(monkeypatch):
    token = bot._remember_choice({"kind": "song", "song": _song(), "query": "daft punk"})
    update = _callback_update(data=f"choice:{token}")
    context = _context()
    entries = [{"id": "s1", "title": "One More Time"}, {"id": "s0", "title": "Intro"}]
    song_queue = Mock(return_value=entries)
    monkeypatch.setattr(bot.navidrome, "song_queue", song_queue)
    monkeypatch.setattr(bot.navidrome, "song_entry", Mock(side_effect=AssertionError))
    cover = Mock(return_value=b"jpeg")
    monkeypatch.setattr(bot.navidrome, "cover_art", cover)
    play_mock = Mock(return_value=Track("One More Time", None, "a1"))
    monkeypatch.setattr(bot.player, "play_entries", play_mock)

    _run(bot._on_choice(update, context))

    song_queue.assert_called_once_with("s1", "a1")
    play_mock.assert_called_once_with(entries, "One More Time")
    cover.assert_called_once_with("a1")
    sent = update.callback_query.message.reply_photo.await_args.kwargs
    assert sent["photo"] == b"jpeg"
    assert sent["caption"] == "Now playing: One More Time"


def test_on_choice_searches_youtube(monkeypatch):
    token = bot._remember_choice({"kind": "youtube", "query": "daft punk"})
    update = _callback_update(data=f"choice:{token}")
    context = _context()
    play_mock = Mock(return_value=Track("Track", "https://youtube/watch", None))
    monkeypatch.setattr(bot.player, "play_search", play_mock)

    _run(bot._on_choice(update, context))

    play_mock.assert_called_once_with("daft punk")
    last_edit = update.callback_query.edit_message_text.await_args_list[-1]
    assert "Now playing: Track" in last_edit.args[0]


def test_on_choice_reports_an_expired_selection(monkeypatch):
    update = _callback_update(data="choice:missing")
    context = _context()
    play_mock = Mock()
    monkeypatch.setattr(bot.player, "play_search", play_mock)

    _run(bot._on_choice(update, context))

    update.callback_query.edit_message_text.assert_not_awaited()
    update.callback_query.answer.assert_awaited_once_with(
        "That selection expired. Send /play again.", show_alert=True
    )
    play_mock.assert_not_called()


def test_on_choice_denies_a_disallowed_user(monkeypatch):
    token = bot._remember_choice({"kind": "youtube", "query": "daft punk"})
    update = _callback_update(user_id=7, data=f"choice:{token}")
    context = _context()
    monkeypatch.setattr(bot, "_is_allowed", lambda update: False)
    play_mock = Mock()
    monkeypatch.setattr(bot.player, "play_search", play_mock)

    _run(bot._on_choice(update, context))

    update.callback_query.answer.assert_awaited_once()
    context.bot.send_message.assert_awaited_once()
    play_mock.assert_not_called()


def test_nowplaying_omits_a_hidden_url(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    monkeypatch.setattr(bot.player, "now_playing", lambda: (Track("Track", None, None), "PLAYING"))
    update = _update()
    context = _context()

    _run(bot.nowplaying(update, context))

    update.message.reply_text.assert_awaited_once_with("Now playing (PLAYING): Track")


def test_next_track_omits_a_hidden_url(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    monkeypatch.setattr(bot.player, "skip", lambda: Track("Track", None, None))
    update = _update()
    context = _context()

    _run(bot.next_track(update, context))

    update.message.reply_text.assert_awaited_once_with("Now playing: Track")


def test_nowplaying_sends_the_album_cover(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    monkeypatch.setattr(bot.player, "now_playing", lambda: (Track("Track", None, "a1"), "PLAYING"))
    cover = Mock(return_value=b"jpeg")
    monkeypatch.setattr(bot.navidrome, "cover_art", cover)
    update = _update()
    update.message.reply_photo = AsyncMock()

    _run(bot.nowplaying(update, _context()))

    cover.assert_called_once_with("a1")
    update.message.reply_photo.assert_awaited_once_with(
        photo=b"jpeg", caption="Now playing (PLAYING): Track"
    )
    update.message.reply_text.assert_not_awaited()


def test_next_track_sends_the_album_cover(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    monkeypatch.setattr(bot.player, "skip", lambda: Track("Track", None, "a1"))
    monkeypatch.setattr(bot.navidrome, "cover_art", lambda album_id: b"jpeg")
    update = _update()
    update.message.reply_photo = AsyncMock()

    _run(bot.next_track(update, _context()))

    update.message.reply_photo.assert_awaited_once_with(photo=b"jpeg", caption="Now playing: Track")


@pytest.mark.parametrize(
    ("song_count", "year", "expected"),
    [
        (1, 2001, "💿 Discovery — Daft Punk (1 track, 2001)"),
        (None, 2001, "💿 Discovery — Daft Punk (2001)"),
        (14, None, "💿 Discovery — Daft Punk (14 tracks)"),
        (None, None, "💿 Discovery — Daft Punk"),
    ],
)
def test_album_button_label_shows_the_known_details(song_count, year, expected):
    assert bot._album_button_label(_album(song_count=song_count, year=year)) == expected


def _keyboard_labels(markup):
    return [button.text for row in markup.keyboard for button in row]


def test_route_text_runs_the_menu_button_instead_of_searching(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    do_play_mock = AsyncMock()
    monkeypatch.setattr(bot, "_do_play", do_play_mock)
    monkeypatch.setattr(bot.player, "skip", lambda: Track("Track", None, None))
    update = _update(text="⏭ Next")

    _run(bot._route_text(update, _context()))

    do_play_mock.assert_not_awaited()
    update.message.reply_text.assert_awaited_once_with("Now playing: Track")


def test_route_text_menu_play_replaces_a_pending_announce(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    do_announce_mock = AsyncMock()
    monkeypatch.setattr(bot, "_do_announce", do_announce_mock)
    update = _update(user_id=5, text="▶️ Play")
    bot._awaiting_announce_text.add(5)

    _run(bot._route_text(update, SimpleNamespace(args=None)))

    do_announce_mock.assert_not_awaited()
    update.message.reply_text.assert_awaited_once_with("What do you want to play?")
    assert bot._awaiting_play_text == {5}
    assert bot._awaiting_announce_text == set()


def test_route_text_denies_a_menu_button_to_a_disallowed_user(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: False)
    monkeypatch.setattr(bot, "_deny", AsyncMock())
    stop_mock = Mock()
    monkeypatch.setattr(bot.player, "stop", stop_mock)

    _run(bot._route_text(_update(text="⏹ Stop"), _context()))

    stop_mock.assert_not_called()


@pytest.mark.parametrize("handler", ["start", "menu"])
def test_shows_the_menu_keyboard(monkeypatch, handler):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    update = _update()

    _run(getattr(bot, handler)(update, _context()))

    markup = update.message.reply_text.call_args.kwargs["reply_markup"]
    assert isinstance(markup, ReplyKeyboardMarkup)
    assert _keyboard_labels(markup) == [
        "▶️ Play",
        "📢 Announce",
        "🔊 Volume",
        "🎵 Now playing",
        "⏭ Next",
        "⏹ Stop",
    ]


def test_post_init_restores_the_saved_queue(monkeypatch):
    monkeypatch.setattr(bot.motion, "motion_detection_enabled", lambda: False)
    restore = Mock()
    monkeypatch.setattr(bot.player, "restore", restore)
    app = SimpleNamespace(bot=SimpleNamespace(set_my_commands=AsyncMock()))

    async def run():
        await bot.post_init(app)
        await bot._restore_task

    _run(run())

    restore.assert_called_once_with()


def _bare_play():
    update = _update(user_id=1)
    _run(bot.play(update, _context()))
    return update


def _recent_markup(update):
    return update.message.reply_text.await_args.kwargs["reply_markup"]


def _tap_first_recent(update):
    button = _recent_markup(update).inline_keyboard[0][0]
    _run(bot._on_choice(_callback_update(data=button.callback_data), _context()))


def _play_choice(choice):
    token = bot._remember_choice(choice)
    _run(bot._on_choice(_callback_update(data=f"choice:{token}"), _context()))


def _stub_navidrome_playback(monkeypatch):
    entries = [{"id": "s1", "title": "One More Time"}]
    album_entries = Mock(return_value={**_album(), "entries": entries})
    song_queue = Mock(return_value=entries)
    monkeypatch.setattr(bot.navidrome, "album_entries", album_entries)
    monkeypatch.setattr(bot.navidrome, "song_queue", song_queue)
    monkeypatch.setattr(bot.navidrome, "cover_art", Mock(return_value=None))
    play_entries = Mock(return_value=Track("One More Time", None, "a1"))
    monkeypatch.setattr(bot.player, "play_entries", play_entries)
    return album_entries, song_queue, play_entries


def _stub_youtube_playback(monkeypatch):
    monkeypatch.setattr(bot.navidrome, "enabled", lambda: False)
    play_search = Mock(return_value=Track("Track", "https://y/w", None))
    monkeypatch.setattr(bot.player, "play_search", play_search)
    return play_search


def test_bare_play_without_history_just_asks():
    update = _bare_play()

    update.message.reply_text.assert_awaited_once_with("What do you want to play?")
    assert 1 in bot._awaiting_play_text


def test_bare_play_falls_back_to_the_plain_prompt_when_history_fails(monkeypatch):
    monkeypatch.setattr(bot.storage, "recent_searches", Mock(side_effect=OSError("locked")))

    update = _bare_play()

    update.message.reply_text.assert_awaited_once_with("What do you want to play?")
    assert 1 in bot._awaiting_play_text


def test_bare_play_offers_recent_searches_newest_first():
    storage.record_search("album", "a1", {"kind": "album", "album": _album()})
    storage.record_search("song", "s1", {"kind": "song", "song": _song()})
    storage.record_search("youtube", "lofi beats", {"kind": "youtube", "query": "lofi beats"})

    update = _bare_play()

    assert _inline_labels(_recent_markup(update)) == [
        "▶ lofi beats",
        "♪ One More Time — Daft Punk",
        "💿 Discovery — Daft Punk (14 tracks, 2001)",
    ]
    assert 1 in bot._awaiting_play_text


def test_a_played_album_can_be_replayed_from_bare_play(monkeypatch):
    album_entries, _, play_entries = _stub_navidrome_playback(monkeypatch)
    _play_choice({"kind": "album", "album": _album()})
    album_entries.reset_mock()
    play_entries.reset_mock()

    update = _bare_play()
    _tap_first_recent(update)

    assert _inline_labels(_recent_markup(update)) == [bot._album_button_label(_album())]
    album_entries.assert_called_once_with("a1")
    play_entries.assert_called_once()
    assert 1 not in bot._awaiting_play_text


def test_a_played_song_can_be_replayed_from_bare_play(monkeypatch):
    _, song_queue, _ = _stub_navidrome_playback(monkeypatch)
    _play_choice({"kind": "song", "song": _song()})
    song_queue.reset_mock()

    update = _bare_play()
    _tap_first_recent(update)

    assert _inline_labels(_recent_markup(update)) == ["♪ One More Time — Daft Punk"]
    song_queue.assert_called_once_with("s1", "a1")


def test_a_played_youtube_query_can_be_replayed_from_bare_play(monkeypatch):
    play_search = _stub_youtube_playback(monkeypatch)
    _run(bot._do_play(_update(text="lofi beats"), _context(), "lofi beats"))
    play_search.reset_mock()

    update = _bare_play()
    _tap_first_recent(update)

    assert _inline_labels(_recent_markup(update)) == ["▶ lofi beats"]
    play_search.assert_called_once_with("lofi beats")


def test_a_failed_play_records_nothing(monkeypatch):
    monkeypatch.setattr(bot.navidrome, "enabled", lambda: False)
    monkeypatch.setattr(bot.player, "play_search", Mock(side_effect=RuntimeError("no results")))

    _run(bot._do_play(_update(text="lofi beats"), _context(), "lofi beats"))

    assert storage.recent_searches() == []


def test_a_storage_failure_does_not_break_playback(monkeypatch):
    _stub_youtube_playback(monkeypatch)
    monkeypatch.setattr(bot.storage, "record_search", Mock(side_effect=OSError("disk full")))
    update = _update(text="lofi beats")

    _run(bot._do_play(update, _context(), "lofi beats"))

    assert "Now playing: Track" in update.message.reply_text.await_args.args[0]


def _inline_labels(markup):
    return [button.text for row in markup.inline_keyboard for button in row]


def _inline_data(markup):
    return [button.callback_data for row in markup.inline_keyboard for button in row]


def test_volume_shows_the_level_with_step_buttons(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    monkeypatch.setattr(bot.player, "volume", lambda: 40)
    update = _update()

    _run(bot.volume(update, _context()))

    reply = update.message.reply_text.await_args
    assert reply.args[0] == "Volume: 40%"
    assert _inline_labels(reply.kwargs["reply_markup"]) == ["🔉 −10", "🔊 +10"]
    assert _inline_data(reply.kwargs["reply_markup"]) == ["volume:-10", "volume:+10"]


@pytest.mark.parametrize(
    ("arg", "method", "value"),
    [("30", "set_volume", 30), ("-10", "change_volume", -10), ("+10", "change_volume", 10)],
)
def test_volume_applies_the_argument(monkeypatch, arg, method, value):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    call = Mock(return_value=55)
    monkeypatch.setattr(bot.player, method, call)
    update = _update()

    _run(bot.volume(update, _context(args=[arg])))

    call.assert_called_once_with(value)
    assert update.message.reply_text.await_args.args[0] == "Volume: 55%"


@pytest.mark.parametrize("args", [["loud"], ["30", "rubbish"]])
def test_volume_rejects_an_invalid_argument(monkeypatch, args):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    set_volume = Mock()
    monkeypatch.setattr(bot.player, "set_volume", set_volume)
    update = _update()

    _run(bot.volume(update, _context(args=args)))

    set_volume.assert_not_called()
    assert "Usage" in update.message.reply_text.await_args.args[0]


def test_volume_reports_an_unreachable_speaker(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    monkeypatch.setattr(
        bot.player, "volume", Mock(side_effect=DeviceUnavailable("speaker offline"))
    )
    update = _update()

    _run(bot.volume(update, _context()))

    update.message.reply_text.assert_awaited_once_with(
        "Couldn't change the volume: speaker offline"
    )


def test_volume_menu_button_shows_the_level(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    monkeypatch.setattr(bot.player, "volume", lambda: 40)
    update = _update(text="🔊 Volume")

    _run(bot._route_text(update, SimpleNamespace(args=None)))

    assert update.message.reply_text.await_args.args[0] == "Volume: 40%"


def test_volume_button_changes_the_level_in_place(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    change = Mock(return_value=50)
    monkeypatch.setattr(bot.player, "change_volume", change)
    update = _callback_update(data="volume:+10")

    _run(bot._on_volume(update, _context()))

    change.assert_called_once_with(10)
    update.callback_query.answer.assert_awaited_once()
    edit = update.callback_query.edit_message_text.await_args
    assert edit.args[0] == "Volume: 50%"
    assert _inline_data(edit.kwargs["reply_markup"]) == ["volume:-10", "volume:+10"]


def test_volume_button_ignores_an_unchanged_level(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: True)
    monkeypatch.setattr(bot.player, "change_volume", lambda delta: 100)
    update = _callback_update(data="volume:+10")
    update.callback_query.edit_message_text.side_effect = BadRequest("Message is not modified")

    _run(bot._on_volume(update, _context()))

    update.callback_query.answer.assert_awaited_once()


def test_volume_button_denies_a_disallowed_user(monkeypatch):
    monkeypatch.setattr(bot, "_is_allowed", lambda update: False)
    change = Mock()
    monkeypatch.setattr(bot.player, "change_volume", change)
    update = _callback_update(data="volume:+10")

    _run(bot._on_volume(update, _context()))

    change.assert_not_called()
    update.callback_query.answer.assert_awaited_once()


def test_post_stop_waits_for_the_restore_task(monkeypatch):
    monkeypatch.setattr(bot, "_motion_task", None)
    finished = []

    async def slow_restore():
        await asyncio.sleep(0.01)
        finished.append(True)

    async def run():
        monkeypatch.setattr(bot, "_restore_task", asyncio.create_task(slow_restore()))
        await bot.post_stop(SimpleNamespace())

    _run(run())

    assert finished == [True]
