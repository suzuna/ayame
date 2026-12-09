"""Identity key for feed URLs.

Two URLs point to the same feed when they match after ignoring the scheme
and lowercasing the host. Port, path and query must match exactly, except
that an empty path is the same as "/" (RFC 3986, 6.2.3). A trailing slash
anywhere else is kept: "/feed" and "/feed/" may be different resources.
"""

from urllib.parse import urlsplit


def url_key(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    key = netloc + (parts.path or "/")
    if parts.query:
        key += "?" + parts.query
    return key


def is_http_url(url: str) -> bool:
    try:
        parts = urlsplit(url.strip())
        parts.port  # raises ValueError for a port that is not a number
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)
