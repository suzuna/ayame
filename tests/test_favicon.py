import pytest

from ayame.favicon import find_icon_links, sniff_image_type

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
        (b"<html>Not found</html>", "text/html; charset=utf-8", None),
        (b"<html>Not found</html>", None, None),
        (b"", "image/png", None),
        (b"", None, None),
    ],
)
def test_sniff_image_type(data, content_type, expected):
    assert sniff_image_type(data, content_type) == expected
