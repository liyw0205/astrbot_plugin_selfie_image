"""Command-task creation and lifecycle orchestration."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any, Dict, Optional

from astrbot.api import logger

from ..core.async_compat import to_thread_complete
from ..core.providers import ImageReference
from ..core.utils import event_user_id, new_trace_id, redact_sensitive_data, redact_sensitive_text
from ..features.access_policy import quota_error_message
from .generation_results import build_task_terminal_state
from .request_identity import generation_request_key, generation_scope
from .task_diagnostics import sync_completed_task_record_diagnostics


async def start_command_task_async(plugin: Any, event: Any, **kwargs: Any) -> Any:
    """Prepare durable task state off-loop; start its coroutine on the bot loop."""
    prepared = None

    def prepare():
        nonlocal prepared
        prepared = plugin.start_command_image_task(event, _start_runtime=False, **kwargs)
        return prepared

    try:
        return await to_thread_complete(prepare)
    finally:
        if isinstance(prepared, Mapping) and prepared.get("status") == "queued" and not prepared.get("deduplicated"):
            task_id = str(prepared.get("task_id") or "")
            plugin._start_runtime_generation(
                task_id, plugin._run_command_image_task(task_id, event, kwargs["runner"]),
            )


class GenerationTaskService:
    """Own command-task lifecycle decisions while delegating storage to the plugin."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    def quota_error_message(self, event: Any, requested_count: int = 1) -> str:
        plugin = self.plugin
        permission_error = plugin._permission_denied_message(event)
        if permission_error:
            return permission_error
        status = plugin._access_status(event)
        status["allowed"] = True
        user_id = event_user_id(event)
        lock = getattr(plugin, "_quota_reservation_lock", None)
        if lock is None:
            lock = threading.RLock()
            plugin._quota_reservation_lock = lock
        reservations = getattr(plugin, "_quota_reservations", {})
        with lock:
            reserved = sum(
                int(item.get("count") or 0)
                for item in reservations.values()
                if str(item.get("user_id") or "") == user_id
            )
        return quota_error_message(
            status,
            plugin._current_usage_stats(),
            enabled=plugin.config.image_enable_daily_limit,
            limit=plugin.config.image_daily_limit_count,
            requested_count=max(1, int(requested_count or 1)),
            reserved_count=reserved,
        )

    def reserve_quota_for_task(
        self,
        task_id: str,
        event: Any,
        requested_count: int,
        *,
        media_type: str = "image",
    ) -> str:
        plugin = self.plugin
        count = max(1, int(requested_count or 1))
        if not bool(getattr(plugin.config, "image_enable_daily_limit", False)):
            return ""
        status = plugin._access_status(event)
        if status.get("unlimited") or not status.get("allowed"):
            return ""
        user_id = event_user_id(event)
        reservation_lock = getattr(plugin, "_quota_reservation_lock", None)
        if reservation_lock is None:
            reservation_lock = threading.RLock()
            plugin._quota_reservation_lock = reservation_lock
        reservations = getattr(plugin, "_quota_reservations", None)
        if reservations is None:
            reservations = {}
            plugin._quota_reservations = reservations
        usage_lock = getattr(plugin, "_usage_lock", None)
        if usage_lock is None:
            usage_lock = threading.RLock()
            plugin._usage_lock = usage_lock
        with reservation_lock, usage_lock:
            stats = plugin._current_usage_stats()
            reserved = sum(
                int(item.get("count") or 0)
                for item in reservations.values()
                if str(item.get("user_id") or "") == user_id
            )
            limit = int(getattr(plugin.config, "image_daily_limit_count", 0) or 0)
            error = quota_error_message(
                status,
                stats,
                enabled=True,
                limit=limit,
                requested_count=count,
                reserved_count=reserved,
            )
            if error:
                return error
            reservations[str(task_id)] = {
                "user_id": user_id,
                "count": count,
                "created_ts": time.time(),
            }
        return ""

    def release_quota_reservation(self, task_id: str) -> None:
        plugin = self.plugin
        lock = getattr(plugin, "_quota_reservation_lock", None)
        reservations = getattr(plugin, "_quota_reservations", None)
        released = None
        if lock is not None and reservations is not None:
            with lock:
                released = reservations.pop(str(task_id or ""), None)
        task_lock = getattr(plugin, "_web_task_lock", None)
        tasks = getattr(plugin, "_web_tasks", None)
        if task_lock is None or not isinstance(tasks, dict):
            return
        tid = str(task_id or "").strip()
        if not tid:
            return
        with task_lock:
            task = tasks.get(tid)
            if not isinstance(task, dict):
                return
            if released is None and not task.get("quota_reserved") and task.get("quota_released"):
                return
            task["quota_reserved"] = 0
            task["quota_released"] = True
            task["quota_released_ts"] = time.time()
            task["updated_ts"] = time.time()
            task["updated_at"] = plugin._web_task_timestamp()
            plugin._mark_web_task_snapshot_dirty_locked()
        plugin._persist_web_tasks_locked()

    def cancel_image_task(
        self,
        task_id: str,
        *,
        session_key: str = "",
        is_admin: bool = False,
    ) -> str:
        plugin = self.plugin
        tid = str(task_id or "").strip()
        if not tid:
            raise ValueError("请提供任务ID")
        with plugin._web_task_lock:
            task = plugin._web_tasks.get(tid)
            if not task:
                raise ValueError("任务不存在或已清理")
            owner = str(task.get("owner_session") or "")
            if owner and session_key and owner != session_key and not is_admin:
                raise PermissionError("不能取消其他会话的生图任务")
            reconcile = getattr(plugin, "_reconcile_task_terminal_evidence_locked", None)
            changed = bool(reconcile(task, persist=False)) if callable(reconcile) else False
            status = str(task.get("status") or "")
            capabilities = plugin.task_operation_capabilities(task)
            if capabilities["is_terminal"]:
                message = f"这单已经结束了（{status}），不用再取消"
            elif not capabilities["can_cancel"] and task.get("cancel_requested"):
                message = f"已请求取消 {tid}，任务将在安全边界停止"
            else:
                changed = True
                task["cancel_requested"] = True
                scheduler = getattr(plugin, "_image_scheduler", None)
                if scheduler is not None:
                    loop = getattr(plugin, "loop", None)
                    if loop is not None and loop.is_running():
                        def schedule_cancel() -> None:
                            cancel = loop.create_task(scheduler.cancel_task(tid))
                            cancel.add_done_callback(plugin._log_scheduler_cancel_error)
                        loop.call_soon_threadsafe(schedule_cancel)
                now = time.time()
                runtime_task = getattr(plugin, "_runtime_generation_tasks", {}).get(tid)
                if runtime_task is None:
                    task["status"] = "cancelled"
                    task["success"] = False
                    task["error"] = "任务已取消"
                    task["finished_ts"] = now
                    task["finished_at"] = plugin._web_task_timestamp()
                    plugin._log_task_lifecycle_event(
                        str(task.get("task_id") or tid),
                        str(task.get("trace_id") or ""),
                        plugin._task_media_type(task),
                        status.strip().lower(),
                        "cancelled",
                    )
                task["updated_ts"] = now
                task["updated_at"] = plugin._web_task_timestamp()
                plugin._mark_web_task_snapshot_dirty_locked()
                message = "已立即取消 " + tid if runtime_task is None else f"已请求取消 {tid}，任务将在安全边界停止"
        if changed:
            plugin._persist_web_tasks_locked()
        return message

    @staticmethod
    def log_scheduler_cancel_error(future: asyncio.Future) -> None:
        if not future.cancelled():
            exc = future.exception()
            if exc is not None:
                logger.error("[SelfieImage] 取消图片请求失败: %s", exc)

    def task_cancel_requested(self, task_id: str) -> bool:
        plugin = self.plugin
        with plugin._web_task_lock:
            task = plugin._web_tasks.get(task_id)
            return bool(task and task.get("cancel_requested"))

    def mark_task_delivery_failed(self, task_id: str, error: str) -> None:
        plugin = self.plugin
        tid = str(task_id or "").strip()
        if not tid:
            return
        message = redact_sensitive_text(str(error or "生成成功但发送失败"))[:800]
        lifecycle_event = None
        with plugin._web_task_lock:
            task = plugin._web_tasks.get(tid)
            if not isinstance(task, dict):
                return
            previous_status = str(task.get("status") or "").strip().lower()
            result = task.get("result") if isinstance(task.get("result"), dict) else {}
            result = dict(result)
            result.update(
                {
                    "success": False,
                    "status": "delivery_failed",
                    "generation_success": True,
                    "delivery_success": False,
                    "delivery_failed": True,
                    "error": message,
                }
            )
            task.update(
                {
                    "status": "delivery_failed",
                    "success": False,
                    "generation_success": True,
                    "delivery_success": False,
                    "delivery_failed": True,
                    "error": message,
                    "result": result,
                    "finished_ts": time.time(),
                    "finished_at": plugin._web_task_timestamp(),
                }
            )
            task["updated_ts"] = task["finished_ts"]
            task["updated_at"] = task["finished_at"]
            plugin._mark_web_task_snapshot_dirty_locked()
            current_status = str(task.get("status") or "").strip().lower()
            if previous_status != current_status:
                lifecycle_event = (
                    str(task.get("task_id") or tid),
                    str(task.get("trace_id") or ""),
                    plugin._task_media_type(task),
                    previous_status,
                    current_status,
                )
        plugin._persist_web_tasks_locked()
        if lifecycle_event:
            plugin._log_task_lifecycle_event(*lifecycle_event)

    def start_command_image_task(
        self,
        event: Any,
        *,
        source: str,
        summary: Dict[str, Any],
        runner: Any,
        reference_images: Optional[Iterable[ImageReference]] = None,
        _start_runtime: bool = True,
    ) -> Dict[str, Any]:
        plugin = self.plugin
        session_key = plugin._session_key(event)
        request_summary = dict(summary or {})
        request_summary.setdefault("source", str(source or "").strip())
        if "user_prompt" not in request_summary and "raw_original_prompt" in request_summary:
            request_summary["user_prompt"] = str(request_summary.get("raw_original_prompt") or "")
        if "user_prompt" in request_summary:
            request_summary["user_prompt"], _, _ = plugin._parse_prompt_options(request_summary["user_prompt"])
        request_summary["owner_user_id"] = event_user_id(event)
        if not request_summary.get("requested_model"):
            request_summary["requested_model"] = plugin._get_session_model_override(event)
        request_summary["owner_origin"] = str(getattr(event, "unified_msg_origin", "") or "")
        force_regenerate = bool(request_summary.get("force_regenerate") or request_summary.get("force"))
        # LLM paraphrases share a delivered-message key. Explicit command
        # services retain their parameter-sensitive fingerprint contract.
        request_key = generation_request_key(plugin, event) if str(source).startswith("llm-generate-") else ""
        fingerprint = plugin._request_fingerprint(request_summary, session_key, reference_images)
        with plugin._web_task_lock:
            checker = getattr(plugin, "_ensure_generation_available", None)
            if callable(checker):
                checker()
            elif getattr(plugin, "_terminating", False):
                raise RuntimeError("插件正在卸载，无法提交新任务")
            if request_key:
                for existing in plugin._web_tasks.values():
                    if existing.get("request_key") == request_key:
                        return redact_sensitive_data({**existing, "deduplicated": True})
            if not force_regenerate:
                duplicate = plugin._find_recent_duplicate_task_locked(fingerprint)
                if duplicate and duplicate.get("owner_session") == session_key:
                    duplicate["deduplicated"] = True
                    return redact_sensitive_data(duplicate)
            plugin._web_task_seq += 1
            task_id = f"cmd-{int(time.time() * 1000)}-{plugin._web_task_seq}"
            trace_id = new_trace_id("gen")
            now = time.time()
            media_type = "image"
            requested_count = max(1, int(request_summary.get("requested_count") or request_summary.get("count") or 1))
            quota_error = plugin._reserve_quota_for_task(
                task_id,
                event,
                requested_count,
                media_type=media_type,
            )
            reservation_lock = getattr(plugin, "_quota_reservation_lock", None)
            if reservation_lock is None:
                reservation_lock = threading.RLock()
                plugin._quota_reservation_lock = reservation_lock
            reservations = getattr(plugin, "_quota_reservations", {})
            with reservation_lock:
                reserved_count = int((reservations.get(task_id) or {}).get("count") or 0)
            stage_group_key = "reference"
            initial_mode = ""
            if source in {"command-raw-text-to-image"}:
                initial_mode = "text2img"
            elif source in {"command-raw-image-to-image"}:
                initial_mode = "img2img"
            ref_images_arg = reference_images if reference_images is not None else request_summary.get("reference_images")
            try:
                ref_count_initial = len(ref_images_arg) if ref_images_arg is not None and not isinstance(ref_images_arg, (str, bytes)) else int(request_summary.get("reference_image_count") or 0)
            except (TypeError, ValueError):
                ref_count_initial = 0
            if not initial_mode and ref_count_initial >= 0 and ("reference_image_count" in request_summary or ref_images_arg is not None):
                initial_mode = "img2img" if ref_count_initial > 0 else "text2img"
            plugin._web_tasks[task_id] = {
                "queue_reason": "任务已提交，等待开始执行",
                "stage_started_ts": now,
                "stage_group_key": stage_group_key,
                "generation_mode": initial_mode,
                "task_id": task_id,
                "trace_id": trace_id,
                "status": "failed" if quota_error else "queued",
                "success": False if quota_error else None,
                "error": quota_error,
                "created_ts": now,
                "updated_ts": now,
                "created_at": plugin._web_task_timestamp(),
                "updated_at": plugin._web_task_timestamp(),
                "request_data": redact_sensitive_data(request_summary),
                "result": None,
                "source": source,
                "owner_session": session_key,
                "owner_user_id": event_user_id(event),
                "owner_generation_scope": generation_scope(plugin, event),
                "cancel_requested": False,
                "request_fingerprint": fingerprint,
                "request_key": request_key,
                "deduplicated": False,
                "quota_reserved": reserved_count,
                "quota_released": not bool(reserved_count),
                "quota_released_ts": now if not reserved_count else None,
                "quota_error": quota_error,
                "user_notification_status": "pending",
                "user_notification_reason": "",
                **plugin._task_runtime_defaults(),
                **plugin._task_progress_defaults(requested_count),
                "generation_stage": "preflight",
                "generation_stage_label": "准备图片任务",
            }
            plugin._prune_web_tasks_locked()
            plugin._mark_web_task_snapshot_dirty_locked()
        plugin._persist_web_tasks_locked()
        initial_status = "failed" if quota_error else "queued"
        plugin._log_task_lifecycle_event(task_id, trace_id, media_type, "", initial_status)
        plugin._log_task_notification_event(task_id, trace_id, media_type, "message", "", "pending")
        if quota_error:
            return plugin.get_web_image_task(task_id)
        if _start_runtime:
            plugin._start_runtime_generation(task_id, plugin._run_command_image_task(task_id, event, runner))
        return plugin.get_web_image_task(task_id)

    async def await_command_image_task(self, task: Mapping[str, Any]) -> Dict[str, Any]:
        plugin = self.plugin
        task_id = str(task.get("task_id") or "").strip()
        if not task_id:
            return {"success": False, "error": "任务创建失败"}
        runtime_task = getattr(plugin, "_runtime_generation_tasks", {}).get(task_id)
        if runtime_task is not None:
            try:
                await asyncio.shield(runtime_task)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[SelfieImage] 等待任务 {task_id} 失败: {exc}")
        try:
            completed = await asyncio.to_thread(plugin.get_web_image_task, task_id)
        except Exception as exc:
            return {"success": False, "error": redact_sensitive_text(str(exc))}
        result = completed.get("result")
        if isinstance(result, dict):
            return dict(result)
        return {
            "success": bool(completed.get("success")),
            "error": str(completed.get("error") or "任务没有返回结果"),
        }

    async def run_command_image_task(self, task_id: str, event: Any, runner: Any) -> None:
        plugin = self.plugin
        if plugin._task_cancel_requested(task_id):
            await plugin._ensure_task_failure_record(
                task_id,
                error="任务已取消",
                cancelled=True,
                stage="cancelled",
            )
            await to_thread_complete(plugin._release_quota_reservation, task_id)
            await to_thread_complete(plugin._set_task_notification_status, task_id, "not_sent", "任务在开始生成前已取消")
            await to_thread_complete(plugin._set_web_image_task,
                task_id,
                status="cancelled",
                success=False,
                generation_stage="cancelled",
                generation_stage_label="已取消",
                error="任务已取消",
                finished_ts=time.time(),
                finished_at=plugin._web_task_timestamp(),
            )
            return
        with plugin._web_task_lock:
            task_meta = dict(plugin._web_tasks.get(task_id) or {})
        try:
            await to_thread_complete(
                plugin._set_web_image_task,
                task_id,
                status="running",
                started_ts=time.time(),
                started_at=plugin._web_task_timestamp(),
                generation_stage="preflight",
                generation_stage_label="准备图片任务",
            )
            if plugin._task_cancel_requested(task_id):
                raise RuntimeError("任务已取消")
            result = await runner(task_id)
            with plugin._web_task_lock:
                requested_count = int((plugin._web_tasks.get(task_id) or {}).get("requested_count") or 1)
            result = redact_sensitive_data(result)
            terminal = build_task_terminal_state(
                result,
                requested_count=requested_count,
                cancel_requested=plugin._task_cancel_requested(task_id),
            )
            result = terminal["result"]
            success = terminal["success"]
            generation_success = terminal["generation_success"]
            delivery_unknown = terminal["delivery_unknown"]
            delivery_failed = terminal["delivery_failed"]
            error = redact_sensitive_text(terminal["error"])
            cancelled_result = terminal["cancelled_result"]
            notification_status = plugin._task_notification_status(task_id)
            if delivery_unknown:
                await to_thread_complete(plugin._set_task_notification_status, task_id, "unknown", "消息投递结果未知")
            elif cancelled_result:
                await to_thread_complete(plugin._set_task_notification_status, task_id, "not_sent", "任务已取消，未发送生成结果")
            elif notification_status in {"", "pending"}:
                await to_thread_complete(plugin._set_task_notification_status, task_id, "unknown", "任务完成但未收到消息投递回执")
            wait_commits = getattr(plugin, "_wait_for_record_commits", None)
            if callable(wait_commits):
                await wait_commits(task_id)
            try:
                await asyncio.to_thread(sync_completed_task_record_diagnostics, plugin, task_id)
            except Exception:
                pass
            # Keep the complete effective revision with the successful record,
            # not only the transient tool/task summary. A later edit must start
            # from that revision, never from the first pre-edit user prompt.
            summary = task_meta.get("request_data") or {}
            patcher = getattr(plugin, "_prompt_record_patch", None)
            record_getter = getattr(plugin, "get_record_for_web", None)
            if generation_success and callable(patcher) and callable(record_getter):
                with plugin._web_task_lock:
                    record_ids = list((plugin._web_tasks.get(task_id) or {}).get("record_ids") or result.get("record_ids") or [])
                for record_id in record_ids:
                    record = await asyncio.to_thread(record_getter, record_id)
                    if not record:
                        continue
                    request = dict(record.get("request_data") or {})
                    for key in ("retry_plan", "reference_roles", "identity_context", "feedback", "last_feedback", "retry_mode"):
                        if key in summary and summary[key] not in (None, "", [], {}):
                            request[key] = summary[key]
                    plan = summary.get("retry_plan") or {}
                    source = str(task_meta.get("source") or summary.get("source") or "")
                    effective_eligible = source == "llm-generate-image" or bool(plan)
                    # The identity binder may revise the planner prompt after
                    # planning. Persist the final LLM-image prompt separately;
                    # the planner plan remains useful provenance. Do not replace
                    # per-shot command records with the first batch prompt.
                    effective = str(summary.get("original_prompt") or plan.get("prompt") or "")
                    if effective and effective_eligible:
                        request["effective_prompt"] = effective
                    changes = {"request_data": request}
                    if effective and effective_eligible:
                        changes["original_prompt"] = effective
                    await asyncio.to_thread(patcher, str(record_id), changes)
            remember = getattr(plugin, "_remember_llm_generation_result", None)
            if generation_success and callable(remember):
                await asyncio.to_thread(remember, event, task_meta, result)
            partial_success = terminal["partial_success"]
            terminal_stage = terminal["terminal_stage"]
            terminal_stage_label = (
                "已取消"
                if terminal_stage == "cancelled"
                else "部分完成"
                if partial_success
                else "已完成"
                if terminal_stage == "complete"
                else "已失败"
            )
            group_timings_patch: Dict[str, Any] = {}
            try:
                with plugin._web_task_lock:
                    current_task = dict((plugin._web_tasks or {}).get(task_id) or {})
                prev_group = str(current_task.get("stage_group_key") or "")
                prev_started = float(current_task.get("stage_started_ts") or 0)
                prev_timings = current_task.get("stage_group_timings")
                merged_timings = dict(prev_timings) if isinstance(prev_timings, dict) else {}
                if prev_group and prev_started > 0:
                    merged_timings[prev_group] = round(max(0.0, float(merged_timings.get(prev_group) or 0.0) + (time.time() - prev_started)), 3)
                if merged_timings:
                    group_timings_patch["stage_group_timings"] = merged_timings
            except Exception:
                pass
            await to_thread_complete(plugin._set_web_image_task,
                task_id,
                **group_timings_patch,
                status=terminal["terminal_status"],
                success=success,
                generation_stage=terminal_stage,
                generation_stage_label=terminal_stage_label,
                generation_success=generation_success,
                delivery_success=(
                    False
                    if delivery_failed
                    else None
                    if delivery_unknown
                    else True
                    if success
                    else result.get("delivery_success")
                ),
                delivery_failed=delivery_failed,
                delivery_unknown=delivery_unknown,
                error=error,
                requested_count=result.get("requested_count", 1),
                succeeded_count=result.get("succeeded_count", 0),
                failed_count=result.get("failed_count", 0),
                result=result,
                cancel_requested=False if not cancelled_result else True,
                finished_ts=time.time(),
                finished_at=plugin._web_task_timestamp(),
            )
        except asyncio.CancelledError:
            with plugin._web_task_lock:
                final_status = str((plugin._web_tasks.get(task_id) or {}).get("status") or "")
            if final_status in plugin._TASK_TERMINAL_STATUSES:
                return
            await plugin._ensure_task_failure_record(
                task_id,
                error="任务已取消",
                cancelled=True,
                stage="cancelled",
            )
            await to_thread_complete(plugin._set_web_image_task,
                task_id,
                status="cancelled",
                success=False,
                generation_stage="cancelled",
                generation_stage_label="已取消",
                error="任务已取消",
                result={"success": False, "error": "任务已取消", "cancelled": True},
                finished_ts=time.time(),
                finished_at=plugin._web_task_timestamp(),
            )
            await to_thread_complete(plugin._set_task_notification_status, task_id, "not_sent", "任务执行被取消")
            return
        except Exception as exc:
            error = redact_sensitive_text(str(exc))
            cancelled = "取消" in error
            try:
                with plugin._web_task_lock:
                    task_meta = dict((plugin._web_tasks or {}).get(task_id) or {})
            except Exception:
                task_meta = {}
            source = str(task_meta.get("source") or "command-task")
            summary = task_meta.get("request_data") or task_meta.get("summary") or {}
            summary = summary if isinstance(summary, dict) else {}
            prompt = str(
                summary.get("prompt")
                or summary.get("action")
                or summary.get("original_prompt")
                or ""
            )
            await plugin._ensure_task_failure_record(
                task_id,
                error=error,
                cancelled=cancelled,
                stage="cancelled" if cancelled else "task_exception",
                media_type="image",
                source=source,
                prompt=str(summary.get("raw_original_prompt") or prompt),
                request_data=summary,
            )
            await to_thread_complete(plugin._set_web_image_task,
                task_id,
                status="cancelled" if cancelled else "failed",
                success=False,
                generation_stage="cancelled" if cancelled else "failed",
                generation_stage_label="已取消" if cancelled else "已失败",
                error=error,
                result={"success": False, "error": error},
                finished_ts=time.time(),
                finished_at=plugin._web_task_timestamp(),
            )
            message = plugin._friendly_user_error_message(error, "生图没有完成")
            review = ""
            reviewer = getattr(plugin, "_failure_review_message", None)
            if (
                not cancelled
                and getattr(getattr(plugin, "config", None), "image_failure_review_enabled", False)
                and callable(reviewer)
            ):
                review = await reviewer(
                    event,
                    prompt=prompt,
                    error=error,
                    attempts=summary.get("attempts") if isinstance(summary.get("attempts"), list) else None,
                    failure_reasons=summary.get("failure_reasons") if isinstance(summary.get("failure_reasons"), list) else None,
                )
            await plugin._send_task_notification(
                task_id,
                event,
                message,
            )
            if review:
                await plugin._send_task_notification(task_id, event, review)
        finally:
            await to_thread_complete(plugin._release_quota_reservation, task_id)
