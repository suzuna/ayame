import dataclasses
import hashlib
from pathlib import Path

import pytest
import yaml

from ayame.config import ConfigError, load_auth, load_config, parse_config
from tests.conftest import AUTH, make_config


def test_same_feed_with_and_without_the_root_path_is_written_twice():
    with pytest.raises(ConfigError, match="written twice"):
        make_config(ungrouped=["https://example.com", "http://example.com/"])


def test_defaults():
    config = make_config()
    assert config.crawl.schedule == "0 * * * *"
    assert config.crawl.concurrency == 10
    assert config.crawl.per_host_concurrency == 2
    assert config.items.initial_unread_days == 7
    assert config.retention.days == 90
    assert config.database.path == "/data/ayame.db"


def test_api_key():
    assert AUTH.api_key == hashlib.md5(b"me@example.com:secret").hexdigest()


def test_feeds_and_directories():
    config = make_config(
        directories={
            "Tech": [{"url": "https://a.example/feed", "title": "A"}],
            "Tech/Python": ["https://p.example/rss"],
            "Mingei": [
                {"opml": "https://o.example/list.opml"},
                "https://m.example/feed",
            ],
        },
        ungrouped=[{"url": "https://d.example/feed"}],
    )
    assert [(f.url, f.title, f.directory) for f in config.feeds] == [
        ("https://a.example/feed", "A", "Tech"),
        ("https://p.example/rss", None, "Tech/Python"),
        ("https://m.example/feed", None, "Mingei"),
        ("https://d.example/feed", None, None),
    ]
    assert [(o.url, o.directory) for o in config.dynamic_opml] == [
        ("https://o.example/list.opml", "Mingei")
    ]


def test_dynamic_opml_order_is_directories_then_ungrouped():
    config = make_config(
        ungrouped=[{"opml": "https://o.example/u.opml"}],
        directories={
            "B": [{"opml": "https://o.example/b1.opml"}],
            "A": [
                {"opml": "https://o.example/a1.opml"},
                {"opml": "https://o.example/a2.opml"},
            ],
        },
    )
    assert [(o.url, o.directory) for o in config.dynamic_opml] == [
        ("https://o.example/b1.opml", "B"),
        ("https://o.example/a1.opml", "A"),
        ("https://o.example/a2.opml", "A"),
        ("https://o.example/u.opml", None),
    ]


@pytest.mark.parametrize(
    "raw",
    [
        # url and opml together: neither a feed nor an OPML
        {"ungrouped": [{"opml": "https://o.example/a", "url": "https://x.example/"}]},
        {"ungrouped": [{"opml": "https://o.example/a", "title": "A"}]},
        {"ungrouped": [{"opml": "not a url"}]},
        {"directories": {"A": [{"opml": None}]}},
        # The same OPML twice, even in two directories
        {
            "directories": {"A": [{"opml": "https://o.example/a"}]},
            "ungrouped": [{"opml": "https://o.example/a"}],
        },
    ],
)
def test_invalid_opml_entry(raw):
    with pytest.raises(ConfigError):
        make_config(**raw)


@pytest.mark.parametrize("key", ["feeds", "dynamic_opml"])
def test_old_feed_keys_are_unknown(key):
    with pytest.raises(ConfigError, match=f"unknown keys in top level: {key}"):
        make_config(**{key: []})


def test_duplicate_feed_is_an_error():
    with pytest.raises(ConfigError, match="twice"):
        make_config(
            directories={"A": ["http://x.example/feed"]},
            ungrouped=["https://X.example/feed"],
        )


def test_initial_unread_days_null():
    assert (
        make_config(items={"initial_unread_days": None}).items.initial_unread_days
        is None
    )


@pytest.mark.parametrize(
    "raw",
    [
        {"crawl": {"schedule": "not cron"}},
        {"crawl": {"timezone": "Mars/Base"}},
        {"crawl": {"concurrency": 0}},
        {"favicon": {"enabled": "yes"}},
        {"retention": {"days": -1}},
        {"crawl": {"max_skipped_runs": -1}},
        {"unknown": 1},
        {"crawl": {"typo": 1}},
        {"ungrouped": [{"url": "ftp://x.example/feed"}]},
        # A port that is not a number used to end in a traceback, not a ConfigError.
        {"ungrouped": ["http://x.example:abc/feed"]},
        {"ungrouped": ["http://[::1/feed"]},
        {"ungrouped": [{"opml": "http://x.example:abc/list.opml"}]},
        {"crawl": {"max_response_bytes": 0}},
        {"crawl": {"allow_private_addresses": "yes"}},
        {"favicon": {"max_bytes": 0}},
        {"server": {"max_body_bytes": 0}},
        {"server": {"forwarded_allow_ips": "proxy.example"}},
        {"server": {"forwarded_allow_ips": "*, 127.0.0.1"}},
        # In Python a bool is an int: true used to be read as 1 day.
        {"retention": {"days": True}},
        {"crawl": {"max_retries": False}},
        {"items": {"initial_unread_days": True}},
        {"server": {"port": True}},
    ],
)
def test_invalid(raw):
    with pytest.raises(ConfigError):
        make_config(**raw)


@pytest.mark.parametrize(
    "value, proxies",
    [
        ("127.0.0.1,::1", ["127.0.0.1", "::1"]),
        ("172.16.0.0/12, 10.0.0.5", ["172.16.0.0/12", "10.0.0.5"]),
        ("*", ["*"]),
        ("", []),
    ],
)
def test_forwarded_allow_ips(value, proxies):
    server = make_config(server={"forwarded_allow_ips": value}).server
    assert server.trusted_proxies() == proxies


def test_load_auth_from_env():
    auth = load_auth({"AYAME_EMAIL": "me@example.com", "AYAME_PASSWORD": "secret"})
    assert auth == AUTH


@pytest.mark.parametrize(
    "env, missing",
    [
        ({}, "AYAME_EMAIL, AYAME_PASSWORD"),
        ({"AYAME_EMAIL": "me@example.com"}, "AYAME_PASSWORD"),
        ({"AYAME_EMAIL": "me@example.com", "AYAME_PASSWORD": ""}, "AYAME_PASSWORD"),
        ({"AYAME_EMAIL": "", "AYAME_PASSWORD": "secret"}, "AYAME_EMAIL"),
    ],
)
def test_load_auth_missing(env, missing):
    with pytest.raises(ConfigError, match=f"not set: {missing}$"):
        load_auth(env)


def test_config_without_auth_is_valid():
    assert parse_config({}).feeds == ()


ROOT = Path(__file__).parent.parent
SETTINGS_SECTIONS = (
    "crawl",
    "items",
    "retention",
    "archive",
    "favicon",
    "fever",
    "server",
    "database",
    "log",
)


def test_example_config_as_copied_is_all_defaults():
    example = load_config(ROOT / "config.example.yaml", ROOT / "feeds.example.yaml")
    assert example.feeds and example.dynamic_opml and example.rules
    defaults = make_config()
    for section in SETTINGS_SECTIONS:
        assert getattr(example, section) == getattr(defaults, section), section


def test_example_config_uncommented_matches_defaults(tmp_path):
    # Removing one "#" from every line turns on every setting; "##" comments stay
    # comments. This keeps the values shown in the example equal to the defaults.
    text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    uncommented = "".join(
        line.removeprefix("#") for line in text.splitlines(keepends=True)
    )
    path = tmp_path / "config.yaml"
    path.write_text(uncommented, encoding="utf-8")
    example = load_config(path, ROOT / "feeds.example.yaml")
    defaults = make_config()
    for section in SETTINGS_SECTIONS:
        value = getattr(example, section)
        if section == "crawl":
            # The default User-Agent is made from the version that runs.
            value = dataclasses.replace(value, user_agent=defaults.crawl.user_agent)
        assert value == getattr(defaults, section), section
    # Every setting is really written, not left to the defaults.
    raw = yaml.safe_load(uncommented)
    assert set(raw) == set(SETTINGS_SECTIONS)
    for section in SETTINGS_SECTIONS:
        fields = type(getattr(defaults, section)).__dataclass_fields__
        assert set(raw[section]) == set(fields), section


def test_float_accepts_int():
    assert make_config(crawl={"timeout_seconds": 10}).crawl.timeout_seconds == 10.0


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
@pytest.mark.parametrize(
    "section, key",
    [
        ("crawl", "timeout_seconds"),
        ("favicon", "retry_days"),
        ("fever", "unread_recently_read_minutes"),
    ],
)
def test_number_must_be_finite(section, key, value):
    # inf and nan are neither <= 0 nor < 0, and int() of them raises.
    with pytest.raises(ConfigError, match=f"{section}.{key} must be a finite number"):
        make_config(**{section: {key: value}})


@pytest.mark.parametrize("value", [".inf", "-.inf", ".nan"])
def test_inf_and_nan_in_yaml_are_refused(tmp_path, value):
    files = write_files(tmp_path, f"favicon:\n  retry_days: {value}\n", "")
    with pytest.raises(ConfigError, match="favicon.retry_days must be a finite number"):
        load_config(*files)


def test_only_initial_unread_days_may_be_null():
    with pytest.raises(ConfigError, match="retention.days must not be null"):
        make_config(retention={"days": None})


def test_schedule_that_never_runs_is_refused():
    # February 30: croniter.is_valid() accepts it, but there is no next run.
    with pytest.raises(ConfigError, match="crawl.schedule never runs"):
        make_config(crawl={"schedule": "0 0 30 2 *"})
    # February 29 comes, if rarely.
    assert make_config(crawl={"schedule": "0 0 29 2 *"}).crawl.schedule


def test_dynamic_opml_exclude():
    config = make_config(
        ungrouped=[
            {
                "opml": "https://o.example/list.opml",
                "exclude": ["https://x.example/feed"],
            }
        ]
    )
    opml = config.dynamic_opml[0]
    assert opml.exclude == ("https://x.example/feed",)
    assert opml.excluded_keys() == {"x.example/feed"}
    assert (
        make_config(ungrouped=[{"opml": "https://o.example/a"}]).dynamic_opml[0].exclude
        == ()
    )


@pytest.mark.parametrize("exclude", ["https://x.example/feed", ["not a url"], [1]])
def test_dynamic_opml_exclude_invalid(exclude):
    with pytest.raises(ConfigError, match="exclude"):
        make_config(ungrouped=[{"opml": "https://o.example/a", "exclude": exclude}])


def test_rules():
    config = make_config(
        rules=[
            {"action": "hide", "scope": "all", "match": {"title": ["PR"]}},
            {
                "action": "read",
                "scope": {"directory": "News"},
                "match": {"url": ["/flash/"], "title": ["速報", "速報"]},
            },
            {
                "action": "hide",
                "scope": {"feed": " https://a.example/feed "},
                "match": {"url": ["/sponsored/"]},
            },
            {
                "action": "read",
                "scope": {"directory": ["News", "Web News", "News"]},
                "match": "all",
            },
        ]
    )
    all_, news, feed, several = config.rules
    assert (all_.action, all_.directories, all_.feed) == ("hide", None, None)
    assert all_.match == (("title", ("PR",)),)
    # In the order of RULE_FIELDS, without duplicate keywords.
    assert (news.action, news.directories, news.match) == (
        "read",
        ("News",),
        (("title", ("速報",)), ("url", ("/flash/",))),
    )
    assert feed.feed == "https://a.example/feed" and feed.directories is None
    assert several.directories == ("News", "Web News") and several.match is None


RULE = {"action": "hide", "scope": "all", "match": {"title": ["PR"]}}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"action": None}, "missing keys: action"),
        ({"scope": None}, "missing keys: scope"),
        ({"match": None}, "missing keys: match"),
        ({"extra": 1}, "unknown keys"),
        ({"fields": ["title"]}, "unknown keys in rules\\[0\\]: fields"),
        ({"keywords": ["PR"]}, "unknown keys in rules\\[0\\]: keywords"),
        ({"action": "delete"}, "action"),
        ({"match": "all"}, "only for read rules"),
        ({"match": "everything"}, "match must be all or a mapping"),
        ({"match": {}}, "match must be all or a mapping"),
        ({"match": ["PR"]}, "match must be all or a mapping"),
        ({"match": {"html": ["PR"]}}, "unknown keys in rules\\[0\\].match"),
        ({"match": {"title": []}}, "match.title"),
        ({"match": {"title": [""]}}, "match.title"),
        ({"match": {"title": [2024]}}, "quote numbers"),
        ({"match": {"title": "PR"}}, "match.title"),
        ({"scope": "everything"}, "scope"),
        ({"scope": {}}, "scope"),
        (
            {"scope": {"directory": "A", "feed": "https://a.example/feed"}},
            "scope",
        ),
        ({"scope": {"group": "A"}}, "unknown keys"),
        ({"scope": {"directory": " "}}, "directory"),
        ({"scope": {"directory": []}}, "directory"),
        ({"scope": {"directory": ["A", " "]}}, "directory"),
        ({"scope": {"directory": ["A", 1]}}, "directory"),
        ({"scope": {"feed": "not a url"}}, "feed"),
    ],
)
def test_invalid_rule(change, message):
    rule = {**RULE, **change}
    rule = {k: v for k, v in rule.items() if v is not None}
    with pytest.raises(ConfigError, match=message):
        make_config(rules=[rule])


def test_rules_must_be_a_list():
    with pytest.raises(ConfigError, match="rules must be a list"):
        make_config(rules=RULE)


def write_files(tmp_path: Path, config: str, feeds: str | None) -> tuple[Path, Path]:
    config_path, feeds_path = tmp_path / "config.yaml", tmp_path / "feeds.yaml"
    config_path.write_text(config, encoding="utf-8")
    if feeds is not None:
        feeds_path.write_text(feeds, encoding="utf-8")
    return config_path, feeds_path


def test_load_config_reads_settings_and_feeds(tmp_path):
    config = load_config(
        *write_files(
            tmp_path,
            "crawl:\n  concurrency: 3\n",
            "directories:\n  Tech:\n    - https://a.example/feed\n"
            "rules:\n  - action: read\n    scope: {directory: Tech}\n"
            "    match: {title: [x]}\n",
        )
    )
    assert config.crawl.concurrency == 3
    assert [(f.url, f.directory) for f in config.feeds] == [
        ("https://a.example/feed", "Tech")
    ]
    assert config.rules[0].directories == ("Tech",)


@pytest.mark.parametrize("key", ["directories", "ungrouped", "rules"])
def test_load_config_rejects_feed_keys_in_config_file(tmp_path, key):
    with pytest.raises(ConfigError, match=f"{key} belongs in the feeds file"):
        load_config(*write_files(tmp_path, f"{key}: []\n", ""))


def test_load_config_rejects_settings_in_feeds_file(tmp_path):
    with pytest.raises(ConfigError, match="unknown keys in feeds file .*: crawl"):
        load_config(*write_files(tmp_path, "", "crawl:\n  concurrency: 3\n"))


def test_load_config_requires_feeds_file(tmp_path):
    with pytest.raises(ConfigError, match="cannot read feeds file"):
        load_config(*write_files(tmp_path, "", None))


def test_load_config_accepts_empty_files(tmp_path):
    config = load_config(*write_files(tmp_path, "", ""))
    assert config.feeds == () and config.rules == ()


def test_load_config_rejects_non_mapping(tmp_path):
    with pytest.raises(ConfigError, match="feeds file .* must be a mapping"):
        load_config(*write_files(tmp_path, "", "- https://a.example/feed\n"))
