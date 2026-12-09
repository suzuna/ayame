"""Finding and fetching favicons."""

import logging
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ayame.fetcher import Fetcher, FetchError
from ayame.logutil import fields

log = logging.getLogger(__name__)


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
    parser = _IconLinkParser()
    try:
        parser.feed(html)
    except Exception:  # broken HTML should not stop the fallback
        pass
    return [urljoin(base_url, href) for href in parser.hrefs]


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
        if mime.startswith("image/") and data:
            return mime
    return None


async def fetch_favicon(
    fetcher: Fetcher, site_url: str, max_bytes: int
) -> tuple[str, bytes] | None:
    """Icons larger than max_bytes are skipped: clients download every icon at once."""
    candidates: list[str] = []
    try:
        page = await fetcher.fetch(site_url)
        text = page.content.decode("utf-8", errors="replace")
        candidates.extend(find_icon_links(text, page.url))
    except FetchError as e:
        log.debug("site page unreadable", extra=fields(url=site_url, error=str(e)))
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
