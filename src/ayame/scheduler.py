"""Run the crawler on a cron schedule."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from zoneinfo import ZoneInfo

from croniter import croniter

from ayame.logutil import fields

log = logging.getLogger(__name__)


def next_run(schedule: str, timezone: str, now: datetime | None = None) -> datetime:
    tz = ZoneInfo(timezone)
    base = (now or datetime.now(tz)).astimezone(tz)
    return croniter(schedule, base).get_next(datetime)


async def run_scheduler(
    schedule: str,
    timezone: str,
    job: Callable[[], Awaitable[object]],
    run_at_start: bool = False,
    max_skipped_runs: int = 0,
) -> None:
    """Start the job at every cron tick, and once right away if run_at_start. A job that overruns
    does not delay later ticks; the job itself decides whether to skip (the crawler skips while
    its previous run is going), and returns False when it did.

    After max_skipped_runs skipped runs in a row (0: any number), the run that is going is taken
    for stuck: the scheduler stops with an error at the next tick, instead of skipping for ever.
    """
    tasks: set[asyncio.Task] = set()
    skipped = 0

    async def guarded() -> None:
        nonlocal skipped
        try:
            ran = await job()
        except Exception:
            log.exception("crawl failed")
            ran = True
        skipped = skipped + 1 if ran is False else 0

    def start() -> None:
        task = asyncio.create_task(guarded())
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    try:
        if run_at_start:
            log.info("crawl at startup")
            start()
        while True:
            when = next_run(schedule, timezone)
            log.info("next crawl scheduled", extra=fields(at=when.isoformat()))
            # asyncio.sleep may wake up slightly early. Firing before `when` would make the
            # next next_run() return the same tick again, so sleep until it has really passed.
            while (delay := (when - datetime.now(when.tzinfo)).total_seconds()) > 0:
                await asyncio.sleep(delay)
            if 0 < max_skipped_runs <= skipped:
                raise RuntimeError(
                    f"the last {skipped} crawls were skipped: the crawl that is"
                    " running seems stuck (see crawl.max_skipped_runs)"
                )
            start()
    finally:
        for task in tasks:
            task.cancel()
