import email.message
import hashlib
import json
import urllib.parse
from unittest.mock import Mock

import pytest

import navidrome


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("NAVIDROME_URL", "http://192.168.1.10:4533/")
    monkeypatch.setenv("NAVIDROME_USER", "gionn")
    monkeypatch.setenv("NAVIDROME_PASSWORD", "sesame")
    monkeypatch.setenv("NAVIDROME_TIMEOUT", "1.5")
    monkeypatch.delenv("NAVIDROME_FORMAT", raising=False)


def _query(url):
    return urllib.parse.parse_qs(urllib.parse.urlparse(url).query)


class _Response:
    def __init__(self, payload):
        self._payload = payload
        self.headers = email.message.Message()
        is_image = isinstance(payload, bytes)
        self.headers["Content-Type"] = "image/jpeg" if is_image else "application/json"

    def read(self):
        if isinstance(self._payload, bytes):
            return self._payload
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def test_enabled_requires_url_user_and_password(configured, monkeypatch):
    assert navidrome.enabled() is True

    for variable in ("NAVIDROME_URL", "NAVIDROME_USER", "NAVIDROME_PASSWORD"):
        monkeypatch.delenv(variable)
        assert navidrome.enabled() is False
        monkeypatch.setenv(variable, "x")


def test_stream_url_uses_token_auth_and_mp3(configured):
    url = navidrome.stream_url("song-1")

    assert url.startswith("http://192.168.1.10:4533/rest/stream.view?")
    query = _query(url)
    assert query["id"] == ["song-1"]
    assert query["format"] == ["mp3"]
    assert query["u"] == ["gionn"]
    assert query["v"] == ["1.16.1"]
    assert query["c"] == ["cucinacast"]
    assert query["f"] == ["json"]
    expected = hashlib.md5(("sesame" + query["s"][0]).encode(), usedforsecurity=False).hexdigest()
    assert query["t"] == [expected]


def test_stream_url_keeps_the_raw_format(configured, monkeypatch):
    monkeypatch.setenv("NAVIDROME_FORMAT", "raw")

    query = _query(navidrome.stream_url("song-1"))

    assert query["format"] == ["raw"]


def test_cover_url_targets_the_album(configured):
    url = navidrome.cover_url("album-1")

    assert "/rest/getCoverArt.view?" in url
    query = _query(url)
    assert query["id"] == ["album-1"]
    assert query["size"] == ["300"]


def test_search_returns_album_and_song_matches(configured, monkeypatch):
    calls = []

    def fake_request(method, params):
        calls.append((method, params))
        return {
            "searchResult3": {
                "album": [
                    {
                        "id": "a1",
                        "name": "Album One",
                        "artist": "Artist",
                        "songCount": 12,
                        "year": 2001,
                    }
                ],
                "song": [
                    {
                        "id": "s1",
                        "title": "Song One",
                        "artist": "Artist",
                        "album": "Album One",
                        "albumId": "a1",
                        "suffix": "mp3",
                    },
                    {
                        "id": "s2",
                        "title": "Song Two",
                        "artist": "Other Artist",
                        "album": "Album Two",
                        "albumId": "a2",
                        "suffix": "flac",
                        "year": 1999,
                    },
                ],
            }
        }

    monkeypatch.setattr(navidrome, "_request", fake_request)

    result = navidrome.search("query")

    assert calls[0][0] == "search3"
    assert calls[0][1]["query"] == "query"
    assert calls[0][1]["albumCount"] == navidrome.ALBUM_LIMIT
    assert calls[0][1]["songCount"] == navidrome.SONG_LIMIT
    assert [album["id"] for album in result["albums"]] == ["a1", "a2"]
    assert result["albums"][0]["song_count"] == 12
    assert result["albums"][0]["year"] == 2001
    assert result["albums"][1] == {
        "id": "a2",
        "name": "Album Two",
        "artist": "Other Artist",
        "song_count": None,
        "year": 1999,
    }
    assert [song["id"] for song in result["songs"]] == ["s1", "s2"]


def test_search_accepts_single_objects_instead_of_lists(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {
            "searchResult3": {
                "album": {"id": "a1", "name": "Album One", "artist": "Artist"},
                "song": {
                    "id": "s1",
                    "title": "Song One",
                    "artist": "Artist",
                    "album": "Album One",
                    "albumId": "a1",
                },
            }
        },
    )

    result = navidrome.search("query")

    assert [album["id"] for album in result["albums"]] == ["a1"]
    assert [song["id"] for song in result["songs"]] == ["s1"]


def test_search_treats_an_empty_response_as_no_match(configured, monkeypatch):
    monkeypatch.setattr(navidrome, "_request", lambda method, params: {})

    assert navidrome.search("query") == {"albums": [], "songs": []}


def test_album_entries_build_direct_stream_entries(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {
            "album": {
                "id": "a1",
                "name": "Album One",
                "artist": "Artist",
                "song": [
                    {"id": "s1", "title": "First", "artist": "Artist", "suffix": "mp3"},
                    {"id": "s2", "title": "Second", "artist": "Artist", "suffix": "flac"},
                ],
            }
        },
    )

    album = navidrome.album_entries("a1")

    assert album["id"] == "a1"
    assert album["name"] == "Album One"
    assert album["artist"] == "Artist"
    first = album["entries"][0]
    assert first["id"] == "s1"
    assert first["title"] == "First — Artist"
    assert first["url"].startswith("http://192.168.1.10:4533/rest/stream.view?")
    assert first["content_type"] == "audio/mpeg"
    assert "/rest/getCoverArt.view?" in first["thumb"]
    assert [entry["id"] for entry in album["entries"]] == ["s1", "s2"]


def test_album_entries_raises_when_the_album_has_no_songs(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {"album": {"id": "a1", "name": "Empty", "song": []}},
    )

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.album_entries("a1")


def test_song_entry_uses_the_song_suffix_for_raw_streams(configured, monkeypatch):
    monkeypatch.setenv("NAVIDROME_FORMAT", "raw")
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {
            "song": {
                "id": "s1",
                "title": "Song",
                "artist": "Artist",
                "albumId": "a1",
                "suffix": "flac",
            }
        },
    )

    entry = navidrome.song_entry("s1")

    assert entry["content_type"] == "audio/flac"
    assert _query(entry["url"])["format"] == ["raw"]


def test_song_entry_raises_when_song_is_missing(configured, monkeypatch):
    monkeypatch.setattr(navidrome, "_request", lambda method, params: {})

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.song_entry("missing")


def test_request_raises_when_not_configured(monkeypatch):
    for variable in ("NAVIDROME_URL", "NAVIDROME_USER", "NAVIDROME_PASSWORD"):
        monkeypatch.delenv(variable, raising=False)

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.search("query")


def test_request_wraps_network_errors(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome.urllib.request, "urlopen", Mock(side_effect=OSError("connection refused"))
    )

    with pytest.raises(navidrome.NavidromeUnavailable, match="connection refused"):
        navidrome.search("query")


def test_request_surfaces_api_errors(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome.urllib.request,
        "urlopen",
        Mock(
            return_value=_Response(
                {
                    "subsonic-response": {
                        "status": "failed",
                        "error": {"code": 40, "message": "Wrong username or password"},
                    }
                }
            )
        ),
    )

    with pytest.raises(navidrome.NavidromeUnavailable, match="Wrong username or password"):
        navidrome.search("query")


def test_request_rejects_unexpected_response_shapes(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome.urllib.request, "urlopen", Mock(return_value=_Response(["not", "an", "object"]))
    )

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.search("query")

    monkeypatch.setattr(
        navidrome.urllib.request,
        "urlopen",
        Mock(return_value=_Response({"subsonic-response": "not an object"})),
    )

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.search("query")


def test_request_hits_the_expected_endpoint(configured, monkeypatch):
    opened = []

    def fake_urlopen(url, timeout):
        opened.append((url, timeout))
        return _Response({"subsonic-response": {"status": "ok"}})

    monkeypatch.setattr(navidrome.urllib.request, "urlopen", fake_urlopen)

    navidrome.search("daft punk")

    url, timeout = opened[0]
    assert url.startswith("http://192.168.1.10:4533/rest/search3.view?")
    assert _query(url)["query"] == ["daft punk"]
    assert timeout == 1.5


def test_timeout_falls_back_to_default_on_bad_value(configured, monkeypatch):
    monkeypatch.setenv("NAVIDROME_TIMEOUT", "not-a-number")

    assert navidrome._timeout() == navidrome.DEFAULT_TIMEOUT


def test_search_tracks_are_normalised(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {
            "searchResult3": {
                "song": {"id": "s1", "title": "Song", "artist": "Artist", "albumId": "a1"}
            }
        },
    )

    result = navidrome.search("query")

    assert result["songs"] == [
        {
            "id": "s1",
            "title": "Song",
            "artist": "Artist",
            "album_id": "a1",
            "album": "",
            "year": None,
        }
    ]


@pytest.mark.parametrize(
    "result",
    [
        {"album": [{"name": "No id"}]},
        {"song": [{"title": "No id"}]},
        {"album": ["not an object"]},
        ["not", "an", "object"],
    ],
)
def test_search_wraps_malformed_results(configured, monkeypatch, result):
    monkeypatch.setattr(navidrome, "_request", lambda method, params: {"searchResult3": result})

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.search("query")


def test_album_entries_wraps_malformed_songs(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {"album": {"id": "a1", "song": [{"title": "No id"}]}},
    )

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.album_entries("a1")


@pytest.mark.parametrize(
    ("stream_format", "content_type"),
    [("mp3", "audio/mpeg"), ("opus", "audio/ogg"), ("aac", "audio/aac"), ("weird", "audio/mpeg")],
)
def test_song_entry_content_type_matches_the_transcoded_format(
    configured, monkeypatch, stream_format, content_type
):
    monkeypatch.setenv("NAVIDROME_FORMAT", stream_format)
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {"song": {"id": "s1", "title": "Song", "suffix": "flac"}},
    )

    assert navidrome.song_entry("s1")["content_type"] == content_type


def test_request_surfaces_non_object_api_errors(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome.urllib.request,
        "urlopen",
        Mock(return_value=_Response({"subsonic-response": {"status": "failed", "error": "bad"}})),
    )

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.search("query")


@pytest.mark.parametrize("value", ["0", "-1"])
def test_timeout_falls_back_to_default_when_not_positive(configured, monkeypatch, value):
    monkeypatch.setenv("NAVIDROME_TIMEOUT", value)

    assert navidrome._timeout() == navidrome.DEFAULT_TIMEOUT


def test_album_entries_carry_music_track_metadata_for_the_cast_receiver(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {
            "album": {
                "id": "a1",
                "name": "Album One",
                "artist": "Band",
                "song": [{"id": "s1", "title": "First", "artist": "Singer"}],
            }
        },
    )

    entry = navidrome.album_entries("a1")["entries"][0]

    assert entry.get("cast_metadata") == {
        "metadataType": 3,
        "title": "First",
        "artist": "Singer",
        "albumName": "Album One",
    }


def test_cover_art_downloads_the_album_image(configured, monkeypatch):
    opened = []

    def fake_urlopen(url, timeout):
        opened.append(url)
        return _Response(b"\xff\xd8jpeg")

    monkeypatch.setattr(navidrome.urllib.request, "urlopen", fake_urlopen)

    assert navidrome.cover_art("a1") == b"\xff\xd8jpeg"
    assert "/rest/getCoverArt.view?" in opened[0]
    assert _query(opened[0])["id"] == ["a1"]
    assert _query(opened[0])["size"] == ["600"]


def test_cover_art_wraps_failures(configured, monkeypatch):
    monkeypatch.setattr(navidrome.urllib.request, "urlopen", Mock(side_effect=OSError("down")))

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.cover_art("a1")


def test_entries_carry_their_album_id(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {"song": {"id": "s1", "title": "Song", "albumId": "a9"}},
    )

    assert navidrome.song_entry("s1").get("album_id") == "a9"


def test_cover_art_rejects_an_api_error_sent_as_json(configured, monkeypatch):
    error = {"subsonic-response": {"status": "failed", "error": {"code": 70, "message": "nope"}}}
    monkeypatch.setattr(navidrome.urllib.request, "urlopen", Mock(return_value=_Response(error)))

    with pytest.raises(navidrome.NavidromeUnavailable):
        navidrome.cover_art("missing")


def test_search_turns_numeric_names_into_text(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {
            "searchResult3": {
                "album": [{"id": "a1", "name": 1999, "artist": 42}],
                "song": [{"id": "s1", "title": 2112, "album": 1984, "albumId": "a2"}],
            }
        },
    )

    result = navidrome.search("query")

    assert result["albums"][0] == {
        "id": "a1",
        "name": "1999",
        "artist": "42",
        "song_count": None,
        "year": None,
    }
    assert result["albums"][1]["name"] == "1984"
    assert result["songs"][0]["title"] == "2112"


def test_album_entries_turn_a_numeric_album_name_into_text(configured, monkeypatch):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {"album": {"id": "a1", "name": 1999, "song": [{"id": "s1"}]}},
    )

    assert navidrome.album_entries("a1")["name"] == "1999"


@pytest.mark.parametrize("value", [None, 0, -1, "", "abc", "12", True])
def test_search_drops_a_missing_or_invalid_count_and_year(configured, monkeypatch, value):
    monkeypatch.setattr(
        navidrome,
        "_request",
        lambda method, params: {
            "searchResult3": {
                "album": [{"id": "a1", "name": "A", "songCount": value, "year": value}]
            }
        },
    )

    album = navidrome.search("query")["albums"][0]

    assert album["song_count"] is None
    assert album["year"] is None


def _fake_album_and_song(calls, album_songs):
    def fake_request(method, params):
        calls.append(method)
        if method == "getAlbum":
            return {"album": {"id": "a1", "name": "Album", "song": album_songs}}
        return {"song": {"id": params["id"], "title": "Lone", "albumId": "a1"}}

    return fake_request


def test_song_queue_starts_at_the_song_and_wraps_round_the_album(configured, monkeypatch):
    calls = []
    songs = [{"id": sid, "title": sid} for sid in ("s1", "s2", "s3")]
    monkeypatch.setattr(navidrome, "_request", _fake_album_and_song(calls, songs))

    entries = navidrome.song_queue("s2", "a1")

    assert [entry["id"] for entry in entries] == ["s2", "s3", "s1"]
    assert calls == ["getAlbum"]


def test_song_queue_plays_the_song_alone_when_the_album_lacks_it(configured, monkeypatch):
    calls = []
    songs = [{"id": "s1", "title": "s1"}]
    monkeypatch.setattr(navidrome, "_request", _fake_album_and_song(calls, songs))

    entries = navidrome.song_queue("s9", "a1")

    assert [entry["id"] for entry in entries] == ["s9"]
    assert calls == ["getAlbum", "getSong"]


def test_song_queue_plays_the_song_alone_without_an_album(configured, monkeypatch):
    calls = []
    monkeypatch.setattr(navidrome, "_request", _fake_album_and_song(calls, []))

    entries = navidrome.song_queue("s9", "")

    assert [entry["id"] for entry in entries] == ["s9"]
    assert calls == ["getSong"]


def test_song_queue_plays_the_song_alone_when_the_album_is_empty(configured, monkeypatch):
    calls = []
    monkeypatch.setattr(navidrome, "_request", _fake_album_and_song(calls, []))

    entries = navidrome.song_queue("s9", "a1")

    assert [entry["id"] for entry in entries] == ["s9"]
    assert calls == ["getAlbum", "getSong"]
