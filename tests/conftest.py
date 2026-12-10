import asyncio
import socket
import sqlite3

import httpx
import pytest

from ayame.config import AuthConfig, parse_config
from ayame.crawler import Crawler
from ayame.db import connect
from ayame.fetcher import Fetcher
from ayame.sync import sync_config

AUTH = AuthConfig(email="me@example.com", password="secret")


def make_config(**raw):
    return parse_config(raw)


@pytest.fixture
def conn() -> sqlite3.Connection:
    c = connect(":memory:", 1000)
    yield c
    c.close()


class Clock:
    def __init__(self, now: float = 1_800_000_000):
        self.now = now

    def __call__(self) -> float:
        return self.now


def rss(
    items: list[dict], title: str = "Feed", link: str = "https://site.example/"
) -> bytes:
    parts = []
    for it in items:
        xml = "<item>"
        if "title" in it:
            xml += f"<title>{it['title']}</title>"
        if "link" in it:
            xml += f"<link>{it['link']}</link>"
        if "guid" in it:
            xml += f'<guid isPermaLink="false">{it["guid"]}</guid>'
        if "date" in it:
            xml += f"<pubDate>{it['date']}</pubDate>"
        xml += f"<description><![CDATA[{it.get('body', '')}]]></description></item>"
        parts.append(xml)
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>'
        f"<link>{link}</link>{''.join(parts)}</channel></rss>"
    ).encode()


def opml(*outlines: str) -> bytes:
    return f'<?xml version="1.0"?><opml version="2.0"><head/><body>{"".join(outlines)}</body></opml>'.encode()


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


def atom(entry: str) -> bytes:
    return (
        '<feed xmlns="http://www.w3.org/2005/Atom"><title>T</title>'
        f"<entry><title>a</title>{entry}</entry></feed>"
    ).encode()


URN = "<id>urn:uuid:2</id>"


XHTML = (
    b'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml">'
    b"<head><title>Not Found</title></head><body><p>x</p></body></html>"
)


SITEMAP = (
    b'<?xml version="1.0"?>'
    b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    b"<url><loc>https://s.example/</loc></url></urlset>"
)


def run(coro):
    return asyncio.run(coro)


async def hang(request):
    await asyncio.sleep(3600)


FEED = "https://s.example/feed"


PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 10
