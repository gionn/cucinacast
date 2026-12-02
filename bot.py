#!/usr/bin/env python3
"""Telegram bot: search YouTube and cast the top result to the Nest Mini."""

import asyncio
import logging
import os
import secrets
import sys

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest, Conflict
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import motion
import navidrome
import phrases
import sounds
import storage
from announce import serve_sound, synthesize_and_serve
from castyt import player

load_dotenv()

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)

HTTPX_LOG_LEVEL = os.environ.get("HTTPX_LOG_LEVEL", "WARNING").upper()
logging.getLogger("httpx").setLevel(HTTPX_LOG_LEVEL)

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_IDS = {
    int(uid) for uid in os.environ.get("ALLOWED_USER_IDS", "").split(",") if uid.strip()
}
OWNER_USER_ID = int(os.environ["OWNER_USER_ID"])

ANNOUNCE_MAX_LENGTH = 200

CALLBACK_PREFIX = "choice:"
VOLUME_CALLBACK_PREFIX = "volume:"
VOLUME_STEP = 10
MAX_PENDING_CHOICES = 50
BUTTON_LABEL_LENGTH = 60

_choices = {}


def _menu_keyboard():
    return ReplyKeyboardMarkup(MENU_LAYOUT, resize_keyboard=True, is_persistent=True)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "CucinaCast: play music on the Nest Mini speaker.\n\n"
        "/play <query> - look for albums and tracks on Navidrome first, "
        "then fall back to YouTube; if you leave out the query, I'll ask for it\n"
        "/announce <text> - speak a custom message on the Nest Mini; "
        "if you leave out the text, I'll ask for it\n"
        "/nowplaying - show the current track\n"
        "/next - play the next track\n"
        "/stop - stop playback\n"
        "/volume [level|+N|-N] - show or change the speaker volume\n"
        "/menu - show the buttons below\n"
        "/whoami - show your Telegram user id\n\n"
        "You can also just send a plain text message instead of /play, "
        "or tap the buttons below.",
        reply_markup=_menu_keyboard(),
    )


async def menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny(update, context)
        return
    await update.message.reply_text("Menu:", reply_markup=_menu_keyboard())


async def whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(f"Your Telegram user id: {update.effective_user.id}")


def _is_allowed(update: Update) -> bool:
    if not ALLOWED_USER_IDS:
        return True
    return update.effective_user.id in ALLOWED_USER_IDS or update.effective_user.id == OWNER_USER_ID


async def _notify_owner(context: ContextTypes.DEFAULT_TYPE, user) -> None:
    if OWNER_USER_ID and OWNER_USER_ID != user.id:
        await context.bot.send_message(
            chat_id=OWNER_USER_ID,
            text=f"Unauthorized access attempt from user id {user.id} ({user.full_name}).",
        )


async def _deny(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await update.message.reply_text(
        f"Not authorized to use this bot. Your Telegram user id: {user.id}"
    )
    await _notify_owner(context, user)


_awaiting_play_text = set()
_awaiting_announce_text = set()


async def play(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny(update, context)
        return

    user_id = update.effective_user.id
    _awaiting_play_text.discard(user_id)
    _awaiting_announce_text.discard(user_id)

    query = " ".join(context.args) if context.args else None
    if not query:
        _awaiting_play_text.add(user_id)
        searches = await _recall_searches()
        if searches:
            await update.message.reply_text(
                "What do you want to play? Pick a recent one or type a search:",
                reply_markup=_recent_keyboard(searches),
            )
        else:
            await update.message.reply_text("What do you want to play?")
        return

    await _do_play(update, context, query)


def _shorten(text):
    if len(text) <= BUTTON_LABEL_LENGTH:
        return text
    return text[: BUTTON_LABEL_LENGTH - 1] + "…"


def _label(name, artist):
    return _shorten(f"{name} — {artist}" if artist else name)


def _album_label(album):
    return _label(album.get("name") or "Unknown album", album.get("artist"))


def _album_button_label(album):
    details = []
    count = album.get("song_count")
    if count:
        details.append(f"{count} track" if count == 1 else f"{count} tracks")
    if album.get("year"):
        details.append(str(album["year"]))
    suffix = f" ({', '.join(details)})" if details else ""
    return f"💿 {_album_label(album)}{suffix}"


def _song_label(song):
    return _label(song.get("title") or "Unknown track", song.get("artist"))


def _song_button_label(song):
    return f"♪ {_song_label(song)}"


def _playing_text(track, state=None):
    suffix = f" ({state})" if state else ""
    text = f"Now playing{suffix}: {track.title}"
    if track.url:
        text += f"\n{track.url}"
    return text


def _remember_choice(choice):
    token = secrets.token_hex(6)
    _choices[token] = choice
    while len(_choices) > MAX_PENDING_CHOICES:
        _choices.pop(next(iter(_choices)))
    return token


def _button(label, choice):
    return [InlineKeyboardButton(label, callback_data=CALLBACK_PREFIX + _remember_choice(choice))]


def _choice_keyboard(query, found):
    rows = [
        _button(_album_button_label(album), {"kind": "album", "album": album})
        for album in found["albums"]
    ]
    rows += [
        _button(_song_button_label(song), {"kind": "song", "song": song}) for song in found["songs"]
    ]
    rows.append(_button("Search YouTube", {"kind": "youtube", "query": query}))
    return InlineKeyboardMarkup(rows)


def _recent_label(choice):
    if choice["kind"] == "album":
        return _album_button_label(choice["album"])
    if choice["kind"] == "song":
        return _song_button_label(choice["song"])
    return _shorten(f"▶ {choice['query']}")


def _recent_keyboard(choices):
    return InlineKeyboardMarkup([_button(_recent_label(choice), choice) for choice in choices])


async def _recall_searches():
    try:
        return await asyncio.to_thread(storage.recent_searches)
    except Exception:
        logger.exception("Failed to read recent searches")
        return []


async def _remember_search(key, choice):
    try:
        await asyncio.to_thread(storage.record_search, choice["kind"], key, choice)
    except Exception:
        logger.exception("Failed to remember %s %r as a recent search", choice["kind"], key)


async def _do_play(update: Update, context: ContextTypes.DEFAULT_TYPE, query: str) -> None:
    await update.message.reply_text(f"Searching for: {query}...")

    if navidrome.enabled():
        try:
            found = await asyncio.to_thread(navidrome.search, query)
        except navidrome.NavidromeUnavailable as exc:
            logger.warning("Navidrome unavailable, falling back to YouTube: %s", exc)
            found = {"albums": [], "songs": []}
        if found["albums"] or found["songs"]:
            await update.message.reply_text(
                f"Found on Navidrome for: {query}\nPick an album or track:",
                reply_markup=_choice_keyboard(query, found),
            )
            return
        logger.info("No Navidrome match for %r; searching YouTube", query)

    await _play_youtube(update.message.reply_text, query)


async def _play_youtube(say, query):
    try:
        track = await asyncio.to_thread(player.play_search, query)
    except Exception as exc:
        logger.exception("Failed to search/cast %r", query)
        await say(f"Couldn't play that: {exc}")
        return
    await say(_playing_text(track))
    await _remember_search(query, {"kind": "youtube", "query": query})


async def _deny_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await update.callback_query.answer("Not authorized to use this bot.", show_alert=True)
    await _notify_owner(context, user)


async def _play_youtube_choice(callback, query):
    await callback.edit_message_text(f"Searching YouTube for: {query}...")
    await _play_youtube(callback.edit_message_text, query)


async def _cover(track):
    """The album cover as bytes: Telegram can't fetch it from the LAN itself."""
    if not track.album_id:
        return None
    try:
        return await asyncio.to_thread(navidrome.cover_art, track.album_id)
    except navidrome.NavidromeUnavailable as exc:
        logger.warning("No cover art for album %r: %s", track.album_id, exc)
        return None


async def _reply_with_cover(message, text, track):
    cover = await _cover(track)
    if cover:
        await message.reply_photo(photo=cover, caption=text)
    else:
        await message.reply_text(text)


async def _say_with_cover(callback, text, track):
    cover = await _cover(track)
    if not cover:
        await callback.edit_message_text(text)
        return
    await callback.message.reply_photo(photo=cover, caption=text, do_quote=False)
    await callback.message.delete()


async def _play_album_choice(callback, album):
    await callback.edit_message_text(f"Loading album: {_album_label(album)}...")
    try:
        selected = await asyncio.to_thread(navidrome.album_entries, album["id"])
        track = await asyncio.to_thread(player.play_entries, selected["entries"], selected["name"])
    except Exception as exc:
        logger.exception("Failed to play album %r", album.get("name"))
        await callback.edit_message_text(f"Couldn't play that album: {exc}")
        return
    await _say_with_cover(
        callback, f"Now playing album: {_album_label(selected)}\n{track.title}", track
    )
    await _remember_search(album["id"], {"kind": "album", "album": album})


async def _play_song_choice(callback, song):
    await callback.edit_message_text(f"Loading: {_song_label(song)}...")
    try:
        entries = await asyncio.to_thread(navidrome.song_queue, song["id"], song.get("album_id"))
        track = await asyncio.to_thread(player.play_entries, entries, song.get("title") or "track")
    except Exception as exc:
        logger.exception("Failed to play track %r", song.get("title"))
        await callback.edit_message_text(f"Couldn't play that: {exc}")
        return
    await _say_with_cover(callback, _playing_text(track), track)
    await _remember_search(song["id"], {"kind": "song", "song": song})


async def _on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny_callback(update, context)
        return

    callback = update.callback_query
    token = (callback.data or "").partition(CALLBACK_PREFIX)[2]
    choice = _choices.pop(token, None)
    if choice is None:
        # A double tap lands here too; editing would overwrite "Now playing".
        await callback.answer("That selection expired. Send /play again.", show_alert=True)
        return
    await callback.answer()
    _awaiting_play_text.discard(update.effective_user.id)

    if choice["kind"] == "youtube":
        await _play_youtube_choice(callback, choice["query"])
    elif choice["kind"] == "album":
        await _play_album_choice(callback, choice["album"])
    elif choice["kind"] == "song":
        await _play_song_choice(callback, choice["song"])


async def announce(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny(update, context)
        return

    user_id = update.effective_user.id
    _awaiting_play_text.discard(user_id)
    _awaiting_announce_text.discard(user_id)

    text = " ".join(context.args) if context.args else None
    if not text:
        _awaiting_announce_text.add(user_id)
        await update.message.reply_text("What should I announce?")
        return

    await _do_announce(update, context, text)


async def _do_announce(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    text = text.strip()
    if not text:
        await update.message.reply_text("Nothing to announce.")
        return
    if len(text) > ANNOUNCE_MAX_LENGTH:
        await update.message.reply_text(
            f"That's too long to announce ({len(text)} chars, max {ANNOUNCE_MAX_LENGTH})."
        )
        return

    try:
        url = await asyncio.to_thread(synthesize_and_serve, text, phrases.tts_lang())
        await asyncio.to_thread(player.announce, url)
    except Exception as exc:
        logger.exception("Failed to announce %r", text)
        await update.message.reply_text(f"Couldn't announce that: {exc}")
        return

    await update.message.reply_text(f"Announcing: {text}")


async def _route_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny(update, context)
        return

    menu_action = MENU_BUTTONS.get(update.message.text)
    if menu_action:
        await menu_action(update, context)
        return

    user_id = update.effective_user.id
    if user_id in _awaiting_announce_text:
        _awaiting_announce_text.discard(user_id)
        await _do_announce(update, context, update.message.text)
        return
    if user_id in _awaiting_play_text:
        _awaiting_play_text.discard(user_id)
        await _do_play(update, context, update.message.text)
        return
    await _do_play(update, context, update.message.text)


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny(update, context)
        return

    user_id = update.effective_user.id
    _awaiting_play_text.discard(user_id)
    _awaiting_announce_text.discard(user_id)

    try:
        await asyncio.to_thread(player.stop)
    except Exception as exc:
        logger.exception("Failed to stop casting")
        await update.message.reply_text(f"Couldn't stop: {exc}")
        return

    await update.message.reply_text("Stopped.")


async def nowplaying(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny(update, context)
        return

    user_id = update.effective_user.id
    _awaiting_play_text.discard(user_id)
    _awaiting_announce_text.discard(user_id)

    try:
        result = await asyncio.to_thread(player.now_playing)
    except Exception as exc:
        logger.exception("Failed to get now-playing status")
        await update.message.reply_text(f"Couldn't get status: {exc}")
        return

    if result is None:
        await update.message.reply_text("Nothing is playing.")
        return

    track, state = result
    await _reply_with_cover(update.message, _playing_text(track, state), track)


async def next_track(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny(update, context)
        return

    user_id = update.effective_user.id
    _awaiting_play_text.discard(user_id)
    _awaiting_announce_text.discard(user_id)

    try:
        track = await asyncio.to_thread(player.skip)
    except RuntimeError as exc:
        logger.info("Next track failed: %s", exc)
        await update.message.reply_text(f"Couldn't play the next track: {exc}")
        return
    except Exception as exc:
        logger.exception("Failed to play the next track")
        await update.message.reply_text(f"Couldn't play the next track: {exc}")
        return

    await _reply_with_cover(update.message, _playing_text(track), track)


def _volume_keyboard():
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"🔉 −{VOLUME_STEP}", callback_data=f"{VOLUME_CALLBACK_PREFIX}-{VOLUME_STEP}"
                ),
                InlineKeyboardButton(
                    f"🔊 +{VOLUME_STEP}", callback_data=f"{VOLUME_CALLBACK_PREFIX}+{VOLUME_STEP}"
                ),
            ]
        ]
    )


def _volume_action(args):
    """The player call for /volume's argument, or None unless it is one number."""
    if not args:
        return player.volume, ()
    if len(args) > 1:
        return None
    arg = args[0]
    try:
        value = int(arg)
    except ValueError:
        return None
    if arg[0] in "+-":
        return player.change_volume, (value,)
    return player.set_volume, (value,)


async def volume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny(update, context)
        return

    user_id = update.effective_user.id
    _awaiting_play_text.discard(user_id)
    _awaiting_announce_text.discard(user_id)

    action = _volume_action(context.args)
    if action is None:
        await update.message.reply_text(
            "Usage: /volume, /volume 30 to set a level, or /volume +10 / -10 to change it."
        )
        return

    method, args = action
    try:
        level = await asyncio.to_thread(method, *args)
    except Exception as exc:
        logger.exception("Failed to change the volume")
        await update.message.reply_text(f"Couldn't change the volume: {exc}")
        return

    await update.message.reply_text(f"Volume: {level}%", reply_markup=_volume_keyboard())


async def _on_volume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_allowed(update):
        await _deny_callback(update, context)
        return

    callback = update.callback_query
    delta = int(callback.data.partition(VOLUME_CALLBACK_PREFIX)[2])
    try:
        level = await asyncio.to_thread(player.change_volume, delta)
    except Exception as exc:
        logger.exception("Failed to change the volume")
        await callback.answer(f"Couldn't change the volume: {exc}", show_alert=True)
        return
    await callback.answer()

    try:
        await callback.edit_message_text(f"Volume: {level}%", reply_markup=_volume_keyboard())
    except BadRequest as exc:
        # At 0% or 100% the text is unchanged, and Telegram refuses a no-op edit.
        if "not modified" not in str(exc):
            raise


# Button taps arrive as plain text, so _route_text matches these labels first.
MENU_BUTTONS = {
    "▶️ Play": play,
    "📢 Announce": announce,
    "🔊 Volume": volume,
    "🎵 Now playing": nowplaying,
    "⏭ Next": next_track,
    "⏹ Stop": stop,
}
MENU_LAYOUT = [["▶️ Play", "📢 Announce", "🔊 Volume"], ["🎵 Now playing", "⏭ Next", "⏹ Stop"]]


conflict_detected = False


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    global conflict_detected
    if isinstance(context.error, Conflict):
        logger.error("Another bot instance is already polling with this token, exiting.")
        conflict_detected = True
        context.application.stop_running()
        return
    logger.error("Unhandled exception while processing update %r", update, exc_info=context.error)


async def _play_motion_sound(category: str) -> None:
    try:
        path = sounds.sound_path(category)
        if path is None:
            logger.info("No sound configured for motion category %r", category)
            return
        url = await asyncio.to_thread(serve_sound, path)
        await asyncio.to_thread(player.announce, url)
    except Exception:
        logger.exception("Failed to play motion sound")


async def _on_motion(category: str) -> None:
    logger.info("Motion detected: %s", category)
    if category == "unknown":
        return
    if phrases.in_quiet_hours():
        logger.info("Quiet hours active, skipping motion sound (%s)", category)
        return
    await _play_motion_sound(category)


_motion_task = None
_restore_task = None


async def post_init(app: Application) -> None:
    global _motion_task, _restore_task
    await app.bot.set_my_commands(
        [
            BotCommand("play", "Play from Navidrome or YouTube"),
            BotCommand("announce", "Speak a custom message"),
            BotCommand("nowplaying", "Show the current track"),
            BotCommand("next", "Play the next track"),
            BotCommand("stop", "Stop playback"),
            BotCommand("volume", "Show or set the speaker volume"),
            BotCommand("menu", "Show the button menu"),
        ]
    )
    # Device discovery can take a while; don't hold up polling for it.
    _restore_task = asyncio.create_task(asyncio.to_thread(player.restore))
    if motion.motion_detection_enabled():
        # post_init runs before Application.start(), so app.create_task() would
        # warn and not track this task for stop() to await; track it ourselves.
        _motion_task = asyncio.create_task(motion.run_forever(_on_motion))
        logger.info("Motion detection enabled, watching for camera events")
    else:
        logger.info("ONVIF_USER/ONVIF_PASS not set, motion detection disabled")


async def post_stop(app: Application) -> None:
    if _restore_task is not None:
        # Cancelling can't stop the to_thread worker, so wait for it.
        await _restore_task
    if _motion_task is not None:
        _motion_task.cancel()
        try:
            await _motion_task
        except asyncio.CancelledError:
            pass


def main() -> None:
    storage.init_db()
    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(post_init)
        .post_stop(post_stop)
        .build()
    )
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("play", play))
    app.add_handler(CommandHandler("announce", announce))
    app.add_handler(CommandHandler("nowplaying", nowplaying))
    app.add_handler(CommandHandler("next", next_track))
    app.add_handler(CommandHandler("stop", stop))
    app.add_handler(CommandHandler("volume", volume))
    app.add_handler(CommandHandler("menu", menu))
    app.add_handler(CommandHandler("whoami", whoami))
    app.add_handler(CallbackQueryHandler(_on_choice, pattern=f"^{CALLBACK_PREFIX}"))
    app.add_handler(CallbackQueryHandler(_on_volume, pattern=f"^{VOLUME_CALLBACK_PREFIX}"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _route_text))
    app.add_error_handler(error_handler)
    app.run_polling()
    if conflict_detected:
        sys.exit(1)


if __name__ == "__main__":
    main()
