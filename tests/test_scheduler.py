import asyncio
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from starlette.testclient import TestClient

import ayame.app
import ayame.scheduler
from ayame.app import create_app
from ayame.scheduler import next_run, run_scheduler
from tests.conftest import AUTH, make_config


def fast_clock(monkeypatch):
    """A clock that asyncio.sleep moves forward at once. Returns it and the real sleep."""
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
    return clock, real_sleep


def test_early_wakeup_does_not_fire_twice(monkeypatch):
    clock, real_sleep = fast_clock(monkeypatch)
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


def test_failing_job_does_not_stop_later_ticks(monkeypatch, caplog):
    clock, real_sleep = fast_clock(monkeypatch)
    fired: list[datetime] = []

    async def job():
        fired.append(clock["now"])
        raise RuntimeError("boom")

    async def main():
        task = asyncio.create_task(run_scheduler("* * * * *", "UTC", job))
        while len(fired) < 3:
            await real_sleep(0)
        task.cancel()

    asyncio.run(main())
    assert len({t.replace(second=0, microsecond=0) for t in fired}) == 3
    assert caplog.text.count("crawl failed") >= 2


def test_scheduler_ends_with_the_error_when_there_is_no_next_run():
    # The config refuses such a schedule. If the scheduler still stops, it is with
    # an exception, which the app reports (see below).
    async def job():
        pass

    with pytest.raises(ValueError):
        asyncio.run(run_scheduler("0 0 30 2 *", "UTC", job))


def test_app_reports_a_scheduler_that_stopped(tmp_path, monkeypatch, caplog):
    async def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ayame.app, "run_scheduler", broken)
    failures: list[int] = []
    config = make_config(database={"path": str(tmp_path / "ayame.db")})
    app = create_app(config, AUTH, on_scheduler_failure=lambda: failures.append(1))
    # Leaving the block shuts the app down: that must work after the failure too.
    with TestClient(app) as client:
        assert client.post("/fever/?api").json()["auth"] == 0
    assert failures == [1]
    assert "scheduler stopped" in caplog.text
    assert "RuntimeError: boom" in caplog.text


def test_app_does_not_report_a_scheduler_cancelled_at_shutdown(tmp_path, caplog):
    failures: list[int] = []
    config = make_config(
        database={"path": str(tmp_path / "ayame.db")}, crawl={"on_startup": False}
    )
    app = create_app(config, AUTH, on_scheduler_failure=lambda: failures.append(1))
    with TestClient(app) as client:
        client.post("/fever/?api")
    assert failures == []
    assert "scheduler stopped" not in caplog.text
