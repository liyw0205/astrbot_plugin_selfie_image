"""Bounded, cancellable one-pass image generation.

Image transports run on the caller's asyncio loop.  A timeout therefore waits
for aiohttp cancellation and session cleanup before the scheduler can reuse
that image slot.  Do not move network transport into ``asyncio.to_thread``:
cancelling its Future does not stop the underlying worker or HTTP request.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiohttp

from ..core.error_classify import (
    classify_generation_error,
    extract_upstream_error_detail,
    format_generation_error_message,
    format_timeout_user_message,
    retry_action,
    retry_after_seconds,
)
from ..core.models import ImageModelTarget
from ..core.proxy import (
    LOCAL_IMAGE_WAIT_SECONDS,
    ClientSessionRegistry,
    channel_client_session,
    image_client_timeout,
    parse_channel_proxy,
    target_session_proxy,
)
from ..core.providers import ImageGenerateRequest, ImageGenerateResult, create_adapter, nai_size_dimensions, resolve_image_resolution
from ..core.utils import redact_channel_attempts, redact_sensitive_text

SUCCESS = "success"
NEXT_KEY = "next_key"
NEXT_MODEL = "next_model"
STOP = "stop"


def _target_attempt_base(target: ImageModelTarget, attempt: int, key_index: int = 0, *, multi_key: bool = False) -> Dict[str, Any]:
    info = {
        "attempt": attempt,
        "channel": target.channel_name,
        "provider_type": target.provider_type,
        "model": target.model,
        "label": target.label,
        "timeout_seconds": target.timeout,
    }
    if multi_key:
        info["key_index"] = key_index + 1
    return info


def _target_with_api_key(target: ImageModelTarget, api_key: str) -> ImageModelTarget:
    cloned = copy.deepcopy(target)
    cloned.api_key = str(api_key or "").strip()
    return cloned


def _target_download_proxy(target: ImageModelTarget) -> str:
    """Resolve the result-URL proxy before SOCKS request targets are normalized."""
    extra = getattr(target, "extra", {}) or {}
    return str(extra.get("download_proxy") or getattr(target, "proxy", "") or "").strip()


def _proxy_identity(value: str) -> str:
    """Canonicalize proxy values for deciding whether one session can be reused."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = parse_channel_proxy(raw)
    except Exception:
        return raw
    return parsed.url if parsed is not None else ""


def _should_rotate_api_key(class_info: Dict[str, Any]) -> bool:
    category = str(class_info.get("category") or "")
    status = class_info.get("http_status")
    if category in {"auth", "rate_limit"}:
        return True
    if status in {401, 403, 429}:
        return True
    return False


def _should_advance_to_next_target(class_info: Dict[str, Any]) -> bool:
    category = str(class_info.get("category") or "")
    if category in {"param", "not_found", "quota", "timeout", "network", "server", "rate_limit", "auth", "unknown", "fatal", "safety"}:
        return True
    return bool(class_info.get("retryable", True))


def judge_attempt(result: ImageGenerateResult) -> str:
    """Pure decision: keep going to next key / next model, or accept success."""
    if result.images and not result.error:
        return SUCCESS
    info = classify_generation_error(result.error or "生成失败")
    if _should_rotate_api_key(info):
        return NEXT_KEY
    return NEXT_MODEL


def _remove_reference_echoes(
    result: ImageGenerateResult,
    references: List[Any],
) -> int:
    """Drop upstream outputs that are byte-identical to a request reference.

    Some image relays occasionally return the input image as a successful
    output for an image-to-image request.  Treating that response as a normal
    result makes the caller send the persona/reference image back to the chat.
    Exact-byte matching is intentional: it cannot discard a legitimately
    edited image that only happens to look similar.
    """
    if not result.images or not references:
        return 0
    reference_digests = {
        hashlib.sha256(bytes(reference.data)).digest()
        for reference in references
        if getattr(reference, "data", None)
    }
    if not reference_digests:
        return 0
    kept = []
    removed = 0
    for image in result.images:
        if hashlib.sha256(bytes(image)).digest() in reference_digests:
            removed += 1
        else:
            kept.append(image)
    if removed:
        result.images = kept
        result.reference_echo_count = int(getattr(result, "reference_echo_count", 0) or 0) + removed
    return removed


def _sync_try_model(target: ImageModelTarget, req: ImageGenerateRequest, budget: int) -> ImageGenerateResult:
    """Run one model in a private loop so the bot loop cannot be blocked."""

    async def _go() -> ImageGenerateResult:
        timeout = image_client_timeout(budget)
        request_target = copy.deepcopy(target)
        request_target.timeout = int(budget)
        request_proxy = str(getattr(request_target, "proxy", "") or "").strip()
        download_proxy = _target_download_proxy(request_target)
        async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as base:
            async with channel_client_session(request_proxy, base, budget) as owned:
                if _proxy_identity(download_proxy) == _proxy_identity(request_proxy):
                    adapter = create_adapter(target_session_proxy(request_target), owned)
                    return await adapter.generate(req)
                # Keep HTTP downloads on the direct fallback session when the
                # generation request uses a SOCKS connector.
                async with channel_client_session(download_proxy, base, budget) as download_owned:
                    adapter = create_adapter(target_session_proxy(request_target), owned, download_owned)
                    return await adapter.generate(req)

    try:
        return asyncio.run(asyncio.wait_for(_go(), timeout=max(1, int(budget))))
    except asyncio.TimeoutError:
        return ImageGenerateResult(error=format_timeout_user_message("local", budget))
    except Exception as exc:
        return ImageGenerateResult(error=str(exc))


async def _try_model(
    target: ImageModelTarget,
    req: ImageGenerateRequest,
    budget: int,
    session: Optional[Any],
) -> ImageGenerateResult:
    """Run one cancellable model attempt and wait for cleanup on timeout."""

    async def run() -> ImageGenerateResult:
        if isinstance(session, ClientSessionRegistry):
            return await _try_on_registry(target, req, session, budget)
        if session is not None:
            return await _try_on_session(target, req, session, budget)
        timeout = image_client_timeout(budget)
        async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as base:
            return await _try_on_session(target, req, base, budget)

    try:
        return await asyncio.wait_for(run(), timeout=max(1, int(budget)))
    except asyncio.TimeoutError:
        return ImageGenerateResult(error=format_timeout_user_message("local", budget))
    except Exception as exc:
        return ImageGenerateResult(error=str(exc))


async def _try_on_session(
    target: ImageModelTarget,
    req: ImageGenerateRequest,
    session: aiohttp.ClientSession,
    budget: int,
) -> ImageGenerateResult:
    request_target = copy.deepcopy(target)
    request_target.timeout = int(budget)
    request_proxy = str(getattr(request_target, "proxy", "") or "").strip()
    download_proxy = _target_download_proxy(request_target)
    async with channel_client_session(request_proxy, session, budget) as owned:
        if _proxy_identity(download_proxy) == _proxy_identity(request_proxy):
            adapter = create_adapter(target_session_proxy(request_target), owned)
            return await adapter.generate(req)
        async with channel_client_session(download_proxy, session, budget) as download_owned:
            adapter = create_adapter(target_session_proxy(request_target), owned, download_owned)
            return await adapter.generate(req)


async def _try_on_registry(
    target: ImageModelTarget,
    req: ImageGenerateRequest,
    registry: ClientSessionRegistry,
    budget: int,
) -> ImageGenerateResult:
    """Run an attempt using a plugin-owned persistent transport."""
    request_target = copy.deepcopy(target)
    request_target.timeout = int(budget)
    proxy_value = getattr(request_target, "proxy", "") or ""
    owned = await registry.get_session(proxy_value, budget)
    download_proxy = _target_download_proxy(request_target)
    download_owned = await registry.get_session(download_proxy, budget)
    normalized_target = target_session_proxy(request_target)
    if download_owned is owned:
        adapter = create_adapter(normalized_target, owned)
    else:
        adapter = create_adapter(normalized_target, owned, download_owned)
    return await adapter.generate(req)


async def generate_image_with_fallback(
    targets: List[ImageModelTarget],
    req: ImageGenerateRequest,
    session: Optional[Any] = None,
    max_attempts: Optional[int] = None,
    global_timeout: Optional[int] = None,
    request_factory: Optional[Callable[[ImageModelTarget], ImageGenerateRequest]] = None,
    target_slot_acquire: Optional[Callable[[ImageModelTarget], bool]] = None,
    target_slot_release: Optional[Callable[[ImageModelTarget], None]] = None,
    target_slot_wait: Optional[Callable[[List[ImageModelTarget], float], Awaitable[None]]] = None,
) -> ImageGenerateResult:
    if not targets:
        return ImageGenerateResult(error="未配置生图模型")

    chain_timeout = max(10, int(global_timeout or getattr(targets[0], "timeout", None) or 180))
    deadline = time.monotonic() + chain_timeout
    last_error = "未配置生图模型"
    attempts: List[Dict[str, Any]] = []
    limit = len(targets)
    if max_attempts is not None:
        limit = max(1, min(len(targets), int(max_attempts)))
    slot_admission_enabled = callable(target_slot_acquire) and callable(target_slot_release)
    pending = list(enumerate(targets[:limit], start=1))
    deferred: List[tuple[int, ImageModelTarget]] = []
    skipped_slots: set[int] = set()
    next_key_index: Dict[int, int] = {}

    def failed_attempt_count() -> int:
        return sum(
            1 for item in attempts
            if not item.get("success") and item.get("error_category") != "model_concurrency"
        )

    while pending or deferred:
        remain = deadline - time.monotonic()
        if remain <= 1:
            return ImageGenerateResult(
                error=redact_sensitive_text(format_timeout_user_message("global", chain_timeout)),
                attempts=redact_channel_attempts(attempts),
            )
        if not pending:
            try:
                await target_slot_wait([target for _index, target in deferred], remain)
            except asyncio.TimeoutError:
                return ImageGenerateResult(
                    error=redact_sensitive_text(format_timeout_user_message("global", chain_timeout)),
                    attempts=redact_channel_attempts(attempts),
                )
            pending, deferred = deferred, []
            continue
        index, target = pending.pop(0)

        label = redact_sensitive_text(target.label)
        api_keys = target.resolved_api_keys() if hasattr(target, "resolved_api_keys") else ([target.api_key] if target.api_key else [""])
        if not api_keys:
            api_keys = [""]

        target_slot_denied = False
        for key_index in range(next_key_index.get(index, 0), len(api_keys)):
            api_key = api_keys[key_index]
            remain = deadline - time.monotonic()
            if remain <= 1:
                return ImageGenerateResult(
                    error=redact_sensitive_text(format_timeout_user_message("global", chain_timeout)),
                    attempts=redact_channel_attempts(attempts),
                )
            if slot_admission_enabled and not target_slot_acquire(target):
                attempt_info = _target_attempt_base(
                    target, index, key_index=key_index, multi_key=len(api_keys) > 1
                )
                reason = "渠道并发已达上限，等待空位" if callable(target_slot_wait) else "渠道并发已达上限，已跳过"
                attempt_info.update({
                    "elapsed_seconds": 0.0,
                    "success": False,
                    "error": reason,
                    "error_user_message": reason,
                    "error_category": "model_concurrency",
                    "retryable": True,
                    "image_count": 0,
                    "retry_count": failed_attempt_count(),
                    "retry_action": NEXT_MODEL if index < limit else STOP,
                    "retry_reason": "model_concurrency",
                })
                if index not in skipped_slots:
                    attempts.append(attempt_info)
                    skipped_slots.add(index)
                if callable(target_slot_wait):
                    next_key_index[index] = key_index
                    deferred.append((index, target))
                last_error = f"{label}: {reason}"
                target_slot_denied = True
                break
            # The global deadline limits the whole fallback chain. A single
            # image-model request is hard-capped at 180s even if a caller
            # supplies a target that still carries the global timeout.
            target_timeout = max(
                1,
                min(LOCAL_IMAGE_WAIT_SECONDS, int(getattr(target, "timeout", 0) or LOCAL_IMAGE_WAIT_SECONDS)),
            )
            budget = max(1, min(target_timeout, int(remain)))
            attempt_info = _target_attempt_base(target, index, key_index=key_index, multi_key=len(api_keys) > 1)
            attempt_info["timeout_seconds"] = budget
            started = time.monotonic()
            try:
                active = _target_with_api_key(target, api_key) if api_key else target
                active_req = request_factory(target) if request_factory is not None else req
                if target.provider_type == "novelai":
                    width, height = nai_size_dimensions(active_req.nai_size)
                    active_req = replace(active_req, aspect_ratio=f"{width}:{height}", resolution=f"{width}x{height}")
                    attempt_info.update({"nai_size": active_req.resolution, "width": width, "height": height})
                else:
                    active_req = replace(
                        active_req,
                        resolution=resolve_image_resolution(active_req.resolution, target.model),
                    )
                attempt_info["resolution"] = active_req.resolution
                result = await _try_model(active, active_req, budget, session)
            finally:
                if slot_admission_enabled:
                    target_slot_release(target)
            wall = time.monotonic() - started
            elapsed = round(min(wall, float(budget)), 2)
            attempt_info["elapsed_seconds"] = elapsed
            result_timings = getattr(result, "stage_timings", None)
            if isinstance(result_timings, dict) and result_timings:
                attempt_info["stage_timings"] = dict(result_timings)

            reference_echo_count = _remove_reference_echoes(result, req.images)
            if reference_echo_count:
                attempt_info["reference_echo_count"] = reference_echo_count
                if not result.images and not result.error:
                    result.error = "上游仅返回参考图，未生成新图片"

            decision = judge_attempt(result)
            if decision == SUCCESS:
                attempt_info["success"] = True
                attempt_info["image_count"] = len(result.images)
                attempt_info["retry_count"] = failed_attempt_count()
                attempt_info["retry_action"] = STOP
                attempts.append(attempt_info)
                result.used_model = label
                result.retry_count = failed_attempt_count()
                result.attempts = redact_channel_attempts([*attempts, *getattr(result, "attempts", [])])
                return result

            raw_error = str(result.error or "生成失败")
            safe_error = redact_sensitive_text(raw_error)
            class_info = classify_generation_error(safe_error)
            display_error = format_generation_error_message(safe_error, class_info)
            last_error = f"{label}: {display_error}"
            attempt_info["success"] = False
            attempt_info["error"] = raw_error
            attempt_info["error_user_message"] = display_error
            attempt_info["upstream_detail"] = extract_upstream_error_detail(
                safe_error,
                str(class_info.get("category") or ""),
            )
            attempt_info["error_category"] = class_info.get("category")
            if class_info.get("http_status") is not None:
                attempt_info["http_status"] = class_info["http_status"]
            attempt_info["retryable"] = bool(class_info.get("retryable"))
            attempt_info["image_count"] = len(result.images or [])
            attempt_info["retry_count"] = failed_attempt_count()
            next_key_available = decision == NEXT_KEY and key_index + 1 < len(api_keys)
            next_target_available = index < limit
            action = retry_action(
                safe_error,
                has_next_key=next_key_available,
                has_next_target=next_target_available,
            )
            # Keep existing key/model rotation behavior while exposing the
            # policy decision to records and monitoring consumers.
            if decision == NEXT_KEY and next_key_available:
                action = NEXT_KEY
            elif decision == NEXT_MODEL and next_target_available:
                action = NEXT_MODEL
            else:
                action = STOP
            attempt_info["retry_action"] = action
            attempt_info["retry_reason"] = str(class_info.get("category") or "unknown")
            delay = retry_after_seconds(safe_error)
            if delay:
                attempt_info["retry_after_seconds"] = delay
            attempts.append(attempt_info)

            if decision == NEXT_KEY and key_index + 1 < len(api_keys):
                if delay:
                    await asyncio.sleep(delay)
                continue
            break
        if target_slot_denied:
            continue

    if time.monotonic() >= deadline:
        return ImageGenerateResult(
            error=redact_sensitive_text(format_timeout_user_message("global", chain_timeout)),
            attempts=redact_channel_attempts(attempts),
        )
    result = ImageGenerateResult(error=redact_sensitive_text(last_error), attempts=redact_channel_attempts(attempts))
    result.retry_count = failed_attempt_count()
    result.retry_exhausted = bool(attempts)
    return result
