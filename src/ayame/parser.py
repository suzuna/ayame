"""Feed parsing, dedup keys and item dates."""

import calendar
import hashlib
import io
import time
from dataclasses import dataclass

import feedparser

from ayame.urlkey import is_http_url


class FeedParseError(Exception):
    pass


@dataclass(frozen=True)
class ParsedEntry:
    dedup_key: str
    title: str
    author: str
    html: str
    url: str
    published: int | None


@dataclass(frozen=True)
class ParsedFeed:
    title: str | None
    site_url: str | None
    entries: list[ParsedEntry]


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def dedup_key(guid: str | None, link: str | None, title: str, html: str) -> str:
    if guid:
        return _hash("guid:" + guid)
    if link:
        return _hash("link:" + link)
    return _hash("hash:" + title + "\0" + html)


def _timestamp(parsed_time: time.struct_time | None) -> int | None:
    if not parsed_time:
        return None
    try:
        return calendar.timegm(parsed_time)
    except ValueError, OverflowError:
        # A date feedparser could read but that is no timestamp: the last day of
        # year 9999 west of UTC is in year 10000. As an entry without a date.
        return None


def parse_feed(
    data: bytes, base_url: str, sanitize: bool, content_type: str | None = None
) -> ParsedFeed:
    headers = {"content-location": base_url}
    if content_type:
        # Some feeds declare their encoding only in the HTTP header.
        headers["content-type"] = content_type
    # Always as a file object: feedparser fetches a str that is a URL, and opens
    # a str or bytes that is the path of a file (/dev/zero, a FIFO, a feed on
    # disk). The body is chosen by the server.
    try:
        d = feedparser.parse(
            io.BytesIO(data),
            response_headers=headers,
            sanitize_html=sanitize,
            resolve_relative_uris=True,
        )
    except ValueError as e:
        # feedparser forgives most broken feeds, but not a character reference
        # to a surrogate (&#xD800;, a UnicodeEncodeError) or to no character at
        # all (&#x110000;).
        raise FeedParseError(f"cannot be parsed: {type(e).__name__}: {e}") from e
    # Not a feed: nothing could be read from it, and it is broken or feedparser
    # found neither RSS nor Atom in it (it then names no version). The latter is
    # an empty body, or well-formed XML of another kind: an XHTML error page, an
    # OPML, a sitemap. Stored as a feed without entries, these would erase the
    # title and site URL of the feed.
    unknown = d.bozo or not d.get("version")
    if unknown and not d.entries and not d.feed.get("title"):
        reason = d.get("bozo_exception") or (
            "neither RSS nor Atom" if data.strip() else "empty response"
        )
        raise FeedParseError(f"not a feed: {reason}")

    entries = []
    for e in d.entries:
        title = e.get("title", "") or ""
        content = e.get("content")
        html = (
            (content[0].get("value") if content else None) or e.get("summary", "") or ""
        )
        link = e.get("link", "") or ""
        # An entry without a link gets its id as one from feedparser. An Atom id
        # is often not a URL that opens (urn:uuid:..., tag:...): clients would
        # offer it as the address of the article.
        if link == e.get("id") and not is_http_url(link):
            link = ""
        parsed_time = e.get("published_parsed") or e.get("updated_parsed")
        entries.append(
            ParsedEntry(
                dedup_key=dedup_key(e.get("id"), link, title, html),
                title=title,
                author=e.get("author", "") or "",
                html=html,
                url=link,
                published=_timestamp(parsed_time),
            )
        )
    return ParsedFeed(
        title=d.feed.get("title") or None,
        site_url=d.feed.get("link") or None,
        entries=entries,
    )


def decide_date(published: int | None, now: int, future_tolerance_hours: float) -> int:
    """The date given to clients. Missing dates and far future dates become the fetch time."""
    if published is None:
        return now
    if published > now + future_tolerance_hours * 3600:
        return now
    return published


def is_initially_read(
    published_at: int, now: int, initial_unread_days: int | None
) -> bool:
    """On the first fetch of a feed, only recent items stay unread.

    Older items are stored as read rather than dropped: a dropped item would be
    stored as a new unread item on the next fetch.
    """
    if initial_unread_days is None:
        return False
    if initial_unread_days == 0:
        return True
    return published_at < now - initial_unread_days * 86400
