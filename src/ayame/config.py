"""Loading and validating the YAML configuration."""

import hashlib
import ipaddress
import math
import zoneinfo
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_args

import yaml
from croniter import croniter

from ayame import PROJECT_URL, __version__
from ayame.scheduler import next_run
from ayame.urlkey import is_http_url, url_key

EMAIL_ENV = "AYAME_EMAIL"
PASSWORD_ENV = "AYAME_PASSWORD"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class FeedEntry:
    url: str
    title: str | None
    directory: str | None


@dataclass(frozen=True)
class DynamicOpml:
    url: str
    directory: str | None
    # Feeds in this OPML that are never subscribed, compared with url_key.
    exclude: tuple[str, ...] = ()

    def excluded_keys(self) -> frozenset[str]:
        return frozenset(url_key(u) for u in self.exclude)


RULE_ACTIONS = ("read", "hide")
RULE_FIELDS = ("title", "url")


@dataclass(frozen=True)
class Rule:
    """Marks matching items as read on arrival, or hides them from the Fever API.

    match is None for every item, otherwise (field, keywords) pairs: an item
    matches when any keyword is contained in its field, for any of the fields.
    The scope is the whole subscription when both directories and feed are None.
    """

    action: str
    match: tuple[tuple[str, tuple[str, ...]], ...] | None
    directories: tuple[str, ...] | None = None
    feed: str | None = None


@dataclass(frozen=True)
class AuthConfig:
    email: str
    password: str

    @property
    def api_key(self) -> str:
        return hashlib.md5(f"{self.email}:{self.password}".encode()).hexdigest()


@dataclass(frozen=True)
class CrawlConfig:
    schedule: str = "0 * * * *"
    on_startup: bool = True
    timezone: str = "UTC"
    # A crawl is skipped while the previous one is running. After this many
    # skipped in a row, that one is taken for stuck and ayame exits. 0: never.
    max_skipped_runs: int = 3
    concurrency: int = 10
    per_host_concurrency: int = 2
    # For each step of a request: connecting, and every read of the response.
    timeout_seconds: float = 30.0
    # For one request as a whole, redirects included. Not retried when it runs out.
    total_timeout_seconds: float = 120.0
    max_retries: int = 3
    backoff_base_seconds: float = 1.0
    max_retry_after_seconds: float = 300.0
    # Feeds, OPML and site pages larger than this, after decompression, fail.
    max_response_bytes: int = 10 * 1024 * 1024
    # Loopback, private and other non-global addresses are refused unless true.
    allow_private_addresses: bool = False
    user_agent: str = f"ayame/{__version__} (+{PROJECT_URL})"


@dataclass(frozen=True)
class ItemsConfig:
    initial_unread_days: int | None = 7
    future_tolerance_hours: float = 24.0
    sanitize: bool = True


@dataclass(frozen=True)
class RetentionConfig:
    days: int = 90
    keep_saved: bool = True


@dataclass(frozen=True)
class ArchiveConfig:
    feed_title: str = "archived"


@dataclass(frozen=True)
class FaviconConfig:
    enabled: bool = True
    retry_days: float = 7.0
    max_bytes: int = 32 * 1024


@dataclass(frozen=True)
class FeverConfig:
    unread_recently_read_minutes: float = 60.0


@dataclass(frozen=True)
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8080
    # Larger Fever API request bodies are refused with 413, before authentication.
    max_body_bytes: int = 1024 * 1024
    # Proxies whose X-Forwarded-For is trusted: comma-separated addresses or
    # networks, or "*". Empty: trust none.
    forwarded_allow_ips: str = "127.0.0.1,::1"

    def trusted_proxies(self) -> list[str]:
        return [p.strip() for p in self.forwarded_allow_ips.split(",") if p.strip()]


@dataclass(frozen=True)
class DatabaseConfig:
    path: str = "/data/ayame.db"
    busy_timeout_ms: int = 5000


@dataclass(frozen=True)
class LogConfig:
    level: str = "INFO"


@dataclass(frozen=True)
class Config:
    feeds: tuple[FeedEntry, ...] = ()
    dynamic_opml: tuple[DynamicOpml, ...] = ()
    rules: tuple[Rule, ...] = ()
    crawl: CrawlConfig = field(default_factory=CrawlConfig)
    items: ItemsConfig = field(default_factory=ItemsConfig)
    retention: RetentionConfig = field(default_factory=RetentionConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    favicon: FaviconConfig = field(default_factory=FaviconConfig)
    fever: FeverConfig = field(default_factory=FeverConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    database: DatabaseConfig = field(default_factory=DatabaseConfig)
    log: LogConfig = field(default_factory=LogConfig)


# Subscriptions live in the feeds file, everything else in the config file.
FEED_KEYS = frozenset({"directories", "ungrouped", "rules"})
SETTINGS_KEYS = frozenset(
    {
        "crawl",
        "items",
        "retention",
        "archive",
        "favicon",
        "fever",
        "server",
        "database",
        "log",
    }
)


def load_config(config_path: str | Path, feeds_path: str | Path) -> Config:
    settings = _load_yaml(config_path, "config")
    feeds = _load_yaml(feeds_path, "feeds")
    misplaced = sorted(map(str, set(settings) & FEED_KEYS))
    if misplaced:
        raise ConfigError(
            f"{config_path}: {', '.join(misplaced)} belongs in the feeds file"
            f" ({feeds_path})"
        )
    _reject_unknown(settings, SETTINGS_KEYS, f"config file {config_path}")
    _reject_unknown(feeds, FEED_KEYS, f"feeds file {feeds_path}")
    return parse_config({**settings, **feeds})


def _load_yaml(path: str | Path, kind: str) -> dict:
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(f"cannot read {kind} file {path}: {e}") from e
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise ConfigError(f"invalid YAML in {path}: {e}") from e
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{kind} file {path} must be a mapping")
    return raw


def parse_config(raw: Any) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config must be a mapping")
    _reject_unknown(raw, FEED_KEYS | SETTINGS_KEYS, "top level")

    feeds, dynamic_opml = _parse_subscriptions(
        raw.get("directories"), raw.get("ungrouped")
    )
    config = Config(
        feeds=feeds,
        dynamic_opml=dynamic_opml,
        rules=_parse_rules(raw.get("rules")),
        crawl=_section(CrawlConfig, raw.get("crawl"), "crawl"),
        items=_section(ItemsConfig, raw.get("items"), "items"),
        retention=_section(RetentionConfig, raw.get("retention"), "retention"),
        archive=_section(ArchiveConfig, raw.get("archive"), "archive"),
        favicon=_section(FaviconConfig, raw.get("favicon"), "favicon"),
        fever=_section(FeverConfig, raw.get("fever"), "fever"),
        server=_section(ServerConfig, raw.get("server"), "server"),
        database=_section(DatabaseConfig, raw.get("database"), "database"),
        log=_section(LogConfig, raw.get("log"), "log"),
    )
    _validate(config)
    return config


def _reject_unknown(mapping: dict, known: set[str], where: str) -> None:
    unknown = set(mapping) - known
    if unknown:
        raise ConfigError(
            f"unknown keys in {where}: {', '.join(sorted(map(str, unknown)))}"
        )


def load_auth(env: Mapping[str, str]) -> AuthConfig:
    """Credentials come from the environment so the config file can be kept in git."""
    email, password = env.get(EMAIL_ENV, ""), env.get(PASSWORD_ENV, "")
    missing = [
        name
        for name, value in ((EMAIL_ENV, email), (PASSWORD_ENV, password))
        if not value
    ]
    if missing:
        raise ConfigError(f"environment variables are not set: {', '.join(missing)}")
    return AuthConfig(email=email, password=password)


def _parse_feed_item(raw: Any, directory: str | None, where: str) -> FeedEntry:
    if isinstance(raw, str):
        raw = {"url": raw}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: each feed must be a mapping with url")
    _reject_unknown(raw, {"url", "title"}, where)
    url, title = raw.get("url"), raw.get("title")
    if not isinstance(url, str) or not is_http_url(url):
        raise ConfigError(f"{where}: invalid feed url: {url!r}")
    if title is not None and not isinstance(title, str):
        raise ConfigError(f"{where}: title must be a string")
    return FeedEntry(url=url.strip(), title=title, directory=directory)


def _parse_opml_item(raw: dict, directory: str | None, where: str) -> DynamicOpml:
    _reject_unknown(raw, {"opml", "exclude"}, where)
    url = raw.get("opml")
    exclude = raw.get("exclude") or []
    if not isinstance(url, str) or not is_http_url(url):
        raise ConfigError(f"{where}: invalid opml url: {url!r}")
    if not isinstance(exclude, list) or not all(
        isinstance(u, str) and is_http_url(u) for u in exclude
    ):
        raise ConfigError(f"{where}: exclude must be a list of feed urls: {url}")
    return DynamicOpml(
        url=url.strip(),
        directory=directory,
        exclude=tuple(u.strip() for u in exclude),
    )


def _parse_subscriptions(
    directories: Any, ungrouped: Any
) -> tuple[tuple[FeedEntry, ...], tuple[DynamicOpml, ...]]:
    """Each list holds feeds (a URL, or a mapping with url) and dynamic OPML (a
    mapping with opml). The OPML keep the order they are written in, directories
    first, then ungrouped: it is their priority (see sync)."""
    lists: list[tuple[str | None, Any, str]] = []
    if directories is not None:
        if not isinstance(directories, dict):
            raise ConfigError("directories must be a mapping of directory name to list")
        for name, items in directories.items():
            if not isinstance(name, str) or not name.strip():
                raise ConfigError(f"invalid directory name: {name!r}")
            lists.append((name, items, f"directories.{name}"))
    if ungrouped is not None:
        lists.append((None, ungrouped, "ungrouped"))

    feeds: list[FeedEntry] = []
    opmls: list[DynamicOpml] = []
    for directory, items, where in lists:
        if not isinstance(items, list):
            raise ConfigError(f"{where} must be a list")
        for item in items:
            if isinstance(item, dict) and "opml" in item:
                opmls.append(_parse_opml_item(item, directory, where))
            else:
                feeds.append(_parse_feed_item(item, directory, where))

    seen: dict[str, FeedEntry] = {}
    for entry in feeds:
        key = url_key(entry.url)
        if key in seen:
            raise ConfigError(f"feed is written twice: {seen[key].url} and {entry.url}")
        seen[key] = entry
    seen_opml: set[str] = set()
    for opml in opmls:
        if opml.url in seen_opml:
            raise ConfigError(f"opml is written twice: {opml.url}")
        seen_opml.add(opml.url)
    return tuple(feeds), tuple(opmls)


def _parse_rules(raw: Any) -> tuple[Rule, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ConfigError("rules must be a list")
    return tuple(_parse_rule(item, f"rules[{i}]") for i, item in enumerate(raw))


def _parse_rule(raw: Any, where: str) -> Rule:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: each rule must be a mapping")
    keys = {"action", "scope", "match"}
    _reject_unknown(raw, keys, where)
    missing = sorted(keys - set(raw))
    if missing:
        raise ConfigError(f"{where}: missing keys: {', '.join(missing)}")

    action = raw["action"]
    if action not in RULE_ACTIONS:
        raise ConfigError(
            f"{where}.action must be one of {', '.join(RULE_ACTIONS)}: {action!r}"
        )

    match = _parse_match(raw["match"], f"{where}.match")
    if match is None and action != "read":
        raise ConfigError(
            f"{where}.match: all is only for read rules: to drop a whole feed,"
            " exclude it from its OPML or remove it from feeds.yaml"
        )

    directories, feed = _parse_rule_scope(raw["scope"], f"{where}.scope")
    return Rule(action=action, match=match, directories=directories, feed=feed)


def _parse_match(
    raw: Any, where: str
) -> tuple[tuple[str, tuple[str, ...]], ...] | None:
    """Returns (field, keywords) pairs, or None for every item."""
    if raw == "all":
        return None
    if not isinstance(raw, dict) or not raw:
        raise ConfigError(
            f"{where} must be all or a mapping of {', '.join(RULE_FIELDS)}"
            f" to keywords: {raw!r}"
        )
    _reject_unknown(raw, set(RULE_FIELDS), where)
    pairs = []
    for field in RULE_FIELDS:
        if field not in raw:
            continue
        keywords = raw[field]
        if (
            not isinstance(keywords, list)
            or not keywords
            or not all(isinstance(k, str) and k.strip() for k in keywords)
        ):
            raise ConfigError(
                f"{where}.{field} must be a non-empty list of non-empty strings"
                " (quote numbers)"
            )
        pairs.append((field, tuple(dict.fromkeys(keywords))))
    return tuple(pairs)


def _parse_rule_scope(
    raw: Any, where: str
) -> tuple[tuple[str, ...] | None, str | None]:
    """Returns (directories, feed). Both None means all feeds."""
    if raw == "all":
        return None, None
    if not isinstance(raw, dict) or len(raw) != 1:
        raise ConfigError(
            f"{where} must be all, {{directory: name}}, {{directory: [names]}}"
            f" or {{feed: url}}: {raw!r}"
        )
    _reject_unknown(raw, {"directory", "feed"}, where)
    if "directory" in raw:
        directory = raw["directory"]
        names = directory if isinstance(directory, list) else [directory]
        if not names or not all(isinstance(n, str) and n.strip() for n in names):
            raise ConfigError(f"{where}.directory is invalid: {directory!r}")
        return tuple(dict.fromkeys(names)), None
    feed = raw["feed"]
    if not isinstance(feed, str) or not is_http_url(feed):
        raise ConfigError(f"{where}.feed is not a valid feed url: {feed!r}")
    return None, feed.strip()


def _section[T](cls: type[T], raw: Any, name: str) -> T:
    if raw is None:
        return cls()
    if not isinstance(raw, dict):
        raise ConfigError(f"{name} must be a mapping")
    fields = cls.__dataclass_fields__  # type: ignore[attr-defined]
    _reject_unknown(raw, set(fields), name)
    values = {}
    for key, value in raw.items():
        # A setting may be null only if its type says so (int | None).
        nullable = type(None) in get_args(fields[key].type)
        values[key] = _coerce(value, fields[key].default, f"{name}.{key}", nullable)
    return cls(**values)


def _coerce(value: Any, default: Any, where: str, nullable: bool = False) -> Any:
    if value is None:
        if nullable:
            return None
        raise ConfigError(f"{where} must not be null")
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{where} must be true or false")
        return value
    if isinstance(default, int):
        # A bool is an int too: true would be taken for 1.
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        raise ConfigError(f"{where} must be an integer")
    if isinstance(default, float):
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            # YAML reads .inf and .nan as floats. They pass any comparison with
            # 0, and int() of them raises long after startup.
            if not math.isfinite(value):
                raise ConfigError(f"{where} must be a finite number")
            return float(value)
        raise ConfigError(f"{where} must be a number")
    if isinstance(default, str):
        if isinstance(value, str):
            return value
        raise ConfigError(f"{where} must be a string")
    return value


def _validate(config: Config) -> None:
    c = config.crawl
    try:
        zoneinfo.ZoneInfo(c.timezone)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError) as e:
        raise ConfigError(f"crawl.timezone is unknown: {c.timezone!r}") from e
    if not croniter.is_valid(c.schedule):
        raise ConfigError(
            f"crawl.schedule is not a valid cron expression: {c.schedule!r}"
        )
    try:
        # A valid expression may still name a date that never comes (February 30).
        next_run(c.schedule, c.timezone)
    except ValueError as e:
        raise ConfigError(f"crawl.schedule never runs: {c.schedule!r} ({e})") from e
    positives = {
        "crawl.concurrency": c.concurrency,
        "crawl.per_host_concurrency": c.per_host_concurrency,
        "crawl.timeout_seconds": c.timeout_seconds,
        "crawl.total_timeout_seconds": c.total_timeout_seconds,
        "crawl.max_response_bytes": c.max_response_bytes,
        "favicon.max_bytes": config.favicon.max_bytes,
        "server.max_body_bytes": config.server.max_body_bytes,
    }
    for name, value in positives.items():
        if value <= 0:
            raise ConfigError(f"{name} must be greater than 0")
    non_negatives = {
        "crawl.max_skipped_runs": c.max_skipped_runs,
        "crawl.max_retries": c.max_retries,
        "crawl.backoff_base_seconds": c.backoff_base_seconds,
        "crawl.max_retry_after_seconds": c.max_retry_after_seconds,
        "items.future_tolerance_hours": config.items.future_tolerance_hours,
        "retention.days": config.retention.days,
        "favicon.retry_days": config.favicon.retry_days,
        "fever.unread_recently_read_minutes": config.fever.unread_recently_read_minutes,
        "database.busy_timeout_ms": config.database.busy_timeout_ms,
    }
    if config.items.initial_unread_days is not None:
        non_negatives["items.initial_unread_days"] = config.items.initial_unread_days
    for name, value in non_negatives.items():
        if value < 0:
            raise ConfigError(f"{name} must not be negative")
    if not config.archive.feed_title.strip():
        raise ConfigError("archive.feed_title must not be empty")
    if not 0 < config.server.port < 65536:
        raise ConfigError("server.port must be between 1 and 65535")
    proxies = config.server.trusted_proxies()
    for proxy in proxies:
        if proxy == "*" and len(proxies) == 1:
            continue
        try:
            ipaddress.ip_network(proxy, strict=False)
        except ValueError as e:
            raise ConfigError(
                "server.forwarded_allow_ips must be a comma-separated list of"
                f" IP addresses or networks: {proxy!r}"
            ) from e
    if config.log.level.upper() not in (
        "DEBUG",
        "INFO",
        "WARNING",
        "ERROR",
        "CRITICAL",
    ):
        raise ConfigError(f"log.level is unknown: {config.log.level!r}")
