"""SQLite connection and schema."""

import sqlite3
from pathlib import Path

SCHEMA = """
-- Directories are Fever groups. Ids start at 1: group 0 means all items.
CREATE TABLE IF NOT EXISTS directories (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS feeds (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    url_key              TEXT NOT NULL UNIQUE,
    url                  TEXT NOT NULL,
    config_title         TEXT,
    feed_title           TEXT,
    site_url             TEXT,
    directory_id         INTEGER REFERENCES directories(id) ON DELETE SET NULL,
    etag                 TEXT,
    last_modified        TEXT,
    fetch_seq            INTEGER NOT NULL DEFAULT 0,
    first_fetched_at     INTEGER,
    last_success_at      INTEGER,
    last_updated_at      INTEGER,
    last_error           TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    favicon_checked_at   INTEGER,
    -- 1 for the archive feed that keeps starred items of deleted feeds. Never crawled.
    is_virtual           INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS feed_sources (
    feed_id   INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    source    TEXT NOT NULL,
    priority  INTEGER NOT NULL,
    url       TEXT NOT NULL,
    title     TEXT,
    directory TEXT,
    PRIMARY KEY (feed_id, source)
);

CREATE TABLE IF NOT EXISTS items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    feed_id       INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    dedup_key     TEXT NOT NULL,
    title         TEXT,
    author        TEXT,
    html          TEXT,
    url           TEXT,
    published_at  INTEGER NOT NULL,
    fetched_at    INTEGER NOT NULL,
    is_read       INTEGER NOT NULL DEFAULT 0,
    read_at       INTEGER,
    is_saved      INTEGER NOT NULL DEFAULT 0,
    is_hidden     INTEGER NOT NULL DEFAULT 0,
    last_seen_seq INTEGER NOT NULL,
    UNIQUE (feed_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS items_unread ON items (is_read, id);
CREATE INDEX IF NOT EXISTS items_fetched_at ON items (fetched_at);
CREATE INDEX IF NOT EXISTS items_saved ON items (is_saved, id);

CREATE TABLE IF NOT EXISTS favicons (
    feed_id    INTEGER PRIMARY KEY REFERENCES feeds(id) ON DELETE CASCADE,
    mime       TEXT NOT NULL,
    data       BLOB NOT NULL,
    fetched_at INTEGER NOT NULL
);

-- Validators for conditional GET of dynamic OPML. Cleared at every startup, so
-- the first fetch after a config change always reads the whole OPML.
CREATE TABLE IF NOT EXISTS opml_cache (
    url           TEXT PRIMARY KEY,
    etag          TEXT,
    last_modified TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def connect(path: str, busy_timeout_ms: int) -> sqlite3.Connection:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # One connection used from the event loop only. check_same_thread is off because
    # the loop may not run on the thread that opened the connection (e.g. TestClient).
    conn = sqlite3.connect(
        path, timeout=busy_timeout_ms / 1000, autocommit=True, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


class transaction:
    """BEGIN IMMEDIATE ... COMMIT, rolled back on error."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def __enter__(self) -> sqlite3.Connection:
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.conn.execute("COMMIT")
        elif self.conn.in_transaction:
            # On some errors (a full disk, for one) SQLite has already rolled
            # back. ROLLBACK would then fail, and its error hide the first one.
            self.conn.execute("ROLLBACK")


# "column IN (ids)", with the ids bound as one JSON array. A client of the Fever
# API decides how many it sends, and SQLite limits the variables of a statement:
# one "?" for each id fails with "too many SQL variables" on a long list.
IN_IDS = "IN (SELECT value FROM json_each(?))"


# The meta key for when the last crawl finished. Written by the crawler, and
# given to clients by the Fever API.
LAST_REFRESHED_KEY = "last_refreshed_on_time"


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
