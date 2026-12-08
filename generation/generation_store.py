"""Generation record persistence, cache management, and channel health."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import math
import os
import re
import shutil
import stat
import threading
import time
from collections.abc import Mapping
from contextlib import ExitStack
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..core.async_compat import to_thread_complete

from .generation_records import (
    _record_timestamp,
    build_generation_metrics,
    build_model_status,
    composition_metadata,
    enrich_record_for_web,
)
from .record_database import RecordDatabase, RecordStorageUnavailableError
from .record_cache import estimated_size
from .record_metrics import CacheMetrics, RecordCommitMetrics
from .prompt_lookup import PromptLookupMixin, image_fingerprint, prompt_selection_snapshot
from .storage_consistency import inspect_storage_consistency
from ..core.providers import ImageReference
from ..core.utils import (
    collect_cache_cleanup_candidates,
    collect_record_cache_paths,
    collect_unreferenced_record_cache_paths,
    compact_generation_record,
    detect_mime_by_bytes,
    ext_from_mime,
    group_cache_cleanup_candidates,
    load_json_file,
    looks_like_image_bytes,
    normalize_cache_path,
    redact_generation_record,
    redact_sensitive_text,
    redact_sensitive_data,
    resolve_cache_path,
    safe_delete_relative_files,
    save_image_bytes,
    save_json_file,
    split_generation_record_images,
    summarize_record_for_list,
    bytes_to_data_url,
)

RECORD_KEEP_LIMIT = 1000
RECORD_SUMMARY_CACHE_LIMIT = 64
RECORD_SUMMARY_CACHE_BYTES = 512 * 1024
RECORD_LIST_FIELDS = tuple(summarize_record_for_list({}))
# A request image is written to the shared cache before its generation record
# exists, so it is an unreferenced orphan until that record is committed.  The
# reservation journal keeps those files protected across concurrent cleanups
# and restarts; entries older than this are dropped so a crashed request cannot
# pin cache files forever.
INFLIGHT_MEDIA_TTL_SECONDS = 24 * 3600
INFLIGHT_MEDIA_JOURNAL_FILENAME = "pending_request_media.json"
CHANNEL_COOLDOWN_FAILURE_THRESHOLD = 3
CHANNEL_COOLDOWN_SECONDS = 60
CHANNEL_COOLDOWN_ERROR_CATEGORIES = {
    "auth",
    "quota",
    "rate_limit",
    "network",
    "server",
    "timeout",
    "timeout_create",
    "timeout_poll",
}
CHANNEL_HEALTH_HISTORY_LIMIT = 5000


class GenerationStoreMixin(PromptLookupMixin):
    def list_asset_collections(self) -> List[Dict[str, Any]]:
        store = getattr(self, "asset_collections", None)
        return store.list() if store is not None else []

    def get_asset_collection(self, collection_id: str) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        if store is None:
            raise ValueError("资产集合存储不可用")
        item = store.get(collection_id)
        known = {
            str(row.get("id") or "").strip()
            for row in (self.get_recent_records(summary=True) if callable(getattr(self, "get_recent_records", None)) else [])
            if isinstance(row, Mapping) and str(row.get("id") or "").strip()
        }
        ids = [str(value).strip() for value in (item.get("record_ids") or []) if str(value).strip()]
        item["available_record_ids"] = [value for value in ids if value in known]
        item["missing_record_ids"] = [value for value in ids if value not in known]
        item["missing_count"] = len(item["missing_record_ids"])
        return item

    def create_asset_collection(self, name: str, payload: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        if store is None:
            raise ValueError("资产集合存储不可用")
        data = payload if isinstance(payload, Mapping) else {}
        return store.create(name, note=data.get("note", ""), record_ids=data.get("record_ids", data.get("ids", [])))

    def update_asset_collection(self, collection_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        if store is None:
            raise ValueError("资产集合存储不可用")
        return store.update(collection_id, name=payload.get("name") if "name" in payload else None, note=payload.get("note") if "note" in payload else None)

    def delete_asset_collection(self, collection_id: str) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        if store is None:
            raise ValueError("资产集合存储不可用")
        return store.delete(collection_id)

    def restore_asset_collection(self, token: str) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        if store is None:
            raise ValueError("资产集合存储不可用")
        return store.restore(token)

    def update_asset_collection_records(self, collection_id: str, payload: Mapping[str, Any], *, remove: bool = False) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        if store is None:
            raise ValueError("资产集合存储不可用")
        ids = payload.get("record_ids", payload.get("ids", [])) if isinstance(payload, Mapping) else []
        return store.remove(collection_id, ids) if remove else store.add(collection_id, ids)

    def asset_collection_studio(self, collection_id: str, payload: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        if store is None:
            raise ValueError("资产集合存储不可用")
        item = store.get(collection_id)
        add_assets = getattr(self, "studio_add_assets", None)
        if not callable(add_assets):
            raise ValueError("画布功能不可用")
        data = dict(payload or {})
        return add_assets(item.get("record_ids") or [], data)

    def export_asset_collections(self) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        return store.export() if store is not None else {"format": "selfie-image-asset-collections", "version": 1, "collections": []}

    def import_asset_collections(self, payload: Any, *, preview: bool = False) -> Dict[str, Any]:
        store = getattr(self, "asset_collections", None)
        if store is None:
            raise ValueError("资产集合存储不可用")
        return store.import_data(payload, preview=preview)

    def _channel_health_history_path(self) -> str:
        data_dir = str(getattr(self, "data_dir", "") or "").strip()
        return os.path.join(data_dir, "channel_health_history.json") if data_dir else ""

    def _channel_health_history_mutex(self) -> threading.RLock:
        lock = getattr(self, "_channel_health_history_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._channel_health_history_lock = lock
        return lock

    def _load_channel_health_history(self, *, copy_rows: bool = True, cutoff: float = 0) -> List[Dict[str, Any]]:
        path = self._channel_health_history_path()
        if not path:
            return []
        try:
            stat_result = os.stat(path)
            signature = (int(stat_result.st_mtime_ns), int(stat_result.st_size))
        except OSError:
            signature = None
        lock = self._channel_health_history_mutex()
        def snapshot(rows):
            result = []
            for item in rows:
                if cutoff:
                    try:
                        if float(item.get("timestamp") or 0) < cutoff:
                            continue
                    except (TypeError, ValueError):
                        continue
                result.append(dict(item) if copy_rows else item)
            return result
        with lock:
            cached_signature = getattr(self, "_channel_health_history_signature", None)
            cached_rows = getattr(self, "_channel_health_history_cache", None)
            if signature is not None and signature == cached_signature and isinstance(cached_rows, list):
                return snapshot(cached_rows)
            if signature is None and cached_signature is None and isinstance(cached_rows, list):
                return snapshot(cached_rows)
            raw = load_json_file(path)
            rows = raw.get("events") if isinstance(raw, Mapping) else []
            if not isinstance(rows, list):
                rows = []
            normalized = [dict(item) for item in rows if isinstance(item, Mapping)][-CHANNEL_HEALTH_HISTORY_LIMIT:]
            self._channel_health_history_cache = normalized
            self._channel_health_history_signature = signature
            return snapshot(normalized)

    def get_channel_health_history(
        self,
        *,
        window_seconds: Optional[int] = 86400,
        media_type: str = "",
        export: bool = False,
    ) -> Dict[str, Any]:
        """Return sanitized channel aggregates for a bounded time window."""
        try:
            window = max(0, min(31 * 86400, int(window_seconds if window_seconds is not None else 0)))
        except (TypeError, ValueError):
            window = 86400
        wanted_type = str(media_type or "").strip().lower()
        if wanted_type not in {"", "image", "audit", "auxiliary"}:
            raise ValueError("media_type 必须是 image、audit 或 auxiliary")
        now = time.time()
        cutoff = now - window if window else 0
        rows = []
        for item in self._load_channel_health_history(copy_rows=False, cutoff=cutoff):
            try:
                timestamp = float(item.get("timestamp") or 0)
            except (TypeError, ValueError):
                continue
            if timestamp >= cutoff:
                rows.append(item)
        if wanted_type:
            rows = [item for item in rows if str(item.get("media_type") or "image") == wanted_type]
        aggregates: Dict[str, Dict[str, Any]] = {}
        category_counts: Dict[str, int] = {}
        for item in rows:
            channel = redact_sensitive_text(str(item.get("channel") or "未命名渠道"))[:160]
            aggregate = aggregates.setdefault(channel, {"channel": channel, "attempts": 0, "successes": 0, "failures": 0, "elapsed_seconds": 0.0, "error_categories": {}})
            aggregate["attempts"] += 1
            if item.get("success"):
                aggregate["successes"] += 1
            else:
                aggregate["failures"] += 1
                category = str(item.get("error_category") or "unknown")[:64]
                aggregate["error_categories"][category] = int(aggregate["error_categories"].get(category) or 0) + 1
                category_counts[category] = category_counts.get(category, 0) + 1
            try:
                elapsed = max(0.0, float(item.get("elapsed_seconds") or 0))
            except (TypeError, ValueError):
                elapsed = 0.0
            aggregate["elapsed_seconds"] = round(float(aggregate["elapsed_seconds"]) + elapsed, 2)
        for aggregate in aggregates.values():
            attempts = int(aggregate["attempts"])
            aggregate["success_rate"] = round(int(aggregate["successes"]) / attempts, 4) if attempts else None
            aggregate["average_elapsed_seconds"] = round(float(aggregate["elapsed_seconds"]) / attempts, 2) if attempts else 0.0
        payload = {
            "window_seconds": window,
            "media_type": wanted_type or "all",
            "sample_count": len(rows),
            "channels": list(aggregates.values()),
            "error_categories": category_counts,
            "empty": not bool(rows),
        }
        if export:
            payload["format"] = "json"
        return payload

    def get_model_status(self, *, window_seconds: int = 7 * 24 * 60 * 60) -> Dict[str, Any]:
        """Return model-level health from persisted attempt events."""
        events = self._load_channel_health_history(copy_rows=False)
        targets = []
        config = getattr(self, "config", None)
        getter = getattr(config, "get_enabled_image_targets", None)
        if callable(getter):
            try:
                targets = list(getter() or [])
            except Exception:
                targets = []
        get_health = getattr(self, "get_channel_health", None)
        runtime_health = get_health() if callable(get_health) else {}
        return build_model_status(
            events,
            enabled_targets=targets,
            model_priority=getattr(config, "enabled_image_model_priority", ()) if config is not None else (),
            runtime_health=runtime_health,
            window_seconds=window_seconds,
        )

    def inspect_storage_consistency(self) -> Dict[str, Any]:
        """Return a read-only consistency report for records and media."""
        with getattr(self, "_records_lock", threading.RLock()):
            records = list(self._iter_generation_records(summary=True))
            protected = [*self._asset_protected_cache_paths(strict=True), *self._inflight_media_paths()]
        return inspect_storage_consistency(
            records,
            cache_root=str(getattr(self, "generated_dir", "") or ""),
            sidecar_root=str(getattr(self, "media_sources_dir", "") or ""),
            protected_paths=protected,
        )

    # Explicit aliases keep the diagnostic API discoverable for integrations
    # that use "check" terminology instead of "inspect".
    def check_storage_consistency(self) -> Dict[str, Any]:
        return self.inspect_storage_consistency()

    def repair_media_consistency(self, *, confirm: bool = False, kinds: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        return self.repair_storage_consistency(confirm=confirm, kinds=kinds)

    def repair_storage_consistency(self, *, confirm: bool = False, kinds: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        """Delete only explicitly confirmed orphan entries from a fresh report.

        Missing media and malformed sidecars are never auto-repaired because
        there is no lossless reconstruction available at this layer.
        """
        report = self.inspect_storage_consistency()
        if isinstance(kinds, str):
            requested_kinds: Iterable[Any] = (kinds,)
        else:
            requested_kinds = kinds or ("orphan_cache", "orphan_sidecar")
        allowed = {str(item).strip() for item in requested_kinds if str(item).strip()}
        candidates = [item for item in report.get("issues", []) if item.get("repairable") and item.get("kind") in allowed]
        if not confirm:
            return {"confirmed": False, "dry_run": True, "report": report, "candidates": candidates}
        deleted: List[Dict[str, Any]] = []
        cache_root = os.path.abspath(str(getattr(self, "generated_dir", "") or ""))
        sidecar_root = os.path.abspath(str(getattr(self, "media_sources_dir", "") or ""))
        # Freeze every reference owner while rechecking and deleting. Cache
        # writers hold the reservation mutex through file creation as well.
        with ExitStack() as locks:
            locks.enter_context(self._records_lock)
            locks.enter_context(self._inflight_media_mutex())
            for store_name in ("studio", "creative_canvas"):
                store = getattr(self, store_name, None)
                if store is not None and hasattr(store, "_lock"):
                    locks.enter_context(store._lock)
            fresh = self.inspect_storage_consistency()
            safe_candidates = {(item.get("kind"), item.get("path")) for item in fresh.get("issues", []) if item.get("repairable")}
            for item in candidates:
                if (item.get("kind"), item.get("path")) not in safe_candidates:
                    continue
                root = cache_root if item.get("kind") == "orphan_cache" else sidecar_root
                rel = str(item.get("path") or "")
                if not root or not rel:
                    continue
                path = os.path.abspath(os.path.join(root, rel))
                if not path.startswith(root + os.sep) or not os.path.isfile(path):
                    continue
                try:
                    os.remove(path)
                    deleted.append({"kind": item.get("kind"), "path": rel})
                except OSError:
                    continue
        return {"confirmed": True, "dry_run": False, "deleted": deleted, "report": self.inspect_storage_consistency()}
    @staticmethod
    def _coerce_optional_bool(value: Any) -> Optional[bool]:
        if value is None:
            return None
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"", "none", "null"}:
                return None
            if lowered in {"1", "true", "yes", "on", "是", "开启"}:
                return True
            if lowered in {"0", "false", "no", "off", "否", "关闭"}:
                return False
        return bool(value)

    def _record_database(self) -> Optional[RecordDatabase]:
        # Startup storage loading runs in a worker thread. Writers that arrive
        # during that window wait for the same lock instead of opening a second
        # SQLite connection and racing schema/WAL migration on Windows.
        lock = getattr(self, "_persistent_state_lock", None)
        if lock is None:
            return self._record_database_unlocked()
        with lock:
            return self._record_database_unlocked()

    def _record_database_unlocked(self) -> Optional[RecordDatabase]:
        path = str(getattr(self, "records_db_path", "") or "").strip()
        if not path:
            return None
        if getattr(self, "_record_db_initialization_attempted", False):
            return getattr(self, "_record_db", None)
        self._record_db_initialization_attempted = True
        started = time.monotonic()
        started_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        try:
            database = RecordDatabase(path)
        except Exception as error:
            reason = redact_sensitive_text(str(error))[:400] or "记录数据库初始化失败"
            self._record_db = None
            self._record_db_initialization_failed = True
            self._record_storage_health = {
                "status": "error",
                "started_at": started_at,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
                "migration_applied": False,
                "error_type": type(error).__name__,
                "last_failure_reason": reason,
                "read_only": True,
                "read_only_source": "pending",
            }
            return None
        self._record_db = database
        self._record_db_initialization_failed = False
        self._record_storage_health = database.schema_health()
        return database

    def _record_database_degraded(self) -> bool:
        self._record_database()
        return bool(getattr(self, "_record_db_initialization_failed", False))

    def _require_record_store_writable(self) -> None:
        if self._record_database_degraded():
            raise RecordStorageUnavailableError("记录数据库初始化失败，当前处于只读降级状态")

    def get_record_storage_health(self) -> Dict[str, Any]:
        if not getattr(self, "_record_db_initialization_attempted", False):
            return {"status": "not_initialized", "read_only": False}
        health = dict(getattr(self, "_record_storage_health", {}) or {})
        if not health:
            health = {"status": "ok", "read_only": False}
        if getattr(self, "_record_db_initialization_failed", False):
            health["read_only"] = True
        return health

    def _media_sources_root(self) -> str:
        root = str(getattr(self, "media_sources_dir", "") or "").strip()
        if not root:
            data_dir = str(getattr(self, "data_dir", "") or "").strip()
            root = os.path.join(data_dir, "media_sources") if data_dir else ""
        if root:
            os.makedirs(root, exist_ok=True)
        return root

    @staticmethod
    def _record_media_sources(record: Mapping[str, Any]) -> Dict[str, Any]:
        response = record.get("response_data")
        response = response if isinstance(response, Mapping) else {}
        image_sources = record.get("generated_image_sources")
        if not isinstance(image_sources, list) or not image_sources:
            image_sources = response.get("generated_image_sources")
        if not isinstance(image_sources, list):
            image_sources = []
        return {"generated_image_sources": copy.deepcopy(image_sources)}

    def _record_cache_media_paths(self, record: Mapping[str, Any]) -> List[str]:
        """Return generated media paths in the same order as source entries."""
        response = record.get("response_data")
        response = response if isinstance(response, Mapping) else {}
        paths = record.get("generated_image_paths")
        if not isinstance(paths, list) or not paths:
            paths = response.get("generated_image_paths")
        if not isinstance(paths, list):
            paths = []
        return [str(path).strip() for path in paths if str(path or "").strip()]

    def _compact_media_sources(self, record: Mapping[str, Any], sources: Mapping[str, Any]) -> Dict[str, Any]:
        """Replace large inline image sources with paths to the saved cache files."""
        compact = copy.deepcopy(dict(sources))
        image_sources = compact.get("generated_image_sources")
        paths = self._record_cache_media_paths(record)
        if not isinstance(image_sources, list) or not paths:
            return compact
        converted: List[Any] = []
        for index, source in enumerate(image_sources):
            path = paths[index] if index < len(paths) else ""
            if isinstance(source, Mapping):
                source_type = str(source.get("type") or "").strip().lower()
                value = str(source.get("value") or "").strip()
                if source_type == "base64" and value and path:
                    try:
                        absolute = self._cache_absolute_path(path)
                        if os.path.isfile(absolute):
                            converted.append({"type": "cache_path", "value": path})
                            continue
                    except (OSError, ValueError):
                        pass
            elif isinstance(source, str) and source.strip() and path:
                try:
                    absolute = self._cache_absolute_path(path)
                    if os.path.isfile(absolute):
                        converted.append({"type": "cache_path", "value": path})
                        continue
                except (OSError, ValueError):
                    pass
            converted.append(source)
        compact["generated_image_sources"] = converted
        return compact

    def _media_sources_limit_bytes(self) -> int:
        try:
            limit_mb = max(10, int(getattr(self.config, "image_cache_limit_mb", 200) or 200))
        except (AttributeError, TypeError, ValueError):
            limit_mb = 200
        return limit_mb * 1024 * 1024

    def _media_sources_size_bytes(self) -> int:
        root = self._media_sources_root()
        total = 0
        if not root or not os.path.isdir(root):
            return total
        for current, _, names in os.walk(root):
            for name in names:
                try:
                    total += os.path.getsize(os.path.join(current, name))
                except OSError:
                    continue
        return total

    def _schedule_media_sources_prune(self, records: Iterable[Mapping[str, Any]]) -> None:
        """Run the potentially large sidecar sweep without holding record locks."""
        try:
            if self._media_sources_size_bytes() <= self._media_sources_limit_bytes():
                return
        except OSError:
            return
        cleanup_lock = getattr(self, "_media_sources_cleanup_lock", None)
        if cleanup_lock is None:
            cleanup_lock = threading.Lock()
            self._media_sources_cleanup_lock = cleanup_lock
        if not cleanup_lock.acquire(False):
            return
        try:
            snapshot = [dict(item) for item in (records or ()) if isinstance(item, Mapping)]
        except Exception:
            cleanup_lock.release()
            return

        def worker() -> None:
            try:
                self._prune_orphan_media_sidecars(snapshot)
            finally:
                cleanup_lock.release()

        threading.Thread(
            target=worker,
            name="selfie-media-source-cleanup",
            daemon=True,
        ).start()

    @staticmethod
    def _remove_media_sources(record: Dict[str, Any]) -> None:
        for key in ("generated_image_sources",):
            record.pop(key, None)
        response = record.get("response_data")
        if isinstance(response, dict):
            for key in ("generated_image_sources",):
                response.pop(key, None)

    def _sidecar_path(self, record_id: str) -> str:
        root = self._media_sources_root()
        if not root:
            return ""
        text = str(record_id or "").strip()
        safe = text if re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", text) else hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()
        return os.path.join(root, safe + ".json")

    def _write_media_sidecar(self, record_id: str, record: Mapping[str, Any]) -> str:
        sources = self._compact_media_sources(record, self._record_media_sources(record))
        if not sources["generated_image_sources"]:
            return ""
        path = self._sidecar_path(record_id)
        if not path:
            return ""
        payload = {"record_id": str(record_id), **sources}
        existing = load_json_file(path)
        if isinstance(existing, Mapping) and dict(existing) == payload:
            return os.path.relpath(path, self._media_sources_root())
        try:
            save_json_file(path, payload)
        except Exception:
            return ""
        return os.path.relpath(path, self._media_sources_root())

    def _read_media_sidecar(self, record: Mapping[str, Any]) -> Dict[str, Any]:
        record_id = str(record.get("id") or "").strip()
        filename = str(record.get("media_sources_file") or "").strip()
        root = self._media_sources_root()
        if not root or not record_id:
            return {"generated_image_sources": []}
        path = os.path.abspath(os.path.join(root, filename)) if filename else self._sidecar_path(record_id)
        if path == root or not path.startswith(os.path.abspath(root) + os.sep):
            return {"generated_image_sources": []}
        data = load_json_file(path)
        if not isinstance(data, Mapping):
            return {"generated_image_sources": []}
        sources = self._record_media_sources(data)
        image_sources = sources.get("generated_image_sources")
        if not isinstance(image_sources, list):
            return sources
        materialized: List[Any] = []
        for source in image_sources:
            if not isinstance(source, Mapping) or str(source.get("type") or "").strip().lower() != "cache_path":
                materialized.append(source)
                continue
            try:
                absolute = self._cache_absolute_path(str(source.get("value") or ""))
                with open(absolute, "rb") as handle:
                    blob = handle.read()
                if not blob:
                    materialized.append(source)
                    continue
                materialized.append({"type": "base64", "value": bytes_to_data_url(blob)})
            except (OSError, ValueError):
                materialized.append(source)
        sources["generated_image_sources"] = materialized
        return sources

    def _attach_media_sidecar(self, record: Dict[str, Any]) -> Dict[str, Any]:
        sources = self._read_media_sidecar(record)
        if sources["generated_image_sources"]:
            record["generated_image_sources"] = sources["generated_image_sources"]
        response = record.get("response_data")
        if isinstance(response, dict):
            if sources["generated_image_sources"]:
                response["generated_image_sources"] = copy.deepcopy(sources["generated_image_sources"])
        return record

    def _delete_media_sidecars(self, records: Iterable[Mapping[str, Any]]) -> None:
        for record in records:
            record_id = str(record.get("id") or "").strip() if isinstance(record, Mapping) else ""
            path = self._sidecar_path(record_id) if record_id else ""
            if path:
                try:
                    if os.path.isfile(path):
                        os.remove(path)
                except OSError:
                    pass

    def _prune_orphan_media_sidecars(self, records: Iterable[Mapping[str, Any]]) -> int:
        """Remove media-source sidecars that no retained record can load."""
        if self._record_database_degraded():
            return 0
        root = self._media_sources_root()
        if not root or not os.path.isdir(root) or not os.listdir(root):
            return 0
        with getattr(self, "_records_lock", threading.RLock()):
            database = self._record_database()
            if database is not None:
                records = list(database.iter_records(summary=True))
            return self._prune_orphan_media_sidecars_unlocked(records)

    def _prune_orphan_media_sidecars_unlocked(self, records: Iterable[Mapping[str, Any]]) -> int:
        root = self._media_sources_root()
        if not root or not os.path.isdir(root):
            return 0
        started_at = time.time()
        expected = set()
        for record in records or ():
            if not isinstance(record, Mapping):
                continue
            record_id = str(record.get("id") or "").strip()
            if record_id:
                expected.add(os.path.basename(self._sidecar_path(record_id)))
            declared = str(record.get("media_sources_file") or "").strip()
            if declared and os.path.basename(declared) == declared and declared.endswith(".json"):
                expected.add(declared)
        deleted = 0
        try:
            names = os.listdir(root)
        except OSError:
            return 0
        record_by_sidecar: Dict[str, Mapping[str, Any]] = {}
        for record in records or ():
            if not isinstance(record, Mapping):
                continue
            record_id = str(record.get("id") or "").strip()
            if not record_id:
                continue
            record_by_sidecar[os.path.basename(self._sidecar_path(record_id))] = record
            path = self._sidecar_path(record_id)
            if not path or not os.path.isfile(path):
                continue
            data = load_json_file(path)
            if not isinstance(data, Mapping):
                continue
            sources = self._record_media_sources(data)
            compact_sources = self._compact_media_sources(record, sources)
            if compact_sources == sources:
                continue
            try:
                save_json_file(path, {"record_id": record_id, **compact_sources})
            except OSError:
                continue
        sidecars: List[Tuple[float, int, str, bool, bool]] = []
        for name in names:
            if not name.endswith(".json") or name in expected:
                continue
            path = os.path.join(root, name)
            try:
                # A concurrent record commit may create its sidecar after the
                # retained-record snapshot was taken. Let the next sweep
                # inspect it instead of deleting a just-written sidecar.
                if os.path.isfile(path) and os.path.getmtime(path) < started_at:
                    os.remove(path)
                    deleted += 1
            except OSError:
                continue
        limit_bytes = self._media_sources_limit_bytes()
        total_bytes = 0
        for name in names:
            if not name.endswith(".json") or name not in expected:
                continue
            path = os.path.join(root, name)
            try:
                size = os.path.getsize(path)
                data = load_json_file(path)
                sources = self._record_media_sources(data) if isinstance(data, Mapping) else {}
                image_sources = sources.get("generated_image_sources") if isinstance(sources, Mapping) else []
                has_inline = any(
                    isinstance(item, Mapping) and str(item.get("type") or "").strip().lower() == "base64"
                    for item in (image_sources or [])
                )
                record = record_by_sidecar.get(name) or {}
                protected = bool(record.get("favorite") or record.get("pinned"))
                sidecars.append((os.path.getmtime(path), size, path, has_inline, protected))
                total_bytes += size
            except OSError:
                continue
        # Old records whose generated cache has already disappeared cannot be
        # displayed from the path anymore; bound their retained source blobs so
        # the sidecar directory cannot grow without limit.
        for _, size, path, has_inline, protected in sorted(sidecars):
            if total_bytes <= limit_bytes:
                break
            if not has_inline or protected:
                continue
            try:
                os.remove(path)
                total_bytes -= size
                deleted += 1
            except OSError:
                continue
        return deleted

    def _backup_legacy_records(self, data: Any) -> None:
        path = str(getattr(self, "records_path", "") or "").strip()
        if not path or not os.path.isfile(path):
            return
        backup = path + ".bak"
        if os.path.exists(backup):
            return
        try:
            shutil.copy2(path, backup)
            save_json_file(
                path,
                {
                    "migrated_to": os.path.basename(str(getattr(self, "records_db_path", "generation_records.sqlite3"))),
                    "backup": os.path.basename(backup),
                    "migrated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
                },
            )
        except OSError:
            pass

    def _load_records(self) -> List[Dict[str, Any]]:
        database = self._record_database()
        if database is not None and database.has_records():
            database.prune_to_limit(self._record_keep_limit())
            self._backfill_database_prompt_codes(database)
            self._prune_orphan_media_sidecars([])
            return self._bounded_record_summaries(database.iter_records(summary=True))
        data = load_json_file(self.records_path)
        items = data.get("records") if isinstance(data.get("records"), list) else []
        records = [
            {**item, "id": item.get("id") or f"legacy-{index + 1}"}
            for index, item in enumerate(items) if isinstance(item, dict)
        ]
        keep_limit = self._record_keep_limit()
        retained, evicted = self._trim_records_keeping_pinned(records, keep_limit)
        if getattr(self, "_record_db_initialization_failed", False):
            readonly_records = RecordDatabase.load_records_readonly(
                str(getattr(self, "records_db_path", "") or ""), keep_limit
            )
            if readonly_records is not None:
                self._record_storage_health["read_only_source"] = "sqlite"
                return readonly_records
            if records:
                self._record_storage_health["read_only_source"] = "legacy_json"
                return retained
            self._record_storage_health["read_only_source"] = "unavailable"
            return []

        if database is not None and records:
            database.seed_metric_records(records)
        compacted: List[Dict[str, Any]] = []
        for index, item in enumerate(retained):
            prepared = copy.deepcopy(item)
            prepared.setdefault("id", f"legacy-{index + 1}")
            sidecar = self._write_media_sidecar(str(prepared["id"]), prepared)
            self._remove_media_sources(prepared)
            if sidecar:
                prepared["media_sources_file"] = sidecar
            compacted.append(compact_generation_record(redact_generation_record(prepared)))
        if database is not None and compacted:
            database.replace_records(compacted)
            self._backup_legacy_records(data)
        if evicted:
            # Loading used to trim only the in-memory list, leaving stale rows
            # in generation_records.json until a later write happened.
            if database is None:
                save_json_file(self.records_path, {"records": compacted})
            generated_dir = str(getattr(self, "generated_dir", "") or "")
            if generated_dir:
                safe_delete_relative_files(
                    generated_dir,
                    collect_unreferenced_record_cache_paths(evicted, compacted),
                )
        self._prune_orphan_media_sidecars(compacted)
        compacted = self._backfill_prompt_codes(compacted)
        return self._bounded_record_summaries(database.iter_records(summary=True)) if database is not None else compacted

    @staticmethod
    def _bounded_record_summaries(records):
        result = []
        size = estimated_size(result)
        for record in records:
            row = {**record, "_summary_cache_row": True}
            row_size = estimated_size(row) + 16
            if row_size > RECORD_SUMMARY_CACHE_BYTES:
                continue
            if len(result) >= RECORD_SUMMARY_CACHE_LIMIT or size + row_size > RECORD_SUMMARY_CACHE_BYTES:
                break
            result.append(row)
            size += row_size
        return result

    def _iter_generation_records(self, *, summary=False, task_id=None, record_ids=None):
        database = self._record_database()
        if database is not None:
            if database.has_records():
                yield from database.iter_records(summary=summary, task_id=task_id, record_ids=record_ids)
            else:
                yield from (r for r in getattr(self, "_records", []) if not r.get("_summary_cache_row") and (task_id is None or str(r.get("task_id") or "") == str(task_id) or r.get("id") in (record_ids or [])))
        else:
            yield from (r for r in getattr(self, "_records", []) if task_id is None or str(r.get("task_id") or "") == str(task_id) or r.get("id") in (record_ids or []))

    def _generation_record(self, record_id):
        database = self._record_database()
        if database is not None:
            record = database.get_record(str(record_id))
            if record is not None:
                return record
            return next((r for r in getattr(self, "_records", []) if not r.get("_summary_cache_row") and str(r.get("id")) == str(record_id)), None)
        return next((r for r in getattr(self, "_records", []) if str(r.get("id")) == str(record_id)), None)

    def _refresh_record_summary_cache(self):
        database = self._record_database()
        if database is not None:
            self._records = self._bounded_record_summaries(database.iter_records(summary=True))

    def _restore_record_sequence(self) -> int:
        """Restore the record counter above every ``seq`` still stored.

        The counter used to be rebuilt as ``len(records)``.  Deleting any
        record breaks that: ``max(seq)`` stays high while the count drops, so
        the next record reused an existing ``seq``, sorted as the oldest row
        and got pruned immediately after being written.  Seeding from the
        stored maximum keeps the counter strictly increasing for the lifetime
        of the database.
        """
        lock = getattr(self, "_records_lock", None)
        if lock is None:
            count = len(getattr(self, "_records", []) or [])
        else:
            with lock:
                count = len(getattr(self, "_records", []) or [])
        database = self._record_database()
        highest = 0
        if database is not None:
            try:
                highest = int(database.max_sequence())
            except Exception:
                highest = 0
        return max(count, highest)

    def _persist_records(self) -> None:
        self._require_record_store_writable()
        database = self._record_database()
        if database is not None:
            # The cache is only a projection, never a replacement dataset.
            with self._records_lock:
                for record in self._records:
                    if not record.get("_summary_cache_row"):
                        database.upsert_record(compact_generation_record(redact_generation_record(record)))
                database.prune_to_limit(self._record_keep_limit())
                self._refresh_record_summary_cache()
            self._schedule_media_sources_prune([])
            return
        keep_limit = self._record_keep_limit()
        with self._records_lock:
            retained, evicted_records = self._trim_records_keeping_pinned(
                self._records, keep_limit
            )
            self._records = [
                compact_generation_record(redact_generation_record(item))
                for item in retained
                if isinstance(item, dict)
            ]
            retained_records = list(self._records)
            save_json_file(self.records_path, {"records": self._records})
        if evicted_records:
            safe_delete_relative_files(
                self.generated_dir,
                collect_unreferenced_record_cache_paths(evicted_records, retained_records),
            )
        self._schedule_media_sources_prune(retained_records)


    def _record_commit_metrics(self) -> RecordCommitMetrics:
        metrics = getattr(self, "_record_commit_metrics_state", None)
        if metrics is None:
            metrics = self.__dict__.setdefault("_record_commit_metrics_state", RecordCommitMetrics())
        return metrics

    def get_record_commit_health(self) -> Dict[str, Any]:
        return self._record_commit_metrics().snapshot()

    def _cache_metrics(self) -> CacheMetrics:
        metrics = getattr(self, "_cache_metrics_state", None)
        if metrics is None:
            metrics = self.__dict__.setdefault("_cache_metrics_state", CacheMetrics())
        return metrics

    def get_cache_metrics(self) -> Dict[str, Any]:
        return self._cache_metrics().snapshot()

    def _commit_generation_records_measured(self, record: Dict[str, Any], submitted: float) -> None:
        metrics = self._record_commit_metrics()
        started = time.perf_counter()
        try:
            self._commit_generation_records(record)
        except Exception as error:
            metrics.observe(submitted, started, time.perf_counter(), error)
            raise
        else:
            metrics.observe(submitted, started, time.perf_counter())

    def _record_task(self, record: Dict[str, Any]) -> None:
        payload = copy.deepcopy(record)
        submitted = time.perf_counter()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._commit_generation_records_measured(payload, submitted)
            return
        commit_task = loop.create_task(asyncio.to_thread(self._commit_generation_records_measured, payload, submitted))
        all_commits = getattr(self, "_record_commit_tasks", None)
        if all_commits is None:
            all_commits = set()
            self._record_commit_tasks = all_commits
        all_commits.add(commit_task)

        def commit_finished(future: asyncio.Future) -> None:
            all_commits.discard(future)
            if not future.cancelled() and future.exception() is not None:
                from astrbot.api import logger

                logger.error("[SelfieImage] 生成记录写入失败: %s", future.exception())

        commit_task.add_done_callback(commit_finished)
        image_pending = getattr(self, "_pending_image_record_commits", None)
        if image_pending is None:
            image_pending = {}
            self._pending_image_record_commits = image_pending
        image_paths = list(payload.get("generated_image_paths") or [])
        for path in image_paths:
            image_pending.setdefault(path, set()).add(commit_task)

        def remove_image_commit(future: Any) -> None:
            for path in image_paths:
                bucket = image_pending.get(path)
                if bucket is not None:
                    bucket.discard(future)
                    if not bucket:
                        image_pending.pop(path, None)

        commit_task.add_done_callback(remove_image_commit)
        # Keep a short-lived handle for queue tasks.  The web task runner can
        # await these commits before publishing its terminal status, avoiding a
        # visible window where a completed task has no linked record yet.
        task_id = str(payload.get("task_id") or "").strip()
        if task_id:
            pending = getattr(self, "_pending_record_commits", None)
            if pending is None:
                pending = {}
                self._pending_record_commits = pending
            pending.setdefault(task_id, set()).add(commit_task)

            def remove_done(_future: Any, *, tid: str = task_id, handle: Any = commit_task) -> None:
                bucket = pending.get(tid)
                if not bucket:
                    return
                bucket.discard(handle)
                if not bucket:
                    pending.pop(tid, None)

            commit_task.add_done_callback(remove_done)

    async def _wait_for_image_record(self, file_path: str) -> None:
        path = self._cache_relative_path(file_path)
        pending = getattr(self, "_pending_image_record_commits", {})
        futures = list(pending.get(path) or ())
        if futures:
            await asyncio.shield(asyncio.gather(*futures))

    async def _wait_for_record_commits(self, task_id: str, timeout: float = 2.0) -> None:
        """Wait briefly for records produced by one queue task to be persisted."""
        tid = str(task_id or "").strip()
        if not tid:
            return
        pending = getattr(self, "_pending_record_commits", None)
        if not isinstance(pending, dict):
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout or 0.0))
        while True:
            futures = list(pending.get(tid) or ())
            if not futures:
                return
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            # A caller's short wait must not cancel writes still running in a
            # worker thread; image delivery may await the same commit later.
            try:
                await asyncio.wait_for(
                    asyncio.shield(asyncio.gather(*futures, return_exceptions=True)),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                return

    async def _mark_task_records_delivery(
        self,
        task_id: str,
        *,
        delivered: bool,
        error: str = "",
        paths: Optional[Iterable[str]] = None,
    ) -> int:
        """Wait for a task's record writes, then persist transport outcome."""
        await self._wait_for_record_commits(task_id)
        return await to_thread_complete(
            self._update_generation_records_delivery, task_id,
            delivered=delivered,
            error=error,
            paths=paths,
        )

    def _commit_generation_records(self, record: Dict[str, Any]) -> None:
        # One generated image per monitor row. Batch/concurrency must not pile shots together.
        pieces = split_generation_record_images(record)
        for piece in pieces:
            self._prepare_record_image_fingerprint(piece)
        with ExitStack() as locks:
            for lock in (
                getattr(self, "_records_lock", None),
                getattr(self, "_persistent_state_lock", None),
            ):
                if lock is not None:
                    locks.enter_context(lock)
            for piece in pieces:
                self._commit_generation_record_unlocked(piece)
        for piece in pieces:
            self._link_committed_generation_record_to_task(piece)

    def _commit_generation_record(self, record: Dict[str, Any]) -> None:
        self._prepare_record_image_fingerprint(record)
        with ExitStack() as locks:
            for lock in (
                getattr(self, "_records_lock", None),
                getattr(self, "_persistent_state_lock", None),
            ):
                if lock is not None:
                    locks.enter_context(lock)
            self._commit_generation_record_unlocked(record)
        self._link_committed_generation_record_to_task(record)

    def _link_committed_generation_record_to_task(self, record: Mapping[str, Any]) -> None:
        request_data = record.get("request_data")
        task_id = str(
            record.get("task_id")
            or (request_data.get("task_id") if isinstance(request_data, Mapping) else "")
            or ""
        ).strip()
        record_id = str(record.get("id") or "").strip()
        if task_id and record_id:
            self._link_generation_record_to_task(task_id, record_id)

    def _prepare_record_image_fingerprint(self, record: Dict[str, Any]) -> None:
        # Decoding large images must not hold locks shared with task snapshots.
        paths = record.get("generated_image_paths") or []
        if paths:
            loaded = self._load_cache_image_bytes(paths[0])
            if loaded:
                record["image_fingerprint"] = image_fingerprint(loaded[0])

    def _commit_generation_record_unlocked(self, record: Dict[str, Any]) -> None:
        self._require_record_store_writable()
        stale_cache_paths: List[str] = []
        record["prompt_selection"] = prompt_selection_snapshot(" ".join(
            str(record.get(key) or "") for key in ("original_prompt", "prompt", "request_prompt", "final_prompt")
        ))
        # A generation task can produce more than one retained record (batch
        # images are split below).  Keep the task link on every resulting row
        # and backfill the task with the concrete record IDs after persistence.
        response_data = record.get("response_data")
        if "attempts" not in record and isinstance(response_data, Mapping):
            record["attempts"] = list(response_data.get("attempts") or [])
        # Enrich failure fields for monitor list/detail (also backfills empty used_model).
        try:
            from ..core.error_classify import summarize_generation_failures

            attempts = list(record.get("attempts") or [])
            if not attempts and isinstance(response_data, Mapping):
                attempts = list(response_data.get("attempts") or [])
            summary = summarize_generation_failures(
                attempts,
                fallback_error=str(record.get("error") or ""),
            )
            # Intermediate failures are useful even when final attempt succeeded.
            if summary.get("failure_reasons"):
                record["failure_reasons"] = summary["failure_reasons"]
            if record.get("success") is False:
                if summary.get("failure_reason"):
                    record["failure_reason"] = summary["failure_reason"]
                if not str(record.get("used_model") or "").strip() and summary.get("last_failed_model"):
                    record["used_model"] = summary["last_failed_model"]
                if not str(record.get("error") or "").strip() and summary.get("failure_reason"):
                    record["error"] = summary["failure_reason"]
            # success path: never promote intermediate failures into top-level failure_reason/error
            elif "failure_reason" in record and record.get("success") is True:
                record.pop("failure_reason", None)
        except Exception:
            pass
        with self._records_lock:
            self._record_seq += 1
            record["image_code"] = self._new_prompt_code_locked()
            record.setdefault("id", f"{int(time.time() * 1000)}-{self._record_seq}")
            record["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
            sidecar = self._write_media_sidecar(str(record["id"]), record)
            stored_record = copy.deepcopy(record)
            self._remove_media_sources(stored_record)
            if sidecar:
                stored_record["media_sources_file"] = sidecar
            stored_record = compact_generation_record(redact_generation_record(stored_record))
            keep_limit = self._record_keep_limit()
            database = self._record_database()
            if database is not None:
                if database.record_exists(str(stored_record["id"])):
                    raise ValueError("generation record id already exists")
                database.upsert_record(stored_record, sequence=self._record_seq)
                evicted_records = database.prune_to_limit(keep_limit, return_records=True)
                self._refresh_record_summary_cache()
                retained = list(database.iter_records(summary=True)) if evicted_records else []
            else:
                self._records.insert(0, stored_record)
                self._records, evicted_records = self._trim_records_keeping_pinned(self._records, keep_limit)
                retained = self._records
                self._persist_records()
            if evicted_records:
                stale_cache_paths = self._unreferenced_removed_media(evicted_records, retained)
            self._delete_media_sidecars(evicted_records)
        # The committed record now references this media, so the in-flight
        # reservation is no longer what keeps those files alive.
        self._release_inflight_media(collect_record_cache_paths([stored_record]))
        if stale_cache_paths:
            safe_delete_relative_files(self.generated_dir, stale_cache_paths)
    def _link_generation_record_to_task(self, task_id: str, record_id: str) -> None:
        """Backfill task -> record links without making records depend on tasks."""
        tid = str(task_id or "").strip()
        rid = str(record_id or "").strip()
        if not tid or not rid:
            return
        task_lock = getattr(self, "_web_task_lock", None)
        tasks = getattr(self, "_web_tasks", None)
        if task_lock is None or not isinstance(tasks, dict):
            return
        try:
            with task_lock:
                task = tasks.get(tid)
                if not isinstance(task, dict):
                    return
                record_ids = task.get("record_ids")
                if not isinstance(record_ids, list):
                    record_ids = []
                original_record_ids = list(record_ids)
                record_ids = [str(item).strip() for item in record_ids if str(item).strip()]
                changed = record_ids != original_record_ids
                if rid not in record_ids:
                    record_ids.append(rid)
                    changed = True
                previous_record_id = task.get("record_id")
                persisted_record_ids = record_ids[:200]
                changed = changed or persisted_record_ids != original_record_ids
                task["record_ids"] = persisted_record_ids
                task.setdefault("record_id", record_ids[0] if record_ids else rid)
                changed = changed or task.get("record_id") != previous_record_id
                result = task.get("result")
                if isinstance(result, dict):
                    result_ids = result.get("record_ids")
                    if not isinstance(result_ids, list):
                        result_ids = []
                    original_result_ids = list(result_ids)
                    result_ids = [str(item).strip() for item in result_ids if str(item).strip()]
                    changed = changed or result_ids != original_result_ids
                    if rid not in result_ids:
                        result_ids.append(rid)
                        changed = True
                    previous_result_id = result.get("record_id")
                    persisted_result_ids = result_ids[:200]
                    changed = changed or persisted_result_ids != original_result_ids
                    result["record_ids"] = persisted_result_ids
                    result.setdefault("record_id", result_ids[0] if result_ids else rid)
                    changed = changed or result.get("record_id") != previous_result_id
                if not changed:
                    mark_skipped = getattr(self, "_mark_snapshot_write_skipped_locked", None)
                    if callable(mark_skipped):
                        mark_skipped()
                    return
                now = time.time()
                task["updated_ts"] = now
                task["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
                mark_dirty = getattr(self, "_mark_web_task_snapshot_dirty_locked", None)
                if callable(mark_dirty):
                    mark_dirty()
            persist = getattr(self, "_persist_web_tasks_locked", None)
            if callable(persist):
                persist()
        except Exception:
            # A missing/retired task must never make record persistence fail.
            return

    def _update_generation_records_delivery(
        self,
        task_id: str,
        *,
        delivered: Optional[bool],
        error: str = "",
        paths: Optional[Iterable[str]] = None,
        record_id: str = "",
        image_outcomes: Optional[Mapping[str, Tuple[Optional[bool], str]]] = None,
        delivery_elapsed_seconds: Optional[float] = None,
    ) -> int:
        """Mark records produced by a task after the outbound send finishes.

        Generation and transport are separate lifecycle stages.  Records are
        written as soon as the provider returns, while chat delivery happens
        afterwards; this small update keeps the monitor honest when delivery
        succeeds or fails without rewriting media sidecars.
        """
        tid = str(task_id or "").strip()
        rid = str(record_id or "").strip()
        if not tid and not rid:
            return 0
        if self._record_database_degraded():
            return 0
        safe_error = redact_sensitive_text(str(error or ""))[:800]
        try:
            delivery_elapsed = float(delivery_elapsed_seconds) if not isinstance(delivery_elapsed_seconds, bool) else -1.0
        except (TypeError, ValueError, OverflowError):
            delivery_elapsed = -1.0
        if not math.isfinite(delivery_elapsed) or delivery_elapsed < 0:
            delivery_elapsed = -1.0
        else:
            delivery_elapsed = round(min(86400.0, delivery_elapsed), 3)
        path_filter = set()
        for raw_path in paths or ():
            text = str(raw_path or "").strip()
            if not text:
                continue
            try:
                path_filter.add(self._cache_reference_key(text))
            except Exception:
                path_filter.add(text)
        normalized_outcomes: Dict[str, Tuple[str, str]] = {}
        for raw_path, raw_outcome in (image_outcomes or {}).items():
            text = str(raw_path or "").strip()
            if not text or not isinstance(raw_outcome, (tuple, list)) or not raw_outcome:
                continue
            try:
                path = self._cache_reference_key(text)
            except Exception:
                path = text
            state_value = raw_outcome[0]
            state = "sent" if state_value is True else "failed" if state_value is False else "unknown"
            outcome_error = redact_sensitive_text(str(raw_outcome[1] or ""))[:800] if len(raw_outcome) > 1 else ""
            normalized_outcomes[path] = (state, outcome_error)
        path_filter.update(normalized_outcomes)
        changed = 0
        records_lock = getattr(self, "_records_lock", None)
        records = getattr(self, "_records", None)
        if records_lock is None or not isinstance(records, list):
            return 0
        with records_lock:
            matches = [
                record
                for record in self._iter_generation_records(task_id=tid or None, record_ids=[rid] if rid else None)
                if isinstance(record, dict)
                and (not tid or str(record.get("task_id") or "").strip() == tid)
                and (not rid or str(record.get("id") or "").strip() == rid)
                and (
                    not path_filter
                    or bool(
                        path_filter.intersection(
                            {
                                self._cache_reference_key(item)
                                for key in ("generated_image_paths",)
                                for item in (record.get(key) if isinstance(record.get(key), list) else [])
                                if str(item).strip()
                            }
                        )
                    )
                )
            ]
            if not matches:
                return 0
            for record in matches:
                if delivery_elapsed >= 0:
                    timings = dict(record.get("stage_timings") or {})
                    timings["delivery_receipt"] = delivery_elapsed
                    record["stage_timings"] = timings
                was_delivery_failed = bool(record.get("delivery_failed")) or record.get("status") == "delivery_failed" or (
                    bool(record.get("generation_success")) and record.get("delivery_success") is False and not record.get("delivery_unknown")
                )
                image_paths = list(record.get("generated_image_paths") or [])
                stored_states = record.get("image_delivery")
                previous_states = {
                    self._cache_reference_key(path): state for path, state in stored_states.items()
                    if state in {"sent", "failed", "unknown"}
                } if isinstance(stored_states, Mapping) else {}
                states = {}
                for path in image_paths:
                    state = previous_states.get(self._cache_reference_key(path))
                    if state:
                        states[path] = state
                outcome = "sent" if delivered is True else "failed" if delivered is False else "unknown"
                record_errors = []
                for path in image_paths:
                    key = self._cache_reference_key(path)
                    if path_filter and key not in path_filter:
                        continue
                    explicit_outcome = normalized_outcomes.get(key)
                    if explicit_outcome is not None:
                        state, path_error = explicit_outcome
                        states[path] = state
                        if state == "failed" and path_error:
                            record_errors.append(path_error)
                        continue
                    # Task-level aggregates must not overwrite a more precise
                    # per-image receipt (a batch can mix sent and failed files).
                    if rid or delivered is True or path not in states:
                        states[path] = outcome
                record["image_delivery"] = states
                image_states = [states.get(path, "failed" if was_delivery_failed else "unknown") for path in image_paths]
                record_failed = "failed" in image_states if image_states else delivered is False
                record_unknown = not record_failed and ("unknown" in image_states if image_states else delivered is None)
                delivery_success = False if record_failed else None if record_unknown else True
                record_error = record_errors[0] if record_errors else safe_error
                previous_delivery_error = str(record.get("delivery_error") or (record.get("error") if was_delivery_failed else "") or "")
                if (was_delivery_failed or record.get("delivery_unknown")) and (
                    record.get("delivery_success") is not delivery_success
                    or record_error != previous_delivery_error
                ):
                    history = list(record.get("delivery_history") or [])
                    history.append({
                        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
                        "status": record.get("status"), "delivery_success": record.get("delivery_success"),
                        "error": redact_sensitive_text(previous_delivery_error or str(record.get("error") or ""))[:800],
                    })
                    record["delivery_history"] = history[-32:]
                record["generation_success"] = True
                record["delivery_success"] = delivery_success
                record["delivery_failed"] = record_failed
                record["delivery_unknown"] = record_unknown
                if not record_failed:
                    if record.get("status") == "delivery_failed" or record.get("success") is False:
                        record["status"] = "succeeded"
                        record["success"] = True
                    record.pop("delivery_error", None)
                    if previous_delivery_error and record.get("error") == previous_delivery_error:
                        record["error"] = ""
                    if previous_delivery_error and record.get("failure_reason") == previous_delivery_error:
                        record.pop("failure_reason", None)
                else:
                    record["status"] = "delivery_failed"
                    record["success"] = False
                    if record_error:
                        record["delivery_error"] = record_error
                        # Surface transport failures in list views as well as
                        # the detail-only delivery_error field.
                        record["error"] = record_error
                response = record.get("response_data")
                if isinstance(response, dict):
                    previous_response_error = str(response.get("delivery_error") or (
                        response.get("error") if was_delivery_failed and response.get("error") == previous_delivery_error else ""
                    ) or "")
                    response["generation_success"] = True
                    response["delivery_success"] = record["delivery_success"]
                    response["delivery_failed"] = record_failed
                    response["delivery_unknown"] = record_unknown
                    response["success"] = record.get("success")
                    if record_error and record_failed:
                        response["delivery_error"] = record_error
                        response["error"] = record_error
                    elif not record_failed:
                        response.pop("delivery_error", None)
                        if previous_response_error and response.get("error") == previous_response_error:
                            response["error"] = ""
                    response["status"] = record.get("status")
                changed += 1
            database = self._record_database()
            if database is not None:
                for record in matches:
                    database.upsert_record(record)
                self._refresh_record_summary_cache()
            else:
                self._persist_records()
        if delivery_elapsed >= 0:
            self._log_delivery_receipt_timing(tid or rid, matches, delivery_elapsed)
        return changed

    def _log_delivery_receipt_timing(
        self,
        task_id: str,
        records: Iterable[Mapping[str, Any]],
        elapsed_seconds: float,
    ) -> None:
        """Log only the bounded receipt duration and safe correlation IDs."""
        try:
            safe_id = re.compile(r"[A-Za-z0-9_.-]{1,96}\Z")
            tid = str(task_id or "").strip()
            if not safe_id.fullmatch(tid):
                tid = ""
            trace_id = ""
            record_count = 0
            for record in records:
                if not isinstance(record, Mapping):
                    continue
                record_count += 1
                candidate = str(record.get("trace_id") or "").strip()
                if not trace_id and safe_id.fullmatch(candidate):
                    trace_id = candidate
            if isinstance(elapsed_seconds, bool):
                return
            elapsed = float(elapsed_seconds)
            if not math.isfinite(elapsed) or elapsed < 0 or elapsed > 86400:
                return
            from astrbot.api import logger

            event = {
                "event": "generation.stage",
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
                "trace_id": trace_id,
                "task_id": tid,
                "media_type": "image",
                "stage": "delivery_receipt",
                "elapsed_seconds": round(elapsed, 3),
                "record_count": record_count,
            }
            logger.info("[SelfieImage] " + json.dumps(event, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
        except Exception:
            return

    def _update_generation_records_delivery_timing(
        self,
        task_id: str,
        *,
        elapsed_seconds: float,
        paths: Optional[Iterable[str]] = None,
    ) -> int:
        """Persist receipt latency without changing an ambiguous delivery state."""
        tid = str(task_id or "").strip()
        if not tid or self._record_database_degraded():
            return 0
        if isinstance(elapsed_seconds, bool):
            return 0
        try:
            elapsed = float(elapsed_seconds)
        except (TypeError, ValueError, OverflowError):
            return 0
        if not math.isfinite(elapsed) or elapsed < 0:
            return 0
        elapsed = round(min(86400.0, elapsed), 3)
        path_filter = set()
        for raw_path in paths or ():
            text = str(raw_path or "").strip()
            if not text:
                continue
            try:
                path_filter.add(self._cache_reference_key(text))
            except Exception:
                path_filter.add(text)
        records_lock = getattr(self, "_records_lock", None)
        records = getattr(self, "_records", None)
        if records_lock is None or not isinstance(records, list):
            return 0
        changed_records = []
        with records_lock:
            for record in self._iter_generation_records(task_id=tid):
                if not isinstance(record, dict) or str(record.get("task_id") or "").strip() != tid:
                    continue
                image_paths = {
                    self._cache_reference_key(item)
                    for item in (record.get("generated_image_paths") if isinstance(record.get("generated_image_paths"), list) else [])
                    if str(item).strip()
                }
                if path_filter and not path_filter.intersection(image_paths):
                    continue
                timings = dict(record.get("stage_timings") or {})
                timings["delivery_receipt"] = elapsed
                record["stage_timings"] = timings
                changed_records.append(record)
            if not changed_records:
                return 0
            database = self._record_database()
            if database is not None:
                for record in changed_records:
                    database.upsert_record(record)
                self._refresh_record_summary_cache()
            else:
                self._persist_records()
        self._log_delivery_receipt_timing(tid, changed_records, elapsed)
        return len(changed_records)

    def get_recent_records(self, *, summary: bool = False) -> List[Dict[str, Any]]:
        with self._records_lock:
            database = self._record_database()
            if database is not None:
                if summary:
                    return [self._public_record_summary(item) for item in database.iter_records(summary=True)]
                return [redact_generation_record(self._enrich_record_for_web(item)) for item in database.iter_records()]
            # Avoid deepcopy of fat nested blobs on every list poll.
            retained, _ = self._trim_records_keeping_pinned(self._records, self._record_keep_limit())
            records = [dict(item) for item in retained if isinstance(item, dict)]
        if summary:
            return [
                redact_generation_record(summarize_record_for_list(self._enrich_record_for_web(item)))
                for item in records
                if isinstance(item, dict)
            ]
        return [
            redact_generation_record(self._enrich_record_for_web(item))
            for item in records
            if isinstance(item, dict)
        ]

    def get_generation_metrics(self, *, window_seconds: Optional[int] = None) -> Dict[str, Any]:
        """Use durable statistical history independently of record retention."""
        now = time.time()
        database_getter = getattr(self, "_record_database", None)
        database = database_getter() if callable(database_getter) else None
        records = []
        if database is None:
            with self._records_lock:
                records = [dict(item) for item in self._records if isinstance(item, dict)]
        history = records
        total = len(records)
        started = min((_record_timestamp(record) for record in records), default=0)
        if database is not None:
            history, total, started = database.load_metric_records(window_seconds=window_seconds, now=now)
        raw_config = getattr(self, "raw_config", {})
        monitoring = raw_config.get("monitoring") if isinstance(raw_config, Mapping) else {}
        alerts = monitoring.get("generation_alerts") if isinstance(monitoring, Mapping) else None
        get_cache_metrics = getattr(self, "get_cache_metrics", None)
        metrics = build_generation_metrics(
            history,
            window_seconds=window_seconds,
            now=now,
            alert_settings=alerts if isinstance(alerts, Mapping) else None,
            cache_metrics=get_cache_metrics() if callable(get_cache_metrics) else None,
        )
        metrics.update({
            "records": metrics["quality"]["records"],
            "total_records": total,
            "statistics_scope": "cumulative" if database is not None else "retained",
            "statistics_started_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)) if started > 0 else "",
            "retained_records": database.count_records(since=now - max(1, int(window_seconds)) if window_seconds is not None else 0) if database is not None else sum(
                1 for record in records
                if window_seconds is None or _record_timestamp(record) >= now - max(1, int(window_seconds))
            ),
            "total_retained_records": database.count_records() if database is not None else len(records),
        })
        return metrics

    def _composition_metadata(self, prompt: str, source: str, aspect_ratio: str, resolution: str, reference_count: int) -> Dict[str, Any]:
        return composition_metadata(
            prompt,
            source,
            aspect_ratio,
            resolution,
            reference_count,
        )

    def get_record_for_web(
        self, record_id: str, *, view: str = "full", field: str = "",
    ) -> Dict[str, Any]:
        target_id = str(record_id or "").strip()
        with self._records_lock:
            for record in [self._generation_record(target_id)]:
                if record is None:
                    continue
                if str(record.get("id") or "") == target_id:
                    if field:
                        request_data = record.get("request_data") or {}
                        prompt_fields = {
                            "original_prompt": record.get("original_prompt") or "",
                            "request_prompt": record.get("request_prompt") or record.get("prompt") or "",
                            "final_prompt": record.get("final_prompt") or request_data.get("request_prompt_en") or record.get("request_prompt") or record.get("prompt") or "",
                            "request_prompt_en": request_data.get("request_prompt_en") or "",
                        }
                        return copy.deepcopy({field: prompt_fields.get(field, record.get(field, {}))})
                    if view == "summary":
                        deferred = {
                            "original_prompt", "request_prompt", "prompt", "final_prompt",
                            "request_data", "response_data", "generated_image_sources",
                        }
                        detail = {key: value for key, value in record.items() if key not in deferred}
                        request_data = record.get("request_data") or {}
                        detail["request_data"] = {
                            key: request_data[key] for key in (
                                "requested_count", "count", "aspect_ratio", "resolution", "timeout_seconds",
                                "reference_image_count", "raw_reference_image_count", "channel", "model",
                                "composition", "use_selfie_reference", "persona_reference_count", "reference_selection",
                                "prompt_en", "image_to_text",
                            ) if key in request_data
                        }
                        for key in ("prompt_en", "image_to_text"):
                            flags = request_data.get(key)
                            if isinstance(flags, Mapping):
                                detail["request_data"][key] = {
                                    name: flags[name] for name in ("enabled", "applied") if name in flags
                                }
                        response = record.get("response_data") or {}
                        detail["response_data"] = {
                            key: response[key] for key in (
                                "attempts", "retry_count", "status", "delivery_success", "delivery_error",
                                "stage", "blocked_images_retained", "generated_image_paths",
                            ) if key in response
                        }
                        detail["deferred_fields"] = [
                            "original_prompt", "request_prompt", "final_prompt",
                            "request_prompt_en", "request_data", "response_data",
                        ]
                        # A placeholder keeps the source action available without reading its sidecar.
                        if record.get("media_sources_file"):
                            detail["generated_image_sources"] = [{"type": "base64", "deferred": True}]
                        detail = self._enrich_record_for_web(copy.deepcopy(detail))
                        detail["task_summary"] = self._record_task_summary(detail)
                        return detail
                    # Web handlers redact the response according to its use. In
                    # particular, detail responses must remove inline Base64
                    # before JSON serialization, while copy actions need the
                    # original media source on demand.
                    detail = self._enrich_record_for_web(self._attach_media_sidecar(copy.deepcopy(record)))
                    detail["task_summary"] = self._record_task_summary(detail)
                    return detail
        raise ValueError("记录不存在或已清理")

    def _record_task_summary(self, record: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        """Return a small, redacted snapshot of the task linked to a record."""
        task_id = str(record.get("task_id") or "").strip()
        if not task_id:
            return None
        task_lock = getattr(self, "_web_task_lock", None)
        tasks = getattr(self, "_web_tasks", None)
        if task_lock is None or not isinstance(tasks, dict):
            return None
        try:
            with task_lock:
                task = copy.deepcopy(tasks.get(task_id))
        except Exception:
            return None
        if not isinstance(task, Mapping):
            return None
        request = task.get("request_data") if isinstance(task.get("request_data"), Mapping) else {}
        result = task.get("result") if isinstance(task.get("result"), Mapping) else {}
        media_type = str(task.get("media_type") or request.get("media_type") or "").strip().lower()
        if media_type != "image":
            media_type = "image"
        linked = task.get("record_ids")
        if not isinstance(linked, list):
            linked = result.get("record_ids") if isinstance(result.get("record_ids"), list) else []
        linked_ids = list(dict.fromkeys(str(item).strip() for item in linked if str(item).strip()))[:200]
        if not linked_ids and task_id == str(record.get("task_id") or "").strip():
            linked_ids = [str(record.get("id") or "").strip()] if str(record.get("id") or "").strip() else []
        try:
            from ..tasks.task_views import task_source_label

            source_label = task_source_label(task)
        except Exception:
            source_label = str(task.get("source") or "未知来源")
        requested = task.get("requested_count") or request.get("requested_count") or request.get("count") or 1
        completed = task.get("completed_count")
        if completed is None:
            completed = result.get("completed_count") or 0
        succeeded = task.get("succeeded_count")
        if succeeded is None:
            succeeded = result.get("succeeded_count") or 0
        failed = task.get("failed_count")
        if failed is None:
            failed = result.get("failed_count") or 0
        return redact_sensitive_data(
            {
                "task_id": task_id,
                "status": str(task.get("status") or "unknown"),
                "source": redact_sensitive_text(str(task.get("source") or ""))[:120],
                "source_label": redact_sensitive_text(str(source_label or "未知来源"))[:120],
                "media_type": media_type,
                "generation_stage": redact_sensitive_text(str(task.get("generation_stage") or ""))[:80],
                "generation_stage_label": redact_sensitive_text(str(task.get("generation_stage_label") or ""))[:120],
                "requested_count": requested,
                "completed_count": completed,
                "succeeded_count": succeeded,
                "failed_count": failed,
                "record_ids": linked_ids,
            }
        )

    def _enrich_record_for_web(self, record: Dict[str, Any]) -> Dict[str, Any]:
        """Backfill failure fields for monitor without rewriting disk."""
        return enrich_record_for_web(record)

    def clear_recent_records(self) -> int:
        self._require_record_store_writable()
        with self._records_lock:
            records = list(self._iter_generation_records(summary=True))
            count = len(records)
            database = self._record_database()
            if database is not None:
                database.clear()
            self._records.clear()
            self._persist_records()
            self._delete_media_sidecars(records)
            cleared_paths = self._unreferenced_removed_media(records, [])
        safe_delete_relative_files(self.generated_dir, cleared_paths)
        self._release_inflight_media(cleared_paths)
        return count

    def update_record_asset_metadata(self, record_id: str, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Update favorite/pin/tags/note without rewriting media sidecars."""
        self._require_record_store_writable()
        target_id = str(record_id or "").strip()
        if not target_id:
            raise ValueError("记录 ID 不能为空")
        patch = dict(payload) if isinstance(payload, Mapping) else {}
        with self._records_lock:
            target = self._generation_record(target_id)
            if target is None:
                raise ValueError("记录不存在或已清理")
            database = self._record_database()
            if database is not None:
                result = database.update_metadata(
                    target_id,
                    favorite=self._coerce_optional_bool(patch.get("favorite")) if "favorite" in patch else self._coerce_optional_bool(patch.get("is_favorite")),
                    pinned=self._coerce_optional_bool(patch.get("pinned")) if "pinned" in patch else self._coerce_optional_bool(patch.get("is_pinned")),
                    tags=patch.get("tags") if "tags" in patch else None,
                    note=patch.get("note") if "note" in patch else patch.get("asset_note") if "asset_note" in patch else None,
                )
                target.update(result)
                self._refresh_record_summary_cache()
            else:
                if "favorite" in patch or "is_favorite" in patch:
                    target["favorite"] = bool(self._coerce_optional_bool(patch.get("favorite", patch.get("is_favorite"))))
                if "pinned" in patch or "is_pinned" in patch:
                    target["pinned"] = bool(self._coerce_optional_bool(patch.get("pinned", patch.get("is_pinned"))))
                if "tags" in patch:
                    raw_tags = patch.get("tags")
                    if isinstance(raw_tags, str):
                        raw_tags = raw_tags.replace("，", ",").split(",")
                    target["tags"] = list(dict.fromkeys(str(item).strip() for item in (raw_tags or []) if str(item).strip()))[:30]
                if "note" in patch or "asset_note" in patch:
                    target["note"] = str(patch.get("note", patch.get("asset_note")) or "").strip()[:2000]
                self._persist_records()
                result = {
                    "id": target_id,
                    "favorite": bool(target.get("favorite")),
                    "pinned": bool(target.get("pinned")),
                    "tags": list(target.get("tags") or []),
                    "note": str(target.get("note") or ""),
                }
            return result

    def get_record_reuse_payload(self, record_id: str) -> Dict[str, Any]:
        record = self.get_record_for_web(record_id)
        request_data = record.get("request_data") if isinstance(record.get("request_data"), dict) else {}
        prompt = str(record.get("original_prompt") or record.get("request_prompt") or record.get("prompt") or "")
        paths = record.get("generated_image_paths") if isinstance(record.get("generated_image_paths"), list) else []
        return {
            "record_id": str(record.get("id") or record_id),
            "media_type": str(record.get("media_type") or "image"),
            "prompt": prompt,
            "original_prompt": prompt,
            "request_data": {
                "aspect_ratio": request_data.get("aspect_ratio") or "",
                "resolution": request_data.get("resolution") or "",
                "reference_image_count": request_data.get("reference_image_count") or 0,
            },
            "generated_image_paths": [str(path) for path in paths if str(path).strip()],
            "favorite": bool(record.get("favorite")),
            "pinned": bool(record.get("pinned")),
            "tags": list(record.get("tags") or []),
            "note": str(record.get("note") or ""),
        }

    def _public_record_summary(self, record):
        enriched = self._enrich_record_for_web(record)
        return redact_generation_record({key: enriched.get(key) for key in RECORD_LIST_FIELDS})

    def query_asset_records(
        self,
        *,
        favorite: Optional[bool] = None,
        pinned: Optional[bool] = None,
        tag: str = "",
        source: str = "",
        model: str = "",
        media_type: str = "",
        success: Optional[bool] = None,
        keyword: str = "",
        start_time: str = "",
        end_time: str = "",
        offset: int = 0,
        limit: int = RECORD_KEEP_LIMIT,
        sort: str = "recent",
    ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        """Filter the lightweight record index for the asset library."""
        database = self._record_database()
        if database is not None:
            records, meta = database.query_records(
                keep_limit=self._record_keep_limit(), favorite=favorite, pinned=pinned,
                tag=tag, source=source, model=model, media_type=media_type, success=success,
                keyword=keyword, start_time=start_time, end_time=end_time,
                offset=offset, limit=limit, sort=sort, summary=True,
            )
            return [
                self._public_record_summary(item)
                for item in records
            ], meta
        records, _ = self._trim_records_keeping_pinned(
            self.get_recent_records(), self._record_keep_limit()
        )
        source_text = str(source or "").strip().lower()
        model_text = str(model or "").strip().lower()
        tag_text = str(tag or "").strip().lower()
        media_text = str(media_type or "").strip().lower()
        keyword_text = str(keyword or "").strip().lower()
        start_text = str(start_time or "").strip()
        end_text = str(end_time or "").strip()
        if len(end_text) == 10:
            end_text += " 23:59:59"

        filtered: List[Dict[str, Any]] = []
        for record in records:
            if favorite is not None and bool(record.get("favorite")) is not bool(favorite):
                continue
            if pinned is not None and bool(record.get("pinned")) is not bool(pinned):
                continue
            record_media_type = str(record.get("media_type") or "").strip().lower()
            if not record_media_type:
                image_paths = record.get("generated_image_paths") if isinstance(record.get("generated_image_paths"), list) else []
                record_media_type = "image"
            if media_text and record_media_type != media_text:
                continue
            if success is not None and bool(record.get("success")) is not bool(success):
                continue
            if tag_text and tag_text not in {str(item).strip().lower() for item in (record.get("tags") or [])}:
                continue
            if source_text:
                haystack = " ".join(
                    str(record.get(key) or "")
                    for key in ("source", "source_label", "group_id", "user_id")
                ).lower()
                if source_text not in haystack:
                    continue
            if model_text and model_text not in str(record.get("used_model") or "").lower():
                continue
            if keyword_text:
                haystack = " ".join(
                    str(record.get(key) or "")
                    for key in (
                        "source", "source_label", "used_model", "error", "failure_reason",
                        "original_prompt", "request_prompt", "prompt", "group_id", "user_id", "note", "image_code",
                    )
                ).lower()
                if keyword_text not in haystack:
                    continue
            record_time = str(record.get("time") or "")
            if start_text and record_time < start_text:
                continue
            if end_text and record_time > end_text:
                continue
            filtered.append(record)

        sort_text = str(sort or "recent").strip().lower()
        if sort_text in {"priority", "pinned", "favorite"}:
            filtered.sort(
                key=lambda item: (
                    bool(item.get("pinned")),
                    bool(item.get("favorite")),
                    str(item.get("time") or ""),
                ),
                reverse=True,
            )
        elif sort_text in {"oldest", "asc"}:
            filtered.reverse()

        total = len(records)
        filtered_count = len(filtered)
        safe_offset = max(0, int(offset or 0))
        safe_limit = max(1, min(int(limit or self._record_keep_limit()), self._record_keep_limit()))
        page = filtered[safe_offset : safe_offset + safe_limit]
        return [redact_generation_record(summarize_record_for_list(item)) for item in page], {
            "total": total,
            "filtered": filtered_count,
            "offset": safe_offset,
            "limit": safe_limit,
        }

    def get_asset_records(
        self,
        *,
        favorite: Optional[bool] = None,
        pinned: Optional[bool] = None,
        tag: str = "",
    ) -> List[Dict[str, Any]]:
        records, _ = self.query_asset_records(
            favorite=favorite,
            pinned=pinned,
            tag=tag,
            limit=self._record_keep_limit(),
        )
        return records

    def list_asset_tags(self) -> List[Dict[str, Any]]:
        """Return tag suggestions with counts for the asset library."""
        counts: Dict[str, int] = {}
        for record in self.get_recent_records(summary=True):
            for raw_tag in record.get("tags") or []:
                tag = str(raw_tag or "").strip()
                if tag:
                    counts[tag] = counts.get(tag, 0) + 1
        return [
            {"tag": tag, "count": count}
            for tag, count in sorted(counts.items(), key=lambda item: (-item[1], item[0].lower()))
        ]

    def export_asset_metadata(self, record_ids: Optional[Iterable[Any]] = None) -> Dict[str, Any]:
        """Export redacted asset rows; media origins and secrets stay excluded."""
        rows, _ = self.query_asset_records(limit=self._record_keep_limit(), sort="recent")
        ids = self._normalize_record_ids(record_ids) if record_ids is not None else []
        if ids:
            by_id = {str(row.get("id") or ""): row for row in rows}
            rows = [by_id[item] for item in ids if item in by_id]
        return {
            "format": "selfie-image-asset-metadata",
            "version": 1,
            "exported_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
            "count": len(rows),
            "records": rows,
        }

    def import_asset_metadata(self, payload: Any) -> Dict[str, Any]:
        """Restore metadata onto existing records without creating new rows."""
        if isinstance(payload, Mapping):
            records = payload.get("records")
        else:
            records = payload
        if not isinstance(records, list):
            raise ValueError("records 必须是数组")
        if not records:
            raise ValueError("导入文件没有资产记录")
        if len(records) > RECORD_KEEP_LIMIT:
            raise ValueError(f"单次最多导入 {RECORD_KEEP_LIMIT} 条资产")
        updated: List[str] = []
        missing: List[str] = []
        invalid: List[str] = []
        for item in records:
            if not isinstance(item, Mapping):
                invalid.append("")
                continue
            record_id = str(item.get("id") or "").strip()
            if not record_id:
                invalid.append("")
                continue
            patch = {
                key: item[key]
                for key in ("favorite", "is_favorite", "pinned", "is_pinned", "tags", "note", "asset_note")
                if key in item
            }
            if not patch:
                invalid.append(record_id)
                continue
            try:
                self.update_record_asset_metadata(record_id, patch)
            except ValueError:
                missing.append(record_id)
            else:
                updated.append(record_id)
        if not updated and (missing or invalid):
            raise ValueError("导入记录均不存在或没有可恢复的元数据")
        return {
            "updated": updated,
            "missing": missing,
            "invalid": invalid,
            "updated_count": len(updated),
        }

    @staticmethod
    def _normalize_record_ids(record_ids: Iterable[Any]) -> List[str]:
        if isinstance(record_ids, (str, bytes)):
            values = [record_ids]
        else:
            values = list(record_ids or [])
        return list(dict.fromkeys(str(item or "").strip() for item in values if str(item or "").strip()))

    def update_records_asset_metadata(self, record_ids: Iterable[Any], payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Apply one metadata patch to several records without touching media sidecars."""
        ids = self._normalize_record_ids(record_ids)
        if not ids:
            raise ValueError("至少选择一条资产")
        if len(ids) > RECORD_KEEP_LIMIT:
            raise ValueError(f"单次最多操作 {RECORD_KEEP_LIMIT} 条资产")
        patch = dict(payload) if isinstance(payload, Mapping) else {}
        updated: List[str] = []
        missing: List[str] = []
        for record_id in ids:
            try:
                self.update_record_asset_metadata(record_id, patch)
            except ValueError:
                missing.append(record_id)
            else:
                updated.append(record_id)
        if not updated and missing:
            raise ValueError("所选资产不存在或已清理")
        return {"updated": updated, "missing": missing, "updated_count": len(updated)}

    def delete_records(self, record_ids: Iterable[Any]) -> Dict[str, Any]:
        """Delete selected records and only their now-unreferenced cache files."""
        self._require_record_store_writable()
        ids = self._normalize_record_ids(record_ids)
        if not ids:
            raise ValueError("至少选择一条资产")
        if len(ids) > RECORD_KEEP_LIMIT:
            raise ValueError(f"单次最多删除 {RECORD_KEEP_LIMIT} 条资产")
        selected: List[Dict[str, Any]] = []
        missing: List[str] = []
        with self._records_lock:
            selected_ids = set(ids)
            for record_id in ids:
                match = self._generation_record(record_id)
                if match is None:
                    missing.append(record_id)
                else:
                    selected.append(copy.deepcopy(match))
            if not selected:
                raise ValueError("所选资产不存在或已清理")
            self._records = [item for item in self._records if str(item.get("id") or "") not in selected_ids]
            database = self._record_database()
            if database is not None:
                database.delete_records([str(item.get("id") or "") for item in selected])
                self._refresh_record_summary_cache()
            else:
                self._persist_records()
            self._delete_media_sidecars(selected)
            stale_paths = self._unreferenced_removed_media(selected, list(self._iter_generation_records(summary=True)))
        safe_delete_relative_files(self.generated_dir, stale_paths)
        self._release_inflight_media(stale_paths)
        return {"deleted": [str(item.get("id") or "") for item in selected], "missing": missing, "deleted_count": len(selected)}

    def _cache_relative_path(self, path: str) -> str:
        try:
            return normalize_cache_path(os.path.relpath(os.path.abspath(path), os.path.abspath(self.generated_dir)))
        except Exception:
            return str(path or "")

    def _cache_absolute_path(self, rel_path: str) -> str:
        return resolve_cache_path(self.generated_dir, rel_path)

    def _cache_reference_key(self, path: Any) -> str:
        text = normalize_cache_path(path)
        key = self._cache_relative_path(text) if os.path.isabs(text) else os.path.normpath(text)
        return normalize_cache_path(key)

    def get_cached_image_info(self, rel_path: str) -> Dict[str, Any]:
        abs_path = self._cache_absolute_path(rel_path)
        exists = os.path.exists(abs_path) and os.path.isfile(abs_path)
        mime = "image/png"
        is_image = False
        if exists:
            with open(abs_path, "rb") as handle:
                head = handle.read(512)
            is_image = looks_like_image_bytes(head)
            if is_image:
                mime = detect_mime_by_bytes(head)
        return {
            "path": rel_path,
            "absolute_path": abs_path,
            "name": os.path.basename(abs_path),
            "exists": exists,
            "is_image": is_image,
            "mime_type": mime,
        }

    def _save_cache_image(self, data: bytes, prefix: str, mime: str = "") -> str:
        with self._inflight_media_mutex():
            path = save_image_bytes(data, self.generated_dir, prefix=prefix, mime=mime or detect_mime_by_bytes(data))
            rel_path = self._cache_relative_path(path)
            self._register_inflight_media([rel_path])
        return rel_path

    def _load_cache_image_bytes(self, rel_path: str) -> Optional[Tuple[bytes, str]]:
        try:
            info = self.get_cached_image_info(rel_path)
        except Exception:
            return None
        if not info.get("exists") or info.get("is_image") is False:
            return None
        try:
            with open(info["absolute_path"], "rb") as handle:
                data = handle.read()
        except OSError:
            return None
        if not data:
            return None
        mime = str(info.get("mime_type") or detect_mime_by_bytes(data) or "image/png")
        return data, mime

    def _stable_reference_paths(self) -> set[str]:
        """Return configured identity files that must stay outside image_cache."""
        paths: set[str] = set()
        persona = getattr(self, "persona", None)
        getter = getattr(persona, "get_reference_path", None)
        if callable(getter):
            try:
                path = str(getter() or "").strip()
            except Exception:
                path = ""
            if path:
                paths.add(os.path.abspath(path))
        entries_getter = getattr(persona, "list_image_pool", None)
        if callable(entries_getter):
            try:
                entries = entries_getter()
            except Exception:
                entries = []
            for entry in entries or []:
                if isinstance(entry, Mapping):
                    path = str(entry.get("path") or "").strip()
                    if path:
                        paths.add(os.path.abspath(path))
        logo = str(getattr(self, "_bundled_logo_path", "") or "").strip()
        if logo and os.path.isfile(logo):
            paths.add(os.path.abspath(logo))
        return paths

    def _is_stable_reference(self, ref: ImageReference) -> bool:
        source = str(getattr(ref, "source_url", "") or "").strip()
        if not source or source.lower().startswith(("http://", "https://", "data:", "base64:")):
            return False
        try:
            source_path = os.path.abspath(source)
        except (OSError, TypeError, ValueError):
            return False
        if source_path not in self._stable_reference_paths() or not os.path.isfile(source_path):
            return False
        try:
            with open(source_path, "rb") as handle:
                return handle.read() == bytes(ref.data or b"")
        except OSError:
            return False

    def _reference_cache_index_entries(self) -> Dict[str, Tuple[Tuple[int, ...], str]]:
        root = os.path.abspath(self.generated_dir)
        if getattr(self, "_reference_cache_index_root", None) != root:
            self._reference_cache_index_root = root
            self._reference_cache_index = {}
            self._reference_cache_directory_signatures = {}
            self._reference_cache_directory_entries = {}
        return self._reference_cache_index

    def _reference_cache_file_signature(self, path: str) -> Optional[Tuple[int, ...]]:
        try:
            info = os.stat(path)
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)

    @staticmethod
    def _reference_cache_directory_signature(path: str) -> Optional[Tuple[int, ...]]:
        try:
            info = os.stat(path)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)

    def _reference_cache_candidate_paths(self, digest: str) -> Iterable[str]:
        """Refresh metadata, hashing only new or changed request files.

        Once the request-file tree is indexed, checking known directory
        signatures avoids walking the entire cache for every unique miss. File
        signatures are still refreshed on the fast path so external content
        changes remain visible; a changed directory triggers a full discovery
        pass for additions and removals.
        """
        entries = self._reference_cache_index_entries()
        directory_signatures = getattr(self, "_reference_cache_directory_signatures", None)
        if not isinstance(directory_signatures, dict):
            directory_signatures = {}
            self._reference_cache_directory_signatures = directory_signatures
        directory_entries = getattr(self, "_reference_cache_directory_entries", None)
        if not isinstance(directory_entries, dict):
            directory_entries = {}
            self._reference_cache_directory_entries = directory_entries

        def refresh_file(path: str) -> Optional[str]:
            signature = self._reference_cache_file_signature(path)
            if signature is None:
                entries.pop(path, None)
                return None
            entry = entries.get(path)
            if entry is None or entry[0] != signature:
                try:
                    hasher = hashlib.sha256()
                    with open(path, "rb") as handle:
                        while chunk := handle.read(256 * 1024):
                            hasher.update(chunk)
                    # A concurrent external writer must not leave a digest
                    # associated with metadata from a different file state.
                    if self._reference_cache_file_signature(path) != signature:
                        entries.pop(path, None)
                        return None
                except OSError:
                    entries.pop(path, None)
                    return None
                entry = (signature, hasher.hexdigest())
                entries[path] = entry
            return path if entry[1] == digest else None

        root = self._reference_cache_index_root
        tree_changed = not directory_signatures
        if not tree_changed:
            for directory, previous in list(directory_signatures.items()):
                if self._reference_cache_directory_signature(directory) != previous:
                    tree_changed = True
                    break
                try:
                    names = tuple(sorted(os.listdir(directory)))
                except OSError:
                    tree_changed = True
                    break
                if names != directory_entries.get(directory, ()):
                    tree_changed = True
                    break

        if tree_changed:
            seen: set[str] = set()
            current_directories: Dict[str, Tuple[int, ...]] = {}
            current_entries: Dict[str, Tuple[str, ...]] = {}
            for directory, dirnames, names in os.walk(root):
                signature = self._reference_cache_directory_signature(directory)
                if signature is not None:
                    current_directories[directory] = signature
                current_entries[directory] = tuple(sorted((*dirnames, *names)))
                for name in names:
                    if not name.startswith("request_"):
                        continue
                    path = os.path.join(directory, name)
                    if self._reference_cache_file_signature(path) is None:
                        continue
                    seen.add(path)
                    candidate = refresh_file(path)
                    if candidate is not None:
                        yield candidate
            for path in list(entries):
                if path not in seen:
                    entries.pop(path, None)
            directory_signatures.clear()
            directory_signatures.update(current_directories)
            directory_entries.clear()
            directory_entries.update(current_entries)
            return

        for path in list(entries):
            if not os.path.basename(path).startswith("request_"):
                continue
            candidate = refresh_file(path)
            if candidate is not None:
                yield candidate

    def _save_or_reuse_reference_image(self, ref: ImageReference) -> str:
        """Reuse a content-addressed request cache file when possible."""
        data = bytes(ref.data or b"")
        digest = hashlib.sha256(data).hexdigest()
        mime = str(ref.mime_type or detect_mime_by_bytes(data) or "image/png")
        ext = ext_from_mime(mime)
        lock = getattr(self, "_reference_cache_lock", None)
        if lock is None:
            lock = self.__dict__.setdefault("_reference_cache_lock", threading.RLock())
        with lock, self._inflight_media_mutex():
            os.makedirs(self.generated_dir, exist_ok=True)
            entries = self._reference_cache_index_entries()
            deterministic = os.path.join(self._reference_cache_index_root, f"request_{digest}.{ext}")
            target = deterministic
            cache_hit = False

            def matches(path: str) -> bool:
                try:
                    with open(path, "rb") as handle:
                        return handle.read() == data
                except OSError:
                    return False

            if os.path.isfile(target) and matches(target):
                cache_hit = True
            else:
                entries.pop(deterministic, None)
                target = ""
                for candidate, (_, candidate_digest) in list(entries.items()):
                    if candidate_digest != digest:
                        continue
                    if matches(candidate):
                        target = candidate
                        cache_hit = True
                        break
                    entries.pop(candidate, None)
                    # The file may have been replaced without a detectable
                    # stat change (seen on some Android filesystems). Force a
                    # discovery pass before the next lookup.
                    getattr(self, "_reference_cache_directory_signatures", {}).clear()
                    getattr(self, "_reference_cache_directory_entries", {}).clear()
                if not target:
                    # Preserve legacy content reuse without rereading the
                    # complete cache on every new digest miss.
                    for candidate in self._reference_cache_candidate_paths(digest):
                        if matches(candidate):
                            target = candidate
                            cache_hit = True
                            break
                        entries.pop(candidate, None)
                    getattr(self, "_reference_cache_directory_signatures", {}).clear()
                    getattr(self, "_reference_cache_directory_entries", {}).clear()
                if not target:
                    target = deterministic
                    temp = f"{target}.{time.time_ns()}.tmp"
                    try:
                        with open(temp, "wb") as handle:
                            handle.write(data)
                        os.replace(temp, target)
                    finally:
                        try:
                            if os.path.exists(temp):
                                os.unlink(temp)
                        except OSError:
                            pass
                    signature = self._reference_cache_file_signature(target)
                    if signature is not None:
                        entries[target] = (signature, digest)
                    directory_signatures = getattr(self, "_reference_cache_directory_signatures", {})
                    directory_entries = getattr(self, "_reference_cache_directory_entries", {})
                    root_signature = self._reference_cache_directory_signature(self._reference_cache_index_root)
                    if root_signature is not None:
                        directory_signatures[self._reference_cache_index_root] = root_signature
                        try:
                            directory_entries[self._reference_cache_index_root] = tuple(
                                sorted(os.listdir(self._reference_cache_index_root))
                            )
                        except OSError:
                            directory_signatures.clear()
                            directory_entries.clear()
            self._cache_metrics().reference_lookup(hit=cache_hit)
            rel_path = self._cache_relative_path(target)
            self._register_inflight_media([rel_path])
            return rel_path

    def _save_reference_images_to_cache(self, refs: List[ImageReference]) -> List[str]:
        paths: List[str] = []
        seen: set[str] = set()
        for ref in refs:
            if not ref or not ref.data:
                continue
            if self._is_stable_reference(ref):
                continue
            path = self._save_or_reuse_reference_image(ref)
            if path and path not in seen:
                seen.add(path)
                paths.append(path)
        return paths

    def _cache_size_bytes(self) -> int:
        total, _ = self._cache_stats()
        return total

    def _cache_file_entries(self) -> List[Tuple[str, int, float]]:
        entries: List[Tuple[str, int, float]] = []
        for root, _, files in os.walk(self.generated_dir):
            for name in files:
                path = os.path.join(root, name)
                try:
                    entries.append((path, os.path.getsize(path), os.path.getmtime(path)))
                except OSError:
                    continue
        return entries

    def _cache_stats(self, file_entries: Optional[Iterable[Tuple[str, int, float]]] = None) -> Tuple[int, int]:
        """Return total bytes and regular-file count for the unified media cache."""
        entries = file_entries if file_entries is not None else self._cache_file_entries()
        return sum(size for _, size, _ in entries), len(entries)

    def _inflight_media_journal_path(self) -> str:
        data_dir = str(getattr(self, "data_dir", "") or "").strip()
        if not data_dir:
            return ""
        return os.path.join(data_dir, INFLIGHT_MEDIA_JOURNAL_FILENAME)

    def _inflight_media_mutex(self) -> threading.RLock:
        lock = getattr(self, "_inflight_media_lock", None)
        if lock is None:
            lock = self.__dict__.setdefault("_inflight_media_lock", threading.RLock())
        return lock

    def _inflight_media_state(self) -> Dict[str, float]:
        state = getattr(self, "_inflight_media", None)
        if not isinstance(state, dict):
            state = {}
            self._inflight_media = state
        return state

    def _ensure_inflight_media_loaded(self) -> None:
        """Load the reservation journal once, dropping expired entries."""
        if getattr(self, "_inflight_media_loaded", False):
            return
        self._inflight_media_loaded = True
        path = self._inflight_media_journal_path()
        if not path or not os.path.isfile(path):
            return
        data = load_json_file(path)
        entries = data.get("paths") if isinstance(data, Mapping) else None
        if not isinstance(entries, Mapping):
            return
        state = self._inflight_media_state()
        now = time.time()
        for raw_key, raw_ts in entries.items():
            key = normalize_cache_path(raw_key)
            if not key:
                continue
            try:
                timestamp = float(raw_ts or 0)
            except (TypeError, ValueError):
                timestamp = 0.0
            if timestamp <= 0 or now - timestamp > INFLIGHT_MEDIA_TTL_SECONDS:
                continue
            state[key] = max(timestamp, state.get(key, 0.0))

    def _persist_inflight_media_locked(self) -> None:
        path = self._inflight_media_journal_path()
        if not path:
            return
        try:
            save_json_file(
                path,
                {"paths": dict(self._inflight_media_state()), "updated_ts": time.time()},
            )
        except OSError:
            pass

    def _inflight_media_absolute_path(self, rel_path: str) -> str:
        try:
            return resolve_cache_path(getattr(self, "generated_dir", ""), rel_path)
        except ValueError:
            return ""

    def _inflight_media_paths(self) -> List[str]:
        """Return cache paths reserved by a request that has no record yet."""
        with self._inflight_media_mutex():
            self._ensure_inflight_media_loaded()
            state = self._inflight_media_state()
            now = time.time()
            alive: List[str] = []
            dirty = False
            for key, timestamp in list(state.items()):
                absolute = self._inflight_media_absolute_path(key)
                expired = now - float(timestamp or 0.0) > INFLIGHT_MEDIA_TTL_SECONDS
                if not absolute or expired or not os.path.isfile(absolute):
                    state.pop(key, None)
                    dirty = True
                    continue
                alive.append(key)
            if dirty:
                self._persist_inflight_media_locked()
            return alive

    def _register_inflight_media(self, paths: Iterable[Any]) -> List[str]:
        """Reserve freshly written cache media until its record is committed."""
        items = [normalize_cache_path(item) for item in (paths or [])]
        items = [item for item in items if item]
        if not items:
            return []
        with self._inflight_media_mutex():
            self._ensure_inflight_media_loaded()
            state = self._inflight_media_state()
            now = time.time()
            for item in items:
                state[item] = now
            self._persist_inflight_media_locked()
        return items

    def _release_inflight_media(self, paths: Iterable[Any]) -> None:
        """Drop reservations once a record references the media."""
        items = [normalize_cache_path(item) for item in (paths or [])]
        items = [item for item in items if item]
        if not items:
            return
        with self._inflight_media_mutex():
            self._ensure_inflight_media_loaded()
            state = self._inflight_media_state()
            removed = False
            for item in items:
                if state.pop(item, None) is not None:
                    removed = True
            if removed:
                self._persist_inflight_media_locked()

    def _asset_protected_cache_paths(self, *, strict: bool = False) -> List[str]:
        """Keep pinned assets and live canvas media during cache GC."""
        with self._records_lock:
            protected_records = [
                item
                for item in self._iter_generation_records(summary=True)
                if isinstance(item, Mapping) and (item.get("favorite") or item.get("pinned"))
            ]
        protected = collect_record_cache_paths(protected_records)
        # Both the relationship canvas and the legacy creation canvas keep
        # their own session catalogs, so include paths from each live store.
        for store_name in ("studio", "creative_canvas"):
            store = getattr(self, store_name, None)
            getter = getattr(store, "referenced_cache_paths", None)
            if not callable(getter):
                continue
            try:
                protected.extend(getter())
            except Exception:
                if strict:
                    raise
                continue
        return list(dict.fromkeys(str(path).strip() for path in protected if str(path).strip()))

    def _unreferenced_removed_media(self, removed, retained):
        protected = {self._cache_reference_key(path) for path in [*self._asset_protected_cache_paths(strict=True), *self._inflight_media_paths()]}
        return [path for path in collect_unreferenced_record_cache_paths(removed, retained) if self._cache_reference_key(path) not in protected]

    @staticmethod
    def _record_is_protected(record: Any) -> bool:
        """Pinned or favourited records survive history trimming."""
        if not isinstance(record, dict):
            return False

        def as_bool(value: Any) -> bool:
            if isinstance(value, str):
                return value.strip().lower() in {"1", "true", "yes", "on", "是", "开启"}
            return bool(value)

        return as_bool(record.get("pinned", record.get("is_pinned"))) or as_bool(
            record.get("favorite", record.get("is_favorite"))
        )

    def _trim_records_keeping_pinned(
        self, records: List[Dict[str, Any]], keep_limit: int
    ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Drop the oldest unprotected records once the limit is exceeded.

        Protected (pinned / favourite) records never count against the limit,
        so trimming always removes the oldest unprotected rows instead of
        whatever happens to sit at the tail of the list.
        """
        keep = max(1, int(keep_limit or 1))
        kept: List[Dict[str, Any]] = []
        evicted: List[Dict[str, Any]] = []
        unprotected = 0
        for record in records:
            if self._record_is_protected(record):
                kept.append(record)
                continue
            unprotected += 1
            if unprotected <= keep:
                kept.append(record)
            else:
                evicted.append(record)
        return kept, evicted

    def _record_keep_limit(self) -> int:
        """Number of retained record rows.

        The media cache limit is meant to be at least this large; otherwise the
        cache must evict files that retained records still point at.
        """
        try:
            configured = int(getattr(self.config, "image_record_keep_limit", RECORD_KEEP_LIMIT) or RECORD_KEEP_LIMIT)
        except (AttributeError, TypeError, ValueError):
            return RECORD_KEEP_LIMIT
        return max(1, configured)

    def _cache_group_keys(self, raw_groups: Mapping[str, Any]) -> Dict[str, str]:
        """Map absolute cache paths to the record group that owns them."""
        result: Dict[str, str] = {}
        for raw_path, raw_group in (raw_groups or {}).items():
            group = str(raw_group or "").strip()
            if not group:
                continue
            try:
                absolute = resolve_cache_path(getattr(self, "generated_dir", ""), raw_path)
            except ValueError:
                continue
            result[absolute] = group
        return result

    def _cache_cleanup_mutex(self) -> threading.RLock:
        lock = getattr(self, "_cache_cleanup_lock", None)
        if lock is None:
            lock = self.__dict__.setdefault("_cache_cleanup_lock", threading.RLock())
        return lock

    def _cache_cleanup_plan(self, protected_paths: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        with self._cache_cleanup_mutex():
            return self._build_cache_cleanup_plan(protected_paths)

    def _build_cache_cleanup_plan(self, protected_paths: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        """Build the shared count-and-size cleanup plan without deleting files."""
        limit_bytes = max(10, int(getattr(self.config, "image_cache_limit_mb", 200) or 200)) * 1024 * 1024
        limit_count = max(10, int(getattr(self.config, "image_cache_limit_count", 100) or 100))
        file_entries = self._cache_file_entries()
        total_bytes, total_count = self._cache_stats(file_entries)
        with self._records_lock:
            records = [dict(item) for item in self._iter_generation_records(summary=True) if isinstance(item, Mapping)]
        referenced_paths = collect_record_cache_paths(records)
        record_timestamps: Dict[str, float] = {}
        # Each record's media shares one group id so the plan evicts the request
        # image and the generated image together.  Deleting only the request
        # file used to leave a record that still showed a result while its
        # source image was already gone.
        raw_groups: Dict[str, str] = {}
        group_times: Dict[str, float] = {}
        for record in records:
            timestamp = _record_timestamp(record)
            group_id = str(record.get("id") or "").strip()
            for path in collect_record_cache_paths([record]):
                if timestamp > 0:
                    record_timestamps[path] = max(timestamp, record_timestamps.get(path, 0.0))
                if not group_id:
                    continue
                if timestamp >= group_times.get(path, float("-inf")):
                    group_times[path] = timestamp
                    raw_groups[path] = group_id
        # Orphans are still reclaimed first. Referenced media is ordered by
        # its record time, not file mtime, so an old request file cannot jump
        # ahead of newer records merely because it was written earlier.
        protected = [
            *list(protected_paths or []),
            *self._asset_protected_cache_paths(),
            # Media written for a request that has no committed record yet must
            # survive concurrent cleanups and restarts.
            *self._inflight_media_paths(),
        ]
        candidates = collect_cache_cleanup_candidates(
            self.generated_dir,
            protected,
            referenced_paths,
            record_timestamps,
            file_entries=file_entries,
        )
        groups = group_cache_cleanup_candidates(candidates, self._cache_group_keys(raw_groups))
        def cache_paths(values: Iterable[Any]) -> set[str]:
            result = set()
            for value in values:
                try:
                    result.add(resolve_cache_path(self.generated_dir, value))
                except ValueError:
                    continue
            return result

        actual_paths = cache_paths(path for path, _, _ in file_entries)
        referenced_actual = cache_paths(referenced_paths)
        protected_actual = cache_paths(protected)
        orphan_paths = actual_paths - referenced_actual - protected_actual
        entry_sizes = {os.path.abspath(path): max(0, int(size or 0)) for path, size, _ in file_entries}
        candidate_paths = cache_paths(candidates)
        planned: List[Dict[str, Any]] = []
        remaining_bytes = total_bytes
        remaining_count = total_count
        for group in groups:
            if remaining_bytes <= limit_bytes and remaining_count <= limit_count:
                break
            sizes: List[Tuple[str, int]] = []
            for path in group:
                try:
                    sizes.append((path, os.path.getsize(path)))
                except OSError:
                    continue
            if not sizes:
                continue
            # A group is deleted whole: a record either keeps all of its media
            # or loses all of it, so the monitor never shows a half-evicted row.
            for path, size in sizes:
                planned.append({"path": self._cache_relative_path(path), "size_bytes": size})
                remaining_bytes = max(0, remaining_bytes - size)
                remaining_count = max(0, remaining_count - 1)
        # The preview token lets the UI confirm the exact plan it showed to
        # the user.  It contains only relative paths, sizes and limits; no
        # prompt or other sensitive record data is exposed.
        token_payload = {
            "limit_bytes": limit_bytes,
            "limit_count": limit_count,
            "total_bytes": total_bytes,
            "total_count": total_count,
            "would_delete": planned,
        }
        plan_token = hashlib.sha256(
            json.dumps(token_payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:32]
        scan_metrics = {
            "total_count": total_count,
            "total_bytes": total_bytes,
            "referenced_count": len(actual_paths & referenced_actual),
            "referenced_bytes": sum(entry_sizes.get(path, 0) for path in actual_paths & referenced_actual),
            "protected_count": len(actual_paths & protected_actual),
            "protected_bytes": sum(entry_sizes.get(path, 0) for path in actual_paths & protected_actual),
            "orphan_count": len(orphan_paths),
            "orphan_bytes": sum(entry_sizes.get(path, 0) for path in orphan_paths),
            "candidate_count": len(candidate_paths),
            "candidate_bytes": sum(entry_sizes.get(path, 0) for path in candidate_paths),
            "would_delete_count": len(planned),
            "would_delete_bytes": sum(max(0, int(item.get("size_bytes") or 0)) for item in planned),
        }
        self._cache_metrics().cleanup_scan(scan_metrics)
        return {
            "limit_bytes": limit_bytes,
            "limit_count": limit_count,
            "total_bytes": total_bytes,
            "total_count": total_count,
            "remaining_bytes": remaining_bytes,
            "remaining_count": remaining_count,
            "would_delete_bytes": total_bytes - remaining_bytes,
            "would_delete_count": total_count - remaining_count,
            "would_delete": planned,
            "plan_token": plan_token,
            **scan_metrics,
        }

    def _cleanup_image_cache_if_needed(
        self,
        protected_paths: Optional[Iterable[str]] = None,
        *,
        plan: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        with self._cache_cleanup_mutex():
            return self._execute_image_cache_cleanup(protected_paths, plan=plan)

    def _execute_image_cache_cleanup(
        self,
        protected_paths: Optional[Iterable[str]] = None,
        *,
        plan: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Execute a cleanup plan, or build one for automatic garbage collection.

        Web confirmation passes the already validated preview plan so the
        execution cannot silently switch to a newly computed candidate set.
        Automatic callers omit ``plan`` and retain the existing behavior.
        """
        cleanup_plan = dict(plan) if isinstance(plan, Mapping) else self._cache_cleanup_plan(protected_paths)
        planned_items = cleanup_plan.get("would_delete") or []
        if isinstance(plan, Mapping):
            # A token authenticates the preview, but it cannot prevent an
            # external writer from replacing a file between validation and
            # deletion. Preflight every confirmed item so execution only
            # starts when the signed path/size snapshot is still present.
            for item in planned_items:
                if not isinstance(item, Mapping):
                    raise ValueError("缓存清理计划无效，请重新预览")
                rel_path = str(item.get("path") or "")
                try:
                    absolute = self._cache_absolute_path(rel_path)
                    current_size = os.path.getsize(absolute)
                except (OSError, ValueError):
                    raise ValueError("缓存内容已变化，请重新预览后再确认清理") from None
                try:
                    expected_size = int(item.get("size_bytes"))
                except (TypeError, ValueError):
                    raise ValueError("缓存清理计划无效，请重新预览") from None
                if current_size != expected_size:
                    raise ValueError("缓存内容已变化，请重新预览后再确认清理")
        deleted: List[str] = []
        deleted_bytes = 0
        for item in planned_items:
            rel_path = str(item.get("path") or "")
            try:
                item_size = max(0, int(item.get("size_bytes") or 0))
            except (TypeError, ValueError):
                item_size = 0
            try:
                os.remove(self._cache_absolute_path(rel_path))
                deleted.append(rel_path)
                deleted_bytes += item_size
            except (OSError, ValueError):
                if isinstance(plan, Mapping):
                    raise ValueError("缓存内容已变化，请重新预览后再确认清理") from None
                continue
        total_bytes, total_count = self._cache_stats()
        result = {
            "limit_bytes": cleanup_plan.get("limit_bytes", 0),
            "limit_count": cleanup_plan.get("limit_count", 0),
            "initial_total_bytes": cleanup_plan.get("total_bytes", total_bytes),
            "initial_total_count": cleanup_plan.get("total_count", total_count),
            "total_bytes": total_bytes,
            "total_count": total_count,
            "deleted": deleted,
            "deleted_count": len(deleted),
            "deleted_bytes": deleted_bytes,
            "would_delete_count": cleanup_plan.get("would_delete_count", len(planned_items)),
            "would_delete_bytes": cleanup_plan.get(
                "would_delete_bytes",
                sum(
                    max(0, int(item.get("size_bytes") or 0))
                    for item in planned_items
                    if isinstance(item, Mapping)
                ),
            ),
            "failed_delete_count": max(0, len(planned_items) - len(deleted)),
        }
        self._cache_metrics().cleanup_result(result)
        return result

    def get_cache_cleanup_preview(self, protected_paths: Optional[Iterable[str]] = None) -> Dict[str, Any]:
        """Return a dry-run cache cleanup plan without deleting files."""
        return self._cache_cleanup_plan(protected_paths)

    def cleanup_image_cache_from_web(self, *, confirm: bool = False, plan_token: str = "") -> Dict[str, Any]:
        """Preview or execute the current orphan-cache cleanup plan.

        Manual cleanup is deliberately limited to the same protected,
        count/size-aware candidates used by automatic GC.  A confirmation
        token prevents a stale UI preview from silently deleting a different
        set of files after the cache changed.
        """
        plan = self._cache_cleanup_plan()
        if not confirm:
            return {"requires_confirmation": bool(plan.get("would_delete")), "preview": plan}
        token = str(plan_token or "").strip()
        # An empty token is accepted only when the current plan is empty. A
        # stale non-empty token must still be rejected if the cache changed
        # enough that no deletion is currently needed.
        current_token = str(plan.get("plan_token") or "")
        if token and token != current_token:
            raise ValueError("缓存内容已变化，请重新预览后再确认清理")
        if plan.get("would_delete") and token != current_token:
            raise ValueError("缓存内容已变化，请重新预览后再确认清理")
        # Execute the exact plan whose token was validated above. Do not
        # recalculate candidates after confirmation, otherwise a concurrent
        # cache change could delete files that were not shown in the preview.
        result = self._cleanup_image_cache_if_needed(plan=plan)
        return {"confirmed": True, "preview": plan, "result": result}

    def clear_channel_health(self, channel: str = "") -> Dict[str, Any]:
        with self._channel_health_lock:
            if channel:
                self._channel_health.pop(str(channel).strip(), None)
            else:
                self._channel_health.clear()
            return self.get_channel_health()

    def get_channel_health(self) -> Dict[str, Any]:
        now = time.time()
        with self._channel_health_lock:
            result: Dict[str, Any] = {}
            for name, raw_state in self._channel_health.items():
                state = dict(raw_state)
                attempts = max(0, int(state.get("attempts") or 0))
                successes = max(0, int(state.get("successes") or 0))
                elapsed = max(0.0, float(state.get("total_elapsed_seconds") or 0))
                cooldown_until = max(0.0, float(state.get("cooldown_until") or 0))
                remaining = max(0, int(round(cooldown_until - now)))
                state["success_rate"] = round(successes / attempts, 4) if attempts else None
                state["average_elapsed_seconds"] = round(elapsed / attempts, 2) if attempts else 0.0
                state["cooling_down"] = remaining > 0
                state["cooldown_remaining_seconds"] = remaining
                result[name] = state
            return result

    def _select_healthy_generation_targets(self, targets: Iterable[Any]) -> Tuple[List[Any], List[Dict[str, Any]]]:
        """Skip cooling channels, including when no target remains available."""
        items = list(targets or [])
        if not items:
            return [], []
        now = time.time()
        lock = getattr(self, "_channel_health_lock", None)
        health = getattr(self, "_channel_health", {})
        if lock is None or not isinstance(health, dict):
            states: Dict[str, Dict[str, Any]] = {}
        else:
            with lock:
                states = {name: dict(state) for name, state in health.items()}

        available: List[Any] = []
        cooling: List[Tuple[int, Any, float]] = []
        for index, target in enumerate(items):
            channel = str(getattr(target, "channel_name", "") or "").strip()
            cooldown_until = float((states.get(channel) or {}).get("cooldown_until") or 0)
            if channel and cooldown_until > now:
                cooling.append((index, target, cooldown_until))
            else:
                available.append(target)

        selected = available
        skipped: List[Dict[str, Any]] = []
        for _, target, cooldown_until in cooling:
            remaining = max(1, int(round(cooldown_until - now)))
            label = redact_sensitive_text(str(getattr(target, "label", "") or ""))
            skipped.append(
                {
                    "channel": redact_sensitive_text(str(getattr(target, "channel_name", "") or "")),
                    "model": redact_sensitive_text(str(getattr(target, "model", "") or "")),
                    "label": label,
                    "success": False,
                    "error": f"渠道冷却中，已跳过（约 {remaining}s 后恢复）",
                    "error_user_message": f"渠道冷却中，已跳过（约 {remaining}s 后恢复）",
                    "error_category": "cooldown",
                    "retryable": True,
                    "retry_action": "next_model",
                    "cooldown_remaining_seconds": remaining,
                }
            )
        return selected, skipped

    def _record_channel_health(
        self,
        attempts: Iterable[Mapping[str, Any]],
        *,
        media_type: str = "image",
        trace_id: str = "",
    ) -> None:
        now = time.time()
        safe_trace_id = redact_sensitive_text(str(trace_id or "").strip())[:80]
        lock = self._channel_health_history_mutex()
        with lock:
            history = self._load_channel_health_history(copy_rows=False)
            for attempt in attempts:
                channel = str(attempt.get("channel") or "").strip()
                if not channel:
                    continue
                category = str(attempt.get("error_category") or "").strip()
                # A cooldown skip never contacted the provider and must not
                # alter failure streaks or count as a real health sample.
                if category in {"cooldown", "model_concurrency"}:
                    continue
                success = bool(attempt.get("success"))
                with self._channel_health_lock:
                    state = self._channel_health.setdefault(
                        channel,
                        {
                            "consecutive_failures": 0,
                            "last_error_category": "",
                            "attempts": 0,
                            "successes": 0,
                            "failures": 0,
                            "total_elapsed_seconds": 0.0,
                        },
                    )
                    state["attempts"] = int(state.get("attempts") or 0) + 1
                    try:
                        state["total_elapsed_seconds"] = float(state.get("total_elapsed_seconds") or 0) + max(
                            0.0, float(attempt.get("elapsed_seconds") or 0)
                        )
                    except (TypeError, ValueError):
                        pass
                    if success:
                        state["successes"] = int(state.get("successes") or 0) + 1
                        state["consecutive_failures"] = 0
                        state["last_success_ts"] = now
                        state.pop("cooldown_until", None)
                    else:
                        state["failures"] = int(state.get("failures") or 0) + 1
                        state["last_error_category"] = category
                        state["last_error"] = redact_sensitive_text(
                            str(attempt.get("error_user_message") or attempt.get("error") or "")
                        )[:240]
                        state["last_error_ts"] = now
                        if category not in CHANNEL_COOLDOWN_ERROR_CATEGORIES:
                            state["consecutive_failures"] = 0
                        else:
                            state["consecutive_failures"] = int(state.get("consecutive_failures") or 0) + 1
                            if state["consecutive_failures"] >= CHANNEL_COOLDOWN_FAILURE_THRESHOLD:
                                state["cooldown_until"] = now + CHANNEL_COOLDOWN_SECONDS
                history_row = {
                        "timestamp": now,
                        "channel": redact_sensitive_text(channel)[:160],
                        "model": redact_sensitive_text(str(attempt.get("model") or ""))[:180],
                        "label": redact_sensitive_text(str(attempt.get("label") or ""))[:220],
                        "provider_type": redact_sensitive_text(str(attempt.get("provider_type") or ""))[:80],
                        "media_type": str(media_type or "image").strip().lower() or "image",
                        "success": success,
                        "elapsed_seconds": round(max(0.0, float(attempt.get("elapsed_seconds") or 0)), 2),
                        "error_category": category[:64],
                    }
                if safe_trace_id:
                    history_row["trace_id"] = safe_trace_id
                history.append(history_row)
            if len(history) > CHANNEL_HEALTH_HISTORY_LIMIT:
                history = history[-CHANNEL_HEALTH_HISTORY_LIMIT:]
            path = self._channel_health_history_path()
            if path:
                try:
                    save_json_file(path, {"version": 1, "events": history})
                    try:
                        stat_result = os.stat(path)
                        self._channel_health_history_signature = (
                            int(stat_result.st_mtime_ns), int(stat_result.st_size)
                        )
                    except OSError:
                        self._channel_health_history_signature = None
                    self._channel_health_history_cache = history
                except Exception:
                    pass
