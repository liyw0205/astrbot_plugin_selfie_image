"""Pure access, quota, and prompt policy checks."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Dict

from ..core.utils import event_group_id


def simple_mode_enabled_for_event(config: Any, event: Any = None) -> bool:
    """Only an explicit per-group choice suppresses generation metadata."""
    group_id = event_group_id(event) if event is not None else ""
    group_config = (getattr(config, "group_chat_configs", {}) or {}).get(group_id, {}) if group_id else {}
    return group_config.get("simple_mode") is True


def audit_enabled_for_event(config: Any, kind: str, event: Any = None) -> bool:
    """An explicit group choice overrides the global audit default."""
    field = f"enable_{kind}_audit"
    enabled = bool(getattr(config, f"image_{field}", False))
    group_id = event_group_id(event) if event is not None else ""
    group_config = (getattr(config, "group_chat_configs", {}) or {}).get(group_id, {}) if group_id else {}
    choice = group_config.get(field)
    return choice if isinstance(choice, bool) else enabled


def access_status(
    *,
    user_id: str,
    group_id: str,
    blocked_users: Iterable[str],
    usable_users: Iterable[str],
    whitelist_users: Iterable[str],
    whitelist_groups: Iterable[str],
    group_chat_configs: Mapping[str, Mapping[str, Any]] | None = None,
    usable_users_enabled: bool = False,
    usable_groups: Iterable[str] = (),
) -> Dict[str, Any]:
    blocked = set(blocked_users or [])
    usable = set(usable_users or [])
    usable_group_set = set(usable_groups or [])
    user_whitelist = set(whitelist_users or [])
    group_whitelist = set(whitelist_groups or [])
    status = {
        "user_id": user_id,
        "group_id": group_id,
        "allowed": True,
        "unlimited": False,
        "whitelist": False,
        "reason": "",
    }
    group_chat_configs = group_chat_configs or {}
    group_key = str(group_id or "")
    has_group_config = group_key in group_chat_configs
    group_config = group_chat_configs.get(group_key, {})
    group_type = str(group_config.get("chat_type") or "none").strip().lower()
    if usable_users_enabled and (usable or usable_group_set):
        if user_id in usable:
            return status
        if group_id and group_id in usable_group_set:
            status.update({"unlimited": True, "whitelist": True})
            return status
        status.update({"allowed": False, "reason": "可用名单"})
        return status
    if group_id and group_type == "black":
        status.update({"allowed": False, "reason": "群聊黑名单"})
        return status
    if user_id and user_id in blocked:
        status.update({"allowed": False, "reason": "用户黑名单"})
        return status
    if usable and user_id not in usable:
        status.update({"allowed": False, "reason": "可使用人员白名单"})
        return status
    if user_id in user_whitelist or (
        group_id and (group_type == "white" or (group_id in group_whitelist and not has_group_config))
    ):
        status["unlimited"] = True
        status["whitelist"] = True
    return status


def permission_denied_message(status: Mapping[str, Any]) -> str:
    if status.get("allowed"):
        return ""
    if status.get("reason") == "群聊黑名单":
        return "当前群聊已被加入黑名单，无法使用生图功能。"
    if status.get("reason") == "可使用人员白名单":
        return "当前仅允许可使用人员白名单内用户使用生图功能。"
    if status.get("reason") == "可用名单":
        return "当前仅允许全局可用名单内的用户或群聊使用生图功能。"
    return "你已被加入用户黑名单，无法使用生图功能。"


def quota_error_message(
    status: Mapping[str, Any],
    usage_stats: Mapping[str, Any],
    *,
    enabled: bool,
    limit: int,
    requested_count: int = 1,
    reserved_count: int = 0,
) -> str:
    permission_error = permission_denied_message(status)
    if permission_error:
        return permission_error
    if not enabled or status.get("unlimited"):
        return ""
    user_id = str(status.get("user_id") or "")
    users = usage_stats.get("users") if isinstance(usage_stats.get("users"), Mapping) else {}
    row = users.get(user_id) if isinstance(users.get(user_id), Mapping) else {}
    used = int(row.get("count", 0))
    reserved = max(0, int(reserved_count or 0))
    if used + max(1, requested_count) + reserved <= limit:
        return ""
    active_suffix = f"（{reserved}张生成中）" if reserved else ""
    return f"今日生图次数已用完：{used}/{limit}{active_suffix}。"


def blocked_prompt_word(prompt: str, blocked_words: Iterable[str]) -> str:
    low_text = str(prompt or "").lower()
    for word in blocked_words or []:
        if word and str(word).lower() in low_text:
            return f"提示词包含禁用词：{word}"
    return ""
