"""Task stage diagnostics, queue context and record detail helpers for P3-A.

Only observed state is reported: stages that never ran stay absent from
``stage_timings`` and missing historical fields are left empty so the panel
can display ``未知`` without fabricating facts.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from typing import Any, Dict, List, Optional

from ..core.utils import redact_sensitive_text


STAGE_FLOW: tuple[tuple[str, str], ...] = (
    ("reference", "参考读取"),
    ("processing", "处理"),
    ("audit", "审核"),
    ("generating", "生成"),
    ("delivery", "发送"),
)

# Observed ``generation_stage`` values mapped onto the five operator stages.
STAGE_GROUP: dict[str, str] = {
    "queue": "reference",
    "preflight": "reference",
    "reference": "reference",
    "reference_fetch": "reference",
    "preparing": "reference",
    "processing": "processing",
    "prompt_translation": "processing",
    "image_to_text": "processing",
    "select_model": "processing",
    "audit": "audit",
    "prompt_audit": "audit",
    "generating": "generating",
    "provider": "generating",
    "generate": "generating",
    "image_validation": "generating",
    "image_cache_write": "generating",
    "image_digest": "generating",
    "output_audit": "audit",
    "delivery": "delivery",
    "sending": "delivery",
    "delivery_receipt": "delivery",
    "complete": "complete",
    "succeeded": "complete",
    "partial_success": "complete",
    "failed": "failed",
    "cancelled": "cancelled",
    "expired": "expired",
}

STAGE_GROUP_LABELS: dict[str, str] = {key: label for key, label in STAGE_FLOW}

# ``stage_timings`` keys that belong to each of the five operator stages.
TIMING_GROUP_KEYS: dict[str, tuple[str, ...]] = {
    "reference": ("reference_fetch",),
    "processing": ("image_to_text",),
    "audit": ("prompt_audit", "output_audit"),
    "generating": (
        "provider_attempts",
        "provider_response_parse",
        "image_response_extract",
        "image_base64_decode",
        "result_url_download",
        "gif_composition",
        "image_validation",
        "image_cache_write",
        "image_digest",
    ),
    "delivery": ("delivery_receipt",),
}

TIMING_LABELS: dict[str, str] = {
    "reference_fetch": "参考图读取",
    "image_to_text": "参考图反推/图转文",
    "prompt_audit": "提示词审核",
    "output_audit": "图片审核",
    "provider_attempts": "渠道请求与回退",
    "provider_response_parse": "响应解析",
    "image_response_extract": "图片提取",
    "image_base64_decode": "Base64 解码",
    "result_url_download": "结果图下载",
    "gif_composition": "GIF 合成",
    "image_validation": "图片校验",
    "image_cache_write": "图片缓存写入",
    "image_digest": "图片摘要",
    "delivery_receipt": "发送回执",
}

TERMINAL_STATUSES = frozenset({
    "succeeded", "partial_success", "failed", "delivery_failed", "cancelled", "expired",
})

MODEL_MATCH_LABELS: dict[str, str] = {
    "default": "默认路由（未指定模型）",
    "channel_exact": "渠道/模型精确匹配",
    "exact": "模型名精确匹配",
    "model_substring": "模型名子串匹配",
    "channel_substring": "渠道名子串匹配",
    "ambiguous": "名称歧义匹配",
    "unmatched": "未匹配到模型",
    "nai4_alias": "NAI4 别名匹配",
    "nai5_alias": "NAI5 别名匹配",
}

PROMPT_SOURCE_LABELS: dict[str, str] = {
    "inline": "本轮输入正文",
    "inline_controls": "仅参数（正文来自预设/空）",
    "quote": "引用消息正文",
    "forward": "合并转发正文",
    "metadata_text": "原图元数据提示词",
    "metadata": "图片元数据",
    "empty": "空正文",
    "preset": "提示词预设",
    "user_prompt": "用户提示词",
    "command": "命令提示词",
    "llm": "LLM 生成提示词",
    "random_nai": "NAI 提示词池",
}

COUNT_SOURCE_LABELS: dict[str, str] = {
    "default": "默认值（1 张）",
    "explicit_option": "显式 -c 参数",
    "legacy_count": "正文数量词",
    "legacy_attached": "正文连写数量",
}

ERROR_CATEGORY_LABELS: dict[str, str] = {
    "auth": "鉴权失败",
    "not_found": "接口或模型不存在",
    "safety": "内容审核拦截",
    "quota": "额度不足",
    "param": "参数不兼容",
    "timeout": "请求超时",
    "network": "网络错误",
    "server": "上游服务错误",
    "rate_limit": "请求限流",
    "cooldown": "渠道冷却中",
    "model_concurrency": "模型并发已满",
    "fatal": "不可重试错误",
    "unknown": "未知错误",
}


def safe_duration(value: Any) -> Optional[float]:
    """Return a bounded non-negative float duration, or None when invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        duration = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(duration) or duration < 0:
        return None
    return round(min(86400.0, duration), 3)


def stage_group_for(stage: Any) -> str:
    text = str(stage or "").strip().lower()
    if not text:
        return ""
    if text in STAGE_GROUP:
        return STAGE_GROUP[text]
    for prefix in ("reference", "audit", "deliver", "generat", "queue"):
        if text.startswith(prefix):
            if prefix == "deliver":
                return "delivery"
            if prefix == "generat":
                return "generating"
            return "reference" if prefix == "queue" else prefix
    return "processing"


def stage_group_label(group: str) -> str:
    return STAGE_GROUP_LABELS.get(group, "")


def _model_match_label(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return MODEL_MATCH_LABELS.get(text, text)


def _source_label(kind: str, value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    table = PROMPT_SOURCE_LABELS if kind == "prompt" else COUNT_SOURCE_LABELS
    return table.get(text, text)


def summarize_task_progress(task: Mapping[str, Any], *, now: Optional[float] = None) -> Dict[str, Any]:
    """Compute live operator-stage progress, timings and timeout budget.

    All elapsed values are derived from real timestamps or persisted
    ``stage_timings``. Stages that have not started never get a duration.
    """
    now = time.time() if now is None else float(now)
    status = str(task.get("status") or "").strip().lower()
    stage = str(task.get("generation_stage") or "").strip()
    label = str(task.get("generation_stage_label") or "").strip()
    group = stage_group_for(stage)
    terminal = status in TERMINAL_STATUSES
    request = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
    result = task.get("result") if isinstance(task.get("result"), Mapping) else {}
    raw_timings = task.get("stage_timings")
    if not isinstance(raw_timings, Mapping):
        raw_timings = result.get("stage_timings") if isinstance(result.get("stage_timings"), Mapping) else {}

    timings: Dict[str, float] = {}
    if isinstance(raw_timings, Mapping):
        for key, value in raw_timings.items():
            duration = safe_duration(value)
            if duration is not None and str(key).strip():
                timings[str(key)] = duration

    started_ts = _as_ts(task.get("started_ts")) or _as_ts(task.get("created_ts"))
    finished_ts = _as_ts(task.get("finished_ts"))
    current_started_ts = _as_ts(task.get("stage_started_ts"))
    stage_timings = task.get("stage_timings") if isinstance(task.get("stage_timings"), Mapping) else {}

    # Group completed durations from task-level observed group timings first
    # (recorded on real stage transitions), falling back to fine-grained
    # ``stage_timings`` keys when present. Never invent missing stage values.
    raw_group_timings = task.get("stage_group_timings") if isinstance(task.get("stage_group_timings"), Mapping) else {}
    group_durations: Dict[str, float] = {}
    for group_key in ("reference", "processing", "audit", "generating", "delivery"):
        direct = safe_duration(raw_group_timings.get(group_key))
        if direct is None:
            direct = safe_duration(stage_timings.get(group_key)) if isinstance(stage_timings, Mapping) else None
        if direct is not None:
            group_durations[group_key] = direct
            continue
        values = [timings[key] for key in TIMING_GROUP_KEYS[group_key] if key in timings]
        if values:
            group_durations[group_key] = round(sum(values), 3)

    current_elapsed: Optional[float] = None
    remaining_timeout: Optional[float] = None
    timeout_seconds: Optional[float] = None
    config_timeout = _config_timeout(task)

    if not terminal and status in {"queued", "running"}:
        anchor = current_started_ts or started_ts
        if anchor and anchor > 0:
            current_elapsed = round(max(0.0, now - anchor), 1)
        # Remaining global timeout budget (from task start, matching the
        # scheduler's global timeout window).
        total_budget = config_timeout
        task_timeout = safe_duration(task.get("timeout_seconds"))
        if task_timeout and task_timeout > 0:
            total_budget = task_timeout
        if total_budget is not None and started_ts:
            remaining_timeout = round(max(0.0, total_budget - (now - started_ts)), 1)
        stage_timeout = safe_duration(task.get("stage_timeout_seconds"))
        stage_remaining = None
        if stage_timeout and current_started_ts:
            stage_remaining = round(max(0.0, stage_timeout - (now - current_started_ts)), 1)
    elif terminal:
        if current_started_ts and finished_ts and finished_ts >= current_started_ts:
            group_durations.setdefault(group, round(finished_ts - current_started_ts, 3))
        stage_remaining = None
    else:
        stage_remaining = None

    # Current stage's observed duration from task-level fine-grained timings
    # when the stage is still active and current_elapsed was unavailable.
    steps: List[Dict[str, Any]] = []
    active_rank = -1
    if terminal:
        active_rank = 4 if group in {"complete", "delivery"} else -1
    else:
        order = ["reference", "processing", "audit", "generating", "delivery"]
        # Audit appears both before generation (prompt audit) and after
        # generation (output audit); label by actual stage when inside audit.
        if group in order:
            active_rank = order.index(group)
        elif group == "failed":
            active_rank = 3 if "generating" in group_durations else 1

    failed_group = ""
    if status in {"failed", "delivery_failed"} or stage in {"failed", "output_audit"} and task.get("success") is False:
        if status == "delivery_failed" or (group == "delivery"):
            failed_group = "delivery"
        elif group in {"reference", "processing", "audit", "generating"}:
            failed_group = group
        else:
            failed_group = "generating"

    order = [key for key, _ in STAGE_FLOW]
    for idx, (key, name) in enumerate(STAGE_FLOW):
        duration = group_durations.get(key)
        step_status = "todo"
        if key == failed_group:
            step_status = "failed"
        elif not terminal and group == "audit":
            # Prompt audit is before generation; output_audit happens after
            # provider generation. Keep the single audit step current in both.
            step_status = "current"
        elif key == group and not terminal and group in order:
            step_status = "current"
        elif duration is not None and (terminal or key != group):
            step_status = "done"
        elif key in order and group in order and idx < order.index(group):
            # Reached a later operator stage: earlier stages were traversed
            # even when they produced no fine-grained timing sample (e.g. audit
            # disabled). No duration is reported for those stages.
            step_status = "done"
        elif terminal and status in {"succeeded", "partial_success"}:
            step_status = "done"
        elif terminal and status == "delivery_failed":
            step_status = "failed" if key == "delivery" else "done"
        if terminal and status in {"cancelled", "expired"}:
            if key == group or (group == "failed" and key == "generating"):
                step_status = "failed"
            elif group == "" and key == "reference":
                step_status = "failed"
        steps.append({
            "key": key,
            "label": name,
            "status": step_status,
            "elapsed_seconds": duration,
        })

    queue_wait = safe_duration(task.get("queue_wait_seconds"))
    queue_reason = str(task.get("queue_reason") or "").strip()
    if not queue_reason:
        if stage == "queue":
            queue_reason = label or "等待并发槽位"
        elif task.get("queue_waiting"):
            queue_reason = "等待任务并发槽位"

    position = _as_int(task.get("queue_position"))
    return {
        "stage_group": group,
        "stage_group_label": (stage_group_label(group) if group in dict(STAGE_FLOW) else label) or "未知",
        "queue_reason": redact_sensitive_text(queue_reason)[:200] if queue_reason else "",
        "queue_position": position,
        "queue_wait_seconds": queue_wait,
        "current_stage_elapsed_seconds": current_elapsed,
        "stage_timeout_seconds": safe_duration(task.get("stage_timeout_seconds")),
        "stage_remaining_timeout_seconds": stage_remaining,
        "timeout_seconds": config_timeout,
        "remaining_timeout_seconds": remaining_timeout,
        "stages": steps,
    }


def _config_timeout(task: Mapping[str, Any]) -> Optional[float]:
    for value in (
        task.get("timeout_seconds"),
        task.get("global_timeout_seconds"),
    ):
        dur = safe_duration(value)
        if dur is not None and dur > 0:
            return dur
    return None


def _as_ts(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = int(value)
    except (TypeError, ValueError):
        return None
    return result if result >= 0 else None


def task_diagnostics_payload(plugin: Any, task: Mapping[str, Any]) -> Dict[str, Any]:
    """Build the extra fields exposed to task list/detail API consumers."""
    timeout_seconds = safe_duration(getattr(getattr(plugin, "config", None), "image_global_timeout", None))
    enriched = dict(task)
    if timeout_seconds is not None:
        enriched["global_timeout_seconds"] = timeout_seconds

    request = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
    result = task.get("result") if isinstance(task.get("result"), Mapping) else {}
    result_request = result.get("request_data") if isinstance(result.get("request_data"), Mapping) else {}

    linked_ids = task.get("record_ids") if isinstance(task.get("record_ids"), list) else result.get("record_ids") if isinstance(result.get("record_ids"), list) else []
    first_record: Optional[Mapping[str, Any]] = None
    for rid in linked_ids[:4]:
        rec = _lookup_linked_record(plugin, str(rid or ""))
        if rec is not None:
            first_record = rec
            break
    rec_req = first_record.get("request_data") if first_record is not None and isinstance(first_record.get("request_data"), Mapping) else {}

    def pick(*keys: str) -> Any:
        for container in (task, result, request, result_request, first_record or {}, rec_req):
            for key in keys:
                value = container.get(key)
                if value not in (None, "", [], {}):
                    return value
        return None

    enriched["record_ids"] = list(linked_ids)[:200] if isinstance(linked_ids, list) else []
    if first_record is not None:
        merged_timings = dict(first_record.get("stage_timings") or {}) if isinstance(first_record.get("stage_timings"), Mapping) else {}
        if isinstance(enriched.get("stage_timings"), Mapping):
            merged_timings.update(enriched["stage_timings"])
        if merged_timings:
            enriched["stage_timings"] = merged_timings
        merged_groups = dict(first_record.get("stage_group_timings") or {}) if isinstance(first_record.get("stage_group_timings"), Mapping) else {}
        if isinstance(enriched.get("stage_group_timings"), Mapping):
            for gk, gv in enriched["stage_group_timings"].items():
                gd = safe_duration(gv)
                if gd is not None:
                    merged_groups[str(gk)] = gd
        if merged_groups:
            enriched["stage_group_timings"] = merged_groups
    for key in ("requested_model", "resolved_model", "model_match_mode", "count_source", "prompt_source", "nai_prompt_pool", "nai_prompt_id", "nai_prompt_version"):
        if enriched.get(key) in (None, "") and pick(key) not in (None, ""):
            enriched[key] = pick(key)

    summary = summarize_task_progress(enriched)
    requested_model = str(pick("requested_model") or "").strip()
    resolved_model = str(pick("resolved_model") or "").strip()
    used_model = str(task.get("used_model") or result.get("used_model") or (first_record or {}).get("used_model") or "").strip()
    match_mode = str(pick("model_match_mode") or "").strip()
    mode_key = str(pick("generation_mode") or "").strip().lower()
    record_refs = first_record.get("reference_images") if first_record is not None else None
    ref_count = record_refs if record_refs is not None else pick("reference_images", "reference_image_count", "raw_reference_image_count", "deduplicated_reference_image_count_total")
    try:
        ref_count_int = max(0, int(ref_count)) if ref_count is not None and not isinstance(ref_count, bool) else None
    except (TypeError, ValueError):
        ref_count_int = None
    if not mode_key and ref_count_int is not None:
        mode_key = "img2img" if ref_count_int > 0 else "text2img"
    source = str(task.get("source") or request.get("source") or "")
    if not mode_key and source in {"command-raw-text-to-image"}:
        mode_key = "text2img"
    elif not mode_key and source in {"command-raw-image-to-image"}:
        mode_key = "img2img"

    requested_count = task.get("requested_count") or request.get("requested_count") or request.get("count")
    count_source = str(pick("count_source") or "").strip()
    prompt_source = str(pick("prompt_source") or "").strip()
    pool = str(pick("nai_prompt_pool") or "").strip()
    prompt_id = pick("nai_prompt_id", "random_nai_prompt_id")
    prompt_version = pick("nai_prompt_version")

    timings = enriched.get("stage_timings") if isinstance(enriched.get("stage_timings"), Mapping) else result.get("stage_timings")
    clean_timings: Dict[str, float] = {}
    if isinstance(timings, Mapping):
        for key, value in timings.items():
            duration = safe_duration(value)
            if duration is not None:
                clean_timings[str(key)] = duration

    extra_attempts = first_record.get("attempts") if first_record is not None else None
    fallback_items = task_fallback_attempts(plugin, task, extra_attempts=extra_attempts)
    return {
        **summary,
        "timeout_seconds": timeout_seconds,
        "stage_timings": clean_timings,
        "requested_model": redact_sensitive_text(requested_model)[:180] if requested_model else "",
        "resolved_model": redact_sensitive_text(resolved_model)[:180] if resolved_model else "",
        "used_model": redact_sensitive_text(used_model)[:180] if used_model else "",
        "model_match_mode": redact_sensitive_text(match_mode)[:64] if match_mode else "",
        "model_match_label": _model_match_label(match_mode) or "未知",
        "generation_mode": mode_key,
        "generation_mode_label": "图生图" if mode_key == "img2img" else "文生图" if mode_key == "text2img" else "未知",
        "reference_image_count": ref_count_int,
        "requested_count": (max(1, int(requested_count)) if str(requested_count or "").isdigit() else None),
        "count_source": redact_sensitive_text(count_source)[:64] if count_source else "",
        "count_source_label": _source_label("count", count_source) or "未知",
        "prompt_source": redact_sensitive_text(prompt_source)[:64] if prompt_source else "",
        "prompt_source_label": _source_label("prompt", prompt_source) or "未知",
        "nai_prompt_pool": redact_sensitive_text(pool)[:40] if pool else "",
        "nai_prompt_id": str(prompt_id or "")[:120] if prompt_id not in (None, "") else "",
        "nai_prompt_version": str(prompt_version)[:60] if prompt_version not in (None, "") else "",
        "fallback_attempts": fallback_items,
        "fallback_summary": format_fallback_summary(fallback_items),
        "attempted_channels_summary": format_attempted_channels(task, fallback_items),
    }


def task_fallback_attempts(plugin: Any, task: Mapping[str, Any], *, extra_attempts: Any = None) -> List[Dict[str, Any]]:
    """Collect channel attempts from linked records or the task result."""
    result = task.get("result") if isinstance(task.get("result"), Mapping) else {}
    raw = result.get("attempts") or extra_attempts or (task.get("attempts") if isinstance(task.get("attempts"), list) else [])
    attempts: List[Mapping[str, Any]] = [item for item in raw if isinstance(item, Mapping)] if isinstance(raw, list) else []
    if not attempts:
        task_id = str(task.get("task_id") or "").strip()
        records = getattr(plugin, "_records", None)
        if task_id and isinstance(records, list):
            lock = getattr(plugin, "_records_lock", None)
            try:
                if lock is not None:
                    with lock:
                        candidates = list(records)
                else:
                    candidates = list(records)
            except Exception:
                candidates = []
            for record in candidates:
                if not isinstance(record, Mapping) or str(record.get("task_id") or "").strip() != task_id:
                    continue
                rows = record.get("attempts") or (record.get("response_data") or {}).get("attempts") or []
                if isinstance(rows, list) and rows:
                    attempts = [item for item in rows if isinstance(item, Mapping)]
                    break
    return normalize_fallback_attempts(attempts)


def normalize_fallback_attempts(attempts: Any) -> List[Dict[str, Any]]:
    """Normalize raw provider attempt rows for panel display."""
    rows: List[Dict[str, Any]] = []
    if not isinstance(attempts, list):
        return rows
    for index, item in enumerate(attempts[:40], 1):
        if not isinstance(item, Mapping):
            continue
        label = redact_sensitive_text(str(item.get("label") or item.get("model") or item.get("channel") or "")).strip()[:160]
        channel = redact_sensitive_text(str(item.get("channel") or "")).strip()[:120]
        success = item.get("success") if isinstance(item.get("success"), bool) else None
        reason = redact_sensitive_text(str(item.get("error_user_message") or item.get("error") or "")).strip()[:240]
        category = str(item.get("error_category") or "").strip().lower()[:40]
        retry_action = str(item.get("retry_action") or "").strip()[:32]
        elapsed = safe_duration(item.get("elapsed_seconds"))
        rows.append({
            "attempt": _as_int(item.get("attempt")) or index,
            "label": label or channel or f"尝试 {index}",
            "channel": channel,
            "success": success,
            "reason": reason or (ERROR_CATEGORY_LABELS.get(category, category) if not success and category else ""),
            "error_category": category,
            "retry_action": retry_action,
            "elapsed_seconds": elapsed,
        })
    return rows


def format_fallback_summary(rows: List[Mapping[str, Any]]) -> str:
    """Summarize channels tried and the reason for each fallback."""
    if not rows:
        return ""
    failed = [row for row in rows if row.get("success") is False]
    if len(rows) == 1 and not failed:
        return f"{rows[0].get('label')} 一次成功"
    parts = []
    for row in rows[:8]:
        label = str(row.get("label") or "未知渠道")
        if row.get("success") is True:
            parts.append(f"{label}（成功）")
        else:
            reason = str(row.get("reason") or "失败")[:80]
            parts.append(f"{label}（{reason}）")
    more = f" 等 {len(rows)} 次" if len(rows) > 8 else ""
    return (" → ".join(parts) + more)[:600]


def format_attempted_channels(task: Mapping[str, Any], fallback_rows: List[Mapping[str, Any]]) -> str:
    labels = list(dict.fromkeys(str(row.get("channel") or row.get("label") or "").strip() for row in fallback_rows))
    labels = [label for label in labels if label]
    if labels:
        return "、".join(labels[:8])[:300]
    request = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
    result = task.get("result") if isinstance(task.get("result"), Mapping) else {}
    single = str(result.get("used_model") or task.get("used_model") or request.get("channel") or "").strip()
    return redact_sensitive_text(single)[:300]


def record_diagnostics_fields(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Extra display-ready diagnostics for record detail (never invents history)."""
    request = record.get("request_data") if isinstance(record.get("request_data"), Mapping) else {}
    response = record.get("response_data") if isinstance(record.get("response_data"), Mapping) else {}

    def pick(*keys: str) -> Any:
        for container in (record, request):
            for key in keys:
                value = container.get(key)
                if value not in (None, "", [], {}):
                    return value
        return None

    ref_count = pick("reference_images", "reference_image_count", "raw_reference_image_count", "deduplicated_reference_image_count_total")
    try:
        ref_count_int = max(0, int(ref_count)) if ref_count is not None and not isinstance(ref_count, bool) else None
    except (TypeError, ValueError):
        ref_count_int = None
    mode = str(record.get("generation_mode") or "").strip().lower()
    source = str(record.get("source") or request.get("source") or "")
    if not mode and ref_count_int is not None:
        mode = "img2img" if ref_count_int > 0 else "text2img"
    if not mode and source == "command-raw-text-to-image":
        mode = "text2img"
    elif not mode and source == "command-raw-image-to-image":
        mode = "img2img"

    match_mode = str(pick("model_match_mode") or "").strip()
    count_source = str(pick("count_source") or "").strip()
    prompt_source = str(pick("prompt_source") or "").strip()
    timings_raw = record.get("stage_timings") if isinstance(record.get("stage_timings"), Mapping) else {}
    stage_timings = {}
    for key, value in timings_raw.items():
        duration = safe_duration(value)
        if duration is not None:
            stage_timings[str(key)] = duration

    # Group timings for the five-stage bar: only stages with observed samples.
    # Audit is a single stage in the operator pipeline: prefer prompt_audit
    # before generation and show the combined audit total separately.
    group_timings: Dict[str, float] = {}
    for group_key, keys in TIMING_GROUP_KEYS.items():
        values = [stage_timings[key] for key in keys if key in stage_timings]
        if values:
            group_timings[group_key] = round(sum(values), 3)

    attempts_raw = record.get("attempts") or response.get("attempts") or []
    fallback_rows = normalize_fallback_attempts(attempts_raw)
    # Prompt/audit rejections have no provider attempts; surface stage + error.
    stage_failure = ""
    err_stage = str(response.get("stage") or "").strip()
    if not fallback_rows and not record.get("success") and record.get("error"):
        err_reason = redact_sensitive_text(str(record.get("error"))).strip()[:200]
        stage_failure = f"{TIMING_LABELS.get(err_stage, err_stage) or '生成前处理'}：{err_reason}" if err_stage or err_reason else ""

    return {
        "generation_mode": mode,
        "generation_mode_label": "图生图" if mode == "img2img" else "文生图" if mode == "text2img" else "未知",
        "reference_image_count": ref_count_int,
        "requested_model_label": str(pick("requested_model") or "") or "",
        "resolved_model_label": str(pick("resolved_model") or "") or "",
        "model_match_label": _model_match_label(match_mode) or "未知",
        "prompt_source_label": _source_label("prompt", prompt_source) or "未知",
        "count_source_label": _source_label("count", count_source) or "未知",
        "stage_timings_clean": stage_timings,
        "stage_group_timings": group_timings,
        "timing_labels": TIMING_LABELS,
        "model_match_labels": MODEL_MATCH_LABELS,
        "fallback_attempts": fallback_rows,
        "fallback_summary": format_fallback_summary(fallback_rows) or stage_failure,
    }


def build_record_context_seed(task: Mapping[str, Any]) -> Dict[str, Any]:
    """Extract diagnostics fields from a task's request_data for record_context.

    Used by ``GenerationRuntimeService.run_image_generation`` so all workflow
    records inherit prompt_source/count_source/nai pool provenance even when
    ``_model_request_record_context`` did not populate them.
    """
    request = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
    seed: Dict[str, Any] = {}
    for key in (
        "count_source", "prompt_source", "nai_prompt_pool", "nai_prompt_id",
        "nai_prompt_version", "requested_model", "resolved_model", "model_match_mode",
    ):
        value = request.get(key) if request.get(key) not in (None, "") else task.get(key)
        if isinstance(value, (str, int, float, bool)) and value != "":
            seed[key] = value
    return seed


def enrich_task_row(plugin: Any, task: Mapping[str, Any]) -> Dict[str, Any]:
    row = dict(task)
    payload = task_diagnostics_payload(plugin, row)
    # Keep the row's existing used_model (task_list_row already resolves a
    # sensible label) unless the task truly had none.
    payload.pop("used_model", None)
    if not row.get("used_model"):
        used = str((task.get("result") or {}).get("used_model") or "") if isinstance(task.get("result"), Mapping) else ""
        if used:
            payload["used_model"] = used
    row.update(payload)
    return row


def _lookup_linked_record(plugin: Any, record_id: str) -> Optional[Mapping[str, Any]]:
    getter = getattr(plugin, "_generation_record", None)
    if callable(getter):
        try:
            found = getter(record_id)
            if isinstance(found, Mapping):
                return found
        except Exception:
            pass
    records = getattr(plugin, "_records", None)
    if isinstance(records, list):
        for item in records:
            if isinstance(item, Mapping) and str(item.get("id") or "") == str(record_id):
                return item
    return None


def enrich_task_detail(plugin: Any, detail: Mapping[str, Any]) -> Dict[str, Any]:
    row = dict(detail)
    linked_ids = row.get("record_ids") if isinstance(row.get("record_ids"), list) else []
    first_record: Optional[Mapping[str, Any]] = None
    for rid in linked_ids[:4]:
        found = _lookup_linked_record(plugin, str(rid or ""))
        if found is not None:
            first_record = found
            break
    if first_record is not None:
        merged = dict(row)
        req = dict(merged.get("request_data") or {}) if isinstance(merged.get("request_data"), Mapping) else {}
        rec_req = first_record.get("request_data") if isinstance(first_record.get("request_data"), Mapping) else {}
        for key in (
            "requested_model", "resolved_model", "model_match_mode",
            "count_source", "prompt_source", "nai_prompt_pool",
            "nai_prompt_id", "nai_prompt_version",
        ):
            if merged.get(key) in (None, ""):
                val = first_record.get(key) if first_record.get(key) not in (None, "") else rec_req.get(key)
                if val not in (None, ""):
                    merged[key] = val
                    req[key] = val
        if merged.get("stage_timings") in (None, {}) and isinstance(first_record.get("stage_timings"), Mapping):
            merged["stage_timings"] = first_record.get("stage_timings")
        if first_record.get("reference_images") is not None and merged.get("reference_images") is None:
            merged["reference_images"] = first_record.get("reference_images")
        merged["request_data"] = req
        row = enrich_task_row(plugin, merged)
        if row.get("fallback_attempts") == [] and isinstance(first_record.get("attempts"), list):
            rows = normalize_fallback_attempts(first_record.get("attempts"))
            row["fallback_attempts"] = rows
            row["fallback_summary"] = format_fallback_summary(rows)
            row["attempted_channels_summary"] = format_attempted_channels(merged, rows)
    else:
        row = enrich_task_row(plugin, row)
    # Fallback chain from task-level attempt summaries when result lacked raw attempts.
    if not row.get("fallback_attempts") and isinstance(detail.get("attempts"), list):
        converted = []
        for idx, item in enumerate(detail["attempts"][:40], 1):
            if not isinstance(item, Mapping):
                continue
            converted.append({
                "attempt": item.get("attempt") or idx,
                "label": str(item.get("model") or item.get("channel") or f"尝试{idx}"),
                "channel": str(item.get("channel") or ""),
                "success": item.get("success"),
                "reason": str(item.get("error") or "")[:240],
                "error_category": str(item.get("error_category") or ""),
                "retry_action": "",
                "elapsed_seconds": safe_duration(item.get("elapsed_seconds")),
            })
        row["fallback_attempts"] = converted
        row["fallback_summary"] = format_fallback_summary(converted)
    return row


def enrich_task_list_response(plugin: Any, data: Mapping[str, Any]) -> Dict[str, Any]:
    out = dict(data)
    tasks = out.get("tasks")
    if isinstance(tasks, list):
        out["tasks"] = [enrich_task_row(plugin, item) if isinstance(item, Mapping) else item for item in tasks]
    return out


def attach_record_diagnostics(
    record: Dict[str, Any],
    *,
    task: Optional[Mapping[str, Any]] = None,
    stage_timings: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Attach observed stage group timings and provenance onto a record.

    Safe to call from ``image_workflow.record_task`` (main agent hook). Only
    observed durations are written; absent stages stay absent.
    """
    if not isinstance(record, dict):
        return record
    raw_timings = record.get("stage_timings")
    if isinstance(stage_timings, Mapping):
        raw_timings = {**(dict(raw_timings) if isinstance(raw_timings, Mapping) else {}), **dict(stage_timings)}
        record["stage_timings"] = dict(raw_timings)
    group_timings: Dict[str, float] = {}
    if task is not None and isinstance(task.get("stage_group_timings"), Mapping):
        for key, value in task["stage_group_timings"].items():
            dur = safe_duration(value)
            if dur is not None and key in dict(STAGE_FLOW):
                group_timings[str(key)] = dur
    for key, value in summarize_stage_groups_from_timings(raw_timings).items():
        group_timings.setdefault(key, value)
    if group_timings:
        record["stage_group_timings"] = group_timings
    request = record.get("request_data") if isinstance(record.get("request_data"), dict) else {}
    if task is not None:
        task_req = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
        for key in (
            "count_source", "prompt_source", "nai_prompt_pool",
            "nai_prompt_id", "nai_prompt_version",
        ):
            value = request.get(key)
            if value in (None, ""):
                value = task_req.get(key)
            if value in (None, ""):
                value = task.get(key)
            if value not in (None, ""):
                request[key] = value
                if key in {"nai_prompt_pool", "nai_prompt_id", "nai_prompt_version"}:
                    record.setdefault(key, value)
    record["request_data"] = request
    return record


def summarize_stage_groups_from_timings(raw_timings: Any) -> Dict[str, float]:
    timings: Dict[str, float] = {}
    if isinstance(raw_timings, Mapping):
        for key, value in raw_timings.items():
            dur = safe_duration(value)
            if dur is not None:
                timings[str(key)] = dur
    result: Dict[str, float] = {}
    for group_key, keys in TIMING_GROUP_KEYS.items():
        values = [timings[key] for key in keys if key in timings]
        if values:
            result[group_key] = round(sum(values), 3)
    return result


def sync_completed_task_record_diagnostics(plugin: Any, task_id: str) -> int:
    """Backfill stage_group_timings and provenance onto a finished task's records."""
    getter = getattr(plugin, "get_web_image_task", None)
    tasks = getattr(plugin, "_web_tasks", None)
    lock = getattr(plugin, "_web_task_lock", None)
    task: Optional[Mapping[str, Any]] = None
    try:
        if lock is not None and isinstance(tasks, dict):
            with lock:
                task = dict(tasks.get(task_id) or {})
    except Exception:
        task = None
    if not task and callable(getter):
        try:
            fetched = getter(task_id)
            task = dict(fetched) if isinstance(fetched, Mapping) else None
        except Exception:
            task = None
    if not isinstance(task, Mapping) or not task:
        return 0
    record_ids = task.get("record_ids") if isinstance(task.get("record_ids"), list) else []
    result = task.get("result") if isinstance(task.get("result"), Mapping) else {}
    if not record_ids and isinstance(result.get("record_ids"), list):
        record_ids = result["record_ids"]
    patcher = getattr(plugin, "_prompt_record_patch", None)
    if not callable(patcher):
        return 0
    updated = 0
    for record_id in record_ids[:200]:
        rid = str(record_id or "").strip()
        if not rid:
            continue
        existing = _lookup_linked_record(plugin, rid)
        if existing is None:
            continue
        patch: Dict[str, Any] = {}
        if isinstance(task.get("stage_group_timings"), Mapping) and task["stage_group_timings"]:
            merged = dict(existing.get("stage_group_timings") or {}) if isinstance(existing.get("stage_group_timings"), Mapping) else {}
            for key, value in task["stage_group_timings"].items():
                # Task-level "reference" group includes scheduler queue waiting;
                # never write that into record reference_fetch timing.
                if key == "reference":
                    continue
                dur = safe_duration(value)
                if dur is not None and key in dict(STAGE_FLOW) and key not in merged:
                    merged[str(key)] = dur
            for key, value in summarize_stage_groups_from_timings(existing.get("stage_timings")).items():
                merged.setdefault(key, value)
            if merged:
                patch["stage_group_timings"] = merged
        request = dict(existing.get("request_data") or {}) if isinstance(existing.get("request_data"), Mapping) else {}
        task_req = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
        changed_req = False
        for key in (
            "count_source", "prompt_source", "nai_prompt_pool",
            "nai_prompt_id", "nai_prompt_version",
        ):
            value = request.get(key)
            if value in (None, ""):
                value = task_req.get(key)
            if value in (None, ""):
                value = task.get(key)
            if value not in (None, "") and request.get(key) != value:
                request[key] = value
                changed_req = True
        if changed_req:
            patch["request_data"] = request
        if patch:
            try:
                patcher(rid, patch)
                updated += 1
            except Exception:
                continue
    return updated


def enrich_record_for_storage(plugin: Any, record: Dict[str, Any], stage_timings: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """One-line hook for image_workflow.record_task: attach task timings/provenance."""
    if not isinstance(record, dict):
        return record
    task_id = str(record.get("task_id") or (record.get("request_data") or {}).get("task_id") or "") if isinstance(record.get("request_data"), Mapping) or not record.get("request_data") else ""
    task: Optional[Mapping[str, Any]] = None
    lock = getattr(plugin, "_web_task_lock", None)
    tasks = getattr(plugin, "_web_tasks", None)
    if task_id and lock is not None and isinstance(tasks, dict):
        try:
            with lock:
                found = tasks.get(task_id)
                task = dict(found) if isinstance(found, Mapping) else None
        except Exception:
            task = None
    return attach_record_diagnostics(record, task=task, stage_timings=stage_timings)
