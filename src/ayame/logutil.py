"""Structured logging: one JSON object per line on stdout.

Write the message as a fixed event name and pass the variable parts as fields:

    log.info("crawl finished", extra=fields(ok=120, failed=2))
"""

import json
import logging
import sys
from datetime import datetime
from typing import Any

# Keys set by the formatter itself; fields with these names would overwrite them.
_RESERVED = {"time", "level", "logger", "message", "exception"}


def fields(**values: Any) -> dict[str, dict[str, Any]]:
    clash = _RESERVED & values.keys()
    if clash:
        raise ValueError(f"reserved log field names: {sorted(clash)}")
    return {"fields": values}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created)
            .astimezone()
            .isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        data.update(getattr(record, "fields", {}))
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


def setup_logging(level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level.upper(), handlers=[handler], force=True)
    # httpx logs every request at INFO, and httpcore every step of it (connect,
    # TLS, headers, body...) at DEBUG: too much with thousands of feeds. With
    # DEBUG, "feed crawled" logs one line per feed instead.
    quiet = max(logging.WARNING, logging.getLogger().level)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(quiet)
