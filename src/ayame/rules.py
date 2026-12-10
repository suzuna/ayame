"""Keyword rules: mark items as read on arrival, or hide them from the Fever API.

A read rule applies only when an item is first stored, so an item the user marks
unread again stays unread. Hiding depends only on the rules, so it is computed
again for every item at startup and after every crawl: removing a rule shows
its items again. Starred items are never hidden.
"""

import sqlite3
import unicodedata
from dataclasses import dataclass

from ayame.config import Rule
from ayame.db import transaction
from ayame.urlkey import url_key


def normalize(text: str) -> str:
    """Fold full-width/half-width forms and case so they compare equal."""
    return unicodedata.normalize("NFKC", text).casefold()


@dataclass(frozen=True)
class _Condition:
    fields: tuple[str, ...]
    keywords: tuple[str, ...]  # normalized

    def matches(self, values: dict[str, str]) -> bool:
        return any(k in values[f] for f in self.fields for k in self.keywords)


class Matcher:
    """The rules that apply to one feed."""

    def __init__(self, rules: list[Rule]):
        self._read = [_condition(r) for r in rules if r.action == "read"]
        self._hide = [_condition(r) for r in rules if r.action == "hide"]

    def should_read(self, title: str | None, url: str | None) -> bool:
        return _any_match(self._read, title, url)

    def should_hide(self, title: str | None, url: str | None) -> bool:
        return _any_match(self._hide, title, url)


class RuleSet:
    def __init__(self, rules: tuple[Rule, ...]):
        self.rules = rules
        self._cache: dict[tuple[str, str | None], Matcher] = {}

    @property
    def has_hide_rules(self) -> bool:
        return any(r.action == "hide" for r in self.rules)

    def for_feed(self, feed_key: str, directory: str | None) -> Matcher:
        cache_key = (feed_key, directory)
        matcher = self._cache.get(cache_key)
        if matcher is None:
            matcher = Matcher(
                [r for r in self.rules if _in_scope(r, feed_key, directory)]
            )
            self._cache[cache_key] = matcher
        return matcher

    def for_feed_id(self, conn: sqlite3.Connection, feed_id: int) -> Matcher:
        row = conn.execute(
            """
            SELECT f.url_key, d.name AS directory
            FROM feeds f LEFT JOIN directories d ON d.id = f.directory_id
            WHERE f.id = ?
            """,
            (feed_id,),
        ).fetchone()
        if row is None:
            return Matcher([])
        return self.for_feed(row["url_key"], row["directory"])


def recompute_hidden(conn: sqlite3.Connection, rules: RuleSet) -> int:
    """Set is_hidden of every item from the rules. Returns how many changed."""
    if not rules.has_hide_rules:
        # Nothing can match: no item is read, however many there are.
        return conn.execute(
            "UPDATE items SET is_hidden = 0 WHERE is_hidden = 1"
        ).rowcount
    with transaction(conn):
        # Read one by one, not all into memory: the items are many, the changes few.
        rows = conn.execute(
            """
            SELECT i.id, i.title, i.url, i.is_saved, i.is_hidden,
                   f.url_key, d.name AS directory
            FROM items i
            JOIN feeds f ON f.id = i.feed_id
            LEFT JOIN directories d ON d.id = f.directory_id
            """
        )
        changes = []
        for r in rows:
            hidden = not r["is_saved"] and rules.for_feed(
                r["url_key"], r["directory"]
            ).should_hide(r["title"], r["url"])
            if hidden != bool(r["is_hidden"]):
                changes.append((int(hidden), r["id"]))
        conn.executemany("UPDATE items SET is_hidden = ? WHERE id = ?", changes)
    return len(changes)


def unmatched_scopes(conn: sqlite3.Connection, rules: RuleSet) -> list[Rule]:
    """Rules whose directory or feed is not subscribed, most likely a typo."""
    feed_keys = {r["url_key"] for r in conn.execute("SELECT url_key FROM feeds")}
    directories = {r["name"] for r in conn.execute("SELECT name FROM directories")}
    return [
        r
        for r in rules.rules
        if (r.directory is not None and r.directory not in directories)
        or (r.feed is not None and url_key(r.feed) not in feed_keys)
    ]


def _condition(rule: Rule) -> _Condition:
    return _Condition(rule.fields, tuple(normalize(k) for k in rule.keywords))


def _in_scope(rule: Rule, feed_key: str, directory: str | None) -> bool:
    if rule.directory is not None:
        return rule.directory == directory
    if rule.feed is not None:
        return url_key(rule.feed) == feed_key
    return True


def _any_match(
    conditions: list[_Condition], title: str | None, url: str | None
) -> bool:
    if not conditions:
        return False
    values = {"title": normalize(title or ""), "url": normalize(url or "")}
    return any(c.matches(values) for c in conditions)
