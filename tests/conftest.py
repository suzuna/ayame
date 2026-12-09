import sqlite3

import pytest

from ayame.config import AuthConfig, parse_config
from ayame.db import connect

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
