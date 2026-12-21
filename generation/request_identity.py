"""Local request identity; message text is never used as paid-task authorization."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from typing import Any

from ..core.utils import event_user_id


def _field(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, Mapping) else getattr(value, key, None)


def generation_scope(plugin: Any, event: Any) -> str:
    """Include transport, bot instance, conversation, and initiating user."""
    if event is None:
        return "web"
    message = _field(event, "message_obj")
    owners = (event, message, _field(message, "raw_message"), _field(event, "raw_message"))
    bot = next((str(_field(owner, "self_id")) for owner in owners if _field(owner, "self_id")), "")
    platform = ""
    getter = getattr(event, "get_platform_name", None)
    if callable(getter):
        platform = str(getter() or "")
    return json.dumps([platform, bot, plugin._context_session_key(event), event_user_id(event)], ensure_ascii=False)


def generation_request_key(plugin: Any, event: Any) -> str:
    """Stable for a delivered message, even when the LLM changes tool arguments."""
    if event is None:
        return ""
    message = _field(event, "message_obj")
    owners = (message, event, _field(message, "raw_message"), _field(event, "raw_message"))
    message_id = next((str(_field(owner, "message_id")) for owner in owners if _field(owner, "message_id")), "")
    if not message_id:
        # Only deduplicate the same live event when the adapter has no message ID.
        # Do not hash message text: a later intentional request may be identical.
        nonce = _field(event, "_selfie_request_nonce")
        if not nonce:
            nonce = uuid.uuid4().hex
            try:
                if isinstance(event, dict):
                    event["_selfie_request_nonce"] = nonce
                else:
                    setattr(event, "_selfie_request_nonce", nonce)
            except (AttributeError, TypeError):
                return ""
        message_id = f"live:{nonce}"
    value = generation_scope(plugin, event) + "|" + message_id
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def existing_event_task(plugin: Any, event: Any) -> dict:
    key = generation_request_key(plugin, event)
    lock = getattr(plugin, "_web_task_lock", None)
    if not key or lock is None:
        return {}
    with lock:
        for task in getattr(plugin, "_web_tasks", {}).values():
            if isinstance(task, Mapping) and task.get("request_key") == key:
                return dict(task)
    return {}


def llm_task_response(task: Mapping[str, Any]) -> str:
    """Expose only task facts, never equate generated files with delivery."""
    task_id = str(task.get("task_id") or "")
    status = str(task.get("status") or "not_submitted")
    result = task.get("result") if isinstance(task.get("result"), Mapping) else {}
    delivery = task.get("delivery_success", result.get("delivery_success"))
    unknown = bool(task.get("delivery_unknown") or result.get("delivery_unknown"))
    failed = bool(task.get("delivery_failed") or result.get("delivery_failed"))
    state = (
        "delivery_unknown" if unknown else "delivery_failed" if failed else
        "delivery_confirmed" if delivery is True else
        "generated" if task.get("generation_success") or result.get("generation_success") else status
    )
    # A durable row created only to record a preflight rejection (quota, policy)
    # was never submitted to a generator. ``accepted`` must not claim otherwise.
    submitted = bool(task_id and status != "not_submitted" and not task.get("quota_error"))
    facts = {
        "accepted": submitted,
        "task_id": task_id,
        "status": status,
        "state": state,
        "deduplicated": bool(task.get("deduplicated")),
        "delivery_confirmed": delivery is True and not unknown and not failed,
    }
    if task.get("error"):
        from ..core.utils import redact_sensitive_text
        facts["error"] = redact_sensitive_text(str(task["error"]))[:200]
    return "[IMAGE_TASK] " + json.dumps(facts, ensure_ascii=False) + (
        "\n仅按这些事实简短回复。queued/running 表示已提交但尚未完成；未确认投递不说已发图。"
        "后台负责最终图片或失败通知，不重复通知、不自动重试。重复请求只查询原 task_id。"
    )
