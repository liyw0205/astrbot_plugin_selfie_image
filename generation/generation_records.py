"""Pure helpers for generation-record metrics and composition metadata."""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Mapping
from typing import Any, Dict, Iterable, List, Optional

from ..core.constants import GENERATION_TIMING_STAGES
from ..core.models import normalize_generation_alert_settings


METRIC_WINDOW_SECONDS = {
    "1h": 60 * 60,
    "24h": 24 * 60 * 60,
    "7d": 7 * 24 * 60 * 60,
    "30d": 30 * 24 * 60 * 60,
}

MODEL_STATUS_BUCKETS = 24
MODEL_RECOMMENDATION_MIN_ATTEMPTS = 3
_PERMANENT_MODEL_ERRORS = {
    "auth",
    "authentication",
    "unauthorized",
    "forbidden",
    "not_found",
    "param",
    "safety",
    "quota",
    "fatal",
}


def enrich_record_for_web(record: Dict[str, Any]) -> Dict[str, Any]:
    """Infer historical route and failure fields without rewriting payloads."""
    if not isinstance(record, dict):
        return record
    request_data = record.get("request_data") if isinstance(record.get("request_data"), Mapping) else {}
    channel = str(record.get("channel") or request_data.get("channel") or "").strip()
    model = str(record.get("model") or request_data.get("model") or "").strip()
    attempts_for_route = record.get("attempts") if isinstance(record.get("attempts"), list) else []
    response_for_route = record.get("response_data")
    if not attempts_for_route and isinstance(response_for_route, Mapping):
        attempts_for_route = response_for_route.get("attempts") if isinstance(response_for_route.get("attempts"), list) else []
    for attempt in reversed(attempts_for_route):
        if not isinstance(attempt, Mapping):
            continue
        if attempt.get("success") or not channel or not model:
            channel = channel or str(attempt.get("channel") or "").strip()
            model = model or str(attempt.get("model") or "").strip()
        if channel and model and attempt.get("success"):
            break
    if (not channel or not model) and record.get("used_model"):
        label_channel, separator, label_model = str(record.get("used_model") or "").partition("/")
        if separator:
            channel = channel or label_channel.strip()
            model = model or label_model.strip()
        else:
            model = model or str(record.get("used_model") or "").strip()
    if channel:
        record["channel"] = channel
    if model:
        record["model"] = model
    if isinstance(request_data, Mapping) and (channel or model):
        request_copy = dict(request_data)
        if channel:
            request_copy.setdefault("channel", channel)
        if model:
            request_copy.setdefault("model", model)
        record["request_data"] = request_copy
    try:
        from ..core.error_classify import summarize_generation_failures

        attempts = list(record.get("attempts") or [])
        response_data = record.get("response_data")
        if not attempts and isinstance(response_data, Mapping):
            attempts = list(response_data.get("attempts") or [])
        if not attempts:
            return record
        summary = summarize_generation_failures(
            attempts,
            fallback_error=str(record.get("error") or record.get("failure_reason") or ""),
        )
        if not record.get("failure_reasons") and summary.get("failure_reasons"):
            record["failure_reasons"] = summary["failure_reasons"]
        if record.get("success") is False:
            if not str(record.get("failure_reason") or "").strip() and summary.get("failure_reason"):
                record["failure_reason"] = summary["failure_reason"]
            if not str(record.get("used_model") or "").strip() and summary.get("last_failed_model"):
                record["used_model"] = summary["last_failed_model"]
        elif record.get("success") is True:
            record.pop("failure_reason", None)
    except Exception:
        pass
    return record


def _status_target_identity(target: Any) -> tuple[str, str, str, str]:
    """Return channel/model identity for a config target or serialized row."""
    if isinstance(target, Mapping):
        channel = str(target.get("channel") or target.get("channel_name") or "").strip()
        model = str(target.get("model") or "").strip()
        label = str(target.get("label") or "").strip()
        provider = str(target.get("provider_type") or "").strip()
    else:
        channel = str(getattr(target, "channel_name", "") or "").strip()
        model = str(getattr(target, "model", "") or "").strip()
        label = str(getattr(target, "label", "") or "").strip()
        provider = str(getattr(target, "provider_type", "") or "").strip()
    if label and (not channel or not model) and "/" in label:
        label_channel, label_model = label.split("/", 1)
        channel = channel or label_channel.strip()
        model = model or label_model.strip()
    channel = channel or "未命名渠道"
    model = model or "未标识模型"
    label = label or f"{channel}/{model}"
    return channel, model, label, provider


def _status_event_identity(event: Mapping[str, Any]) -> tuple[str, str, str, str]:
    channel, model, label, provider = _status_target_identity(event)
    # Older health history rows only stored the channel. Keep these rows
    # visible without pretending they belong to a newly configured model.
    if model == "未标识模型":
        label = f"{channel}/历史模型未标识"
        model = "历史模型未标识"
    return channel, model, label, provider


def composite_performance_score(
    success_rate: Any,
    average_elapsed_seconds: Any,
    attempts: Any,
    *,
    reference_seconds: float = 20.0,
    shrink_samples: int = 10,
    elapsed_samples: Optional[Any] = None,
) -> float:
    """Blend reliability and speed into one comparable ranking score.

    Success dominates (70%) while average elapsed contributes 30%. Speed uses
    a continuous reciprocal curve ``1 / (1 + elapsed/reference)`` so 5s and
    19s differ, and missing elapsed gets neutral speed (0.5) instead of the
    maximum 1.0. Sparse samples shrink toward 0.5.
    """
    from .scheduling import composite_score_value

    return composite_score_value(
        success_rate,
        average_elapsed_seconds,
        attempts,
        reference_seconds=reference_seconds,
        shrink_samples=shrink_samples,
        elapsed_samples=elapsed_samples,
    )


def _percentile(values: List[float], percent: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    position = (len(ordered) - 1) * percent
    lower = int(math.floor(position))
    upper = min(len(ordered) - 1, lower + 1)
    fraction = position - lower
    return round(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction, 2)


def build_model_status(
    events: Iterable[Mapping[str, Any]],
    *,
    enabled_targets: Iterable[Any] = (),
    model_priority: Iterable[str] = (),
    runtime_health: Optional[Mapping[str, Mapping[str, Any]]] = None,
    window_seconds: int = 7 * 24 * 60 * 60,
    now: Optional[float] = None,
    bucket_count: int = MODEL_STATUS_BUCKETS,
    strategy: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate persisted model attempts into a compact monitoring payload.

    This deliberately consumes health events rather than issuing provider
    requests. It is safe to use from both a QQ command and the web monitor.
    """
    current = float(now if now is not None else time.time())
    safe_window = max(1, int(window_seconds or 1))
    safe_bucket_count = max(1, int(bucket_count or MODEL_STATUS_BUCKETS))
    cutoff = current - safe_window
    aggregates: Dict[tuple[str, str, str, str], Dict[str, Any]] = {}

    def ensure(identity: tuple[str, str, str, str]) -> Dict[str, Any]:
        row = aggregates.get(identity)
        if row is None:
            channel, model, label, provider = identity
            row = {
                "channel": channel,
                "model": model,
                "label": label,
                "provider_type": provider,
                "attempts": 0,
                "successes": 0,
                "failures": 0,
                "elapsed_seconds": 0.0,
                "elapsed_count": 0,
                "error_categories": {},
                "last_timestamp": 0.0,
                "last_success": None,
                "last_error_category": "",
                "history": [0] * safe_bucket_count,
                "_bucket_success": [0] * safe_bucket_count,
                "_bucket_failure": [0] * safe_bucket_count,
                "_events": [],
            }
            aggregates[identity] = row
        return row

    for raw in events or ():
        if not isinstance(raw, Mapping):
            continue
        media_type = str(raw.get("media_type") or "image").strip().lower()
        if media_type != "image":
            continue
        try:
            timestamp = float(raw.get("timestamp") or 0)
        except (TypeError, ValueError):
            timestamp = 0.0
        if timestamp < cutoff:
            continue
        identity = _status_event_identity(raw)
        row = ensure(identity)
        category = str(raw.get("error_category") or "unknown").strip() or "unknown"
        # Cooldown / model-concurrency skips never contacted the upstream and
        # must not count as real attempts or failures (matches channel health).
        try:
            cooldown_skip = float(raw.get("cooldown_remaining_seconds") or 0) > 0
        except (TypeError, ValueError):
            cooldown_skip = False
        if category.strip().lower() in {"cooldown", "model_concurrency"} or (not raw.get("success") and cooldown_skip):
            row.setdefault("skipped_attempts", 0)
            row["skipped_attempts"] += 1
            continue
        success = bool(raw.get("success"))
        row["attempts"] += 1
        row["successes"] += int(success)
        row["failures"] += int(not success)
        row["_events"].append((timestamp, success, category))
        if not success:
            categories = row["error_categories"]
            categories[category] = int(categories.get(category) or 0) + 1
        try:
            elapsed = max(0.0, float(raw.get("elapsed_seconds") or 0))
        except (TypeError, ValueError):
            elapsed = 0.0
        if elapsed > 0:
            row["elapsed_seconds"] += elapsed
            row["elapsed_count"] += 1
            if success:
                row.setdefault("success_elapsed_values", []).append(elapsed)
                row["success_elapsed_seconds"] = float(row.get("success_elapsed_seconds") or 0.0) + elapsed
        if timestamp >= row["last_timestamp"]:
            row["last_timestamp"] = timestamp
        bucket = min(
            safe_bucket_count - 1,
            max(0, int((timestamp - cutoff) / safe_window * safe_bucket_count))
            if safe_window
            else safe_bucket_count - 1,
        )
        if success:
            row["_bucket_success"][bucket] += 1
        else:
            row["_bucket_failure"][bucket] += 1

    # Include configured models even when they have no events in this window.
    configured: Dict[tuple[str, str, str, str], None] = {}
    for target in enabled_targets or ():
        identity = _status_target_identity(target)
        configured[identity] = None
        ensure(identity)

    health_by_channel = runtime_health if isinstance(runtime_health, Mapping) else {}
    priority_keys = [str(item or "").strip() for item in (model_priority or ()) if str(item or "").strip()]
    priority_indexes: Dict[str, int] = {}
    for index, key in enumerate(priority_keys):
        priority_indexes.setdefault(key, index)

    def priority_index(row: Mapping[str, Any]) -> int:
        keys = (
            str(row.get("label") or "").strip(),
            f"{row.get('channel', '')}:{row.get('model', '')}".strip(":"),
            str(row.get("model") or "").strip(),
        )
        return min((priority_indexes[key] for key in keys if key in priority_indexes), default=len(priority_keys))

    models: List[Dict[str, Any]] = []
    for identity, row in aggregates.items():
        from .scheduling import ERROR_GROUP_NAMES, classify_error_group

        attempts = int(row["attempts"])
        successes = int(row["successes"])
        failures = int(row["failures"])
        success_rate = successes / attempts if attempts else 0.0
        average_elapsed = row["elapsed_seconds"] / row["elapsed_count"] if row["elapsed_count"] else 0.0
        success_elapsed_values = list(row.get("success_elapsed_values") or [])
        success_avg_elapsed = (
            sum(success_elapsed_values) / len(success_elapsed_values)
            if success_elapsed_values
            else 0.0
        )
        error_groups = {name: 0 for name in ERROR_GROUP_NAMES}
        timeout_count = 0
        for category_name, count in row["error_categories"].items():
            group = classify_error_group(category_name)
            error_groups[group] += int(count)
            if group == "timeout":
                timeout_count += int(count)
        ordered_events = sorted(row["_events"], key=lambda item: item[0])
        if ordered_events:
            latest_timestamp, latest_success, latest_event_category = ordered_events[-1]
            row["last_timestamp"] = latest_timestamp
            row["last_success"] = latest_success
            row["last_error_category"] = "" if latest_success else latest_event_category
        consecutive_failures = 0
        for _, event_success, _ in reversed(ordered_events):
            if event_success:
                break
            consecutive_failures += 1
        latest_category = str(row.get("last_error_category") or "").strip().lower()
        channel_health = health_by_channel.get(row["channel"], {})
        if not isinstance(channel_health, Mapping):
            channel_health = {}
        # The runtime health cache predates model-level monitoring and is
        # channel-scoped. Use it only as a conservative cooldown hint; the
        # per-model failure streak above remains the source of truth.
        cooling_down = bool(channel_health.get("cooling_down")) and row.get("last_success") is False
        if attempts == 0:
            status = "未使用"
        elif latest_category in {"auth", "authentication", "unauthorized", "forbidden"} and row.get("last_success") is False:
            status = "验证失败"
        elif latest_category in {"rate_limit", "quota", "throttle"} and row.get("last_success") is False:
            status = "限流"
        elif failures == attempts:
            status = "断流"
        elif cooling_down or consecutive_failures >= 3 or success_rate < 0.7:
            status = "异常"
        elif success_rate < 0.9 or average_elapsed >= 8 or failures:
            status = "降级"
        else:
            status = "正常"
        history: List[str] = []
        for success_count, failure_count in zip(row["_bucket_success"], row["_bucket_failure"]):
            if not success_count and not failure_count:
                history.append("-")
            elif failure_count and not success_count:
                history.append("×")
            elif failure_count or average_elapsed >= 8:
                history.append("▲")
            else:
                history.append("■")
        category_counts = dict(sorted(row["error_categories"].items(), key=lambda item: (-item[1], item[0])))
        latest_category = str(row.get("last_error_category") or "").strip().lower()
        if attempts < MODEL_RECOMMENDATION_MIN_ATTEMPTS:
            recommendation = "样本不足"
            recommendation_rank = 2
            recommendation_reason = f"近期仅 {attempts} 次请求，至少需要 {MODEL_RECOMMENDATION_MIN_ATTEMPTS} 次样本"
        elif (
            status in {"验证失败", "限流"}
            or (status == "断流" and failures == attempts)
            or (latest_category in _PERMANENT_MODEL_ERRORS and row.get("last_success") is False)
        ):
            recommendation = "暂不推荐"
            recommendation_rank = 3
            reason_category = latest_category or (next(iter(category_counts), "unknown"))
            recommendation_reason = f"近期主要错误：{reason_category}"
        elif success_rate >= 0.9 and consecutive_failures < 3:
            recommendation = "建议优先"
            recommendation_rank = 0
            recommendation_reason = f"成功率 {success_rate * 100:.1f}%"
        elif success_rate >= 0.7:
            recommendation = "可作备选"
            recommendation_rank = 1
            recommendation_reason = f"成功率 {success_rate * 100:.1f}%，仍有少量失败"
        else:
            recommendation = "暂不推荐"
            recommendation_rank = 3
            reason_category = latest_category or (next(iter(category_counts), "unknown"))
            recommendation_reason = f"成功率 {success_rate * 100:.1f}%，主要错误：{reason_category}"
        channel_health_state = health_by_channel.get(row["channel"], {})
        inflight = 0
        concurrency_limit = 0
        if isinstance(channel_health_state, Mapping):
            for key in ("inflight", "active_requests", "active"):
                if channel_health_state.get(key) is not None:
                    try:
                        inflight = max(0, int(channel_health_state.get(key) or 0))
                    except (TypeError, ValueError):
                        inflight = 0
                    break
        models.append(
            {
                "channel": row["channel"],
                "model": row["model"],
                "label": row["label"],
                "provider_type": row["provider_type"],
                "status": status,
                "enabled": identity in configured,
                "attempts": attempts,
                "successes": successes,
                "failures": failures,
                "success_rate": round(success_rate, 4),
                "average_elapsed_seconds": round(average_elapsed, 2),
                "success_average_elapsed_seconds": round(success_avg_elapsed, 2)
                if success_elapsed_values
                else None,
                "elapsed_samples": len(success_elapsed_values),
                "p50": _percentile(success_elapsed_values, 0.50) if success_elapsed_values else None,
                "p95": _percentile(success_elapsed_values, 0.95) if success_elapsed_values else None,
                "p50_seconds": _percentile(success_elapsed_values, 0.50) if success_elapsed_values else None,
                "p95_seconds": _percentile(success_elapsed_values, 0.95) if success_elapsed_values else None,
                "timeout_count": timeout_count,
                "timeout_rate": round(timeout_count / attempts, 4) if attempts else 0.0,
                "inflight": inflight,
                "concurrency_limit": concurrency_limit,
                "error_groups": error_groups,
                "last_timestamp": row["last_timestamp"],
                "last_success": row["last_success"],
                "last_error_category": row["last_error_category"],
                "error_categories": category_counts,
                "consecutive_failures": consecutive_failures,
                "cooling_down": cooling_down,
                "history": "".join(history),
                "configured": identity in configured,
                "priority_index": priority_index(row),
                "recommendation": recommendation,
                "recommendation_rank": recommendation_rank,
                "recommendation_reason": recommendation_reason,
                "composite_score": composite_performance_score(
                    success_rate,
                    success_avg_elapsed if success_elapsed_values else None,
                    attempts,
                    elapsed_samples=len(success_elapsed_values),
                ),
            }
        )
    # 启用的模型永远排在未启用之前，其余按成功率+成功耗时的综合评分排序；
    # 评分相同再按用户配置的模型优先级，最后才按名称稳定兜底。
    # ``strategy`` 只影响展示排名，不会改写用户优先级或自动路由配置。
    if strategy is not None and str(strategy).strip().lower() not in {"", "composite"}:
        from .scheduling import rank_status_rows

        models = rank_status_rows(models, strategy=strategy, now=current, priority=model_priority)
    else:
        models.sort(
            key=lambda item: (
                not item["configured"],
                -float(item["composite_score"]),
                item["priority_index"],
                item["channel"],
                item["model"],
            )
        )
    if any(item["status"] in {"异常", "断流", "验证失败", "限流"} for item in models):
        overall_status = "异常"
    elif any(item["status"] == "降级" for item in models):
        overall_status = "降级"
    elif models and all(item["status"] == "未使用" for item in models):
        overall_status = "未使用"
    elif models:
        overall_status = "正常"
    else:
        overall_status = "无模型"
    alerts = []
    for item in models:
        if item["status"] not in {"正常", "未使用"}:
            alerts.append(f"{item['label']}：{item['status']}")
    total_attempts = sum(int(item["attempts"]) for item in models)
    total_successes = sum(int(item["successes"]) for item in models)
    total_failures = sum(int(item["failures"]) for item in models)
    overall_success_rate = (total_successes / total_attempts) if total_attempts else 0.0
    return {
        "window_seconds": safe_window,
        "updated_at": current,
        "overall_status": overall_status,
        "models": models,
        "model_count": len(models),
        "channel_count": len({item["channel"] for item in models}),
        "available_count": sum(1 for item in models if item["status"] in {"正常", "降级"} and item["successes"] > 0),
        "alert_count": sum(1 for item in models if item["status"] not in {"正常", "未使用"}),
        "unused_count": sum(1 for item in models if item["status"] == "未使用"),
        "total_attempts": total_attempts,
        "total_successes": total_successes,
        "total_failures": total_failures,
        "overall_success_rate": round(overall_success_rate, 4),
        "alerts": alerts,
        "recommended_models": [
            item["label"] for item in models if item["recommendation"] == "建议优先"
        ],
    }


def metric_window_seconds(value: Any) -> Optional[int]:
    """Normalize a metrics window key; ``None`` means all recorded history."""
    key = str(value or "all").strip().lower()
    if key in {"", "all", "全部"}:
        return None
    seconds = METRIC_WINDOW_SECONDS.get(key)
    if seconds is None:
        raise ValueError("window 必须是 all、1h、24h、7d 或 30d")
    return seconds


def _record_timestamp(record: Mapping[str, Any]) -> float:
    # ``time`` is the durable generation-record time. ``created_ts`` can be
    # filled by a bulk database rewrite, which gives many records the same
    # value and is therefore unsuitable for media age ordering.
    text = str(record.get("time") or "").strip()
    if text:
        try:
            return time.mktime(time.strptime(text[:19], "%Y-%m-%d %H:%M:%S"))
        except (TypeError, ValueError, OverflowError):
            pass
    for key in ("created_ts", "timestamp", "updated_ts"):
        try:
            value = float(record.get(key) or 0)
        except (TypeError, ValueError):
            value = 0.0
        if value > 0:
            return value
    return 0.0


def _metric_recommendations(
    channels: Mapping[str, Mapping[str, Any]],
    error_categories: Mapping[str, int],
    quality: Mapping[str, Any],
    elapsed: Mapping[str, Any],
    alert_settings: Optional[Mapping[str, Any]] = None,
    consecutive_failures: int = 0,
    cache_orphan_growth: Optional[Mapping[str, Any]] = None,
) -> List[Dict[str, Any]]:
    recommendations: List[Dict[str, Any]] = []
    settings = normalize_generation_alert_settings(dict(alert_settings or {}))
    if not settings["enabled"]:
        return recommendations
    records = int(quality.get("records") or 0)
    record_success_rate = float(quality.get("record_success_rate") or 0)
    if (
        records >= settings["record_success_min_records"]
        and record_success_rate < settings["record_success_rate_below"]
    ):
        recommendations.append(
            {
                "code": "record_success_rate_low",
                "severity": "warning",
                "scope": "system",
                "target": "record_success_rate",
                "value": round(record_success_rate, 4),
                "message": "当前时间窗口内的生成记录成功率偏低，建议检查失败原因分布和上游状态",
            }
        )
    if consecutive_failures >= settings["consecutive_failure_count_at_least"]:
        recommendations.append(
            {
                "code": "consecutive_generation_failures",
                "severity": "warning",
                "scope": "system",
                "target": "consecutive_failures",
                "value": consecutive_failures,
                "message": f"最近连续 {consecutive_failures} 条生成记录失败，建议检查当前上游可用性",
            }
        )
    orphan_growth = cache_orphan_growth if isinstance(cache_orphan_growth, Mapping) else {}
    try:
        orphan_increase = max(0, int(orphan_growth.get("increase") or 0))
    except (TypeError, ValueError, OverflowError):
        orphan_increase = 0
    if orphan_growth.get("available") and orphan_increase >= settings["cache_orphan_growth_at_least"]:
        recommendations.append(
            {
                "code": "cache_orphan_growth",
                "severity": "info",
                "scope": "system",
                "target": "cache_orphans",
                "value": orphan_increase,
                "message": f"进程内观察到缓存孤儿较基线增加 {orphan_increase} 个，建议检查缓存引用和清理情况",
            }
        )
    for channel, bucket in channels.items():
        attempts = int(bucket.get("attempts") or 0)
        success_rate = (
            float(bucket.get("success_rate"))
            if bucket.get("success_rate") is not None
            else (int(bucket.get("success") or 0) / attempts if attempts else 0.0)
        )
        if attempts >= settings["channel_min_attempts"] and success_rate < settings["channel_success_rate_below"]:
            recommendations.append(
                {
                    "code": "channel_low_success",
                    "severity": "warning",
                    "scope": "channel",
                    "target": channel,
                    "value": round(success_rate, 4),
                    "message": f"渠道 {channel} 成功率较低，建议检查上游状态或调整优先级",
                }
            )
    attempts_total = sum(int(bucket.get("attempts") or 0) for bucket in channels.values())
    rate_limit_failures = int(error_categories.get("rate_limit") or 0)
    if (
        attempts_total >= settings["rate_limit_min_attempts"]
        and rate_limit_failures >= settings["rate_limit_min_failures"]
        and rate_limit_failures / attempts_total >= settings["rate_limit_rate_at_least"]
    ):
        recommendations.append(
            {
                "code": "rate_limit_pressure",
                "severity": "warning",
                "scope": "system",
                "target": "rate_limit",
                "value": rate_limit_failures,
                "message": "近期限流错误偏多，建议降低并发或增加备用 Key/渠道",
            }
        )
    retry_rate = float(quality.get("retry_rate") or 0)
    if records >= settings["retry_min_records"] and retry_rate >= settings["retry_rate_at_least"]:
        recommendations.append(
            {
                "code": "retry_heavy",
                "severity": "info",
                "scope": "system",
                "target": "retries",
                "value": round(retry_rate, 4),
                "message": "过半生成记录发生过重试，建议检查模型优先级和失败原因分布",
            }
        )
    p95 = float(elapsed.get("p95") or 0)
    if (
        int(quality.get("records") or 0) >= settings["generation_min_records"]
        and p95 >= settings["generation_p95_seconds_at_least"]
    ):
        recommendations.append(
            {
                "code": "slow_generation",
                "severity": "info",
                "scope": "system",
                "target": "latency",
                "value": round(p95, 2),
                "message": "P95 生成耗时较高，建议检查排队等待、代理和上游响应时间",
            }
        )
    return recommendations


def generation_metric_record(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Keep only inputs used by metrics, independently of retained details."""
    fields = (
        "time", "created_ts", "timestamp", "updated_ts", "status", "success",
        "requested_count", "succeeded_count", "failed_count", "count",
        "elapsed_seconds", "queue_wait_seconds", "used_model", "retry_count",
    )
    projected = {key: record[key] for key in fields if key in record}
    timings = record.get("stage_timings")
    if isinstance(timings, Mapping):
        projected["stage_timings"] = {
            key: timings[key] for key in GENERATION_TIMING_STAGES if key in timings
        }
    response = record.get("response_data")
    if isinstance(response, Mapping):
        projected["response_data"] = {key: response[key] for key in fields if key in response}
    attempt_fields = (
        "channel", "model", "label", "provider_type", "success", "elapsed_seconds",
        "error_category", "http_status", "retry_action", "cooldown_remaining_seconds",
    )
    attempts = record.get("attempts") or (response.get("attempts") if isinstance(response, Mapping) else [])
    if isinstance(attempts, list):
        projected["attempts"] = [
            {key: attempt[key] for key in attempt_fields if key in attempt}
            for attempt in attempts if isinstance(attempt, Mapping)
        ]
    return projected


def build_generation_metrics(
    records: Iterable[Mapping[str, Any]],
    *,
    window_seconds: Optional[int] = None,
    now: Optional[float] = None,
    alert_settings: Optional[Mapping[str, Any]] = None,
    cache_metrics: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Aggregate generation statistics without returning prompt content."""
    all_items = [dict(record) for record in records if isinstance(record, Mapping)]
    if window_seconds is not None:
        try:
            safe_window = max(1, int(window_seconds))
        except (TypeError, ValueError):
            safe_window = 1
        cutoff = float(now if now is not None else time.time()) - safe_window
        items = [record for record in all_items if _record_timestamp(record) >= cutoff]
    else:
        safe_window = None
        items = all_items
    ordered = sorted(items, key=_record_timestamp, reverse=True)
    return finalize_metric_counts(
        collect_metric_counts(ordered), window_seconds=safe_window,
        total_retained=len(all_items), alert_settings=alert_settings, cache_metrics=cache_metrics,
    )


def collect_metric_counts(items: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Reduce newest-first projections without rounding or losing percentile samples."""
    consecutive_failures = 0
    streak_open = True
    status_counts: Dict[str, int] = {}
    category_counts: Dict[str, int] = {}
    model_counts: Dict[str, Dict[str, int]] = {}
    model_attempt_counts: Dict[str, Dict[str, Any]] = {}
    channel_counts: Dict[str, Dict[str, Any]] = {}
    elapsed_values: List[float] = []
    queue_wait_values: List[float] = []
    stage_values: Dict[str, List[float]] = {stage: [] for stage in GENERATION_TIMING_STAGES}
    requested = succeeded = failed = 0
    retries_total = 0
    records_with_retries = 0
    retry_action_counts: Dict[str, int] = {}
    successful_records = 0
    partial_records = 0
    cancelled_records = 0
    fallback_total = 0
    attempted_records = 0
    first_attempt_successes = 0
    final_attempt_successes = 0

    for record in items:
        response = record.get("response_data") if isinstance(record.get("response_data"), Mapping) else {}
        status = str(
            record.get("status")
            or response.get("status")
            or ("succeeded" if record.get("success") else "failed")
        )
        if streak_open:
            if status in {"succeeded", "delivery_failed"}:
                streak_open = False
            elif status in {"failed", "partial_success"}:
                consecutive_failures += 1
        status_counts[status] = status_counts.get(status, 0) + 1
        successful_records += int(status == "succeeded")
        partial_records += int(status == "partial_success")
        cancelled_records += int(status == "cancelled")
        # Per-image rows inherit the task's batch size. Only summary rows
        # with outcome counts describe the whole batch.
        batch_summary = any(
            row.get(key) is not None
            for row in (record, response)
            for key in ("succeeded_count", "failed_count")
        )
        try:
            requested += max(
                1,
                int(
                    (record.get("requested_count") or response.get("requested_count") if batch_summary else 0)
                    or record.get("count")
                    or response.get("count")
                    or 1
                ),
            )
            succeeded += max(
                0,
                int(
                    record.get("succeeded_count")
                    or response.get("succeeded_count")
                    or (record.get("count") if record.get("success") else 0)
                    or 0
                ),
            )
            failed += max(
                0,
                int(
                    record.get("failed_count")
                    or response.get("failed_count")
                    or (0 if record.get("success") else 1)
                ),
            )
        except (TypeError, ValueError):
            pass

        try:
            record_elapsed = max(0.0, float(record.get("elapsed_seconds") or response.get("elapsed_seconds") or 0))
        except (TypeError, ValueError):
            record_elapsed = 0.0
        if record_elapsed > 0:
            elapsed_values.append(record_elapsed)
        try:
            queue_wait = float(record.get("queue_wait_seconds"))
            if math.isfinite(queue_wait) and queue_wait >= 0:
                queue_wait_values.append(queue_wait)
        except (TypeError, ValueError):
            pass

        timings = record.get("stage_timings")
        if isinstance(timings, Mapping):
            for stage, values in stage_values.items():
                value = timings.get(stage)
                if isinstance(value, bool):
                    continue
                try:
                    duration = float(value)
                except (TypeError, ValueError, OverflowError):
                    continue
                if math.isfinite(duration) and duration >= 0:
                    values.append(min(86400.0, duration))

        model = str(record.get("used_model") or response.get("used_model") or "未知").strip() or "未知"
        model_bucket = model_counts.setdefault(
            model,
            {"records": 0, "success": 0, "failed": 0, "partial": 0, "elapsed_seconds": 0.0, "elapsed_count": 0},
        )
        model_bucket["records"] += 1
        model_bucket["success"] += int(status == "succeeded")
        model_bucket["failed"] += int(status in {"failed", "partial_success"})
        model_bucket["partial"] += int(status == "partial_success")
        if record_elapsed > 0:
            model_bucket["elapsed_seconds"] += record_elapsed
            model_bucket["elapsed_count"] += 1

        raw_attempts = record.get("attempts") or response.get("attempts") or []
        attempts = list(raw_attempts) if isinstance(raw_attempts, list) else []
        actual_attempts = [
            item
            for item in attempts
            if isinstance(item, Mapping)
            and "success" in item
            and str(item.get("error_category") or "").strip().lower()
            not in {"cooldown", "model_concurrency"}
            and not item.get("cooldown_remaining_seconds")
        ]
        if actual_attempts:
            attempted_records += 1
            first_attempt_successes += int(bool(actual_attempts[0].get("success")))
            final_attempt_successes += int(status == "succeeded")
        for attempt in actual_attempts:
            model_name = str(attempt.get("model") or "").strip()
            channel_name = str(attempt.get("channel") or "").strip()
            label = str(attempt.get("label") or "").strip()
            if label:
                model_identity = label
            elif model_name and channel_name:
                model_identity = f"{channel_name}/{model_name}"
            else:
                model_identity = model_name or channel_name
            if not model_identity:
                continue
            model_bucket = model_attempt_counts.setdefault(
                model_identity,
                {
                    "attempts": 0,
                    "success": 0,
                    "failed": 0,
                    "error_categories": {},
                    "http_statuses": {},
                    "elapsed_seconds": 0.0,
                    "elapsed_count": 0,
                    "success_elapsed_values": [],
                },
            )
            model_bucket["attempts"] += 1
            attempt_success = bool(attempt.get("success"))
            model_bucket["success"] += int(attempt_success)
            model_bucket["failed"] += int(not attempt_success)
            try:
                attempt_elapsed = max(0.0, float(attempt.get("elapsed_seconds") or 0))
            except (TypeError, ValueError):
                attempt_elapsed = 0.0
            if attempt_elapsed > 0:
                model_bucket["elapsed_seconds"] += attempt_elapsed
                model_bucket["elapsed_count"] += 1
                if attempt_success:
                    model_bucket["success_elapsed_values"].append(attempt_elapsed)
            if not attempt_success:
                category = str(attempt.get("error_category") or "unknown").strip() or "unknown"
                categories = model_bucket["error_categories"]
                categories[category] = categories.get(category, 0) + 1
                try:
                    http_status = int(attempt.get("http_status") or 0)
                except (TypeError, ValueError):
                    http_status = 0
                if 400 <= http_status <= 599:
                    status_key = str(http_status)
                    statuses = model_bucket["http_statuses"]
                    statuses[status_key] = statuses.get(status_key, 0) + 1
        failed_attempts = [item for item in attempts if isinstance(item, Mapping) and not item.get("success")]
        try:
            retry_count = max(0, int(record.get("retry_count") or response.get("retry_count") or len(failed_attempts)))
        except (TypeError, ValueError):
            retry_count = len(failed_attempts)
        retries_total += retry_count
        records_with_retries += int(retry_count > 0)
        attempt_channels: List[str] = []
        for attempt in attempts:
            if not isinstance(attempt, Mapping):
                continue
            category_raw = str(attempt.get("error_category") or "").strip().lower()
            if category_raw in {"cooldown", "model_concurrency"} or (
                not attempt.get("success") and (attempt.get("cooldown_remaining_seconds") or 0)
            ):
                continue
            channel = str(
                attempt.get("channel") or attempt.get("provider_type") or "unknown"
            ).strip() or "unknown"
            attempt_channels.append(channel)
            channel_bucket = channel_counts.setdefault(
                channel,
                {
                    "attempts": 0,
                    "success": 0,
                    "failed": 0,
                    "elapsed_seconds": 0.0,
                    "elapsed_count": 0,
                    "error_categories": {},
                    "fallbacks": 0,
                    "success_elapsed_values": [],
                },
            )
            channel_bucket["attempts"] += 1
            success_attempt = bool(attempt.get("success"))
            channel_bucket["success"] += int(success_attempt)
            channel_bucket["failed"] += int(not success_attempt)
            try:
                attempt_elapsed = max(0.0, float(attempt.get("elapsed_seconds") or 0))
            except (TypeError, ValueError):
                attempt_elapsed = 0.0
            channel_bucket["elapsed_seconds"] += attempt_elapsed
            if attempt_elapsed > 0:
                channel_bucket["elapsed_count"] += 1
                if success_attempt:
                    channel_bucket["success_elapsed_values"].append(attempt_elapsed)
            if not success_attempt:
                category = str(attempt.get("error_category") or "unknown")
                category_counts[category] = category_counts.get(category, 0) + 1
                categories = channel_bucket["error_categories"]
                categories[category] = categories.get(category, 0) + 1
            action = str(attempt.get("retry_action") or "").strip()
            if action:
                retry_action_counts[action] = retry_action_counts.get(action, 0) + 1

        for previous, current in zip(attempt_channels, attempt_channels[1:]):
            if previous != current:
                channel_counts[current]["fallbacks"] += 1
                fallback_total += 1

    return {
        "streak_open": streak_open, "consecutive_failures": consecutive_failures,
        "status_counts": status_counts,
        "category_counts": category_counts,
        "model_counts": model_counts,
        "model_attempt_counts": model_attempt_counts,
        "channel_counts": channel_counts,
        "elapsed_values": elapsed_values,
        "queue_wait_values": queue_wait_values,
        "stage_values": stage_values,
        "requested": requested,
        "succeeded": succeeded,
        "failed": failed,
        "retries_total": retries_total,
        "records_with_retries": records_with_retries,
        "retry_action_counts": retry_action_counts,
        "successful_records": successful_records,
        "partial_records": partial_records,
        "cancelled_records": cancelled_records,
        "fallback_total": fallback_total,
        "attempted_records": attempted_records,
        "first_attempt_successes": first_attempt_successes,
        "final_attempt_successes": final_attempt_successes,
    }


def merge_metric_counts(parts: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Combine newest-first intervals. Counters add, samples concatenate, streaks stop at success."""
    def merge(dest, source):
        for name, value in source.items():
            if isinstance(value, dict):
                merge(dest.setdefault(name, {}), value)
            elif isinstance(value, list):
                dest.setdefault(name, []).extend(value)
            else:
                dest[name] = dest.get(name, 0) + value

    result = collect_metric_counts(())
    for part in parts:
        counters = dict(part)
        streak = counters.pop('consecutive_failures')
        opened = counters.pop('streak_open')
        if result['streak_open']:
            result['consecutive_failures'] += streak
            result['streak_open'] = opened
        merge(result, counters)
    return result


def finalize_metric_counts(
    counts: Dict[str, Any], *, window_seconds=None, total_retained=None,
    alert_settings=None, cache_metrics=None,
) -> Dict[str, Any]:
    """Calculate rates, percentiles and recommendations from a private accumulator."""
    safe_window = window_seconds
    consecutive_failures = counts['consecutive_failures']
    status_counts = counts["status_counts"]
    category_counts = counts["category_counts"]
    model_counts = counts["model_counts"]
    model_attempt_counts = counts["model_attempt_counts"]
    channel_counts = counts["channel_counts"]
    elapsed_values = counts["elapsed_values"]
    queue_wait_values = counts["queue_wait_values"]
    stage_values = counts["stage_values"]
    requested = counts["requested"]
    succeeded = counts["succeeded"]
    failed = counts["failed"]
    retries_total = counts["retries_total"]
    records_with_retries = counts["records_with_retries"]
    retry_action_counts = counts["retry_action_counts"]
    successful_records = counts["successful_records"]
    partial_records = counts["partial_records"]
    cancelled_records = counts["cancelled_records"]
    fallback_total = counts["fallback_total"]
    attempted_records = counts["attempted_records"]
    first_attempt_successes = counts["first_attempt_successes"]
    final_attempt_successes = counts["final_attempt_successes"]
    normalized_alert_settings = normalize_generation_alert_settings(dict(alert_settings or {}))
    cleanup_metrics = cache_metrics.get("cleanup") if isinstance(cache_metrics, Mapping) else {}
    cache_orphan_growth = (
        cleanup_metrics.get("orphan_growth") if isinstance(cleanup_metrics, Mapping) else {}
    )
    if not isinstance(cache_orphan_growth, Mapping):
        cache_orphan_growth = {}
    elapsed_values.sort()
    queue_wait_values.sort()

    def percentile(values: List[float], percent: float) -> float:
        if not values:
            return 0.0
        index = min(len(values) - 1, int(round((len(values) - 1) * percent)))
        return round(values[index], 2)

    elapsed_summary = {
        "p50": percentile(elapsed_values, 0.50),
        "p95": percentile(elapsed_values, 0.95),
        "max": round(max(elapsed_values), 2) if elapsed_values else 0.0,
    }
    queue_wait_summary = {
        "samples": len(queue_wait_values),
        "p50": percentile(queue_wait_values, 0.50),
        "p95": percentile(queue_wait_values, 0.95),
        "max": round(max(queue_wait_values), 2) if queue_wait_values else 0.0,
    }
    stage_summaries = {}
    for stage, values in stage_values.items():
        values.sort()
        stage_summaries[stage] = {
            "samples": len(values),
            "p50": percentile(values, 0.50),
            "p95": percentile(values, 0.95),
            "max": round(values[-1], 2) if values else 0.0,
        }
    for bucket in model_counts.values():
        records_count = int(bucket.get("records") or 0)
        bucket["success_rate"] = round(bucket["success"] / records_count, 4) if records_count else 0.0
        bucket["failure_rate"] = round(bucket["failed"] / records_count, 4) if records_count else 0.0
    for bucket in model_attempt_counts.values():
        attempts_count = int(bucket.get("attempts") or 0)
        bucket["success_rate"] = round(bucket["success"] / attempts_count, 4) if attempts_count else 0.0
        bucket["error_rates"] = {
            category: round(count / attempts_count, 4)
            for category, count in bucket["error_categories"].items()
        }
        bucket["http_status_rates"] = {
            status: round(count / attempts_count, 4)
            for status, count in bucket["http_statuses"].items()
        }
    total_records = sum(status_counts.values())
    total_attempts = sum(int(bucket.get("attempts") or 0) for bucket in channel_counts.values())
    quality = {
        "records": total_records,
        "record_success_rate": round(successful_records / total_records, 4) if total_records else 0.0,
        "image_success_rate": round(succeeded / requested, 4) if requested else 0.0,
        "partial_success_records": partial_records,
        "cancelled_records": cancelled_records,
        "retry_rate": round(records_with_retries / total_records, 4) if total_records else 0.0,
        "attempted_records": attempted_records,
        "first_attempt_successes": first_attempt_successes,
        "first_attempt_success_rate": round(first_attempt_successes / attempted_records, 4)
        if attempted_records
        else 0.0,
        "final_attempt_successes": final_attempt_successes,
        "final_attempt_success_rate": round(final_attempt_successes / attempted_records, 4)
        if attempted_records
        else 0.0,
        "fallback_rate": round(fallback_total / total_attempts, 4) if total_attempts else 0.0,
        "average_elapsed_seconds": round(sum(elapsed_values) / len(elapsed_values), 2) if elapsed_values else 0.0,
    }
    def performance_row(values: Mapping[str, Any], denominator_key: str) -> Dict[str, Any]:
        """Expose average elapsed plus one composite ranking score per row."""
        from .scheduling import ERROR_GROUP_NAMES, classify_error_group

        elapsed_sum = max(0.0, float(values.get("elapsed_seconds") or 0.0))
        elapsed_count = max(0, int(values.get("elapsed_count") or 0))
        average_elapsed = elapsed_sum / elapsed_count if elapsed_count else 0.0
        attempts = max(0, int(values.get(denominator_key) or 0))
        success = max(0, int(values.get("success") or 0))
        success_rate = (success / attempts) if attempts else 0.0
        success_values = list(values.get("success_elapsed_values") or [])
        success_avg = sum(success_values) / len(success_values) if success_values else None
        categories_map = values.get("error_categories") if isinstance(values.get("error_categories"), Mapping) else {}
        error_groups = {name: 0 for name in ERROR_GROUP_NAMES}
        timeout_count = 0
        for cat, count in categories_map.items():
            group = classify_error_group(cat)
            error_groups[group] += int(count)
            if group == "timeout":
                timeout_count += int(count)
        row = {
            key: value
            for key, value in values.items()
            if key not in {"elapsed_seconds", "elapsed_count", "success_rate", "composite_score", "success_elapsed_values"}
        }
        row.update(
            {
                "elapsed_seconds": round(elapsed_sum, 2),
                "elapsed_count": elapsed_count,
                "average_elapsed_seconds": round(average_elapsed, 2),
                "success_average_elapsed_seconds": round(success_avg, 4) if success_avg is not None else None,
                "success_elapsed_samples": len(success_values),
                "p50": _percentile(success_values, 0.50) if success_values else None,
                "p95": _percentile(success_values, 0.95) if success_values else None,
                "error_groups": error_groups,
                "timeout_count": timeout_count,
                "timeout_rate": round(timeout_count / attempts, 4) if attempts else 0.0,
                "success_rate": round(success_rate, 4),
                "composite_score": composite_performance_score(
                    success_rate,
                    success_avg if success_avg is not None else None,
                    attempts,
                    elapsed_samples=len(success_values),
                ),
            }
        )
        return row

    from .scheduling import ERROR_GROUP_NAMES, classify_error_group

    top_error_groups = {name: 0 for name in ERROR_GROUP_NAMES}
    for cat, count in category_counts.items():
        top_error_groups[classify_error_group(cat)] += int(count)

    return {
        "retained_records": total_records,
        "total_retained_records": total_records if total_retained is None else total_retained,
        "window_seconds": safe_window or 0,
        "requested_images": requested,
        "succeeded_images": succeeded,
        "failed_images": failed,
        "status_counts": status_counts,
        "error_categories": category_counts,
        "error_groups": top_error_groups,
        "models": {name: performance_row(values, "records") for name, values in model_counts.items()},
        "model_attempts": {
            name: performance_row(values, "attempts") for name, values in model_attempt_counts.items()
        },
        "channels": {
            channel: performance_row(values, "attempts")
            for channel, values in channel_counts.items()
        },
        "elapsed_seconds": elapsed_summary,
        "queue_wait_seconds": queue_wait_summary,
        "stage_timings": stage_summaries,
        "quality": quality,
        "retries": {
            "total": retries_total,
            "records_with_retries": records_with_retries,
            "actions": retry_action_counts,
        },
        "alert_settings": normalized_alert_settings,
        "cache_orphan_growth": dict(cache_orphan_growth),
        "recommendations": _metric_recommendations(
            channel_counts,
            category_counts,
            quality,
            elapsed_summary,
            normalized_alert_settings,
            consecutive_failures,
            cache_orphan_growth,
        ),
    }


def build_record_scope_stats(records: Iterable[Mapping[str, Any]]) -> Dict[str, Any]:
    """Aggregate the exact filtered record scope used by a paged list."""
    items = [record for record in records if isinstance(record, Mapping)]
    success_count = sum(1 for record in items if bool(record.get("success")))
    failure_count = len(items) - success_count
    elapsed_values: List[float] = []
    for record in items:
        try:
            value = float(record.get("elapsed_seconds") or 0)
        except (TypeError, ValueError):
            continue
        if value >= 0:
            elapsed_values.append(value)
    sample_count = len(items)
    return {
        "sample_count": sample_count,
        "success_count": success_count,
        "failure_count": failure_count,
        "success_rate": round(success_count / sample_count * 100, 2) if sample_count else None,
        "failure_rate": round(failure_count / sample_count * 100, 2) if sample_count else None,
        "average_elapsed_seconds": round(sum(elapsed_values) / len(elapsed_values), 3)
        if elapsed_values
        else None,
        "scope": "filtered",
    }


def composition_metadata(
    prompt: str,
    source: str,
    aspect_ratio: str,
    resolution: str,
    reference_count: int,
) -> Dict[str, Any]:
    """Classify a prompt for monitoring without retaining its raw text."""
    text = str(prompt or "").strip()
    lowered = text.lower()
    if "看看腿" in text or "look_legs" in lowered:
        strategy = "look_legs"
    elif "全身" in text or "full body" in lowered:
        strategy = "full_body"
    elif "半身" in text or "portrait" in lowered:
        strategy = "half_body"
    else:
        strategy = "selfie_default" if "selfie" in str(source or "").lower() else "custom"
    prompt_hash = hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:16] if text else ""
    return {
        "strategy": strategy,
        "prompt_hash": prompt_hash,
        "aspect_ratio": str(aspect_ratio or "自动"),
        "resolution": str(resolution or "1K"),
        "reference_image_count": max(0, int(reference_count or 0)),
    }
