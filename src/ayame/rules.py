"""Keyword rules: mark items as read on arrival, or hide them from the Fever API.

A read rule applies only when an item is first stored, so an item the user marks
unread again stays unread. Hiding depends on the rules, so it is computed again
for every item at startup: removing a rule shows its items again. It is also
decided when an item is stored, for the items of a feed that changed directory
in a crawl, and when an item is starred or unstarred. Starred items are never
hidden.
"""

import json
import sqlite3
import unicodedata
from collections.abc import Collection
from dataclasses import dataclass

from ayame.config import Rule
from ayame.db import IN_IDS, transaction
from ayame.urlkey import url_key


def normalize(text: str) -> str:
    """Fold full-width/half-width forms and case so they compare equal."""
    return unicodedata.normalize("NFKC", text).casefold()


@dataclass(frozen=True)
class _Condition:
    # None for every item, otherwise (field, normalized keywords) pairs.
    match: tuple[tuple[str, tuple[str, ...]], ...] | None

    def matches(self, values: dict[str, str]) -> bool:
        if self.match is None:
            return True
        return any(k in values[f] for f, keywords in self.match for k in keywords)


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


def recompute_hidden(
    conn: sqlite3.Connection,
    rules: RuleSet,
    feed_ids: Collection[int] | None = None,
) -> int:
    """Set is_hidden from the rules, of every item or only of the items of
    `feed_ids`. Returns how many changed."""
    if feed_ids is None:
        return _recompute(conn, rules, "", ())
    return _recompute(conn, rules, f"feed_id {IN_IDS}", (json.dumps(sorted(feed_ids)),))


def recompute_hidden_items(
    conn: sqlite3.Connection, rules: RuleSet, item_ids: Collection[int]
) -> int:
    """Set is_hidden from the rules of the items `item_ids` only. Returns how
    many changed."""
    return _recompute(conn, rules, f"id {IN_IDS}", (json.dumps(sorted(item_ids)),))


def _recompute(
    conn: sqlite3.Connection, rules: RuleSet, where: str, args: tuple
) -> int:
    """`where` is a condition on the columns of items, or "" for every item."""
    if not rules.has_hide_rules:
        # Nothing can match: no item is read, however many there are.
        sql = "UPDATE items SET is_hidden = 0 WHERE is_hidden = 1"
        return conn.execute(f"{sql} AND {where}" if where else sql, args).rowcount
    with transaction(conn):
        # Read one by one, not all into memory: the items are many, the changes few.
        rows = conn.execute(
            f"""
            SELECT i.id, i.title, i.url, i.is_saved, i.is_hidden,
                   f.url_key, d.name AS directory
            FROM items i
            JOIN feeds f ON f.id = i.feed_id
            LEFT JOIN directories d ON d.id = f.directory_id
            {"WHERE i." + where if where else ""}
            """,
            args,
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


@dataclass(frozen=True)
class UnmatchedScope:
    """A rule scope that is not subscribed, most likely a typo."""

    directories: tuple[str, ...] | None  # only the ones not subscribed
    feed: str | None


def unmatched_scopes(conn: sqlite3.Connection, rules: RuleSet) -> list[UnmatchedScope]:
    """The directories and feeds of rule scopes that are not subscribed."""
    feed_keys = {r["url_key"] for r in conn.execute("SELECT url_key FROM feeds")}
    subscribed = {r["name"] for r in conn.execute("SELECT name FROM directories")}
    unmatched = []
    for r in rules.rules:
        if r.directories is not None:
            missing = tuple(d for d in r.directories if d not in subscribed)
            if missing:
                unmatched.append(UnmatchedScope(missing, None))
        elif r.feed is not None and url_key(r.feed) not in feed_keys:
            unmatched.append(UnmatchedScope(None, r.feed))
    return unmatched


def _condition(rule: Rule) -> _Condition:
    if rule.match is None:
        return _Condition(None)
    return _Condition(
        tuple((f, tuple(normalize(k) for k in kws)) for f, kws in rule.match)
    )


def _in_scope(rule: Rule, feed_key: str, directory: str | None) -> bool:
    if rule.directories is not None:
        return directory in rule.directories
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
