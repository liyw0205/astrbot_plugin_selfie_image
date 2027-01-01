"""Generation statistics service extracted from GenerationStoreMixin.

Owns window handling, durable-vs-retained source selection, alert/cache inputs and
summary metadata. ``generation_store.get_generation_metrics`` delegates here while
keeping its public signature unchanged.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any, Dict, Optional

from .generation_records import _record_timestamp, build_generation_metrics


def build_metrics_payload(store: Any, *, window_seconds: Optional[int] = None) -> Dict[str, Any]:
    """Assemble the dashboard metrics payload from durable or retained records."""
    now = time.time()
    if window_seconds is not None:
        try:
            window_seconds = max(1, int(window_seconds))
        except (TypeError, ValueError):
            window_seconds = None
    database_getter = getattr(store, "_record_database", None)
    database = database_getter() if callable(database_getter) else None
    raw_config = getattr(store, "raw_config", {})
    monitoring = raw_config.get("monitoring") if isinstance(raw_config, Mapping) else {}
    alerts = monitoring.get("generation_alerts") if isinstance(monitoring, Mapping) else None
    alert_settings = alerts if isinstance(alerts, Mapping) else None
    get_cache_metrics = getattr(store, "get_cache_metrics", None)
    cache_metrics = get_cache_metrics() if callable(get_cache_metrics) else None

    records: list[Dict[str, Any]] = []
    if database is not None and hasattr(database, "cached_generation_metrics"):
        metrics = database.cached_generation_metrics(
            window_seconds=window_seconds,
            now=None if window_seconds is not None else now,
            alert_settings=alert_settings,
            cache_metrics=cache_metrics,
        )
        with database._lock, database._connection() as connection:
            scope = connection.execute(
                "SELECT COUNT(*) AS total, MIN(NULLIF(timestamp, 0)) AS started "
                "FROM generation_metric_records"
            ).fetchone()
        total = int(scope["total"])
        started = float(scope["started"] or 0)
        retained = database.count_records(since=now - window_seconds if window_seconds is not None else 0)
        total_retained = database.count_records()
    else:
        if database is not None:
            history, total, started = database.load_metric_records(window_seconds=window_seconds, now=now)
        else:
            with store._records_lock:
                records = [dict(item) for item in store._records if isinstance(item, dict)]
            history = records
            total = len(records)
            started = min((_record_timestamp(record) for record in records), default=0)
        metrics = build_generation_metrics(
            history,
            window_seconds=window_seconds,
            now=now,
            alert_settings=alert_settings,
            cache_metrics=cache_metrics,
        )
        cutoff = now - max(1, int(window_seconds)) if window_seconds is not None else 0
        retained = (
            database.count_records(since=cutoff) if database is not None
            else sum(1 for record in records if window_seconds is None or _record_timestamp(record) >= cutoff)
        )
        total_retained = database.count_records() if database is not None else len(records)

    metrics.update({
        "records": metrics["quality"]["records"],
        "total_records": total,
        "statistics_scope": "cumulative" if database is not None else "retained",
        "statistics_started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)) if started > 0 else "",
        "retained_records": retained,
        "total_retained_records": total_retained,
    })
    return metrics
