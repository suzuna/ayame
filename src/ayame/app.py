"""The ASGI app: Fever API endpoint plus the crawl scheduler in the same process."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable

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
    config: Config,
    auth: AuthConfig,
    start_scheduler: bool = True,
    on_scheduler_failure: Callable[[], None] | None = None,
) -> Starlette:
    """on_scheduler_failure is called if the scheduler stops on its own: the API
    would go on answering while nothing is crawled any more, so the caller
    should shut the process down."""
    conn = connect(config.database.path, config.database.busy_timeout_ms)
    sync_config(conn, config)
    # Rules may have changed since the last run.
    recompute_hidden(conn, RuleSet(config.rules))
    fever = FeverApi(conn, config, auth)

    def scheduler_done(task: asyncio.Task) -> None:
        # The scheduler runs until it is cancelled at shutdown. Nobody awaits it
        # before that, so without this its exception would stay unseen.
        if task.cancelled():
            return
        log.critical("scheduler stopped", exc_info=task.exception())
        if on_scheduler_failure is not None:
            on_scheduler_failure()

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
                    max_skipped_runs=config.crawl.max_skipped_runs,
                )
            )
            scheduler.add_done_callback(scheduler_done)
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.cancel()
                # Its own failure, if any, was logged when it stopped.
                with contextlib.suppress(asyncio.CancelledError, Exception):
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
