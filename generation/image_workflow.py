"""Single-shot image generation, auditing and durable record workflow."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from astrbot.api import logger

from ..core.async_compat import to_thread_complete
from ..core.media_memory import media_to_thread
from ..core.models import ImageModelTarget, normalize_nai_size
from ..core.nai_seed import normalize_nai_seed, random_nai_seed
from ..core.constants import GENERATION_TIMING_STAGES, PROVIDER_TYPES
from ..core.error_classify import classify_generation_error
from ..core.providers import ImageGenerateRequest, ImageReference, is_gpt_image_model, nai_size_dimensions
from ..features.access_policy import audit_enabled_for_event
from ..prompts.command_parser import REFERENCE_ASPECT, extract_gif_options, extract_output_format
from ..nai.size import resolve_nai_prompt_size
from ..core.gif_animation import GIF_FRAME_DURATION_MS
from ..prompts.group_prompt_pool import group_outfit_record_context
from ..core.utils import (
    detect_mime_by_bytes,
    image_geometry_error,
    image_validation_limits,
    normalize_image_aspect_value,
    reference_image_aspect_ratio,
    redact_sensitive_text,
)


_LOG_ERROR_CATEGORIES = frozenset({
    "auth", "cooldown", "fatal", "model_concurrency", "network", "not_found", "param", "quota",
    "rate_limit", "safety", "server", "timeout", "unknown",
})
_LOG_RETRY_ACTIONS = frozenset({"next_key", "next_model", "stop"})
_SAFE_LOG_IDENTIFIER = re.compile(r"[A-Za-z0-9_.-]{1,96}\Z")


def _safe_log_identifier(value: Any, *, fallback: str = "") -> str:
    text = redact_sensitive_text(str(value or "").strip())
    return text if _SAFE_LOG_IDENTIFIER.fullmatch(text) else fallback


def _safe_log_duration(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        duration = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(duration) or duration < 0 or duration > 86400:
        return None
    return round(duration, 3)


def _emit_generation_observability(
    record: Mapping[str, Any],
    *,
    trace_id: str = "",
    task_id: str = "",
) -> None:
    """Log bounded generation timings and attempt outcomes, never payloads."""
    safe_trace_id = _safe_log_identifier(trace_id, fallback="")
    safe_task_id = _safe_log_identifier(task_id, fallback="")
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    base = {
        "timestamp": timestamp,
        "trace_id": safe_trace_id,
        "task_id": safe_task_id,
        "media_type": "image",
    }

    timings = record.get("stage_timings")
    safe_timings = {}
    if isinstance(timings, Mapping):
        for stage in GENERATION_TIMING_STAGES:
            duration = _safe_log_duration(timings.get(stage))
            if duration is not None:
                safe_timings[stage] = duration
    generation_elapsed = _safe_log_duration(record.get("elapsed_seconds"))
    queue_wait = _safe_log_duration(record.get("queue_wait_seconds"))
    if safe_timings or generation_elapsed is not None or queue_wait is not None:
        response = record.get("response_data") if isinstance(record.get("response_data"), Mapping) else {}
        outcome = record.get("success")
        if not isinstance(outcome, bool) and isinstance(response.get("success"), bool):
            outcome = response["success"]
        event = {
            **base,
            "event": "generation.stages",
            "stage_timings": safe_timings,
        }
        if isinstance(outcome, bool):
            event["success"] = outcome
        failure_stage = str(response.get("stage") or "").strip().lower()
        allowed_failure_stages = {
            "image_to_text", "output_audit", "prompt_audit", "select_model", "generate",
        }
        if outcome is False and failure_stage in allowed_failure_stages:
            event["failure_stage"] = failure_stage
            if failure_stage in {"output_audit", "prompt_audit"}:
                event["error_category"] = "safety"
            else:
                reason = str(record.get("error") or response.get("error") or "")
                category = classify_generation_error(redact_sensitive_text(reason)).get("category")
                if category in _LOG_ERROR_CATEGORIES:
                    event["error_category"] = category
        if generation_elapsed is not None:
            event["generation_elapsed_seconds"] = generation_elapsed
        if queue_wait is not None:
            event["queue_wait_seconds"] = queue_wait
        try:
            logger.info("[SelfieImage] " + json.dumps(event, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
        except Exception:
            pass

    response = record.get("response_data") if isinstance(record.get("response_data"), Mapping) else {}
    attempts = record.get("attempts")
    if not isinstance(attempts, list):
        attempts = response.get("attempts") if isinstance(response.get("attempts"), list) else []
    for ordinal, attempt in enumerate(attempts, start=1):
        if not isinstance(attempt, Mapping):
            continue
        event = {
            **base,
            "event": "generation.channel_attempt",
            "attempt_index": ordinal,
            "channel": _safe_log_identifier(attempt.get("channel"), fallback="custom"),
            "model": _safe_log_identifier(attempt.get("model"), fallback="custom"),
            "provider_type": (
                attempt.get("provider_type")
                if attempt.get("provider_type") in PROVIDER_TYPES
                else "unknown"
            ),
            "success": attempt.get("success") if isinstance(attempt.get("success"), bool) else None,
        }
        category = str(attempt.get("error_category") or "").strip().lower()
        if category in _LOG_ERROR_CATEGORIES:
            event["error_category"] = category
        action = str(attempt.get("retry_action") or "").strip().lower()
        if action in _LOG_RETRY_ACTIONS:
            event["retry_action"] = action
        for source, target in (
            ("attempt", "channel_attempt"),
            ("key_index", "key_index"),
            ("retry_count", "retry_count"),
        ):
            value = attempt.get(source)
            if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 10000:
                event[target] = value
        if isinstance(attempt.get("retryable"), bool):
            event["retryable"] = attempt["retryable"]
        status = attempt.get("http_status")
        if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
            event["http_status"] = status
        duration = _safe_log_duration(attempt.get("elapsed_seconds"))
        if duration is not None:
            event["elapsed_seconds"] = duration
        attempt_timings = attempt.get("stage_timings")
        if isinstance(attempt_timings, Mapping):
            safe_attempt_timings = {}
            for stage in GENERATION_TIMING_STAGES:
                duration = _safe_log_duration(attempt_timings.get(stage))
                if duration is not None:
                    safe_attempt_timings[stage] = duration
            if safe_attempt_timings:
                event["stage_timings"] = safe_attempt_timings
        try:
            logger.info("[SelfieImage] " + json.dumps(event, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
        except Exception:
            continue


async def run_image_generation_workflow(
    self,
    prompt: str,
    aspect_ratio: str,
    resolution: str,
    refs: List[ImageReference],
    targets: Optional[List[ImageModelTarget]] = None,
    source: str = "command",
    audit_user_id: str = "",
    event: Optional[Any] = None,
    original_prompt: str = "",
    max_attempts: Optional[int] = None,
    allow_compat_retry: bool = True,
    prompt_en_meta: Optional[Dict[str, Any]] = None,
    record_context: Optional[Mapping[str, Any]] = None,
    reference_selection: Optional[Mapping[str, Any]] = None,
    reference_fidelity: str = "",
    queue_wait_seconds: Optional[float] = None,
    *,
    generate_images: Callable[..., Any],
) -> Dict[str, Any]:
    # ``targets=[]`` is an intentional explicit selection (for example a
    # disabled channel test); do not silently replace it with all configured
    # channels via truthiness.
    candidate_targets = (
        self._resolve_generation_targets(event) if targets is None else list(targets)
    )
    if event is not None:
        consume_selection = getattr(self, "_consume_reference_selection", None)
        if callable(consume_selection):
            collected_selection = consume_selection(event)
            if reference_selection is None:
                reference_selection = collected_selection
            elif (
                isinstance(reference_selection, Mapping)
                and isinstance(collected_selection, Mapping)
                and "download_elapsed_seconds" not in reference_selection
                and "download_elapsed_seconds" in collected_selection
            ):
                # COS/group role selection is explicit; collection latency is
                # consumed once even when a batch reuses those references.
                reference_selection = {
                    **reference_selection,
                    "download_elapsed_seconds": collected_selection["download_elapsed_seconds"],
                }
    stage_timings: Dict[str, float] = {}
    if isinstance(reference_selection, Mapping):
        try:
            value = reference_selection.get("download_elapsed_seconds")
            reference_download = float(value) if not isinstance(value, bool) else -1.0
            if math.isfinite(reference_download) and reference_download >= 0:
                stage_timings["reference_fetch"] = round(min(86400.0, reference_download), 3)
        except (TypeError, ValueError, OverflowError):
            pass

    def finish_stage(name: str, started: float) -> None:
        elapsed = time.monotonic() - started
        if math.isfinite(elapsed):
            stage_timings[name] = round(max(0.0, min(86400.0, elapsed)), 3)

    selected_targets, cooldown_attempts = self._select_healthy_generation_targets(
        candidate_targets
    )
    aspect_ratio = normalize_image_aspect_value(aspect_ratio)
    saved_nai_size = record_context.get("nai_size") if isinstance(record_context, Mapping) else None
    nai_size = normalize_nai_size(saved_nai_size or getattr(getattr(self, "config", None), "image_nai_size", None))
    if not saved_nai_size and any(getattr(target, "provider_type", "") == "novelai" for target in candidate_targets):
        reference_aspect = ""
        if aspect_ratio == REFERENCE_ASPECT and refs:
            canvas = next((ref for ref in refs if ref.is_action_template), refs[0])
            reference_aspect = await asyncio.to_thread(reference_image_aspect_ratio, canvas.data)
        nai_size = resolve_nai_prompt_size(original_prompt or prompt, nai_size, reference_aspect=reference_aspect)
    nai_width, nai_height = nai_size_dimensions(nai_size)
    nai_aspect = f"{nai_width}:{nai_height}"
    if candidate_targets and all(getattr(target, "provider_type", "") == "novelai" for target in candidate_targets):
        aspect_ratio, resolution = nai_aspect, nai_size
    request_prompt = str(prompt or "")
    original_prompt = str(original_prompt or request_prompt)
    try:
        from .image_prompt_service import cached_image_command
        parsed_command = cached_image_command(event)
        if parsed_command is not None and parsed_command.inline_prompt:
            original_prompt = parsed_command.inline_prompt
    except Exception:
        pass
    output_format = ""
    output_format_error = ""
    gif_frame_count = 0
    try:
        request_prompt, output_format = extract_output_format(request_prompt, original_text=original_prompt)
        if output_format == "gif":
            request_prompt, gif_frame_count = extract_gif_options(request_prompt, original_text=original_prompt)
    except ValueError as exc:
        output_format_error = str(exc)
    if output_format:
        selected_targets = [
            target for target in selected_targets
            if target.provider_type == "openai" and is_gpt_image_model(target.model)
        ]
        if not selected_targets and not cooldown_attempts:
            output_format_error = "指定输出格式需要 OpenAI Images 协议的 GPT Image 模型；GIF 还需要渠道支持 output_format=gif"
    reference_aspect_error = ""
    if aspect_ratio == REFERENCE_ASPECT:
        if refs:
            canvas = next((ref for ref in refs if ref.is_action_template), refs[0])
            aspect_ratio = await asyncio.to_thread(reference_image_aspect_ratio, canvas.data)
            if aspect_ratio:
                request_prompt = f"{request_prompt}\n\nKeep the original canvas aspect ratio ({aspect_ratio}).".strip()
            else:
                reference_aspect_error = "无法读取参考图的宽高，请重新发送原图。"
        else:
            reference_aspect_error = "使用原比例需要附上或引用参考图。"
    plain_request_prompt = request_prompt
    reference_fidelity = (
        "low"
        if refs and str(reference_fidelity or "").strip().lower() == "low"
        else ""
    )
    img2img_strength = None
    if isinstance(record_context, Mapping) and str(record_context.get("retry_mode") or "") == "retry_img2img":
        try:
            candidate_strength = float(record_context.get("strength"))
        except (TypeError, ValueError):
            candidate_strength = float("nan")
        if math.isfinite(candidate_strength) and 0 <= candidate_strength <= 1:
            img2img_strength = candidate_strength
    stable_reference_checker = getattr(self, "_is_stable_reference", None)
    persona_reference_count = 0
    if isinstance(reference_selection, Mapping):
        try:
            persona_reference_count = max(0, int(reference_selection.get("identity_reference_count") or 0))
        except (TypeError, ValueError):
            persona_reference_count = 0
        if not persona_reference_count and (
            reference_selection.get("used_persona")
            or (isinstance(reference_selection.get("roles"), Mapping)
                and int((reference_selection.get("roles") or {}).get("persona") or 0) > 0)
        ):
            persona_reference_count = 1
    if not persona_reference_count:
        # Older call sites do not pass a selection summary; fall back to the
        # stable-file check only when no explicit identity metadata exists.
        persona_reference_count = sum(
            1
            for ref in refs
            if callable(stable_reference_checker) and stable_reference_checker(ref)
        )
    # Leg-focus actions are normalized into a neutral outfit prompt before generation.
    # Audit that effective prompt so command labels do not create false positives.
    is_leg_focus_request = (
        source == "command-look-legs"
        or "【legs:outfit】" in original_prompt
        or "下半身穿搭" in original_prompt
    )
    if is_leg_focus_request:
        from ..cos.leg_focus import clean_leg_focus_prompt

        request_prompt = clean_leg_focus_prompt(request_prompt, original_prompt)
        plain_request_prompt = request_prompt
    audit_prompt_text = request_prompt if is_leg_focus_request else (original_prompt or request_prompt)
    source_meta = self._source_context(event, source, audit_user_id)
    source_meta.update(group_outfit_record_context(original_prompt))
    nai_seed: Optional[int] = None
    if any(getattr(target, "provider_type", "") == "novelai" for target in selected_targets):
        saved_seed = record_context.get("seed") if isinstance(record_context, Mapping) else None
        try:
            nai_seed = normalize_nai_seed(saved_seed)
        except ValueError:
            nai_seed = None
        source_meta["seed_source"] = "user" if nai_seed is not None else "random"
        if nai_seed is None:
            nai_seed = random_nai_seed()
        source_meta["seed"] = nai_seed
    trace_id = str(record_context.get("trace_id") or "").strip() if isinstance(record_context, Mapping) else ""
    if not trace_id and isinstance(record_context, Mapping):
        task_id_hint = str(record_context.get("task_id") or "").strip()
        task_getter = getattr(self, "get_web_image_task", None)
        if task_id_hint and callable(task_getter):
            try:
                task_snapshot = task_getter(task_id_hint)
            except Exception:
                task_snapshot = None
            if isinstance(task_snapshot, Mapping):
                trace_id = str(task_snapshot.get("trace_id") or "").strip()
    if trace_id:
        source_meta["trace_id"] = trace_id

    def record_task(record: Dict[str, Any]) -> None:
        """Attach observed timings and correlation IDs to durable records."""
        if stage_timings:
            record["stage_timings"] = dict(stage_timings)
        try:
            from .task_diagnostics import attach_record_diagnostics
            attach_record_diagnostics(record, stage_timings=stage_timings)
        except Exception:
            pass
        if queue_wait_seconds is not None:
            try:
                queue_wait = float(queue_wait_seconds)
                if math.isfinite(queue_wait):
                    record["queue_wait_seconds"] = round(max(0.0, min(86400.0, queue_wait)), 3)
            except (TypeError, ValueError):
                pass
        if trace_id:
            record["trace_id"] = trace_id
            request_data = record.get("request_data")
            if isinstance(request_data, dict):
                request_data.setdefault("trace_id", trace_id)
            response_data = record.get("response_data")
            if isinstance(response_data, dict):
                response_data.setdefault("trace_id", trace_id)
            attempts = record.get("attempts")
            if isinstance(attempts, list):
                for attempt in attempts:
                    if isinstance(attempt, dict):
                        attempt.setdefault("trace_id", trace_id)
        self._record_task(record)
        context_task_id = (
            str(record_context.get("task_id") or "")
            if isinstance(record_context, Mapping)
            else ""
        )
        try:
            _emit_generation_observability(
                record,
                trace_id=trace_id,
                task_id=str(record.get("task_id") or context_task_id),
            )
        except Exception:
            pass
    is_studio_run = source == "studio-run"
    if is_studio_run and isinstance(record_context, Mapping):
        studio_title = str(record_context.get("studio_session_title") or "画布").strip() or "画布"
        source_meta["source_label"] = f"Web/{studio_title}"
    elif source == "web-test":
        source_meta["source_label"] = "Web/快速试画"
    selection_metadata: Dict[str, Any] = {}
    if isinstance(reference_selection, Mapping):
        selection_roles = reference_selection.get("roles") if isinstance(reference_selection.get("roles"), Mapping) else {}
        normalized_selection_roles = {}
        for key, value in selection_roles.items():
            try:
                count = int(value or 0)
            except (TypeError, ValueError):
                count = 0
            normalized_selection_roles[str(key)] = max(0, count)
        try:
            selected_count = max(0, int(reference_selection.get("selected_count") or len(refs)))
        except (TypeError, ValueError):
            selected_count = len(refs)
        try:
            failed_count = max(0, int(reference_selection.get("failed_count") or 0))
        except (TypeError, ValueError):
            failed_count = 0
        try:
            raw_count = max(0, int(reference_selection.get("raw_reference_image_count_total") or reference_selection.get("raw_selected_count") or selected_count))
        except (TypeError, ValueError):
            raw_count = selected_count
        try:
            deduplicated_count = max(0, int(reference_selection.get("deduplicated_reference_image_count_total") or selected_count))
        except (TypeError, ValueError):
            deduplicated_count = selected_count
        deduplicated_count = min(deduplicated_count, raw_count) if raw_count else 0
        selection_metadata = {
            "identity_reference_source": str(reference_selection.get("identity_reference_source") or "none"),
            "identity_reference_count": max(0, int(reference_selection.get("identity_reference_count") or 0)),
            "extra_reference_image_count": max(0, int(reference_selection.get("extra_reference_image_count") or max(0, selected_count - 1))),
            "raw_reference_image_count_total": raw_count,
            "deduplicated_reference_image_count_total": deduplicated_count,
            "duplicate_reference_image_count_total": max(0, raw_count - deduplicated_count),
            "roles": dict(normalized_selection_roles),
            "wardrobe_item_id": str(reference_selection.get("wardrobe_item_id") or ""),
            "wardrobe_item_name": str(reference_selection.get("wardrobe_item_name") or ""),
            "wardrobe_reference_count": max(0, int(reference_selection.get("wardrobe_reference_count") or 0)),
        }
        source_meta.update(selection_metadata)

    if persona_reference_count:
        source_meta["persona_reference_count"] = persona_reference_count
    request_image_paths: List[str] = []
    persona_reference_path = ""
    persona_sha256 = ""
    if selected_targets:
        try:
            request_image_paths = list(
                await asyncio.to_thread(self._save_reference_images_to_cache, refs)
            )
        except Exception:
            # A cache write failure must not abort generation; the request still
            # carries the image bytes and the record will show no snapshot.
            request_image_paths = []
        if persona_reference_count and request_image_paths:
            persona_reference_path = request_image_paths[0]
            try:
                persona_info = self.get_cached_image_info(persona_reference_path)
                with open(persona_info["absolute_path"], "rb") as handle:
                    persona_sha256 = hashlib.sha256(handle.read()).hexdigest()
            except Exception:
                persona_sha256 = ""
    if persona_reference_path:
        source_meta["persona_reference_path"] = persona_reference_path
    if persona_sha256:
        source_meta["persona_reference_sha256"] = persona_sha256
    selection_roles = (
        reference_selection.get("roles")
        if isinstance(reference_selection, Mapping)
        and isinstance(reference_selection.get("roles"), Mapping)
        else {}
    )
    uses_persona_reference = bool(
        persona_reference_count
        or (
            isinstance(reference_selection, Mapping)
            and (
                reference_selection.get("used_persona")
                or selection_roles.get("persona")
            )
        )
    )

    def add_selection_metadata(request: Dict[str, Any]) -> Dict[str, Any]:
        if output_format:
            request["output_format"] = output_format
        if gif_frame_count:
            request["frame_count"] = gif_frame_count
            request["frame_duration_ms"] = GIF_FRAME_DURATION_MS
        request.update({
            key: value for key, value in source_meta.items()
            if key == "group_scene_id" or key.startswith("group_outfit_")
        })
        if not selection_metadata or not isinstance(reference_selection, Mapping):
            return request
        request.update(selection_metadata)
        request["reference_selection"] = {
            "roles": dict(selection_metadata.get("roles") or {}),
            "selected_count": selection_metadata["deduplicated_reference_image_count_total"],
            "failed_count": max(0, int(reference_selection.get("failed_count") or 0)),
            "used_persona": bool(reference_selection.get("used_persona")),
            "used_context_fallback": bool(reference_selection.get("used_context_fallback")),
            "wardrobe_item_id": str(reference_selection.get("wardrobe_item_id") or ""),
            "wardrobe_item_name": str(reference_selection.get("wardrobe_item_name") or ""),
            "wardrobe_reference_count": max(0, int(reference_selection.get("wardrobe_reference_count") or 0)),
        }
        return request

    await to_thread_complete(self._set_generation_stage,
        record_context,
        "preflight",
        "准备画布任务" if is_studio_run else "准备图片请求",
    )
    # Workflow links are intentionally small and non-sensitive. Keeping
    # them at the record top level makes detail/list consumers independent
    # from the request-data compaction policy.
    if isinstance(record_context, Mapping):
        for key in (
            "studio_session_id",
            "studio_task_id",
            "studio_session_title",
            "studio_template",
            "studio_source_asset_ids",
            "retry_record_id",
            "task_id",
            "requested_count",
            "raw_reference_image_count",
            "requested_model",
            "resolved_model",
            "model_match_mode",
            "retry_mode",
            "source_generation_id",
            "source_record_id",
            "feedback",
            "last_feedback",
            "strength",
            "reference_fidelity",
            "negative_prompt",
            "group_scene_id",
            "group_outfit_theme",
            "group_outfit_source",
            "group_outfit_scope",
        ):
            value = record_context.get(key)
            if isinstance(value, (str, int, float, bool)):
                source_meta[key] = value
            elif isinstance(value, list):
                source_meta[key] = [str(item).strip() for item in value if str(item).strip()][:24]
        retry_sources = record_context.get("source_images")
        if isinstance(retry_sources, list):
            source_meta["source_images"] = [dict(item) for item in retry_sources if isinstance(item, Mapping)][:8]
    if output_format_error or reference_aspect_error or not selected_targets:
        cooldown_state = {}
        if output_format_error:
            error = output_format_error
        elif reference_aspect_error:
            error = reference_aspect_error
        elif cooldown_attempts:
            remaining = min(item["cooldown_remaining_seconds"] for item in cooldown_attempts)
            cooldown_state = {
                "all_targets_cooling_down": True,
                "cooldown_remaining_seconds": remaining,
            }
            error = f"所有可用出图渠道均在冷却中，最早约 {remaining} 秒后恢复，请稍后重试。"
        else:
            error = "当前没有可用的出图模型，请先在管理页启用渠道和模型。"
        request_data = add_selection_metadata({
            "original_prompt": original_prompt,
            "request_prompt": request_prompt,
            "aspect_ratio": aspect_ratio,
            "resolution": resolution,
            "reference_image_count": len(refs),
            "targets": [],
            "cooldown_skipped_channels": cooldown_attempts,
        })
        response_data = {
            "success": False,
            "stage": "output_format" if output_format_error else "reference_aspect" if reference_aspect_error else "select_model",
            "error": error,
            "attempts": cooldown_attempts,
            **cooldown_state,
        }
        record_task({
            **source_meta,
            "success": False,
            "generation_success": False,
            "delivery_success": None,
            "error": error,
            "prompt": request_prompt,
            "original_prompt": original_prompt,
            "request_prompt": request_prompt,
            "final_prompt": request_prompt,
            "used_model": "",
            "elapsed_seconds": 0,
            "reference_images": len(refs),
            "request_data": request_data,
            "response_data": response_data,
            "retry_count": 0,
            "retry_exhausted": False,
            "request_image_paths": [],
            "generated_image_paths": [],
        })
        return {
            **response_data,
            "original_prompt": original_prompt,
            "final_prompt": request_prompt,
            "request_data": request_data,
            "response_data": response_data,
        }
    task_id = str(record_context.get("task_id") or "").strip() if isinstance(record_context, Mapping) else ""
    if task_id:
        task_setter = getattr(self, "_set_web_image_task", None)
        if callable(task_setter):
            await to_thread_complete(task_setter, task_id, request_image_paths=list(request_image_paths))
    await to_thread_complete(self._set_generation_stage,
        record_context,
        "prompt_translation",
        "处理画布提示词" if is_studio_run else "处理图片提示词",
    )
    image_to_text_targets = [
        target
        for target in selected_targets
        if bool((getattr(target, "extra", {}) or {}).get("image_to_text_enabled"))
    ]
    image_to_text_meta: Dict[str, Any] = {
        "enabled": bool(refs and image_to_text_targets),
        "applied": False,
        "target_count": len(image_to_text_targets),
    }
    if refs and image_to_text_targets:
        image_to_text_started = time.monotonic()
        try:
            from ..prompts.prompt_templates import explicit_selfie_action_mode

            locked_mode = explicit_selfie_action_mode(request_prompt) or explicit_selfie_action_mode(original_prompt)
            has_body_identity = any(marker in request_prompt for marker in ("身材保持：", "Body continuity:"))
            describe_options = {"prompt_contract": request_prompt} if locked_mode or has_body_identity else {}
            reference_description, image_to_text_meta = await self._describe_reference_images_for_generation(
                event, [ref.data for ref in refs if ref and ref.data], **describe_options
            )
            # Keep the user's instruction intact while making the visual
            # details available to models that receive a text-only request.
            if is_leg_focus_request:
                description_line = (
                    "参考图内容描述（仅用于身份、可确认的体型及合同要求保留的服饰；不得覆盖已锁定的腿部机位、姿势、场景、裁切或袜装）："
                    f"{reference_description}"
                )
            elif locked_mode == "cos":
                description_line = (
                    "参考图内容描述（仅用于辅助识别身份与可确认的体型；不得覆盖已锁定的 COS 服饰、姿势、场景、机位或构图）："
                    f"{reference_description}"
                )
            elif locked_mode == "group":
                description_line = (
                    "参考图原型线索（逐人对应；真人保留身份，待拟人对象按合影转换规则处理；"
                    "机位、动作、视线、场景和构图以本次要求为准）："
                    f"{reference_description}"
                )
            elif locked_mode or has_body_identity:
                description_line = (
                    "参考图内容描述（仅补充身份、可确认的体型及合同要求保留的服饰；机位、姿势、视线、场景和构图服从本次合同）："
                    f"{reference_description}"
                )
            else:
                description_line = f"参考图内容描述：{reference_description}"
            request_prompt = "\n\n".join(
                part for part in (request_prompt.strip(), description_line) if part
            )
            audit_prompt_text = request_prompt
        except Exception as exc:
            finish_stage("image_to_text", image_to_text_started)
            error = f"图转文失败：{redact_sensitive_text(str(exc))}"
            image_to_text_meta = {
                **image_to_text_meta,
                "applied": False,
                "error": redact_sensitive_text(str(exc)),
            }
            plain_targets = [target for target in selected_targets if target not in image_to_text_targets]
            if plain_targets:
                # A failed helper must not block fallback models that still
                # support ordinary image-to-image requests.
                selected_targets = plain_targets
                image_to_text_targets = []
            else:
                response_data = {"success": False, "stage": "image_to_text", "error": error}
                request_data = {
                    "original_prompt": original_prompt,
                    "request_prompt": request_prompt,
                    "audit_prompt": audit_prompt_text,
                    "aspect_ratio": aspect_ratio,
                    "resolution": resolution,
                    "reference_image_count": len(refs),
                    "persona_reference_count": persona_reference_count,
                    "use_selfie_reference": uses_persona_reference,
                    "request_image_paths": request_image_paths,
                    "targets": [redact_sensitive_text(target.label) for target in selected_targets],
                    "image_to_text": image_to_text_meta,
                    "retry_mode": source_meta.get("retry_mode", ""),
                    "source_generation_id": source_meta.get("source_generation_id", ""),
                    "source_record_id": source_meta.get("source_record_id", ""),
                    "source_images": source_meta.get("source_images", []),
                    "feedback": source_meta.get("feedback", ""),
                    "last_feedback": source_meta.get("last_feedback", ""),
                    "strength": source_meta.get("strength"),
                    "negative_prompt": source_meta.get("negative_prompt", ""),
                }
                add_selection_metadata(request_data)
                record_task(
                    {
                        **source_meta,
                        "success": False,
                        "generation_success": False,
                        "delivery_success": None,
                        "error": error,
                        "prompt": request_prompt,
                        "original_prompt": original_prompt,
                        "request_prompt": request_prompt,
                        "final_prompt": request_prompt,
                        "used_model": "",
                        "elapsed_seconds": 0,
                        "reference_images": len(refs),
                        "request_data": request_data,
                        "response_data": response_data,
                        "request_image_paths": request_image_paths,
                        "generated_image_paths": [],
                    }
                )
                return {
                    "success": False,
                    "error": error,
                    "original_prompt": original_prompt,
                    "final_prompt": request_prompt,
                    "request_data": request_data,
                    "response_data": response_data,
                }
        if "image_to_text" not in stage_timings:
            finish_stage("image_to_text", image_to_text_started)
    request_data = {
        "original_prompt": original_prompt,
        "request_prompt": request_prompt,
        "audit_prompt": audit_prompt_text,
        "aspect_ratio": aspect_ratio,
        "resolution": resolution,
        "reference_image_count": len(refs),
        "persona_reference_count": persona_reference_count,
        "use_selfie_reference": uses_persona_reference,
        "request_image_paths": request_image_paths,
        "targets": [redact_sensitive_text(target.label) for target in selected_targets],
        "image_to_text": image_to_text_meta,
    }
    if any(getattr(target, "provider_type", "") == "novelai" for target in selected_targets):
        request_data["nai_size"] = nai_size
        request_data["seed"] = nai_seed
        request_data["seed_source"] = source_meta.get("seed_source", "")
        request_data["image_settings_by_model"] = {
            redact_sensitive_text(target.label): {
                "aspect_ratio": nai_aspect if getattr(target, "provider_type", "") == "novelai" else aspect_ratio,
                "resolution": nai_size if getattr(target, "provider_type", "") == "novelai" else resolution,
            }
            for target in selected_targets
        }
    if isinstance(record_context, Mapping) and isinstance(record_context.get("nai_reference"), Mapping):
        request_data["nai_reference"] = dict(record_context["nai_reference"])
    nai_characters = []
    if isinstance(record_context, Mapping) and isinstance(record_context.get("nai_character_prompts"), list):
        nai_characters = [{key: str(character.get(key) or "") for key in ("label", "prompt", "negative")}
            for character in record_context["nai_character_prompts"] if isinstance(character, Mapping)]
        request_data["nai_character_prompts"] = nai_characters
        audit_prompt_text = "\n".join([audit_prompt_text, *(c["prompt"] for c in nai_characters if c["prompt"])])
        request_data["audit_prompt"] = audit_prompt_text
    if reference_fidelity:
        request_data["reference_fidelity"] = reference_fidelity
    add_selection_metadata(request_data)
    if cooldown_attempts:
        request_data["cooldown_skipped_channels"] = cooldown_attempts
    if isinstance(record_context, Mapping):
        for key in (
            "studio_session_id",
            "studio_task_id",
            "studio_session_title",
            "studio_template",
            "studio_source_asset_ids",
            "retry_record_id",
            "task_id",
            "requested_count",
            "raw_reference_image_count",
            "requested_model",
            "resolved_model",
            "model_match_mode",
            "retry_mode",
            "source_generation_id",
            "source_record_id",
            "feedback",
            "last_feedback",
            "strength",
            "reference_fidelity",
            "negative_prompt",
            "random_nai_prompt_id",
            "random_nai_model",
            "nai_prompt_pool", "nai_prompt_id", "nai_prompt_version",
            "count_source", "prompt_source", "retry_fast",
            "group_scene_id",
            "group_outfit_theme",
            "group_outfit_source",
            "group_outfit_scope",
        ):
            value = record_context.get(key)
            if isinstance(value, (str, int, float, bool)):
                request_data[key] = value
            elif isinstance(value, list):
                request_data[key] = [str(item).strip() for item in value if str(item).strip()][:24]
        for key in ("retry_plan", "identity_context"):
            value = record_context.get(key)
            if isinstance(value, Mapping):
                request_data[key] = copy.deepcopy(dict(value))
        roles = record_context.get("reference_roles")
        if isinstance(roles, list):
            request_data["reference_roles"] = [
                copy.deepcopy(dict(item)) for item in roles[:24]
                if isinstance(item, Mapping)
            ]
        retry_sources = record_context.get("source_images")
        if isinstance(retry_sources, list):
            request_data["source_images"] = [dict(item) for item in retry_sources if isinstance(item, Mapping)][:8]
    if prompt_en_meta:
        request_data["prompt_en"] = dict(prompt_en_meta)
        if prompt_en_meta.get("applied"):
            request_data["request_prompt_en"] = request_prompt
    request_data["composition"] = self._composition_metadata(
        request_prompt, source, aspect_ratio, resolution, len(refs)
    )
    request_cleanup = await asyncio.to_thread(self._cleanup_image_cache_if_needed, request_image_paths)
    if request_cleanup.get("deleted"):
        request_data["cache_cleanup_before_generation"] = request_cleanup

    prompt_audit_enabled = audit_enabled_for_event(self.config, "prompt", event)
    prompt_audit_started = (
        time.monotonic() if prompt_audit_enabled and not self._is_audit_exempt(event, audit_user_id) else None
    )
    try:
        audit_ok, audit_reason = await self._audit_prompt(audit_prompt_text, audit_user_id, event)
    finally:
        if prompt_audit_started is not None:
            finish_stage("prompt_audit", prompt_audit_started)
    if not audit_ok:
        response_data = {"success": False, "stage": "prompt_audit", "error": f"提示词审核未通过：{audit_reason}"}
        record_task(
            {
                **source_meta,
                "success": False,
                "generation_success": False,
                "delivery_success": None,
                "error": response_data["error"],
                "prompt": request_prompt,
                "original_prompt": original_prompt,
                "request_prompt": request_prompt,
                "final_prompt": request_prompt,
                "used_model": "",
                "elapsed_seconds": 0,
                "reference_images": len(refs),
                "request_data": request_data,
                "response_data": response_data,
                "retry_count": 0,
                "retry_exhausted": False,
                "request_image_paths": request_image_paths,
                "generated_image_paths": [],
            }
        )
        return {
            "success": False,
            "error": f"提示词审核未通过：{audit_reason}",
            "original_prompt": original_prompt,
            "final_prompt": request_prompt,
            "request_data": request_data,
        }

    # Optional: translate final image prompt to English for models weak on Chinese.
    if (
        (prompt_en_meta is None or image_to_text_meta.get("applied"))
        and self._prompt_en_needed(request_prompt, media="image")
    ):
        translated, en_meta = await self._translate_prompt_to_english(
            request_prompt, media="image", event=event
        )
        request_data["prompt_en"] = en_meta
        if en_meta.get("applied") and translated:
            request_prompt = translated
            request_data["request_prompt"] = request_prompt
            request_data["request_prompt_en"] = translated

    if is_leg_focus_request:
        request_prompt = clean_leg_focus_prompt(request_prompt, original_prompt)
        request_data["request_prompt"] = request_prompt
        if request_data.get("request_prompt_en"):
            request_data["request_prompt_en"] = request_prompt
    request = ImageGenerateRequest(
        prompt=request_prompt,
        output_format=output_format,
        frame_count=gif_frame_count,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        nai_size=nai_size,
        nai_character_prompts=nai_characters,
        seed=nai_seed,
        images=refs,
        allow_compat_retry=allow_compat_retry,
        reference_fidelity=reference_fidelity,
        img2img_strength=img2img_strength,
        negative_prompt=str(
            record_context.get("negative_prompt") or ""
            if isinstance(record_context, Mapping) else ""
        ),
    )

    # A model-level translation opt-in is evaluated after target selection
    # so it cannot affect unrelated fallback models. The global switch was
    # handled above and remains authoritative for every image target.
    model_prompt_overrides: Dict[str, str] = {}
    model_prompt_meta: Dict[str, Dict[str, Any]] = {}
    if not bool(getattr(self.config, "image_enable_image_prompt_en", False)):
        for target in selected_targets:
            if not self._prompt_en_needed(request_prompt, media="image", target=target):
                continue
            translated, en_meta = await self._translate_prompt_to_english(
                request_prompt,
                media="image",
                event=event,
                target=target,
            )
            model_prompt_meta[target.label] = dict(en_meta)
            if en_meta.get("applied") and translated:
                model_prompt_overrides[target.label] = translated
    if model_prompt_meta:
        request_data["prompt_en_by_model"] = {
            label: dict(meta) for label, meta in model_prompt_meta.items()
        }

    base_aspect_ratio, base_resolution = aspect_ratio, resolution

    def request_for_target(target: ImageModelTarget) -> ImageGenerateRequest:
        use_text_description = bool(
            (getattr(target, "extra", {}) or {}).get("image_to_text_enabled") and refs
        )
        target_prompt = request_prompt if (
            use_text_description
            or bool(getattr(self.config, "image_enable_image_prompt_en", False))
        ) else plain_request_prompt
        if target.label in model_prompt_overrides:
            target_prompt = model_prompt_overrides[target.label]
        if is_leg_focus_request:
            target_prompt = clean_leg_focus_prompt(target_prompt, original_prompt)
        return ImageGenerateRequest(
            prompt=target_prompt,
            output_format=output_format,
            frame_count=gif_frame_count,
            aspect_ratio=nai_aspect if getattr(target, "provider_type", "") == "novelai" else base_aspect_ratio,
            resolution=nai_size if getattr(target, "provider_type", "") == "novelai" else base_resolution,
            nai_size=nai_size,
            nai_character_prompts=nai_characters if getattr(target, "provider_type", "") == "novelai" else [],
            seed=nai_seed,
            images=[] if use_text_description else refs,
            allow_compat_retry=allow_compat_retry,
            reference_fidelity=reference_fidelity if not use_text_description else "",
            img2img_strength=img2img_strength if not use_text_description else None,
            negative_prompt=str(
                record_context.get("negative_prompt") or ""
                if isinstance(record_context, Mapping) else ""
            ),
        )

    started = time.monotonic()
    await to_thread_complete(self._set_generation_stage,
        record_context,
        "queue",
        "等待画布并发槽位" if is_studio_run else "等待图片并发槽位",
    )
    await to_thread_complete(self._set_generation_stage,
        record_context,
        "generating",
        "生成画布结果" if is_studio_run else "生成图片结果",
    )

    async def wait_for_capacity(targets: List[ImageModelTarget], timeout: float) -> None:
        await to_thread_complete(self._set_generation_stage, record_context, "queue", "等待渠道并发槽位")
        await self._wait_for_model_concurrency_slot(targets, timeout)
        await to_thread_complete(self._set_generation_stage,
            record_context, "generating", "生成画布结果" if is_studio_run else "生成图片结果",
        )

    result = await generate_images(
        selected_targets,
        request,
        # The plugin-owned registry keeps connection pools alive across
        # fallback attempts while preserving per-proxy SOCKS connectors.
        getattr(self, "_image_session_registry", None),
        max_attempts=max_attempts,
        global_timeout=self.config.image_global_timeout,
        request_factory=request_for_target,
        target_slot_acquire=getattr(self, "_try_acquire_model_concurrency_slot", None),
        target_slot_release=getattr(self, "_release_model_concurrency_slot", None),
        target_slot_wait=wait_for_capacity if callable(getattr(self, "_wait_for_model_concurrency_slot", None)) else None,
    )
    if cooldown_attempts:
        result.attempts = [*cooldown_attempts, *(result.attempts or [])]
    attempt_durations = []
    attempt_stage_totals: Dict[str, float] = {}
    for attempt in result.attempts or []:
        if not isinstance(attempt, Mapping):
            continue
        duration = _safe_log_duration(attempt.get("elapsed_seconds"))
        if duration is not None:
            attempt_durations.append(duration)
        timings = attempt.get("stage_timings")
        if not isinstance(timings, Mapping):
            continue
        for stage in (
            "provider_response_parse",
            "image_response_extract",
            "image_base64_decode",
            "result_url_download",
            "gif_composition",
        ):
            duration = _safe_log_duration(timings.get(stage))
            if duration is not None:
                attempt_stage_totals[stage] = attempt_stage_totals.get(stage, 0.0) + duration
    if attempt_durations:
        stage_timings["provider_attempts"] = round(min(86400.0, sum(attempt_durations)), 3)
    for stage, duration in attempt_stage_totals.items():
        stage_timings[stage] = round(min(86400.0, duration), 3)
    elapsed = time.monotonic() - started
    if trace_id:
        for attempt in result.attempts or []:
            if isinstance(attempt, dict):
                attempt.setdefault("trace_id", trace_id)
    record_channel_health = getattr(self, "_record_channel_health", None)
    if callable(record_channel_health):
        try:
            await asyncio.to_thread(
                record_channel_health, result.attempts, trace_id=trace_id
            )
        except TypeError:
            await asyncio.to_thread(record_channel_health, result.attempts)

    if not result.error and result.images:
        used_target = next(
            (
                target
                for target in selected_targets
                if redact_sensitive_text(target.label) == result.used_model
            ),
            None,
        )
        used_image_to_text = bool(
            used_target
            and refs
            and (getattr(used_target, "extra", {}) or {}).get("image_to_text_enabled")
        )
        if used_target is not None and getattr(used_target, "provider_type", "") == "novelai":
            aspect_ratio, resolution = nai_aspect, nai_size
            request_data.update({"aspect_ratio": aspect_ratio, "resolution": resolution})
        request_data["image_to_text"]["used_by_model"] = used_image_to_text
        if not used_image_to_text:
            request_prompt = plain_request_prompt
            request_data["request_prompt"] = plain_request_prompt
            request_data["composition"] = self._composition_metadata(
                plain_request_prompt, source, aspect_ratio, resolution, len(refs)
            )

    final_prompt = request_prompt
    if not result.error and result.images and used_target is not None:
        final_prompt = request_for_target(used_target).prompt
        request_data["final_prompt"] = final_prompt

    if result.error or not result.images:
        cooldown_state = {}
        healthy_now, cooling_now = self._select_healthy_generation_targets(candidate_targets)
        if not healthy_now and cooling_now:
            cooldown_state = {
                "all_targets_cooling_down": True,
                "cooldown_remaining_seconds": min(
                    item["cooldown_remaining_seconds"] for item in cooling_now
                ),
            }
        attempts = result.attempts if isinstance(result.attempts, list) else []
        model_concurrency_skips = [
            item for item in attempts
            if isinstance(item, Mapping)
            and item.get("error_category") == "model_concurrency"
        ]
        contacted_provider = any(
            isinstance(item, Mapping)
            and item.get("error_category") != "model_concurrency"
            and item.get("error_category") != "cooldown"
            for item in attempts
        )
        if (
            model_concurrency_skips
            and not contacted_provider
            and len(model_concurrency_skips) >= len(selected_targets)
        ):
            cooldown_state = {"all_targets_model_concurrency_limited": True}
        response_data = {
            "success": False,
            "stage": "generate",
            "error": result.error or "未生成任何图片",
            "used_model": result.used_model,
            "elapsed_seconds": round(elapsed, 2),
            "generated_image_sources": result.source_media,
            "attempts": result.attempts,
            "retry_count": int(getattr(result, "retry_count", 0) or 0),
            "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
            **cooldown_state,
        }
        record_task(
            {
                **source_meta,
                "success": False,
                "generation_success": False,
                "delivery_success": None,
                "error": response_data["error"],
                "prompt": request_prompt,
                "original_prompt": original_prompt,
                "request_prompt": request_prompt,
                "final_prompt": request_prompt,
                "used_model": result.used_model,
                "elapsed_seconds": round(elapsed, 2),
                "reference_images": len(refs),
                "request_data": request_data,
                "response_data": response_data,
                "retry_count": int(getattr(result, "retry_count", 0) or 0),
                "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
                "request_image_paths": request_image_paths,
                "generated_image_paths": [],
                "generated_image_sources": result.source_media,
            }
        )
        return {
            "success": False,
            "error": result.error or "未生成任何图片",
            "original_prompt": original_prompt,
            "final_prompt": final_prompt,
            "elapsed_seconds": elapsed,
            "used_model": result.used_model,
            "request_data": request_data,
            "response_data": response_data,
            "request_image_paths": request_image_paths,
            "attempts": result.attempts,
            "retry_count": int(getattr(result, "retry_count", 0) or 0),
            "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
            **cooldown_state,
        }

    generated_images = [image for image in result.images if image]
    max_dimension, max_pixels, max_frames = image_validation_limits(getattr(self, "config", None), generated=True)
    geometry_error = ""
    validation_started = time.monotonic()
    try:
        for image in generated_images:
            geometry_error = await media_to_thread(
                image_geometry_error,
                image,
                max_dimension=max_dimension,
                max_pixels=max_pixels,
                max_frames=max_frames,
            )
            if geometry_error:
                break
    finally:
        finish_stage("image_validation", validation_started)
    if geometry_error:
        detail = {
            "too_large_dimensions": f"单边超过 {max_dimension} 像素的资源保护上限",
            "too_many_pixels": f"总像素超过 {max_pixels} 的资源保护上限",
            "too_many_frames": f"动画帧数超过 {max_frames}",
        }.get(geometry_error, geometry_error)
        error = f"上游返回的图片超过限制：{detail}"
        response_data = {
            "success": False,
            "stage": "generate",
            "error": error,
            "used_model": result.used_model,
            "elapsed_seconds": round(elapsed, 2),
            "attempts": result.attempts,
            "retry_count": int(getattr(result, "retry_count", 0) or 0),
            "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
        }
        record_task(
            {
                **source_meta,
                "success": False,
                "generation_success": False,
                "delivery_success": None,
                "error": error,
                "prompt": request_prompt,
                "original_prompt": original_prompt,
                "request_prompt": request_prompt,
                "final_prompt": request_prompt,
                "used_model": result.used_model,
                "elapsed_seconds": round(elapsed, 2),
                "reference_images": len(refs),
                "request_data": request_data,
                "response_data": response_data,
                "retry_count": int(getattr(result, "retry_count", 0) or 0),
                "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
                "request_image_paths": request_image_paths,
                "generated_image_paths": [],
            }
        )
        return {
            "success": False,
            "error": error,
            "original_prompt": original_prompt,
            "final_prompt": final_prompt,
            "elapsed_seconds": elapsed,
            "used_model": result.used_model,
            "request_data": request_data,
            "response_data": response_data,
            "request_image_paths": request_image_paths,
            "attempts": result.attempts,
        }
    cache_write_started = time.monotonic()
    try:
        generated_image_paths = await asyncio.gather(*(
            asyncio.to_thread(self._save_cache_image, image, "generated", detect_mime_by_bytes(image))
            for image in generated_images
        ))
    finally:
        finish_stage("image_cache_write", cache_write_started)
    digest_started = time.monotonic()
    try:
        generated_image_md5s = await asyncio.gather(*(
            asyncio.to_thread(lambda data=image: hashlib.md5(data).hexdigest())
            for image in generated_images
        ))
    finally:
        finish_stage("image_digest", digest_started)
    files = [self._cache_absolute_path(path) for path in generated_image_paths]
    compact_sources = getattr(self, "_compact_media_sources", None)
    if callable(compact_sources):
        sources = await asyncio.to_thread(compact_sources,
            {"generated_image_paths": generated_image_paths},
            {"generated_image_sources": result.source_media},
        )
        result.source_media = sources["generated_image_sources"]
    await to_thread_complete(self._set_generation_stage,
        record_context,
        "output_audit",
        "检查画布结果" if is_studio_run else "检查图片结果",
    )
    output_audit_enabled = audit_enabled_for_event(self.config, "output", event)
    output_audit_started = (
        time.monotonic() if output_audit_enabled and not self._is_audit_exempt(event, audit_user_id) else None
    )
    try:
        output_ok, output_reason = await self._audit_output_images(files, audit_user_id, prompt, event=event)
    finally:
        if output_audit_started is not None:
            finish_stage("output_audit", output_audit_started)
    if not output_ok:
        response_data = {
            "success": False,
            "stage": "output_audit",
            "error": f"图片内容审核未通过：{output_reason}",
            "used_model": result.used_model,
            "elapsed_seconds": round(elapsed, 2),
            "generated_image_paths": generated_image_paths,
            "generated_image_sources": result.source_media,
            "blocked_images_retained": True,
            "attempts": result.attempts,
            "retry_count": int(getattr(result, "retry_count", 0) or 0),
            "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
        }
        record_task(
            {
                **source_meta,
                "success": False,
                "generation_success": False,
                "delivery_success": None,
                "error": response_data["error"],
                "prompt": request_prompt,
                "original_prompt": original_prompt,
                "request_prompt": request_prompt,
                "final_prompt": final_prompt,
                "used_model": result.used_model,
                "elapsed_seconds": round(elapsed, 2),
                "reference_images": len(refs),
                "request_data": request_data,
                "response_data": response_data,
                "retry_count": int(getattr(result, "retry_count", 0) or 0),
                "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
                "request_image_paths": request_image_paths,
                "generated_image_paths": generated_image_paths,
                "generated_image_sources": result.source_media,
                "md5s": generated_image_md5s,
            }
        )
        return {
            "success": False,
            "error": f"图片内容审核未通过：{output_reason}",
            "original_prompt": original_prompt,
            "final_prompt": final_prompt,
            "elapsed_seconds": elapsed,
            "used_model": result.used_model,
            "image_paths": generated_image_paths,
            "attempts": result.attempts,
            "retry_count": int(getattr(result, "retry_count", 0) or 0),
            "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
        }

    cleanup = await asyncio.to_thread(
        self._cleanup_image_cache_if_needed,
        [*request_image_paths, *generated_image_paths],
    )
    response_data = {
        "success": True,
        "used_model": result.used_model,
        "elapsed_seconds": round(elapsed, 2),
        "count": len(files),
        "generated_image_paths": generated_image_paths,
        "generated_image_sources": result.source_media,
        "cache_cleanup": cleanup,
        "attempts": result.attempts,
        "retry_count": int(getattr(result, "retry_count", 0) or 0),
        "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
    }
    record_task(
        {
            **source_meta,
            "success": True,
            "generation_success": True,
            "delivery_success": None,
            "prompt": request_prompt,
            "original_prompt": original_prompt,
            "request_prompt": request_prompt,
            "final_prompt": final_prompt,
            "used_model": result.used_model,
            "elapsed_seconds": round(elapsed, 2),
            "reference_images": len(refs),
            "count": len(files),
            "request_data": request_data,
            "response_data": response_data,
            "retry_count": int(getattr(result, "retry_count", 0) or 0),
            "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
            "request_image_paths": request_image_paths,
            "generated_image_paths": generated_image_paths,
            "generated_image_sources": result.source_media,
            "md5s": generated_image_md5s,
        }
    )
    return {
        "success": True,
        "original_prompt": original_prompt,
        "final_prompt": final_prompt,
        "files": files,
        "image_paths": generated_image_paths,
        "elapsed_seconds": elapsed,
        "used_model": result.used_model,
        "reference_images": len(refs),
        "request_data": request_data,
        "response_data": response_data,
        "request_image_paths": request_image_paths,
        "attempts": result.attempts,
        "retry_count": int(getattr(result, "retry_count", 0) or 0),
        "retry_exhausted": bool(getattr(result, "retry_exhausted", False)),
        "generated_image_sources": result.source_media,
    }
