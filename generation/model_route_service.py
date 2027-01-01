"""Explicit model routing, access checks and model-selection record provenance.

Deep module behind the compatibility delegates on ``main.py``:
callers keep using ``_resolve_model_request_targets``, ``_command_model_error``,
``_model_request_record_context`` and related methods, while matching, permission
and fallback rules live in one place.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, List, Optional, Tuple

from ..features.model_selection import (
    NAI_LLM_REQUEST_DISALLOWED,
    NAI_MODEL_UNAVAILABLE,
    is_nai_model_request,
    is_nai_target,
    model_request_error,
    route_model_request,
)


def resolve_targets(plugin: Any, targets: List[Any], model_request: str = "") -> Tuple[List[Any], str, str]:
    routed, match_mode = route_model_request(
        model_request,
        targets or [],
        allow_cross_model_fallback=getattr(getattr(plugin, "config", None), "allow_cross_model_fallback", False) is True,
    )
    resolved_model = str(routed[0].model or "") if routed and str(model_request or "").strip() else ""
    return routed, resolved_model, match_mode


def ensure_model_access(plugin: Any, event: Any, model_request: str) -> str:
    if not is_nai_model_request(model_request):
        return ""
    if not plugin._nai_models_allowed(event):
        return NAI_LLM_REQUEST_DISALLOWED
    if not plugin._resolve_enabled_nai_targets(event, plugin._resolve_generation_targets(event)):
        return NAI_MODEL_UNAVAILABLE
    return ""


def disabled_targets_for_event(plugin: Any, event: Any) -> list:
    getter = getattr(getattr(plugin, "config", None), "disabled_image_targets", None)
    disabled = getter() if callable(getter) else []
    if disabled and not plugin._nai_models_allowed(event):
        return [target for target in disabled if not is_nai_target(target)]
    return disabled


def command_model_error(plugin: Any, event: Any, model_request: str) -> str:
    text = str(model_request or "").strip()
    if not text:
        return ""
    access_error = ensure_model_access(plugin, event, text)
    if access_error:
        return access_error
    targets = plugin._explicit_model_targets(event)
    return model_request_error(text, targets, disabled_targets=disabled_targets_for_event(plugin, event))


def model_record_context(
    plugin: Any,
    task_id: str,
    requested_count: int,
    model_request: str,
    event: Any = None,
    targets: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    _, resolved_model, match_mode = resolve_targets(
        plugin,
        targets if targets is not None else plugin._resolve_generation_targets(event),
        model_request,
    )
    context: Dict[str, Any] = {
        "task_id": task_id,
        "requested_count": requested_count,
        "requested_model": str(model_request or "").strip(),
        "resolved_model": resolved_model,
        "model_match_mode": match_mode,
    }
    # P1-B parsed-command provenance (available once image_prompt_service exposes it).
    if event is not None:
        try:
            from .image_prompt_service import cached_image_command
            parsed = cached_image_command(event)
            if parsed is not None:
                if not context.get("requested_model"):
                    context["requested_model"] = str(getattr(parsed, "model_request", "") or "")
                if getattr(parsed, "count_source", None):
                    context["count_source"] = str(parsed.count_source)
                if getattr(parsed, "prompt_source", None):
                    context["prompt_source"] = str(parsed.prompt_source)
        except Exception:
            pass
    task_getter = getattr(plugin, "get_web_image_task", None)
    if callable(task_getter) and task_id:
        try:
            task = task_getter(task_id)
        except Exception:
            task = {}
        request_data = task.get("request_data") if isinstance(task, Mapping) else {}
        if isinstance(request_data, Mapping):
            for key in (
                "retry_mode", "retry_fast", "source_generation_id", "source_record_id", "source_images",
                "count_source", "prompt_source", "nai_prompt_pool", "nai_prompt_id", "nai_prompt_version",
                "feedback", "last_feedback", "strength", "reference_fidelity", "negative_prompt",
            ):
                value = request_data.get(key)
                if isinstance(value, (str, int, float, bool)):
                    context[key] = value
                elif key == "source_images" and isinstance(value, list):
                    context[key] = [dict(item) for item in value if isinstance(item, Mapping)][:8]
    return context
