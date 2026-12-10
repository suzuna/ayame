import xml.etree.ElementTree as ET
from datetime import UTC, datetime

import pytest

import ayame.parser
from ayame.parser import (
    FeedParseError,
    decide_date,
    dedup_key,
    is_initially_read,
    parse_feed,
)
from tests.conftest import DAY, NOW, SITEMAP, URN, XHTML, atom, opml, rss


def test_decide_date():
    assert decide_date(None, NOW, 24) == NOW
    assert decide_date(NOW - 100, NOW, 24) == NOW - 100
    assert decide_date(NOW + 9 * 3600, NOW, 24) == NOW + 9 * 3600
    assert decide_date(NOW + 25 * 3600, NOW, 24) == NOW
    assert decide_date(NOW + 1, NOW, 0) == NOW


def test_is_initially_read():
    assert not is_initially_read(NOW - 30 * DAY, NOW, None)
    assert is_initially_read(NOW, NOW, 0)
    assert is_initially_read(NOW - 8 * DAY, NOW, 7)
    assert not is_initially_read(NOW - 6 * DAY, NOW, 7)


def test_dedup_key_fallbacks():
    data = rss(
        [
            {"title": "a", "guid": "g1", "link": "https://s.example/1"},
            {"title": "b", "link": "https://s.example/2"},
            {"title": "c", "body": "x"},
        ]
    )
    keys = [
        e.dedup_key for e in parse_feed(data, "https://s.example/feed", True).entries
    ]
    assert len(set(keys)) == 3
    again = rss([{"title": "a2", "guid": "g1", "link": "https://s.example/changed"}])
    assert (
        parse_feed(again, "https://s.example/feed", True).entries[0].dedup_key
        == keys[0]
    )


def test_sanitize_and_absolute_urls():
    data = rss(
        [{"title": "a", "guid": "g", "body": '<img src="/i.png"><script>x()</script>'}]
    )
    html = parse_feed(data, "https://s.example/feed", True).entries[0].html
    assert "<script" not in html
    assert 'src="https://s.example/i.png"' in html
    raw = parse_feed(data, "https://s.example/feed", False).entries[0].html
    assert "<script" in raw


ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Atom Feed</title>
  <link rel="self" href="https://s.example/atom.xml"/>
  <link rel="alternate" href="https://s.example/"/>
  <entry>
    <id>urn:uuid:1</id>
    <title>First</title>
    <link rel="alternate" href="/posts/1"/>
    <author><name>Alice</name></author>
    <published>2026-12-01T00:00:00Z</published>
    <updated>2026-12-02T00:00:00Z</updated>
    <content type="html">&lt;p&gt;Hello &lt;a href="/x"&gt;x&lt;/a&gt;&lt;/p&gt;</content>
  </entry>
  <entry>
    <id>urn:uuid:2</id>
    <title>Second</title>
    <updated>2026-12-03T12:00:00+09:00</updated>
    <summary>Only a summary</summary>
  </entry>
</feed>"""


def utc(*date) -> int:
    return int(datetime(*date, tzinfo=UTC).timestamp())


def test_atom():
    feed = parse_feed(ATOM, "https://s.example/atom.xml", True)
    assert (feed.title, feed.site_url) == ("Atom Feed", "https://s.example/")
    first, second = feed.entries
    assert (first.title, first.author) == ("First", "Alice")
    assert first.url == "https://s.example/posts/1"
    assert first.html == '<p>Hello <a href="https://s.example/x">x</a></p>'
    # The date it was published, not the one it was last updated.
    assert first.published == utc(2026, 12, 1)
    # It has no link, and its id is not a URL that opens.
    assert (second.url, second.author, second.html) == ("", "", "Only a summary")
    assert second.published == utc(2026, 12, 3, 3)
    assert first.dedup_key != second.dedup_key


def rss_item(item: str) -> bytes:
    return (
        '<rss version="2.0"><channel><title>T</title>'
        f"<item><title>a</title>{item}</item></channel></rss>"
    ).encode()


@pytest.mark.parametrize(
    "data, url",
    [
        # feedparser gives an entry without a link its id as link.
        (atom(URN), ""),
        (atom("<id>tag:s.example,2026:2</id>"), ""),
        (atom(URN + '<link rel="self" href="https://s.example/e.xml"/>'), ""),
        (rss_item("<guid>urn:uuid:2</guid>"), ""),
        # An id that is a URL may well be the address of the entry.
        (atom("<id>https://s.example/posts/2</id>"), "https://s.example/posts/2"),
        (rss_item("<guid>https://s.example/p</guid>"), "https://s.example/p"),
        # A link of its own is kept, wherever it stands and whatever it is.
        (atom(URN + '<link href="https://s.example/p"/>'), "https://s.example/p"),
        (atom('<link href="https://s.example/p"/>' + URN), "https://s.example/p"),
        (atom(URN + '<link href="/p"/>'), "https://s.example/p"),
        (
            rss_item("<guid>urn:uuid:2</guid><link>magnet:?xt=urn:btih:abc</link>"),
            "magnet:?xt=urn:btih:abc",
        ),
        (atom(""), ""),
        (rss_item('<guid isPermaLink="false">12345</guid>'), ""),
    ],
)
def test_id_that_does_not_open_is_not_given_as_the_url(data, url):
    [entry] = parse_feed(data, "https://s.example/feed", True).entries
    assert entry.url == url


def test_dedup_key_does_not_depend_on_the_url_taken_from_the_id():
    # Or every such item would be stored again as a new one.
    keys = {
        parse_feed(data, "https://s.example/feed", True).entries[0].dedup_key
        for data in (atom(URN), atom(URN + '<link href="https://s.example/p"/>'))
    }
    assert keys == {dedup_key("urn:uuid:2", "", "a", "")}


# feedparser warns that it will stop reading `updated` as `published`. parse_feed
# asks for both, so it does not depend on that.
@pytest.mark.filterwarnings("ignore:To avoid breaking existing software")
def test_entry_without_a_date():
    data = rss(
        [
            {"title": "none", "guid": "1"},
            {"title": "unreadable", "guid": "2", "date": "the day before yesterday"},
        ]
    )
    feed = parse_feed(data, "https://s.example/feed", True)
    assert [e.published for e in feed.entries] == [None, None]


@pytest.mark.parametrize(
    "data, title",
    [
        # Cut off in the middle of the second item.
        (rss([{"title": "a", "guid": "1"}, {"title": "b", "guid": "2"}])[:-60], "a"),
        # An entity of HTML, which XML does not know.
        (rss([{"title": "a&nbsp;b", "guid": "1"}]), "a\xa0b"),
        # An element that is never closed.
        (rss([{"title": "a", "guid": "1"}]).replace(b"</channel>", b"<oops>"), "a"),
    ],
)
def test_broken_feed_whose_entries_can_be_read(data, title):
    with pytest.raises(ET.ParseError):
        ET.fromstring(data)  # not well-formed XML
    feed = parse_feed(data, "https://s.example/feed", True)
    assert feed.title == "Feed"
    assert feed.entries[0].title == title


@pytest.mark.parametrize(
    "data",
    [
        b"this is not a feed",
        b"<html><head></head><body><p>Not found</p></body></html>",
        b'{"version": "https://jsonfeed.org/version/1.1", "items": []}',
    ],
)
def test_not_a_feed(data):
    with pytest.raises(FeedParseError, match="not a feed"):
        parse_feed(data, "https://s.example/feed", True)


@pytest.mark.parametrize(
    "data, reason",
    [
        (b"", "empty response"),
        (XHTML, "neither RSS nor Atom"),
        (SITEMAP, "neither RSS nor Atom"),
        (opml('<outline text="X" xmlUrl="https://x.example/feed"/>'), "neither"),
    ],
)
@pytest.mark.parametrize("content_type", ["application/xml", "text/xml", None])
def test_nothing_wrong_with_it_but_not_a_feed(data, reason, content_type):
    # feedparser reports no error for these: an empty body, and well-formed XML
    # of another kind that is sent as XML.
    if content_type is None and data:
        reason = "no Content-type specified"  # which is an error for feedparser
    with pytest.raises(FeedParseError, match=f"not a feed: {reason}"):
        parse_feed(data, "https://s.example/feed", True, content_type)


@pytest.mark.parametrize(
    "data",
    [
        b'<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>',
        b'<feed xmlns="http://www.w3.org/2005/Atom"></feed>',
        b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"'
        b' xmlns="http://purl.org/rss/1.0/"><channel></channel></rdf:RDF>',
    ],
)
def test_feed_with_nothing_in_it_is_a_feed(data):
    feed = parse_feed(data, "https://s.example/feed", True, "application/xml")
    assert (feed.title, feed.site_url, feed.entries) == (None, None, [])


def test_entries_without_a_known_root_are_still_read():
    data = b"<channel><title>T</title><item><title>a</title></item></channel>"
    feed = parse_feed(data, "https://s.example/feed", True)
    assert (feed.title, [e.title for e in feed.entries]) == ("T", ["a"])


BAD_REFERENCES = ["&#xD800;", "&#55296;", "&#xD83D;&#xDE00;", "&#x110000;"]


@pytest.mark.parametrize("sanitize", [True, False])
@pytest.mark.parametrize("field", ["title", "guid", "body"])
@pytest.mark.parametrize("reference", BAD_REFERENCES)
def test_character_reference_to_no_character(reference, field, sanitize):
    # feedparser raises on these: a UnicodeEncodeError for a surrogate, a
    # ValueError beyond U+10FFFF.
    item = {"title": "a", "guid": "1", field: f"x{reference}y"}
    data = rss([item]).replace(b"<![CDATA[", b"").replace(b"]]>", b"")
    with pytest.raises(FeedParseError, match="cannot be parsed"):
        parse_feed(data, "https://s.example/feed", sanitize)


def test_body_that_is_a_file_path_is_not_opened(tmp_path):
    # feedparser opens what it is given as a file if it can, bytes too.
    path = tmp_path / "feed.xml"
    path.write_bytes(rss([{"title": "secret", "guid": "1"}]))
    with pytest.raises(FeedParseError, match="not a feed"):
        parse_feed(str(path).encode(), "https://s.example/feed", True)


def test_date_that_cannot_be_a_timestamp_is_no_date():
    # In UTC, this is in year 10000.
    late = "<id>urn:uuid:1</id><updated>9999-12-31T23:59:59-12:00</updated>"
    data = atom(late + "</entry><entry><id>urn:uuid:2</id><title>b</title>")
    first, second = parse_feed(data, "https://s.example/feed", True).entries
    assert first.published is None
    assert second.title == "b"


def test_only_the_first_entries_of_a_feed_are_read(monkeypatch):
    monkeypatch.setattr(ayame.parser, "MAX_ENTRIES", 3)
    data = rss([{"title": str(n), "guid": str(n)} for n in range(10)])
    feed = parse_feed(data, "https://s.example/feed", True)
    assert [e.title for e in feed.entries] == ["0", "1", "2"]
    assert (feed.entries_not_read, feed.entries_cut) == (7, 0)


@pytest.mark.parametrize(
    "body, html",
    [
        ("<p>12</p>", "<p>12</p>"),
        ("<p>123</p>", "<p>123"),
        # Not in the middle of a tag.
        ("<p>1</p><b>2</b>", "<p>1</p>"),
        ("<p>12345</p>", "<p>12345"),
        ("1234567890", "123456789"),
    ],
)
def test_long_html_is_cut(monkeypatch, body, html):
    monkeypatch.setattr(ayame.parser, "MAX_HTML_CHARS", 9)
    # No guid and no link: the key is made from the title and the HTML.
    data = rss([{"title": "a", "body": body}])
    feed = parse_feed(data, "https://s.example/feed", False)
    (entry,) = feed.entries
    assert entry.html == html
    assert (feed.entries_not_read, feed.entries_cut) == (0, int(html != body))
    assert entry.dedup_key == dedup_key(None, "", "a", body)
