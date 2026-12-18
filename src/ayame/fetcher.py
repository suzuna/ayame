"""HTTP fetching with conditional GET, retries and concurrency limits.

Every request, and every redirect on the way, is sent to an address that was
resolved and checked here first: ayame fetches URLs that third parties choose
(dynamic OPML, redirects, site and icon links), and those must not reach
loopback or private networks. The response body is read up to a size limit.
"""

import asyncio
import contextlib
import email.utils
import http.cookiejar
import ipaddress
import logging
import socket
import time
import zlib
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from ayame.config import CrawlConfig
from ayame.limits import TooLarge, declares_more_than, read_limited
from ayame.logutil import fields

log = logging.getLogger(__name__)

MAX_REDIRECTS = 20
# The most that one step of decompression may produce.
INFLATE_STEP = 64 * 1024

# IPv6 ranges that carry an IPv4 address in their last 32 bits: IPv4-compatible
# and NAT64. The IPv4 address inside is the one that gets checked.
_EMBEDDED_IPV4 = (
    ipaddress.IPv6Network("::/96"),
    ipaddress.IPv6Network("64:ff9b::/96"),
)


class FetchError(Exception):
    pass


class BlockedAddressError(FetchError):
    pass


@dataclass(frozen=True)
class FetchResult:
    not_modified: bool
    content: bytes
    url: str
    content_type: str | None
    etag: str | None
    last_modified: str | None


@dataclass(frozen=True)
class _Response:
    status: int
    url: str
    headers: httpx.Headers
    content: bytes


@dataclass(frozen=True)
class _Retry:
    """A try that failed in a way that may pass the next time."""

    reason: str
    retry_after: float | None = None  # seconds, from a 429


def _result(
    response: _Response, etag: str | None, last_modified: str | None
) -> FetchResult:
    """The result of a 2xx or 304 response to a request that sent these validators."""
    if response.status == 304:
        return FetchResult(True, b"", response.url, None, etag, last_modified)
    return FetchResult(
        False,
        response.content,
        response.url,
        response.headers.get("content-type"),
        sendable_validator(response.headers.get("etag")),
        sendable_validator(response.headers.get("last-modified")),
    )


class _NoCookies(http.cookiejar.CookieJar):
    """Requests go to IP addresses, so a cookie jar would mix up sites that share one."""

    def extract_cookies(self, response, request) -> None:
        pass

    def set_cookie(self, cookie) -> None:
        pass


def parse_retry_after(value: str | None, now: float) -> float | None:
    if not value:
        return None
    value = value.strip()
    # ASCII digits only: str.isdigit() also accepts "²", which float() refuses.
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except TypeError, ValueError:
        return None
    return max(0.0, when.timestamp() - now)


def sendable_validator(value: str | None) -> str | None:
    """An ETag or Last-Modified that can be sent back, or None.

    httpx reads a header value as UTF-8 or Latin-1 but sends only ASCII, so any
    other value would make every later request fail before it is sent.
    """
    return value if value and value.isascii() else None


def is_public_address(address: str) -> bool:
    """True for an address on the public internet: not loopback, private, link-local..."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        # fec0::/10 is deprecated and no longer reserved, so is_global is true.
        if ip.is_site_local:
            return False
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in network for network in _EMBEDDED_IPV4):
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


async def resolve_host(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    return list(dict.fromkeys(info[4][0] for info in infos))


class Fetcher:
    def __init__(
        self,
        config: CrawlConfig,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        resolve: Callable[[str, int], Awaitable[list[str]]] = resolve_host,
    ):
        self.config = config
        # Redirects are followed here, one checked hop at a time. Connections are
        # not kept alive: the pool sees only IP addresses, and would reuse a TLS
        # connection verified for one host name for another on the same address.
        self.client = httpx.AsyncClient(
            transport=transport,
            follow_redirects=False,
            timeout=config.timeout_seconds,
            headers={
                "User-Agent": config.user_agent,
                "Connection": "close",
                # What _decoded can decompress.
                "Accept-Encoding": "gzip, deflate",
            },
            limits=httpx.Limits(max_keepalive_connections=0),
            cookies=_NoCookies(),
        )
        self._sleep = sleep
        self._resolve = resolve
        self._global = asyncio.Semaphore(config.concurrency)
        self._hosts: defaultdict[str, asyncio.Semaphore] = defaultdict(
            lambda: asyncio.Semaphore(config.per_host_concurrency)
        )

    async def aclose(self) -> None:
        await self.client.aclose()

    async def fetch(
        self,
        url: str,
        etag: str | None = None,
        last_modified: str | None = None,
        max_bytes: int | None = None,
        truncate: bool = False,
    ) -> FetchResult:
        """A response larger than max_bytes (crawl.max_response_bytes if None) is
        an error, or with truncate is cut there: its first max_bytes are returned."""
        async with self.fetching(
            url, etag, last_modified, max_bytes, truncate
        ) as result:
            return result

    @contextlib.asynccontextmanager
    async def fetching(
        self,
        url: str,
        etag: str | None = None,
        last_modified: str | None = None,
        max_bytes: int | None = None,
        truncate: bool = False,
    ) -> AsyncIterator[FetchResult]:
        """fetch(), but the connection slot is kept until the block ends.

        For a caller that works on the content and then drops it: no more than
        `concurrency` responses are in memory at a time, however slow that work
        is. The slot is not held while waiting to retry.
        """
        # Checked here too: the database may hold validators stored before they
        # were checked. Not sent, they are replaced by those of the next response.
        etag, last_modified = (
            sendable_validator(etag),
            sendable_validator(last_modified),
        )
        headers = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        limit = self.config.max_response_bytes if max_bytes is None else max_bytes
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError as e:
            raise FetchError(f"invalid URL: {e}") from e

        attempt = 0
        while True:
            # Host first, so tasks queued for a busy host do not hold global slots.
            async with self._hosts[host], self._global:
                outcome = await self._attempt(url, headers, limit, truncate)
                if isinstance(outcome, _Response):
                    # The caller's block runs at this yield, in the slots.
                    yield _result(outcome, etag, last_modified)
                    return

            reason = outcome.reason
            if attempt >= self.config.max_retries:
                raise FetchError(f"{reason} (gave up after {attempt} retries)")
            attempt += 1
            wait = self.config.backoff_base_seconds * 2 ** (attempt - 1)
            if outcome.retry_after is not None:
                if outcome.retry_after > self.config.max_retry_after_seconds:
                    raise FetchError(
                        f"{reason} (Retry-After {outcome.retry_after:.0f}s is too long)"
                    )
                wait = max(wait, outcome.retry_after)
            log.debug(
                "retrying", extra=fields(url=url, wait_seconds=wait, reason=reason)
            )
            await self._sleep(wait)

    async def _attempt(
        self, url: str, headers: dict[str, str], limit: int, truncate: bool
    ) -> _Response | _Retry:
        """One try: a response for the caller (2xx or 304), or why to try again.

        Raises FetchError for a failure that trying again would not mend.
        """
        total = self.config.total_timeout_seconds
        try:
            # timeout_seconds limits each read, not the whole response: a
            # server that sends a byte now and then would never be cut off.
            async with asyncio.timeout(total):
                response = await self._get(url, headers, limit, truncate)
        except TimeoutError as e:
            # Not retried: such a server would hold a connection for
            # max_retries + 1 times as long.
            raise FetchError(f"no complete response in {total:g} seconds") from e
        except (httpx.TransportError, socket.gaierror) as e:
            return _Retry(f"{type(e).__name__}: {e}")
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as e:
            # UnicodeError: a header that cannot be sent as ASCII.
            raise FetchError(f"{type(e).__name__}: {e}") from e

        status = response.status
        if status == 304 or 200 <= status < 300:
            return response
        reason = f"HTTP {status}"
        if status == 429:
            retry_after = parse_retry_after(
                response.headers.get("retry-after"), time.time()
            )
            return _Retry(reason, retry_after)
        if status < 500:
            raise FetchError(reason)
        return _Retry(reason)

    async def _get(
        self, url: str, headers: dict[str, str], limit: int, truncate: bool
    ) -> _Response:
        """One GET, following redirects. The body is read only for 2xx."""
        current = httpx.URL(url)
        for _ in range(MAX_REDIRECTS + 1):
            if current.scheme not in ("http", "https") or not current.host:
                raise FetchError(f"not an http(s) URL: {current}")
            current = current.copy_with(fragment=None)
            addresses = await self._addresses(current)
            for index, address in enumerate(addresses):
                try:
                    result = await self._send(
                        current, address, headers, limit, truncate
                    )
                    break
                except httpx.ConnectError, httpx.ConnectTimeout:
                    # Every address was checked, so the next one is as safe to try.
                    if index == len(addresses) - 1:
                        raise
            if isinstance(result, _Response):
                return result
            current = current.join(result)
        raise FetchError(f"more than {MAX_REDIRECTS} redirects")

    async def _addresses(self, url: httpx.URL) -> list[str]:
        """The addresses to connect to, all of them checked. IPv4 comes first."""
        host = url.raw_host.decode("ascii")
        try:
            addresses = [str(ipaddress.ip_address(host))]
        except ValueError:
            port = url.port or (443 if url.scheme == "https" else 80)
            addresses = await self._resolve(host, port)
            if not addresses:
                raise socket.gaierror(f"no address for {host}")
        if not self.config.allow_private_addresses:
            for address in addresses:
                if not is_public_address(address):
                    where = host if host == address else f"{host} ({address})"
                    raise BlockedAddressError(
                        f"{where} is not a public address"
                        " (see crawl.allow_private_addresses)"
                    )
        return sorted(addresses, key=lambda a: ":" in a)

    async def _send(
        self,
        url: httpx.URL,
        address: str,
        headers: dict[str, str],
        limit: int,
        truncate: bool,
    ) -> _Response | str:
        """Send to `address` as `url`. Returns the response, or where it redirects to."""
        host = url.raw_host.decode("ascii")
        extensions = {"sni_hostname": host} if url.scheme == "https" else {}
        async with self.client.stream(
            "GET",
            url.copy_with(host=address),
            headers={**headers, "Host": url.netloc.decode("ascii")},
            extensions=extensions,
        ) as response:
            if response.has_redirect_location:
                return response.headers["location"]
            content = b""
            if response.is_success:
                content = await self._read(response, limit, truncate)
            return _Response(response.status_code, str(url), response.headers, content)

    async def _read(
        self, response: httpx.Response, limit: int, truncate: bool
    ) -> bytes:
        too_large = FetchError(f"response is larger than {limit} bytes")
        # With truncate the declared size does not matter: reading stops at the limit.
        declared = response.headers.get("content-length")
        if not truncate and declares_more_than(declared, limit):
            raise too_large
        try:
            # Decompressed bytes are counted, so a small gzip bomb is stopped too.
            async with contextlib.aclosing(_decoded(response)) as chunks:
                return await read_limited(chunks, limit, truncate)
        except TooLarge:
            raise too_large from None


class _Inflater:
    """Decompresses gzip or deflate in steps of at most INFLATE_STEP bytes."""

    def __init__(self, encoding: str):
        # deflate is zlib-wrapped by the RFC, but some servers send it raw.
        self._wbits = (
            [zlib.MAX_WBITS, -zlib.MAX_WBITS]
            if encoding == "deflate"
            else [zlib.MAX_WBITS | 16]
        )
        self._zlib = zlib.decompressobj(self._wbits.pop(0))
        # What is left in _wbits is still to try: the form is not known yet.
        self._head = b""

    def feed(self, data: bytes) -> Iterator[bytes]:
        if self._wbits:
            # The other form of deflate shows at the zlib header, which is two
            # bytes: they are kept until both are here, to be given again.
            data, self._head = self._head + data, b""
            if len(data) < 2:
                self._head = data
                return
        while True:
            try:
                piece = self._zlib.decompress(data, INFLATE_STEP)
            except zlib.error:
                if not self._wbits:
                    raise
                self._zlib = zlib.decompressobj(self._wbits.pop(0))
                continue
            self._wbits = []
            if piece:
                yield piece
            data = self._zlib.unconsumed_tail
            # After a full step, more output may be waiting even with no input left.
            if not data and len(piece) < INFLATE_STEP:
                return


async def _decoded(response: httpx.Response) -> AsyncIterator[bytes]:
    """The body without its Content-Encoding, in chunks of bounded size.

    httpx is not asked to do this (aiter_bytes): it decompresses each chunk it
    receives in one piece, and 60 KB of gzip can be 60 MB of zeros. That is in
    memory before anyone can count it.
    """
    encoding = response.headers.get("content-encoding", "").strip().lower()
    if encoding in ("", "identity"):
        async for raw in response.aiter_raw():
            yield raw
        return
    if encoding not in ("gzip", "x-gzip", "deflate"):
        # Only gzip and deflate are asked for (see Accept-Encoding).
        raise FetchError(f"unsupported Content-Encoding: {encoding}")
    inflater = _Inflater(encoding)
    try:
        # Data that ends early is not an error, as it is not for httpx: what
        # could be decompressed is returned.
        async for raw in response.aiter_raw():
            for piece in inflater.feed(raw):
                yield piece
    except zlib.error as e:
        raise FetchError(f"invalid {encoding} data: {e}") from e
