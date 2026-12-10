import asyncio
import gzip
import zlib

import httpx
import pytest

import ayame.crawler
import ayame.favicon
import ayame.fetcher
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
from tests.conftest import (
    FEED,
    NOW,
    PUBLIC_IP,
    Body,
    Server,
    hang,
    http_date,
    make_config,
    make_crawler,
    rss,
    run,
)


def test_parse_retry_after():
    assert parse_retry_after("120", NOW) == 120
    assert parse_retry_after(http_date(NOW + 60), NOW) == pytest.approx(60, abs=1)
    assert parse_retry_after("garbage", NOW) is None
    # str.isdigit() accepts these, float() refuses the first.
    assert parse_retry_after("²", NOW) is None
    assert parse_retry_after("１２", NOW) is None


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


@pytest.mark.parametrize(
    "encoding, encoded",
    [
        ("deflate", raw_deflate(BODY)),
        ("deflate", zlib.compress(BODY)),
        ("gzip", gzip.compress(BODY)),
    ],
)
def test_content_encoding_with_a_first_chunk_of_one_byte(conn, encoding, encoded):
    # The two forms of deflate cannot be told apart from one byte.
    server = Server()

    async def in_chunks():
        yield encoded[:1]
        yield encoded[1:]

    server.routes[FEED] = lambda r: httpx.Response(
        200, content=in_chunks(), headers={"Content-Encoding": encoding}
    )
    crawler = make_crawler(conn, server)
    assert run(crawler.fetcher.fetch(FEED)).content == BODY


def test_deflate_body_of_one_byte_is_empty(conn):
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(
        200, stream=Body(b"\x78"), headers={"Content-Encoding": "deflate"}
    )
    crawler = make_crawler(conn, server)
    assert run(crawler.fetcher.fetch(FEED)).content == b""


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
        ("fec0::1", False),  # site-local: deprecated, but not global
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
