"""Channel waiters relinquish global capacity without losing job ownership."""

import asyncio

import pytest

from astrbot_plugin_selfie_image.generation.image_scheduler import ImageJobScheduler


async def wait_until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0)

    await asyncio.wait_for(poll(), timeout=1)


def test_parked_job_resumes_through_the_fair_queue():
    async def run():
        scheduler = ImageJobScheduler(1)
        capacity = asyncio.Event()
        release_busy = asyncio.Event()
        order = []

        async def parked():
            await scheduler.wait_without_slot(capacity.wait, timeout=1)
            order.append("resumed")
            return "parked"

        async def busy():
            order.append("busy")
            await release_busy.wait()

        async def queued():
            order.append("queued")

        tasks = []
        try:
            tasks.append(asyncio.create_task(scheduler.submit("parked", parked)))
            await wait_until(lambda: bool(scheduler._waiting))
            assert scheduler.snapshot_state() == {"limit": 1, "active": 0, "pending": 1, "queued_tasks": 1}
            tasks.append(asyncio.create_task(scheduler.submit("busy", busy)))
            await wait_until(lambda: order == ["busy"])
            tasks.append(asyncio.create_task(scheduler.submit("queued", queued)))
            await wait_until(lambda: "queued" in scheduler._pending)
            capacity.set()
            await wait_until(lambda: "parked" in scheduler._pending)
            assert order == ["busy"]
            release_busy.set()
            assert await asyncio.gather(*tasks) == ["parked", None, None]
            assert order == ["busy", "queued", "resumed"]
        finally:
            release_busy.set()
            await scheduler.aclose()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert scheduler.snapshot_state() == {"limit": 1, "active": 0, "pending": 0, "queued_tasks": 0}

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["channel", "global"])
@pytest.mark.parametrize("action", ["cancel", "close", "timeout", "submitter_cancel"])
def test_parked_job_cleanup_preserves_other_jobs_slots(phase, action):
    async def run():
        scheduler = ImageJobScheduler(1)
        capacity = asyncio.Event()
        release_busy = asyncio.Event()
        timeout_signal = asyncio.Event()
        resumed = []
        tasks = []

        async def parked():
            try:
                await scheduler.wait_without_slot(capacity.wait, timeout=.1 if action == "timeout" else 5)
                resumed.append(True)
            except asyncio.TimeoutError:
                timeout_signal.set()
                raise

        async def busy():
            await release_busy.wait()

        try:
            tasks.append(asyncio.create_task(scheduler.submit("parked", parked)))
            await wait_until(lambda: bool(scheduler._waiting))
            tasks.append(asyncio.create_task(scheduler.submit("busy", busy)))
            await wait_until(lambda: scheduler._active == 1)
            if phase == "global":
                capacity.set()
                await wait_until(lambda: "parked" in scheduler._pending)
            if action == "timeout":
                await asyncio.wait_for(timeout_signal.wait(), timeout=1)
                with pytest.raises(asyncio.TimeoutError):
                    await tasks[0]
            elif action == "close":
                await scheduler.aclose()
                with pytest.raises(asyncio.CancelledError):
                    await tasks[0]
            else:
                if action == "cancel":
                    await scheduler.cancel_task("parked")
                else:
                    tasks[0].cancel()
                with pytest.raises(asyncio.CancelledError):
                    await tasks[0]
            await wait_until(lambda: "parked" not in scheduler._running)
            assert not resumed and not scheduler._waiting
            assert "parked" not in scheduler._pending
            assert scheduler._active == (0 if action == "close" else 1)
            assert scheduler.snapshot_state()["pending"] == 0
            if action != "close":
                release_busy.set()
                await tasks[1]
        finally:
            release_busy.set()
            await scheduler.aclose()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert scheduler.snapshot_state() == {"limit": 1, "active": 0, "pending": 0, "queued_tasks": 0}

    asyncio.run(run())


def test_wait_exception_does_not_reacquire_or_double_release_capacity():
    async def run():
        scheduler = ImageJobScheduler(1)

        async def failure():
            raise ValueError("capacity failed")

        async def job():
            await scheduler.wait_without_slot(failure, timeout=1)

        try:
            with pytest.raises(ValueError, match="capacity failed"):
                await scheduler.submit("failed", job)
            await wait_until(lambda: not scheduler._running)
            assert scheduler._active == 0 and not scheduler._waiting
            assert await scheduler.submit("next", lambda: asyncio.sleep(0, result="ok")) == "ok"
        finally:
            await scheduler.aclose()

    asyncio.run(run())


def test_inherited_child_context_cannot_release_its_parent_slot():
    async def run():
        scheduler = ImageJobScheduler(1)

        async def wait():
            assert scheduler.snapshot_state()["active"] == 1
            assert not scheduler._waiting
            return "child"

        async def job():
            return await asyncio.create_task(scheduler.wait_without_slot(wait, timeout=1))

        try:
            assert await scheduler.submit("owner", job) == "child"
        finally:
            await scheduler.aclose()
        assert scheduler._active == 0

    asyncio.run(run())


def test_cancelling_resumed_job_retains_capacity_until_transport_cleanup_finishes():
    async def run():
        scheduler = ImageJobScheduler(1)
        capacity = asyncio.Event()
        resumed = asyncio.Event()
        cleanup_started = asyncio.Event()
        cleanup_done = asyncio.Event()
        tasks = []

        async def job():
            await scheduler.wait_without_slot(capacity.wait, timeout=1)
            resumed.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleanup_started.set()
                await cleanup_done.wait()
                raise

        try:
            tasks.append(asyncio.create_task(scheduler.submit("owner", job)))
            await wait_until(lambda: bool(scheduler._waiting))
            capacity.set()
            await asyncio.wait_for(resumed.wait(), timeout=1)
            await scheduler.cancel_task("owner")
            await asyncio.wait_for(cleanup_started.wait(), timeout=1)
            await scheduler.cancel_task("owner")
            assert scheduler._active == 1
            tasks.append(asyncio.create_task(scheduler.submit("next", lambda: asyncio.sleep(0, result="ok"))))
            await wait_until(lambda: "next" in scheduler._pending)
            assert not tasks[1].done()
            cleanup_done.set()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            assert await tasks[1] == "ok"
        finally:
            cleanup_done.set()
            await scheduler.aclose()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert scheduler._active == 0

    asyncio.run(run())


@pytest.mark.parametrize("hot_limit", [1, 3])
def test_simultaneous_resumptions_obey_hot_global_limit(hot_limit):
    async def run():
        scheduler = ImageJobScheduler(2)
        capacity = asyncio.Event()
        release = asyncio.Event()
        active = 0
        peak = 0
        tasks = []

        async def job():
            nonlocal active, peak
            await scheduler.wait_without_slot(capacity.wait, timeout=5)
            active += 1
            peak = max(peak, active)
            assert active <= hot_limit
            try:
                await release.wait()
            finally:
                active -= 1

        try:
            tasks = [asyncio.create_task(scheduler.submit("batch", job)) for _ in range(12)]
            await wait_until(lambda: len(scheduler._waiting) == 12)
            assert scheduler.snapshot_state() == {"limit": 2, "active": 0, "pending": 12, "queued_tasks": 1}
            scheduler.set_limit(hot_limit)
            capacity.set()
            await wait_until(lambda: active == hot_limit)
            assert scheduler.snapshot_state()["active"] == hot_limit
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)
            assert peak == hot_limit
        finally:
            release.set()
            await scheduler.aclose()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert scheduler._active == 0 and not scheduler._waiting

    asyncio.run(run())
