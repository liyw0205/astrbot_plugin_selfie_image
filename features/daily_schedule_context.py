"""Bounded, request-local life context shared with AstrBot chat."""

from __future__ import annotations

import re
from typing import Any

START = "<selfie_daily_context>"
END = "</selfie_daily_context>"
_BLOCK = re.compile(r"(?:\n)?" + re.escape(START) + r".*?" + re.escape(END), re.DOTALL)


def _text(value: Any, limit: int = 120) -> str:
    return " ".join(str(value or "").replace("<", "").replace(">", "").split())[:limit]


def build_schedule_context(payload: dict[str, Any]) -> str:
    schedule = payload.get("schedule")
    if not isinstance(schedule, dict):
        return ""
    lines = [
        "本轮角色生活背景；按需自然提及，不必逐项汇报。计划不代表已经发生，也不代表用户参与。",
        f"当前时间：{_text(payload.get('now'), 40)}；日程日期：{_text(schedule.get('date'), 20)}",
    ]
    current = payload.get("current_event")
    if isinstance(current, dict):
        lines.append("当前安排：" + _event_text(current))
    else:
        lines.append("当前安排：自由时间 / 转场；当前位置未确定。")
    outfit = _text(payload.get("current_outfit"), 200)
    if outfit:
        lines.append("当前穿搭：" + outfit)
    mood = _text((current or {}).get("status") or schedule.get("mood"), 80)
    if mood:
        lines.append("心情：" + mood)
    for key, label in (("previous_event", "上一段安排"), ("next_event", "接下来计划")):
        event = payload.get(key)
        if isinstance(event, dict):
            lines.append(label + "：" + _event_text(event, brief=True))
    body = "\n".join(lines)[:1150]
    return f"{START}\n{body}\n{END}"


def _event_text(event: dict[str, Any], *, brief: bool = False) -> str:
    span = ("次日 " if event.get("day_offset") else "") + _text(event.get("start"), 5) + "-" + _text(event.get("end"), 5)
    title = _text(event.get("title"), 60)
    activity = _text(event.get("activity") or event.get("status"), 80 if brief else 140)
    location = _text(event.get("location"), 60)
    return "；".join(part for part in (f"{span} {title}", activity, location) if part)


def replace_schedule_context(req: Any, context: str, *, text_part_type: Any = None) -> None:
    """Replace only our own block, preserving other plugins' request content."""
    system = str(getattr(req, "system_prompt", "") or "")
    cleaned = _BLOCK.sub("", system)
    if cleaned != system:
        req.system_prompt = cleaned
    parts = getattr(req, "extra_user_content_parts", None)
    if isinstance(parts, list):
        kept = []
        for part in parts:
            value = getattr(part, "text", None)
            if isinstance(value, str) and START in value:
                remaining = _BLOCK.sub("", value)
                if remaining != value:
                    if remaining.strip():
                        part.text = remaining
                        kept.append(part)
                    continue
            kept.append(part)
        parts[:] = kept
    if not context:
        return
    if text_part_type is not None and callable(getattr(text_part_type, "mark_as_temp", None)) and isinstance(parts, list):
        try:
            part = text_part_type(text=context)
            marked = part.mark_as_temp()
            parts.append(marked if marked is not None else part)
            return
        except Exception:
            pass
    req.system_prompt = str(getattr(req, "system_prompt", "") or "") + "\n" + context
