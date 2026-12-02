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


def test_recent_items_empty_without_plays():
    assert storage.recent_items() == []


def test_recent_items_returns_newest_first_with_payload():
    storage.record_recent("album", "a1", "Discovery", {"id": "a1", "name": "Discovery"})
    storage.record_recent("youtube", "lofi", "lofi", {"query": "lofi"})

    assert storage.recent_items() == [
        {"kind": "youtube", "key": "lofi", "label": "lofi", "payload": {"query": "lofi"}},
        {
            "kind": "album",
            "key": "a1",
            "label": "Discovery",
            "payload": {"id": "a1", "name": "Discovery"},
        },
    ]


def test_record_recent_moves_a_replayed_item_to_the_top():
    storage.record_recent("album", "a1", "Old label", {"id": "a1"})
    storage.record_recent("youtube", "lofi", "lofi", {"query": "lofi"})
    storage.record_recent("album", "a1", "Discovery", {"id": "a1"})

    items = storage.recent_items()
    assert [(i["kind"], i["key"], i["label"]) for i in items] == [
        ("album", "a1", "Discovery"),
        ("youtube", "lofi", "lofi"),
    ]


def test_record_recent_keeps_the_same_key_apart_across_kinds():
    storage.record_recent("album", "x", "Album x", {})
    storage.record_recent("song", "x", "Song x", {})

    assert [i["kind"] for i in storage.recent_items()] == ["song", "album"]


def test_record_recent_trims_to_the_limit(monkeypatch):
    monkeypatch.setattr(storage, "RECENT_LIMIT", 3)
    for n in range(5):
        storage.record_recent("youtube", f"q{n}", f"q{n}", {"query": f"q{n}"})

    assert [i["key"] for i in storage.recent_items(limit=10)] == ["q4", "q3", "q2"]


def test_recent_items_honours_the_limit():
    for n in range(3):
        storage.record_recent("youtube", f"q{n}", f"q{n}", {"query": f"q{n}"})

    assert [i["key"] for i in storage.recent_items(limit=2)] == ["q2", "q1"]
