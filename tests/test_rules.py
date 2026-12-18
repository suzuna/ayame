import sqlite3

from ayame.rules import (
    RuleSet,
    normalize,
    recompute_hidden,
    recompute_hidden_items,
    unmatched_scopes,
)
from ayame.sync import sync_config
from tests.conftest import make_config

A = "https://a.example/feed"
B = "https://b.example/feed"


def rule(action="hide", scope="all", match=None):
    return {
        "action": action,
        "scope": scope,
        "match": {"title": ["PR"]} if match is None else match,
    }


def rules(*raw):
    return RuleSet(make_config(rules=list(raw)).rules)


def test_normalize_folds_width_and_case():
    assert normalize("ＡＩ") == normalize("ai")
    assert normalize("ﾆｭｰｽ") == normalize("ニュース")
    assert normalize("ニュース") != normalize("にゅーす")


def test_contains_on_selected_fields():
    m = rules(
        rule(match={"title": ["ＰＲ", "広告"]}),
        rule(action="read", match={"url": ["/flash/"]}),
    ).for_feed("a.example/feed", None)
    assert m.should_hide("【pr】新製品", "https://x/")
    assert m.should_hide("記事広告です", None)
    assert not m.should_hide("普通の記事", "https://x/pr/")
    assert m.should_read(None, "https://x/FLASH/1")
    assert not m.should_read("/flash/", "https://x/")


def test_scope():
    rs = rules(
        rule(scope={"directory": "News"}, match={"title": ["dir"]}),
        rule(scope={"feed": "http://A.example/feed"}, match={"title": ["feed"]}),
        rule(scope="all", match={"title": ["all"]}),
    )
    in_news = rs.for_feed("b.example/feed", "News")
    feed_a = rs.for_feed("a.example/feed", None)
    other = rs.for_feed("c.example/feed", "Tech")
    assert in_news.should_hide("dir", None) and not feed_a.should_hide("dir", None)
    assert feed_a.should_hide("feed", None) and not in_news.should_hide("feed", None)
    assert all(m.should_hide("all", None) for m in (in_news, feed_a, other))
    assert not other.should_hide("dir feed", None)


def test_keywords_apply_only_to_their_own_field():
    m = rules(
        rule(match={"title": ["PR"], "url": ["/sponsored/"]}),
    ).for_feed("a.example/feed", None)
    assert m.should_hide("PR", "https://x/")
    assert m.should_hide("plain", "https://x/sponsored/1")
    assert not m.should_hide("plain", "https://x/pr/1")
    assert not m.should_hide("/sponsored/", "https://x/")


def test_match_all():
    m = rules(rule(action="read", match="all")).for_feed("a.example/feed", None)
    assert m.should_read("anything", "https://x/")
    assert m.should_read(None, None)
    assert not m.should_hide("anything", "https://x/")


def test_scope_with_several_directories():
    rs = rules(rule(scope={"directory": ["News", "Web News"]}))
    assert rs.for_feed("a.example/feed", "News").should_hide("PR", None)
    assert rs.for_feed("b.example/feed", "Web News").should_hide("PR", None)
    assert not rs.for_feed("c.example/feed", "Tech").should_hide("PR", None)
    assert not rs.for_feed("d.example/feed", None).should_hide("PR", None)


def setup_db(conn: sqlite3.Connection, **raw) -> dict[str, int]:
    config = make_config(directories={"News": [A]}, ungrouped=[B], **raw)
    sync_config(conn, config)
    ids = {r["url"]: r["id"] for r in conn.execute("SELECT id, url FROM feeds")}
    for n, (feed, title, saved) in enumerate(
        [(A, "PR a", 0), (A, "plain", 0), (B, "PR b", 0), (A, "PR saved", 1)]
    ):
        conn.execute(
            "INSERT INTO items (feed_id, dedup_key, title, url, published_at, fetched_at, is_saved, last_seen_seq) "
            "VALUES (?, ?, ?, 'https://x/', 0, 0, ?, 1)",
            (ids[feed], f"k{n}", title, saved),
        )
    return ids


def hidden(conn):
    return {
        r["title"] for r in conn.execute("SELECT title FROM items WHERE is_hidden = 1")
    }


def test_recompute_hidden(conn):
    setup_db(conn)
    assert recompute_hidden(conn, rules(rule(scope={"directory": "News"}))) == 1
    assert hidden(conn) == {"PR a"}  # starred items are never hidden

    assert recompute_hidden(conn, rules(rule())) == 1
    assert hidden(conn) == {"PR a", "PR b"}

    # Removing the rule shows the items again, without touching read state.
    conn.execute("UPDATE items SET is_read = 1 WHERE title = 'PR a'")
    assert recompute_hidden(conn, rules()) == 2
    assert hidden(conn) == set()
    assert (
        conn.execute("SELECT is_read FROM items WHERE title = 'PR a'").fetchone()[0]
        == 1
    )

    # Unstarring hides the item at the next recompute.
    conn.execute("UPDATE items SET is_saved = 0 WHERE title = 'PR saved'")
    recompute_hidden(conn, rules(rule(scope={"directory": "News"})))
    assert hidden(conn) == {"PR a", "PR saved"}


def test_recompute_hidden_of_some_feeds_or_items(conn):
    ids = setup_db(conn)
    assert recompute_hidden(conn, rules(rule()), [ids[B]]) == 1
    assert hidden(conn) == {"PR b"}
    item = conn.execute("SELECT id FROM items WHERE title = 'PR a'").fetchone()["id"]
    assert recompute_hidden_items(conn, rules(rule()), [item]) == 1
    assert hidden(conn) == {"PR a", "PR b"}

    # Without hide rules, only the items of these feeds are shown again.
    assert recompute_hidden(conn, rules(), [ids[A]]) == 1
    assert hidden(conn) == {"PR b"}
    assert recompute_hidden(conn, rules(), []) == 0
    assert recompute_hidden(conn, rules(rule()), []) == 0
    assert hidden(conn) == {"PR b"}


def test_recompute_hidden_without_hide_rules_reads_no_item(conn):
    setup_db(conn)
    recompute_hidden(conn, rules(rule()))
    assert hidden(conn) == {"PR a", "PR b"}

    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    # A read rule hides nothing: the items are shown again without a look at them.
    assert recompute_hidden(conn, rules(rule(action="read"))) == 2
    conn.set_trace_callback(None)
    assert statements == ["UPDATE items SET is_hidden = 0 WHERE is_hidden = 1"]
    assert hidden(conn) == set()
    assert recompute_hidden(conn, rules()) == 0


def test_recompute_hidden_with_many_items(conn):
    ids = setup_db(conn)
    conn.executemany(
        "INSERT INTO items (feed_id, dedup_key, title, url, published_at, fetched_at, last_seen_seq) "
        "VALUES (?, ?, ?, 'https://x/', 0, 0, 1)",
        [(ids[B], f"many{n}", "PR" if n % 100 == 0 else "plain") for n in range(5000)],
    )
    assert recompute_hidden(conn, rules(rule())) == 2 + 50
    count = conn.execute("SELECT COUNT(*) FROM items WHERE is_hidden = 1").fetchone()
    assert count[0] == 2 + 50
    assert recompute_hidden(conn, rules(rule())) == 0
    assert not conn.in_transaction


def test_unmatched_scopes(conn):
    setup_db(conn)
    rs = rules(
        rule(scope={"directory": "News"}),
        rule(scope={"directory": "Nwes"}),
        rule(scope={"directory": ["News", "Tech", "Nwes"]}),
        rule(scope={"feed": "https://B.example/feed"}),
        rule(scope={"feed": "https://c.example/feed"}),
        rule(),
    )
    # Only the directories not subscribed are reported.
    assert [(s.directories, s.feed) for s in unmatched_scopes(conn, rs)] == [
        (("Nwes",), None),
        (("Tech", "Nwes"), None),
        (None, "https://c.example/feed"),
    ]
