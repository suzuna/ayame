"""Feed parsing, dedup keys and item dates."""

import calendar
import hashlib
import io
import time
from dataclasses import dataclass

import feedparser

from ayame.urlkey import is_http_url

# The feed decides how much it holds, up to crawl.max_response_bytes at every
# fetch. Only its first entries are read (the newest, in most feeds), so that a
# feed of tiny entries cannot add tens of thousands of rows at a time.
MAX_ENTRIES = 1000
# The HTML of an entry is cut here, in characters. Clients are given 50 items in
# one response, each copied a few times on the way.
MAX_HTML_CHARS = 1024 * 1024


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
    # What the limits left out: entries after the first MAX_ENTRIES, and entries
    # whose HTML was cut at MAX_HTML_CHARS.
    entries_not_read: int = 0
    entries_cut: int = 0


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def dedup_key(guid: str | None, link: str | None, title: str, html: str) -> str:
    if guid:
        return _hash("guid:" + guid)
    if link:
        return _hash("link:" + link)
    return _hash("hash:" + title + "\0" + html)


def _cut_html(html: str) -> str:
    if len(html) <= MAX_HTML_CHARS:
        return html
    cut = html[:MAX_HTML_CHARS]
    # Not in the middle of a tag, which would be shown as text.
    tag = cut.rfind("<")
    return cut[:tag] if tag > cut.rfind(">") else cut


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
    cut = 0
    for e in d.entries[:MAX_ENTRIES]:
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
        kept_html = _cut_html(html)
        cut += len(kept_html) < len(html)
        entries.append(
            ParsedEntry(
                # From the whole HTML: the key must not change with the limit.
                dedup_key=dedup_key(e.get("id"), link, title, html),
                title=title,
                author=e.get("author", "") or "",
                html=kept_html,
                url=link,
                published=_timestamp(parsed_time),
            )
        )
    return ParsedFeed(
        title=d.feed.get("title") or None,
        site_url=d.feed.get("link") or None,
        entries=entries,
        entries_not_read=max(len(d.entries) - MAX_ENTRIES, 0),
        entries_cut=cut,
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
