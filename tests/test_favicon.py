import asyncio
import threading

import httpx
import pytest

import ayame.favicon
from ayame.favicon import (
    MAX_ICON_LINKS,
    SITE_PAGE_BYTES,
    find_icon_links,
    sniff_image_type,
)
from tests.conftest import FEED, PNG, Server, make_crawler, rss, run

BASE = "https://s.example/blog/"


def test_find_icon_links():
    html = """
    <html><head>
      <link rel="stylesheet" href="/style.css">
      <link rel="icon" href="/a.png">
      <LINK REL="Shortcut Icon" HREF="b.ico">
      <link rel="apple-touch-icon" href="/touch.png">
      <link rel="icon" type="image/svg+xml" href="//cdn.example/c.svg">
      <link href="https://other.example/d.png?size=32" rel="icon">
      <link rel="icon">
      <link rel="icon" href="">
    </head><body><a rel="icon" href="/not-a-link.png">x</a></body></html>
    """
    assert find_icon_links(html, BASE) == [
        "https://s.example/a.png",
        "https://s.example/blog/b.ico",  # relative to the page
        "https://cdn.example/c.svg",  # scheme of the page
        "https://other.example/d.png?size=32",
    ]


def test_find_icon_links_without_any():
    assert find_icon_links("", BASE) == []
    assert find_icon_links("<html><head><title>x</title></head></html>", BASE) == []


@pytest.mark.parametrize(
    "href",
    [
        "http://[::1/icon.png",  # urljoin raises on this
        "http://x.example:abc/icon.png",
        "data:image/png;base64,iVBORw0KGgo=",
        "javascript:alert(1)",
        "ftp://s.example/icon.png",
    ],
)
def test_link_that_cannot_be_fetched_is_skipped(href):
    html = f'<link rel="icon" href="{href}"><link rel="icon" href="/ok.png">'
    assert find_icon_links(html, BASE) == ["https://s.example/ok.png"]


def test_broken_html_still_gives_its_links():
    html = '<link rel="icon" href="/a.png"><p <<< </nothing><link rel=icon href=/b.png'
    assert find_icon_links(html, BASE)[0] == "https://s.example/a.png"


SVG = b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'


@pytest.mark.parametrize(
    "data, content_type, expected",
    [
        (b"\x89PNG\r\n\x1a\n....", None, "image/png"),
        (b"GIF87a....", None, "image/gif"),
        (b"GIF89a....", None, "image/gif"),
        (b"\xff\xd8\xff\xe0....", None, "image/jpeg"),
        (b"\x00\x00\x01\x00....", None, "image/x-icon"),
        (b"RIFF\x24\x00\x00\x00WEBPVP8 ", None, "image/webp"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt ", None, None),
        (SVG, None, "image/svg+xml"),
        (b"\n  <SVG></SVG>", None, "image/svg+xml"),
        (b'<?xml version="1.0"?>\n' + SVG, None, "image/svg+xml"),
        (b'<?xml version="1.0"?><rss></rss>', None, None),
        # The content says more than the header: servers send icons as anything.
        (b"\x89PNG\r\n\x1a\n....", "text/html", "image/png"),
        (SVG, "text/plain", "image/svg+xml"),
        # Unknown content: the header is believed if it names an image.
        (b"II*\x00....", "image/tiff", "image/tiff"),
        (b"II*\x00....", "IMAGE/TIFF; charset=binary", "image/tiff"),
        (b"....", "image/vnd.microsoft.icon", "image/vnd.microsoft.icon"),
        # The header ends up in the data: URI given to clients.
        (b"....", 'image/x"><script>alert(1)</script>', None),
        (b"....", "image/png,text/html", None),
        (b"....", "image/", None),
        (b"<html>Not found</html>", "text/html; charset=utf-8", None),
        (b"<html>Not found</html>", None, None),
        (b"", "image/png", None),
        (b"", None, None),
    ],
)
def test_sniff_image_type(data, content_type, expected):
    assert sniff_image_type(data, content_type) == expected


def test_favicon(conn):
    server = Server()
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 10
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = (
        b'<html><head><link rel="shortcut icon" href="/static/i.png"></head></html>'
    )
    server.routes["https://s.example/static/i.png"] = png
    crawler = make_crawler(conn, server, ungrouped=[FEED])
    run(crawler.run())
    row = conn.execute("SELECT mime, data FROM favicons").fetchone()
    assert (row["mime"], row["data"]) == ("image/png", png)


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
    crawler = make_crawler(conn, server, ungrouped=[FEED])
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
    crawler = make_crawler(conn, server, ungrouped=[FEED])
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
    crawler = make_crawler(conn, server, ungrouped=[FEED])
    run(crawler.run())
    assert conn.execute("SELECT data FROM favicons").fetchone()["data"] == PNG
    assert "unexpected error" not in caplog.text


def test_large_favicon_is_skipped(conn):
    server = Server()
    small = b"\x89PNG\r\n\x1a\n" + b"0" * 10
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = (
        b'<html><head><link rel="icon" href="/big.png"></head></html>'
    )
    server.routes["https://s.example/big.png"] = b"\x89PNG\r\n\x1a\n" + b"0" * 100
    server.routes["https://s.example/favicon.ico"] = small
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"max_bytes": 50})
    run(crawler.run())
    assert conn.execute("SELECT data FROM favicons").fetchone()["data"] == small


def test_site_pages_do_not_pile_up_while_they_wait_to_be_parsed(conn, monkeypatch):
    server = Server()
    sites = [f"https://h{n}.example/" for n in range(10)]
    for site in sites:
        server.routes[site + "feed"] = rss([], link=site)
        server.routes[site] = b'<link rel="icon" href="/i.png">'
        server.routes[site + "i.png"] = PNG
    go_on = threading.Event()
    lock = threading.Lock()
    parsing = {"now": 0}

    def slow_find(*args):
        with lock:
            parsing["now"] += 1
        go_on.wait(10)
        with lock:
            parsing["now"] -= 1
        return find_icon_links(*args)

    monkeypatch.setattr(ayame.favicon, "find_icon_links", slow_find)
    crawler = make_crawler(
        conn, server, ungrouped=[s + "feed" for s in sites], crawl={"concurrency": 3}
    )

    async def crawl():
        task = asyncio.create_task(crawler.run())
        while parsing["now"] < 3:
            await asyncio.sleep(0.001)
        for _ in range(20):  # time to fetch more, if anything allowed it
            await asyncio.sleep(0.001)
        pages = [r for r in server.requests if str(r.url) in sites]
        go_on.set()
        assert await task
        return len(pages)

    # A page keeps its connection slot until it is parsed: with every slot
    # taken, no other page is fetched.
    assert run(crawl()) == 3
    assert conn.execute("SELECT COUNT(*) FROM favicons").fetchone()[0] == 10
