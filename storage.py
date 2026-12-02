"""Persistent sqlite storage for play history, recent picks and search-result caching, no
Telegram/casting dependency."""

import json
import sqlite3
import time
from pathlib import Path

DB_PATH = Path(__file__).parent / "cucinacast.db"

HISTORY_LIMIT = 20
CACHE_TTL_SECONDS = 7 * 24 * 3600
RECENT_LIMIT = 20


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
            "CREATE TABLE IF NOT EXISTS recent (kind TEXT, key TEXT, label TEXT, payload TEXT, "
            "played_at REAL, PRIMARY KEY (kind, key))"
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


def record_recent(kind, key, label, payload):
    """Remember a pick for the bare-/play shortcuts; replaying one moves it to the top."""
    with _connect() as conn:
        conn.execute(
            "INSERT INTO recent (kind, key, label, payload, played_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(kind, key) DO UPDATE SET "
            "label = excluded.label, payload = excluded.payload, played_at = excluded.played_at",
            (kind, key, label, json.dumps(payload), time.time()),
        )
        conn.execute(
            "DELETE FROM recent WHERE rowid NOT IN ("
            "SELECT rowid FROM recent ORDER BY played_at DESC, rowid DESC LIMIT ?"
            ")",
            (RECENT_LIMIT,),
        )


def recent_items(limit=RECENT_LIMIT):
    with _connect() as conn:
        rows = conn.execute(
            "SELECT kind, key, label, payload FROM recent "
            "ORDER BY played_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [
        {"kind": kind, "key": key, "label": label, "payload": json.loads(payload)}
        for kind, key, label, payload in rows
    ]
