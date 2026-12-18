"""Reconcile the configured feeds (YAML and dynamic OPML) with the database.

Every feed remembers where it came from (its sources). A feed is deleted
only when no source is left. The source with the smallest priority decides
the URL, title and directory: YAML is 0, dynamic OPML is its position in the
config plus 1 (directories from the top, then ungrouped).

Starred items of a deleted feed are moved to the virtual archive feed first.
"""

import logging
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass

from ayame.config import Config
from ayame.db import transaction
from ayame.logutil import fields
from ayame.urlkey import url_key

log = logging.getLogger(__name__)

YAML_SOURCE = "yaml"
YAML_PRIORITY = 0
# Real url_keys start with a host name, so this can never collide with one.
ARCHIVE_FEED_KEY = "#archived"


def opml_source(url: str) -> str:
    return f"opml:{url}"


@dataclass(frozen=True)
class SourceFeed:
    url: str
    title: str | None
    directory: str | None


def sync_config(conn: sqlite3.Connection, config: Config) -> None:
    """Apply the config file at startup."""
    with transaction(conn):
        _rekey(conn)
        _replace_source(
            conn,
            YAML_SOURCE,
            YAML_PRIORITY,
            [SourceFeed(f.url, f.title, f.directory) for f in config.feeds],
        )

        configured = {
            opml_source(o.url): (i + 1, o.directory)
            for i, o in enumerate(config.dynamic_opml)
        }
        existing = {
            row["source"]
            for row in conn.execute(
                "SELECT DISTINCT source FROM feed_sources WHERE source LIKE 'opml:%'"
            )
        }
        for source in existing - configured.keys():
            log.info(
                "dynamic OPML removed from config",
                extra=fields(opml=source.removeprefix("opml:")),
            )
            conn.execute("DELETE FROM feed_sources WHERE source = ?", (source,))
        for source, (priority, directory) in configured.items():
            conn.execute(
                "UPDATE feed_sources SET priority = ?, directory = ? WHERE source = ?",
                (priority, directory, source),
            )
        # A changed exclude or directory must be applied even if the OPML itself
        # has not changed, so the first fetch after startup reads it in full.
        conn.execute("DELETE FROM opml_cache")
        # Apply exclude right away, without waiting for the next OPML fetch
        # (apply_opml then leaves the excluded feeds out of what it fetched).
        for opml in config.dynamic_opml:
            excluded = opml.excluded_keys()
            if excluded:
                source = opml_source(opml.url)
                _drop_from_source(conn, source, _source_feeds(conn, source), excluded)
        conn.execute(
            "UPDATE feeds SET config_title = ? WHERE is_virtual = 1",
            (config.archive.feed_title,),
        )
        _cleanup(conn, config.archive.feed_title)


def apply_opml(
    conn: sqlite3.Connection,
    opml_url: str,
    priority: int,
    directory: str | None,
    feeds: list[SourceFeed],
    archive_feed_title: str,
    excluded: frozenset[str] = frozenset(),
) -> None:
    """Mirror one dynamic OPML: its source becomes exactly `feeds`, without those
    whose url_key is in `excluded` (the exclude of the OPML in the config).

    The caller must not pass an empty list for an OPML that came back empty (that
    is likely a broken response); an empty list here removes every feed of it.
    A list that exclude leaves empty is fine: all its feeds are unsubscribed.
    """
    with transaction(conn):
        _replace_source(
            conn,
            opml_source(opml_url),
            priority,
            [
                SourceFeed(f.url, f.title, directory)
                for f in feeds
                if url_key(f.url) not in excluded
            ],
        )
        _cleanup(conn, archive_feed_title)


def _rekey(conn: sqlite3.Connection) -> None:
    """Recompute the stored keys, for a database written before url_key changed.

    Without this, a feed whose key changed would be taken for a new feed, and
    its items fetched again. A feed whose new key is already taken is left as it
    is: it matches no source any more, and is deleted like any feed that is no
    longer subscribed.
    """
    rows = conn.execute(
        "SELECT id, url, url_key FROM feeds WHERE is_virtual = 0"
    ).fetchall()
    for row in rows:
        key = url_key(row["url"])
        if key == row["url_key"]:
            continue
        taken = conn.execute("SELECT 1 FROM feeds WHERE url_key = ?", (key,)).fetchone()
        if taken is None:
            conn.execute("UPDATE feeds SET url_key = ? WHERE id = ?", (key, row["id"]))


def _source_feeds(conn: sqlite3.Connection, source: str) -> dict[str, int]:
    """The feeds that `source` lists now: url_key -> feed id."""
    return {
        row["url_key"]: row["feed_id"]
        for row in conn.execute(
            "SELECT s.feed_id, f.url_key FROM feed_sources s JOIN feeds f ON f.id = s.feed_id WHERE s.source = ?",
            (source,),
        )
    }


def _drop_from_source(
    conn: sqlite3.Connection, source: str, feeds: dict[str, int], keys: Iterable[str]
) -> None:
    """Take the feeds with these keys out of `source`. _cleanup then deletes
    those that no source lists any more."""
    for key in feeds.keys() & set(keys):
        conn.execute(
            "DELETE FROM feed_sources WHERE feed_id = ? AND source = ?",
            (feeds[key], source),
        )


def _replace_source(
    conn: sqlite3.Connection, source: str, priority: int, feeds: Iterable[SourceFeed]
) -> None:
    wanted: dict[str, SourceFeed] = {}
    for feed in feeds:
        wanted.setdefault(url_key(feed.url), feed)

    current = _source_feeds(conn, source)
    _drop_from_source(conn, source, current, current.keys() - wanted.keys())

    for key, feed in wanted.items():
        row = conn.execute("SELECT id FROM feeds WHERE url_key = ?", (key,)).fetchone()
        if row is None:
            feed_id = conn.execute(
                "INSERT INTO feeds (url_key, url) VALUES (?, ?)", (key, feed.url)
            ).lastrowid
            log.info("feed added", extra=fields(url=feed.url))
        else:
            feed_id = row["id"]
        conn.execute(
            """
            INSERT INTO feed_sources (feed_id, source, priority, url, title, directory)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (feed_id, source) DO UPDATE SET
                priority = excluded.priority, url = excluded.url,
                title = excluded.title, directory = excluded.directory
            """,
            (feed_id, source, priority, feed.url, feed.title, feed.directory),
        )


def _archive_feed_id(conn: sqlite3.Connection, title: str) -> int:
    row = conn.execute("SELECT id FROM feeds WHERE is_virtual = 1").fetchone()
    if row is not None:
        return row["id"]
    return conn.execute(
        "INSERT INTO feeds (url_key, url, config_title, is_virtual) VALUES (?, '', ?, 1)",
        (ARCHIVE_FEED_KEY, title),
    ).lastrowid


def _cleanup(conn: sqlite3.Connection, archive_feed_title: str) -> None:
    """Bring the feeds and directories in line with the sources."""
    _delete_orphans(conn, archive_feed_title)
    _apply_winners(conn)
    _delete_empty_directories(conn)


def _delete_orphans(conn: sqlite3.Connection, archive_feed_title: str) -> None:
    """Delete the feeds no source lists, after moving their starred items to
    the archive feed."""
    orphans = conn.execute(
        "SELECT id, url FROM feeds WHERE is_virtual = 0 AND id NOT IN (SELECT feed_id FROM feed_sources)"
    ).fetchall()
    for row in orphans:
        saved = conn.execute(
            "SELECT COUNT(*) FROM items WHERE feed_id = ? AND is_saved = 1",
            (row["id"],),
        ).fetchone()[0]
        if saved:
            # Prefix the dedup key with the old feed id: two feeds may share the same key.
            conn.execute(
                """
                UPDATE items SET feed_id = ?, dedup_key = 'moved:' || feed_id || ':' || dedup_key
                WHERE feed_id = ? AND is_saved = 1
                """,
                (_archive_feed_id(conn, archive_feed_title), row["id"]),
            )
            log.info(
                "starred items moved to the archive feed",
                extra=fields(url=row["url"], items=saved),
            )
        log.info("feed deleted: no source left", extra=fields(url=row["url"]))
        conn.execute("DELETE FROM feeds WHERE id = ?", (row["id"],))


def _apply_winners(conn: sqlite3.Connection) -> None:
    """Give every feed the URL, title and directory of its source with the
    smallest priority, creating the directory if needed."""
    sources_by_feed: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT * FROM feed_sources ORDER BY feed_id, priority, source"
    ):
        sources_by_feed.setdefault(row["feed_id"], []).append(row)

    directory_ids = {
        row["name"]: row["id"]
        for row in conn.execute("SELECT id, name FROM directories")
    }
    feeds = {
        row["id"]: row
        for row in conn.execute("SELECT id, url, config_title, directory_id FROM feeds")
    }

    for feed_id, sources in sources_by_feed.items():
        winner = sources[0]
        directories = {s["directory"] for s in sources}
        if len(directories) > 1:
            log.warning(
                "feed is in several directories",
                extra=fields(
                    url=winner["url"],
                    directories=sorted(directories, key=lambda d: (d is None, d)),
                    using=winner["directory"],
                    using_source=winner["source"],
                ),
            )
        directory_id = None
        if winner["directory"] is not None:
            directory_id = directory_ids.get(winner["directory"])
            if directory_id is None:
                directory_id = conn.execute(
                    "INSERT INTO directories (name) VALUES (?)", (winner["directory"],)
                ).lastrowid
                directory_ids[winner["directory"]] = directory_id

        feed = feeds[feed_id]
        if feed["url"] != winner["url"]:
            # A different URL may answer differently, so forget the validators.
            conn.execute(
                "UPDATE feeds SET url = ?, etag = NULL, last_modified = NULL WHERE id = ?",
                (winner["url"], feed_id),
            )
        if (
            feed["config_title"] != winner["title"]
            or feed["directory_id"] != directory_id
        ):
            conn.execute(
                "UPDATE feeds SET config_title = ?, directory_id = ? WHERE id = ?",
                (winner["title"], directory_id, feed_id),
            )


def _delete_empty_directories(conn: sqlite3.Connection) -> None:
    conn.execute(
        "DELETE FROM directories WHERE id NOT IN (SELECT directory_id FROM feeds WHERE directory_id IS NOT NULL)"
    )
