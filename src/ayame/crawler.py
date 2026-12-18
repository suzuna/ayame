"""One crawl run: dynamic OPML, feeds, retention, favicons."""

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from ayame.config import Config, DynamicOpml
from ayame.db import LAST_REFRESHED_KEY, set_meta, transaction
from ayame.favicon import fetch_favicon
from ayame.fetcher import Fetcher, FetchError, FetchResult
from ayame.limits import TooSlow, parse_in_thread
from ayame.logutil import fields
from ayame.opml import OpmlError, dedupe, parse_opml
from ayame.parser import (
    FeedParseError,
    ParsedFeed,
    decide_date,
    is_initially_read,
    parse_feed,
)
from ayame.rules import Matcher, RuleSet, recompute_hidden, unmatched_scopes
from ayame.sync import SourceFeed, apply_opml
from ayame.urlkey import is_http_url

log = logging.getLogger(__name__)

# Feeds parsed at a time. feedparser needs several times the size of a feed, and
# it is pure Python: under the GIL, more threads would only use more memory.
PARSE_CONCURRENCY = 2

FETCHED = "fetched"
NOT_MODIFIED = "not_modified"
FAILED = "failed"


# A stored item takes only what the feed can change. Its date and read state are
# kept (read rules apply only when an item arrives), and it is written only if
# something changed: most fetches bring the same items. The title or URL may
# have changed, so hiding is decided again.
_UPSERT_ITEM = """
    INSERT INTO items (feed_id, dedup_key, title, author, html, url,
                       published_at, fetched_at, is_read, read_at,
                       is_hidden, last_seen_seq)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
    ON CONFLICT (feed_id, dedup_key) DO UPDATE SET
        title = excluded.title, author = excluded.author,
        html = excluded.html, url = excluded.url,
        is_hidden = excluded.is_hidden AND NOT items.is_saved
    WHERE items.title IS NOT excluded.title
       OR items.author IS NOT excluded.author
       OR items.html IS NOT excluded.html
       OR items.url IS NOT excluded.url
       OR items.is_hidden IS NOT (excluded.is_hidden AND NOT items.is_saved)
"""

_UPDATE_FETCHED_FEED = """
    UPDATE feeds SET fetch_seq = ?, etag = ?, last_modified = ?, feed_title = ?, site_url = ?,
        first_fetched_at = COALESCE(first_fetched_at, ?), last_success_at = ?,
        last_updated_at = CASE WHEN ? > 0 THEN ? ELSE last_updated_at END,
        last_error = NULL, consecutive_failures = 0
    WHERE id = ?
"""


@dataclass(frozen=True)
class FeedResult:
    status: str  # FETCHED, NOT_MODIFIED or FAILED
    new_items: int = 0


class Crawler:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config: Config,
        fetcher: Fetcher,
        clock: Callable[[], float] = time.time,
    ):
        self.conn = conn
        self.config = config
        self.fetcher = fetcher
        self.clock = clock
        self.rules = RuleSet(config.rules)
        self._lock = asyncio.Lock()
        self._parsing = asyncio.Semaphore(PARSE_CONCURRENCY)
        self._scopes_checked = False

    def now(self) -> int:
        return int(self.clock())

    async def run(self) -> bool:
        """Run once. Returns False when the previous run is still going."""
        if self._lock.locked():
            log.warning("crawl skipped: previous crawl is still running")
            return False
        async with self._lock:
            started = time.monotonic()
            directories = self._directories()
            await self.refresh_dynamic_opml()
            # Dynamic OPML may have moved feeds between directories, and rule
            # scopes may name directories. Items are hidden when stored, and
            # starring is handled by the Fever API, so only these feeds are left.
            moved = {
                feed_id
                for feed_id, directory in self._directories().items()
                if feed_id in directories and directories[feed_id] != directory
            }
            feeds = self.conn.execute(
                "SELECT id, url, etag, last_modified FROM feeds WHERE is_virtual = 0"
            ).fetchall()
            log.info("crawl started", extra=fields(feeds=len(feeds)))
            results = await asyncio.gather(*(self.crawl_feed(f) for f in feeds))
            deleted = self.apply_retention()
            if moved:
                recompute_hidden(self.conn, self.rules, moved)
            self._check_scopes()
            if self.config.favicon.enabled:
                await self.refresh_favicons()
            set_meta(self.conn, LAST_REFRESHED_KEY, str(self.now()))
            statuses = [r.status for r in results]
            log.info(
                "crawl finished",
                extra=fields(
                    duration_seconds=round(time.monotonic() - started, 1),
                    feeds=len(results),
                    fetched=statuses.count(FETCHED),
                    not_modified=statuses.count(NOT_MODIFIED),
                    failed=statuses.count(FAILED),
                    new_items=sum(r.new_items for r in results),
                    deleted_items=deleted,
                ),
            )
            return True

    def _directories(self) -> dict[int, str | None]:
        """The directory name of every feed."""
        return {
            row["id"]: row["name"]
            for row in self.conn.execute(
                "SELECT f.id, d.name FROM feeds f"
                " LEFT JOIN directories d ON d.id = f.directory_id"
            )
        }

    def _check_scopes(self) -> None:
        """Warn once, after the first crawl has loaded the dynamic OPML feeds."""
        if self._scopes_checked:
            return
        self._scopes_checked = True
        for scope in unmatched_scopes(self.conn, self.rules):
            for directory in scope.directories or (None,):
                log.warning(
                    "rule scope matches no feed",
                    extra=fields(directory=directory, feed=scope.feed),
                )

    async def refresh_dynamic_opml(self) -> None:
        for index, opml in enumerate(self.config.dynamic_opml):
            try:
                await self._refresh_opml(index, opml)
            except Exception:  # one broken OPML must not stop the whole crawl
                log.exception(
                    "unexpected error in dynamic OPML", extra=fields(opml=opml.url)
                )

    async def _refresh_opml(self, index: int, opml: DynamicOpml) -> None:
        cached = self.conn.execute(
            "SELECT etag, last_modified FROM opml_cache WHERE url = ?", (opml.url,)
        ).fetchone()
        try:
            result = await self.fetcher.fetch(
                opml.url,
                cached["etag"] if cached else None,
                cached["last_modified"] if cached else None,
            )
            if result.not_modified:
                log.debug("dynamic OPML not modified", extra=fields(opml=opml.url))
                return
            # In a thread, as feeds are parsed: an OPML may be as large as a feed.
            feeds = await parse_in_thread(parse_opml, result.content)
        except (FetchError, OpmlError, TooSlow) as e:
            log.warning(
                "dynamic OPML unreadable, nothing changed",
                extra=fields(opml=opml.url, error=str(e)),
            )
            return
        # Checked before exclude: an OPML that lists nothing is probably broken,
        # but one whose feeds are all excluded is a valid, empty subscription.
        if not feeds:
            log.warning(
                "dynamic OPML has no feeds, nothing changed",
                extra=fields(opml=opml.url),
            )
            return
        kept, dropped = dedupe(feeds)
        for feed in dropped:
            log.debug(
                "duplicate feed in dynamic OPML",
                extra=fields(opml=opml.url, url=feed.url),
            )
        apply_opml(
            self.conn,
            opml.url,
            index + 1,
            opml.directory,
            [SourceFeed(f.url, f.title, opml.directory) for f in kept],
            self.config.archive.feed_title,
            excluded=opml.excluded_keys(),
        )
        # Remember the validators only once the OPML has been applied, so a
        # broken or empty response is fetched in full again next time.
        self.conn.execute(
            "INSERT INTO opml_cache (url, etag, last_modified) VALUES (?, ?, ?) "
            "ON CONFLICT (url) DO UPDATE SET "
            "etag = excluded.etag, last_modified = excluded.last_modified",
            (opml.url, result.etag, result.last_modified),
        )

    async def crawl_feed(self, feed: sqlite3.Row) -> FeedResult:
        """Never raises: a feed that cannot be fetched, parsed or stored is FAILED."""
        started = time.monotonic()
        outcome, result = await self._crawl_feed(feed)
        if log.isEnabledFor(logging.DEBUG):
            _log_feed(feed, outcome, result, time.monotonic() - started)
        return outcome

    async def _crawl_feed(
        self, feed: sqlite3.Row
    ) -> tuple[FeedResult, FetchResult | None]:
        """Also returns the fetch result, if the fetch succeeded, for the debug log."""
        result = None
        try:
            # The connection slot is kept until the feed is parsed. Fetching is
            # faster than parsing: otherwise fetched feeds would pile up in
            # memory, each up to max_response_bytes, while they wait for a parser.
            async with self.fetcher.fetching(
                feed["url"], feed["etag"], feed["last_modified"]
            ) as result:
                if result.not_modified:
                    self._record_not_modified(feed["id"])
                    return FeedResult(NOT_MODIFIED), result
                async with self._parsing:
                    parsed = await parse_in_thread(
                        parse_feed,
                        result.content,
                        result.url,
                        self.config.items.sanitize,
                        result.content_type,
                    )
            if parsed.entries_not_read or parsed.entries_cut:
                # At every crawl, for as long as the feed is like this.
                log.warning(
                    "feed is over the limits: not all of it is stored",
                    extra=fields(
                        url=feed["url"],
                        entries_not_read=parsed.entries_not_read,
                        entries_cut=parsed.entries_cut,
                    ),
                )
            added = self.store(feed["id"], parsed, result.etag, result.last_modified)
            return FeedResult(FETCHED, added), result
        except (FetchError, FeedParseError, TooSlow) as e:
            error = str(e)
        except Exception as e:  # one broken feed must not stop the whole crawl
            log.exception("unexpected error in feed", extra=fields(url=feed["url"]))
            error = f"{type(e).__name__}: {e}"
        try:
            self._record_failure(feed["id"], feed["url"], error)
        except Exception:  # the database itself may be what failed
            log.exception("failure not recorded", extra=fields(url=feed["url"]))
        return FeedResult(FAILED), result

    def _record_not_modified(self, feed_id: int) -> None:
        self.conn.execute(
            "UPDATE feeds SET last_success_at = ?, last_error = NULL, consecutive_failures = 0 WHERE id = ?",
            (self.now(), feed_id),
        )

    def _record_failure(self, feed_id: int, url: str, error: str) -> None:
        self.conn.execute(
            "UPDATE feeds SET last_error = ?, consecutive_failures = consecutive_failures + 1 WHERE id = ?",
            (error, feed_id),
        )
        row = self.conn.execute(
            "SELECT consecutive_failures FROM feeds WHERE id = ?", (feed_id,)
        ).fetchone()
        failures = row["consecutive_failures"] if row else 0
        log.warning(
            "feed failed",
            extra=fields(url=url, error=error, consecutive_failures=failures),
        )

    def store(
        self,
        feed_id: int,
        parsed: ParsedFeed,
        etag: str | None,
        last_modified: str | None,
    ) -> int:
        """Store the fetched items and return how many were new."""
        now = self.now()
        with transaction(self.conn) as conn:
            feed = conn.execute(
                "SELECT fetch_seq, first_fetched_at FROM feeds WHERE id = ?", (feed_id,)
            ).fetchone()
            if feed is None:  # removed while we were fetching
                return 0
            seq = feed["fetch_seq"] + 1
            rows = self._item_rows(
                self.rules.for_feed_id(conn, feed_id),
                feed_id,
                parsed,
                seq,
                first=feed["first_fetched_at"] is None,
                now=now,
            )
            count = "SELECT COUNT(*) FROM items WHERE feed_id = ?"
            before = conn.execute(count, (feed_id,)).fetchone()[0]
            conn.executemany(_UPSERT_ITEM, rows)
            added = conn.execute(count, (feed_id,)).fetchone()[0] - before
            conn.executemany(
                "UPDATE items SET last_seen_seq = ? WHERE feed_id = ? AND dedup_key = ?",
                [(seq, feed_id, entry.dedup_key) for entry in parsed.entries],
            )
            conn.execute(
                _UPDATE_FETCHED_FEED,
                (
                    seq,
                    etag,
                    last_modified,
                    parsed.title,
                    parsed.site_url,
                    now,
                    now,
                    added,
                    now,
                    feed_id,
                ),
            )
        return added

    def _item_rows(
        self,
        matcher: Matcher,
        feed_id: int,
        parsed: ParsedFeed,
        seq: int,
        first: bool,
        now: int,
    ) -> list[tuple]:
        """The entries as rows for _UPSERT_ITEM. `first`: the feed's first fetch."""
        items_config = self.config.items
        rows = []
        for entry in parsed.entries:
            published_at = decide_date(
                entry.published, now, items_config.future_tolerance_hours
            )
            # read_at stays NULL as for initially read items: otherwise the
            # client's unread_recently_read would bring the item back as unread.
            is_read = (
                first
                and is_initially_read(
                    published_at, now, items_config.initial_unread_days
                )
            ) or matcher.should_read(entry.title, entry.url)
            rows.append(
                (
                    feed_id,
                    entry.dedup_key,
                    entry.title,
                    entry.author,
                    entry.html,
                    entry.url,
                    published_at,
                    now,
                    int(is_read),
                    int(matcher.should_hide(entry.title, entry.url)),
                    seq,
                )
            )
        return rows

    def apply_retention(self) -> int:
        days = self.config.retention.days
        if days <= 0:
            return 0
        cutoff = self.now() - days * 86400
        # Items still in the latest fetch are kept, or they would come back as unread.
        # The virtual archive feed is never fetched, so that rule does not apply to it.
        sql = """
            DELETE FROM items
            WHERE fetched_at < ?
              AND (
                last_seen_seq < (SELECT fetch_seq FROM feeds WHERE feeds.id = items.feed_id)
                OR feed_id IN (SELECT id FROM feeds WHERE is_virtual = 1)
              )
        """
        if self.config.retention.keep_saved:
            sql += " AND is_saved = 0"
        # Reported as deleted_items in the "crawl finished" log.
        return self.conn.execute(sql, (cutoff,)).rowcount

    async def refresh_favicons(self) -> None:
        retry_before = self.now() - int(self.config.favicon.retry_days * 86400)
        # Every feed has just been crawled, so consecutive_failures = 0 means it
        # was fetched in this run. A feed that failed, for whatever reason, has
        # nothing to read, and its server may be down: looking for its icon
        # would only wait on timeouts and retries while the crawl holds the lock.
        # favicon_checked_at is left as it is, so the icon is looked for in the
        # first run where the feed is fetched again.
        feeds = self.conn.execute(
            """
            SELECT id, url, site_url FROM feeds
            WHERE is_virtual = 0
              AND consecutive_failures = 0
              AND id NOT IN (SELECT feed_id FROM favicons)
              AND (favicon_checked_at IS NULL OR favicon_checked_at < ?)
            """,
            (retry_before,),
        ).fetchall()
        await asyncio.gather(*(self._refresh_favicon(feed) for feed in feeds))

    async def _refresh_favicon(self, feed: sqlite3.Row) -> None:
        """Never raises: one feed must not stop the others, nor the crawl."""
        try:
            icon = await self._find_favicon(feed)
        except Exception:
            log.exception("unexpected error in favicon", extra=fields(url=feed["url"]))
            icon = None
        try:
            # Without an icon too: the feed is then left alone for retry_days.
            self._store_favicon(feed["id"], icon)
        except Exception:
            log.exception("favicon not stored", extra=fields(url=feed["url"]))

    async def _find_favicon(self, feed: sqlite3.Row) -> tuple[str, bytes] | None:
        site_url = feed["site_url"]
        if not site_url or not is_http_url(site_url):
            parts = urlsplit(feed["url"])
            site_url = f"{parts.scheme}://{parts.netloc}/"
        return await fetch_favicon(
            self.fetcher, site_url, self.config.favicon.max_bytes
        )

    def _store_favicon(self, feed_id: int, icon: tuple[str, bytes] | None) -> None:
        now = self.now()
        with transaction(self.conn) as conn:
            feed = conn.execute("SELECT 1 FROM feeds WHERE id = ?", (feed_id,))
            if feed.fetchone() is None:  # removed while we were fetching
                return
            conn.execute(
                "UPDATE feeds SET favicon_checked_at = ? WHERE id = ?", (now, feed_id)
            )
            if icon is not None:
                mime, data = icon
                conn.execute(
                    "INSERT OR REPLACE INTO favicons (feed_id, mime, data, fetched_at) VALUES (?, ?, ?, ?)",
                    (feed_id, mime, data, now),
                )


def _log_feed(
    feed: sqlite3.Row,
    outcome: FeedResult,
    result: FetchResult | None,
    seconds: float,
) -> None:
    """One debug line per feed, to check conditional GET, redirects and timing.

    sent_*: the request carried If-None-Match / If-Modified-Since.
    got_*: a fetched (200) response carried ETag / Last-Modified.
    seconds: includes waiting for a connection slot and retries.
    """
    values: dict = {
        "url": feed["url"],
        "status": outcome.status,
        "sent_etag": bool(feed["etag"]),
        "sent_last_modified": bool(feed["last_modified"]),
        "seconds": round(seconds, 3),
    }
    if outcome.status == FETCHED and result is not None:
        values["got_etag"] = bool(result.etag)
        values["got_last_modified"] = bool(result.last_modified)
        values["new_items"] = outcome.new_items
    if result is not None and result.url != feed["url"]:
        values["final_url"] = result.url
    log.debug("feed crawled", extra=fields(**values))
