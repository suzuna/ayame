import asyncio
import gzip
import logging
import socket
import sqlite3
import threading
import xml.etree.ElementTree as ET
import zlib
from datetime import UTC, datetime

import httpx
import pytest

import ayame.crawler
import ayame.favicon
import ayame.fetcher
from ayame.crawler import PARSE_CONCURRENCY, Crawler
from ayame.db import get_meta
from ayame.favicon import MAX_ICON_LINKS, SITE_PAGE_BYTES, find_icon_links
from ayame.fetcher import (
    INFLATE_STEP,
    MAX_REDIRECTS,
    BlockedAddressError,
    Fetcher,
    FetchError,
    is_public_address,
    parse_retry_after,
)
from ayame.limits import read_limited
from ayame.opml import parse_opml
from ayame.parser import (
    FeedParseError,
    decide_date,
    dedup_key,
    is_initially_read,
    parse_feed,
)
from ayame.sync import sync_config
from tests.conftest import Clock, make_config, opml, rss

NOW = 1_800_000_000
DAY = 86400
PUBLIC_IP = "93.184.216.34"


def http_date(ts: int) -> str:
    from email.utils import formatdate

    return formatdate(ts, usegmt=True)


class Body(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data


def unread(response: httpx.Response) -> httpx.Response:
    """The response as a real connection gives it: not read yet.

    httpx reads a response made from bytes at once, and decompresses it. The
    fetcher reads the body as it was sent, so it gets that back.
    """
    if not isinstance(response.stream, httpx.ByteStream):
        return response
    sent = b"".join(response.stream)
    return httpx.Response(
        response.status_code, headers=response.headers, stream=Body(sent)
    )


class Server:
    """A fake web server for httpx.MockTransport."""

    def __init__(self):
        self.routes: dict[str, object] = {}
        self.requests: list[httpx.Request] = []
        # Host name -> addresses. Unlisted names resolve to PUBLIC_IP.
        self.dns: dict[str, list[str]] = {}
        # The address each request was sent to, and the name asked for in TLS.
        self.connected: list[str] = []
        self.sni: list[str | None] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        # The fetcher connects to an address it has checked: the URL names that
        # address, and the Host header names the site.
        self.connected.append(request.url.host)
        self.sni.append(request.extensions.get("sni_hostname"))
        url = f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}"
        request = httpx.Request(request.method, url, headers=request.headers)
        self.requests.append(request)
        handler = self.routes.get(url)
        if handler is None:
            return httpx.Response(404)
        if not callable(handler):
            return unread(httpx.Response(200, content=handler))
        response = handler(request)
        if isinstance(response, httpx.Response):
            return unread(response)

        async def later():  # the handler is an async function
            return unread(await response)

        return later()

    async def resolve(self, host: str, port: int) -> list[str]:
        if host not in self.dns:
            return [PUBLIC_IP]
        if not self.dns[host]:
            raise socket.gaierror(f"no such host: {host}")
        return self.dns[host]


def make_crawler(conn, server, clock=None, **raw):
    config = make_config(**raw)
    sync_config(conn, config)
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    fetcher = Fetcher(
        config.crawl,
        transport=httpx.MockTransport(server),
        sleep=fake_sleep,
        resolve=server.resolve,
    )
    crawler = Crawler(conn, config, fetcher, clock=clock or Clock(NOW))
    crawler.sleeps = sleeps
    return crawler


def items(conn):
    return conn.execute("SELECT * FROM items ORDER BY id").fetchall()


# --- parser -----------------------------------------------------------------


def test_decide_date():
    assert decide_date(None, NOW, 24) == NOW
    assert decide_date(NOW - 100, NOW, 24) == NOW - 100
    assert decide_date(NOW + 9 * 3600, NOW, 24) == NOW + 9 * 3600
    assert decide_date(NOW + 25 * 3600, NOW, 24) == NOW
    assert decide_date(NOW + 1, NOW, 0) == NOW


def test_is_initially_read():
    assert not is_initially_read(NOW - 30 * DAY, NOW, None)
    assert is_initially_read(NOW, NOW, 0)
    assert is_initially_read(NOW - 8 * DAY, NOW, 7)
    assert not is_initially_read(NOW - 6 * DAY, NOW, 7)


def test_dedup_key_fallbacks():
    data = rss(
        [
            {"title": "a", "guid": "g1", "link": "https://s.example/1"},
            {"title": "b", "link": "https://s.example/2"},
            {"title": "c", "body": "x"},
        ]
    )
    keys = [
        e.dedup_key for e in parse_feed(data, "https://s.example/feed", True).entries
    ]
    assert len(set(keys)) == 3
    again = rss([{"title": "a2", "guid": "g1", "link": "https://s.example/changed"}])
    assert (
        parse_feed(again, "https://s.example/feed", True).entries[0].dedup_key
        == keys[0]
    )


def test_sanitize_and_absolute_urls():
    data = rss(
        [{"title": "a", "guid": "g", "body": '<img src="/i.png"><script>x()</script>'}]
    )
    html = parse_feed(data, "https://s.example/feed", True).entries[0].html
    assert "<script" not in html
    assert 'src="https://s.example/i.png"' in html
    raw = parse_feed(data, "https://s.example/feed", False).entries[0].html
    assert "<script" in raw


ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Feed</title>
  <link rel="self" href="https://s.example/atom.xml"/>
  <link rel="alternate" href="https://s.example/"/>
  <entry>
    <id>urn:uuid:1</id>
    <title>First</title>
    <link rel="alternate" href="/posts/1"/>
    <author><name>Alice</name></author>
    <published>2026-12-01T00:00:00Z</published>
    <updated>2026-12-02T00:00:00Z</updated>
    <content type="html">&lt;p&gt;Hello &lt;a href="/x"&gt;x&lt;/a&gt;&lt;/p&gt;</content>
  </entry>
  <entry>
    <id>urn:uuid:2</id>
    <title>Second</title>
    <updated>2026-12-03T12:00:00+09:00</updated>
    <summary>Only a summary</summary>
  </entry>
</feed>"""


def utc(*date) -> int:
    return int(datetime(*date, tzinfo=UTC).timestamp())


def test_atom():
    feed = parse_feed(ATOM, "https://s.example/atom.xml", True)
    assert (feed.title, feed.site_url) == ("Atom Feed", "https://s.example/")
    first, second = feed.entries
    assert (first.title, first.author) == ("First", "Alice")
    assert first.url == "https://s.example/posts/1"
    assert first.html == '<p>Hello <a href="https://s.example/x">x</a></p>'
    # The date it was published, not the one it was last updated.
    assert first.published == utc(2026, 12, 1)
    # It has no link, and its id is not a URL that opens.
    assert (second.url, second.author, second.html) == ("", "", "Only a summary")
    assert second.published == utc(2026, 12, 3, 3)
    assert first.dedup_key != second.dedup_key


def atom(entry: str) -> bytes:
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom"><title>T</title>'
        f"<entry><title>a</title>{entry}</entry></feed>"
    ).encode()


def rss_item(item: str) -> bytes:
    return (
        '<rss version="2.0"><channel><title>T</title>'
        f"<item><title>a</title>{item}</item></channel></rss>"
    ).encode()


URN = "<id>urn:uuid:2</id>"


@pytest.mark.parametrize(
    "data, url",
    [
        # feedparser gives an entry without a link its id as link.
        (atom(URN), ""),
        (atom("<id>tag:s.example,2026:2</id>"), ""),
        (atom(URN + '<link rel="self" href="https://s.example/e.xml"/>'), ""),
        (rss_item("<guid>urn:uuid:2</guid>"), ""),
        # An id that is a URL may well be the address of the entry.
        (atom("<id>https://s.example/posts/2</id>"), "https://s.example/posts/2"),
        (rss_item("<guid>https://s.example/p</guid>"), "https://s.example/p"),
        # A link of its own is kept, wherever it stands and whatever it is.
        (atom(URN + '<link href="https://s.example/p"/>'), "https://s.example/p"),
        (atom('<link href="https://s.example/p"/>' + URN), "https://s.example/p"),
        (atom(URN + '<link href="/p"/>'), "https://s.example/p"),
        (
            rss_item("<guid>urn:uuid:2</guid><link>magnet:?xt=urn:btih:abc</link>"),
            "magnet:?xt=urn:btih:abc",
        ),
        (atom(""), ""),
        (rss_item('<guid isPermaLink="false">12345</guid>'), ""),
    ],
)
def test_id_that_does_not_open_is_not_given_as_the_url(data, url):
    [entry] = parse_feed(data, "https://s.example/feed", True).entries
    assert entry.url == url


def test_dedup_key_does_not_depend_on_the_url_taken_from_the_id():
    # Or every such item would be stored again as a new one.
    keys = {
        parse_feed(data, "https://s.example/feed", True).entries[0].dedup_key
        for data in (atom(URN), atom(URN + '<link href="https://s.example/p"/>'))
    }
    assert keys == {dedup_key("urn:uuid:2", "", "a", "")}


def test_url_taken_from_the_id_is_removed_from_a_stored_item(conn):
    server = Server()
    server.routes[FEED] = atom(URN)
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    run(crawler.run())
    # As a version that kept the id as URL stored it.
    conn.execute("UPDATE items SET url = 'urn:uuid:2', is_read = 1")
    run(crawler.run())
    [item] = items(conn)
    assert (item["url"], item["is_read"]) == ("", 1)


# feedparser warns that it will stop reading `updated` as `published`. parse_feed
# asks for both, so it does not depend on that.
@pytest.mark.filterwarnings("ignore:To avoid breaking existing software")
def test_entry_without_a_date():
    data = rss(
        [
            {"title": "none", "guid": "1"},
            {"title": "unreadable", "guid": "2", "date": "the day before yesterday"},
        ]
    )
    feed = parse_feed(data, "https://s.example/feed", True)
    assert [e.published for e in feed.entries] == [None, None]


@pytest.mark.parametrize(
    "data, title",
    [
        # Cut off in the middle of the second item.
        (rss([{"title": "a", "guid": "1"}, {"title": "b", "guid": "2"}])[:-60], "a"),
        # An entity of HTML, which XML does not know.
        (rss([{"title": "a&nbsp;b", "guid": "1"}]), "a\xa0b"),
        # An element that is never closed.
        (rss([{"title": "a", "guid": "1"}]).replace(b"</channel>", b"<oops>"), "a"),
    ],
)
def test_broken_feed_whose_entries_can_be_read(data, title):
    with pytest.raises(ET.ParseError):
        ET.fromstring(data)  # not well-formed XML
    feed = parse_feed(data, "https://s.example/feed", True)
    assert feed.title == "Feed"
    assert feed.entries[0].title == title


@pytest.mark.parametrize(
    "data",
    [
        b"this is not a feed",
        b"<html><head></head><body><p>Not found</p></body></html>",
        b'{"version": "https://jsonfeed.org/version/1.1", "items": []}',
    ],
)
def test_not_a_feed(data):
    with pytest.raises(FeedParseError, match="not a feed"):
        parse_feed(data, "https://s.example/feed", True)


XHTML = (
    b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
    b"<head><title>Not Found</title></head><body><p>x</p></body></html>"
)
SITEMAP = (
    b'<?xml version="1.0"?>'
    b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    b"<url><loc>https://s.example/</loc></url></urlset>"
)


@pytest.mark.parametrize(
    "data, reason",
    [
        (b"", "empty response"),
        (XHTML, "neither RSS nor Atom"),
        (SITEMAP, "neither RSS nor Atom"),
        (opml('<outline text="X" xmlUrl="https://x.example/feed"/>'), "neither"),
    ],
)
@pytest.mark.parametrize("content_type", ["application/xml", "text/xml", None])
def test_nothing_wrong_with_it_but_not_a_feed(data, reason, content_type):
    # feedparser reports no error for these: an empty body, and well-formed XML
    # of another kind that is sent as XML.
    if content_type is None and data:
        reason = "no Content-type specified"  # which is an error for feedparser
    with pytest.raises(FeedParseError, match=f"not a feed: {reason}"):
        parse_feed(data, "https://s.example/feed", True, content_type)


@pytest.mark.parametrize(
    "data",
    [
        b'<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>',
        b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>',
        b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"'
        b' xmlns="http://purl.org/rss/1.0/"><channel></channel></rdf:RDF>',
    ],
)
def test_feed_with_nothing_in_it_is_a_feed(data):
    feed = parse_feed(data, "https://s.example/feed", True, "application/xml")
    assert (feed.title, feed.site_url, feed.entries) == (None, None, [])


def test_entries_without_a_known_root_are_still_read():
    data = b"<channel><title>T</title><item><title>a</title></item></channel>"
    feed = parse_feed(data, "https://s.example/feed", True)
    assert (feed.title, [e.title for e in feed.entries]) == ("T", ["a"])


@pytest.mark.parametrize(
    "body, content_type",
    [
        (b"", None),
        (b"", "application/rss+xml"),
        (XHTML, "application/xhtml+xml"),
        (SITEMAP, "application/xml"),
    ],
)
def test_response_that_is_not_a_feed_does_not_erase_the_feed(conn, body, content_type):
    # A server in trouble may answer 200 with nothing, or with an error page.
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}], title="Mine")
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    run(crawler.run())
    headers = {"ETag": '"error page"'}
    if content_type:
        headers["Content-Type"] = content_type
    server.routes[FEED] = lambda r: httpx.Response(200, content=body, headers=headers)
    run(crawler.run())
    row = conn.execute(
        "SELECT feed_title, site_url, etag, last_error, consecutive_failures, fetch_seq"
        " FROM feeds"
    ).fetchone()
    assert (row["feed_title"], row["site_url"]) == ("Mine", "https://site.example/")
    assert row["last_error"].startswith("not a feed")
    assert (row["etag"], row["consecutive_failures"], row["fetch_seq"]) == (None, 1, 1)
    assert [r["title"] for r in items(conn)] == ["a"]


BAD_REFERENCES = ["&#xD800;", "&#55296;", "&#xD83D;&#xDE00;", "&#x110000;"]


@pytest.mark.parametrize("sanitize", [True, False])
@pytest.mark.parametrize("field", ["title", "guid", "body"])
@pytest.mark.parametrize("reference", BAD_REFERENCES)
def test_character_reference_to_no_character(reference, field, sanitize):
    # feedparser raises on these: a UnicodeEncodeError for a surrogate, a
    # ValueError beyond U+10FFFF.
    item = {"title": "a", "guid": "1", field: f"x{reference}y"}
    data = rss([item]).replace(b"<![CDATA[", b"").replace(b"]]>", b"")
    with pytest.raises(FeedParseError, match="cannot be parsed"):
        parse_feed(data, "https://s.example/feed", sanitize)


def test_feed_with_a_bad_character_reference_fails_without_a_traceback(conn, caplog):
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = rss([{"title": "x&#xD800;y", "guid": "1"}])
    server.routes[other] = rss([{"title": "b", "guid": "1"}])
    crawler = make_crawler(
        conn, server, feeds=[FEED, other], favicon={"enabled": False}
    )
    assert run(crawler.run())
    errors = dict(conn.execute("SELECT url, last_error FROM feeds"))
    assert errors[FEED].startswith("cannot be parsed: UnicodeEncodeError")
    assert errors[other] is None
    assert "unexpected error" not in caplog.text
    assert [r["title"] for r in items(conn)] == ["b"]


# --- fetcher ----------------------------------------------------------------


def test_parse_retry_after():
    assert parse_retry_after("120", NOW) == 120
    assert parse_retry_after(http_date(NOW + 60), NOW) == pytest.approx(60, abs=1)
    assert parse_retry_after("garbage", NOW) is None
    # str.isdigit() accepts these, float() refuses the first.
    assert parse_retry_after("²", NOW) is None
    assert parse_retry_after("１２", NOW) is None


def run(coro):
    return asyncio.run(coro)


def test_retry_on_5xx_then_success(conn):
    server = Server()
    calls = iter([503, 502, 200])
    server.routes["https://s.example/feed"] = lambda r: httpx.Response(
        next(calls), content=rss([])
    )
    crawler = make_crawler(conn, server)
    result = run(crawler.fetcher.fetch("https://s.example/feed"))
    assert not result.not_modified
    assert crawler.sleeps == [1, 2]


def test_gives_up_after_max_retries(conn):
    server = Server()
    server.routes["https://s.example/feed"] = lambda r: httpx.Response(500)
    crawler = make_crawler(conn, server)
    with pytest.raises(FetchError, match="gave up"):
        run(crawler.fetcher.fetch("https://s.example/feed"))
    assert crawler.sleeps == [1, 2, 4]
    assert len(server.requests) == 4


def test_no_retry_on_404(conn):
    server = Server()
    crawler = make_crawler(conn, server)
    with pytest.raises(FetchError, match="404"):
        run(crawler.fetcher.fetch("https://s.example/missing"))
    assert crawler.sleeps == []


def test_retry_on_timeout(conn):
    server = Server()
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        if state["n"] == 1:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, content=b"ok")

    server.routes["https://s.example/feed"] = handler
    crawler = make_crawler(conn, server)
    assert run(crawler.fetcher.fetch("https://s.example/feed")).content == b"ok"
    assert crawler.sleeps == [1]


def test_429_retry_after(conn):
    server = Server()
    calls = iter(
        [
            httpx.Response(429, headers={"Retry-After": "30"}),
            httpx.Response(200, content=b"ok"),
        ]
    )
    server.routes["https://s.example/feed"] = lambda r: next(calls)
    crawler = make_crawler(conn, server)
    run(crawler.fetcher.fetch("https://s.example/feed"))
    assert crawler.sleeps == [30]


def test_429_retry_after_too_long(conn):
    server = Server()
    server.routes["https://s.example/feed"] = lambda r: httpx.Response(
        429, headers={"Retry-After": "3600"}
    )
    crawler = make_crawler(conn, server)
    with pytest.raises(FetchError, match="too long"):
        run(crawler.fetcher.fetch("https://s.example/feed"))


@pytest.mark.parametrize("url", ["http://x.example:abc/feed", "http://[::1/feed"])
def test_invalid_url_is_a_fetch_error(conn, url):
    crawler = make_crawler(conn, Server())
    with pytest.raises(FetchError):
        run(crawler.fetcher.fetch(url))
    assert crawler.sleeps == []


# --- fetcher: time limit ------------------------------------------------------


async def hang(request):
    await asyncio.sleep(3600)


def test_server_that_never_answers_is_given_up_without_retry(conn):
    server = Server()
    server.routes[FEED] = hang
    crawler = make_crawler(conn, server, crawl={"total_timeout_seconds": 0.05})
    with pytest.raises(FetchError, match="no complete response in 0.05 seconds"):
        run(crawler.fetcher.fetch(FEED))
    assert crawler.sleeps == []
    assert len(server.requests) == 1


def test_response_sent_bit_by_bit_is_cut_off(conn):
    server = Server()
    sent = []

    async def body():
        while True:
            sent.append(1)
            yield b"x"
            # Far shorter than timeout_seconds: no single read times out.
            await asyncio.sleep(0.01)

    server.routes[FEED] = lambda r: httpx.Response(200, content=body())
    crawler = make_crawler(conn, server, crawl={"total_timeout_seconds": 0.1})
    with pytest.raises(FetchError, match="no complete response"):
        run(crawler.fetcher.fetch(FEED))
    assert 1 <= len(sent) < 100
    assert crawler.sleeps == []


def test_time_limit_covers_redirects(conn):
    server = Server()

    async def slow_redirect(request):
        await asyncio.sleep(0.04)
        return httpx.Response(302, headers={"Location": "/feed"})

    server.routes[FEED] = slow_redirect
    crawler = make_crawler(conn, server, crawl={"total_timeout_seconds": 0.1})
    with pytest.raises(FetchError, match="no complete response"):
        run(crawler.fetcher.fetch(FEED))
    assert 1 < len(server.requests) < MAX_REDIRECTS


def test_slow_feed_fails_and_later_crawls_run(conn):
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = hang
    server.routes[other] = rss([{"title": "b", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        feeds=[FEED, other],
        crawl={"total_timeout_seconds": 0.05},
        favicon={"enabled": False},
    )
    assert run(crawler.run())
    errors = dict(conn.execute("SELECT url, last_error FROM feeds"))
    assert "no complete response" in errors[FEED]
    assert errors[other] is None
    assert len(items(conn)) == 1
    # The crawl ended, so the next one is not skipped as "still running".
    assert run(crawler.run())


# --- fetcher: validators ------------------------------------------------------


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
def test_validator_that_is_not_ascii_is_not_kept(conn, encoding):
    # httpx could not send it back: every later fetch would fail before the request.
    server = Server()
    modified = http_date(NOW)
    server.routes[FEED] = lambda r: httpx.Response(
        200,
        content=rss([{"title": "a", "guid": "1"}]),
        headers=[
            (b"ETag", '"café"'.encode(encoding)),
            (b"Last-Modified", modified.encode()),
        ],
    )
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    run(crawler.run())
    run(crawler.run())
    row = conn.execute(
        "SELECT etag, last_modified, last_error, fetch_seq FROM feeds"
    ).fetchone()
    assert tuple(row) == (None, modified, None, 2)
    assert "if-none-match" not in server.requests[1].headers
    assert server.requests[1].headers["if-modified-since"] == modified


def test_stored_validator_that_is_not_ascii_is_not_sent(conn):
    # A database written before validators were checked.
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(
        200, content=rss([{"title": "a", "guid": "1"}]), headers={"ETag": '"v2"'}
    )
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    crawler = make_crawler(
        conn,
        server,
        feeds=[FEED],
        dynamic_opml=[{"url": OPML_URL}],
        favicon={"enabled": False},
    )
    conn.execute("UPDATE feeds SET etag = ?, last_modified = ?", ('"café"', "火曜日"))
    conn.execute(
        "INSERT INTO opml_cache (url, etag, last_modified) VALUES (?, ?, ?)",
        (OPML_URL, '"café"', "火曜日"),
    )
    assert run(crawler.run())
    for request in server.requests:
        assert "if-none-match" not in request.headers
        assert "if-modified-since" not in request.headers
    row = conn.execute(
        "SELECT etag, last_modified, last_error FROM feeds WHERE url = ?", (FEED,)
    ).fetchone()
    assert tuple(row) == ('"v2"', None, None)
    cached = conn.execute("SELECT etag, last_modified FROM opml_cache").fetchone()
    assert tuple(cached) == (None, None)
    assert opml_feeds(conn) == [FEED, "https://x.example/feed"]


# --- fetcher: size limit ------------------------------------------------------


def test_response_over_the_limit_fails_without_retry(conn):
    server = Server()
    server.routes[FEED] = b"x" * 101
    crawler = make_crawler(conn, server, crawl={"max_response_bytes": 100})
    with pytest.raises(FetchError, match="larger than 100 bytes"):
        run(crawler.fetcher.fetch(FEED))
    assert crawler.sleeps == []
    assert len(server.requests) == 1

    server.routes[FEED] = b"x" * 100
    assert len(run(crawler.fetcher.fetch(FEED)).content) == 100
    # A caller may ask for a smaller limit, as favicons do.
    with pytest.raises(FetchError, match="larger than 99 bytes"):
        run(crawler.fetcher.fetch(FEED, max_bytes=99))


def test_streamed_response_is_cut_off_at_the_limit(conn):
    server = Server()
    sent = []

    async def body():
        for n in range(1000):
            sent.append(n)
            yield b"x" * 1000

    # No Content-Length: the size is known only while reading.
    server.routes[FEED] = lambda r: httpx.Response(200, content=body())
    crawler = make_crawler(conn, server, crawl={"max_response_bytes": 10_000})
    with pytest.raises(FetchError, match="larger than"):
        run(crawler.fetcher.fetch(FEED))
    assert len(sent) == 11


def test_limit_counts_decompressed_bytes(conn):
    server = Server()
    bomb = gzip.compress(b"x" * 100_000)
    assert len(bomb) < 1000
    server.routes[FEED] = lambda r: httpx.Response(
        200, content=bomb, headers={"Content-Encoding": "gzip"}
    )
    crawler = make_crawler(conn, server, crawl={"max_response_bytes": 1000})
    with pytest.raises(FetchError, match="larger than"):
        run(crawler.fetcher.fetch(FEED))


def test_truncate_returns_the_start_of_a_larger_response(conn):
    server = Server()
    body = bytes(range(256)) * 40
    sent = []

    async def endless():
        while True:
            sent.append(1)
            yield body

    server.routes[FEED] = body  # declares its length
    server.routes["https://s.example/stream"] = lambda r: httpx.Response(
        200, content=endless()
    )
    server.routes["https://s.example/gzip"] = lambda r: httpx.Response(
        200, content=gzip.compress(body), headers={"Content-Encoding": "gzip"}
    )
    crawler = make_crawler(conn, server)
    for path in ("feed", "stream", "gzip"):
        result = run(
            crawler.fetcher.fetch(
                f"https://s.example/{path}", max_bytes=1000, truncate=True
            )
        )
        assert result.content == body[:1000], path
    assert len(sent) == 1
    # A response within the limit is returned whole.
    result = run(crawler.fetcher.fetch(FEED, max_bytes=len(body), truncate=True))
    assert result.content == body


# --- fetcher: Content-Encoding ---------------------------------------------------

# Longer than several steps of decompression, and not too regular.
BODY = b"".join(b"%d," % n for n in range(60_000))


def raw_deflate(data: bytes) -> bytes:
    compressor = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    return compressor.compress(data) + compressor.flush()


@pytest.mark.parametrize("chunk_size", [None, 1000])
@pytest.mark.parametrize(
    "encoding, encoded",
    [
        ("gzip", gzip.compress(BODY)),
        ("x-gzip", gzip.compress(BODY)),
        ("GZIP", gzip.compress(BODY)),
        ("deflate", zlib.compress(BODY)),
        ("deflate", raw_deflate(BODY)),  # not what the RFC says, but sent
        ("identity", BODY),
    ],
)
def test_content_encoding(conn, encoding, encoded, chunk_size):
    assert len(BODY) > 4 * INFLATE_STEP
    server = Server()

    async def in_chunks():
        for start in range(0, len(encoded), chunk_size):
            yield encoded[start : start + chunk_size]

    server.routes[FEED] = lambda r: httpx.Response(
        200,
        content=encoded if chunk_size is None else in_chunks(),
        headers={"Content-Encoding": encoding},
    )
    crawler = make_crawler(conn, server)
    assert run(crawler.fetcher.fetch(FEED)).content == BODY
    assert server.requests[0].headers["accept-encoding"] == "gzip, deflate"


def test_gzip_is_decompressed_in_steps(conn, monkeypatch):
    # httpx would decompress this chunk in one piece: 60 MB in memory, and only
    # then the limit is checked.
    bomb = gzip.compress(b"\0" * 60_000_000)
    assert len(bomb) < 64 * 1024
    sizes = []

    async def spy(chunks, limit, truncate=False):
        async def counted():
            async for chunk in chunks:
                sizes.append(len(chunk))
                yield chunk

        return await read_limited(counted(), limit, truncate)

    monkeypatch.setattr(ayame.fetcher, "read_limited", spy)
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(
        200, content=bomb, headers={"Content-Encoding": "gzip"}
    )
    limit = 1_000_000
    crawler = make_crawler(conn, server, crawl={"max_response_bytes": limit})
    with pytest.raises(FetchError, match="larger than"):
        run(crawler.fetcher.fetch(FEED))
    assert max(sizes) <= INFLATE_STEP
    assert limit < sum(sizes) <= limit + INFLATE_STEP
    assert crawler.sleeps == []


@pytest.mark.parametrize("encoding", ["br", "zstd", "gzip, gzip", "compress"])
def test_unknown_content_encoding_fails_without_retry(conn, encoding):
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(
        200, content=b"?", headers={"Content-Encoding": encoding}
    )
    crawler = make_crawler(conn, server)
    with pytest.raises(FetchError, match=f"unsupported Content-Encoding: {encoding}"):
        run(crawler.fetcher.fetch(FEED))
    assert crawler.sleeps == []


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
def test_broken_compressed_data_fails_without_retry(conn, encoding):
    server = Server()
    # Given as bytes, httpx would decompress them here and raise its own error.
    server.routes[FEED] = lambda r: httpx.Response(
        200,
        stream=Body(b"<rss>not compressed</rss>"),
        headers={"Content-Encoding": encoding},
    )
    crawler = make_crawler(conn, server)
    with pytest.raises(FetchError, match=f"invalid {encoding} data"):
        run(crawler.fetcher.fetch(FEED))
    assert crawler.sleeps == []


def test_compressed_data_that_ends_early_gives_what_was_read(conn):
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(
        200, content=gzip.compress(BODY)[:-1000], headers={"Content-Encoding": "gzip"}
    )
    crawler = make_crawler(conn, server)
    content = run(crawler.fetcher.fetch(FEED)).content
    assert 0 < len(content) < len(BODY) and BODY.startswith(content)


# --- fetcher: redirects -------------------------------------------------------


def test_redirect_is_followed_without_reading_its_body(conn):
    server = Server()
    read = []

    async def body():
        read.append(True)
        yield b"x" * 1000

    server.routes["https://s.example/old"] = lambda r: httpx.Response(
        301, headers={"Location": "/new#top"}, content=body()
    )
    server.routes["https://s.example/new"] = lambda r: httpx.Response(
        200, content=b"ok", headers={"ETag": '"v2"'}
    )
    crawler = make_crawler(conn, server)
    result = run(crawler.fetcher.fetch("https://s.example/old", etag='"v1"'))
    assert (result.content, result.url) == (b"ok", "https://s.example/new")
    assert result.etag == '"v2"'
    assert [r.headers["if-none-match"] for r in server.requests] == ['"v1"', '"v1"']
    assert read == []


def test_redirect_loop_fails_without_retry(conn):
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(302, headers={"Location": FEED})
    crawler = make_crawler(conn, server)
    with pytest.raises(FetchError, match="redirects"):
        run(crawler.fetcher.fetch(FEED))
    assert len(server.requests) == MAX_REDIRECTS + 1
    assert crawler.sleeps == []


def test_redirect_to_another_scheme_fails(conn):
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(
        302, headers={"Location": "ftp://s.example/feed"}
    )
    crawler = make_crawler(conn, server)
    with pytest.raises(FetchError, match="not an http"):
        run(crawler.fetcher.fetch(FEED))


# --- fetcher: addresses -------------------------------------------------------


@pytest.mark.parametrize(
    "address, public",
    [
        ("93.184.216.34", True),
        ("2606:4700:4700::1111", True),
        ("127.0.0.1", False),
        ("10.0.0.1", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),  # cloud metadata
        ("100.64.0.1", False),  # shared address space (CGNAT)
        ("0.0.0.0", False),
        ("224.0.0.1", False),
        ("::1", False),
        ("::", False),
        ("fe80::1", False),
        ("fd00::1", False),
        ("ff02::1", False),
        ("::ffff:127.0.0.1", False),  # IPv4-mapped
        ("::ffff:93.184.216.34", True),
        ("::127.0.0.1", False),  # IPv4-compatible
        ("64:ff9b::7f00:1", False),  # NAT64 to 127.0.0.1
        ("64:ff9b::5db8:d822", True),  # NAT64 to 93.184.216.34
        ("not an address", False),
    ],
)
def test_is_public_address(address, public):
    assert is_public_address(address) is public


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/feed",
        "http://169.254.169.254/latest/meta-data/",
        "http://192.168.1.1/",
        "http://[::1]/feed",
        "http://[::ffff:10.0.0.1]/feed",
        "https://intra.example/feed",
        "https://mixed.example/feed",
    ],
)
def test_private_address_is_refused(conn, url):
    server = Server()
    server.dns["intra.example"] = ["192.168.1.5"]
    # Refused as a whole: the connection could go to any of the addresses.
    server.dns["mixed.example"] = [PUBLIC_IP, "10.0.0.1"]
    crawler = make_crawler(conn, server)
    with pytest.raises(BlockedAddressError, match="not a public address"):
        run(crawler.fetcher.fetch(url))
    assert server.requests == []
    assert crawler.sleeps == []


def test_redirect_to_private_address_is_refused(conn):
    server = Server()
    server.dns["intra.example"] = ["10.0.0.1"]
    server.routes[FEED] = lambda r: httpx.Response(
        302, headers={"Location": "http://127.0.0.1/admin"}
    )
    server.routes["https://s.example/named"] = lambda r: httpx.Response(
        302, headers={"Location": "http://intra.example/admin"}
    )
    crawler = make_crawler(conn, server)
    for url in (FEED, "https://s.example/named"):
        with pytest.raises(BlockedAddressError):
            run(crawler.fetcher.fetch(url))
    assert [str(r.url) for r in server.requests] == [FEED, "https://s.example/named"]


def test_private_addresses_can_be_allowed(conn):
    server = Server()
    local = "http://127.0.0.1:8000/feed"
    server.routes[local] = b"ok"
    crawler = make_crawler(conn, server, crawl={"allow_private_addresses": True})
    assert run(crawler.fetcher.fetch(local)).content == b"ok"
    assert server.connected == ["127.0.0.1"]


def test_request_goes_to_the_checked_address(conn):
    # The name is resolved once, and that answer is both checked and connected to:
    # a second lookup could be answered with a private address (DNS rebinding).
    server = Server()
    server.dns["s.example"] = ["2606:4700:4700::1111", PUBLIC_IP]
    url = "https://s.example:8443/feed?a=1"
    server.routes[url] = b"ok"
    crawler = make_crawler(conn, server)
    result = run(crawler.fetcher.fetch(url))
    assert (result.content, result.url) == (b"ok", url)
    assert server.connected == [PUBLIC_IP]  # IPv4 first
    assert server.requests[0].headers["host"] == "s.example:8443"
    assert server.sni == ["s.example"]

    server.routes["http://s.example/plain"] = b"ok"
    run(crawler.fetcher.fetch("http://s.example/plain"))
    assert server.sni[-1] is None


def test_ipv6_address(conn):
    server = Server()
    address = "2606:4700:4700::1111"
    literal = f"http://[{address}]:8080/feed"
    named = "https://six.example/feed"
    server.dns["six.example"] = [address]
    server.routes[literal] = b"literal"
    server.routes[named] = b"named"
    crawler = make_crawler(conn, server)

    result = run(crawler.fetcher.fetch(literal))
    assert (result.content, result.url) == (b"literal", literal)
    assert server.requests[0].headers["host"] == f"[{address}]:8080"

    assert run(crawler.fetcher.fetch(named)).content == b"named"
    assert server.connected == [address, address]
    assert server.sni == [None, "six.example"]


def test_next_address_is_tried_when_one_does_not_connect(conn):
    server = Server()
    server.dns["s.example"] = [PUBLIC_IP, "93.184.216.35"]

    def handler(request):
        if server.connected[-1] == PUBLIC_IP:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, content=b"ok")

    server.routes[FEED] = handler
    crawler = make_crawler(conn, server)
    assert run(crawler.fetcher.fetch(FEED)).content == b"ok"
    assert server.connected == [PUBLIC_IP, "93.184.216.35"]
    assert crawler.sleeps == []


def test_name_that_does_not_resolve_is_retried(conn):
    server = Server()
    server.dns["s.example"] = []
    crawler = make_crawler(conn, server)
    with pytest.raises(FetchError, match="gave up"):
        run(crawler.fetcher.fetch(FEED))
    assert crawler.sleeps == [1, 2, 4]


def test_cookies_are_not_kept(conn):
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(
        200, content=b"ok", headers={"Set-Cookie": "id=1; Path=/"}
    )
    server.routes["https://t.example/feed"] = b"ok"
    crawler = make_crawler(conn, server)
    run(crawler.fetcher.fetch(FEED))
    run(crawler.fetcher.fetch(FEED))
    # t.example is at the same address as s.example here, as on a shared host.
    run(crawler.fetcher.fetch("https://t.example/feed"))
    assert all("cookie" not in r.headers for r in server.requests)


# --- crawler ----------------------------------------------------------------

FEED = "https://s.example/feed"


def test_first_fetch_marks_old_items_read_and_dedups(conn):
    server = Server()
    server.routes[FEED] = rss(
        [
            {"title": "new", "guid": "1", "date": http_date(NOW - 1 * DAY)},
            {"title": "old", "guid": "2", "date": http_date(NOW - 30 * DAY)},
            {"title": "nodate", "guid": "3"},
            {"title": "future", "guid": "4", "date": http_date(NOW + 10 * DAY)},
        ]
    )
    crawler = make_crawler(conn, server, feeds=[FEED])
    run(crawler.run())
    rows = {r["title"]: r for r in items(conn)}
    assert rows["new"]["is_read"] == 0
    assert rows["old"]["is_read"] == 1
    assert rows["nodate"]["published_at"] == NOW and rows["nodate"]["is_read"] == 0
    assert rows["future"]["published_at"] == NOW

    # Second fetch: same items are updated, not duplicated; new old-dated items are unread.
    crawler.clock.now = NOW + 3600
    server.routes[FEED] = rss(
        [
            {"title": "new (edited)", "guid": "1", "date": http_date(NOW)},
            {"title": "late old", "guid": "5", "date": http_date(NOW - 60 * DAY)},
        ]
    )
    run(crawler.run())
    rows = items(conn)
    assert len(rows) == 5
    edited = next(r for r in rows if r["title"] == "new (edited)")
    assert edited["published_at"] == NOW - 1 * DAY
    late = next(r for r in rows if r["title"] == "late old")
    assert late["is_read"] == 0


def test_update_keeps_read_state(conn):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1", "date": http_date(NOW)}])
    crawler = make_crawler(conn, server, feeds=[FEED])
    run(crawler.run())
    conn.execute("UPDATE items SET is_read = 1")
    server.routes[FEED] = rss([{"title": "a2", "guid": "1", "date": http_date(NOW)}])
    run(crawler.run())
    assert items(conn)[0]["is_read"] == 1


def test_conditional_get(conn):
    server = Server()

    def handler(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200, content=rss([{"title": "a", "guid": "1"}]), headers={"ETag": '"v1"'}
        )

    server.routes[FEED] = handler
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    run(crawler.run())
    run(crawler.run())
    assert server.requests[1].headers["if-none-match"] == '"v1"'
    assert conn.execute("SELECT fetch_seq FROM feeds").fetchone()[0] == 1


def feed_logs(caplog) -> dict[str, list[dict]]:
    logs: dict[str, list[dict]] = {}
    for r in caplog.records:
        if r.getMessage() == "feed crawled":
            logs.setdefault(r.fields["url"], []).append(r.fields)
    return logs


def test_feed_crawled_debug_log(conn, caplog):
    server = Server()

    def handler(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200, content=rss([{"title": "a", "guid": "1"}]), headers={"ETag": '"v1"'}
        )

    old = "https://s.example/old"
    missing = "https://s.example/missing"
    server.routes[FEED] = handler
    server.routes[old] = lambda r: httpx.Response(301, headers={"Location": FEED})
    crawler = make_crawler(
        conn, server, feeds=[FEED, old, missing], favicon={"enabled": False}
    )
    with caplog.at_level(logging.DEBUG, logger="ayame.crawler"):
        run(crawler.run())
        run(crawler.run())
    logs = feed_logs(caplog)

    first, second = logs[FEED]
    assert first["status"] == "fetched"
    assert (first["sent_etag"], first["sent_last_modified"]) == (False, False)
    assert (first["got_etag"], first["got_last_modified"]) == (True, False)
    assert first["new_items"] == 1
    assert first["seconds"] >= 0
    assert "final_url" not in first
    assert second["status"] == "not_modified"
    assert second["sent_etag"] is True
    assert "got_etag" not in second and "new_items" not in second

    assert logs[old][0]["final_url"] == FEED
    failed = logs[missing][0]
    assert failed["status"] == "failed"
    assert "got_etag" not in failed and "final_url" not in failed


def test_feed_crawled_is_not_logged_at_info(conn, caplog):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    with caplog.at_level(logging.INFO, logger="ayame.crawler"):
        run(crawler.run())
    assert feed_logs(caplog) == {}


def test_failure_is_recorded(conn):
    server = Server()
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    run(crawler.run())
    run(crawler.run())
    row = conn.execute("SELECT last_error, consecutive_failures FROM feeds").fetchone()
    assert "404" in row["last_error"]
    assert row["consecutive_failures"] == 2


def test_retention_keeps_items_still_in_feed(conn):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "a", "guid": "1"}, {"title": "b", "guid": "2"}]
    )
    clock = Clock(NOW)
    crawler = make_crawler(
        conn,
        server,
        clock=clock,
        feeds=[FEED],
        retention={"days": 10},
        favicon={"enabled": False},
    )
    run(crawler.run())

    clock.now = NOW + 11 * DAY
    server.routes[FEED] = rss([{"title": "b", "guid": "2"}])
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["b"]

    # Item b keeps showing up in the feed, so it is never deleted (and never re-added).
    clock.now = NOW + 30 * DAY
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["b"]


def test_retention_disabled(conn):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    clock = Clock(NOW)
    crawler = make_crawler(
        conn,
        server,
        clock=clock,
        feeds=[FEED],
        retention={"days": 0},
        favicon={"enabled": False},
    )
    run(crawler.run())
    server.routes[FEED] = rss([])
    clock.now = NOW + 1000 * DAY
    run(crawler.run())
    assert len(items(conn)) == 1


def test_dynamic_opml_in_crawl(conn):
    server = Server()
    opml_url = "https://o.example/list.opml"
    server.routes[opml_url] = opml(
        '<outline text="Folder"><outline text="X" xmlUrl="https://x.example/feed"/></outline>'
    )
    server.routes["https://x.example/feed"] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        dynamic_opml=[{"url": opml_url, "directory": "Mingei"}],
        favicon={"enabled": False},
    )
    run(crawler.run())
    row = conn.execute(
        "SELECT f.url, d.name, f.config_title FROM feeds f JOIN directories d ON d.id = f.directory_id"
    ).fetchone()
    assert tuple(row) == ("https://x.example/feed", "Mingei", "X")
    assert len(items(conn)) == 1

    # OPML fetch fails: nothing changes.
    server.routes[opml_url] = lambda r: httpx.Response(500)
    run(crawler.run())
    assert conn.execute("SELECT COUNT(*) FROM feeds").fetchone()[0] == 1


def test_overlapping_run_is_skipped(conn):
    server = Server()
    crawler = make_crawler(conn, server, favicon={"enabled": False})

    async def both():
        gate = asyncio.Event()
        original = crawler.refresh_dynamic_opml

        async def slow():
            await gate.wait()
            await original()

        crawler.refresh_dynamic_opml = slow
        first = asyncio.create_task(crawler.run())
        await asyncio.sleep(0)
        second = await crawler.run()
        gate.set()
        return await first, second

    assert run(both()) == (True, False)


def test_favicon(conn):
    server = Server()
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = (
        b'<html><head><link rel="shortcut icon" href="/static/i.png"></head></html>'
    )
    server.routes["https://s.example/static/i.png"] = png
    crawler = make_crawler(conn, server, feeds=[FEED])
    run(crawler.run())
    row = conn.execute("SELECT mime, data FROM favicons").fetchone()
    assert (row["mime"], row["data"]) == ("image/png", png)


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 10


def test_only_the_first_icon_links_of_a_page_are_tried(conn):
    # The page decides how many links it has, and which hosts they point to.
    server = Server()
    links = "".join(
        f'<link rel="icon" href="https://victim{n}.example/i.png">'
        for n in range(10_000)
    )
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = f"<html><head>{links}</head>".encode()
    server.routes["https://s.example/favicon.ico"] = PNG
    crawler = make_crawler(conn, server, feeds=[FEED])
    run(crawler.run())
    icons = [str(r.url) for r in server.requests[2:]]
    assert icons == [
        *(f"https://victim{n}.example/i.png" for n in range(MAX_ICON_LINKS)),
        "https://s.example/favicon.ico",
    ]
    assert conn.execute("SELECT data FROM favicons").fetchone()["data"] == PNG


def test_only_the_start_of_a_site_page_is_read(conn):
    server = Server()
    sent = []

    async def page():
        yield b'<html><head><link rel="icon" href="/i.png"></head><body>'
        for n in range(1000):
            sent.append(n)
            yield b"x" * 100_000

    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = lambda r: httpx.Response(200, content=page())
    server.routes["https://s.example/i.png"] = PNG
    crawler = make_crawler(conn, server, feeds=[FEED])
    run(crawler.run())
    # 100 MB, more than max_response_bytes: its start is enough to find the icon.
    assert conn.execute("SELECT data FROM favicons").fetchone()["data"] == PNG
    assert len(sent) * 100_000 <= SITE_PAGE_BYTES + 100_000


def test_icon_link_that_cannot_be_read_does_not_stop_the_others(conn, caplog):
    server = Server()
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = (
        b'<link rel="icon" href="http://[::1/i.png"><link rel="icon" href="/i.png">'
    )
    server.routes["https://s.example/i.png"] = PNG
    crawler = make_crawler(conn, server, feeds=[FEED])
    run(crawler.run())
    assert conn.execute("SELECT data FROM favicons").fetchone()["data"] == PNG
    assert "unexpected error" not in caplog.text


def test_site_page_and_opml_are_parsed_off_the_event_loop(conn, monkeypatch):
    server = Server()
    server.routes[OPML_URL] = opml(f'<outline text="X" xmlUrl="{FEED}"/>')
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = b'<link rel="icon" href="/i.png">'
    server.routes["https://s.example/i.png"] = PNG
    threads = {}

    def spy(name, function):
        def wrapper(*args):
            threads[name] = threading.current_thread()
            return function(*args)

        return wrapper

    monkeypatch.setattr(ayame.crawler, "parse_opml", spy("opml", parse_opml))
    monkeypatch.setattr(ayame.favicon, "find_icon_links", spy("page", find_icon_links))
    crawler = make_crawler(conn, server, dynamic_opml=[{"url": OPML_URL}])
    run(crawler.run())
    assert conn.execute("SELECT COUNT(*) FROM favicons").fetchone()[0] == 1
    assert threads.keys() == {"opml", "page"}
    assert threading.main_thread() not in threads.values()


def test_favicon_failure_waits_retry_days(conn):
    server = Server()
    server.routes[FEED] = rss([], link="https://s.example/")
    clock = Clock(NOW)
    crawler = make_crawler(
        conn, server, clock=clock, feeds=[FEED], favicon={"retry_days": 7}
    )
    run(crawler.run())
    count = len(server.requests)
    run(crawler.run())
    assert len(server.requests) == count + 1  # only the feed
    clock.now = NOW + 8 * DAY
    run(crawler.run())
    assert len(server.requests) > count + 2


# --- stars ------------------------------------------------------------------


def test_retention_keeps_starred_items(conn):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "starred", "guid": "1"}, {"title": "plain", "guid": "2"}]
    )
    clock = Clock(NOW)
    crawler = make_crawler(
        conn,
        server,
        clock=clock,
        feeds=[FEED],
        retention={"days": 10},
        favicon={"enabled": False},
    )
    run(crawler.run())
    conn.execute("UPDATE items SET is_saved = 1 WHERE title = 'starred'")

    clock.now = NOW + 11 * DAY
    server.routes[FEED] = rss([])
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["starred"]

    # Unstarred: an ordinary item again.
    conn.execute("UPDATE items SET is_saved = 0")
    run(crawler.run())
    assert items(conn) == []


def test_retention_keep_saved_disabled(conn):
    server = Server()
    server.routes[FEED] = rss([{"title": "starred", "guid": "1"}])
    clock = Clock(NOW)
    crawler = make_crawler(
        conn,
        server,
        clock=clock,
        feeds=[FEED],
        retention={"days": 10, "keep_saved": False},
        favicon={"enabled": False},
    )
    run(crawler.run())
    conn.execute("UPDATE items SET is_saved = 1")
    clock.now = NOW + 11 * DAY
    server.routes[FEED] = rss([])
    run(crawler.run())
    assert items(conn) == []


def test_archive_feed_is_not_crawled_and_follows_retention(conn):
    from ayame.opml import export_opml

    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    clock = Clock(NOW)
    crawler = make_crawler(
        conn, server, clock=clock, feeds=[FEED], retention={"days": 10}
    )
    run(crawler.run())
    conn.execute("UPDATE items SET is_saved = 1")

    # Remove the feed from the config: its starred item moves to the archive feed.
    sync_config(conn, make_config(retention={"days": 10}))
    assert len(items(conn)) == 1
    server.requests.clear()
    run(crawler.run())
    assert server.requests == []  # neither the archive feed nor its favicon is fetched
    assert "archived" not in export_opml(conn)

    # Starred items in the archive feed stay; once unstarred, retention removes them.
    clock.now = NOW + 11 * DAY
    run(crawler.run())
    assert len(items(conn)) == 1
    conn.execute("UPDATE items SET is_saved = 0")
    run(crawler.run())
    assert items(conn) == []


def test_crawl_logs_start_and_summary(conn, caplog):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "a", "guid": "1"}, {"title": "b", "guid": "2"}]
    )
    feed2 = "https://t.example/feed"
    server.routes[feed2] = lambda r: httpx.Response(304)
    crawler = make_crawler(
        conn,
        server,
        feeds=[FEED, feed2, "https://s.example/missing"],
        favicon={"enabled": False},
    )
    with caplog.at_level(logging.INFO, logger="ayame.crawler"):
        run(crawler.run())
    by_message = {r.getMessage(): r for r in caplog.records}
    assert by_message["crawl started"].fields == {"feeds": 3}
    summary = by_message["crawl finished"].fields
    assert summary["feeds"] == 3
    assert summary["fetched"] == 1
    assert summary["not_modified"] == 1
    assert summary["failed"] == 1
    assert summary["new_items"] == 2
    assert summary["deleted_items"] == 0
    assert by_message["feed failed"].fields["url"] == "https://s.example/missing"


# --- dynamic OPML: empty and exclude -----------------------------------------

OPML_URL = "https://o.example/list.opml"


def opml_feeds(conn):
    return sorted(r["url"] for r in conn.execute("SELECT url FROM feeds"))


def test_empty_opml_changes_nothing(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    crawler = make_crawler(
        conn, server, dynamic_opml=[{"url": OPML_URL}], favicon={"enabled": False}
    )
    run(crawler.run())
    server.routes[OPML_URL] = opml()
    run(crawler.run())
    assert opml_feeds(conn) == ["https://x.example/feed"]


def test_exclude_skips_feeds_in_opml(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>',
        '<outline text="Y" xmlUrl="https://y.example/feed"/>',
    )
    crawler = make_crawler(
        conn,
        server,
        dynamic_opml=[{"url": OPML_URL, "exclude": ["https://x.example/feed"]}],
        favicon={"enabled": False},
    )
    run(crawler.run())
    assert opml_feeds(conn) == ["https://y.example/feed"]
    assert "https://x.example/feed" not in [str(r.url) for r in server.requests]


def test_all_feeds_excluded_removes_them(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    crawler = make_crawler(
        conn, server, dynamic_opml=[{"url": OPML_URL}], favicon={"enabled": False}
    )
    run(crawler.run())
    assert opml_feeds(conn) == ["https://x.example/feed"]

    crawler.config = make_config(
        dynamic_opml=[{"url": OPML_URL, "exclude": ["https://x.example/feed"]}],
        favicon={"enabled": False},
    )
    run(crawler.run())
    assert opml_feeds(conn) == []


def opml_with_etag(body: bytes):
    def handler(request):
        if request.headers.get("if-none-match") == '"o1"':
            return httpx.Response(304)
        return httpx.Response(200, content=body, headers={"ETag": '"o1"'})

    return handler


def test_dynamic_opml_conditional_get(conn):
    server = Server()
    server.routes[OPML_URL] = opml_with_etag(
        opml('<outline text="X" xmlUrl="https://x.example/feed"/>')
    )
    crawler = make_crawler(
        conn, server, dynamic_opml=[{"url": OPML_URL}], favicon={"enabled": False}
    )
    run(crawler.run())
    run(crawler.run())
    opml_requests = [r for r in server.requests if str(r.url) == OPML_URL]
    assert "if-none-match" not in opml_requests[0].headers
    assert opml_requests[1].headers["if-none-match"] == '"o1"'
    assert opml_feeds(conn) == ["https://x.example/feed"]


def test_empty_opml_is_not_cached(conn):
    server = Server()
    server.routes[OPML_URL] = opml_with_etag(opml())
    crawler = make_crawler(
        conn, server, dynamic_opml=[{"url": OPML_URL}], favicon={"enabled": False}
    )
    run(crawler.run())
    run(crawler.run())
    opml_requests = [r for r in server.requests if str(r.url) == OPML_URL]
    assert all("if-none-match" not in r.headers for r in opml_requests)


def test_startup_forgets_opml_cache_so_config_changes_apply(conn):
    server = Server()
    server.routes[OPML_URL] = opml_with_etag(
        opml(
            '<outline text="X" xmlUrl="https://x.example/feed"/>',
            '<outline text="Y" xmlUrl="https://y.example/feed"/>',
        )
    )
    excluded = {"url": OPML_URL, "exclude": ["https://x.example/feed"]}
    crawler = make_crawler(
        conn, server, dynamic_opml=[excluded], favicon={"enabled": False}
    )
    run(crawler.run())
    assert opml_feeds(conn) == ["https://y.example/feed"]

    # Restart without the exclude: the OPML itself has not changed (it would
    # answer 304), but x must come back.
    crawler.config = make_config(
        dynamic_opml=[{"url": OPML_URL}], favicon={"enabled": False}
    )
    sync_config(conn, crawler.config)
    run(crawler.run())
    assert opml_feeds(conn) == ["https://x.example/feed", "https://y.example/feed"]


# --- rules ------------------------------------------------------------------


def keyword_rule(action, keywords, fields=("title",), scope="all"):
    return {
        "action": action,
        "scope": scope,
        "fields": list(fields),
        "keywords": list(keywords),
    }


def test_read_rule_applies_only_to_new_items(conn):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "速報 old", "guid": "1", "date": http_date(NOW)}]
    )
    run(make_crawler(conn, server, feeds=[FEED]).run())

    # The rule is added later: the item already stored stays unread.
    server.routes[FEED] = rss(
        [
            {"title": "速報 old", "guid": "1", "date": http_date(NOW)},
            {"title": "速報 new", "guid": "2", "date": http_date(NOW)},
            {"title": "plain", "guid": "3", "date": http_date(NOW)},
        ]
    )
    crawler = make_crawler(
        conn, server, feeds=[FEED], rules=[keyword_rule("read", ["速報"])]
    )
    run(crawler.run())
    rows = {r["title"]: r for r in items(conn)}
    assert rows["速報 old"]["is_read"] == 0
    assert rows["速報 new"]["is_read"] == 1
    # NULL read_at, or unread_recently_read would make it unread again.
    assert rows["速報 new"]["read_at"] is None
    assert rows["plain"]["is_read"] == 0
    assert all(r["is_hidden"] == 0 for r in rows.values())

    # Marked unread by the user: the next crawl does not mark it read again.
    conn.execute("UPDATE items SET is_read = 0 WHERE title = '速報 new'")
    run(crawler.run())
    assert {r["title"]: r for r in items(conn)}["速報 new"]["is_read"] == 0


def test_hide_rule_on_store_and_update(conn):
    server = Server()
    server.routes[FEED] = rss(
        [
            {"title": "a", "guid": "1", "link": "https://s.example/sponsored/1"},
            {"title": "b", "guid": "2", "link": "https://s.example/news/2"},
        ]
    )
    crawler = make_crawler(
        conn,
        server,
        feeds=[FEED],
        rules=[
            keyword_rule("hide", ["/sponsored/"], fields=["url"], scope={"feed": FEED}),
            keyword_rule("hide", ["ＮＧ"]),
        ],
    )
    # Checked inside store too, so hidden items are never visible mid-crawl.
    crawler.store(
        conn.execute("SELECT id FROM feeds").fetchone()["id"],
        parse_feed(server.routes[FEED], FEED, True),
        None,
        None,
    )
    assert {r["title"]: r["is_hidden"] for r in items(conn)} == {"a": 1, "b": 0}

    server.routes[FEED] = rss(
        [
            {"title": "a", "guid": "1", "link": "https://s.example/sponsored/1"},
            {"title": "b ng", "guid": "2", "link": "https://s.example/news/2"},
        ]
    )
    run(crawler.run())
    assert {r["title"]: r["is_hidden"] for r in items(conn)} == {"a": 1, "b ng": 1}
    assert all(r["is_read"] == 0 for r in items(conn))


def test_hide_rule_follows_dynamic_opml_directory(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    server.routes["https://x.example/feed"] = rss([{"title": "PR x", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        dynamic_opml=[{"url": OPML_URL, "directory": "Shared"}],
        rules=[keyword_rule("hide", ["PR"], scope={"directory": "Shared"})],
        favicon={"enabled": False},
    )
    run(crawler.run())
    assert [r["is_hidden"] for r in items(conn)] == [1]


def test_rule_scope_without_feed_is_warned_once(conn, caplog):
    server = Server()
    server.routes[FEED] = rss([])
    crawler = make_crawler(
        conn,
        server,
        feeds=[FEED],
        rules=[keyword_rule("hide", ["x"], scope={"directory": "Nwes"})],
        favicon={"enabled": False},
    )
    with caplog.at_level(logging.WARNING, logger="ayame.crawler"):
        run(crawler.run())
        run(crawler.run())
    warned = [r for r in caplog.records if r.message == "rule scope matches no feed"]
    assert len(warned) == 1
    assert warned[0].fields == {"directory": "Nwes", "feed": None}


# --- one broken thing must not stop the crawl ---------------------------------


def crawl_finished(conn):
    return get_meta(conn, "last_refreshed_on_time") is not None


def test_deeply_nested_dynamic_opml_is_unreadable(conn, caplog):
    server = Server()
    depth = 2000  # used to end in a RecursionError, logged with its traceback
    server.routes[OPML_URL] = opml(
        '<outline text="d">' * depth
        + f'<outline text="X" xmlUrl="{FEED}"/>'
        + "</outline>" * depth
    )
    crawler = make_crawler(
        conn, server, dynamic_opml=[{"url": OPML_URL}], favicon={"enabled": False}
    )
    assert run(crawler.run())
    assert "dynamic OPML unreadable" in caplog.text
    assert "unexpected error" not in caplog.text
    assert opml_feeds(conn) == []
    assert crawl_finished(conn)


def test_bad_url_in_dynamic_opml_is_skipped(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="Bad" xmlUrl="http://example.com:abc/feed"/>',
        '<outline text="X" xmlUrl="https://x.example/feed"/>',
    )
    server.routes["https://x.example/feed"] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(
        conn, server, dynamic_opml=[{"url": OPML_URL}], favicon={"enabled": False}
    )
    assert run(crawler.run())
    assert opml_feeds(conn) == ["https://x.example/feed"]
    assert len(items(conn)) == 1
    assert crawl_finished(conn)


def test_unexpected_error_in_one_opml_does_not_stop_the_crawl(conn, caplog):
    server = Server()
    broken = "https://o.example/broken.opml"

    def explode(request):
        raise RuntimeError("boom")

    server.routes[broken] = explode
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    server.routes["https://x.example/feed"] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        dynamic_opml=[{"url": broken}, {"url": OPML_URL}],
        favicon={"enabled": False},
    )
    assert run(crawler.run())
    assert "unexpected error in dynamic OPML" in caplog.text
    assert opml_feeds(conn) == ["https://x.example/feed"]
    assert len(items(conn)) == 1
    assert crawl_finished(conn)


@pytest.mark.parametrize(
    "error",
    [httpx.TooManyRedirects("too many"), httpx.DecodingError("bad gzip")],
)
def test_http_errors_that_are_not_transport_errors_are_feed_failures(conn, error):
    server = Server()

    def fail(request):
        raise error

    server.routes[OPML_URL] = fail
    server.routes[FEED] = fail
    crawler = make_crawler(
        conn,
        server,
        feeds=[FEED],
        dynamic_opml=[{"url": OPML_URL}],
        favicon={"enabled": False},
    )
    assert run(crawler.run())
    assert (
        type(error).__name__
        in conn.execute("SELECT last_error FROM feeds").fetchone()[0]
    )
    assert crawler.sleeps == []
    assert crawl_finished(conn)


def test_store_failure_does_not_stop_the_crawl(conn, caplog):
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    server.routes[other] = rss([{"title": "b", "guid": "1"}])
    crawler = make_crawler(
        conn, server, feeds=[FEED, other], favicon={"enabled": False}
    )
    ids = {r["url"]: r["id"] for r in conn.execute("SELECT id, url FROM feeds")}
    store = crawler.store

    def flaky(feed_id, *args):
        if feed_id == ids[FEED]:
            raise sqlite3.OperationalError("database is locked")
        return store(feed_id, *args)

    crawler.store = flaky
    with caplog.at_level(logging.INFO, logger="ayame.crawler"):
        assert run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["b"]
    failed = conn.execute(
        "SELECT last_error, consecutive_failures FROM feeds WHERE id = ?", (ids[FEED],)
    ).fetchone()
    assert "database is locked" in failed["last_error"]
    assert failed["consecutive_failures"] == 1
    summary = {r.getMessage(): r for r in caplog.records}["crawl finished"].fields
    assert (summary["fetched"], summary["failed"]) == (1, 1)
    assert crawl_finished(conn)


def test_failure_that_cannot_be_recorded_does_not_stop_the_crawl(conn):
    server = Server()
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})

    def broken(*args):
        raise sqlite3.OperationalError("disk is full")

    crawler._record_failure = broken
    assert run(crawler.run())
    assert crawl_finished(conn)


def test_favicon_failure_does_not_stop_the_crawl(conn):
    server = Server()
    server.routes[FEED] = rss([], link="http://[::1/")  # urlsplit raises on this
    crawler = make_crawler(conn, server, feeds=[FEED])
    assert run(crawler.run())
    assert conn.execute("SELECT favicon_checked_at FROM feeds").fetchone()[0] == NOW
    assert crawl_finished(conn)


# --- encoding, parsing and storing --------------------------------------------


def test_encoding_declared_only_in_http_header(conn):
    server = Server()
    body = (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>フィード</title>'
        "<item><title>日本語のタイトル</title><guid>1</guid></item></channel></rss>"
    ).encode("shift_jis")
    server.routes[FEED] = lambda r: httpx.Response(
        200,
        content=body,
        headers={"Content-Type": "application/rss+xml; charset=Shift_JIS"},
    )
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["日本語のタイトル"]
    assert conn.execute("SELECT feed_title FROM feeds").fetchone()[0] == "フィード"


def test_utf8_feed_is_read_whatever_the_content_type(conn):
    server = Server()
    body = rss([{"title": "日本語", "guid": "1"}])
    for n, content_type in enumerate(
        ["text/xml", "text/html; charset=UTF-8", "application/octet-stream", None]
    ):
        url = f"https://s.example/feed{n}"
        headers = {"Content-Type": content_type} if content_type else {}
        server.routes[url] = lambda r, h=headers: httpx.Response(
            200, content=body, headers=h
        )
    urls = [f"https://s.example/feed{n}" for n in range(4)]
    crawler = make_crawler(conn, server, feeds=urls, favicon={"enabled": False})
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["日本語"] * 4


def test_feed_is_parsed_off_the_event_loop(conn, monkeypatch):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    threads = []

    def spy(*args):
        threads.append(threading.current_thread())
        return parse_feed(*args)

    monkeypatch.setattr(ayame.crawler, "parse_feed", spy)
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    run(crawler.run())
    assert len(items(conn)) == 1
    assert threads and threads[0] is not threading.main_thread()


def test_fetched_feeds_do_not_pile_up_while_they_wait_for_a_parser(conn, monkeypatch):
    server = Server()
    urls = [f"https://h{n}.example/feed" for n in range(10)]
    for url in urls:
        server.routes[url] = rss([{"title": "a", "guid": "1"}])
    go_on = threading.Event()
    lock = threading.Lock()
    parsing = {"now": 0, "most": 0}

    def slow_parse(*args):
        with lock:
            parsing["now"] += 1
            parsing["most"] = max(parsing["most"], parsing["now"])
        go_on.wait(10)
        with lock:
            parsing["now"] -= 1
        return parse_feed(*args)

    monkeypatch.setattr(ayame.crawler, "parse_feed", slow_parse)
    crawler = make_crawler(
        conn, server, feeds=urls, crawl={"concurrency": 3}, favicon={"enabled": False}
    )

    async def crawl():
        task = asyncio.create_task(crawler.run())
        while parsing["now"] < PARSE_CONCURRENCY:
            await asyncio.sleep(0.001)
        for _ in range(20):  # time to fetch more, if anything allowed it
            await asyncio.sleep(0.001)
        fetched = len(server.requests)
        go_on.set()
        assert await task
        return fetched

    # A response keeps its connection slot until it is parsed: with every slot
    # taken, nothing more is fetched.
    assert run(crawl()) == 3
    assert parsing["most"] == PARSE_CONCURRENCY
    assert len(items(conn)) == 10


def test_feed_that_cannot_be_parsed_gives_its_slot_back(conn):
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = b"this is not a feed"
    server.routes[other] = rss([{"title": "b", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        feeds=[FEED, other],
        crawl={"concurrency": 1},
        favicon={"enabled": False},
    )

    async def crawl_twice():  # the second crawl needs the slot again
        for _ in range(2):
            assert await asyncio.wait_for(crawler.run(), 10)

    run(crawl_twice())
    errors = dict(conn.execute("SELECT url, last_error FROM feeds"))
    assert errors[FEED].startswith("not a feed") and errors[other] is None
    assert len(items(conn)) == 1


def test_slot_is_not_held_while_waiting_to_retry(conn):
    server = Server()
    other = "https://t.example/feed"
    statuses = iter([503, 200])
    server.routes[FEED] = lambda r: httpx.Response(next(statuses), content=b"a")
    server.routes[other] = b"b"
    during_wait = []

    async def sleep(seconds):
        # With the only slot still taken, this would never return.
        result = await asyncio.wait_for(fetcher.fetch(other), 10)
        during_wait.append(result.content)

    fetcher = Fetcher(
        make_config(crawl={"concurrency": 1}).crawl,
        transport=httpx.MockTransport(server),
        sleep=sleep,
        resolve=server.resolve,
    )

    async def fetch():
        async with fetcher.fetching(FEED) as result:
            # Here the slot is held: that is what fetching() is for.
            assert fetcher._global.locked()
            return result.content

    assert run(fetch()) == b"a"
    assert during_wait == [b"b"]
    assert not fetcher._global.locked()


def test_unchanged_items_are_not_rewritten(conn):
    server = Server()
    feed = [{"title": "a", "guid": "1", "body": "x"}, {"title": "b", "guid": "2"}]
    server.routes[FEED] = rss(feed)
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    run(crawler.run())
    # Counts every UPDATE that writes the content of an item, changed or not.
    conn.execute("CREATE TABLE rewrites (id INTEGER)")
    conn.execute(
        "CREATE TRIGGER count_rewrites AFTER UPDATE OF html ON items "
        "BEGIN INSERT INTO rewrites VALUES (new.id); END"
    )

    def rewrites():
        return conn.execute("SELECT COUNT(*) FROM rewrites").fetchone()[0]

    run(crawler.run())
    assert rewrites() == 0
    # Still marked as seen, or retention would take them for gone from the feed.
    assert [r["last_seen_seq"] for r in items(conn)] == [2, 2]

    feed[0]["body"] = "y"
    server.routes[FEED] = rss(feed)
    run(crawler.run())
    assert rewrites() == 1
    assert [(r["html"], r["last_seen_seq"]) for r in items(conn)] == [("y", 3), ("", 3)]


def test_same_item_twice_in_one_fetch_is_stored_once(conn, caplog):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "first", "guid": "1"}, {"title": "second", "guid": "1"}]
    )
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"enabled": False})
    with caplog.at_level(logging.INFO, logger="ayame.crawler"):
        run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["second"]
    summary = {r.getMessage(): r for r in caplog.records}["crawl finished"].fields
    assert summary["new_items"] == 1


def test_starred_item_is_not_hidden_when_it_changes(conn):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(
        conn, server, feeds=[FEED], rules=[keyword_rule("hide", ["PR"])]
    )
    feed_id = conn.execute("SELECT id FROM feeds").fetchone()["id"]
    crawler.store(feed_id, parse_feed(server.routes[FEED], FEED, True), None, None)
    conn.execute("UPDATE items SET is_saved = 1")
    changed = rss([{"title": "PR a", "guid": "1"}])
    crawler.store(feed_id, parse_feed(changed, FEED, True), None, None)
    assert [(r["title"], r["is_hidden"]) for r in items(conn)] == [("PR a", 0)]

    conn.execute("UPDATE items SET is_saved = 0")
    crawler.store(feed_id, parse_feed(changed, FEED, True), None, None)
    assert [r["is_hidden"] for r in items(conn)] == [1]


def test_large_favicon_is_skipped(conn):
    server = Server()
    small = b"\x89PNG\r\n\x1a\n" + b"0" * 10
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = (
        b'<html><head><link rel="icon" href="/big.png"></head></html>'
    )
    server.routes["https://s.example/big.png"] = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    server.routes["https://s.example/favicon.ico"] = small
    crawler = make_crawler(conn, server, feeds=[FEED], favicon={"max_bytes": 50})
    run(crawler.run())
    assert conn.execute("SELECT data FROM favicons").fetchone()["data"] == small
