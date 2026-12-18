import base64

import pytest
from starlette.testclient import TestClient

from ayame.app import create_app
from ayame.db import set_meta
from ayame.fever import FeverApi
from tests.conftest import AUTH, make_config

NOW = 1_800_000_000


@pytest.fixture
def app(tmp_path):
    config = make_config(
        directories={"Tech": ["https://a.example/feed"]},
        ungrouped=["https://b.example/feed"],
        database={"path": str(tmp_path / "ayame.db")},
    )
    app = create_app(config, AUTH, start_scheduler=False)
    conn = app.state.conn
    ids = {r["url"]: r["id"] for r in conn.execute("SELECT id, url FROM feeds")}
    a, b = ids["https://a.example/feed"], ids["https://b.example/feed"]
    for n, (feed, fetched) in enumerate([(a, NOW - 100), (a, NOW), (b, NOW)], start=1):
        conn.execute(
            "INSERT INTO items (feed_id, dedup_key, title, html, url, published_at, fetched_at, last_seen_seq) "
            "VALUES (?, ?, ?, '<p>x</p>', 'https://x/', ?, ?, 1)",
            (feed, f"k{n}", f"item{n}", NOW - n, fetched),
        )
    conn.execute("INSERT INTO favicons VALUES (?, 'image/png', ?, ?)", (a, b"PNG", NOW))
    set_meta(conn, "last_refreshed_on_time", str(NOW))
    app.state.feed_ids = (a, b)
    return app


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c


def api(client, query="", **form):
    key = AUTH.api_key
    data = {"api_key": key, **form}
    r = client.post(f"/fever/?api{('&' + query) if query else ''}", data=data)
    assert r.status_code == 200
    return r.json()


def test_auth_failure(client):
    r = client.post("/fever/?api", data={"api_key": "wrong"})
    assert r.status_code == 200
    assert r.json() == {"api_version": 3, "auth": 0}


def test_auth_ok(client):
    body = api(client)
    assert body == {"api_version": 3, "auth": 1, "last_refreshed_on_time": NOW}


def test_api_key_case_insensitive(client):
    key = AUTH.api_key.upper()
    assert client.post("/fever/?api", data={"api_key": key}).json()["auth"] == 1


@pytest.mark.parametrize("request_", ["groups", "feeds", "groups&feeds"])
def test_feeds_groups_come_with_groups_and_with_feeds(client, monkeypatch, request_):
    calls = []
    feeds_groups = FeverApi.feeds_groups

    def counted(self):
        calls.append(1)
        return feeds_groups(self)

    monkeypatch.setattr(FeverApi, "feeds_groups", counted)
    body = api(client, request_)
    assert [g["feed_ids"] for g in body["feeds_groups"]] != []
    assert len(calls) == 1  # once, also when both are asked for


def test_groups_and_feeds(client, app):
    a, b = app.state.feed_ids
    body = api(client, "groups&feeds")
    assert [g["title"] for g in body["groups"]] == ["Tech"]
    gid = body["groups"][0]["id"]
    assert gid >= 1
    assert body["feeds_groups"] == [{"group_id": gid, "feed_ids": str(a)}]
    feeds = {f["id"]: f for f in body["feeds"]}
    assert feeds[a]["favicon_id"] == a and feeds[b]["favicon_id"] == 0
    assert feeds[a]["url"] == "https://a.example/feed"
    assert feeds[a]["is_spark"] == 0


def test_favicons(client, app):
    a, _ = app.state.feed_ids
    body = api(client, "favicons")
    assert body["favicons"] == [
        {"id": a, "data": "image/png;base64," + base64.b64encode(b"PNG").decode()}
    ]


def test_items_paging(client):
    body = api(client, "items")
    assert body["total_items"] == 3
    assert [i["id"] for i in body["items"]] == [1, 2, 3]
    item = body["items"][0]
    assert set(item) == {
        "id",
        "feed_id",
        "title",
        "author",
        "html",
        "url",
        "is_saved",
        "is_read",
        "created_on_time",
    }
    assert item["created_on_time"] == NOW - 1
    assert [i["id"] for i in api(client, "items&since_id=1")["items"]] == [2, 3]
    assert [i["id"] for i in api(client, "items&max_id=3")["items"]] == [2, 1]
    assert [i["id"] for i in api(client, "items&with_ids=3,1")["items"]] == [1, 3]


def test_items_filters(client, app):
    a, b = app.state.feed_ids
    assert [i["feed_id"] for i in api(client, f"items&feed_ids={b}")["items"]] == [b]
    gid = api(client, "groups")["groups"][0]["id"]
    assert {i["feed_id"] for i in api(client, f"items&group_ids={gid}")["items"]} == {a}


def test_params_in_query_string_or_body(client):
    key = AUTH.api_key
    r = client.post("/fever/?api", data={"api_key": key, "items": "", "since_id": "2"})
    assert [i["id"] for i in r.json()["items"]] == [3]


def test_mark_item(client):
    body = api(client, mark="item", **{"as": "read"}, id="1")
    assert body["unread_item_ids"] == "2,3"
    body = api(client, mark="item", **{"as": "unread"}, id="1")
    assert body["unread_item_ids"] == "1,2,3"
    body = api(client, mark="item", **{"as": "read"}, with_ids="1,3")
    assert body["unread_item_ids"] == "2"


def test_mark_feed_before(client, app):
    a, _ = app.state.feed_ids
    body = api(client, mark="feed", **{"as": "read"}, id=str(a), before=str(NOW - 50))
    assert body["unread_item_ids"] == "2,3"


def test_mark_group(client):
    gid = api(client, "groups")["groups"][0]["id"]
    assert (
        api(client, mark="group", **{"as": "read"}, id=str(gid), before=str(NOW))[
            "unread_item_ids"
        ]
        == "3"
    )
    assert (
        api(client, mark="group", **{"as": "read"}, id="-1", before=str(NOW))[
            "unread_item_ids"
        ]
        == "3"
    )
    assert (
        api(client, mark="group", **{"as": "read"}, id="0", before=str(NOW))[
            "unread_item_ids"
        ]
        == ""
    )


def test_mark_saved(client):
    assert api(client, "saved_item_ids")["saved_item_ids"] == ""
    body = api(client, mark="item", **{"as": "saved"}, id="1")
    assert body["saved_item_ids"] == "1"
    body = api(client, mark="item", **{"as": "saved"}, with_ids="2,3")
    assert body["saved_item_ids"] == "1,2,3"
    body = api(client, mark="item", **{"as": "unsaved"}, id="2")
    assert body["saved_item_ids"] == "1,3"
    assert [i["is_saved"] for i in api(client, "items")["items"]] == [1, 0, 1]
    # Stars and read state are independent.
    assert api(client, mark="group", **{"as": "read"}, id="0")["unread_item_ids"] == ""
    assert api(client, "saved_item_ids")["saved_item_ids"] == "1,3"


def test_archive_feed_hidden_while_empty(client, app):
    conn = app.state.conn
    conn.execute(
        "INSERT INTO feeds (url_key, url, config_title, is_virtual) VALUES ('#archived', '', 'archived', 1)"
    )
    titles = [f["title"] for f in api(client, "feeds")["feeds"]]
    assert "archived" not in titles
    archive_id = conn.execute("SELECT id FROM feeds WHERE is_virtual = 1").fetchone()[0]
    conn.execute("UPDATE items SET feed_id = ? WHERE id = 1", (archive_id,))
    feeds = {f["title"]: f for f in api(client, "feeds")["feeds"]}
    assert feeds["archived"]["url"] == ""
    assert str(archive_id) not in ",".join(
        g["feed_ids"] for g in api(client, "groups")["feeds_groups"]
    )


def test_unread_recently_read(client, app):
    conn = app.state.conn
    conn.execute(
        "UPDATE items SET is_read = 1, read_at = strftime('%s','now') WHERE id = 1"
    )
    conn.execute(
        "UPDATE items SET is_read = 1, read_at = strftime('%s','now') - 86400 WHERE id = 2"
    )
    body = api(client, unread_recently_read="1")
    assert body["unread_item_ids"] == "1,3"


def test_links_empty(client):
    assert api(client, "links")["links"] == []


def test_no_trailing_slash(client):
    key = AUTH.api_key
    assert client.post("/fever?api", data={"api_key": key}).json()["auth"] == 1


def test_api_key_in_query_string_is_ignored(client):
    key = AUTH.api_key
    assert client.get(f"/fever/?api&api_key={key}").json() == {
        "api_version": 3,
        "auth": 0,
    }
    assert client.post(f"/fever/?api&api_key={key}").json()["auth"] == 0
    # The one in the body is used, whatever the URL says.
    r = client.post("/fever/?api&api_key=wrong", data={"api_key": key})
    assert r.json()["auth"] == 1


def test_large_body_is_refused_before_auth(tmp_path, caplog):
    config = make_config(
        database={"path": str(tmp_path / "ayame.db")}, server={"max_body_bytes": 100}
    )
    with TestClient(create_app(config, AUTH, start_scheduler=False)) as client:
        key = AUTH.api_key
        assert client.post("/fever/?api", data={"api_key": key}).json()["auth"] == 1
        r = client.post("/fever/?api", data={"api_key": "x" * 200})
        assert (r.status_code, r.text) == (413, "Request body too large")

        # Chunked: no Content-Length, so the size is known only while reading.
        def chunks():
            yield f"api_key={key}&".encode()
            yield b"x" * 200

        assert client.post("/fever/?api", content=chunks()).status_code == 413
    assert caplog.text.count("fever request too large") == 2
    assert "fever auth failed" not in caplog.text


@pytest.mark.parametrize(
    "value",
    [
        "²",  # str.isdigit() is true, int() fails
        "１",  # full-width: int() would read it as 1
        "18446744073709551616",  # does not fit in an SQLite integer
        "9" * 5000,  # int() refuses that many digits
        "--5",
        "",
    ],
)
def test_numbers_that_are_not_integers_are_ignored(client, value):
    # since_id is ignored, so every item is returned.
    assert len(api(client, "items", since_id=value)["items"]) == 3
    assert len(api(client, "items", max_id=value)["items"]) == 3
    assert api(client, "items", with_ids=f"1,{value},3")["items"][-1]["id"] == 3
    assert api(client, "items", feed_ids=value)["total_items"] == 3
    body = api(client, mark="item", **{"as": "read"}, id=value)
    assert body["unread_item_ids"] == "1,2,3"
    body = api(client, mark="item", **{"as": "read"}, with_ids=f"{value},2")
    assert body["unread_item_ids"] == "1,3"


def test_refresh_is_not_implemented(client, caplog):
    for r in (
        client.get("/fever/?refresh"),
        client.post("/fever/?api&refresh", data={"api_key": AUTH.api_key}),
    ):
        assert r.status_code == 501
        assert r.text == "Not Implemented!"
    assert "fever auth failed" not in caplog.text


def test_hidden_items_are_never_returned(client, app):
    a, _ = app.state.feed_ids
    # Starred items are never hidden by rules; set both here only to check the query.
    app.state.conn.execute("UPDATE items SET is_hidden = 1, is_saved = 1 WHERE id = 2")
    body = api(client, "items&unread_item_ids&saved_item_ids")
    assert body["total_items"] == 2
    assert [i["id"] for i in body["items"]] == [1, 3]
    assert body["unread_item_ids"] == "1,3"
    assert body["saved_item_ids"] == ""
    for query in (
        "items&with_ids=1,2,3",
        "items&since_id=0",
        "items&max_id=4",
        f"items&feed_ids={a}",
        "items&group_ids=1",
    ):
        assert 2 not in [i["id"] for i in api(client, query)["items"]], query


def test_feed_ids_that_are_all_invalid_select_nothing(client, app):
    _, b = app.state.feed_ids
    assert api(client, "items", feed_ids="abc")["items"] == []
    body = api(client, "items", feed_ids=f"abc,{b}")
    assert [i["feed_id"] for i in body["items"]] == [b]
    # An empty value is no filter, as for group_ids.
    assert len(api(client, "items", feed_ids="")["items"]) == 3


@pytest.mark.parametrize("target", ["feed", "group", "all"])
def test_marking_a_feed_or_a_group_leaves_hidden_items_unread(client, app, target):
    a, _ = app.state.feed_ids
    conn = app.state.conn
    conn.execute("UPDATE items SET is_hidden = 1 WHERE id = 2")
    gid = api(client, "groups")["groups"][0]["id"]
    kind, id_ = {"feed": ("feed", a), "group": ("group", gid), "all": ("group", 0)}[
        target
    ]
    body = api(client, mark=kind, **{"as": "read"}, id=str(id_))
    assert body["unread_item_ids"] == ("" if target == "all" else "3")
    row = conn.execute("SELECT is_read, read_at FROM items WHERE id = 2").fetchone()
    assert (row["is_read"], row["read_at"]) == (0, None)


def test_unstarring_hides_at_once_and_starring_shows(tmp_path):
    rule = {"action": "hide", "scope": "all", "match": {"title": ["pr"]}}
    app = create_app(
        make_config(
            ungrouped=["https://b.example/feed"],
            database={"path": str(tmp_path / "ayame.db")},
            rules=[rule],
        ),
        AUTH,
        start_scheduler=False,
    )
    conn = app.state.conn
    feed_id = conn.execute("SELECT id FROM feeds").fetchone()["id"]
    conn.executemany(
        "INSERT INTO items (feed_id, dedup_key, title, is_saved, is_hidden, published_at, fetched_at, last_seen_seq) "
        "VALUES (?, ?, ?, ?, ?, 0, 0, 1)",
        [
            (feed_id, "k1", "PR starred", 1, 0),
            (feed_id, "k2", "plain", 1, 0),
            (feed_id, "k3", "PR hidden", 0, 1),
        ],
    )
    with TestClient(app) as c:
        api(c, mark="item", **{"as": "unsaved"}, with_ids="1,2")
        assert [i["id"] for i in api(c, "items")["items"]] == [2]
        # The client never shows a hidden item, but may still send its id.
        api(c, mark="item", **{"as": "saved"}, id="3")
        assert [i["id"] for i in api(c, "items")["items"]] == [2, 3]


def test_rules_are_applied_at_startup(tmp_path):
    db = {"path": str(tmp_path / "ayame.db")}
    app = create_app(
        make_config(ungrouped=["https://b.example/feed"], database=db),
        AUTH,
        start_scheduler=False,
    )
    conn = app.state.conn
    feed_id = conn.execute("SELECT id FROM feeds").fetchone()["id"]
    conn.execute(
        "INSERT INTO items (feed_id, dedup_key, title, published_at, fetched_at, last_seen_seq) "
        "VALUES (?, 'k', '【ＰＲ】 ad', 0, 0, 1)",
        (feed_id,),
    )
    conn.close()

    rule = {"action": "hide", "scope": "all", "match": {"title": ["pr"]}}
    app = create_app(
        make_config(ungrouped=["https://b.example/feed"], database=db, rules=[rule]),
        AUTH,
        start_scheduler=False,
    )
    with TestClient(app) as c:
        assert api(c, "items")["items"] == []


# As many ids as fit in a request body: more than the variables SQLite allows in
# one statement (32766 by default, 250000 as Debian builds it).
MANY = 260_000


def many(*ids: int) -> str:
    """The ids, each of one digit, over and over."""
    return ",".join(map(str, ids * (MANY // len(ids))))


def test_items_with_very_many_feed_ids(client, app):
    a, b = app.state.feed_ids
    body = api(client, "items", feed_ids=many(a))
    assert [i["title"] for i in body["items"]] == ["item1", "item2"]


def test_items_with_very_many_group_ids(client):
    group = api(client, "groups")["groups"][0]["id"]
    body = api(client, "items", group_ids=many(group, 9))
    assert [i["title"] for i in body["items"]] == ["item1", "item2"]


def test_items_with_very_many_with_ids(client):
    body = api(client, "items", with_ids=many(3, 1))
    assert [i["id"] for i in body["items"]] == [1, 3]


def test_mark_very_many_items(client):
    body = api(client, mark="item", **{"as": "read"}, with_ids=many(1, 3))
    assert body["unread_item_ids"] == "2"
    body = api(client, mark="item", **{"as": "unread"}, with_ids=many(3, 9))
    assert body["unread_item_ids"] == "2,3"
    body = api(client, mark="item", **{"as": "saved"}, with_ids=many(2, 3))
    assert body["saved_item_ids"] == "2,3"
    body = api(client, mark="item", **{"as": "unsaved"}, with_ids=many(2))
    assert body["saved_item_ids"] == "3"
