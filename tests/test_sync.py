from ayame.sync import SourceFeed, apply_opml, sync_config
from tests.conftest import make_config

OPML_URL = "https://o.example/list.opml"
OPML2_URL = "https://o2.example/list.opml"


def feeds(conn):
    return {
        r["url"]: r["directory"]
        for r in conn.execute(
            "SELECT f.url, d.name AS directory FROM feeds f LEFT JOIN directories d ON d.id = f.directory_id"
        )
    }


def test_yaml_add_and_remove(conn):
    sync_config(
        conn,
        make_config(
            directories={"A": ["https://a.example/feed"]},
            ungrouped=["https://b.example/feed"],
        ),
    )
    assert feeds(conn) == {
        "https://a.example/feed": "A",
        "https://b.example/feed": None,
    }

    sync_config(conn, make_config(ungrouped=["https://b.example/feed"]))
    assert feeds(conn) == {"https://b.example/feed": None}
    assert conn.execute("SELECT COUNT(*) FROM directories").fetchone()[0] == 0


def test_yaml_url_change_keeps_feed_identity(conn):
    sync_config(conn, make_config(ungrouped=["http://b.example/feed"]))
    feed_id = conn.execute("SELECT id FROM feeds").fetchone()[0]
    sync_config(conn, make_config(ungrouped=["https://b.example/feed"]))
    row = conn.execute("SELECT id, url FROM feeds").fetchone()
    assert (row["id"], row["url"]) == (feed_id, "https://b.example/feed")


def test_stored_keys_follow_a_change_of_url_key(conn):
    # As stored before an empty path became the same as "/".
    sync_config(conn, make_config(ungrouped=["https://b.example/"]))
    feed_id = conn.execute("SELECT id FROM feeds").fetchone()[0]
    conn.execute("UPDATE feeds SET url = 'https://b.example', url_key = 'b.example'")
    conn.execute("UPDATE feed_sources SET url = 'https://b.example'")
    add_item(conn, "https://b.example", "kept", False)

    sync_config(conn, make_config(ungrouped=["https://b.example"]))
    row = conn.execute("SELECT id, url_key FROM feeds").fetchone()
    assert (row["id"], row["url_key"]) == (feed_id, "b.example/")
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1


def test_feed_whose_new_key_is_taken_is_deleted(conn):
    # Subscribed twice before the two URLs became the same feed.
    sync_config(
        conn, make_config(ungrouped=["https://b.example/", "https://c.example/"])
    )
    ids = {r["url"]: r["id"] for r in conn.execute("SELECT id, url FROM feeds")}
    kept, old = ids["https://b.example/"], ids["https://c.example/"]
    conn.execute(
        "UPDATE feeds SET url = 'https://b.example', url_key = 'b.example' WHERE id = ?",
        (old,),
    )
    conn.execute(
        "UPDATE feed_sources SET url = 'https://b.example' WHERE feed_id = ?", (old,)
    )
    add_item(conn, "https://b.example", "plain", False)
    add_item(conn, "https://b.example", "starred", True)

    sync_config(conn, make_config(ungrouped=["https://b.example/"]))
    assert [
        r["id"] for r in conn.execute("SELECT id FROM feeds WHERE is_virtual = 0")
    ] == [kept]
    # Its starred item goes to the archive feed, as for any deleted feed.
    rows = conn.execute(
        "SELECT title FROM items WHERE feed_id = ?", (archive_feed(conn)["id"],)
    ).fetchall()
    assert [r["title"] for r in rows] == ["https://b.example starred"]
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1


def test_dynamic_opml_mirror(conn):
    config = make_config(directories={"Mingei": [{"opml": OPML_URL}]})
    sync_config(conn, config)
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [
            SourceFeed("https://x.example/feed", "X", None),
            SourceFeed("https://y.example/feed", None, None),
        ],
        "archived",
    )
    assert feeds(conn) == {
        "https://x.example/feed": "Mingei",
        "https://y.example/feed": "Mingei",
    }

    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [SourceFeed("https://y.example/feed", None, None)],
        "archived",
    )
    assert feeds(conn) == {"https://y.example/feed": "Mingei"}


def test_apply_empty_list_removes_all_feeds_of_the_opml(conn):
    # The "OPML came back empty" guard lives in the crawler, before exclude.
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [SourceFeed("https://x.example/feed", None, None)],
        "archived",
    )
    apply_opml(conn, OPML_URL, 1, "Mingei", [], "archived")
    assert feeds(conn) == {}


def test_apply_leaves_out_excluded_feeds(conn):
    fetched = [
        SourceFeed("https://x.example/feed", None, None),
        SourceFeed("https://y.example/feed", None, None),
    ]
    apply_opml(conn, OPML_URL, 1, "Mingei", fetched, "archived")
    assert len(feeds(conn)) == 2
    # Compared by url_key: the scheme and the case of the host do not matter.
    opml = make_config(
        ungrouped=[{"opml": OPML_URL, "exclude": ["http://X.example/feed"]}]
    ).dynamic_opml[0]
    apply_opml(
        conn, OPML_URL, 1, "Mingei", fetched, "archived", excluded=opml.excluded_keys()
    )
    assert feeds(conn) == {"https://y.example/feed": "Mingei"}


def test_exclude_applies_at_startup(conn):
    opml_cfg = {"opml": OPML_URL}
    sync_config(conn, make_config(directories={"Mingei": [opml_cfg]}))
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [
            SourceFeed("https://x.example/feed", None, None),
            SourceFeed("https://y.example/feed", None, None),
        ],
        "archived",
    )
    # Excluding with another scheme still matches, like any other URL comparison.
    sync_config(
        conn,
        make_config(
            directories={"Mingei": [{**opml_cfg, "exclude": ["http://X.example/feed"]}]}
        ),
    )
    assert feeds(conn) == {"https://y.example/feed": "Mingei"}


def test_yaml_wins_over_exclude(conn):
    opml_cfg = {"opml": OPML_URL, "exclude": ["https://x.example/feed"]}
    sync_config(
        conn,
        make_config(
            directories={"Mingei": [opml_cfg]}, ungrouped=["https://x.example/feed"]
        ),
    )
    assert feeds(conn) == {"https://x.example/feed": None}


def test_yaml_wins_and_keeps_feed(conn):
    config = make_config(
        directories={
            "Mine": ["https://x.example/feed"],
            "Mingei": [{"opml": OPML_URL}],
        }
    )
    sync_config(conn, config)
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [
            SourceFeed("http://X.example/feed", None, None),
            SourceFeed("https://z.example/feed", None, None),
        ],
        "archived",
    )
    assert feeds(conn) == {
        "https://x.example/feed": "Mine",
        "https://z.example/feed": "Mingei",
    }

    # Gone from the OPML, but still in YAML: kept.
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [SourceFeed("https://z.example/feed", None, None)],
        "archived",
    )
    assert feeds(conn) == {
        "https://x.example/feed": "Mine",
        "https://z.example/feed": "Mingei",
    }


def test_opml_and_own_feeds_share_a_directory(conn):
    sync_config(
        conn,
        make_config(
            directories={"Mingei": [{"opml": OPML_URL}, "https://mine.example/feed"]}
        ),
    )
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [
            SourceFeed("https://x.example/feed", None, None),
            SourceFeed("https://mine.example/feed", None, None),
        ],
        "archived",
    )
    assert [r["name"] for r in conn.execute("SELECT name FROM directories")] == [
        "Mingei"
    ]
    assert feeds(conn) == {
        "https://mine.example/feed": "Mingei",
        "https://x.example/feed": "Mingei",
    }

    # The feed written by hand stays when it leaves the OPML.
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [SourceFeed("https://x.example/feed", None, None)],
        "archived",
    )
    assert feeds(conn) == {
        "https://mine.example/feed": "Mingei",
        "https://x.example/feed": "Mingei",
    }


def test_opml_only_feed_falls_back_when_yaml_removed(conn):
    sync_config(
        conn,
        make_config(
            ungrouped=["https://x.example/feed"],
            directories={"M": [{"opml": OPML_URL}]},
        ),
    )
    apply_opml(
        conn,
        OPML_URL,
        1,
        "M",
        [SourceFeed("http://x.example/feed", None, None)],
        "archived",
    )
    assert feeds(conn) == {"https://x.example/feed": None}

    sync_config(conn, make_config(directories={"M": [{"opml": OPML_URL}]}))
    assert feeds(conn) == {"http://x.example/feed": "M"}


def test_earlier_opml_wins(conn):
    config = make_config(
        directories={
            "First": [{"opml": OPML_URL}],
            "Second": [{"opml": OPML2_URL}],
        }
    )
    sync_config(conn, config)
    apply_opml(
        conn,
        OPML2_URL,
        2,
        "Second",
        [SourceFeed("https://x.example/feed", None, None)],
        "archived",
    )
    assert feeds(conn) == {"https://x.example/feed": "Second"}
    apply_opml(
        conn,
        OPML_URL,
        1,
        "First",
        [SourceFeed("https://x.example/feed", None, None)],
        "archived",
    )
    assert feeds(conn) == {"https://x.example/feed": "First"}


def test_opml_removed_from_config_deletes_its_feeds(conn):
    sync_config(
        conn,
        make_config(ungrouped=["https://keep.example/feed", {"opml": OPML_URL}]),
    )
    apply_opml(
        conn,
        OPML_URL,
        1,
        None,
        [
            SourceFeed("https://keep.example/feed", None, None),
            SourceFeed("https://x.example/feed", None, None),
        ],
        "archived",
    )
    feed_id = conn.execute(
        "SELECT id FROM feeds WHERE url = 'https://x.example/feed'"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO items (feed_id, dedup_key, published_at, fetched_at, last_seen_seq) VALUES (?, 'k', 0, 0, 0)",
        (feed_id,),
    )

    sync_config(conn, make_config(ungrouped=["https://keep.example/feed"]))
    assert feeds(conn) == {"https://keep.example/feed": None}
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0


def test_opml_directory_change_in_config(conn):
    sync_config(conn, make_config(directories={"Old": [{"opml": OPML_URL}]}))
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Old",
        [SourceFeed("https://x.example/feed", None, None)],
        "archived",
    )
    sync_config(conn, make_config(directories={"New": [{"opml": OPML_URL}]}))
    assert feeds(conn) == {"https://x.example/feed": "New"}


# --- starred items of deleted feeds ------------------------------------------


def add_item(conn, url, key, saved):
    feed_id = conn.execute("SELECT id FROM feeds WHERE url = ?", (url,)).fetchone()[0]
    conn.execute(
        "INSERT INTO items (feed_id, dedup_key, title, published_at, fetched_at, last_seen_seq, is_saved) "
        "VALUES (?, ?, ?, 0, 0, 1, ?)",
        (feed_id, key, f"{url} {key}", int(saved)),
    )


def archive_feed(conn):
    return conn.execute("SELECT * FROM feeds WHERE is_virtual = 1").fetchone()


def test_starred_items_move_to_archive_feed(conn):
    sync_config(
        conn,
        make_config(ungrouped=["https://a.example/feed", "https://b.example/feed"]),
    )
    add_item(conn, "https://a.example/feed", "same-key", saved=True)
    add_item(conn, "https://a.example/feed", "plain", saved=False)
    add_item(conn, "https://b.example/feed", "same-key", saved=True)
    assert archive_feed(conn) is None

    # Both feeds go away; their starred items share a dedup key but must not collide.
    sync_config(conn, make_config(archive={"feed_title": "Starred"}))
    feed = archive_feed(conn)
    assert feed["config_title"] == "Starred"
    assert feed["directory_id"] is None
    titles = sorted(
        r["title"]
        for r in conn.execute(
            "SELECT title FROM items WHERE feed_id = ?", (feed["id"],)
        )
    )
    assert titles == [
        "https://a.example/feed same-key",
        "https://b.example/feed same-key",
    ]
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2

    # The archive feed has no source but survives every sync, and its title follows the config.
    sync_config(conn, make_config())
    assert archive_feed(conn)["config_title"] == "archived"
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2


def test_starred_items_move_when_gone_from_opml(conn):
    sync_config(conn, make_config(directories={"Mingei": [{"opml": OPML_URL}]}))
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [SourceFeed("https://x.example/feed", None, None)],
        "archived",
    )
    add_item(conn, "https://x.example/feed", "k", saved=True)
    apply_opml(
        conn,
        OPML_URL,
        1,
        "Mingei",
        [SourceFeed("https://y.example/feed", None, None)],
        "archived",
    )
    feed = archive_feed(conn)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM items WHERE feed_id = ?", (feed["id"],)
        ).fetchone()[0]
        == 1
    )
    assert "https://x.example/feed" not in feeds(conn)


def test_no_archive_feed_without_starred_items(conn):
    sync_config(conn, make_config(ungrouped=["https://a.example/feed"]))
    add_item(conn, "https://a.example/feed", "k", saved=False)
    sync_config(conn, make_config())
    assert archive_feed(conn) is None
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
