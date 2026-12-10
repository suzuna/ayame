"""Finding and fetching favicons."""

import asyncio
import logging
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ayame.fetcher import Fetcher, FetchError
from ayame.logutil import fields
from ayame.urlkey import is_http_url

log = logging.getLogger(__name__)

# How much of a site page is read to find its icon links.
SITE_PAGE_BYTES = 1024 * 1024
# How many of those links are tried, before /favicon.ico.
MAX_ICON_LINKS = 4

_IMAGE_TYPE = re.compile(r"image/[a-z0-9.+-]+")


class _IconLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "link":
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        rels = a.get("rel", "").lower().split()
        if "icon" in rels and a.get("href"):
            self.hrefs.append(a["href"])


def find_icon_links(html: str, base_url: str) -> list[str]:
    """The icons the page links to, as absolute http(s) URLs, in page order."""
    parser = _IconLinkParser()
    try:
        parser.feed(html)
    except Exception:  # broken HTML should not stop the fallback
        pass
    links: list[str] = []
    for href in parser.hrefs:
        try:
            url = urljoin(base_url, href)
        except ValueError:  # such as "http://[::1": the other links are still good
            continue
        # A data: URL, for one, cannot be fetched, and would only take the
        # place of a link that can.
        if is_http_url(url):
            links.append(url)
    return links


def _page_icon_links(content: bytes, base_url: str) -> list[str]:
    return find_icon_links(content.decode("utf-8", errors="replace"), base_url)


def sniff_image_type(data: bytes, content_type: str | None) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    head = data[:512].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return "image/svg+xml"
    if content_type:
        mime = content_type.split(";")[0].strip().lower()
        # Only a plain type name: the server chooses the header, and clients
        # are given it in a data: URI that they may put in their HTML.
        if _IMAGE_TYPE.fullmatch(mime) and data:
            return mime
    return None


async def fetch_favicon(
    fetcher: Fetcher, site_url: str, max_bytes: int
) -> tuple[str, bytes] | None:
    """Icons larger than max_bytes are skipped: clients download every icon at once."""
    links: list[str] = []
    try:
        # Only the start of the page is read, whatever its size: the links are
        # in <head>. The connection slot is kept until the page is parsed, as
        # for a feed: the icons of every feed are looked for at once, and the
        # pages would pile up in memory while they wait for a thread.
        async with fetcher.fetching(
            site_url,
            max_bytes=min(SITE_PAGE_BYTES, fetcher.config.max_response_bytes),
            truncate=True,
        ) as page:
            # In a thread: parsing the page would hold up the Fever API.
            links = await asyncio.to_thread(_page_icon_links, page.content, page.url)
    except FetchError as e:
        log.debug("site page unreadable", extra=fields(url=site_url, error=str(e)))
    # The page decides how many links it has and where they point: without a
    # limit, it could make ayame send any number of requests to any host.
    candidates = list(dict.fromkeys(links))[:MAX_ICON_LINKS]
    parts = urlsplit(site_url)
    candidates.append(f"{parts.scheme}://{parts.netloc}/favicon.ico")

    for url in dict.fromkeys(candidates):
        try:
            result = await fetcher.fetch(url, max_bytes=max_bytes)
        except FetchError as e:
            log.debug("favicon unreadable", extra=fields(url=url, error=str(e)))
            continue
        mime = sniff_image_type(result.content, result.content_type)
        if mime:
            return mime, result.content
    return None
