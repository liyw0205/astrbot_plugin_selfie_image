"""User-managed clothing references used by the daily selfie schedule.

The wardrobe is deliberately independent from generated-image records.  Items
are small metadata entries backed by their own image files so cache cleanup or
record pruning cannot remove a user's source clothing image.
"""

from __future__ import annotations

import datetime as _datetime
import copy
import hashlib
from io import BytesIO
import json
import os
import stat
import threading
import time
import zipfile
from dataclasses import asdict, dataclass, field
from functools import wraps
from pathlib import Path
from typing import Any, Iterable, Optional

from ..core.providers import ImageReference
from ..core.utils import (
    DEFAULT_MAX_ANIMATION_FRAMES,
    DEFAULT_MAX_IMAGE_DIMENSION,
    DEFAULT_MAX_IMAGE_PIXELS,
    IMAGE_EXTENSIONS,
    detect_mime_by_bytes,
    ext_from_mime,
    image_geometry_error,
    looks_like_image_bytes,
    normalize_image_mime,
)


WARDROBE_SCHEMA_VERSION = 3
DEFAULT_RECENT_DAYS = 7
MAX_NAME_LENGTH = 120
MAX_DESCRIPTION_LENGTH = 600
MAX_TAGS = 16
MAX_TAG_LENGTH = 80
MAX_WARDROBE_ARCHIVE_BYTES = 16 * 1024 * 1024
MAX_WARDROBE_ARCHIVE_FILES = 500
MAX_WARDROBE_ARCHIVE_IMAGES = 200
MAX_WARDROBE_ARCHIVE_UNPACKED_BYTES = 128 * 1024 * 1024
WARDROBE_CATEGORIES = {
    "unclassified": "未分类",
    "daily": "日常",
    "formal": "正式",
    "outdoor": "户外",
    "sports": "运动",
    "home": "居家",
    "sleep": "睡衣",
    "special": "特殊场合",
}


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _tags(value: Any) -> list[str]:
    if isinstance(value, str):
        values: Iterable[Any] = value.replace("，", ",").split(",")
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        values = []
    result: list[str] = []
    for raw in values:
        tag = _text(raw, MAX_TAG_LENGTH)
        if tag and tag not in result:
            result.append(tag)
        if len(result) >= MAX_TAGS:
            break
    return result


def normalize_wardrobe_category(value: Any) -> str:
    category = str(value or "").strip().lower()
    return category if category in WARDROBE_CATEGORIES else "unclassified"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


def _synchronized(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return locked


@dataclass(slots=True)
class WardrobeItem:
    id: str
    name: str
    path: str
    mime_type: str
    sha256: str
    description: str = ""
    tags: list[str] = field(default_factory=list)
    category: str = "unclassified"
    enabled: bool = True
    created_at: str = ""
    last_used_date: str = ""
    sort_order: int = 0

    @classmethod
    def from_dict(cls, value: Any) -> Optional["WardrobeItem"]:
        if not isinstance(value, dict):
            return None
        item_id = _text(value.get("id"), 80)
        name = _text(value.get("name") or value.get("title") or item_id, MAX_NAME_LENGTH)
        path = _text(value.get("path"), 260)
        digest = _text(value.get("sha256") or value.get("digest"), 64).lower()
        if not item_id or not name or not path or len(digest) != 64:
            return None
        return cls(
            id=item_id,
            name=name,
            path=path,
            mime_type=normalize_image_mime(value.get("mime_type") or "image/png"),
            sha256=digest,
            description=_text(value.get("description"), MAX_DESCRIPTION_LENGTH),
            tags=_tags(value.get("tags")),
            category=normalize_wardrobe_category(value.get("category")),
            enabled=bool(value.get("enabled", True)),
            created_at=_text(value.get("created_at"), 40),
            last_used_date=_text(value.get("last_used_date"), 20),
            sort_order=(value["sort_order"] if type(value.get("sort_order")) is int else 0),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class WardrobeStore:
    """Atomic metadata store and source-image manager for wardrobe items."""

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        *,
        max_bytes: int = 25 * 1024 * 1024,
        max_dimension: int = DEFAULT_MAX_IMAGE_DIMENSION,
        max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
        max_frames: int = DEFAULT_MAX_ANIMATION_FRAMES,
        recent_days: int = DEFAULT_RECENT_DAYS,
    ) -> None:
        self.root = Path(data_dir) / "wardrobe"
        self.metadata_path = self.root / "metadata.json"
        self.max_bytes = max(1, int(max_bytes))
        self.max_dimension = max(1, int(max_dimension))
        self.max_pixels = max(1, int(max_pixels))
        self.max_frames = max(1, int(max_frames))
        self.recent_days = max(0, int(recent_days))
        self._lock = threading.RLock()
        self.items: dict[str, WardrobeItem] = {}
        self._storage_status: dict[str, Any] = {"ok": True, "status": "missing", "source": str(self.metadata_path)}
        self._storage_blocked = False
        self.load()

    @_synchronized
    def load(self) -> None:
        previous = self._snapshot_state() if hasattr(self, "selection_mode") else None
        self.items = {}
        self.selection_mode = "random"
        self.last_auto_order = 0
        self.selection_date = ""
        self.selection_id = ""
        self.manual_date = ""
        self.manual_id = ""
        if not self.metadata_path.exists():
            self._storage_status = {"ok": True, "status": "missing", "source": str(self.metadata_path)}
            self._storage_blocked = False
            return
        try:
            raw = json.loads(self.metadata_path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            self._storage_status = {"ok": False, "status": "corrupt", "error": type(exc).__name__, "source": str(self.metadata_path)}
            self._storage_blocked = True
            if previous is not None:
                self._restore_state(previous)
            return
        except (OSError, UnicodeError, TypeError) as exc:
            self._storage_status = {"ok": False, "status": "unreadable", "error": type(exc).__name__, "source": str(self.metadata_path)}
            self._storage_blocked = True
            if previous is not None:
                self._restore_state(previous)
            return
        if not isinstance(raw, (dict, list)):
            self._storage_status = {"ok": False, "status": "invalid_schema", "error": "expected_object_or_array", "source": str(self.metadata_path)}
            self._storage_blocked = True
            if previous is not None:
                self._restore_state(previous)
            return
        self._storage_status = {"ok": True, "status": "ok", "source": str(self.metadata_path)}
        self._storage_blocked = False
        values = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(values, list):
            return
        if isinstance(raw, dict):
            self.selection_mode = "sequential" if raw.get("selection_mode") == "sequential" else "random"
            state = raw.get("selection_state")
            if isinstance(state, dict):
                position = state.get("last_auto_order")
                self.last_auto_order = max(0, position) if type(position) is int else 0
                for key in ("selection_date", "selection_id", "manual_date", "manual_id"):
                    setattr(self, key, _text(state.get(key), 80))
        last_order = 0
        for value in values:
            item = WardrobeItem.from_dict(value)
            if item and item.id not in self.items:
                # Legacy metadata already has a display order; retain it on migration.
                item.sort_order = max(last_order + 1, item.sort_order)
                last_order = item.sort_order
                self.items[item.id] = item

    def _snapshot_state(self) -> tuple[dict[str, WardrobeItem], dict[str, Any]]:
        return copy.deepcopy(self.items), {
            key: getattr(self, key, "")
            for key in ("selection_mode", "last_auto_order", "selection_date", "selection_id", "manual_date", "manual_id")
        }

    def _restore_state(self, snapshot: tuple[dict[str, WardrobeItem], dict[str, Any]]) -> None:
        items, state = snapshot
        self.items = items
        for key, value in state.items():
            setattr(self, key, value)

    def _commit_or_restore(self, snapshot: tuple[dict[str, WardrobeItem], dict[str, Any]]) -> None:
        try:
            self.save()
        except Exception:
            self._restore_state(snapshot)
            raise

    def storage_status(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._storage_status)

    @_synchronized
    def save(self) -> None:
        if self._storage_blocked:
            raise RuntimeError("衣橱存储读取失败，已停止覆盖原文件")
        self.root.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": WARDROBE_SCHEMA_VERSION,
            "selection_mode": self.selection_mode,
            "selection_state": {
                key: getattr(self, key)
                for key in ("last_auto_order", "selection_date", "selection_id", "manual_date", "manual_id")
            },
            "items": [item.to_dict() for item in self.list_items(include_disabled=True)],
        }
        temp = self.metadata_path.with_name(f"{self.metadata_path.name}.{time.time_ns()}.tmp")
        try:
            temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(self.metadata_path)
            self._storage_status = {"ok": True, "status": "ok", "error": "", "source": str(self.metadata_path)}
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    @_synchronized
    def list_items(self, *, include_disabled: bool = True) -> list[WardrobeItem]:
        values = [item for item in self.items.values() if include_disabled or item.enabled]
        return sorted(values, key=lambda item: item.sort_order)

    @_synchronized
    def get(self, item_id: str) -> Optional[WardrobeItem]:
        return self.items.get(str(item_id or "").strip())

    def resolve_path(self, item: WardrobeItem | str) -> Path:
        value = item if isinstance(item, WardrobeItem) else self.get(str(item))
        if value is None:
            raise ValueError("衣橱服装不存在")
        path = (self.root / value.path).resolve()
        root = self.root.resolve()
        if path != root and root not in path.parents:
            raise ValueError("衣橱图片路径无效")
        return path

    def _validate_data(self, data: bytes, mime_type: str = "") -> str:
        if not data:
            raise ValueError("衣橱图片为空")
        if len(data) > self.max_bytes:
            raise ValueError(f"衣橱图片过大，最大允许 {self.max_bytes} bytes")
        if not looks_like_image_bytes(data):
            raise ValueError("衣橱仅支持图片文件")
        geometry_error = image_geometry_error(
            data,
            max_dimension=self.max_dimension,
            max_pixels=self.max_pixels,
            max_frames=self.max_frames,
        )
        if geometry_error:
            raise ValueError(f"衣橱图片尺寸或动画帧数超限：{geometry_error}")
        detected = detect_mime_by_bytes(data)
        return normalize_image_mime(mime_type or detected, detected or "image/png")

    @_synchronized
    def add(
        self,
        data: bytes,
        mime_type: str = "",
        *,
        name: str = "",
        description: str = "",
        tags: Any = None,
    ) -> WardrobeItem:
        mime = self._validate_data(data, mime_type)
        digest = hashlib.sha256(data).hexdigest()
        for item in self.items.values():
            if item.sha256 == digest:
                # Updating metadata on a duplicate is explicit and predictable:
                # an omitted name never erases the existing label.
                snapshot = self._snapshot_state()
                changed = False
                if name and _text(name, MAX_NAME_LENGTH) != item.name:
                    item.name = _text(name, MAX_NAME_LENGTH)
                    changed = True
                if description is not None and str(description).strip() and _text(description, MAX_DESCRIPTION_LENGTH) != item.description:
                    item.description = _text(description, MAX_DESCRIPTION_LENGTH)
                    changed = True
                parsed_tags = _tags(tags)
                if parsed_tags and parsed_tags != item.tags:
                    item.tags = parsed_tags
                    changed = True
                if changed:
                    self._commit_or_restore(snapshot)
                return item

        item_id = f"wardrobe_{digest[:16]}"
        ext = ext_from_mime(mime)
        filename = f"{item_id}.{ext}"
        path = self.root / filename
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self.root / f".{filename}.{time.time_ns()}.tmp"
        try:
            temp.write_bytes(data)
            temp.replace(path)
            item = WardrobeItem(
                id=item_id,
                name=_text(name or f"衣橱服装 {len(self.items) + 1}", MAX_NAME_LENGTH),
                path=filename,
                mime_type=mime,
                sha256=digest,
                description=_text(description, MAX_DESCRIPTION_LENGTH),
                tags=_tags(tags),
                created_at=_now(),
                sort_order=max(self.last_auto_order, *(value.sort_order for value in self.items.values()), 0) + 1,
            )
            self.items[item.id] = item
            try:
                self.save()
            except Exception:
                self.items.pop(item.id, None)
                path.unlink(missing_ok=True)
                raise
            return item
        finally:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass

    def add_archive(
        self,
        data: bytes,
        *,
        name: str = "",
        description: str = "",
        tags: Any = None,
    ) -> tuple[list[WardrobeItem], list[str]]:
        """Import supported image files from a bounded ZIP without extracting paths."""
        if not data or len(data) > MAX_WARDROBE_ARCHIVE_BYTES:
            raise ValueError("衣橱图片压缩包为空或超过 16MB")
        try:
            archive = zipfile.ZipFile(BytesIO(data))
        except (OSError, zipfile.BadZipFile) as exc:
            raise ValueError("不是有效的 ZIP 压缩包") from exc

        with archive:
            entries = archive.infolist()
            if len(entries) > MAX_WARDROBE_ARCHIVE_FILES:
                raise ValueError(f"压缩包文件数超过限制（最多 {MAX_WARDROBE_ARCHIVE_FILES} 个）")
            unpacked_size = sum(info.file_size for info in entries if not info.is_dir())
            if unpacked_size > MAX_WARDROBE_ARCHIVE_UNPACKED_BYTES:
                raise ValueError("压缩包解压后超过 128MB")
            image_entries = []
            for info in entries:
                filename = info.filename.replace("\\", "/").rsplit("/", 1)[-1]
                extension = Path(filename).suffix.lower()
                mode = info.external_attr >> 16
                if (info.is_dir() or extension not in IMAGE_EXTENSIONS
                        or stat.S_ISLNK(mode)):
                    continue
                image_entries.append((info, filename))
            if len(image_entries) > MAX_WARDROBE_ARCHIVE_IMAGES:
                raise ValueError(f"压缩包图片数超过限制（最多 {MAX_WARDROBE_ARCHIVE_IMAGES} 张）")
            if not image_entries:
                raise ValueError("压缩包内没有受支持的图片")

            added: list[WardrobeItem] = []
            skipped: list[str] = []
            for index, (info, filename) in enumerate(image_entries, 1):
                display_name = filename[:MAX_NAME_LENGTH] or f"图片 {index}"
                if info.file_size > self.max_bytes:
                    skipped.append(f"{display_name}：图片超过大小限制")
                    continue
                try:
                    with archive.open(info) as source:
                        image = source.read(self.max_bytes + 1)
                    if len(image) > self.max_bytes:
                        skipped.append(f"{display_name}：图片超过大小限制")
                        continue
                except (OSError, RuntimeError, zipfile.BadZipFile, EOFError) as exc:
                    skipped.append(f"{display_name}：压缩包条目读取失败（{type(exc).__name__}）")
                    continue
                item_name = f"{_text(name, MAX_NAME_LENGTH - 6)} {index}" if name else Path(filename).stem
                try:
                    added.append(self.add(image, name=item_name, description=description, tags=tags))
                except ValueError as exc:
                    skipped.append(f"{display_name}：{str(exc)[:100]}")
            return added, skipped

    @_synchronized
    def update(
        self,
        item_id: str,
        *,
        name: Any = None,
        description: Any = None,
        tags: Any = None,
        category: Any = None,
        enabled: Any = None,
    ) -> WardrobeItem:
        item = self.get(item_id)
        if item is None:
            raise ValueError("衣橱服装不存在")
        snapshot = self._snapshot_state()
        if name is not None:
            value = _text(name, MAX_NAME_LENGTH)
            if value:
                item.name = value
        if description is not None:
            item.description = _text(description, MAX_DESCRIPTION_LENGTH)
        if tags is not None:
            item.tags = _tags(tags)
        if category is not None:
            item.category = normalize_wardrobe_category(category)
        if enabled is not None:
            item.enabled = bool(enabled)
        self._commit_or_restore(snapshot)
        return item

    def set_enabled(self, item_id: str, enabled: bool) -> WardrobeItem:
        return self.update(item_id, enabled=bool(enabled))

    @_synchronized
    def set_category(self, item_id: str, category: str) -> WardrobeItem:
        return self.update(item_id, category=category)

    @_synchronized
    def reset_categories(self) -> int:
        snapshot = self._snapshot_state()
        changed = 0
        for item in self.items.values():
            if item.category != "unclassified":
                item.category = "unclassified"
                changed += 1
        if changed:
            self._commit_or_restore(snapshot)
        return changed

    @_synchronized
    def remove(self, item_id: str) -> WardrobeItem:
        item = self.get(item_id)
        if item is None:
            raise ValueError("衣橱服装不存在")
        snapshot = self._snapshot_state()
        self.items.pop(item.id, None)
        try:
            path = self.resolve_path(item)
        except ValueError:
            path = None
        # Commit metadata first. If the file is locked, the source image is
        # retained and the in-memory item is restored for a safe retry.
        self._commit_or_restore(snapshot)
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                # An orphan source image is safer than a metadata reference to
                # a missing image and can be cleaned up on a later maintenance pass.
                pass
        return item

    @_synchronized
    def read(self, item: WardrobeItem | str) -> tuple[bytes, str]:
        value = item if isinstance(item, WardrobeItem) else self.get(str(item))
        if value is None:
            raise ValueError("衣橱服装不存在")
        path = self.resolve_path(value)
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise ValueError("衣橱图片文件不可读") from exc
        if hashlib.sha256(data).hexdigest() != value.sha256:
            raise ValueError("衣橱图片校验失败")
        return data, value.mime_type

    def image_reference(self, item: WardrobeItem | str) -> Optional[ImageReference]:
        value = item if isinstance(item, WardrobeItem) else self.get(str(item))
        if value is None or not value.enabled:
            return None
        try:
            data, mime = self.read(value)
        except ValueError:
            return None
        return ImageReference(data=data, mime_type=mime, source_url=str(self.resolve_path(value)))

    def _recent_ids(self, date: str) -> set[str]:
        if self.recent_days <= 0:
            return set()
        try:
            current = _datetime.date.fromisoformat(str(date))
        except (TypeError, ValueError):
            return set()
        result: set[str] = set()
        for item in self.items.values():
            if not item.last_used_date:
                continue
            try:
                used = _datetime.date.fromisoformat(item.last_used_date)
            except ValueError:
                continue
            age = (current - used).days
            if 0 <= age <= self.recent_days:
                result.add(item.id)
        return result

    @_synchronized
    def select_for_date(
        self,
        date: str,
        *,
        categories: Optional[Iterable[str]] = None,
        avoid_id: str = "",
        force_new: bool = False,
    ) -> Optional[WardrobeItem]:
        allowed_categories = {normalize_wardrobe_category(item) for item in categories or []}
        enabled = [
            item for item in self.list_items(include_disabled=False)
            if not allowed_categories or item.category in allowed_categories
        ]
        if not enabled:
            return None

        def readable(item):
            try:
                self.read(item)
            except ValueError:
                return False
            return True

        available = {item.id: item for item in enabled}
        manual = available.get(self.manual_id) if not allowed_categories and self.manual_date == str(date) else None
        if manual and readable(manual):
            return manual
        cached = available.get(self.selection_id) if self.selection_date == str(date) and not force_new else None
        if cached and readable(cached):
            return cached
        current_id = str(avoid_id or "").strip()
        eligible = [item for item in enabled if not force_new or item.id != current_id]
        if self.selection_mode == "sequential":
            candidates = [item for item in eligible if item.sort_order > self.last_auto_order]
            candidates += [item for item in eligible if item.sort_order <= self.last_auto_order]
        else:
            recent = self._recent_ids(str(date))
            preferred = [item for item in eligible if item.id not in recent]
            candidates = preferred or eligible
            digest = hashlib.sha256(str(date).encode("utf-8")).digest()
            if candidates:
                index = int.from_bytes(digest[:8], "big") % len(candidates)
                candidates = candidates[index:] + candidates[:index]
            if preferred:
                candidates += [item for item in eligible if item.id in recent]
        if force_new and current_id in available:
            candidates.append(available[current_id])
        return next((item for item in candidates if readable(item)), None)

    @_synchronized
    def mark_used(self, item_id: str, date: str) -> WardrobeItem:
        item = self.get(item_id)
        if item is None:
            raise ValueError("衣橱服装不存在")
        snapshot = self._snapshot_state()
        item.last_used_date = _text(date, 20)
        if not (self.manual_date == str(date) and self.manual_id == item.id):
            self.last_auto_order = item.sort_order
            self.selection_date = str(date)
            self.selection_id = item.id
        self._commit_or_restore(snapshot)
        return item

    @_synchronized
    def set_selection_mode(self, mode: str) -> None:
        if mode not in {"random", "sequential"}:
            raise ValueError("衣橱轮换方式只能是 random 或 sequential")
        snapshot = self._snapshot_state()
        self.selection_mode = mode
        self._commit_or_restore(snapshot)

    @_synchronized
    def select_today(self, item_id: str, date: str) -> WardrobeItem:
        item = self.get(item_id)
        if item is None or not item.enabled:
            raise ValueError("请选择已启用的衣橱服装")
        self.read(item)
        snapshot = self._snapshot_state()
        self.manual_date = str(date)
        self.manual_id = item.id
        self._commit_or_restore(snapshot)
        return item

    @_synchronized
    def summary(self, *, current_id: str = "", date: str = "") -> dict[str, Any]:
        current = self.get(current_id) if current_id else None
        return {
            "items": [item.to_dict() for item in self.list_items()],
            "enabled_count": sum(1 for item in self.items.values() if item.enabled),
            "current_item_id": current.id if current else "",
            "current_item_name": current.name if current else "",
            "selection_mode": self.selection_mode,
            "categories": dict(WARDROBE_CATEGORIES),
            "manual_today": bool(date and self.manual_date == date and current and self.manual_id == current.id),
            "max_image_bytes": self.max_bytes,
            "max_archive_bytes": MAX_WARDROBE_ARCHIVE_BYTES,
        }
