"""Pure scheduling policies and windowed channel/model health statistics.

No I/O or wall-clock dependency when ``now`` is supplied: callers pass health
events (or pre-aggregated rows) and get deterministic target rankings.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Iterable, Mapping
from typing import Any, Dict, List, Optional, Tuple

SCHEDULE_STRATEGIES = (
    "manual",
    "composite",
    "speed",
    "stability",
    "random",
    "fixed",
)
_STRATEGY_ALIASES = {
    "sequence": "manual",
    "manual": "manual",
    "priority": "manual",
    "composite": "composite",
    "balanced": "composite",
    "speed": "speed",
    "latency": "speed",
    "stability": "stability",
    "stable": "stability",
    "reliability": "stability",
    "random": "random",
    "fixed": "fixed",
}

# Disjoint coarse buckets so moderation, bad parameters, auth and transport
# failures are never conflated. ``timeout`` is tracked both on its own and via
# ``network_or_timeout_errors`` when callers want one transport umbrella.
ERROR_GROUP_NAMES = (
    "safety",
    "param",
    "auth",
    "network",
    "timeout",
    "server",
    "rate_limit",
    "quota",
    "not_found",
    "other",
)

_CATEGORY_TO_GROUP = {
    "safety": "safety",
    "moderation": "safety",
    "content_policy": "safety",
    "content_moderation": "safety",
    "audit": "safety",
    "nsfw": "safety",
    "param": "param",
    "params": "param",
    "invalid_param": "param",
    "invalid_parameter": "param",
    "invalid_request": "param",
    "bad_request": "param",
    "schema": "param",
    "unsupported": "param",
    "validation": "param",
    "auth": "auth",
    "authentication": "auth",
    "unauthorized": "auth",
    "forbidden": "auth",
    "permission": "auth",
    "api_key": "auth",
    "network": "network",
    "connection": "network",
    "dns": "network",
    "proxy": "network",
    "tls": "network",
    "ssl": "network",
    "download": "network",
    "image_download": "network",
    "timeout": "timeout",
    "timeout_create": "timeout",
    "timeout_poll": "timeout",
    "global_timeout": "timeout",
    "local_timeout": "timeout",
    "upstream_timeout": "timeout",
    "server": "server",
    "server_error": "server",
    "upstream": "server",
    "rate_limit": "rate_limit",
    "ratelimit": "rate_limit",
    "throttle": "rate_limit",
    "throttled": "rate_limit",
    "quota": "quota",
    "balance": "quota",
    "insufficient_quota": "quota",
    "not_found": "not_found",
    "model_not_found": "not_found",
}

# Non-contact skips never reached the provider; they must not depress success
# rate or consecutive-failure streaks, but are surfaced as concurrency/cooldown
# pressure signals.
NON_CONTACT_CATEGORIES = frozenset({"cooldown", "model_concurrency"})
# Only channel/provider health failures advance the health failure streak;
# prompt-specific moderation/parameter rejections do not mean the channel is down.
HEALTH_FAILURE_GROUPS = frozenset(
    {"network", "timeout", "server", "rate_limit", "quota", "auth"}
)

DEFAULT_REFERENCE_SECONDS = 20.0
DEFAULT_PRIOR_STRENGTH = 5.0
PRIOR_SUCCESS_RATE = 0.8
MODEL_RECOMMENDATION_MIN_ATTEMPTS = 3


def normalize_schedule_strategy(strategy: Any, *, default: str = "composite") -> str:
    key = str(strategy or "").strip().lower().replace("-", "_")
    return _STRATEGY_ALIASES.get(key, default if default in SCHEDULE_STRATEGIES else "composite")


def target_identity(target: Any) -> Tuple[str, str, str, str]:
    """Return ``(channel, model, label, provider_type)`` for objects or dicts."""
    if isinstance(target, Mapping):
        channel = str(
            target.get("channel") or target.get("channel_name") or target.get("provider") or ""
        ).strip()
        model = str(target.get("model") or "").strip()
        label = str(target.get("label") or "").strip()
        provider = str(target.get("provider_type") or "").strip()
    else:
        channel = str(
            getattr(target, "channel_name", "")
            or getattr(target, "channel", "")
            or ""
        ).strip()
        model = str(getattr(target, "model", "") or "").strip()
        label = str(getattr(target, "label", "") or "").strip()
        provider = str(getattr(target, "provider_type", "") or "").strip()
    if label and "/" in label and (not channel or not model):
        label_channel, label_model = label.split("/", 1)
        channel = channel or label_channel.strip()
        model = model or label_model.strip()
    channel = channel or "未命名渠道"
    model = model or "未标识模型"
    label = label or f"{channel}/{model}"
    return channel, model, label, provider


def _identity_keys(channel: str, model: str, label: str) -> Tuple[str, ...]:
    keys = [key for key in (label, f"{channel}/{model}", f"{channel}:{model}") if key and not key.endswith("/未标识模型")]
    if model and model != "未标识模型":
        keys.append(model)
    return tuple(dict.fromkeys(keys))


def is_target_enabled(target: Any) -> bool:
    if isinstance(target, Mapping):
        value = target.get("enabled", True)
    else:
        value = getattr(target, "enabled", True)
    if isinstance(value, str):
        return value.strip().lower() not in {"false", "0", "off", "no", "disabled"}
    return bool(value)


def classify_error_group(
    category: Any,
    http_status: Any = None,
    error_text: Any = "",
) -> str:
    raw = str(category or "").strip().lower()
    if raw in _CATEGORY_TO_GROUP:
        return _CATEGORY_TO_GROUP[raw]
    try:
        status = int(http_status or 0)
    except (TypeError, ValueError):
        status = 0
    if status in (401, 403):
        return "auth"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limit"
    if status in (400, 422):
        return "param"
    if status in (408, 504):
        return "timeout"
    if status >= 500:
        return "server"
    text = str(error_text or "").lower()
    if text:
        if any(token in text for token in ("审核", "moderation", "safety", "content_policy", "unsafe")):
            return "safety"
        if any(token in text for token in ("api key", "unauthorized", "forbidden", "鉴权", "密钥")):
            return "auth"
        if "timeout" in text or "timed out" in text or "超时" in text:
            return "timeout"
        if any(token in text for token in ("connection", "network", "网络", "连接")):
            return "network"
        if any(token in text for token in ("param", "invalid", "参数")):
            return "param"
    return "other"


def percentile(sorted_values: List[float], percent: float) -> Optional[float]:
    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return round(sorted_values[0], 4)
    # Linear interpolation between closest ranks (inclusive method).
    position = (len(sorted_values) - 1) * percent
    lower = int(math.floor(position))
    upper = min(len(sorted_values) - 1, lower + 1)
    fraction = position - lower
    value = sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction
    return round(value, 4)


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _event_timestamp(event: Mapping[str, Any]) -> float:
    for key in ("timestamp", "created_ts", "updated_ts"):
        value = _safe_float(event.get(key), 0.0)
        if value > 0:
            return value
    return 0.0


def _event_elapsed(event: Mapping[str, Any]) -> Optional[float]:
    value = event.get("elapsed_seconds")
    if value is None:
        value = event.get("elapsed")
    number = _safe_float(value, -1.0)
    return number if number > 0 else None


def _is_non_contact_skip(event: Mapping[str, Any]) -> bool:
    category = str(event.get("error_category") or "").strip().lower()
    if category in NON_CONTACT_CATEGORIES:
        return True
    return bool(not event.get("success") and _safe_float(event.get("cooldown_remaining_seconds"), 0) > 0)


def _target_extra_value(target: Any, key: str) -> Any:
    extra = getattr(target, "extra", None)
    if isinstance(target, Mapping):
        if key in target:
            return target.get(key)
        extra = target.get("extra")
    if isinstance(extra, Mapping) and key in extra:
        return extra.get(key)
    return None


def _concurrency_limit_for_target(target: Any, stat_row: Optional[Mapping[str, Any]] = None) -> int:
    row = stat_row or {}
    for candidate in (
        row.get("concurrency_limit"),
        _target_extra_value(target, "channel_concurrency_limit"),
        _target_extra_value(target, "concurrency_limit"),
    ):
        if candidate is not None:
            limit = int(_safe_float(candidate, 0))
            if limit > 0:
                return limit
    return 0


def _concurrency_inflight(target: Any, stat_row: Optional[Mapping[str, Any]] = None, runtime_health: Any = None) -> int:
    row = stat_row or {}
    for candidate in (row.get("inflight"), row.get("active_requests"), row.get("active")):
        if candidate is not None:
            return max(0, int(_safe_float(candidate, 0)))
    for candidate in (_target_extra_value(target, "inflight"), _target_extra_value(target, "active_requests")):
        if candidate is not None:
            return max(0, int(_safe_float(candidate, 0)))
    channel, _, _, _ = target_identity(target)
    if isinstance(runtime_health, Mapping):
        health = runtime_health.get(channel)
        if isinstance(health, Mapping):
            for key in ("inflight", "active_requests", "active"):
                if health.get(key) is not None:
                    return max(0, int(_safe_float(health.get(key), 0)))
    return 0


def _empty_error_groups() -> Dict[str, int]:
    return {name: 0 for name in ERROR_GROUP_NAMES}


def _summarize_window(events: List[Tuple[float, bool, str, Optional[float]]], start: float, end: float) -> Dict[str, Any]:
    attempts = successes = 0
    success_elapsed: List[float] = []
    error_groups = _empty_error_groups()
    error_categories: Dict[str, int] = {}
    timeouts = 0
    last_success_ts = 0.0
    last_ts = 0.0
    last_success: Optional[bool] = None
    last_category = ""
    for timestamp, success, category, elapsed in events:
        if timestamp < start or timestamp >= end:
            continue
        attempts += 1
        if success:
            successes += 1
            if elapsed is not None:
                success_elapsed.append(elapsed)
        else:
            group = classify_error_group(category)
            error_groups[group] += 1
            key = category or "unknown"
            error_categories[key] = error_categories.get(key, 0) + 1
            if group == "timeout":
                timeouts += 1
        if timestamp >= last_ts:
            last_ts = timestamp
            last_success = success
            last_category = "" if success else (category or "unknown")
        if success and timestamp > last_success_ts:
            last_success_ts = timestamp
    success_elapsed.sort()
    count = len(success_elapsed)
    mean_elapsed = sum(success_elapsed) / count if count else None
    return {
        "attempts": attempts,
        "successes": successes,
        "failures": attempts - successes,
        "success_rate": round(successes / attempts, 4) if attempts else None,
        "success_average_elapsed_seconds": round(mean_elapsed, 4) if mean_elapsed is not None else None,
        "success_elapsed_mean": round(mean_elapsed, 4) if mean_elapsed is not None else None,
        "elapsed_samples": count,
        "p50": percentile(success_elapsed, 0.50),
        "p95": percentile(success_elapsed, 0.95),
        "p50_seconds": percentile(success_elapsed, 0.50),
        "p95_seconds": percentile(success_elapsed, 0.95),
        "elapsed_p50": percentile(success_elapsed, 0.50),
        "elapsed_p95": percentile(success_elapsed, 0.95),
        "timeout_count": timeouts,
        "timeout_rate": round(timeouts / attempts, 4) if attempts else None,
        "error_groups": error_groups,
        "error_categories": dict(sorted(error_categories.items())),
        "last_timestamp": last_ts,
        "last_success": last_success,
        "last_error_category": last_category,
        "last_success_timestamp": last_success_ts or None,
    }


def _sample_confidence(effective_samples: float, half_samples: float = 8.0) -> float:
    value = max(0.0, effective_samples)
    return round(value / (value + max(1.0, half_samples)), 4)


def _consecutive_failures(ordered: List[Tuple[float, bool, str, Optional[float]]], *, health_only: bool = False) -> int:
    streak = 0
    for _, success, category, _ in reversed(ordered):
        if success:
            break
        if health_only and classify_error_group(category) not in HEALTH_FAILURE_GROUPS:
            break
        streak += 1
    return streak


def build_target_schedule_stats(
    events: Iterable[Mapping[str, Any]],
    *,
    targets: Iterable[Any] = (),
    runtime_health: Optional[Mapping[str, Any]] = None,
    now: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """Aggregate health events into per-target scheduling rows keyed by label.

    Produces 1h and 24h success rates, successful-duration mean/P50/P95,
    timeout/concurrency pressure, separate error groups, consecutive failures,
    last-success timestamps and a 0..1 sample confidence score.
    """
    current = float(now if now is not None else time.time())
    by_identity: Dict[Tuple[str, str], Dict[str, Any]] = {}
    target_map: Dict[Tuple[str, str], Any] = {}

    for target in targets or ():
        channel, model, label, provider = target_identity(target)
        target_map[(channel, model)] = target
        by_identity.setdefault(
            (channel, model),
            {
                "channel": channel,
                "model": model,
                "label": label,
                "provider_type": provider,
                "raw": [],
                "non_contact": [],
                "enabled": is_target_enabled(target),
            },
        )

    for event in events or ():
        if not isinstance(event, Mapping):
            continue
        if str(event.get("media_type") or "image").strip().lower() != "image":
            continue
        timestamp = _event_timestamp(event)
        if timestamp <= 0 or timestamp > current + 3600:
            continue
        channel, model, label, provider = target_identity(event)
        key = (channel, model)
        bucket = by_identity.get(key)
        if bucket is None:
            bucket = {
                "channel": channel,
                "model": model,
                "label": label if model != "历史模型未标识" else f"{channel}/{model}",
                "provider_type": provider,
                "raw": [],
                "non_contact": [],
                "enabled": key in target_map and is_target_enabled(target_map[key]),
            }
            by_identity[key] = bucket
        category = str(event.get("error_category") or "").strip().lower()
        success = bool(event.get("success"))
        elapsed = _event_elapsed(event)
        if _is_non_contact_skip(event):
            bucket["non_contact"].append((timestamp, category or "unknown"))
        else:
            bucket["raw"].append((timestamp, success, category, elapsed))

    health = runtime_health if isinstance(runtime_health, Mapping) else {}
    result: Dict[str, Dict[str, Any]] = {}
    for key, bucket in by_identity.items():
        channel, model = key
        label = bucket["label"]
        ordered = sorted(bucket["raw"], key=lambda item: item[0])
        non_contact = sorted(bucket["non_contact"], key=lambda item: item[0])
        w1h = _summarize_window(ordered, current - 3600, current + 1)
        w24h = _summarize_window(ordered, current - 86400, current + 1)
        all_time = _summarize_window(ordered, float("-inf"), current + 1)

        n_1h = w1h["attempts"]
        n_24h = w24h["attempts"]
        # 1h samples weigh fully; older 24h samples weigh half.
        effective_samples = n_1h + max(0, n_24h - n_1h) * 0.5
        confidence = _sample_confidence(effective_samples)
        if effective_samples <= 0:
            sample_level = "none"
        elif n_24h < MODEL_RECOMMENDATION_MIN_ATTEMPTS:
            sample_level = "low"
        elif effective_samples < 10:
            sample_level = "medium"
        else:
            sample_level = "high"

        target = target_map.get(key)
        target_health = health.get(channel)
        if not isinstance(target_health, Mapping):
            target_health = {}
        cooldown_until = max(
            _safe_float(target_health.get("cooldown_until"), 0.0),
            current + max(0.0, _safe_float(target_health.get("cooldown_remaining_seconds"), 0.0)),
        )
        cooling_down = bool(target_health.get("cooling_down")) or cooldown_until > current
        inflight = _concurrency_inflight(target, None, health)
        limit = _concurrency_limit_for_target(target)

        concurrency_rejects_1h = sum(
            1 for ts, cat in non_contact if ts >= current - 3600 and cat == "model_concurrency"
        )
        concurrency_rejects_24h = sum(
            1 for ts, cat in non_contact if ts >= current - 86400 and cat == "model_concurrency"
        )
        cooldown_skips_24h = sum(
            1 for ts, cat in non_contact if ts >= current - 86400 and cat == "cooldown"
        )

        groups = w24h["error_groups"]
        last_success_ts = w24h["last_success_timestamp"] or all_time["last_success_timestamp"]
        seconds_since_success = max(0.0, current - last_success_ts) if last_success_ts else None

        row = {
            "channel": channel,
            "model": model,
            "label": label,
            "provider_type": bucket["provider_type"],
            "enabled": bool(bucket["enabled"]),
            "configured": key in target_map,
            "attempts": all_time["attempts"],
            "successes": all_time["successes"],
            "failures": all_time["failures"],
            "success_rate": all_time["success_rate"] if all_time["success_rate"] is not None else 0.0,
            "attempts_1h": n_1h,
            "successes_1h": w1h["successes"],
            "success_rate_1h": w1h["success_rate"],
            "attempts_24h": n_24h,
            "successes_24h": w24h["successes"],
            "success_rate_24h": w24h["success_rate"],
            "success_average_elapsed_seconds": w24h["success_average_elapsed_seconds"]
            if w24h["success_average_elapsed_seconds"] is not None
            else all_time["success_average_elapsed_seconds"],
            "success_elapsed_mean": w24h["success_elapsed_mean"]
            if w24h["success_elapsed_mean"] is not None
            else all_time["success_elapsed_mean"],
            "average_elapsed_seconds": round(
                w24h["success_average_elapsed_seconds"], 2
            ) if w24h["success_average_elapsed_seconds"] is not None else (
                round(all_time["success_average_elapsed_seconds"], 2)
                if all_time["success_average_elapsed_seconds"] is not None
                else 0.0
            ),
            "elapsed_samples": w24h["elapsed_samples"] or all_time["elapsed_samples"],
            "p50": w24h["p50"] if w24h["p50"] is not None else all_time["p50"],
            "p95": w24h["p95"] if w24h["p95"] is not None else all_time["p95"],
            "p50_seconds": w24h["p50_seconds"] if w24h["p50_seconds"] is not None else all_time["p50_seconds"],
            "p95_seconds": w24h["p95_seconds"] if w24h["p95_seconds"] is not None else all_time["p95_seconds"],
            "elapsed_p50": w24h["p50"] if w24h["p50"] is not None else all_time["p50"],
            "elapsed_p95": w24h["p95"] if w24h["p95"] is not None else all_time["p95"],
            "windows": {"1h": w1h, "24h": w24h},
            "timeout_count": w24h["timeout_count"],
            "timeout_count_1h": w1h["timeout_count"],
            "timeout_rate": w24h["timeout_rate"] if w24h["timeout_rate"] is not None else 0.0,
            "timeout_rate_1h": w1h["timeout_rate"],
            "concurrency_rejects_1h": concurrency_rejects_1h,
            "concurrency_rejects_24h": concurrency_rejects_24h,
            "cooldown_skips_24h": cooldown_skips_24h,
            "inflight": inflight,
            "concurrency_limit": limit,
            "concurrency_saturated": bool(limit > 0 and inflight >= limit),
            "consecutive_failures": _consecutive_failures(ordered),
            "provider_consecutive_failures": _consecutive_failures(ordered, health_only=True),
            "error_categories": w24h["error_categories"],
            "error_groups": groups,
            "safety_errors": groups["safety"],
            "param_errors": groups["param"],
            "auth_errors": groups["auth"],
            "network_errors": groups["network"],
            "network_or_timeout_errors": groups["network"] + groups["timeout"],
            "cooling_down": cooling_down,
            "cooldown_remaining_seconds": max(0, int(round(cooldown_until - current))) if cooling_down else 0,
            "last_timestamp": w24h["last_timestamp"] or all_time["last_timestamp"],
            "last_success": w24h["last_success"] if w24h["last_success"] is not None else all_time["last_success"],
            "last_success_timestamp": last_success_ts,
            "last_success_at": last_success_ts,
            "seconds_since_last_success": seconds_since_success,
            "last_error_category": w24h["last_error_category"] or all_time["last_error_category"],
            "sample_confidence": confidence,
            "effective_samples": round(effective_samples, 2),
            "sample_level": sample_level,
            "sample_sufficient": n_24h >= MODEL_RECOMMENDATION_MIN_ATTEMPTS,
        }
        result[label] = row
    return result


def composite_score_value(
    success_rate: Any,
    average_elapsed_seconds: Any,
    attempts: Any,
    *,
    reference_seconds: float = DEFAULT_REFERENCE_SECONDS,
    shrink_samples: int = 10,
    elapsed_samples: Optional[Any] = None,
) -> float:
    """Legacy 70% reliability / 30% speed blend with fixed speed semantics.

    - Missing/non-positive elapsed gets a neutral 0.5 speed score (not 1.0),
      and low elapsed coverage shrinks speed toward neutral as well.
    - Speed uses ``1 / (1 + elapsed/reference)`` so 5s and 19s differ and
      every strictly smaller positive latency scores strictly higher.
    """
    try:
        rate = max(0.0, min(1.0, float(success_rate if success_rate is not None else 0.0)))
    except (TypeError, ValueError, OverflowError):
        rate = 0.0
    reference = max(1.0, _safe_float(reference_seconds, DEFAULT_REFERENCE_SECONDS))
    elapsed = _safe_float(average_elapsed_seconds, 0.0) if average_elapsed_seconds is not None else 0.0
    if elapsed <= 0:
        speed = 0.5
    else:
        speed = 1.0 / (1.0 + elapsed / reference)
    if elapsed_samples is not None:
        valid = max(0.0, _safe_float(elapsed_samples, 0.0))
        try:
            total = max(0, int(attempts or 0))
        except (TypeError, ValueError):
            total = 0
        coverage = min(1.0, valid / total) if total > 0 else 0.0
        speed = speed * coverage + 0.5 * (1.0 - coverage)
    base = rate * 0.7 + speed * 0.3
    samples = max(0, int(_safe_float(attempts, 0)))
    weight = min(1.0, samples / float(max(1, int(shrink_samples or 10))))
    return round(base * weight + 0.5 * (1.0 - weight), 4)


def _bayesian_rate(successes: float, attempts: float, prior_strength: float = DEFAULT_PRIOR_STRENGTH) -> float:
    if attempts <= 0:
        return PRIOR_SUCCESS_RATE
    return (successes + prior_strength * PRIOR_SUCCESS_RATE) / (attempts + prior_strength)


def _row_metric_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Normalize pre-aggregated status rows or schedule stats rows."""
    windows = row.get("windows") if isinstance(row.get("windows"), Mapping) else {}
    w1h = windows.get("1h") if isinstance(windows.get("1h"), Mapping) else {}
    w24h = windows.get("24h") if isinstance(windows.get("24h"), Mapping) else {}

    def pick(*values: Any) -> Any:
        for value in values:
            if value is not None:
                return value
        return None

    attempts_24h = int(_safe_float(pick(row.get("attempts_24h"), w24h.get("attempts"), row.get("attempts")), 0))
    successes_24h = int(
        _safe_float(
            pick(
                row.get("successes_24h"),
                w24h.get("successes"),
                round(_safe_float(row.get("success_rate"), 0.0) * attempts_24h) if attempts_24h else None,
            ),
            0,
        )
    )
    attempts_1h = int(_safe_float(pick(row.get("attempts_1h"), w1h.get("attempts")), 0))
    successes_1h = int(
        _safe_float(
            pick(
                row.get("successes_1h"),
                w1h.get("successes"),
                round(_safe_float(row.get("success_rate_1h"), 0.0) * attempts_1h) if attempts_1h else None,
            ),
            0,
        )
    )
    rate_24h = pick(row.get("success_rate_24h"), w24h.get("success_rate"))
    if rate_24h is None:
        rate_24h = successes_24h / attempts_24h if attempts_24h else None
    rate_1h = pick(row.get("success_rate_1h"), w1h.get("success_rate"))
    if rate_1h is None:
        rate_1h = successes_1h / attempts_1h if attempts_1h else None

    mean_elapsed = pick(
        row.get("success_average_elapsed_seconds"),
        row.get("success_elapsed_mean"),
        w24h.get("success_average_elapsed_seconds"),
        row.get("average_elapsed_seconds"),
    )
    mean_elapsed_val = _safe_float(mean_elapsed, 0.0) if mean_elapsed is not None else 0.0
    p50 = pick(row.get("p50_seconds"), row.get("elapsed_p50"), row.get("p50"), w24h.get("p50"))
    p95 = pick(row.get("p95_seconds"), row.get("elapsed_p95"), row.get("p95"), w24h.get("p95"))
    elapsed_samples = int(
        _safe_float(
            pick(row.get("elapsed_samples"), successes_24h if mean_elapsed_val > 0 else 0),
            0,
        )
    )
    groups = row.get("error_groups") if isinstance(row.get("error_groups"), Mapping) else {}
    if not groups and isinstance(row.get("error_categories"), Mapping):
        groups = _empty_error_groups()
        for cat, count in row["error_categories"].items():
            group = classify_error_group(cat)
            groups[group] = groups.get(group, 0) + int(_safe_float(count, 0))

    def group_count(name: str) -> int:
        return max(0, int(_safe_float(groups.get(name), 0)))

    timeout_count = max(
        0,
        int(
            _safe_float(
                pick(row.get("timeout_count"), w24h.get("timeout_count"), group_count("timeout")),
                group_count("timeout"),
            )
        ),
    )
    last_success_ts = _safe_float(
        pick(row.get("last_success_timestamp"), row.get("last_success_at")), 0.0
    )
    return {
        "channel": str(row.get("channel") or ""),
        "model": str(row.get("model") or ""),
        "label": str(row.get("label") or ""),
        "attempts_1h": attempts_1h,
        "successes_1h": successes_1h,
        "rate_1h": float(rate_1h) if rate_1h is not None else None,
        "attempts_24h": attempts_24h,
        "successes_24h": successes_24h,
        "rate_24h": float(rate_24h) if rate_24h is not None else None,
        "mean_elapsed": mean_elapsed_val if mean_elapsed_val > 0 else None,
        "p50": _safe_float(p50, 0.0) if p50 is not None else None,
        "p95": _safe_float(p95, 0.0) if p95 is not None else None,
        "elapsed_samples": max(0, elapsed_samples),
        "timeout_rate_24h": (timeout_count / attempts_24h) if attempts_24h else 0.0,
        "consecutive_failures": max(0, int(_safe_float(row.get("consecutive_failures"), 0))),
        "provider_consecutive_failures": max(
            0,
            int(
                _safe_float(
                    row.get("provider_consecutive_failures"),
                    row.get("consecutive_failures") if not (group_count("safety") or group_count("param")) else 0,
                )
            ),
        ),
        "safety_errors": group_count("safety"),
        "param_errors": group_count("param"),
        "auth_errors": group_count("auth"),
        "network_errors": group_count("network") + group_count("timeout"),
        "cooling_down": bool(row.get("cooling_down")) or _safe_float(row.get("cooldown_remaining_seconds"), 0) > 0,
        "last_success_timestamp": last_success_ts,
        "seconds_since_last_success": _safe_float(row.get("seconds_since_last_success"), 0.0)
        if row.get("seconds_since_last_success") is not None
        else None,
        "sample_confidence": _safe_float(row.get("sample_confidence"), -1.0),
        "inflight": max(0, int(_safe_float(row.get("inflight"), 0))),
        "concurrency_limit": max(0, int(_safe_float(row.get("concurrency_limit"), 0))),
        "concurrency_saturated": bool(row.get("concurrency_saturated")),
        "concurrency_rejects_24h": max(0, int(_safe_float(row.get("concurrency_rejects_24h"), 0))),
    }


def _collect_stats_rows(stats: Any, targets: List[Any], now: float) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """Return ``({identity_key: row}, priority_labels)`` from flexible stats input."""
    priority_labels: List[str] = []
    raw_map: Dict[str, Mapping[str, Any]] = {}
    if isinstance(stats, Mapping):
        for key in ("model_priority", "priority"):
            if isinstance(stats.get(key), (list, tuple)):
                priority_labels = [str(item).strip() for item in stats.get(key) or () if str(item).strip()]
                break
        source = None
        for candidate in ("targets", "rows", "models", "stats"):
            if candidate in stats and isinstance(stats.get(candidate), (Mapping, list, tuple)):
                source = stats.get(candidate)
                break
        if source is None:
            source = stats
        if isinstance(source, Mapping):
            for key, value in source.items():
                if isinstance(value, Mapping) and not str(key).startswith("_"):
                    row = dict(value)
                    row.setdefault("label", str(key))
                    raw_map[str(key)] = row
        elif isinstance(source, (list, tuple)):
            for item in source:
                if isinstance(item, Mapping):
                    _, _, label, _ = target_identity(item)
                    raw_map[label] = dict(item)
    elif isinstance(stats, Iterable) and not isinstance(stats, (str, bytes)):
        items = [item for item in stats if isinstance(item, Mapping)]
        if items and all("timestamp" in item or "time" in item for item in items) and any(
            "channel" in item for item in items
        ):
            aggregated = build_target_schedule_stats(items, targets=targets, now=now)
            for label, row in aggregated.items():
                raw_map[label] = row
        else:
            for item in items:
                _, _, label, _ = target_identity(item)
                raw_map[label] = dict(item)

    by_key: Dict[str, Dict[str, Any]] = {}
    model_counts: Dict[str, int] = {}
    for row in raw_map.values():
        channel, model, label, _ = target_identity(row)
        for key in (label, f"{channel}/{model}", f"{channel}:{model}"):
            if channel and channel != "未命名渠道":
                by_key[key] = row
        if model and model != "未标识模型":
            model_counts[model] = model_counts.get(model, 0) + 1
    for row in raw_map.values():
        channel, model, _, _ = target_identity(row)
        if model and model_counts.get(model) == 1 and channel == "未命名渠道":
            by_key[model] = row
        elif model and model_counts.get(model) == 1 and model not in by_key:
            by_key[model] = row
    return by_key, priority_labels


def _lookup_stat_row(target: Any, stats_by_key: Mapping[str, Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    channel, model, label, _ = target_identity(target)
    for key in (label, f"{channel}/{model}", f"{channel}:{model}", model):
        if key in stats_by_key:
            return stats_by_key[key]
    return None


def _pool_reference_latency(
    target_rows: List[Tuple[Any, Dict[str, Any]]], default: float = DEFAULT_REFERENCE_SECONDS
) -> float:
    known: List[float] = []
    for _, row in target_rows:
        if row["mean_elapsed"] is not None and row["elapsed_samples"] >= MODEL_RECOMMENDATION_MIN_ATTEMPTS:
            known.append(float(row["mean_elapsed"]))
    if not known:
        for _, row in target_rows:
            if row["mean_elapsed"] is not None:
                known.append(float(row["mean_elapsed"]))
    if not known:
        return default
    known.sort()
    median = known[len(known) // 2] if len(known) % 2 else (known[len(known) // 2 - 1] + known[len(known) // 2]) / 2
    return max(1.0, median)


def _effective_latency_seconds(row: Mapping[str, Any], prior_latency: float, prior_strength: float = 10.0) -> float:
    """Shrink mean latency toward pool prior using only valid duration samples."""
    samples = max(0.0, float(row["elapsed_samples"]))
    mean = row["mean_elapsed"]
    if mean is None or mean <= 0 or samples <= 0:
        # Missing duration: fall back to reference-neutral prior, never 0s.
        return prior_latency
    return (float(mean) * samples + prior_latency * prior_strength) / (samples + prior_strength)


def _recency_factor(row: Mapping[str, Any], now: float) -> float:
    """Freshness multiplier (0.75..1.05) from last success age; never rewards no-success."""
    ts = row.get("last_success_timestamp") or 0.0
    if ts <= 0:
        return 0.75
    age = max(0.0, now - ts)
    if age <= 3600:
        return 1.05
    if age <= 86400:
        return 1.0
    if age <= 3 * 86400:
        return 0.92
    return 0.8


def _penalty_score_parts(
    row: Mapping[str, Any], prior_latency: float
) -> Tuple[float, float, float]:
    """Return ``(composite_legacy_score, speed_score, stability_score)`` in 0..1."""
    n24, s24 = row["attempts_24h"], row["successes_24h"]
    n1, s1 = row["attempts_1h"], row["successes_1h"]
    rate24 = _bayesian_rate(s24, n24)
    if n1 > 0:
        rate1 = _bayesian_rate(s1, n1)
        reliability = 0.65 * rate1 + 0.35 * rate24
    else:
        reliability = rate24

    # Legacy-compatible composite score (un-shrunk reliability used by callers
    # that already pass composite_score; here computed with fixed speed).
    raw_rate = row["rate_24h"] if row["rate_24h"] is not None else 0.0
    legacy_speed_latency = row["mean_elapsed"] if row["mean_elapsed"] is not None else None
    legacy_composite = composite_score_value(
        raw_rate,
        legacy_speed_latency,
        n24,
        reference_seconds=max(1.0, prior_latency * 2.5),
    )

    effective_latency = _effective_latency_seconds(row, prior_latency)
    # Include P50/P95 tail when present so jittery P95 is mildly penalized.
    tail = 0.0
    if row["p95"] is not None and row["p50"] is not None:
        tail = max(0.0, min(1.0, row["p95"] - row["p50"]) / max(1.0, row["p50"])) * 0.1
    latency_factor = (effective_latency * (1.0 + tail)) / prior_latency
    speed_score = 1.0 / (1.0 + latency_factor)

    streak = min(10, max(0, row["provider_consecutive_failures"]))
    streak_penalty = min(0.45, streak * 0.09)
    timeout_penalty = min(0.2, row["timeout_rate_24h"] * 0.3)
    # Auth failures indicate broken credentials; param/safety errors are mostly
    # prompt-side and do not depress channel-health streaks.
    auth_rate = row["auth_errors"] / max(1, n24)
    stability_score = max(
        0.0,
        min(1.0, reliability - streak_penalty * 0.7 - timeout_penalty - min(0.35, auth_rate * 1.5)),
    )
    return legacy_composite, max(0.0, min(1.0, speed_score)), stability_score


def rank_targets(
    targets: Iterable[Any],
    stats: Any,
    strategy: str = "composite",
    now: Optional[float] = None,
    *,
    fixed_model: str = "",
    priority: Optional[Iterable[str]] = None,
    seed: Any = None,
) -> List[Any]:
    """Pure target ordering for ``manual``/``composite``/``speed``/``stability``/``random``/``fixed``.

    - Never mutates ``targets`` or ``stats``; returns the original target items.
    - Enabled targets always precede disabled ones (except explicit fixed pin on a
      disabled target is still kept below enabled unless nothing is enabled).
    - ``manual`` (and alias ``sequence``) preserves configured priority or the
      given input order. ``fixed`` puts the fixed model (or first target) first
      and keeps the rest as ordered fallbacks.
    - ``random`` is deterministic for a fixed ``now``/``seed`` so the function
      stays pure while spreading traffic across calls over time.
    - No-sample / cold-start / low-sample targets shrink toward neutral priors
      instead of getting a free perfect-speed or perfect-success score.
    """
    items = list(targets or [])
    current = float(now if now is not None else time.time())
    mode = normalize_schedule_strategy(strategy)
    stats_by_key, embedded_priority = _collect_stats_rows(stats, items, current)
    priority_list = (
        [str(p or "").strip() for p in priority if str(p or "").strip()]
        if priority is not None
        else embedded_priority
    )

    indexed = list(enumerate(items))
    target_rows = []
    for index, target in indexed:
        raw_row = _lookup_stat_row(target, stats_by_key)
        row = _row_metric_row(raw_row) if raw_row is not None else _row_metric_row({})
        target_rows.append((index, target, row))

    def priority_position(target: Any) -> int:
        channel, model, label, _ = target_identity(target)
        if not priority_list:
            return len(priority_list)
        for pos, key in enumerate(priority_list):
            if key in {label, f"{channel}/{model}", f"{channel}:{model}"}:
                return pos
        for pos, key in enumerate(priority_list):
            if model and key == model:
                return pos
        return len(priority_list)

    if mode == "manual":
        return [
            target
            for _, target, _ in sorted(
                target_rows,
                key=lambda item: (
                    not is_target_enabled(item[1]),
                    priority_position(item[1]) if priority_list else item[0],
                    item[0] if priority_list else 0,
                ),
            )
        ]

    if mode == "fixed":
        requested = str(fixed_model or "").strip()

        def matches_fixed(target: Any) -> bool:
            channel, model, label, _ = target_identity(target)
            if requested:
                return requested in {label, model, f"{channel}:{model}"}
            if is_target_enabled(target):
                # Default fixed target: first in manual priority, else first enabled input.
                return False
            return False

        if requested:
            matched = [target for target in items if matches_fixed(target)]
            rest = rank_targets(
                [t for t in items if t not in matched], stats, "manual", current, priority=priority_list or None
            )
            return matched[:1] + rest
        manual_order = rank_targets(items, stats, "manual", current, priority=priority_list or None)
        return manual_order[:1] + manual_order[1:]

    prior_latency = _pool_reference_latency([(t, r) for _, t, r in target_rows])

    if mode == "random":
        # Deterministic shuffle keyed by now (or explicit seed) and target identity.
        material = f"{int(seed) if seed is not None else int(current)}"
        decorated: List[Tuple[int, int, Any]] = []
        for index, target, _ in target_rows:
            _, _, label, _ = target_identity(target)
            rng = random.Random(f"{material}:{label}:{index}")
            decorated.append((0 if is_target_enabled(target) else 1, rng.getrandbits(64), target))
        decorated.sort(key=lambda item: (item[0], item[1]))
        return [item[2] for item in decorated]

    scored: List[Tuple[Tuple[Any, ...], Any]] = []
    for index, target, row in target_rows:
        legacy_composite, speed_score, stability_score = _penalty_score_parts(row, prior_latency)
        n24 = row["attempts_24h"]
        confidence = (
            row["sample_confidence"]
            if row["sample_confidence"] >= 0
            else _sample_confidence(n24 * 0.5 + row["attempts_1h"] * 0.5)
        )
        # Recency/success freshness only applies once the channel has succeeded.
        recency = _recency_factor(row, current)
        inflight = row["inflight"]
        limit = row["concurrency_limit"]
        saturated = bool(row["concurrency_saturated"] or (limit > 0 and inflight >= limit))
        congestion_ratio = (inflight / limit) if limit > 0 else min(1.0, inflight / 5.0)

        if mode == "speed":
            # Latency is already Bayesian-shrunk toward the pool prior, so 1-2
            # very fast samples cannot dominate. Missing duration gets a slow
            # reference penalty and loses ties against known durations.
            missing_latency = False
            if row["mean_elapsed"] is None or row["elapsed_samples"] <= 0:
                missing_latency = True
            score = (
                speed_score * 0.85
                + stability_score * 0.15
                - (1.0 - confidence) * 0.06
            ) * recency
            if missing_latency:
                score -= 0.03
        elif mode == "stability":
            # Bayesian reliability already shrinks toward PRIOR_SUCCESS_RATE;
            # shrink toward neutral prior reliability (not 0.5 constant).
            score = (stability_score * (0.35 + 0.65 * confidence) + 0.5 * (0.65 * (1.0 - confidence))) * recency
        else:  # composite
            # Keep existing default composite ordering semantics: use legacy
            # composite score (with fixed speed/missing-latency handling) and
            # mild congestion adjustment only for clear pressure signals.
            base = row_raw_composite(stats_by_key, target)
            if base is None:
                base = composite_score_value(
                    row["rate_24h"] if row["rate_24h"] is not None else 0.0,
                    row["mean_elapsed"],
                    n24,
                    reference_seconds=DEFAULT_REFERENCE_SECONDS,
                )
            score = float(base)
            if saturated:
                score -= 0.08
            elif congestion_ratio > 0.5:
                score -= (congestion_ratio - 0.5) * 0.06

        if saturated and mode in {"speed", "stability"}:
            score -= 0.12
        elif congestion_ratio > 0.5 and mode in {"speed", "stability"}:
            score -= (congestion_ratio - 0.5) * 0.1
        if row["cooling_down"]:
            score -= 0.5
        # Permanent credential failure on last event with no later success: demote
        # in auto policies (still returned as last-resort fallback).
        if row["last_success_timestamp"] == 0.0 and row["auth_errors"] > 0 and n24 >= MODEL_RECOMMENDATION_MIN_ATTEMPTS:
            score -= 0.25

        channel, model, label, _ = target_identity(target)
        missing_latency_rank = (
            1
            if mode == "speed" and (row["mean_elapsed"] is None or row["elapsed_samples"] <= 0)
            else 0
        )
        scored.append(
            (
                (
                    0 if is_target_enabled(target) else 1,
                    round(-score, 4),
                    missing_latency_rank,
                    priority_position(target),
                    index,
                ),
                target,
            )
        )
    scored.sort(key=lambda item: item[0])
    return [item[1] for item in scored]


def row_raw_composite(stats_by_key: Mapping[str, Dict[str, Any]], target: Any) -> Optional[float]:
    row = _lookup_stat_row(target, stats_by_key)
    if not row:
        return None
    value = row.get("composite_score")
    if value is None:
        return None
    return _safe_float(value, 0.0)


def rank_status_rows(
    rows: Iterable[Mapping[str, Any]],
    strategy: str = "composite",
    now: Optional[float] = None,
    *,
    priority: Optional[Iterable[str]] = None,
) -> List[Dict[str, Any]]:
    """Order health/status rows with enabled-first ordering.

    Accepts rows produced by ``build_model_status`` or ``build_target_schedule_stats``.
    ``composite`` keeps legacy status-list ordering (enabled first, composite score
    desc, configured priority index, channel/model).
    """
    items = [dict(row) for row in rows or () if isinstance(row, Mapping)]
    mode = normalize_schedule_strategy(strategy)
    current = float(now if now is not None else time.time())
    priority_keys = [str(key or "").strip() for key in (priority or ()) if str(key or "").strip()]
    if not priority_keys and mode == "composite":
        priority_keys = None

    def is_enabled_row(row: Mapping[str, Any]) -> bool:
        if "enabled" in row:
            return is_target_enabled(row)
        if "configured" in row:
            return bool(row.get("configured"))
        return True

    def priority_index(row: Mapping[str, Any]) -> int:
        channel, model, label, _ = target_identity(row)
        if priority_keys:
            for index, key in enumerate(priority_keys):
                if key in {label, f"{channel}/{model}", f"{channel}:{model}", model}:
                    return index
            return len(priority_keys)
        raw_index = row.get("priority_index")
        if raw_index is not None:
            return int(_safe_float(raw_index, 0))
        return 0

    if mode == "manual":
        indexed = list(enumerate(items))
        indexed.sort(
            key=lambda pair: (
                not is_enabled_row(pair[1]),
                priority_index(pair[1]) if priority_keys else 0,
                pair[0],
            )
        )
        return [pair[1] for pair in indexed]

    if mode == "fixed":
        return rank_status_rows(items, "manual", current, priority=priority_keys)

    order: Dict[int, int] = {}
    for pos, ranked in enumerate(
        rank_targets(items, items, mode, current, priority=priority_keys)
    ):
        order[id(ranked)] = pos
    indexed_items = list(enumerate(items))
    indexed_items.sort(key=lambda pair: order.get(id(pair[1]), len(items) + pair[0]))
    return [pair[1] for pair in indexed_items]
