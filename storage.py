"""Persistent sqlite storage for play history and search-result caching, no
Telegram/casting dependency."""

import json
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(__file__).parent / "cucinacast.db"

HISTORY_LIMIT = 20
CACHE_TTL_SECONDS = 7 * 24 * 3600


def _connect():
    return sqlite3.connect(DB_PATH)


def init_db():
    """Create the schema and drop tables left by removed features. Call once at
    startup so _connect() stays free of DDL, which takes a heavier lock than
    normal reads/writes."""
    with _connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS plays (query TEXT, video_id TEXT, played_at REAL)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS search_cache "
            "(query TEXT, video_id TEXT, title TEXT, view_count INTEGER, fetched_at REAL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS queue_state (id INTEGER PRIMARY KEY CHECK (id = 1), "
            "query TEXT, entries TEXT, idx INTEGER, content_id TEXT, saved_at REAL)"
        )
        conn.execute("DROP TABLE IF EXISTS devices")  # legacy Bluetooth-presence table
        # No valid row has a NULL query; drop any that remain.
        conn.execute("DELETE FROM plays WHERE query IS NULL")
        conn.execute("DELETE FROM search_cache WHERE query IS NULL")


def record_play(query, video_id):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO plays (query, video_id, played_at) VALUES (?, ?, ?)",
            (query, video_id, time.time()),
        )
        conn.execute(
            "DELETE FROM plays WHERE query IS ? AND rowid NOT IN ("
            "SELECT rowid FROM plays WHERE query IS ? ORDER BY played_at DESC, rowid DESC LIMIT ?"
            ")",
            (query, query, HISTORY_LIMIT),
        )


def recent_ids(query):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT video_id FROM plays WHERE query IS ? "
            "ORDER BY played_at DESC, rowid DESC LIMIT ?",
            (query, HISTORY_LIMIT),
        ).fetchall()
    return {row[0] for row in rows}


def cached_pool(query, min_count):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT video_id, title, view_count, fetched_at FROM search_cache "
            "WHERE query IS ? ORDER BY rowid",
            (query,),
        ).fetchall()
    if len(rows) < min_count:
        return None
    if time.time() - max(row[3] for row in rows) > CACHE_TTL_SECONDS:
        return None
    return [{"id": row[0], "title": row[1], "view_count": row[2]} for row in rows]


def store_pool(query, entries):
    fetched_at = time.time()
    with _connect() as conn:
        conn.execute("DELETE FROM search_cache WHERE query IS ?", (query,))
        conn.executemany(
            "INSERT INTO search_cache (query, video_id, title, view_count, fetched_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(query, e["id"], e["title"], e.get("view_count"), fetched_at) for e in entries],
        )


def save_queue(query, entries, index, content_id):
    """Keep the player's queue so it survives a restart; one row at most."""
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO queue_state "
            "(id, query, entries, idx, content_id, saved_at) VALUES (1, ?, ?, ?, ?, ?)",
            (query, json.dumps(entries), index, content_id, time.time()),
        )


def load_queue():
    with _connect() as conn:
        row = conn.execute(
            "SELECT query, entries, idx, content_id FROM queue_state WHERE id = 1"
        ).fetchone()
    if row is None:
        return None
    query, entries, index, content_id = row
    return {
        "query": query,
        "entries": json.loads(entries),
        "index": index,
        "content_id": content_id,
    }


def clear_queue():
    with _connect() as conn:
        conn.execute("DELETE FROM queue_state")
