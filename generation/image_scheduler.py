"""Fair, cancellable image-shot scheduler shared by every image entry point."""

from __future__ import annotations

import asyncio
import contextvars
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Deque, Dict, Optional

from ..core.async_compat import cancel_task_once


@dataclass
class _ImageJob:
    """One deferred image shot owned by a command or web task."""

    task_id: str
    run: Callable[[], Awaitable[Any]]
    future: asyncio.Future[Any]
    worker: Optional[asyncio.Task[Any]] = None
    slot_held: bool = False
    resume_future: Optional[asyncio.Future[None]] = None


class ImageJobScheduler:
    """Dispatch image jobs fairly while preserving one global live capacity.

    Jobs are stored per task and dispatched round-robin. A cancellation removes
    pending shots and sends cancellation into an in-flight async transport;
    callers do not receive a freed slot until that transport unwinds.
    """

    def __init__(self, limit: int) -> None:
        try:
            configured = int(limit or 5)
        except (TypeError, ValueError):
            configured = 5
        self._limit = max(1, min(10, configured))
        self._pending: Dict[str, Deque[_ImageJob]] = {}
        self._round_robin: Deque[str] = deque()
        self._running: Dict[str, set[asyncio.Task[Any]]] = {}
        self._waiting: Dict[asyncio.Task[Any], _ImageJob] = {}
        self._current_job: contextvars.ContextVar[Optional[_ImageJob]] = contextvars.ContextVar(
            "image_scheduler_job", default=None,
        )
        self._active = 0
        self._wake = asyncio.Event()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._dispatcher: Optional[asyncio.Task[None]] = None
        self._closed = False

    def set_limit(self, limit: int) -> None:
        """Update capacity in place so existing jobs retain the same scheduler."""
        try:
            configured = int(limit or 5)
        except (TypeError, ValueError):
            configured = 5

        def apply_limit() -> None:
            self._limit = max(1, min(10, configured))
            self._wake.set()

        loop = self._loop
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if loop is not None and loop.is_running() and current_loop is not loop:
            loop.call_soon_threadsafe(apply_limit)
        else:
            apply_limit()

    async def submit(self, task_id: str, run: Callable[[], Awaitable[Any]]) -> Any:
        """Queue one shot and return its result when the fair scheduler runs it."""
        if self._closed:
            raise RuntimeError("image scheduler is closed")
        loop = asyncio.get_running_loop()
        if self._loop is None:
            self._loop = loop
        elif self._loop is not loop:
            raise RuntimeError("image scheduler must run on one event loop")
        future: asyncio.Future[Any] = loop.create_future()
        key = str(task_id or "").strip() or "anonymous"
        job = _ImageJob(task_id=key, run=run, future=future)
        self._enqueue(job)
        try:
            return await future
        except asyncio.CancelledError:
            cancel_task_once(job.worker)
            self._wake.set()
            raise

    def _enqueue(self, job: _ImageJob) -> None:
        self._pending.setdefault(job.task_id, deque()).append(job)
        if job.task_id not in self._round_robin:
            self._round_robin.append(job.task_id)
        self._ensure_dispatcher()
        self._wake.set()

    async def wait_without_slot(
        self, wait: Callable[[], Awaitable[Any]], *, timeout: float,
    ) -> Any:
        """Park a channel waiter, then fairly reacquire its global slot."""
        job = self._current_job.get()
        worker = asyncio.current_task()
        # A child task inherits context but must not release its owner's slot.
        if job is None or job.worker is not worker or not job.slot_held:
            return await wait()
        job.slot_held = False
        self._active -= 1
        self._waiting[worker] = job
        job.resume_future = asyncio.get_running_loop().create_future()
        self._wake.set()

        async def wait_and_resume() -> Any:
            result = await wait()
            if self._closed:
                raise asyncio.CancelledError()
            self._waiting.pop(worker, None)
            self._enqueue(job)
            await job.resume_future
            return result

        try:
            # Channel waiting and global re-admission share the fallback deadline.
            return await asyncio.wait_for(wait_and_resume(), timeout=max(0.0, timeout))
        finally:
            self._waiting.pop(worker, None)
            queue = self._pending.get(job.task_id)
            if queue and job in queue:
                queue.remove(job)
                if not queue:
                    self._pending.pop(job.task_id, None)
                    self._round_robin = deque(key for key in self._round_robin if key != job.task_id)
            job.resume_future = None
            self._wake.set()

    async def aclose(self) -> None:
        """Reject new work and await cancellation of every live transport."""
        self._closed = True
        for queue in self._pending.values():
            for job in queue:
                job.future.cancel()
        self._pending.clear()
        self._round_robin.clear()
        workers = [task for tasks in self._running.values() for task in tasks]
        for task in workers:
            cancel_task_once(task)
        self._wake.set()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        if self._dispatcher is not None:
            await self._dispatcher

    async def cancel_task(self, task_id: str) -> None:
        """Cancel all queued and running work owned by one task."""
        key = str(task_id or "").strip()
        queue = self._pending.pop(key, deque())
        while queue:
            job = queue.popleft()
            if not job.future.done():
                job.future.cancel()
        self._round_robin = deque(item for item in self._round_robin if item != key)
        for running in list(self._running.get(key, set())):
            cancel_task_once(running)
        self._wake.set()
        await asyncio.sleep(0)

    async def snapshot(self) -> Dict[str, int]:
        """Return current resource state for task dashboards and tests."""
        return self.snapshot_state()

    def snapshot_state(self) -> Dict[str, int]:
        waiting = tuple(self._waiting.values())
        return {
            "limit": self._limit,
            "active": self._active,
            "pending": sum(len(queue) for queue in tuple(self._pending.values())) + len(waiting),
            "queued_tasks": len(set(tuple(self._round_robin)) | {job.task_id for job in waiting}),
        }

    def _ensure_dispatcher(self) -> None:
        if self._dispatcher is None or self._dispatcher.done():
            self._dispatcher = asyncio.create_task(self._dispatch(), name="selfie-image-scheduler")

    async def _dispatch(self) -> None:
        while True:
            while self._active < self._limit:
                job = self._next_job()
                if job is None:
                    break
                self._active += 1
                job.slot_held = True
                if job.resume_future is not None:
                    job.resume_future.set_result(None)
                    continue
                running = asyncio.create_task(self._run(job))
                job.worker = running
                self._running.setdefault(job.task_id, set()).add(running)
                running.add_done_callback(lambda task, job=job: self._finish_job(job, task))
            self._wake.clear()
            if self._active == 0 and not self._round_robin:
                return
            await self._wake.wait()

    def _next_job(self) -> Optional[_ImageJob]:
        while self._round_robin:
            task_id = self._round_robin.popleft()
            queue = self._pending.get(task_id)
            if not queue:
                self._pending.pop(task_id, None)
                continue
            job = queue.popleft()
            if queue:
                self._round_robin.append(task_id)
            else:
                self._pending.pop(task_id, None)
            if job.future.cancelled() or (job.resume_future is not None and job.resume_future.cancelled()):
                continue
            return job
        return None

    def _finish_job(self, job: _ImageJob, worker: asyncio.Task[Any]) -> None:
        # A task cancelled before its first step never enters _run's finally.
        if worker.cancelled() and not job.future.done():
            job.future.cancel()
        running = self._running.get(job.task_id)
        if running is not None:
            running.discard(worker)
            if not running:
                self._running.pop(job.task_id, None)
        if job.slot_held:
            job.slot_held = False
            self._active = max(0, self._active - 1)
        self._wake.set()

    async def _run(self, job: _ImageJob) -> None:
        token = self._current_job.set(job)
        try:
            result = await job.run()
            if not job.future.done():
                job.future.set_result(result)
        except asyncio.CancelledError:
            if not job.future.done():
                job.future.cancel()
            raise
        except Exception as exc:
            if not job.future.done():
                job.future.set_exception(exc)
        finally:
            self._current_job.reset(token)
