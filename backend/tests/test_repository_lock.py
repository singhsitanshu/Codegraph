"""Per-repository write lock behavior that needs no database."""

import asyncio
import gc
from contextlib import suppress

import pytest

from app.graph import repository_lock
from app.graph.repository_lock import repository_write_lock


@pytest.fixture(autouse=True)
def no_leaked_locks():
    yield
    gc.collect()
    assert len(repository_lock._locks) == 0


async def _contend(repo_name: str) -> int:
    """Run overlapping holders and return how many ever held the lock at once."""

    active = peak = 0

    async def hold() -> None:
        nonlocal active, peak
        async with repository_write_lock(repo_name):
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0)
            active -= 1

    await asyncio.gather(*(hold() for _ in range(5)))
    return peak


def test_one_holder_at_a_time_in_each_event_loop() -> None:
    # A contended asyncio.Lock refuses to be used from a second event loop.
    for _ in range(3):
        assert asyncio.run(_contend("owner/repository")) == 1


def test_different_repositories_do_not_wait_for_each_other() -> None:
    async def scenario() -> None:
        async with repository_write_lock("owner/a"):
            async with asyncio.timeout(1), repository_write_lock("owner/b"):
                pass

    asyncio.run(scenario())


def test_cancelled_holder_and_waiter_release_the_lock() -> None:
    async def hold_forever() -> None:
        async with repository_write_lock("owner/repository"):
            await asyncio.Event().wait()

    async def scenario() -> None:
        holder = asyncio.create_task(hold_forever())
        waiter = asyncio.create_task(hold_forever())
        await asyncio.sleep(0)
        for task in (waiter, holder):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        async with asyncio.timeout(1), repository_write_lock("owner/repository"):
            pass

    asyncio.run(scenario())
