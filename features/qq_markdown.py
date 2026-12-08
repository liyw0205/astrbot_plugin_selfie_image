"""QQ Official Markdown presentation helpers."""

from __future__ import annotations

import re
from html import escape
from typing import Any, Mapping


_COMMANDS = (
    "生图记录状态", "查看生图提示词", "最近生图记录", "生图帮助", "生图状态",
    "生图任务", "生图取消", "生图重发", "生图模型", "记录复用", "查看提示词",
    "预设添加", "预设删除", "预设查看", "看看COS", "看看腿", "看看你",
    "形象人设添加", "形象人设设置", "形象人设移除", "形象状态", "文生图", "图生图",
    "衣橱添加", "衣橱轮换", "衣橱删除", "衣橱启用", "衣橱停用", "衣橱穿",
    "形象查看", "形象切换", "形象设置", "形象移除", "形象清除", "形象刷新",
    "今日日程", "生图加黑", "生图加白", "生图释放", "衣橱",
    "看看cos", "看看Cos", "看看", "合照", "合影", "自拍", "预设", "生图help",
    "NAI5", "NAI", "nai5", "nai", "生图", "画",
)
_COMMAND_RE = re.compile(
    r"(?<![\w/:])/(?:预设(?:[ \t]+查看)?[ \t]+\d+|"
    r"看看COS[ \t]+(?:全部|列表)(?:[ \t]+\d+)?|"
    r"看看COS[ \t]+查看(?:[ \t]+[^，。；\n]+)?|"
    r"生图任务(?:[ \t]+(?:历史(?:[ \t]+\d+)?|\d+))?|"
    r"生图取消(?:[ \t]+(?:\d+|[A-Za-z0-9_-]{8,}))?|"
    r"生图模型(?:[ \t]+(?:\d+|清除|默认|reset|clear|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?|"
    r"记录复用(?:[ \t]+[A-Za-z0-9_-]+)?|"
    r"查看提示词(?:[ \t]+(?:[A-Fa-f0-9]{6}|最近))?|"
    r"查看生图提示词(?:[ \t]+[A-Fa-f0-9]{6})?|"
    r"生图(?:记录)?状态(?:[ \t]+(?:1h|24h|7d|30d))?(?:[ \t]+\d+)?|"
    + "|".join(re.escape(command) for command in _COMMANDS) + r")(?![ \t]+序号)(?=$|[\s，。；：、（)])"
)
_LABEL_RE = re.compile(r"^([^\n:：]{1,18}[：:])([ \t]*)$")
_PRESET_ITEM_RE = re.compile(r"^(\d+\. )(.+)$")
_TASK_ITEM_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_PROMPT_CONTENT_RE = re.compile(r"^\s*(?:提示词|原始提示词|修正反馈)[：:]")
_TASK_COMMAND_RE = re.compile(r"^\s*指令[：:]")
_COS_LIST_HEADER_RE = re.compile(r"^看看COS 随机池（\d+套）：$")


def _command_input(command: str, label: str = "") -> str:
    return f'<qqbot-cmd-input text="{escape(command, quote=True)}" show="{escape(label or command, quote=True)}" />'


def _fenced_code_block(text: str) -> str:
    value = str(text or "")
    longest = max((len(run) for run in re.findall(r"`+", value)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{value}\n{fence}"


def _task_item_with_cancel(line: str, task_cancel_ids: Mapping[int, str] | None) -> str:
    match = _TASK_ITEM_RE.fullmatch(line)
    if not match or not task_cancel_ids:
        return line
    try:
        sequence = int(match.group(2))
    except ValueError:
        return line
    task_id = str(task_cancel_ids.get(sequence, "") or "").strip()
    if not _TASK_ID_RE.fullmatch(task_id):
        return line

    cancel_command = "/生图取消 " + task_id
    item_text = re.sub(
        r"(?<=\[)进行中(?=/)",
        lambda _match: _command_input(cancel_command, "进行中"),
        match.group(3),
        count=1,
    )
    return f"{match.group(1)}{_command_input(cancel_command, str(sequence) + '.')} {item_text}"


def format_qq_markdown(text: str, *, task_cancel_ids: Mapping[int, str] | None = None) -> str:
    """Add light structure and command inputs to a plugin-owned text reply."""
    value = str(text or "")
    if not value or len(value) > 2000 or "<qqbot-cmd-input" in value:
        return value

    lines = value.split("\n")
    nonempty = [index for index, line in enumerate(lines) if line.strip()]
    if len(nonempty) > 1:
        first = nonempty[0]
        title = lines[first].strip()
        if (
            len(title) <= 72
            and not title.startswith(("**", "#", "<"))
            and not title.endswith(("。", "！", "？", ".", "!", "?"))
            and not _COMMAND_RE.search(title)
        ):
            lines[first] = f"**{title}**"

        for index, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("【") and stripped.endswith("】") and not stripped.startswith("**"):
                lines[index] = f"**{stripped}**"
                continue
            match = _LABEL_RE.fullmatch(stripped)
            if match and not stripped.startswith("**"):
                lines[index] = f"**{match.group(1)}**"

    has_task_list = any("进行中的任务：" in line or "最近的任务：" in line for line in lines)
    has_cos_list = any(
        _COS_LIST_HEADER_RE.fullmatch(line.strip().strip("*"))
        for line in lines
    )

    def format_line(line: str, *, preset_items: bool) -> str:
        if has_cos_list:
            item = _PRESET_ITEM_RE.fullmatch(line)
            if item:
                title = item.group(2)
                return item.group(1) + _command_input("/看看COS 查看 " + title, title)
        if preset_items:
            item = _PRESET_ITEM_RE.fullmatch(line)
            if item:
                return item.group(1) + _command_input("/画 " + item.group(2), item.group(2))
        if has_task_list and _TASK_ITEM_RE.fullmatch(line):
            return _task_item_with_cancel(line, task_cancel_ids)
        if _PROMPT_CONTENT_RE.match(line) or _TASK_COMMAND_RE.match(line):
            return line
        return _COMMAND_RE.sub(lambda match: _command_input(match.group(0)), line)

    preset_items = False
    basic_lines = []
    for line in lines:
        if line.strip() == "**预设名：**":
            preset_items = True
            basic_lines.append(line)
            continue
        basic_lines.append(format_line(line, preset_items=preset_items))
    structured = "\n".join(lines)
    basic = "\n".join(basic_lines)
    if len(basic) > 2000:
        return structured if len(structured) <= 2000 else value

    formatted_lines = []
    preset_items = False
    for line in lines:
        if line.strip() == "**预设名：**":
            preset_items = True
            formatted_lines.append(line)
            continue
        formatted_lines.append(format_line(line, preset_items=preset_items))

    if has_task_list:
        spaced_lines = []
        for index, line in enumerate(formatted_lines):
            stripped = lines[index].strip()
            previous = spaced_lines[-1] if spaced_lines else ""
            if (
                _TASK_ITEM_RE.fullmatch(lines[index])
                or stripped.startswith(("提示词：", "查看：", "查看详情：", "渠道并发：", "生图并发："))
                or "进行中的任务：" in stripped
                or "最近的任务：" in stripped
            ) and previous:
                if previous.strip():
                    spaced_lines.append("")
            spaced_lines.append(line)
        formatted_lines = spaced_lines

    formatted = "\n".join(formatted_lines)
    # Command tags can make a short list much larger; retain the complete original.
    return formatted if len(formatted) <= 2000 else basic


def reply_result(
    plugin: Any,
    event: Any,
    text: str,
    *,
    raw: bool = False,
    code_block: bool = False,
    code_blocks: tuple[str, ...] = (),
    task_cancel_ids: Mapping[int, str] | None = None,
) -> Any:
    """Format only replies explicitly created by this plugin, including direct sends."""
    plain_parts = ((text,) if text else ()) + code_blocks
    plain_text = "\n\n".join(plain_parts) if code_blocks else text
    if raw or not getattr(getattr(plugin, "config", None), "image_qq_official_markdown", True):
        return event.plain_result(plain_text)
    try:
        if event.get_platform_name() != "qq_official":
            return event.plain_result(plain_text)
    except Exception:
        return event.plain_result(plain_text)
    if code_blocks:
        blocks = [_fenced_code_block(prompt) for prompt in code_blocks]
        if text:
            blocks.insert(0, format_qq_markdown(text, task_cancel_ids=task_cancel_ids))
        rendered = "\n\n".join(blocks)
    else:
        rendered = _fenced_code_block(text) if code_block else format_qq_markdown(text, task_cancel_ids=task_cancel_ids)
    result = event.plain_result(rendered)
    return result.use_markdown(True).use_t2i(False)


def connected_platforms(plugin: Any) -> list[dict[str, str]]:
    """Return safe adapter labels and runtime states for the dashboard."""
    try:
        manager = getattr(getattr(plugin, "context", None), "platform_manager", None)
        platforms = getattr(manager, "platform_insts", None)
        if platforms is None and callable(getattr(manager, "get_insts", None)):
            platforms = manager.get_insts()
        platforms = list(platforms or [])
    except Exception:
        return []

    rows: list[dict[str, str]] = []
    for platform in platforms:
        try:
            meta = platform.meta()
            instance_id = str(getattr(meta, "id", "") or "").strip()
            name = str(getattr(meta, "name", "") or "").strip()
            display_name = str(getattr(meta, "adapter_display_name", "") or "").strip()
        except Exception:
            instance_id = str(getattr(platform, "id", "") or "").strip()
            name = str(getattr(platform, "name", "") or "").strip()
            display_name = ""
        try:
            status = getattr(platform, "status", "unknown")
            status = str(getattr(status, "value", status) or "unknown").strip().lower()
        except Exception:
            status = "unknown"
        rows.append({"id": instance_id, "name": name, "display_name": display_name, "status": status})
    return rows
