"""OPML parsing, YAML conversion and export."""

import re
import sqlite3
import xml.etree.ElementTree as ET
from dataclasses import dataclass

import yaml

from ayame.urlkey import is_http_url, url_key


class OpmlError(Exception):
    pass


# Folders inside folders. Readers nest a few levels at most.
MAX_DEPTH = 50


@dataclass(frozen=True)
class OpmlFeed:
    url: str
    title: str | None
    folders: tuple[str, ...]

    @property
    def directory(self) -> str | None:
        # Fever groups cannot be nested, so nested folders become one directory.
        return "/".join(self.folders) if self.folders else None


def _attr(el: ET.Element, name: str) -> str | None:
    lowered = name.lower()
    for key, value in el.attrib.items():
        if key.lower() == lowered:
            return value
    return None


_DECLARED_ENCODING = re.compile(
    rb"""<\?xml[^>]*?\sencoding\s*=\s*["']([A-Za-z][A-Za-z0-9._-]*)["']"""
)


def _decode(data: bytes) -> str:
    """The text of an OPML in an encoding the XML parser does not read itself."""
    declared = _DECLARED_ENCODING.match(data)
    if declared is None:
        raise OpmlError("invalid OPML: unknown encoding")
    name = declared[1].decode("ascii")
    try:
        return data.decode(name)
    except (LookupError, ValueError) as e:  # ValueError: a UnicodeDecodeError
        raise OpmlError(f"invalid OPML: cannot be read as {name}: {e}") from e


def _parse_xml(data: bytes) -> ET.Element:
    try:
        try:
            return ET.fromstring(data)
        except ValueError, LookupError:
            # expat reads no multi-byte encoding (Shift_JIS, EUC-JP: a
            # ValueError), and Python may not know the declared one at all (a
            # LookupError). Given a str, it does not look at the declaration.
            return ET.fromstring(_decode(data))
    except (ET.ParseError, ValueError, LookupError) as e:
        raise OpmlError(f"invalid OPML: {e}") from e


def parse_opml(data: bytes) -> list[OpmlFeed]:
    root = _parse_xml(data)
    if root.tag.lower() != "opml":
        raise OpmlError(f"invalid OPML: root element is <{root.tag}>")
    body = next((c for c in root if c.tag.lower() == "body"), None)
    if body is None:
        raise OpmlError("invalid OPML: no <body>")

    result: list[OpmlFeed] = []

    def walk(el: ET.Element, folders: tuple[str, ...], depth: int) -> None:
        # A limit, not a loop instead of the recursion: `folders` grows with the
        # depth, so thousands of levels would also take memory by their square.
        if depth > MAX_DEPTH:
            raise OpmlError(
                f"invalid OPML: outlines are nested more than {MAX_DEPTH} deep"
            )
        for child in el:
            if child.tag.lower() != "outline":
                continue
            xml_url = _attr(child, "xmlUrl")
            name = _attr(child, "title") or _attr(child, "text")
            if xml_url:
                xml_url = xml_url.strip()
                if is_http_url(xml_url):
                    result.append(
                        OpmlFeed(url=xml_url, title=name or None, folders=folders)
                    )
            else:
                folder = (name or "").strip()
                walk(child, folders + (folder,) if folder else folders, depth + 1)

    walk(body, (), 0)
    return result


def dedupe(feeds: list[OpmlFeed]) -> tuple[list[OpmlFeed], list[OpmlFeed]]:
    """Keep the first occurrence of each feed. Returns (kept, dropped)."""
    seen: set[str] = set()
    kept: list[OpmlFeed] = []
    dropped: list[OpmlFeed] = []
    for feed in feeds:
        key = url_key(feed.url)
        if key in seen:
            dropped.append(feed)
        else:
            seen.add(key)
            kept.append(feed)
    return kept, dropped


def to_yaml_fragment(feeds: list[OpmlFeed], titles: bool = True) -> str:
    """Without titles, each feed is written as its URL and gets the feed's own title."""
    directories: dict[str, list[dict | str]] = {}
    plain: list[dict | str] = []
    for feed in feeds:
        entry: dict | str
        if titles:
            entry = {"url": feed.url}
            if feed.title:
                entry["title"] = feed.title
        else:
            entry = feed.url
        if feed.directory:
            directories.setdefault(feed.directory, []).append(entry)
        else:
            plain.append(entry)
    doc: dict = {}
    if directories:
        doc["directories"] = directories
    if plain:
        doc["feeds"] = plain
    if not doc:
        return ""
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, width=1000)


def export_opml(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        """
        SELECT f.url, COALESCE(f.config_title, f.feed_title, f.url) AS title,
               f.site_url, d.name AS directory
        FROM feeds f LEFT JOIN directories d ON d.id = f.directory_id
        WHERE f.is_virtual = 0
        ORDER BY d.name IS NOT NULL, d.name, title
        """
    ).fetchall()

    root = ET.Element("opml", version="2.0")
    head = ET.SubElement(root, "head")
    ET.SubElement(head, "title").text = "ayame subscriptions"
    body = ET.SubElement(root, "body")
    folders: dict[str, ET.Element] = {}
    for row in rows:
        parent = body
        if row["directory"] is not None:
            parent = folders.get(row["directory"])
            if parent is None:
                parent = ET.SubElement(
                    body, "outline", text=row["directory"], title=row["directory"]
                )
                folders[row["directory"]] = parent
        attrs = {
            "type": "rss",
            "text": row["title"],
            "title": row["title"],
            "xmlUrl": row["url"],
        }
        if row["site_url"]:
            attrs["htmlUrl"] = row["site_url"]
        ET.SubElement(parent, "outline", attrs)
    ET.indent(root)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        + ET.tostring(root, encoding="unicode")
        + "\n"
    )
