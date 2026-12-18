"""Fever API.

Reference: the original Fever API document (mirrored in the FreshRSS docs)
and FreshRSS p/api/fever.php for behavior clients depend on.
"""

import base64
import hmac
import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from ayame.config import AuthConfig, Config
from ayame.db import IN_IDS, LAST_REFRESHED_KEY, get_meta
from ayame.limits import TooLarge, declares_more_than, read_limited
from ayame.logutil import fields
from ayame.rules import RuleSet, recompute_hidden_items

log = logging.getLogger(__name__)

API_VERSION = 3
ITEMS_LIMIT = 50
ALL_ITEMS_GROUP = 0


# ASCII digits only: str.isdigit() also accepts "²" and "１", which int() either
# refuses or reads as another number. 19 digits are enough for any SQLite integer.
_INT = re.compile(r"-?[0-9]{1,19}")
SQLITE_INT_MAX = 2**63 - 1


def _int(value: str | None) -> int | None:
    """An integer SQLite can hold, or None for anything else."""
    if value is None or not _INT.fullmatch(value.strip()):
        return None
    number = int(value)
    return number if -SQLITE_INT_MAX - 1 <= number <= SQLITE_INT_MAX else None


def _ids(value: str | None, limit: int | None = None) -> list[int]:
    if not value:
        return []
    numbers = (_int(v) for v in value.split(","))
    ids = [n for n in numbers if n is not None and n >= 0]
    return ids[:limit] if limit is not None else ids


async def read_body(request: Request, limit: int) -> bytes:
    """Raises TooLarge for a body of more than `limit` bytes."""
    if declares_more_than(request.headers.get("content-length"), limit):
        raise TooLarge
    return await read_limited(request.stream(), limit)


async def read_params(request: Request, max_body_bytes: int) -> dict[str, str]:
    params = dict(request.query_params)
    # The key is as good as the password, and URLs end up in proxy logs and
    # browser history: it is accepted from the POST body only.
    params.pop("api_key", None)
    if request.method == "POST":
        body = (await read_body(request, max_body_bytes)).decode(
            "utf-8", errors="replace"
        )
        params.update(parse_qsl(body, keep_blank_values=True))
    return params


class FeverApi:
    def __init__(
        self,
        conn: sqlite3.Connection,
        config: Config,
        auth: AuthConfig,
        clock: Callable[[], float] = time.time,
    ):
        self.conn = conn
        self.config = config
        self.rules = RuleSet(config.rules)
        self.clock = clock
        self.api_key = auth.api_key

    async def endpoint(self, request: Request) -> Response:
        client = request.client.host if request.client else "unknown"
        try:
            # Read before authentication, so the size is limited for everyone.
            params = await read_params(request, self.config.server.max_body_bytes)
        except TooLarge:
            log.warning("fever request too large", extra=fields(client=client))
            return PlainTextResponse("Request body too large", status_code=413)
        log.debug(
            "fever request",
            extra=fields(
                method=request.method,
                params={k: v for k, v in params.items() if k != "api_key"},
            ),
        )
        if "refresh" in params:
            # Clients such as Reeder send it without api_key to ask the server to
            # crawl now. ayame crawls on its own schedule; answer as FreshRSS does,
            # before authentication, so it is not logged as a failed login.
            return PlainTextResponse("Not Implemented!", status_code=501)
        given = params.get("api_key", "").strip().lower()
        if not hmac.compare_digest(given.encode(), self.api_key.encode()):
            log.warning("fever auth failed", extra=fields(client=client))
            return JSONResponse({"api_version": API_VERSION, "auth": 0})
        return JSONResponse(self.handle(params))

    def handle(self, params: dict[str, str]) -> dict:
        reply: dict = {"api_version": API_VERSION, "auth": 1}

        if "mark" in params and "as" in params:
            self.mark(params)
        recently_read = params.get("unread_recently_read") == "1"
        if recently_read:
            self.unread_recently_read()

        reply["last_refreshed_on_time"] = int(
            get_meta(self.conn, LAST_REFRESHED_KEY) or 0
        )

        if "groups" in params:
            reply["groups"] = self.groups()
        if "feeds" in params:
            reply["feeds"] = self.feeds()
        if "groups" in params or "feeds" in params:
            reply["feeds_groups"] = self.feeds_groups()
        if "favicons" in params:
            reply["favicons"] = self.favicons()
        if "items" in params:
            reply["total_items"] = self.conn.execute(
                "SELECT COUNT(*) FROM items WHERE is_hidden = 0"
            ).fetchone()[0]
            reply["items"] = self.items(params)
        if "links" in params:
            reply["links"] = []
        if (
            "unread_item_ids" in params
            or recently_read
            or params.get("as") in ("read", "unread")
        ):
            reply["unread_item_ids"] = self.unread_item_ids()
        if "saved_item_ids" in params or params.get("as") in ("saved", "unsaved"):
            reply["saved_item_ids"] = self.saved_item_ids()
        return reply

    def groups(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, name FROM directories ORDER BY name"
        ).fetchall()
        return [{"id": r["id"], "title": r["name"]} for r in rows]

    def feeds_groups(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT directory_id, id FROM feeds WHERE directory_id IS NOT NULL ORDER BY directory_id, id"
        ).fetchall()
        grouped: dict[int, list[str]] = {}
        for r in rows:
            grouped.setdefault(r["directory_id"], []).append(str(r["id"]))
        return [
            {"group_id": gid, "feed_ids": ",".join(ids)} for gid, ids in grouped.items()
        ]

    def feeds(self) -> list[dict]:
        rows = self.conn.execute(
            """
            SELECT f.id, COALESCE(f.config_title, f.feed_title, f.url) AS title, f.url, f.site_url,
                   COALESCE(f.last_updated_at, 0) AS last_updated_at, fv.feed_id IS NOT NULL AS has_icon
            FROM feeds f LEFT JOIN favicons fv ON fv.feed_id = f.id
            WHERE f.is_virtual = 0 OR EXISTS (SELECT 1 FROM items i WHERE i.feed_id = f.id AND i.is_hidden = 0)
            ORDER BY f.id
            """
        ).fetchall()
        return [
            {
                "id": r["id"],
                "favicon_id": r["id"] if r["has_icon"] else 0,
                "title": r["title"],
                "url": r["url"],
                "site_url": r["site_url"] or "",
                "is_spark": 0,
                "last_updated_on_time": r["last_updated_at"],
            }
            for r in rows
        ]

    def favicons(self) -> list[dict]:
        rows = self.conn.execute(
            "SELECT feed_id, mime, data FROM favicons ORDER BY feed_id"
        ).fetchall()
        return [
            {
                "id": r["feed_id"],
                "data": f"{r['mime']};base64,{base64.b64encode(r['data']).decode()}",
            }
            for r in rows
        ]

    def items(self, params: dict[str, str]) -> list[dict]:
        where: list[str] = ["i.is_hidden = 0"]
        args: list = []
        order = "ORDER BY i.id ASC"

        # A list without one valid id selects nothing, not everything.
        if params.get("feed_ids"):
            feed_ids = _ids(params.get("feed_ids"))
            where.append(f"i.feed_id {IN_IDS}")
            args.append(json.dumps(feed_ids))
        elif params.get("group_ids"):
            group_ids = _ids(params.get("group_ids"))
            where.append(
                f"i.feed_id IN (SELECT id FROM feeds WHERE directory_id {IN_IDS})"
            )
            args.append(json.dumps(group_ids))

        max_id = _int(params.get("max_id"))
        with_ids = _ids(params.get("with_ids"), ITEMS_LIMIT)
        since_id = _int(params.get("since_id"))
        if max_id is not None:
            where.append("i.id < ?")
            args.append(max_id)
            order = "ORDER BY i.id DESC"
        elif "with_ids" in params:
            where.append(f"i.id {IN_IDS}")
            args.append(json.dumps(with_ids))
        elif since_id is not None:
            where.append("i.id > ?")
            args.append(since_id)

        sql = "SELECT i.* FROM items i WHERE " + " AND ".join(where)
        sql += f" {order} LIMIT {ITEMS_LIMIT}"
        rows = self.conn.execute(sql, args).fetchall()
        return [
            {
                "id": r["id"],
                "feed_id": r["feed_id"],
                "title": r["title"] or "",
                "author": r["author"] or "",
                "html": r["html"] or "",
                "url": r["url"] or "",
                "is_saved": r["is_saved"],
                "is_read": r["is_read"],
                "created_on_time": r["published_at"],
            }
            for r in rows
        ]

    def unread_item_ids(self) -> str:
        rows = self.conn.execute(
            "SELECT id FROM items WHERE is_read = 0 AND is_hidden = 0 ORDER BY id"
        ).fetchall()
        return ",".join(str(r["id"]) for r in rows)

    def saved_item_ids(self) -> str:
        rows = self.conn.execute(
            "SELECT id FROM items WHERE is_saved = 1 AND is_hidden = 0 ORDER BY id"
        ).fetchall()
        return ",".join(str(r["id"]) for r in rows)

    def mark(self, params: dict[str, str]) -> None:
        kind, state = params["mark"].lower(), params["as"].lower()
        now = int(self.clock())
        if "id" in params and _int(params["id"]) is not None:
            ids = [_int(params["id"])]
        else:
            ids = _ids(params.get("with_ids"))
        before = _int(params.get("before")) or 0

        if kind == "item" and state in ("read", "unread") and ids:
            if state == "read":
                self.conn.execute(
                    f"UPDATE items SET is_read = 1, read_at = ? WHERE is_read = 0 AND id {IN_IDS}",
                    (now, json.dumps(ids)),
                )
            else:
                self.conn.execute(
                    f"UPDATE items SET is_read = 0, read_at = NULL WHERE id {IN_IDS}",
                    (json.dumps(ids),),
                )
        elif kind == "item" and state == "saved" and ids:
            # Starred items are never hidden.
            self.conn.execute(
                f"UPDATE items SET is_saved = 1, is_hidden = 0 WHERE id {IN_IDS}",
                (json.dumps(ids),),
            )
        elif kind == "item" and state == "unsaved" and ids:
            self.conn.execute(
                f"UPDATE items SET is_saved = 0 WHERE id {IN_IDS}",
                (json.dumps(ids),),
            )
            # Now the rules apply to them: an item a rule hides goes away now.
            recompute_hidden_items(self.conn, self.rules, ids)
        elif kind in ("feed", "group") and state == "read" and ids:
            target = ids[0]
            # Hidden items are not shown to the client: it has not read them.
            sql = (
                "UPDATE items SET is_read = 1, read_at = ? "
                "WHERE is_read = 0 AND is_hidden = 0"
            )
            args: list = [now]
            if before > 0:
                sql += " AND fetched_at <= ?"
                args.append(before)
            if kind == "feed":
                sql += " AND feed_id = ?"
                args.append(target)
            elif target != ALL_ITEMS_GROUP:
                sql += " AND feed_id IN (SELECT id FROM feeds WHERE directory_id = ?)"
                args.append(target)
            self.conn.execute(sql, args)

    def unread_recently_read(self) -> None:
        since = int(self.clock()) - int(
            self.config.fever.unread_recently_read_minutes * 60
        )
        self.conn.execute(
            "UPDATE items SET is_read = 0, read_at = NULL WHERE is_read = 1 AND read_at >= ?",
            (since,),
        )
