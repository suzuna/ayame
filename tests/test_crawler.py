import asyncio
import logging
import sqlite3
import threading

import httpx
import pytest

import ayame.crawler
import ayame.favicon
import ayame.fetcher
import ayame.limits
import ayame.parser
from ayame.crawler import PARSE_CONCURRENCY
from ayame.db import get_meta
from ayame.favicon import find_icon_links
from ayame.opml import parse_opml
from ayame.parser import parse_feed
from ayame.sync import sync_config
from tests.conftest import (
    DAY,
    FEED,
    NOW,
    PNG,
    SITEMAP,
    URN,
    XHTML,
    Clock,
    Server,
    atom,
    hang,
    http_date,
    items,
    make_config,
    make_crawler,
    opml,
    rss,
    run,
)


def test_url_taken_from_the_id_is_removed_from_a_stored_item(conn):
    server = Server()
    server.routes[FEED] = atom(URN)
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    run(crawler.run())
    # As a version that kept the id as URL stored it.
    conn.execute("UPDATE items SET url = 'urn:uuid:2', is_read = 1")
    run(crawler.run())
    [item] = items(conn)
    assert (item["url"], item["is_read"]) == ("", 1)


@pytest.mark.parametrize(
    "body, content_type",
    [
        (b"", None),
        (b"", "application/rss+xml"),
        (XHTML, "application/xhtml+xml"),
        (SITEMAP, "application/xml"),
    ],
)
def test_response_that_is_not_a_feed_does_not_erase_the_feed(conn, body, content_type):
    # A server in trouble may answer 200 with nothing, or with an error page.
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}], title="Mine")
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    run(crawler.run())
    headers = {"ETag": '"error page"'}
    if content_type:
        headers["Content-Type"] = content_type
    server.routes[FEED] = lambda r: httpx.Response(200, content=body, headers=headers)
    run(crawler.run())
    row = conn.execute(
        "SELECT feed_title, site_url, etag, last_error, consecutive_failures, fetch_seq"
        " FROM feeds"
    ).fetchone()
    assert (row["feed_title"], row["site_url"]) == ("Mine", "https://site.example/")
    assert row["last_error"].startswith("not a feed")
    assert (row["etag"], row["consecutive_failures"], row["fetch_seq"]) == (None, 1, 1)
    assert [r["title"] for r in items(conn)] == ["a"]


def test_feed_with_a_bad_character_reference_fails_without_a_traceback(conn, caplog):
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = rss([{"title": "x&#xD800;y", "guid": "1"}])
    server.routes[other] = rss([{"title": "b", "guid": "1"}])
    crawler = make_crawler(
        conn, server, ungrouped=[FEED, other], favicon={"enabled": False}
    )
    assert run(crawler.run())
    errors = dict(conn.execute("SELECT url, last_error FROM feeds"))
    assert errors[FEED].startswith("cannot be parsed: UnicodeEncodeError")
    assert errors[other] is None
    assert "unexpected error" not in caplog.text
    assert [r["title"] for r in items(conn)] == ["b"]


def test_slow_feed_fails_and_later_crawls_run(conn):
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = hang
    server.routes[other] = rss([{"title": "b", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[FEED, other],
        crawl={"total_timeout_seconds": 0.05},
        favicon={"enabled": False},
    )
    assert run(crawler.run())
    errors = dict(conn.execute("SELECT url, last_error FROM feeds"))
    assert "no complete response" in errors[FEED]
    assert errors[other] is None
    assert len(items(conn)) == 1
    # The crawl ended, so the next one is not skipped as "still running".
    assert run(crawler.run())


@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
def test_validator_that_is_not_ascii_is_not_kept(conn, encoding):
    # httpx could not send it back: every later fetch would fail before the request.
    server = Server()
    modified = http_date(NOW)
    server.routes[FEED] = lambda r: httpx.Response(
        200,
        content=rss([{"title": "a", "guid": "1"}]),
        headers=[
            (b"ETag", '"café"'.encode(encoding)),
            (b"Last-Modified", modified.encode()),
        ],
    )
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    run(crawler.run())
    run(crawler.run())
    row = conn.execute(
        "SELECT etag, last_modified, last_error, fetch_seq FROM feeds"
    ).fetchone()
    assert tuple(row) == (None, modified, None, 2)
    assert "if-none-match" not in server.requests[1].headers
    assert server.requests[1].headers["if-modified-since"] == modified


def test_stored_validator_that_is_not_ascii_is_not_sent(conn):
    # A database written before validators were checked.
    server = Server()
    server.routes[FEED] = lambda r: httpx.Response(
        200, content=rss([{"title": "a", "guid": "1"}]), headers={"ETag": '"v2"'}
    )
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[FEED, {"opml": OPML_URL}],
        favicon={"enabled": False},
    )
    conn.execute("UPDATE feeds SET etag = ?, last_modified = ?", ('"café"', "火曜日"))
    conn.execute(
        "INSERT INTO opml_cache (url, etag, last_modified) VALUES (?, ?, ?)",
        (OPML_URL, '"café"', "火曜日"),
    )
    assert run(crawler.run())
    for request in server.requests:
        assert "if-none-match" not in request.headers
        assert "if-modified-since" not in request.headers
    row = conn.execute(
        "SELECT etag, last_modified, last_error FROM feeds WHERE url = ?", (FEED,)
    ).fetchone()
    assert tuple(row) == ('"v2"', None, None)
    cached = conn.execute("SELECT etag, last_modified FROM opml_cache").fetchone()
    assert tuple(cached) == (None, None)
    assert opml_feeds(conn) == [FEED, "https://x.example/feed"]


# --- crawler ----------------------------------------------------------------


def test_first_fetch_marks_old_items_read_and_dedups(conn):
    server = Server()
    server.routes[FEED] = rss(
        [
            {"title": "new", "guid": "1", "date": http_date(NOW - 1 * DAY)},
            {"title": "old", "guid": "2", "date": http_date(NOW - 30 * DAY)},
            {"title": "nodate", "guid": "3"},
            {"title": "future", "guid": "4", "date": http_date(NOW + 10 * DAY)},
        ]
    )
    crawler = make_crawler(conn, server, ungrouped=[FEED])
    run(crawler.run())
    rows = {r["title"]: r for r in items(conn)}
    assert rows["new"]["is_read"] == 0
    assert rows["old"]["is_read"] == 1
    assert rows["nodate"]["published_at"] == NOW and rows["nodate"]["is_read"] == 0
    assert rows["future"]["published_at"] == NOW

    # Second fetch: same items are updated, not duplicated; new old-dated items are unread.
    crawler.clock.now = NOW + 3600
    server.routes[FEED] = rss(
        [
            {"title": "new (edited)", "guid": "1", "date": http_date(NOW)},
            {"title": "late old", "guid": "5", "date": http_date(NOW - 60 * DAY)},
        ]
    )
    run(crawler.run())
    rows = items(conn)
    assert len(rows) == 5
    edited = next(r for r in rows if r["title"] == "new (edited)")
    assert edited["published_at"] == NOW - 1 * DAY
    late = next(r for r in rows if r["title"] == "late old")
    assert late["is_read"] == 0


def test_update_keeps_read_state(conn):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1", "date": http_date(NOW)}])
    crawler = make_crawler(conn, server, ungrouped=[FEED])
    run(crawler.run())
    conn.execute("UPDATE items SET is_read = 1")
    server.routes[FEED] = rss([{"title": "a2", "guid": "1", "date": http_date(NOW)}])
    run(crawler.run())
    assert items(conn)[0]["is_read"] == 1


def test_conditional_get(conn):
    server = Server()

    def handler(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200, content=rss([{"title": "a", "guid": "1"}]), headers={"ETag": '"v1"'}
        )

    server.routes[FEED] = handler
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    run(crawler.run())
    run(crawler.run())
    assert server.requests[1].headers["if-none-match"] == '"v1"'
    assert conn.execute("SELECT fetch_seq FROM feeds").fetchone()[0] == 1


def feed_logs(caplog) -> dict[str, list[dict]]:
    logs: dict[str, list[dict]] = {}
    for r in caplog.records:
        if r.getMessage() == "feed crawled":
            logs.setdefault(r.fields["url"], []).append(r.fields)
    return logs


def test_feed_crawled_debug_log(conn, caplog):
    server = Server()

    def handler(request):
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(
            200, content=rss([{"title": "a", "guid": "1"}]), headers={"ETag": '"v1"'}
        )

    old = "https://s.example/old"
    missing = "https://s.example/missing"
    server.routes[FEED] = handler
    server.routes[old] = lambda r: httpx.Response(301, headers={"Location": FEED})
    crawler = make_crawler(
        conn, server, ungrouped=[FEED, old, missing], favicon={"enabled": False}
    )
    with caplog.at_level(logging.DEBUG, logger="ayame.crawler"):
        run(crawler.run())
        run(crawler.run())
    logs = feed_logs(caplog)

    first, second = logs[FEED]
    assert first["status"] == "fetched"
    assert (first["sent_etag"], first["sent_last_modified"]) == (False, False)
    assert (first["got_etag"], first["got_last_modified"]) == (True, False)
    assert first["new_items"] == 1
    assert first["seconds"] >= 0
    assert "final_url" not in first
    assert second["status"] == "not_modified"
    assert second["sent_etag"] is True
    assert "got_etag" not in second and "new_items" not in second

    assert logs[old][0]["final_url"] == FEED
    failed = logs[missing][0]
    assert failed["status"] == "failed"
    assert "got_etag" not in failed and "final_url" not in failed


def test_feed_crawled_is_not_logged_at_info(conn, caplog):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    with caplog.at_level(logging.INFO, logger="ayame.crawler"):
        run(crawler.run())
    assert feed_logs(caplog) == {}


def test_failure_is_recorded(conn):
    server = Server()
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    run(crawler.run())
    run(crawler.run())
    row = conn.execute("SELECT last_error, consecutive_failures FROM feeds").fetchone()
    assert "404" in row["last_error"]
    assert row["consecutive_failures"] == 2


def test_retention_keeps_items_still_in_feed(conn):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "a", "guid": "1"}, {"title": "b", "guid": "2"}]
    )
    clock = Clock(NOW)
    crawler = make_crawler(
        conn,
        server,
        clock=clock,
        ungrouped=[FEED],
        retention={"days": 10},
        favicon={"enabled": False},
    )
    run(crawler.run())

    clock.now = NOW + 11 * DAY
    server.routes[FEED] = rss([{"title": "b", "guid": "2"}])
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["b"]

    # Item b keeps showing up in the feed, so it is never deleted (and never re-added).
    clock.now = NOW + 30 * DAY
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["b"]


def test_retention_disabled(conn):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    clock = Clock(NOW)
    crawler = make_crawler(
        conn,
        server,
        clock=clock,
        ungrouped=[FEED],
        retention={"days": 0},
        favicon={"enabled": False},
    )
    run(crawler.run())
    server.routes[FEED] = rss([])
    clock.now = NOW + 1000 * DAY
    run(crawler.run())
    assert len(items(conn)) == 1


def test_dynamic_opml_in_crawl(conn):
    server = Server()
    opml_url = "https://o.example/list.opml"
    server.routes[opml_url] = opml(
        '<outline text="Folder"><outline text="X" xmlUrl="https://x.example/feed"/></outline>'
    )
    server.routes["https://x.example/feed"] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        directories={"Mingei": [{"opml": opml_url}]},
        favicon={"enabled": False},
    )
    run(crawler.run())
    row = conn.execute(
        "SELECT f.url, d.name, f.config_title FROM feeds f JOIN directories d ON d.id = f.directory_id"
    ).fetchone()
    assert tuple(row) == ("https://x.example/feed", "Mingei", "X")
    assert len(items(conn)) == 1

    # OPML fetch fails: nothing changes.
    server.routes[opml_url] = lambda r: httpx.Response(500)
    run(crawler.run())
    assert conn.execute("SELECT COUNT(*) FROM feeds").fetchone()[0] == 1


def test_overlapping_run_is_skipped(conn):
    server = Server()
    crawler = make_crawler(conn, server, favicon={"enabled": False})

    async def both():
        gate = asyncio.Event()
        original = crawler.refresh_dynamic_opml

        async def slow():
            await gate.wait()
            await original()

        crawler.refresh_dynamic_opml = slow
        first = asyncio.create_task(crawler.run())
        await asyncio.sleep(0)
        second = await crawler.run()
        gate.set()
        return await first, second

    assert run(both()) == (True, False)


def test_site_page_and_opml_are_parsed_off_the_event_loop(conn, monkeypatch):
    server = Server()
    server.routes[OPML_URL] = opml(f'<outline text="X" xmlUrl="{FEED}"/>')
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/"] = b'<link rel="icon" href="/i.png">'
    server.routes["https://s.example/i.png"] = PNG
    threads = {}

    def spy(name, function):
        def wrapper(*args):
            threads[name] = threading.current_thread()
            return function(*args)

        return wrapper

    monkeypatch.setattr(ayame.crawler, "parse_opml", spy("opml", parse_opml))
    monkeypatch.setattr(ayame.favicon, "find_icon_links", spy("page", find_icon_links))
    crawler = make_crawler(conn, server, ungrouped=[{"opml": OPML_URL}])
    run(crawler.run())
    assert conn.execute("SELECT COUNT(*) FROM favicons").fetchone()[0] == 1
    assert threads.keys() == {"opml", "page"}
    assert threading.main_thread() not in threads.values()


def test_favicon_failure_waits_retry_days(conn):
    server = Server()
    server.routes[FEED] = rss([], link="https://s.example/")
    clock = Clock(NOW)
    crawler = make_crawler(
        conn, server, clock=clock, ungrouped=[FEED], favicon={"retry_days": 7}
    )
    run(crawler.run())
    count = len(server.requests)
    run(crawler.run())
    assert len(server.requests) == count + 1  # only the feed
    clock.now = NOW + 8 * DAY
    run(crawler.run())
    assert len(server.requests) > count + 2


def test_favicon_is_not_looked_for_when_the_feed_failed(conn):
    server = Server()  # the feed is a 404
    crawler = make_crawler(conn, server, ungrouped=[FEED])
    run(crawler.run())
    assert [str(r.url) for r in server.requests] == [FEED]
    row = conn.execute("SELECT favicon_checked_at FROM feeds").fetchone()
    assert row["favicon_checked_at"] is None


def test_favicon_is_looked_for_once_the_feed_is_fetched(conn):
    server = Server()
    clock = Clock(NOW)
    crawler = make_crawler(
        conn, server, clock=clock, ungrouped=[FEED], favicon={"retry_days": 7}
    )
    run(crawler.run())
    server.routes[FEED] = rss([], link="https://s.example/")
    server.routes["https://s.example/favicon.ico"] = PNG
    clock.now = NOW + DAY  # well within retry_days
    run(crawler.run())
    assert conn.execute("SELECT COUNT(*) FROM favicons").fetchone()[0] == 1


# --- stars ------------------------------------------------------------------


def test_retention_keeps_starred_items(conn):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "starred", "guid": "1"}, {"title": "plain", "guid": "2"}]
    )
    clock = Clock(NOW)
    crawler = make_crawler(
        conn,
        server,
        clock=clock,
        ungrouped=[FEED],
        retention={"days": 10},
        favicon={"enabled": False},
    )
    run(crawler.run())
    conn.execute("UPDATE items SET is_saved = 1 WHERE title = 'starred'")

    clock.now = NOW + 11 * DAY
    server.routes[FEED] = rss([])
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["starred"]

    # Unstarred: an ordinary item again.
    conn.execute("UPDATE items SET is_saved = 0")
    run(crawler.run())
    assert items(conn) == []


def test_retention_keep_saved_disabled(conn):
    server = Server()
    server.routes[FEED] = rss([{"title": "starred", "guid": "1"}])
    clock = Clock(NOW)
    crawler = make_crawler(
        conn,
        server,
        clock=clock,
        ungrouped=[FEED],
        retention={"days": 10, "keep_saved": False},
        favicon={"enabled": False},
    )
    run(crawler.run())
    conn.execute("UPDATE items SET is_saved = 1")
    clock.now = NOW + 11 * DAY
    server.routes[FEED] = rss([])
    run(crawler.run())
    assert items(conn) == []


def test_archive_feed_is_not_crawled_and_follows_retention(conn):
    from ayame.opml import export_opml

    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    clock = Clock(NOW)
    crawler = make_crawler(
        conn, server, clock=clock, ungrouped=[FEED], retention={"days": 10}
    )
    run(crawler.run())
    conn.execute("UPDATE items SET is_saved = 1")

    # Remove the feed from the config: its starred item moves to the archive feed.
    sync_config(conn, make_config(retention={"days": 10}))
    assert len(items(conn)) == 1
    server.requests.clear()
    run(crawler.run())
    assert server.requests == []  # neither the archive feed nor its favicon is fetched
    assert "archived" not in export_opml(conn)

    # Starred items in the archive feed stay; once unstarred, retention removes them.
    clock.now = NOW + 11 * DAY
    run(crawler.run())
    assert len(items(conn)) == 1
    conn.execute("UPDATE items SET is_saved = 0")
    run(crawler.run())
    assert items(conn) == []


def test_crawl_logs_start_and_summary(conn, caplog):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "a", "guid": "1"}, {"title": "b", "guid": "2"}]
    )
    feed2 = "https://t.example/feed"
    server.routes[feed2] = lambda r: httpx.Response(304)
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[FEED, feed2, "https://s.example/missing"],
        favicon={"enabled": False},
    )
    with caplog.at_level(logging.INFO, logger="ayame.crawler"):
        run(crawler.run())
    by_message = {r.getMessage(): r for r in caplog.records}
    assert by_message["crawl started"].fields == {"feeds": 3}
    summary = by_message["crawl finished"].fields
    assert summary["feeds"] == 3
    assert summary["fetched"] == 1
    assert summary["not_modified"] == 1
    assert summary["failed"] == 1
    assert summary["new_items"] == 2
    assert summary["deleted_items"] == 0
    assert by_message["feed failed"].fields["url"] == "https://s.example/missing"


# --- dynamic OPML: empty and exclude -----------------------------------------


OPML_URL = "https://o.example/list.opml"


def opml_feeds(conn):
    return sorted(r["url"] for r in conn.execute("SELECT url FROM feeds"))


def test_empty_opml_changes_nothing(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    crawler = make_crawler(
        conn, server, ungrouped=[{"opml": OPML_URL}], favicon={"enabled": False}
    )
    run(crawler.run())
    server.routes[OPML_URL] = opml()
    run(crawler.run())
    assert opml_feeds(conn) == ["https://x.example/feed"]


def test_exclude_skips_feeds_in_opml(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>',
        '<outline text="Y" xmlUrl="https://y.example/feed"/>',
    )
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[{"opml": OPML_URL, "exclude": ["https://x.example/feed"]}],
        favicon={"enabled": False},
    )
    run(crawler.run())
    assert opml_feeds(conn) == ["https://y.example/feed"]
    assert "https://x.example/feed" not in [str(r.url) for r in server.requests]


def test_all_feeds_excluded_removes_them(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    crawler = make_crawler(
        conn, server, ungrouped=[{"opml": OPML_URL}], favicon={"enabled": False}
    )
    run(crawler.run())
    assert opml_feeds(conn) == ["https://x.example/feed"]

    crawler.config = make_config(
        ungrouped=[{"opml": OPML_URL, "exclude": ["https://x.example/feed"]}],
        favicon={"enabled": False},
    )
    run(crawler.run())
    assert opml_feeds(conn) == []


def opml_with_etag(body: bytes):
    def handler(request):
        if request.headers.get("if-none-match") == '"o1"':
            return httpx.Response(304)
        return httpx.Response(200, content=body, headers={"ETag": '"o1"'})

    return handler


def test_dynamic_opml_conditional_get(conn):
    server = Server()
    server.routes[OPML_URL] = opml_with_etag(
        opml('<outline text="X" xmlUrl="https://x.example/feed"/>')
    )
    crawler = make_crawler(
        conn, server, ungrouped=[{"opml": OPML_URL}], favicon={"enabled": False}
    )
    run(crawler.run())
    run(crawler.run())
    opml_requests = [r for r in server.requests if str(r.url) == OPML_URL]
    assert "if-none-match" not in opml_requests[0].headers
    assert opml_requests[1].headers["if-none-match"] == '"o1"'
    assert opml_feeds(conn) == ["https://x.example/feed"]


def test_empty_opml_is_not_cached(conn):
    server = Server()
    server.routes[OPML_URL] = opml_with_etag(opml())
    crawler = make_crawler(
        conn, server, ungrouped=[{"opml": OPML_URL}], favicon={"enabled": False}
    )
    run(crawler.run())
    run(crawler.run())
    opml_requests = [r for r in server.requests if str(r.url) == OPML_URL]
    assert all("if-none-match" not in r.headers for r in opml_requests)


def test_startup_forgets_opml_cache_so_config_changes_apply(conn):
    server = Server()
    server.routes[OPML_URL] = opml_with_etag(
        opml(
            '<outline text="X" xmlUrl="https://x.example/feed"/>',
            '<outline text="Y" xmlUrl="https://y.example/feed"/>',
        )
    )
    excluded = {"opml": OPML_URL, "exclude": ["https://x.example/feed"]}
    crawler = make_crawler(
        conn, server, ungrouped=[excluded], favicon={"enabled": False}
    )
    run(crawler.run())
    assert opml_feeds(conn) == ["https://y.example/feed"]

    # Restart without the exclude: the OPML itself has not changed (it would
    # answer 304), but x must come back.
    crawler.config = make_config(
        ungrouped=[{"opml": OPML_URL}], favicon={"enabled": False}
    )
    sync_config(conn, crawler.config)
    run(crawler.run())
    assert opml_feeds(conn) == ["https://x.example/feed", "https://y.example/feed"]


# --- rules ------------------------------------------------------------------


def keyword_rule(action, keywords, fields=("title",), scope="all"):
    return {
        "action": action,
        "scope": scope,
        "match": {f: list(keywords) for f in fields},
    }


def test_read_rule_applies_only_to_new_items(conn):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "速報 old", "guid": "1", "date": http_date(NOW)}]
    )
    run(make_crawler(conn, server, ungrouped=[FEED]).run())

    # The rule is added later: the item already stored stays unread.
    server.routes[FEED] = rss(
        [
            {"title": "速報 old", "guid": "1", "date": http_date(NOW)},
            {"title": "速報 new", "guid": "2", "date": http_date(NOW)},
            {"title": "plain", "guid": "3", "date": http_date(NOW)},
        ]
    )
    crawler = make_crawler(
        conn, server, ungrouped=[FEED], rules=[keyword_rule("read", ["速報"])]
    )
    run(crawler.run())
    rows = {r["title"]: r for r in items(conn)}
    assert rows["速報 old"]["is_read"] == 0
    assert rows["速報 new"]["is_read"] == 1
    # NULL read_at, or unread_recently_read would make it unread again.
    assert rows["速報 new"]["read_at"] is None
    assert rows["plain"]["is_read"] == 0
    assert all(r["is_hidden"] == 0 for r in rows.values())

    # Marked unread by the user: the next crawl does not mark it read again.
    conn.execute("UPDATE items SET is_read = 0 WHERE title = '速報 new'")
    run(crawler.run())
    assert {r["title"]: r for r in items(conn)}["速報 new"]["is_read"] == 0


def test_read_rule_matching_all_items(conn):
    server = Server()
    server.routes[FEED] = rss(
        [
            {"title": "a", "guid": "1", "date": http_date(NOW)},
            {"title": "b", "guid": "2", "link": "", "date": http_date(NOW)},
        ]
    )
    rule = {"action": "read", "scope": {"directory": ["News"]}, "match": "all"}
    run(make_crawler(conn, server, directories={"News": [FEED]}, rules=[rule]).run())
    rows = items(conn)
    assert len(rows) == 2 and all(r["is_read"] == 1 for r in rows)
    assert all(r["is_hidden"] == 0 for r in rows)


def test_hide_rule_on_store_and_update(conn):
    server = Server()
    server.routes[FEED] = rss(
        [
            {"title": "a", "guid": "1", "link": "https://s.example/sponsored/1"},
            {"title": "b", "guid": "2", "link": "https://s.example/news/2"},
        ]
    )
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[FEED],
        rules=[
            keyword_rule("hide", ["/sponsored/"], fields=["url"], scope={"feed": FEED}),
            keyword_rule("hide", ["ＮＧ"]),
        ],
    )
    # Checked inside store too, so hidden items are never visible mid-crawl.
    crawler.store(
        conn.execute("SELECT id FROM feeds").fetchone()["id"],
        parse_feed(server.routes[FEED], FEED, True),
        None,
        None,
    )
    assert {r["title"]: r["is_hidden"] for r in items(conn)} == {"a": 1, "b": 0}

    server.routes[FEED] = rss(
        [
            {"title": "a", "guid": "1", "link": "https://s.example/sponsored/1"},
            {"title": "b ng", "guid": "2", "link": "https://s.example/news/2"},
        ]
    )
    run(crawler.run())
    assert {r["title"]: r["is_hidden"] for r in items(conn)} == {"a": 1, "b ng": 1}
    assert all(r["is_read"] == 0 for r in items(conn))


def test_hide_rule_follows_dynamic_opml_directory(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    server.routes["https://x.example/feed"] = rss([{"title": "PR x", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        directories={"Shared": [{"opml": OPML_URL}]},
        rules=[keyword_rule("hide", ["PR"], scope={"directory": "Shared"})],
        favicon={"enabled": False},
    )
    run(crawler.run())
    assert [r["is_hidden"] for r in items(conn)] == [1]


def test_hiding_follows_a_feed_that_dynamic_opml_moves(conn):
    other_opml = "https://o.example/other.opml"
    x, y = "https://x.example/feed", "https://y.example/feed"
    server = Server()
    server.routes[OPML_URL] = opml(
        f'<outline text="X" xmlUrl="{x}"/><outline text="Y" xmlUrl="{y}"/>'
    )
    server.routes[other_opml] = opml(f'<outline text="X" xmlUrl="{x}"/>')
    server.routes[x] = rss([{"title": "PR x", "guid": "1"}])
    server.routes[y] = rss([{"title": "PR y", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        # Shared comes first, so it decides the directory of x while it lists x.
        directories={"Shared": [{"opml": OPML_URL}], "Other": [{"opml": other_opml}]},
        rules=[keyword_rule("hide", ["PR"], scope={"directory": "Shared"})],
        favicon={"enabled": False},
    )
    run(crawler.run())
    assert {r["title"]: r["is_hidden"] for r in items(conn)} == {"PR x": 1, "PR y": 1}

    # The feeds fail from now on, so their items are not stored again: only the
    # recompute after the crawl can change them.
    del server.routes[x], server.routes[y]
    # Not a state the rules give: it shows that the items of y are not looked at.
    conn.execute("UPDATE items SET is_hidden = 0 WHERE title = 'PR y'")
    server.routes[OPML_URL] = opml(f'<outline text="Y" xmlUrl="{y}"/>')
    run(crawler.run())
    assert {r["title"]: r["is_hidden"] for r in items(conn)} == {"PR x": 0, "PR y": 0}


def test_rule_scope_without_feed_is_warned_once(conn, caplog):
    server = Server()
    server.routes[FEED] = rss([])
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[FEED],
        rules=[keyword_rule("hide", ["x"], scope={"directory": "Nwes"})],
        favicon={"enabled": False},
    )
    with caplog.at_level(logging.WARNING, logger="ayame.crawler"):
        run(crawler.run())
        run(crawler.run())
    warned = [r for r in caplog.records if r.message == "rule scope matches no feed"]
    assert len(warned) == 1
    assert warned[0].fields == {"directory": "Nwes", "feed": None}


# --- one broken thing must not stop the crawl ---------------------------------


def crawl_finished(conn):
    return get_meta(conn, "last_refreshed_on_time") is not None


def test_deeply_nested_dynamic_opml_is_unreadable(conn, caplog):
    server = Server()
    depth = 2000  # used to end in a RecursionError, logged with its traceback
    server.routes[OPML_URL] = opml(
        '<outline text="d">' * depth
        + f'<outline text="X" xmlUrl="{FEED}"/>'
        + "</outline>" * depth
    )
    crawler = make_crawler(
        conn, server, ungrouped=[{"opml": OPML_URL}], favicon={"enabled": False}
    )
    assert run(crawler.run())
    assert "dynamic OPML unreadable" in caplog.text
    assert "unexpected error" not in caplog.text
    assert opml_feeds(conn) == []
    assert crawl_finished(conn)


def test_bad_url_in_dynamic_opml_is_skipped(conn):
    server = Server()
    server.routes[OPML_URL] = opml(
        '<outline text="Bad" xmlUrl="http://example.com:abc/feed"/>',
        '<outline text="X" xmlUrl="https://x.example/feed"/>',
    )
    server.routes["https://x.example/feed"] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(
        conn, server, ungrouped=[{"opml": OPML_URL}], favicon={"enabled": False}
    )
    assert run(crawler.run())
    assert opml_feeds(conn) == ["https://x.example/feed"]
    assert len(items(conn)) == 1
    assert crawl_finished(conn)


def test_unexpected_error_in_one_opml_does_not_stop_the_crawl(conn, caplog):
    server = Server()
    broken = "https://o.example/broken.opml"

    def explode(request):
        raise RuntimeError("boom")

    server.routes[broken] = explode
    server.routes[OPML_URL] = opml(
        '<outline text="X" xmlUrl="https://x.example/feed"/>'
    )
    server.routes["https://x.example/feed"] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[{"opml": broken}, {"opml": OPML_URL}],
        favicon={"enabled": False},
    )
    assert run(crawler.run())
    assert "unexpected error in dynamic OPML" in caplog.text
    assert opml_feeds(conn) == ["https://x.example/feed"]
    assert len(items(conn)) == 1
    assert crawl_finished(conn)


@pytest.mark.parametrize(
    "error",
    [httpx.TooManyRedirects("too many"), httpx.DecodingError("bad gzip")],
)
def test_http_errors_that_are_not_transport_errors_are_feed_failures(conn, error):
    server = Server()

    def fail(request):
        raise error

    server.routes[OPML_URL] = fail
    server.routes[FEED] = fail
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[FEED, {"opml": OPML_URL}],
        favicon={"enabled": False},
    )
    assert run(crawler.run())
    assert (
        type(error).__name__
        in conn.execute("SELECT last_error FROM feeds").fetchone()[0]
    )
    assert crawler.sleeps == []
    assert crawl_finished(conn)


def test_store_failure_does_not_stop_the_crawl(conn, caplog):
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    server.routes[other] = rss([{"title": "b", "guid": "1"}])
    crawler = make_crawler(
        conn, server, ungrouped=[FEED, other], favicon={"enabled": False}
    )
    ids = {r["url"]: r["id"] for r in conn.execute("SELECT id, url FROM feeds")}
    store = crawler.store

    def flaky(feed_id, *args):
        if feed_id == ids[FEED]:
            raise sqlite3.OperationalError("database is locked")
        return store(feed_id, *args)

    crawler.store = flaky
    with caplog.at_level(logging.INFO, logger="ayame.crawler"):
        assert run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["b"]
    failed = conn.execute(
        "SELECT last_error, consecutive_failures FROM feeds WHERE id = ?", (ids[FEED],)
    ).fetchone()
    assert "database is locked" in failed["last_error"]
    assert failed["consecutive_failures"] == 1
    summary = {r.getMessage(): r for r in caplog.records}["crawl finished"].fields
    assert (summary["fetched"], summary["failed"]) == (1, 1)
    assert crawl_finished(conn)


def test_failure_that_cannot_be_recorded_does_not_stop_the_crawl(conn):
    server = Server()
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})

    def broken(*args):
        raise sqlite3.OperationalError("disk is full")

    crawler._record_failure = broken
    assert run(crawler.run())
    assert crawl_finished(conn)


def test_favicon_failure_does_not_stop_the_crawl(conn):
    server = Server()
    server.routes[FEED] = rss([], link="http://[::1/")  # urlsplit raises on this
    crawler = make_crawler(conn, server, ungrouped=[FEED])
    assert run(crawler.run())
    assert conn.execute("SELECT favicon_checked_at FROM feeds").fetchone()[0] == NOW
    assert crawl_finished(conn)


# --- encoding, parsing and storing --------------------------------------------


def test_encoding_declared_only_in_http_header(conn):
    server = Server()
    body = (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>フィード</title>'
        "<item><title>日本語のタイトル</title><guid>1</guid></item></channel></rss>"
    ).encode("shift_jis")
    server.routes[FEED] = lambda r: httpx.Response(
        200,
        content=body,
        headers={"Content-Type": "application/rss+xml; charset=Shift_JIS"},
    )
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["日本語のタイトル"]
    assert conn.execute("SELECT feed_title FROM feeds").fetchone()[0] == "フィード"


def test_utf8_feed_is_read_whatever_the_content_type(conn):
    server = Server()
    body = rss([{"title": "日本語", "guid": "1"}])
    for n, content_type in enumerate(
        ["text/xml", "text/html; charset=UTF-8", "application/octet-stream", None]
    ):
        url = f"https://s.example/feed{n}"
        headers = {"Content-Type": content_type} if content_type else {}
        server.routes[url] = lambda r, h=headers: httpx.Response(
            200, content=body, headers=h
        )
    urls = [f"https://s.example/feed{n}" for n in range(4)]
    crawler = make_crawler(conn, server, ungrouped=urls, favicon={"enabled": False})
    run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["日本語"] * 4


def test_feed_is_parsed_off_the_event_loop(conn, monkeypatch):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    threads = []

    def spy(*args):
        threads.append(threading.current_thread())
        return parse_feed(*args)

    monkeypatch.setattr(ayame.crawler, "parse_feed", spy)
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    run(crawler.run())
    assert len(items(conn)) == 1
    assert threads and threads[0] is not threading.main_thread()


def test_fetched_feeds_do_not_pile_up_while_they_wait_for_a_parser(conn, monkeypatch):
    server = Server()
    urls = [f"https://h{n}.example/feed" for n in range(10)]
    for url in urls:
        server.routes[url] = rss([{"title": "a", "guid": "1"}])
    go_on = threading.Event()
    lock = threading.Lock()
    parsing = {"now": 0, "most": 0}

    def slow_parse(*args):
        with lock:
            parsing["now"] += 1
            parsing["most"] = max(parsing["most"], parsing["now"])
        go_on.wait(10)
        with lock:
            parsing["now"] -= 1
        return parse_feed(*args)

    monkeypatch.setattr(ayame.crawler, "parse_feed", slow_parse)
    crawler = make_crawler(
        conn,
        server,
        ungrouped=urls,
        crawl={"concurrency": 3},
        favicon={"enabled": False},
    )

    async def crawl():
        task = asyncio.create_task(crawler.run())
        while parsing["now"] < PARSE_CONCURRENCY:
            await asyncio.sleep(0.001)
        for _ in range(20):  # time to fetch more, if anything allowed it
            await asyncio.sleep(0.001)
        fetched = len(server.requests)
        go_on.set()
        assert await task
        return fetched

    # A response keeps its connection slot until it is parsed: with every slot
    # taken, nothing more is fetched.
    assert run(crawl()) == 3
    assert parsing["most"] == PARSE_CONCURRENCY
    assert len(items(conn)) == 10


def test_feed_that_cannot_be_parsed_gives_its_slot_back(conn):
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = b"this is not a feed"
    server.routes[other] = rss([{"title": "b", "guid": "1"}])
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[FEED, other],
        crawl={"concurrency": 1},
        favicon={"enabled": False},
    )

    async def crawl_twice():  # the second crawl needs the slot again
        for _ in range(2):
            assert await asyncio.wait_for(crawler.run(), 10)

    run(crawl_twice())
    errors = dict(conn.execute("SELECT url, last_error FROM feeds"))
    assert errors[FEED].startswith("not a feed") and errors[other] is None
    assert len(items(conn)) == 1


def test_unchanged_items_are_not_rewritten(conn):
    server = Server()
    feed = [{"title": "a", "guid": "1", "body": "x"}, {"title": "b", "guid": "2"}]
    server.routes[FEED] = rss(feed)
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    run(crawler.run())
    # Counts every UPDATE that writes the content of an item, changed or not.
    conn.execute("CREATE TABLE rewrites (id INTEGER)")
    conn.execute(
        "CREATE TRIGGER count_rewrites AFTER UPDATE OF html ON items "
        "BEGIN INSERT INTO rewrites VALUES (new.id); END"
    )

    def rewrites():
        return conn.execute("SELECT COUNT(*) FROM rewrites").fetchone()[0]

    run(crawler.run())
    assert rewrites() == 0
    # Still marked as seen, or retention would take them for gone from the feed.
    assert [r["last_seen_seq"] for r in items(conn)] == [2, 2]

    feed[0]["body"] = "y"
    server.routes[FEED] = rss(feed)
    run(crawler.run())
    assert rewrites() == 1
    assert [(r["html"], r["last_seen_seq"]) for r in items(conn)] == [("y", 3), ("", 3)]


def test_same_item_twice_in_one_fetch_is_stored_once(conn, caplog):
    server = Server()
    server.routes[FEED] = rss(
        [{"title": "first", "guid": "1"}, {"title": "second", "guid": "1"}]
    )
    crawler = make_crawler(conn, server, ungrouped=[FEED], favicon={"enabled": False})
    with caplog.at_level(logging.INFO, logger="ayame.crawler"):
        run(crawler.run())
    assert [r["title"] for r in items(conn)] == ["second"]
    summary = {r.getMessage(): r for r in caplog.records}["crawl finished"].fields
    assert summary["new_items"] == 1


def test_starred_item_is_not_hidden_when_it_changes(conn):
    server = Server()
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    crawler = make_crawler(
        conn, server, ungrouped=[FEED], rules=[keyword_rule("hide", ["PR"])]
    )
    feed_id = conn.execute("SELECT id FROM feeds").fetchone()["id"]
    crawler.store(feed_id, parse_feed(server.routes[FEED], FEED, True), None, None)
    conn.execute("UPDATE items SET is_saved = 1")
    changed = rss([{"title": "PR a", "guid": "1"}])
    crawler.store(feed_id, parse_feed(changed, FEED, True), None, None)
    assert [(r["title"], r["is_hidden"]) for r in items(conn)] == [("PR a", 0)]

    conn.execute("UPDATE items SET is_saved = 0")
    crawler.store(feed_id, parse_feed(changed, FEED, True), None, None)
    assert [r["is_hidden"] for r in items(conn)] == [1]


def test_parser_that_does_not_come_back_is_given_up(conn, monkeypatch, caplog):
    server = Server()
    other, listed = "https://t.example/feed", "https://x.example/feed"
    server.routes[OPML_URL] = opml(f'<outline text="X" xmlUrl="{listed}"/>')
    server.routes[FEED] = rss([{"title": "a", "guid": "1"}])
    server.routes[other] = rss([{"title": "b", "guid": "1"}], link="https://t.example/")
    server.routes[listed] = rss([{"title": "c", "guid": "1"}])
    # The site of the feed that is fetched: that of FEED, which fails, is not
    # looked for.
    server.routes["https://t.example/"] = b'<link rel="icon" href="/i.png">'
    server.routes["https://t.example/favicon.ico"] = PNG
    go_on = threading.Event()

    def stuck(function, only=None):
        def wrapper(*args):
            if only is None or only in args:
                go_on.wait(10)
            return function(*args)

        return wrapper

    monkeypatch.setattr(ayame.limits, "PARSE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(ayame.crawler, "parse_opml", stuck(parse_opml))
    monkeypatch.setattr(ayame.crawler, "parse_feed", stuck(parse_feed, only=FEED))
    monkeypatch.setattr(ayame.favicon, "find_icon_links", stuck(find_icon_links))
    crawler = make_crawler(
        conn,
        server,
        ungrouped=[FEED, other, {"opml": OPML_URL}],
        crawl={"concurrency": 1},
    )

    def errors():
        return dict(conn.execute("SELECT url, last_error FROM feeds"))

    async def crawl_twice():  # in one event loop, as the slots belong to it
        try:
            assert await asyncio.wait_for(crawler.run(), 10)
        finally:
            go_on.set()  # the threads are still there: let them end
        first = errors(), [r["title"] for r in items(conn)]
        assert await asyncio.wait_for(crawler.run(), 10)
        return first

    first = run(crawl_twice())
    assert first == ({FEED: "not parsed in 0.2 seconds", other: None}, ["b"])
    assert "dynamic OPML unreadable" in caplog.text
    assert "unexpected error" not in caplog.text
    # The links of the page are not known: the icon is the one at /favicon.ico.
    assert [r["data"] for r in conn.execute("SELECT data FROM favicons")] == [PNG]
    # The slots were given back: the next crawl reads all of them.
    assert errors() == {FEED: None, other: None, listed: None}
    assert len(items(conn)) == 3


def test_feed_over_the_limits_is_logged(conn, monkeypatch, caplog):
    monkeypatch.setattr(ayame.parser, "MAX_ENTRIES", 2)
    monkeypatch.setattr(ayame.parser, "MAX_HTML_CHARS", 5)
    server = Server()
    other = "https://t.example/feed"
    server.routes[FEED] = rss(
        [{"title": str(n), "guid": str(n), "body": "x" * (n + 5)} for n in range(5)]
    )
    server.routes[other] = rss([{"title": "b", "guid": "1", "body": "short"}])
    crawler = make_crawler(
        conn, server, ungrouped=[FEED, other], favicon={"enabled": False}
    )
    assert run(crawler.run())
    assert sorted(r["html"] for r in items(conn)) == ["short", "xxxxx", "xxxxx"]
    (record,) = [r for r in caplog.records if "over the limits" in r.message]
    assert record.levelname == "WARNING"
    assert (record.fields["url"], record.fields["entries_not_read"]) == (FEED, 3)
    assert record.fields["entries_cut"] == 1
