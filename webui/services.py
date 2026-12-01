"""Shared business/query contracts for the standalone and Dashboard Web APIs.

The two HTTP adapters deliberately keep different authentication and response
wrappers.  Query normalization and record/task selection, however, must have
one implementation so the adapters cannot silently drift.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from functools import lru_cache
from io import BytesIO
from typing import Any, Optional

from ..generation.generation_records import build_record_scope_stats
from ..core.utils import redact_sensitive_data
from ..features.qq_markdown import connected_platforms

try:
    from PIL import Image, ImageOps
except Exception:  # pragma: no cover - Pillow is a plugin dependency
    Image = None  # type: ignore
    ImageOps = None  # type: ignore


class WebContractError(ValueError):
    """A user-facing validation error with the HTTP status the adapters use."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = int(status_code or 400)


def config_patch_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Accept flat and legacy wrapped config patches, not malformed wrappers."""
    candidate = payload.get("config") if "config" in payload else payload
    if not isinstance(candidate, dict):
        raise WebContractError("config 必须是 JSON 对象")
    return candidate


CATALOG_PAGE_SIZE = 30
MAX_CATALOG_PAGE_SIZE = 100
THUMBNAIL_MAX_DIMENSION = 480
THUMBNAIL_QUALITY = 78


@lru_cache(maxsize=128)
def _render_thumbnail_cached(
    path: str,
    mtime_ns: int,
    size: int,
    max_dimension: int,
    quality: int,
) -> bytes:
    """Render a small cacheable JPEG so galleries never pull full originals."""
    del mtime_ns, size
    if Image is None or ImageOps is None:
        raise RuntimeError("Pillow 未安装，无法生成图片缩略图")
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened)
        image.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        if image.mode in {"RGBA", "LA", "P"} or "transparency" in image.info:
            rgba = image.convert("RGBA")
            flattened = Image.new("RGB", rgba.size, "white")
            flattened.paste(rgba, mask=rgba.getchannel("A"))
            image = flattened
        else:
            image = image.convert("RGB")
        output = BytesIO()
        image.save(output, format="JPEG", quality=quality, optimize=True, progressive=True)
        return output.getvalue()


def render_image_thumbnail(path: str, *, max_dimension: int = THUMBNAIL_MAX_DIMENSION) -> bytes:
    """Return a bounded JPEG thumbnail keyed by the source file metadata."""
    source = str(path or "").strip()
    if not source:
        raise ValueError("图片路径为空")
    stat = os.stat(source)
    return _render_thumbnail_cached(
        source,
        int(stat.st_mtime_ns),
        int(stat.st_size),
        max(64, min(int(max_dimension or THUMBNAIL_MAX_DIMENSION), 1024)),
        THUMBNAIL_QUALITY,
    )


def catalog_pagination_requested(params: Mapping[str, Any]) -> bool:
    return "limit" in params or "offset" in params


def paginate_catalog_rows(
    rows: Any,
    *,
    offset: int,
    limit: int,
    query: str = "",
    fields: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Filter and bound prompt/COS catalog payloads for web pickers."""
    source = rows if isinstance(rows, (list, tuple)) else []
    needle = str(query or "").strip().casefold()
    if needle:
        def matches(row: Any) -> bool:
            if not isinstance(row, Mapping):
                return needle in str(row).casefold()
            values = []
            for field in fields:
                value = row.get(field)
                if isinstance(value, (list, tuple, set)):
                    values.extend(str(item) for item in value)
                elif value is not None:
                    values.append(str(value))
            return needle in " ".join(values).casefold()

        source = [row for row in source if matches(row)]
    total = len(source)
    start = max(0, int(offset))
    size = max(1, int(limit))
    return {
        "items": list(source[start : start + size]),
        "total": total,
        "offset": start,
        "limit": size,
    }


def flatten_cos_pool_rows(pools: Any) -> list[dict[str, Any]]:
    data = pools if isinstance(pools, Mapping) else {}
    builtins = data.get("builtin") if isinstance(data.get("builtin"), list) else []
    custom = data.get("custom") if isinstance(data.get("custom"), list) else []
    rows: dict[str, dict[str, Any]] = {}
    for item in [*builtins, *custom]:
        if not isinstance(item, Mapping):
            continue
        row = dict(item)
        row_id = str(row.get("id") or "").strip()
        if not row_id or not row.get("prompt"):
            continue
        rows.setdefault(row_id, row)
    return sorted(
        rows.values(),
        key=lambda row: (
            not bool(row.get("favorite")),
            row.get("source") != "custom",
            str(row.get("title") or row.get("id") or "").casefold(),
        ),
    )


VALID_TASK_STATUSES = frozenset(
    {
        "queued",
        "running",
        "succeeded",
        "partial_success",
        "failed",
        "delivery_failed",
        "cancelled",
        "expired",
    }
)
VALID_SUCCESS_VALUES = frozenset(
    {
        "1",
        "0",
        "true",
        "false",
        "yes",
        "no",
        "ok",
        "success",
        "succeeded",
        "failed",
        "失败",
        "成功",
    }
)
_TRUE_VALUES = frozenset({"1", "true", "yes", "on", "是", "开启"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off", "否", "关闭"})


def query_value(params: Mapping[str, Any], name: str, default: str = "") -> str:
    value = params.get(name, default)
    return default if value is None else str(value)


def parse_query_bool(value: Any) -> Optional[bool]:
    lowered = str(value or "").strip().lower()
    if not lowered:
        return None
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    return None


def parse_bounded_int(
    params: Mapping[str, Any],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = query_value(params, name).strip()
    if not raw:
        return int(default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise WebContractError(f"{name} 必须是整数") from None
    if value < minimum:
        raise WebContractError(f"{name} 不能小于 {minimum}")
    if value > maximum:
        raise WebContractError(f"{name} 不能大于 {maximum}")
    return value


def parse_timestamp_query(
    params: Mapping[str, Any], name: str, *, end_of_day: bool = False
) -> Optional[float]:
    raw = query_value(params, name).strip()
    if not raw:
        return None
    try:
        if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
            parsed = datetime.strptime(raw, "%Y-%m-%d")
            if end_of_day:
                parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
            return time.mktime(parsed.timetuple()) + parsed.microsecond / 1_000_000
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return time.mktime(parsed.timetuple()) + parsed.microsecond / 1_000_000
        return parsed.astimezone(timezone.utc).timestamp()
    except (TypeError, ValueError):
        raise WebContractError(f"{name} 必须是 YYYY-MM-DD 或 ISO 时间") from None


def parse_task_query(params: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize the shared ``GET /api/tasks`` query contract."""
    media_type = query_value(params, "media_type").strip().lower()
    if media_type not in {"", "image"}:
        raise WebContractError("media_type 必须是 image")
    status_query = query_value(params, "status").strip().lower()
    if status_query:
        requested = {item.strip() for item in status_query.split(",") if item.strip()}
        if requested - VALID_TASK_STATUSES:
            raise WebContractError("status 包含不支持的任务状态")
    result: dict[str, Any] = {
        "include_finished": query_value(params, "include_finished").strip().lower()
        in _TRUE_VALUES,
        "limit": parse_bounded_int(params, "limit", 50, 1, 200),
        "offset": parse_bounded_int(params, "offset", 0, 0, 1_000_000),
        "media_type": media_type,
    }
    for key, value in (
        ("source", query_value(params, "source")),
        ("status", query_value(params, "status")),
        ("model", query_value(params, "model")),
        ("keyword", query_value(params, "q") or query_value(params, "keyword")),
    ):
        if value.strip():
            result[key] = value
    start_ts = parse_timestamp_query(params, "start_date")
    end_ts = parse_timestamp_query(params, "end_date", end_of_day=True)
    if start_ts is not None:
        result["start_ts"] = start_ts
    if end_ts is not None:
        result["end_ts"] = end_ts
    return result


def record_matches_query(
    record: Any,
    source: str,
    model: str,
    success: str,
    keyword: str,
    media_type: str = "",
) -> bool:
    if not isinstance(record, dict):
        return False
    if media_type and str(record.get("media_type") or "image").strip().lower() != media_type:
        return False
    if source:
        source_text = " ".join(
            str(record.get(key) or "") for key in ("source_label", "source", "group_id", "user_id")
        ).lower()
        if source not in source_text:
            return False
    if model and model not in str(record.get("used_model") or "").lower():
        return False
    if success:
        expected = success in {"1", "true", "yes", "ok", "success", "succeeded", "成功"}
        if bool(record.get("success")) is not expected:
            return False
    if keyword:
        text = " ".join(
            str(record.get(key) or "")
            for key in (
                "source",
                "source_label",
                "used_model",
                "error",
                "failure_reason",
                "original_prompt",
                "request_prompt",
                "image_code",
                "group_id",
                "user_id",
            )
        ).lower()
        if keyword not in text:
            return False
    return True


def filter_record_page(records: list[Any], params: Mapping[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Filter and paginate records using the contract shared by both APIs."""
    source = query_value(params, "source").strip().lower()
    model = query_value(params, "model").strip().lower()
    media_type = query_value(params, "media_type").strip().lower()
    if media_type not in {"", "image"}:
        raise WebContractError("media_type 必须是 image")
    success = query_value(params, "success").strip().lower()
    if success and success not in VALID_SUCCESS_VALUES:
        raise WebContractError("success 必须是 true 或 false")
    favorite = parse_query_bool(query_value(params, "favorite"))
    pinned = parse_query_bool(query_value(params, "pinned"))
    tag = query_value(params, "tag").strip().lower()
    keyword = (query_value(params, "q") or query_value(params, "keyword")).strip().lower()
    offset = parse_bounded_int(params, "offset", 0, 0, 10_000)
    default_limit = min(1_000, max(1, len(records)))
    limit = parse_bounded_int(params, "limit", default_limit, 1, 1_000)
    filtered = [
        record
        for record in records
        if record_matches_query(record, source, model, success, keyword, media_type)
        and (favorite is None or bool(record.get("favorite")) is favorite)
        and (pinned is None or bool(record.get("pinned")) is pinned)
        and (not tag or tag in {str(item).strip().lower() for item in (record.get("tags") or [])})
    ]
    page = filtered[offset : offset + limit]
    revisions = {
        str(row.get("id") or ""): hashlib.sha256(
            json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]
        for row in page
    }
    meta = {
        "total": len(records),
        "filtered": len(filtered),
        "offset": offset,
        "limit": limit,
        "scope_stats": build_record_scope_stats(filtered),
        "page_ids": [str(row.get("id") or "") for row in page],
        "record_revisions": revisions,
    }
    known_text = query_value(params, "known_records")
    if known_text:
        try:
            if len(known_text) > 100_000:
                raise ValueError("oversized record manifest")
            known = json.loads(known_text)
            if not isinstance(known, dict) or len(known) > 1000:
                raise ValueError("invalid record manifest")
        except (ValueError, TypeError) as exc:
            raise WebContractError("known_records 必须是记录版本对象") from exc
        page = [row for row in page if known.get(str(row.get("id") or "")) != revisions[str(row.get("id") or "")]]
        meta["incremental"] = True
    return page, meta


def normalize_task_ids(
    payload: Any,
    task_id_pattern: re.Pattern[str],
    *,
    max_length: int = 64,
    max_count: int = 200,
) -> tuple[Optional[list[str]], Optional[str]]:
    raw = (payload or {}).get("ids", (payload or {}).get("task_ids")) if isinstance(payload, dict) else None
    if not isinstance(raw, list):
        return None, "ids 必须是数组"
    ids = list(dict.fromkeys(str(item or "").strip() for item in raw if str(item or "").strip()))
    if not ids:
        return None, "至少选择一条任务"
    if len(ids) > max_count:
        return None, f"单次最多操作 {max_count} 条任务"
    if any(len(task_id) > max_length or not task_id_pattern.fullmatch(task_id) for task_id in ids):
        return None, "包含非法任务 ID"
    return ids, None


def validate_task_id(task_id: Any, task_id_pattern: re.Pattern[str], *, max_length: int = 64) -> str:
    value = str(task_id or "").strip()
    if len(value) > max_length or not task_id_pattern.fullmatch(value):
        raise WebContractError("非法任务 ID")
    return value


def task_status_payload(
    plugin: Any,
    task_id: Any,
    task_id_pattern: Optional[re.Pattern[str]] = None,
    *,
    max_length: int = 64,
) -> Any:
    """Validate, fetch, and redact one generation task for either Web adapter."""
    pattern = task_id_pattern or re.compile(r"^(?:web|web-studio|cmd)-\d{8,}-\d+$")
    validated = validate_task_id(task_id, pattern, max_length=max_length)
    return redact_sensitive_data(plugin.get_web_image_task(validated))


def gallery_pagination(limit: Any, offset: Any, *, default_limit: int = 24) -> tuple[int, int]:
    """Preserve the gallery endpoints' legacy lenient query handling."""
    try:
        parsed_limit = int(limit or default_limit)
    except (TypeError, ValueError):
        parsed_limit = default_limit
    try:
        parsed_offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        parsed_offset = 0
    return parsed_limit, parsed_offset


def build_health_payload(plugin: Any, page_status: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Build the non-transport health payload used by both API adapters."""
    # Health only reads existing samples. Manual cleanup obtains a fresh plan.
    get_cache_metrics = getattr(plugin, "get_cache_metrics", None)
    if callable(get_cache_metrics):
        try:
            cache_metrics = redact_sensitive_data(dict(get_cache_metrics() or {}))
        except Exception:
            cache_metrics = {"status": "error"}
    else:
        cache_metrics = {}
    cleanup_metrics = cache_metrics.get("cleanup")
    cache_scan = cleanup_metrics.get("last_scan") if isinstance(cleanup_metrics, Mapping) else None
    cache_preview: dict[str, Any] = {}
    cache_bytes = cache_count = None
    if isinstance(cache_scan, Mapping) and "total_bytes" in cache_scan and "total_count" in cache_scan:
        try:
            cache_bytes = max(0, int(cache_scan["total_bytes"]))
            cache_count = max(0, int(cache_scan["total_count"]))
            cache_preview = {
                key: cache_scan[key]
                for key in (
                    "scanned_at", "total_bytes", "total_count", "referenced_count",
                    "referenced_bytes", "protected_count", "protected_bytes", "orphan_count",
                    "orphan_bytes", "candidate_count", "candidate_bytes", "would_delete_count",
                    "would_delete_bytes",
                )
                if key in cache_scan
            }
        except (TypeError, ValueError, OverflowError):
            cache_bytes = cache_count = None
            cache_preview = {}
    get_health = getattr(plugin, "get_channel_health", None)
    get_task_snapshot_health = getattr(plugin, "get_task_snapshot_health", None)
    get_record_storage_health = getattr(plugin, "get_record_storage_health", None)
    get_record_commit_health = getattr(plugin, "get_record_commit_health", None)
    get_http_session_health = getattr(plugin, "get_http_session_health", None)
    get_startup_readiness = getattr(plugin, "get_startup_readiness", None)
    get_preflight = getattr(plugin, "get_config_preflight_for_web", None)
    if callable(get_preflight):
        try:
            config_preflight = get_preflight()
        except Exception:
            # Health must remain queryable even when a third-party plugin shim
            # exposes a faulty diagnostics hook.
            config_preflight = {
                "status": "error",
                "ok": False,
                "ready": False,
                "errors": [{"field": "config", "message": "配置预检异常，请查看启动日志"}],
            }
    else:
        config_preflight = {}
    if isinstance(config_preflight, Mapping):
        config_preflight = redact_sensitive_data(dict(config_preflight))
    if callable(get_task_snapshot_health):
        try:
            task_snapshot_health = redact_sensitive_data(dict(get_task_snapshot_health() or {}))
        except Exception:
            task_snapshot_health = {
                "status": "error",
                "last_failure_reason": "任务快照健康信息读取失败",
            }
    else:
        task_snapshot_health = {}
    if callable(get_record_storage_health):
        try:
            record_storage_health = redact_sensitive_data(dict(get_record_storage_health() or {}))
        except Exception:
            record_storage_health = {
                "status": "error",
                "read_only": True,
                "last_failure_reason": "记录数据库健康信息读取失败",
            }
    else:
        record_storage_health = {}
    if callable(get_record_commit_health):
        try:
            record_commit_health = redact_sensitive_data(dict(get_record_commit_health() or {}))
        except Exception:
            record_commit_health = {"status": "error", "last_failure_reason": "记录提交指标读取失败"}
    else:
        record_commit_health = {}
    if callable(get_http_session_health):
        try:
            http_session_health = redact_sensitive_data(dict(get_http_session_health() or {}))
        except Exception:
            http_session_health = {
                "status": "error",
                "last_failure_reason": "HTTP 会话池健康信息读取失败",
            }
    else:
        http_session_health = {}
    if callable(get_startup_readiness):
        try:
            startup_readiness = redact_sensitive_data(dict(get_startup_readiness() or {}))
        except Exception:
            startup_readiness = {
                "status": "error",
                "phase": "health",
                "error": "启动状态读取失败",
            }
    else:
        startup_readiness = {}
    overall_status = "ok"
    if isinstance(config_preflight, Mapping) and str(config_preflight.get("status") or "ok") != "ok":
        overall_status = "degraded"
    if task_snapshot_health.get("over_budget") or task_snapshot_health.get("status") == "error":
        overall_status = "degraded"
    if record_storage_health.get("status") == "error" or record_storage_health.get("read_only"):
        overall_status = "degraded"
    if record_commit_health.get("status") == "error":
        overall_status = "degraded"
    if http_session_health.get("status") == "error":
        overall_status = "degraded"
    if startup_readiness.get("status") == "error":
        overall_status = "degraded"
    elif startup_readiness.get("status") not in {"", "ready", None}:
        # Keep the health endpoint responsive and make in-progress storage
        # loading visible without presenting it as a provider failure.
        overall_status = "starting"
    cache_limit_count = int(getattr(plugin.config, "image_cache_limit_count", 1000) or 1000)
    record_keep_limit = int(getattr(plugin.config, "image_record_keep_limit", 1000) or 1000)
    cache_limit_warning = ""
    if cache_limit_count < record_keep_limit:
        cache_limit_warning = (
            f"图片缓存上限（{cache_limit_count} 张）小于记录保留量（{record_keep_limit} 条），"
            "旧记录的图片会陆续显示为已清理；建议把缓存上限调到不小于记录保留量。"
        )
    return {
        "status": overall_status,
        "platforms": connected_platforms(plugin),
        "config_path": getattr(plugin, "config_path", ""),
        "records_path": getattr(plugin, "records_path", ""),
        "records_db_path": getattr(plugin, "records_db_path", ""),
        "media_sources_dir": getattr(plugin, "media_sources_dir", ""),
        "cache_dir": getattr(plugin, "generated_dir", ""),
        "cache_size_mb": round(float(cache_bytes) / 1024 / 1024, 2) if cache_bytes is not None else None,
        "cache_file_count": cache_count,
        "cache_limit_mb": getattr(plugin.config, "image_cache_limit_mb", 2048),
        "cache_limit_count": cache_limit_count,
        "record_keep_limit": record_keep_limit,
        "cache_limit_warning": cache_limit_warning,
        "channel_health": get_health() if callable(get_health) else {},
        "task_snapshot_health": task_snapshot_health,
        "record_storage_health": record_storage_health,
        "record_commit_health": record_commit_health,
        "http_session_health": http_session_health,
        "startup": startup_readiness,
        "config_preflight": config_preflight,
        "cache_cleanup_preview": cache_preview,
        "cache_metrics": cache_metrics,
        "dashboard_page": dict(page_status or {}),
    }
