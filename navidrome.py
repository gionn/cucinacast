"""Optional Navidrome backend: search albums and songs, stream them directly."""

import contextlib
import hashlib
import json
import logging
import os
import secrets
import urllib.parse
import urllib.request

logger = logging.getLogger(__name__)

API_VERSION = "1.16.1"
CLIENT_NAME = "cucinacast"
ALBUM_LIMIT = 5
SONG_LIMIT = 5
DEFAULT_TIMEOUT = 3.0

_MIME_TYPES = {
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "opus": "audio/ogg",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "wav": "audio/wav",
    "wma": "audio/x-ms-wma",
}


class NavidromeUnavailable(Exception):
    """Navidrome is not configured, unreachable, or returned an error."""


def _config():
    return (
        (os.environ.get("NAVIDROME_URL") or "").strip(),
        (os.environ.get("NAVIDROME_USER") or "").strip(),
        os.environ.get("NAVIDROME_PASSWORD") or "",
    )


def enabled():
    return all(_config())


def _timeout():
    value = os.environ.get("NAVIDROME_TIMEOUT")
    if not value:
        return DEFAULT_TIMEOUT
    try:
        timeout = float(value)
    except ValueError:
        timeout = 0
    if timeout <= 0:
        logger.warning("Ignoring invalid NAVIDROME_TIMEOUT=%r", value)
        return DEFAULT_TIMEOUT
    return timeout


def _stream_format():
    return os.environ.get("NAVIDROME_FORMAT") or "mp3"


def _auth_params():
    _, user, password = _config()
    salt = secrets.token_hex(4)
    # Subsonic mandates MD5 for token authentication; it is not a security choice.
    token = hashlib.md5((password + salt).encode("utf-8"), usedforsecurity=False).hexdigest()
    return {
        "u": user,
        "t": token,
        "s": salt,
        "v": API_VERSION,
        "c": CLIENT_NAME,
        "f": "json",
    }


def _api_url(method, params):
    url, _, _ = _config()
    query = {**_auth_params(), **params}
    return f"{url.rstrip('/')}/rest/{method}.view?{urllib.parse.urlencode(query)}"


def _fetch(method, params):
    if not enabled():
        raise NavidromeUnavailable("Navidrome is not configured")
    url = _api_url(method, params)
    try:
        with urllib.request.urlopen(url, timeout=_timeout()) as response:  # noqa: S310
            return response.read(), response.headers.get_content_type()
    except Exception as exc:
        raise NavidromeUnavailable(f"Navidrome {method} request failed: {exc}") from exc


def _request(method, params):
    raw, _ = _fetch(method, params)
    try:
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("unexpected response")
    except Exception as exc:
        raise NavidromeUnavailable(f"Navidrome {method} request failed: {exc}") from exc
    body = payload.get("subsonic-response")
    if not isinstance(body, dict):
        raise NavidromeUnavailable(f"Navidrome {method} returned an unexpected response")
    if body.get("status") != "ok":
        error = body.get("error")
        message = error.get("message") if isinstance(error, dict) else None
        message = message or f"Navidrome {method} failed"
        raise NavidromeUnavailable(message)
    return body


@contextlib.contextmanager
def _parsing(method):
    try:
        yield
    except (KeyError, TypeError, AttributeError) as exc:
        raise NavidromeUnavailable(f"Navidrome {method} returned malformed data: {exc!r}") from exc


def _as_list(value):
    if not value:
        return []
    return value if isinstance(value, list) else [value]


def _text(value):
    # Chat labels need strings; a server may send a title like 1999 as a number.
    return "" if value is None else str(value)


def _count(value):
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _album(item):
    return {
        "id": item["id"],
        "name": _text(item.get("name") or item.get("title")),
        "artist": _text(item.get("artist")),
        "song_count": _count(item.get("songCount")),
        "year": _count(item.get("year")),
    }


def _song(item):
    return {
        "id": item["id"],
        "title": _text(item.get("title")),
        "artist": _text(item.get("artist")),
        "album": _text(item.get("album")),
        "album_id": item.get("albumId") or "",
        "year": _count(item.get("year")),
    }


def _with_song_albums(albums, songs, limit):
    seen = {album["id"] for album in albums}
    merged = list(albums)
    for song in songs:
        album_id = song["album_id"]
        if not album_id or not song["album"] or album_id in seen:
            continue
        seen.add(album_id)
        merged.append(
            {
                "id": album_id,
                "name": song["album"],
                "artist": song["artist"],
                "song_count": None,
                "year": song["year"],
            }
        )
    return merged[:limit]


def search(query, album_limit=ALBUM_LIMIT, song_limit=SONG_LIMIT):
    body = _request(
        "search3",
        {
            "query": query,
            "albumCount": album_limit,
            "albumOffset": 0,
            "songCount": song_limit,
            "songOffset": 0,
            "artistCount": 0,
        },
    )
    with _parsing("search3"):
        result = body.get("searchResult3") or {}
        albums = [_album(item) for item in _as_list(result.get("album"))]
        songs = [_song(item) for item in _as_list(result.get("song"))]
        return {"albums": _with_song_albums(albums, songs, album_limit), "songs": songs}


def _display_title(title, artist):
    if not artist or artist == title:
        return title
    return f"{title} — {artist}"


def _content_type(song, stream_format):
    if stream_format == "raw":
        stream_format = song.get("suffix") or ""
    return _MIME_TYPES.get(stream_format.lower(), "audio/mpeg")


def _entry(song, album):
    album_id = song.get("albumId") or album.get("id")
    title = _text(song.get("title") or "Unknown")
    artist = _text(song.get("artist") or album.get("artist"))
    stream_format = _stream_format()
    return {
        "id": song["id"],
        "title": _display_title(title, artist),
        # No stream or cover URL: they carry an auth token, so castyt builds
        # them at play time and the queue can be saved as it is.
        "content_type": _content_type(song, stream_format),
        # Kept so the stream URL still matches content_type if NAVIDROME_FORMAT changes.
        "format": stream_format,
        "album_id": album_id or None,
        # Music-track metadata gives senders like Android's media controls
        # separate title, artist and album fields.
        "cast_metadata": {
            "metadataType": 3,
            "title": title,
            "artist": artist,
            "albumName": _text(album.get("name") or song.get("album")),
        },
    }


def _album_with_entries(album_id):
    body = _request("getAlbum", {"id": album_id})
    with _parsing("getAlbum"):
        album = body.get("album") or {}
        return {
            "id": album.get("id") or album_id,
            "name": _text(album.get("name")),
            "artist": _text(album.get("artist")),
            "entries": [_entry(song, album) for song in _as_list(album.get("song"))],
        }


def album_entries(album_id):
    album = _album_with_entries(album_id)
    if not album["entries"]:
        raise NavidromeUnavailable("The album has no songs")
    return album


def song_entry(song_id):
    body = _request("getSong", {"id": song_id})
    with _parsing("getSong"):
        song = body.get("song") or {}
        if not song:
            raise NavidromeUnavailable("The song was not found")
        return _entry(song, {})


def song_queue(song_id, album_id):
    """The song's album, starting at the song and wrapping round to the tracks before it."""
    if album_id:
        entries = _album_with_entries(album_id)["entries"]
        ids = [entry["id"] for entry in entries]
        if song_id in ids:
            start = ids.index(song_id)
            return entries[start:] + entries[:start]
    return [song_entry(song_id)]


def stream_url(song_id, stream_format=None):
    return _api_url("stream", {"id": song_id, "format": stream_format or _stream_format()})


def cover_art(album_id, size=600):
    """Download an album cover, for chat clients that can't reach the server."""
    data, content_type = _fetch("getCoverArt", {"id": album_id, "size": size})
    if not content_type.startswith("image/"):
        # Subsonic reports errors as a JSON body with HTTP 200.
        raise NavidromeUnavailable(f"Navidrome returned {content_type} instead of a cover")
    return data


def cover_url(album_id, size=300):
    return _api_url("getCoverArt", {"id": album_id, "size": size})
