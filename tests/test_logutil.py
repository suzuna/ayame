import json
import logging
import sys
from datetime import datetime

import pytest

from ayame.logutil import JsonFormatter, fields


def make_record(msg, *args, exc_info=None, **extra):
    record = logging.LogRecord(
        "ayame.test", logging.INFO, __file__, 1, msg, args, exc_info
    )
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_line_with_fields():
    record = make_record("feed failed", **fields(url="https://例.example/", count=2))
    line = JsonFormatter().format(record)
    assert "\n" not in line
    data = json.loads(line)
    assert data["level"] == "INFO"
    assert data["logger"] == "ayame.test"
    assert data["message"] == "feed failed"
    assert data["url"] == "https://例.example/"
    assert data["count"] == 2
    assert "例" in line  # not escaped
    # ISO 8601 with a UTC offset, e.g. 2026-12-09T22:00:00.123+09:00
    assert datetime.fromisoformat(data["time"]).utcoffset() is not None


def test_printf_style_messages_from_other_libraries():
    data = json.loads(
        JsonFormatter().format(make_record("Started server process [%d]", 42))
    )
    assert data["message"] == "Started server process [42]"


def test_exception_is_included():
    try:
        raise ValueError("boom")
    except ValueError:
        record = make_record("crawl failed", exc_info=sys.exc_info())
    data = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in data["exception"]


def test_unserializable_values_become_strings():
    data = json.loads(JsonFormatter().format(make_record("x", **fields(value={1, 2}))))
    assert isinstance(data["value"], str)


def test_reserved_field_names_are_rejected():
    with pytest.raises(ValueError, match="message"):
        fields(message="oops")


@pytest.mark.parametrize("level", ["DEBUG", "INFO", "ERROR"])
def test_http_libraries_are_quiet(level):
    from ayame.logutil import setup_logging

    root = logging.getLogger()
    saved = root.level, root.handlers[:]
    try:
        setup_logging(level)
        expected = max(logging.WARNING, logging.getLevelName(level))
        for name in ("httpx", "httpcore"):
            assert logging.getLogger(name).level == expected
            assert not logging.getLogger(name).isEnabledFor(logging.INFO)
        # Loggers below httpcore, such as httpcore.http11, follow it.
        assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.DEBUG)
    finally:
        root.setLevel(saved[0])
        root.handlers[:] = saved[1]
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.NOTSET)
