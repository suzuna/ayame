import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import ayame.scheduler
from ayame.scheduler import next_run, run_scheduler


def test_early_wakeup_does_not_fire_twice(monkeypatch):
    utc = ZoneInfo("UTC")
    clock = {"now": datetime(2026, 12, 9, 10, 0, 30, tzinfo=utc)}

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"].astimezone(tz) if tz else clock["now"]

    real_sleep = asyncio.sleep

    async def early_sleep(seconds):
        # Let the started job run first, then wake up 1ms early like a real event loop sometimes does.
        await real_sleep(0)
        clock["now"] += timedelta(seconds=max(seconds - 0.001, 0.0005))

    monkeypatch.setattr(ayame.scheduler, "datetime", FakeDatetime)
    monkeypatch.setattr(ayame.scheduler.asyncio, "sleep", early_sleep)
    fired: list[datetime] = []

    async def job():
        fired.append(clock["now"])

    async def main():
        task = asyncio.create_task(run_scheduler("* * * * *", "UTC", job))
        while len(fired) < 3:
            await real_sleep(0)
        task.cancel()

    asyncio.run(main())
    minutes = [t.replace(second=0, microsecond=0) for t in fired]
    assert len(set(minutes)) == len(minutes) == 3
    assert all(t.second == 0 for t in fired), fired


def test_next_run_uses_timezone():
    tokyo = ZoneInfo("Asia/Tokyo")
    now = datetime(2026, 12, 9, 8, 59, tzinfo=tokyo)
    assert next_run("0 9 * * *", "Asia/Tokyo", now) == datetime(
        2026, 12, 9, 9, 0, tzinfo=tokyo
    )
    # 09:00 UTC is 18:00 in Tokyo.
    assert next_run("0 9 * * *", "UTC", now).astimezone(tokyo).hour == 18


def test_next_run_every_30_minutes():
    utc = ZoneInfo("UTC")
    now = datetime(2026, 12, 9, 10, 31, tzinfo=utc)
    assert next_run("*/30 * * * *", "UTC", now) == datetime(
        2026, 12, 9, 11, 0, tzinfo=utc
    )


@pytest.mark.parametrize("run_at_start, expected", [(True, 1), (False, 0)])
def test_run_at_start(monkeypatch, run_at_start, expected):
    real_sleep = asyncio.sleep

    async def never(seconds):
        await asyncio.Event().wait()  # the first cron tick never comes

    monkeypatch.setattr(ayame.scheduler.asyncio, "sleep", never)
    calls: list[int] = []

    async def job():
        calls.append(1)

    async def main():
        task = asyncio.create_task(
            run_scheduler("0 0 1 1 *", "UTC", job, run_at_start=run_at_start)
        )
        for _ in range(5):
            await real_sleep(0)
        task.cancel()

    asyncio.run(main())
    assert len(calls) == expected
