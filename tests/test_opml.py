import xml.etree.ElementTree as ET

import pytest
import yaml

from ayame.config import parse_config
from ayame.opml import (
    MAX_DEPTH,
    OpmlError,
    OpmlFeed,
    dedupe,
    export_opml,
    parse_opml,
    to_yaml_fragment,
)
from ayame.sync import sync_config
from tests.conftest import make_config, opml

SAMPLE = opml(
    '<outline text="Tech">'
    '<outline text="Blog A" xmlUrl="https://a.example/feed"/>'
    '<outline text="Python"><outline title="Py" text="py" xmlUrl="https://p.example/rss"/></outline>'
    "</outline>",
    '<outline text="Blog D" xmlurl="https://d.example/feed"/>',
    '<outline text="Dup" xmlUrl="http://A.example/feed"/>',
    '<outline text="Bad" xmlUrl="javascript:alert(1)"/>',
)


def test_parse_nested_folders():
    feeds = parse_opml(SAMPLE)
    assert [(f.url, f.title, f.directory) for f in feeds] == [
        ("https://a.example/feed", "Blog A", "Tech"),
        ("https://p.example/rss", "Py", "Tech/Python"),
        ("https://d.example/feed", "Blog D", None),
        ("http://A.example/feed", "Dup", None),
    ]


def test_dedupe_keeps_first():
    kept, dropped = dedupe(parse_opml(SAMPLE))
    assert [f.url for f in dropped] == ["http://A.example/feed"]
    assert len(kept) == 3


def test_yaml_fragment_is_valid_config():
    kept, _ = dedupe(parse_opml(SAMPLE))
    fragment = yaml.safe_load(to_yaml_fragment(kept))
    assert fragment == {
        "directories": {
            "Tech": [{"url": "https://a.example/feed", "title": "Blog A"}],
            "Tech/Python": [{"url": "https://p.example/rss", "title": "Py"}],
        },
        "feeds": [{"url": "https://d.example/feed", "title": "Blog D"}],
    }
    config = parse_config(fragment)
    assert len(config.feeds) == 3


def test_yaml_fragment_without_titles():
    kept, _ = dedupe(parse_opml(SAMPLE))
    text = to_yaml_fragment(kept, titles=False)
    assert "url:" not in text and "title:" not in text
    fragment = yaml.safe_load(text)
    assert fragment == {
        "directories": {
            "Tech": ["https://a.example/feed"],
            "Tech/Python": ["https://p.example/rss"],
        },
        "feeds": ["https://d.example/feed"],
    }
    config = parse_config(fragment)
    assert [(f.url, f.title, f.directory) for f in config.feeds] == [
        ("https://a.example/feed", None, "Tech"),
        ("https://p.example/rss", None, "Tech/Python"),
        ("https://d.example/feed", None, None),
    ]


def test_yaml_fragment_without_titles_quotes_urls():
    feeds = [OpmlFeed(url="https://a.example/feed?a=1#b: c", title="A", folders=())]
    fragment = yaml.safe_load(to_yaml_fragment(feeds, titles=False))
    assert fragment == {"feeds": ["https://a.example/feed?a=1#b: c"]}


def test_cli_import_opml_no_titles(tmp_path, capsys):
    from ayame.cli import main

    path = tmp_path / "subscriptions.opml"
    path.write_bytes(SAMPLE)
    assert main(["import-opml", "--no-titles", str(path)]) == 0
    out = capsys.readouterr().out
    assert yaml.safe_load(out)["feeds"] == ["https://d.example/feed"]


@pytest.mark.parametrize("data", [b"not xml", b"<rss/>", b"<opml/>"])
def test_invalid_opml(data):
    with pytest.raises(OpmlError):
        parse_opml(data)


def encoded(encoding: str, declared: str | None = None) -> bytes:
    return (
        f'<?xml version="1.0" encoding="{declared or encoding}"?>'
        '<opml version="2.0"><body><outline text="技術">'
        '<outline text="ブログ" xmlUrl="https://a.example/feed"/>'
        "</outline></body></opml>"
    ).encode(encoding)


@pytest.mark.parametrize("encoding", ["Shift_JIS", "EUC-JP", "utf-8", "utf-16"])
def test_opml_in_another_encoding(encoding):
    # The XML parser reads no multi-byte encoding itself.
    (feed,) = parse_opml(encoded(encoding))
    assert (feed.url, feed.title, feed.directory) == (
        "https://a.example/feed",
        "ブログ",
        "技術",
    )


@pytest.mark.parametrize(
    "data",
    [
        encoded("utf-8", "no-such-encoding"),
        # Not what it declares.
        encoded("utf-8", "Shift_JIS"),
        encoded("Shift_JIS").replace(b"</opml>", b""),
    ],
)
def test_opml_in_an_encoding_that_cannot_be_read_is_invalid(data):
    with pytest.raises(OpmlError, match="invalid OPML"):
        parse_opml(data)


def nested(depth: int) -> bytes:
    return opml(
        '<outline text="d">' * depth
        + '<outline text="X" xmlUrl="https://x.example/feed"/>'
        + "</outline>" * depth
    )


def test_folders_nested_up_to_the_limit():
    [feed] = parse_opml(nested(MAX_DEPTH))
    assert feed.folders == ("d",) * MAX_DEPTH


@pytest.mark.parametrize("depth", [MAX_DEPTH + 1, 2000, 100_000])
def test_folders_nested_too_deeply_are_an_error(depth):
    # Used to end in a RecursionError.
    with pytest.raises(OpmlError, match=f"nested more than {MAX_DEPTH} deep"):
        parse_opml(nested(depth))


def test_cli_import_opml_reports_invalid_opml(tmp_path, capsys):
    from ayame.cli import main

    path = tmp_path / "subscriptions.opml"
    path.write_bytes(nested(2000))
    assert main(["import-opml", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("error: invalid OPML") and captured.out == ""


def test_export_roundtrip(conn):
    config = make_config(
        directories={"Tech": [{"url": "https://a.example/feed", "title": "A"}]},
        feeds=["https://d.example/feed"],
    )
    sync_config(conn, config)
    text = export_opml(conn)
    ET.fromstring(text.encode())
    feeds = parse_opml(text.encode())
    assert sorted((f.url, f.directory) for f in feeds) == [
        ("https://a.example/feed", "Tech"),
        ("https://d.example/feed", None),
    ]
