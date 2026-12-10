"""Reading a body up to a size limit.

Used for what the fetcher receives and for what the Fever API is sent: in both
cases the other side decides how much it sends.
"""

from collections.abc import AsyncIterable


class TooLarge(Exception):
    pass


def declares_more_than(content_length: str | None, limit: int) -> bool:
    """True if a Content-Length header announces more than `limit` bytes."""
    declared = content_length or ""
    # ASCII digits only: str.isdigit() also accepts "²", which int() refuses.
    if not (declared.isascii() and declared.isdigit()):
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
