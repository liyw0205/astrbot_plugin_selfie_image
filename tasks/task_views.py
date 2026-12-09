"""Pure filtering and text formatting for generation task views."""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from typing import Any, Dict, List


STATUS_LABELS = {
    "queued": "排队",
    "running": "进行中",
    "succeeded": "完成",
    "partial_success": "部分完成",
    "failed": "失败",
    "cancelled": "已取消",
    "expired": "已过期",
    "delivery_failed": "生成成功但发送失败",
}

MEDIA_LABELS = {
    "image": "图片",
}

SOURCE_LABELS = {
    "web-test": "Web 试画",
    "studio-run": "创作画布",
    "record-retry": "记录重试",
    "llm-generate-image": "LLM 生图",
    "llm-generate-selfie": "LLM 自拍",
}

COMMAND_LABELS = {
    "command-draw": "/画",
    "command-raw-text-to-image": "/文生图",
    "command-raw-image-to-image": "/图生图",
    "command-random-image": "/随机生图",
    "command-random-nai": "/随机nai生图",
    "command-random-nai5": "/随机nai5生图",
    "command-selfie": "/自拍",
    "command-look-cos": "/看看COS",
    "command-look-legs": "/看看腿",
    "command-look-you": "/看看你",
    "command-group-selfie": "/合影",
    "command-nai": "/nai",
    "command-nai5": "/nai5",
}


def _task_command_label(task: Mapping[str, Any]) -> str:
    source = str(task.get("source") or "").strip().lower()
    return COMMAND_LABELS.get(source, task_source_label(task))


def _user_prompt(task: Mapping[str, Any], *, limit: int) -> str:
    request = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
    if "user_prompt" in request:
        value = request["user_prompt"]
    elif "raw_original_prompt" in request:
        value = request["raw_original_prompt"]
    elif str(task.get("source") or "") in {
        "command-selfie", "command-look-cos", "command-look-legs",
        "command-look-you", "command-group-selfie", "llm-generate-selfie",
    }:
        # Older selfie tasks only retained the internally assembled action.
        value = ""
    else:
        value = request.get("original_prompt") or request.get("prompt") or ""
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _concurrency_text(concurrency: Mapping[str, Any] | None) -> str:
    if concurrency is None:
        return ""
    try:
        channel_limit = max(0, int(concurrency.get("channel_limit") or 0))
        channel_active = max(0, int(concurrency.get("channel_active") or 0))
    except (TypeError, ValueError):
        channel_limit = channel_active = 0
    lines = []
    if channel_limit:
        lines.append(f"渠道并发：{channel_active}/{channel_limit}")
    lines.append(
        f"生图并发：{max(0, int(concurrency.get('active') or 0))}/{max(1, int(concurrency.get('limit') or 1))}"
    )
    return "\n".join(lines)


def task_media_type(task: Mapping[str, Any]) -> str:
    """Return the persisted task's normalized image classification."""
    request = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
    value = str(task.get("media_type") or request.get("media_type") or "").strip().lower()
    return "image"


def task_source_label(task: Mapping[str, Any]) -> str:
    """Return a stable Chinese label without exposing internal source names."""
    source = str(task.get("source") or "").strip().lower()
    if source in SOURCE_LABELS:
        return SOURCE_LABELS[source]
    if source.startswith("llm-"):
        return "LLM 调用"
    if source.startswith("web-"):
        return "Web 试画"
    if "retry" in source or "重试" in source:
        return "记录重试"
    if source.startswith("command-"):
        return "指令"
    return "指令" if source else "未知来源"


def filter_image_tasks(
    tasks: Iterable[Mapping[str, Any]],
    session_key: str = "",
    *,
    include_finished: bool = False,
    limit: int = 10,
    media_type: str = "",
) -> List[Dict[str, Any]]:
    active_status = {"queued", "running"}
    rows: List[Dict[str, Any]] = []
    items = sorted(
        tasks,
        key=lambda item: float(item.get("created_ts") or 0),
        reverse=True,
    )
    for task in items:
        owner = str(task.get("owner_session") or "")
        if session_key and owner and owner != session_key:
            continue
        if not include_finished and task.get("status") not in active_status:
            continue
        wanted_media = str(media_type or "").strip().lower()
        if wanted_media:
            if task_media_type(task) != wanted_media:
                continue
        source = str(task.get("source") or "")
        if session_key and source.startswith("web") and owner != session_key:
            continue
        rows.append(copy.deepcopy(dict(task)))
        if len(rows) >= max(1, limit):
            break
    return rows


def format_task_list_text(
    tasks: Iterable[Mapping[str, Any]],
    *,
    include_finished: bool = False,
    media_type: str = "",
    concurrency: Mapping[str, Any] | None = None,
) -> str:
    items = list(tasks)
    if not items:
        message = "最近没有任务记录。" if include_finished else "现在没有进行中的出图任务。"
        footer = _concurrency_text(concurrency)
        return message + ("\n" + footer if footer else "")
    lines = [
        "最近的任务：" if include_finished else "进行中的任务："
    ]
    for index, task in enumerate(items, 1):
        status = str(task.get("status") or "")
        status_cn = STATUS_LABELS.get(status, status)
        request = task.get("request_data") if isinstance(task.get("request_data"), dict) else {}
        media_type = task_media_type(task)
        kind = MEDIA_LABELS.get(media_type, media_type)
        prompt = _user_prompt(task, limit=60)
        progress = _progress_text(task)
        suffix = f" {progress}" if progress else ""
        queue = _queue_text(task)
        warning = str(task.get("timeout_warning") or "").strip()
        suffix += f" {queue}" if queue else ""
        stage = str(task.get("generation_stage_label") or "").strip()
        suffix += f" [{stage}]" if stage else ""
        delivery = _delivery_text(task)
        suffix += f" · {delivery}" if delivery else ""
        retry_mode = str(request.get("retry_mode") or "").strip()
        if retry_mode:
            retry_label = "图生图重绘" if retry_mode == "retry_img2img" else "纯文生图重绘"
            source_code = str(request.get("source_generation_id") or "").strip()
            suffix += f" [{retry_label}{' / ' + source_code if source_code else ''}]"
        suffix += f"（{warning}）" if warning else ""
        lines.append(f"{index}. [{status_cn}/{kind}] {_task_command_label(task)}{suffix}")
        if prompt:
            lines.append(f"提示词：{prompt}")
    if include_finished:
        lines.append("查看详情：/生图任务 历史 序号")
    else:
        lines.append("查看：/生图任务 序号；取消：/生图取消 序号")
    footer = _concurrency_text(concurrency)
    if footer:
        lines.append(footer)
    return "\n".join(lines)


def format_task_detail_text(
    task: Mapping[str, Any], *, sequence: int | None = None,
    concurrency: Mapping[str, Any] | None = None,
) -> str:
    request = task.get("request_data") if isinstance(task.get("request_data"), dict) else {}
    result = task.get("result") if isinstance(task.get("result"), dict) else {}
    media_type = task_media_type(task)
    status = str(task.get("status") or "")
    detail_labels = {**STATUS_LABELS, "running": "绘制中"}
    original_prompt = _user_prompt(task, limit=120)
    lines = [
        f"任务 {sequence}" if sequence is not None else "任务详情",
        f"状态：{detail_labels.get(status, status)}",
        f"来源：{task_source_label(task)}",
        f"指令：{_task_command_label(task)}",
        f"类型：{MEDIA_LABELS.get(media_type, media_type)}",
    ]
    if original_prompt:
        lines.append(f"提示词：{original_prompt}")
    retry_mode = str(request.get("retry_mode") or "").strip()
    if retry_mode:
        lines.append("模式：" + ("图生图重绘" if retry_mode == "retry_img2img" else "纯文生图重绘"))
        source_generation_id = str(request.get("source_generation_id") or "").strip()
        if source_generation_id:
            lines.append(f"参考上一张：{source_generation_id}")
        source_images = request.get("source_images")
        if isinstance(source_images, list):
            current_count = 0
            for item in source_images:
                if not isinstance(item, Mapping) or item.get("kind") != "current_reference":
                    continue
                try:
                    current_count += max(0, int(item.get("count") or 0))
                except (TypeError, ValueError):
                    continue
            if current_count:
                lines.append(f"本次引用图：{current_count} 张")
        feedback = str(request.get("feedback") or "").strip()
        if feedback:
            lines.append(f"修正反馈：{feedback[:180]}")
        strength = request.get("strength")
        if isinstance(strength, (int, float)) and not isinstance(strength, bool):
            lines.append(f"图生图强度：{strength:.2f}")
    progress = _progress_text(task)
    if progress:
        lines.append(f"进度：{progress}")
    if task.get("generation_stage_label"):
        lines.append(f"生成阶段：{task.get('generation_stage_label')}")
    delivery = _delivery_text(task)
    if delivery:
        lines.append(f"投递状态：{delivery}")
    queue = _queue_text(task)
    if queue:
        lines.append(f"队列：{queue}")
    if task.get("timeout_warning"):
        lines.append(f"提示：{task.get('timeout_warning')}")
    if task.get("error"):
        lines.append(f"原因：{task.get('error')}")
    linked_records = task.get("record_ids")
    if not isinstance(linked_records, list):
        linked_records = []
    linked_records = [str(item).strip() for item in linked_records if str(item).strip()]
    if linked_records:
        lines.append(f"关联记录：{', '.join(linked_records[:8])}" + (" …" if len(linked_records) > 8 else ""))
    used_model = result.get("used_model") or request.get("model")
    if used_model:
        lines.append(f"模型：{used_model}")
    result_files = (
        result.get("files")
        or result.get("image_paths")
        or result.get("generated_image_paths")
    )
    if result_files:
        lines.append(f"图片：{len(result_files)} 个")
    if task.get("status") in {"queued", "running"}:
        lines.append(f"已用时：{task.get('running_seconds', 0)} 秒")
    attempts = result.get("attempts") if isinstance(result.get("attempts"), list) else []
    if attempts:
        attempt_labels = []
        for index, item in enumerate(attempts[-6:], max(1, len(attempts) - 5)):
            if not isinstance(item, Mapping):
                continue
            label = str(item.get("label") or item.get("model") or item.get("channel") or "渠道").strip()
            outcome = "成功" if item.get("success") else "失败"
            elapsed = item.get("elapsed_seconds")
            suffix = f" {elapsed}s" if elapsed not in (None, "") else ""
            attempt_labels.append(f"#{index} {label} {outcome}{suffix}")
        if attempt_labels:
            lines.append("渠道尝试：" + "；".join(attempt_labels))
    failed_attempts = [item for item in attempts if isinstance(item, Mapping) and not item.get("success")]
    if failed_attempts:
        last = failed_attempts[-1]
        label = str(last.get("label") or last.get("model") or last.get("channel") or "上一次渠道")
        reason = str(last.get("error_user_message") or last.get("error") or "生成失败")
        lines.append(f"最近尝试：{label}，{reason[:120]}")
    retry_record_id = str(request.get("retry_record_id") or task.get("retry_record_id") or "").strip()
    if retry_record_id:
        lines.append("可在管理页任务详情中从关联记录重新执行。")
    footer = _concurrency_text(concurrency)
    if footer:
        lines.append(footer)
    return "\n".join(lines)


def _progress_text(task: Mapping[str, Any]) -> str:
    try:
        requested = max(0, int(task.get("requested_count") or 0))
        completed = max(0, int(task.get("completed_count") or 0))
    except (TypeError, ValueError):
        return ""
    if requested <= 0:
        return ""
    percent = task.get("progress_percent")
    try:
        percent_value = max(0, min(100, int(percent)))
    except (TypeError, ValueError):
        percent_value = int(round(completed * 100 / requested))
    return f"{completed}/{requested}（{percent_value}%）"


def _delivery_text(task: Mapping[str, Any]) -> str:
    result = task.get("result") if isinstance(task.get("result"), Mapping) else {}
    unknown = bool(task.get("delivery_unknown") or result.get("delivery_unknown"))
    failed = bool(task.get("delivery_failed") or result.get("delivery_failed"))
    delivery_success = task.get("delivery_success", result.get("delivery_success"))
    generation_success = task.get("generation_success", result.get("generation_success"))
    if unknown:
        return "发送状态未知"
    if failed or delivery_success is False:
        return "发送失败"
    if delivery_success is True:
        return "已发送"
    if generation_success is True:
        return "待确认"
    if generation_success is False:
        return "未发送"
    return ""


def _queue_text(task: Mapping[str, Any]) -> str:
    try:
        wait = max(0.0, float(task.get("queue_wait_seconds") or 0))
    except (TypeError, ValueError):
        wait = 0.0
    if task.get("queue_waiting"):
        try:
            position = max(0, int(task.get("queue_position") or 0))
        except (TypeError, ValueError):
            position = 0
        return f"排队 {wait:.1f}s" + (f" 第{position}位" if position else "")
    if wait > 0:
        return f"等待 {wait:.1f}s"
    return ""
