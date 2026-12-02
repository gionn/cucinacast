import sqlite3

import storage


def test_init_db_drops_legacy_devices_table():
    with storage._connect() as conn:
        conn.execute("CREATE TABLE devices (mac TEXT PRIMARY KEY, nickname TEXT NOT NULL)")
    storage.init_db()
    with storage._connect() as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='devices'"
        ).fetchall()
    assert rows == []


def test_init_db_is_idempotent():
    storage.init_db()
    storage.init_db()


def test_init_db_cleans_each_database(monkeypatch, tmp_path):
    for name in ("a.db", "b.db"):
        path = tmp_path / name
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE devices (mac TEXT PRIMARY KEY)")
        db.close()
        monkeypatch.setattr(storage, "DB_PATH", path)
        storage.init_db()
    for name in ("a.db", "b.db"):
        conn = sqlite3.connect(tmp_path / name)
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        conn.close()
        assert "devices" not in tables


def test_recent_ids_empty_for_unknown_query():
    assert storage.recent_ids("nonexistent") == set()


def test_record_play_tracked_in_recent_ids():
    storage.record_play("daft punk", "abc123")
    assert storage.recent_ids("daft punk") == {"abc123"}


def test_recent_ids_scoped_per_query():
    storage.record_play("daft punk", "abc123")
    storage.record_play("coldplay", "def456")
    assert storage.recent_ids("daft punk") == {"abc123"}
    assert storage.recent_ids("coldplay") == {"def456"}


def test_record_play_prunes_beyond_history_limit(monkeypatch):
    monkeypatch.setattr(storage, "HISTORY_LIMIT", 3)
    for i in range(5):
        storage.record_play("daft punk", f"id{i}")
    assert storage.recent_ids("daft punk") == {"id2", "id3", "id4"}


def test_record_play_prunes_even_when_same_id_replayed(monkeypatch):
    monkeypatch.setattr(storage, "HISTORY_LIMIT", 3)
    for _ in range(10):
        storage.record_play("daft punk", "same-id")
    with storage._connect() as conn:
        row_count = conn.execute(
            "SELECT COUNT(*) FROM plays WHERE query = ?", ("daft punk",)
        ).fetchone()[0]
    assert row_count <= 3


def test_record_play_breaks_played_at_ties_by_insertion_order(monkeypatch):
    monkeypatch.setattr(storage, "HISTORY_LIMIT", 3)
    monkeypatch.setattr(storage.time, "time", lambda: 1000.0)
    for i in range(5):
        storage.record_play("daft punk", f"id{i}")
    assert storage.recent_ids("daft punk") == {"id2", "id3", "id4"}


def test_init_db_drops_null_query_rows():
    storage.store_pool(None, [{"id": "a", "title": "Song A", "view_count": 100}])
    storage.record_play(None, "x")
    storage.init_db()
    with storage._connect() as conn:
        cache_nulls = conn.execute(
            "SELECT COUNT(*) FROM search_cache WHERE query IS NULL"
        ).fetchone()
        play_nulls = conn.execute("SELECT COUNT(*) FROM plays WHERE query IS NULL").fetchone()
    assert cache_nulls[0] == 0
    assert play_nulls[0] == 0


def test_store_pool_null_query_replaces_and_hits_null_safely():
    storage.store_pool(None, [{"id": "a", "title": "Song A", "view_count": 100}])
    assert storage.cached_pool(None, min_count=1) == [
        {"id": "a", "title": "Song A", "view_count": 100}
    ]
    storage.store_pool(None, [{"id": "b", "title": "Song B", "view_count": 200}])
    assert [e["id"] for e in storage.cached_pool(None, min_count=1)] == ["b"]


def test_recent_ids_null_query_is_null_safe():
    storage.record_play(None, "abc")
    assert storage.recent_ids(None) == {"abc"}
    assert storage.recent_ids("daft punk") == set()


def test_cached_pool_miss_when_absent():
    assert storage.cached_pool("daft punk", min_count=5) is None


def test_store_pool_then_cached_pool_hit():
    entries = [{"id": "a", "title": "Song A", "view_count": 100}]
    storage.store_pool("daft punk", entries)
    assert storage.cached_pool("daft punk", min_count=1) == entries


def test_cached_pool_miss_when_fewer_rows_than_requested():
    storage.store_pool("daft punk", [{"id": "a", "title": "Song A", "view_count": 100}])
    assert storage.cached_pool("daft punk", min_count=2) is None


def test_cached_pool_miss_when_stale(monkeypatch):
    storage.store_pool("daft punk", [{"id": "a", "title": "Song A", "view_count": 100}])
    monkeypatch.setattr(storage, "CACHE_TTL_SECONDS", -1)
    assert storage.cached_pool("daft punk", min_count=1) is None


def test_store_pool_replaces_previous_entries():
    storage.store_pool("daft punk", [{"id": "a", "title": "Song A", "view_count": 100}])
    storage.store_pool("daft punk", [{"id": "b", "title": "Song B", "view_count": 200}])
    cached = storage.cached_pool("daft punk", min_count=1)
    assert [e["id"] for e in cached] == ["b"]


def test_saved_queue_round_trips():
    entries = [{"id": "a", "title": "A", "url": "u"}, {"id": "b", "title": "B", "url": "v"}]

    storage.save_queue("daft punk", entries, 1, "http://stream/b")

    assert storage.load_queue() == {
        "query": "daft punk",
        "entries": entries,
        "index": 1,
        "content_hash": storage.content_hash("http://stream/b"),
    }


def test_saving_the_queue_again_replaces_it():
    storage.save_queue("first", [{"id": "a"}], 0, "x")
    storage.save_queue(None, [{"id": "b"}], 0, "y")

    saved = storage.load_queue()
    assert saved["query"] is None
    assert saved["entries"] == [{"id": "b"}]


def test_cleared_queue_loads_as_nothing():
    storage.save_queue("q", [{"id": "a"}], 0, "x")

    storage.clear_queue()

    assert storage.load_queue() is None


def test_init_db_replaces_a_queue_table_that_stored_raw_content_ids():
    with storage._connect() as conn:
        conn.execute("DROP TABLE IF EXISTS queue_state")
        conn.execute(
            "CREATE TABLE queue_state (id INTEGER PRIMARY KEY CHECK (id = 1), "
            "query TEXT, entries TEXT, idx INTEGER, content_id TEXT, saved_at REAL)"
        )
        conn.execute(
            "INSERT INTO queue_state VALUES (1, NULL, '[]', 0, 'http://nav/a?t=secrettoken', 0)"
        )

    storage.init_db()

    assert storage.load_queue() is None
    storage.save_queue(None, [{"id": "a"}], 0, "http://nav/a")
    assert storage.load_queue()["entries"] == [{"id": "a"}]


def test_recent_searches_empty_without_plays():
    assert storage.recent_searches() == []


def test_recent_searches_returns_choices_newest_first():
    storage.record_search("album", "a1", {"kind": "album", "album": {"id": "a1"}})
    storage.record_search("youtube", "lofi", {"kind": "youtube", "query": "lofi"})

    assert storage.recent_searches() == [
        {"kind": "youtube", "query": "lofi"},
        {"kind": "album", "album": {"id": "a1"}},
    ]


def test_record_search_moves_a_replayed_search_to_the_top():
    storage.record_search("album", "a1", {"kind": "album", "album": {"id": "a1", "name": "Old"}})
    storage.record_search("youtube", "lofi", {"kind": "youtube", "query": "lofi"})
    storage.record_search("album", "a1", {"kind": "album", "album": {"id": "a1", "name": "New"}})

    assert storage.recent_searches() == [
        {"kind": "album", "album": {"id": "a1", "name": "New"}},
        {"kind": "youtube", "query": "lofi"},
    ]


def test_record_search_keeps_the_same_key_apart_across_kinds():
    storage.record_search("album", "x", {"kind": "album"})
    storage.record_search("song", "x", {"kind": "song"})

    assert storage.recent_searches() == [{"kind": "song"}, {"kind": "album"}]


def test_record_search_trims_to_the_limit(monkeypatch):
    monkeypatch.setattr(storage, "RECENT_SEARCHES_LIMIT", 3)
    for n in range(5):
        storage.record_search("youtube", f"q{n}", {"kind": "youtube", "query": f"q{n}"})

    assert [c["query"] for c in storage.recent_searches()] == ["q4", "q3", "q2"]
