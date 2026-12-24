"""Recall a bot-generated image on request; the platform decides if it is allowed."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from ..core.utils import redact_sensitive_text

RECALL_PHRASES = frozenset({
    "撤回", "撤回这个", "撤回这张", "撤回图片", "撤回这张图", "撤回这张图片", "撤回撤回",
    "删除这个", "删除这张", "删除图片", "删掉这个", "删掉这张", "不要发这个", "别发这个",
})



def recall_command_text(event: Any) -> str | None:
    """Return the normalized recall phrase, or None when not a recall request.

    Accepts ``撤回``, ``撤回这个``, ``删除这个``, ``不要发这个`` (with or without a
    leading ``/``), and optionally an ``@bot`` prefix.
    """
    raw = str(getattr(event, "message_str", "") or "").strip()
    if not raw:
        try:
            raw = str(extract_event_text_safe(event) or "").strip()
        except Exception:
            raw = ""
    text = raw.strip()
    if text.startswith("@"):
        parts = text.split(None, 1)
        text = parts[1].strip() if len(parts) == 2 else ""
    if text.startswith("/"):
        text = text[1:].strip()
    normalized = text.strip(" \t\r\n。！!~～，,。.、").lower()
    if normalized in {"recall", "recall_this"}:
        return "撤回"
    if normalized in RECALL_PHRASES:
        return "撤回"
    return None


def extract_event_text_safe(event: Any) -> str:
    from ..core.utils import extract_event_text
    return extract_event_text(event) or ""


def _reply_ids(event: Any) -> list[str]:
    ids: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in ids:
            ids.append(text)

    def walk(obj: Any, depth: int = 0) -> None:
        if obj is None or depth > 10:
            return
        if isinstance(obj, Mapping):
            if str(obj.get("type") or "").lower() in {"reply", "quote"}:
                data = obj.get("data") if isinstance(obj.get("data"), Mapping) else obj
                add(data.get("id") or data.get("message_id") or obj.get("id") or obj.get("message_id"))
            for key in ("chain", "message", "content", "quote", "reply"):
                walk(obj.get(key), depth + 1)
            return
        obj_type = type(obj).__name__.lower()
        if obj_type in {"reply", "quote"}:
            add(getattr(obj, "id", None) or getattr(obj, "message_id", None))
            for key in ("chain", "message", "content"):
                walk(getattr(obj, key, None), depth + 1)
            return
        if isinstance(obj, (list, tuple, set)):
            for item in obj:
                walk(item, depth + 1)

    message_obj = getattr(event, "message_obj", None)
    walk(getattr(message_obj, "message", None))
    walk(getattr(message_obj, "quote", None))
    walk(getattr(message_obj, "reply", None))
    raw = getattr(message_obj, "raw_message", None)
    if isinstance(raw, Mapping):
        walk(raw.get("message"))
    return ids


async def handle_generated_image_recall(plugin: Any, event: Any) -> str | None:
    """Attempt to recall a quoted bot image; return reply text when handled."""
    phrase = recall_command_text(event)
    if phrase is None:
        return None
    # Must quote a specific message; never guess an unquoted target.
    reply_ids = _reply_ids(event)
    if not reply_ids:
        return None

    bot = getattr(event, "bot", None)
    call_action = getattr(bot, "call_action", None)
    if not callable(call_action):
        call_action = getattr(getattr(bot, "api", None), "call_action", None)
    if not callable(call_action):
        return "这边暂时撤不了，平台不支持撤回消息。"

    scope = plugin._context_session_key(event) if hasattr(plugin, "_context_session_key") else ""
    with plugin._records_lock:
        records = [
            dict(record) for record in plugin._iter_generation_records(summary=True)
            if isinstance(record, Mapping)
        ]

    # 1) Match directly by recorded delivery message_id (fast, exact).
    candidates: list[tuple[Mapping[str, Any], str]] = []
    sent_time_by_mid: dict[str, float] = {}
    for record in records:
        for item in record.get("delivery_messages") or []:
            if not isinstance(item, Mapping):
                continue
            mid = str(item.get("message_id") or "").strip()
            m_scope = str(item.get("scope") or "")
            if mid in reply_ids and (not scope or not m_scope or m_scope == scope):
                candidates.append((record, mid))
                break

    # 2) Older records or adapters without delivery receipts: verify via get_msg
    # that the quoted message is a bot image, then match record by quote code or image.
    if not candidates:
        for reply_id in reply_ids:
            try:
                numeric_id = int(reply_id)
            except (TypeError, ValueError):
                continue
            routing: dict[str, Any] = {}
            message_obj = getattr(event, "message_obj", None)
            raw = getattr(message_obj, "raw_message", None)
            for owner in (raw, getattr(event, "raw_message", None), message_obj):
                sid = owner.get("self_id") if isinstance(owner, Mapping) else getattr(owner, "self_id", None)
                if sid is not None and str(sid).strip():
                    routing["self_id"] = sid
                    break
            try:
                payload = await asyncio.wait_for(
                    call_action("get_msg", message_id=numeric_id, **routing), timeout=5,
                )
            except Exception:
                continue
            if isinstance(payload, Mapping) and not payload.get("message") and isinstance(payload.get("data"), Mapping):
                payload = payload["data"]
            if not isinstance(payload, Mapping):
                continue
            sender = payload.get("sender") if isinstance(payload.get("sender"), Mapping) else {}
            bot_uid = str(sender.get("user_id") or payload.get("user_id") or "")
            self_uid = str(routing.get("self_id") or "")
            if self_uid and bot_uid != self_uid:
                return None  # Quoted another person's message; stay out of chat.
            msg_parts = payload.get("message") or []
            has_image = isinstance(msg_parts, str) and "[CQ:image" in msg_parts or any(
                isinstance(part, Mapping) and str(part.get("type") or "") == "image"
                for part in msg_parts
            ) if isinstance(msg_parts, (list, tuple)) else False
            if not has_image:
                return None
            linked: Mapping[str, Any] | None = None
            raw_text = str(payload.get("raw_message") or "")
            if isinstance(msg_parts, list):
                raw_text += " " + " ".join(
                    str((part.get("data") or {}).get("text") or "")
                    for part in msg_parts if isinstance(part, Mapping) and part.get("type") == "text"
                )
            import re
            codes = {m.upper() for m in re.findall(r"生图编号[：:]\s*([A-Z0-9]{6})", raw_text, re.I)}
            for record in records:
                if str(record.get("image_code") or "").upper() in codes and codes:
                    linked = record
                    break
            if linked is not None:
                candidates.append((linked, str(reply_id)))

    if not candidates:
        # 引用非本机器人生成图时保持安静，不打扰聊天。
        return None

    attempted = False
    for record, mid in candidates:
        try:
            await asyncio.wait_for(call_action("delete_msg", message_id=int(mid)), timeout=10)
        except Exception as exc:
            logger_msg = redact_sensitive_text(str(exc))[:120]
            try:
                from astrbot.api import logger
                logger.warning(f"[SelfieImage] 撤回图片失败 id={mid}: {logger_msg}")
            except Exception:
                pass
            return "这张没能撤掉，可能是发出去太久了，也可能是我这边权限不够。"
        attempted = True
        # 移除已撤回的投递记录，避免同一条消息重复处理。
        try:
            with plugin._records_lock:
                for row in list(getattr(plugin, "_records", []) or []):
                    if str(row.get("id")) == str(record.get("id")):
                        row["delivery_messages"] = [
                            item for item in (row.get("delivery_messages") or [])
                            if str(item.get("message_id") or "") != mid
                        ]
                database = plugin._record_database()
                if database is not None:
                    stored = plugin._generation_record(str(record.get("id") or ""))
                    if isinstance(stored, Mapping):
                        updated = dict(stored)
                        updated["delivery_messages"] = [
                            item for item in (stored.get("delivery_messages") or [])
                            if str(item.get("message_id") or "") != mid
                        ]
                        database.upsert_record(updated)
                elif getattr(plugin, "records_path", ""):
                    from ..core.utils import save_json_file
                    save_json_file(plugin.records_path, {"records": plugin._records})
        except Exception:
            pass

    if attempted:
        return "好，已经撤掉了。"
    return "这条刚才已经撤掉了。"
    if already:
        if expired:
            return "这张生成图已经超过 2 分钟，无法撤回了。"
        return "这条生成图已经撤回过了。"
    return "已撤回这张图片。"
