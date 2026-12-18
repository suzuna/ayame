"""Limits on what the other side makes ayame do.

Reading a body up to a size limit: used for what the fetcher receives and for
what the Fever API is sent. In both cases the other side decides how much it
sends. And parsing what was fetched, up to a time limit.
"""

import asyncio
from collections.abc import AsyncIterable, Callable

# The longest a feed, an OPML or a site page may take to parse. Far more than
# any of them needs at max_response_bytes.
PARSE_TIMEOUT_SECONDS = 120.0


class TooLarge(Exception):
    pass


class TooSlow(Exception):
    pass


async def parse_in_thread[T](function: Callable[..., T], *args: object) -> T:
    """Call a parser in a thread: it is CPU-bound, and would hold up the Fever API.

    Raises TooSlow after PARSE_TIMEOUT_SECONDS. A thread cannot be stopped: it
    runs on, but the caller is free again, and gives back the slots it holds.
    Otherwise one input that takes forever would stop this crawl and, as a crawl
    does not start while another is running, every later one.
    """
    timeout = PARSE_TIMEOUT_SECONDS
    try:
        async with asyncio.timeout(timeout):
            return await asyncio.to_thread(function, *args)
    except TimeoutError as e:
        raise TooSlow(f"not parsed in {timeout:g} seconds") from e


def is_ascii_digits(value: str) -> bool:
    """True if `value` is one or more of 0-9.

    str.isdigit() alone also accepts "²" and "１", which int() and float()
    either refuse or read as another number.
    """
    return value.isascii() and value.isdigit()


def declares_more_than(content_length: str | None, limit: int) -> bool:
    """True if a Content-Length header announces more than `limit` bytes."""
    declared = content_length or ""
    if not is_ascii_digits(declared):
        return False
    # More than 19 digits does not fit in 64 bits (and int() refuses huge ones).
    return len(declared) > 19 or int(declared) > limit


async def read_limited(
    chunks: AsyncIterable[bytes], limit: int, truncate: bool = False
) -> bytes:
    """Join the chunks, which must not add up to more than `limit` bytes.

    The bytes are counted even when the length was declared: a chunked body
    declares none, and a declared one may be wrong. More than `limit` bytes
    raise TooLarge. With truncate, reading stops at the limit instead and the
    first `limit` bytes are returned.
    """
    parts: list[bytes] = []
    size = 0
    async for chunk in chunks:
        room = limit - size
        size += len(chunk)
        if truncate and len(chunk) >= room:
            parts.append(chunk[:room])
            break
        if size > limit:
            raise TooLarge
        parts.append(chunk)
    return b"".join(parts)
