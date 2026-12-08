"""Shared runtime coordination for image generation jobs."""

from __future__ import annotations

import asyncio
import contextvars
import threading
import time
from collections.abc import Mapping
from typing import Any, Dict, List, Optional

from ..core.async_compat import to_thread_complete
from ..core.models import ImageModelTarget, normalize_channel_concurrency_limit
from ..core.providers import ImageReference


IMAGE_BATCH_REQUEST_COOLDOWN_SECONDS = 2.0
_IMAGE_JOB_ALREADY_SCHEDULED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "image_job_already_scheduled", default=False
)


class GenerationRuntimeService:
    """Coordinate scheduling, legacy batch slots and runtime shutdown."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._model_slots_lock = threading.RLock()
        self._model_slots_active: Dict[tuple[str, str], int] = {}
        self._model_slots_channel_limits: Dict[tuple[str, str], int] = {}
        self._model_slot_waiters: set[asyncio.Future] = set()

    @staticmethod
    def _model_slot_key(target: ImageModelTarget) -> tuple[str, str]:
        return (
            str(
                getattr(target, "channel_id", "")
                or getattr(target, "channel_name", "")
                or ""
            ).strip(),
            str(getattr(target, "model", "") or "").strip(),
        )

    @staticmethod
    def _channel_slot_limit(target: ImageModelTarget) -> int:
        extra = getattr(target, "extra", {}) or {}
        return normalize_channel_concurrency_limit(extra.get("channel_concurrency_limit"))

    def _channel_slot_limits(
        self, target: Optional[ImageModelTarget] = None,
    ) -> Dict[str, int]:
        """Resolve routing capacity under the slot lock, including live overrides."""
        config = getattr(self.plugin, "config", None)
        getter = getattr(config, "get_image_targets_for_mode", None)
        if callable(getter):
            # Random routing can use every candidate across concurrent shots.
            mode = "fixed" if getattr(config, "image_model_call_mode", "") == "fixed" else "sequence"
            targets = getter(mode)
        else:
            getter = getattr(config, "get_enabled_image_targets", None)
            targets = getter() if callable(getter) else []
        channel_limits = {
            self._model_slot_key(item)[0]: self._channel_slot_limit(item)
            for item in targets if all(self._model_slot_key(item))
        }
        # Explicit model/group routes can bypass global priority. Count only
        # their live slots, and honor hot limit updates without resetting usage.
        extra_limits = {
            key[0]: limit for key, limit in self._model_slots_channel_limits.items()
        }
        if target is not None and all(self._model_slot_key(target)):
            extra_limits[self._model_slot_key(target)[0]] = self._channel_slot_limit(target)
        getter = getattr(config, "get_enabled_image_targets", None)
        if extra_limits and callable(getter):
            for item in getter():
                key = self._model_slot_key(item)
                if all(key) and key[0] in extra_limits:
                    extra_limits[key[0]] = self._channel_slot_limit(item)
        for channel, limit in extra_limits.items():
            channel_limits.setdefault(channel, limit)
        return channel_limits

    def _model_slot_available(
        self, key: tuple[str, str], channel_limits: Dict[str, int],
    ) -> bool:
        channel_active = sum(
            count for (channel, _model), count in self._model_slots_active.items()
            if channel == key[0]
        )
        return channel_active < channel_limits[key[0]]

    def try_acquire_model_slot(self, target: ImageModelTarget) -> bool:
        key = self._model_slot_key(target)
        if not all(key):
            return True
        with self._model_slots_lock:
            channel_limits = self._channel_slot_limits(target)
            if not self._model_slot_available(key, channel_limits):
                return False
            self._model_slots_active[key] = self._model_slots_active.get(key, 0) + 1
            self._model_slots_channel_limits[key] = channel_limits[key[0]]
            return True

    def release_model_slot(self, target: ImageModelTarget) -> None:
        key = self._model_slot_key(target)
        if not all(key):
            return
        with self._model_slots_lock:
            active = self._model_slots_active.get(key, 0)
            if active <= 1:
                self._model_slots_active.pop(key, None)
                self._model_slots_channel_limits.pop(key, None)
            else:
                self._model_slots_active[key] = active - 1
            for waiter in self._model_slot_waiters:
                waiter.get_loop().call_soon_threadsafe(self._wake_model_slot_waiter, waiter)

    @staticmethod
    def _wake_model_slot_waiter(waiter: asyncio.Future) -> None:
        if not waiter.done():
            waiter.set_result(None)

    async def wait_for_model_slot(self, targets: List[ImageModelTarget], timeout: float) -> None:
        scheduler = getattr(self.plugin, "_image_scheduler", None)
        park = getattr(scheduler, "wait_without_slot", None)
        if callable(park):
            await park(lambda: self._wait_for_model_slot(targets, timeout), timeout=timeout)
        else:
            await self._wait_for_model_slot(targets, timeout)

    async def _wait_for_model_slot(self, targets: List[ImageModelTarget], timeout: float) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        while (remaining := deadline - loop.time()) > 0:
            with self._model_slots_lock:
                for target in targets:
                    key = self._model_slot_key(target)
                    if not all(key):
                        return
                    if self._model_slot_available(key, self._channel_slot_limits(target)):
                        return
                waiter = loop.create_future()
                self._model_slot_waiters.add(waiter)
            try:
                # Releases wake immediately; periodically recheck hot settings
                # without switching the task's visible waiting state.
                await asyncio.wait_for(waiter, timeout=min(remaining, 1.0))
            except asyncio.TimeoutError:
                pass
            finally:
                with self._model_slots_lock:
                    self._model_slot_waiters.discard(waiter)

    def model_concurrency_snapshot(self) -> Dict[str, int]:
        with self._model_slots_lock:
            channel_limits = self._channel_slot_limits()
            active = sum(self._model_slots_active.values())
        return {"active": active, "limit": sum(channel_limits.values())}

    def set_generation_stage(
        self,
        record_context: Optional[Mapping[str, Any]],
        stage: str,
        label: str,
    ) -> None:
        plugin = self.plugin
        if not isinstance(record_context, Mapping):
            return
        task_id = str(record_context.get("task_id") or "").strip()
        setter = getattr(plugin, "_set_web_image_task", None)
        if not task_id or not callable(setter):
            return
        try:
            setter(
                task_id,
                generation_stage=str(stage or "").strip(),
                generation_stage_label=str(label or "").strip(),
            )
        except Exception:
            return

    async def run_image_generation(
        self,
        prompt: str,
        aspect_ratio: str,
        resolution: str,
        refs: List[ImageReference],
        targets: Optional[List[ImageModelTarget]] = None,
        source: str = "command",
        audit_user_id: str = "",
        event: Any = None,
        original_prompt: str = "",
        max_attempts: Optional[int] = None,
        allow_compat_retry: bool = True,
        prompt_en_meta: Optional[Dict[str, Any]] = None,
        record_context: Optional[Mapping[str, Any]] = None,
        reference_selection: Optional[Mapping[str, Any]] = None,
        reference_fidelity: str = "",
    ) -> Dict[str, Any]:
        plugin = self.plugin
        if getattr(plugin, "_terminating", False):
            raise asyncio.CancelledError()
        checker = getattr(plugin, "_ensure_generation_available", None)
        if callable(checker):
            checker()
        context = dict(record_context) if isinstance(record_context, Mapping) else {}
        task_id = str(context.get("task_id") or "").strip()
        if task_id and not str(context.get("trace_id") or "").strip():
            task_getter = getattr(plugin, "get_web_image_task", None)
            if callable(task_getter):
                try:
                    task_snapshot = await asyncio.to_thread(task_getter, task_id)
                except Exception:
                    task_snapshot = None
                if isinstance(task_snapshot, Mapping):
                    trace_id = str(task_snapshot.get("trace_id") or "").strip()
                    if trace_id:
                        context["trace_id"] = trace_id
        record_context = context or record_context
        scheduler = getattr(plugin, "_image_scheduler", None)
        if scheduler is None or _IMAGE_JOB_ALREADY_SCHEDULED.get():
            return await plugin._run_image_generation_unscheduled(
                prompt, aspect_ratio, resolution, refs, targets, source, audit_user_id,
                event, original_prompt, max_attempts, allow_compat_retry, prompt_en_meta,
                record_context, reference_selection, reference_fidelity,
            )
        context = record_context if isinstance(record_context, Mapping) else {}
        task_id = str(context.get("task_id") or "").strip()
        if not task_id:
            task_id = f"direct-{id(asyncio.current_task())}"

        await to_thread_complete(plugin._set_generation_stage,
            record_context,
            "queue",
            "等待画布并发槽位" if source == "studio-run" else "等待图片并发槽位",
        )
        submitted_at = time.monotonic()

        async def run() -> Dict[str, Any]:
            slot_token = _IMAGE_JOB_ALREADY_SCHEDULED.set(True)
            try:
                await to_thread_complete(plugin._set_generation_stage,
                    record_context,
                    "generating",
                    "生成画布结果" if source == "studio-run" else "生成图片结果",
                )
                return await plugin._run_image_generation_unscheduled(
                    prompt, aspect_ratio, resolution, refs, targets, source, audit_user_id,
                    event, original_prompt, max_attempts, allow_compat_retry, prompt_en_meta,
                    record_context, reference_selection, reference_fidelity,
                    queue_wait_seconds=max(0.0, time.monotonic() - submitted_at),
                )
            finally:
                _IMAGE_JOB_ALREADY_SCHEDULED.reset(slot_token)

        return await scheduler.submit(task_id, run)

    def image_inflight_limit(self) -> int:
        plugin = self.plugin
        scheduler = getattr(plugin, "_image_scheduler", None)
        if scheduler is None:
            try:
                configured = int(getattr(getattr(plugin, "config", None), "image_max_concurrent_tasks", 5) or 5)
            except (TypeError, ValueError):
                configured = 5
            return max(1, min(10, configured))
        return max(1, min(10, int((scheduler._limit if hasattr(scheduler, "_limit") else 1) or 1)))

    def image_scheduler_snapshot(self) -> Dict[str, int]:
        plugin = self.plugin
        scheduler = getattr(plugin, "_image_scheduler", None)
        if scheduler is None:
            limit = plugin._image_inflight_limit()
            gate = getattr(plugin, "_image_batch_gate", None)
            active = max(0, limit - int(gate._value)) if gate is not None else 0
            channel_concurrency = self.model_concurrency_snapshot()
            return {
                "limit": limit,
                "active": active,
                "pending": 0,
                "queued_tasks": 0,
                "channel_active": channel_concurrency["active"],
                "channel_limit": channel_concurrency["limit"],
            }
        channel_concurrency = self.model_concurrency_snapshot()
        snapshot = getattr(scheduler, "snapshot_state", None)
        if callable(snapshot):
            return {
                **snapshot(),
                "channel_active": channel_concurrency["active"],
                "channel_limit": channel_concurrency["limit"],
            }
        return {
            "limit": int(getattr(scheduler, "_limit", plugin._image_inflight_limit()) or 1),
            "active": int(getattr(scheduler, "_active", 0) or 0),
            "pending": sum(len(queue) for queue in getattr(scheduler, "_pending", {}).values()),
            "queued_tasks": len(getattr(scheduler, "_round_robin", ())),
            "channel_active": channel_concurrency["active"],
            "channel_limit": channel_concurrency["limit"],
        }

    def image_batch_queue_expected(self, total: int = 1) -> bool:
        plugin = self.plugin
        scheduler = getattr(plugin, "_image_scheduler", None)
        if scheduler is not None:
            snapshot = plugin._image_scheduler_snapshot()
            if snapshot["active"] >= snapshot["limit"]:
                return True
        gate = getattr(plugin, "_image_batch_gate", None)
        if gate is not None:
            return int(getattr(gate, "_value", 0)) <= 0
        return False

    def ensure_image_batch_gate(self) -> asyncio.Semaphore:
        plugin = self.plugin
        gate = getattr(plugin, "_image_batch_gate", None)
        if gate is None or not isinstance(gate, asyncio.Semaphore):
            gate = asyncio.Semaphore(plugin._image_inflight_limit())
            plugin._image_batch_gate = gate
        plugin._selfie_batch_gate = gate
        return gate

    async def acquire_image_slot(self, task_id: str) -> Optional[asyncio.Semaphore]:
        plugin = self.plugin
        gate = plugin._ensure_image_batch_gate()
        while not plugin._task_cancel_requested(task_id):
            try:
                await asyncio.wait_for(gate.acquire(), timeout=1.0)
                return gate
            except asyncio.TimeoutError:
                continue
        return None

    def ensure_image_batch_cooldown_lock(self) -> asyncio.Lock:
        plugin = self.plugin
        lock = getattr(plugin, "_image_batch_cooldown_lock", None)
        if lock is None or not isinstance(lock, asyncio.Lock):
            plugin._image_batch_cooldown_lock = asyncio.Lock()
            lock = plugin._image_batch_cooldown_lock
        return lock

    async def wait_for_image_batch_cooldown(
        self, task_id: str, cooldown_seconds: float = IMAGE_BATCH_REQUEST_COOLDOWN_SECONDS
    ) -> bool:
        plugin = self.plugin
        lock = plugin._ensure_image_batch_cooldown_lock()
        async with lock:
            if plugin._task_cancel_requested(task_id):
                return False
            await asyncio.sleep(cooldown_seconds)
            return not plugin._task_cancel_requested(task_id)

    async def close_scheduler(self) -> None:
        scheduler = getattr(self.plugin, "_image_scheduler", None)
        if scheduler is not None:
            await scheduler.aclose()
