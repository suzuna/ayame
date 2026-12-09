"""The ASGI app: Fever API endpoint plus the crawl scheduler in the same process."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

from starlette.applications import Starlette
from starlette.routing import Route

from ayame.config import AuthConfig, Config
from ayame.crawler import Crawler
from ayame.db import connect
from ayame.fetcher import Fetcher
from ayame.fever import FeverApi
from ayame.rules import RuleSet, recompute_hidden
from ayame.scheduler import run_scheduler
from ayame.sync import sync_config

log = logging.getLogger(__name__)


def create_app(
    config: Config, auth: AuthConfig, start_scheduler: bool = True
) -> Starlette:
    conn = connect(config.database.path, config.database.busy_timeout_ms)
    sync_config(conn, config)
    # Rules may have changed since the last run.
    recompute_hidden(conn, RuleSet(config.rules))
    fever = FeverApi(conn, config, auth)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        fetcher = Fetcher(config.crawl)
        crawler = Crawler(conn, config, fetcher)
        app.state.crawler = crawler
        scheduler = None
        if start_scheduler:
            scheduler = asyncio.create_task(
                run_scheduler(
                    config.crawl.schedule,
                    config.crawl.timezone,
                    crawler.run,
                    run_at_start=config.crawl.on_startup,
                )
            )
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await scheduler
            await fetcher.aclose()
            conn.close()

    routes = [
        Route("/fever/", fever.endpoint, methods=["GET", "POST"]),
        Route("/fever", fever.endpoint, methods=["GET", "POST"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.conn = conn
    return app
