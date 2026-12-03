"""Media reads and task evidence remain usable after moving a backup."""

import copy
import json
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrbot_plugin_selfie_image.core.utils import (
    collect_unreferenced_record_cache_paths,
    safe_delete_relative_files,
)
from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin
from astrbot_plugin_selfie_image.generation.storage_consistency import inspect_storage_consistency
from astrbot_plugin_selfie_image.features.backup_manager import BackupManager
from astrbot_plugin_selfie_image.scripts import backup_restore
from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin


PNG = b"\x89PNG\r\n\x1a\nportable-image"


class Storage(GenerationStoreMixin, WebTaskMixin):
    pass


def _store(root):
    store = Storage()
    store.data_dir = str(root)
    store.generated_dir = str(root / "image_cache")
    store.media_sources_dir = str(root / "media_sources")
    store.tasks_path = str(root / "generation_tasks.json")
    store.records_path = str(root / "generation_records.json")
    store._records_lock = threading.RLock()
    store._web_task_lock = threading.RLock()
    store._records = []
    store._web_tasks = {}
    store.config = SimpleNamespace(image_cache_limit_mb=10, image_cache_limit_count=10)
    store._log_task_lifecycle_event = Mock()
    store._log_task_notification_event = Mock()
    Path(store.generated_dir).mkdir(parents=True, exist_ok=True)
    return store


def _task(path):
    return {
        "task_id": "task-1", "status": "delivery_failed", "delivery_failed": True,
        "requested_count": 1, "succeeded_count": 1, "record_ids": ["record-1"],
        "result": {
            "success": False, "generation_success": True, "delivery_failed": True,
            "requested_count": 1, "succeeded_count": 1, "files": [path],
        },
    }


def _wait_backup(manager, task):
    for _ in range(500):
        result = manager.task(task["task_id"])
        if result["status"] in {"completed", "failed", "cancelled"}:
            assert result["status"] == "completed", result
            return result["result"]
        time.sleep(0.005)
    raise AssertionError("backup task did not finish")


@pytest.mark.parametrize("prefix", [
    "/retired/linux/data/image_cache/", "C:\\old\\data\\image_cache\\",
    "\\\\server\\share\\data\\image_cache\\",
])
def test_task_snapshot_writes_portable_paths_without_changing_live_files(tmp_path, prefix):
    store = _store(tmp_path)
    task = _task(prefix + "nested/output.png")
    task["request_image_paths"] = ["nested\\reference.png"]
    task["result"]["request_data"] = {"prompt": prefix, "request_image_paths": ["nested\\reference.png"]}
    store._web_tasks = {"task-1": task}
    before = copy.deepcopy(task)
    store._persist_web_tasks_locked()
    saved = json.loads(Path(store.tasks_path).read_text(encoding="utf-8"))["tasks"]["task-1"]
    assert saved["result"]["files"] == ["nested/output.png"]
    assert saved["request_image_paths"] == ["nested/reference.png"]
    assert saved["result"]["request_data"] == {"prompt": prefix, "request_image_paths": ["nested/reference.png"]}
    assert task == before


@pytest.mark.parametrize("prefix", [
    "/retired/linux/data/image_cache/", "C:\\old\\data\\image_cache\\",
    "\\\\server\\share\\data\\image_cache\\",
])
@pytest.mark.parametrize("backend", ["offline", "online"])
def test_legacy_backup_relocates_task_files_and_reads_nested_media(tmp_path, prefix, backend):
    source = tmp_path / "source"
    cache = source / "image_cache" / "nested"
    cache.mkdir(parents=True)
    (cache / "output.png").write_bytes(PNG)
    (source / "generation_tasks.json").write_text(json.dumps({
        "tasks": {"task-1": _task(prefix + "nested\\output.png")},
    }), encoding="utf-8")
    sidecars = source / "media_sources"
    sidecars.mkdir()
    (sidecars / "record-1.json").write_text(json.dumps({
        "record_id": "record-1",
        "generated_image_sources": [{"type": "cache_path", "value": "nested\\output.png"}],
    }), encoding="utf-8")
    archive = tmp_path / "backup"
    if backend == "offline":
        backup_restore.create_backup(source, archive, stopped=True)
    else:
        (source / "selfie_image_config.json").write_text("{}", encoding="utf-8")
        with closing(BackupManager(source)) as manager:
            result = _wait_backup(manager, manager.start_backup(["config", "tasks", "cache", "media_sources"]))
            uploaded = (manager.backup_root / result["filename"]).read_bytes()
    source.rename(tmp_path / "retired")
    restored = tmp_path / "restored"
    if backend == "offline":
        backup_restore.restore_backup(archive, restored, stopped=True)
    else:
        with closing(BackupManager(restored, defer_restore=True)) as manager:
            _wait_backup(manager, manager.upload_backup("portable.zip", uploaded, ["tasks", "cache", "media_sources"]))
        with closing(BackupManager(restored, defer_restore=True)) as restarted:
            assert restarted.apply_pending_restore()

    store = _store(restored)
    store._web_tasks = store._load_web_tasks()
    assert store._web_tasks["task-1"]["result"]["files"] == ["nested/output.png"]
    stored = json.loads(Path(store.tasks_path).read_text(encoding="utf-8"))
    assert stored["tasks"]["task-1"]["result"]["files"] == ["nested/output.png"]
    assert store._load_cache_image_bytes("nested\\output.png") == (PNG, "image/png")
    sources = store._read_media_sidecar({"id": "record-1"})
    assert sources["generated_image_sources"][0]["type"] == "base64"
    store._records = [{
        "id": "record-1", "task_id": "task-1", "generated_image_paths": ["nested\\output.png"],
        "image_delivery": {"nested\\output.png": "sent"}, "delivery_success": True,
    }]
    store._reconcile_task_image_delivery("task-1")
    assert store._web_tasks["task-1"]["status"] == "succeeded"
    assert store._web_tasks["task-1"]["user_notification_status"] == "sent"


def test_redundant_separators_in_legacy_cache_paths_remain_relative(tmp_path):
    store = _store(tmp_path)
    store._web_tasks = {"task-1": _task("C:\\old\\image_cache\\\\nested\\output.png")}
    saved = store._persistent_web_tasks_locked()
    assert saved["task-1"]["result"]["files"] == ["nested/output.png"]


def test_current_absolute_task_files_are_relative_only_in_snapshot(tmp_path):
    store = _store(tmp_path)
    path = str(Path(store.generated_dir) / "output.png")
    store._web_tasks = {"task-1": _task(path)}
    saved = store._persistent_web_tasks_locked()
    assert saved["task-1"]["result"]["files"] == ["output.png"]
    assert store._web_tasks["task-1"]["result"]["files"] == [path]


def test_task_path_migration_is_persisted_once(tmp_path):
    store = _store(tmp_path)
    Path(store.tasks_path).write_text(json.dumps({
        "tasks": {"task-1": _task("C:\\old\\image_cache\\nested\\output.png")},
    }), encoding="utf-8")
    store._persist_web_tasks_locked = Mock(wraps=store._persist_web_tasks_locked)
    assert store._load_web_tasks()["task-1"]["result"]["files"] == ["nested/output.png"]
    store._persist_web_tasks_locked.assert_called_once()
    store._persist_web_tasks_locked.reset_mock()
    assert store._load_web_tasks()["task-1"]["result"]["files"] == ["nested/output.png"]
    store._persist_web_tasks_locked.assert_not_called()


@pytest.mark.parametrize("path", [
    "/unrelated/output.png", "C:\\private\\output.png",
    "/old/image_cache/../output.png", "https://host/image_cache/output.png",
])
def test_task_migration_does_not_guess_unrelated_or_invalid_paths(tmp_path, path):
    store = _store(tmp_path)
    store._web_tasks = {"task-1": _task(path)}
    saved = store._persistent_web_tasks_locked()
    assert saved["task-1"]["result"]["files"] == [path]


@pytest.mark.parametrize("path", [
    "..\\outside.png", "nested\\..\\..\\outside.png",
    "C:\\private\\outside.png", "\\\\server\\share\\outside.png",
])
def test_cache_reader_rejects_foreign_absolute_and_traversal_paths(tmp_path, path):
    store = _store(tmp_path)
    (tmp_path / "outside.png").write_bytes(PNG)
    with pytest.raises(ValueError, match="非法图片路径"):
        store._cache_absolute_path(path)


def test_nested_windows_paths_keep_cache_protection_and_shared_references(tmp_path):
    store = _store(tmp_path)
    image = Path(store.generated_dir) / "nested" / "output.png"
    image.parent.mkdir()
    image.write_bytes(PNG)
    store._records = [{"id": "pinned", "favorite": True, "generated_image_paths": ["nested\\output.png"]}]
    for index in range(12):
        (Path(store.generated_dir) / f"orphan-{index}.png").write_bytes(PNG)
    plan = store._cache_cleanup_plan()
    assert plan["protected_count"] == 1
    assert "nested/output.png" not in {item["path"] for item in plan["would_delete"]}
    removed = [{"generated_image_paths": ["nested\\output.png"]}]
    retained = [{"generated_image_paths": ["nested/output.png"]}]
    assert collect_unreferenced_record_cache_paths(removed, retained) == []
    assert safe_delete_relative_files(store.generated_dir, ["nested\\output.png"]) == ["nested/output.png"]
    assert not image.exists()


@pytest.mark.parametrize("path", [
    "/retired/image_cache/nested/output.png",
    "C:\\old\\image_cache\\nested\\output.png",
    "\\\\server\\share\\image_cache\\nested\\output.png",
])
def test_live_legacy_task_can_reconcile_after_redelivery(tmp_path, path):
    store = _store(tmp_path)
    store._web_tasks = {"task-1": _task(path)}
    store._records = [{
        "id": "record-1", "task_id": "task-1", "generated_image_paths": ["nested/output.png"],
        "image_delivery": {"nested\\output.png": "sent"},
    }]
    store._reconcile_task_image_delivery("task-1")
    assert store._web_tasks["task-1"]["status"] == "succeeded"


@pytest.mark.parametrize("path", ["/unrelated/output.png", "other/output.png"])
def test_redelivery_does_not_match_only_by_basename(tmp_path, path):
    store = _store(tmp_path)
    store._web_tasks = {"task-1": _task(path)}
    store._records = [{
        "id": "record-1", "task_id": "task-1", "generated_image_paths": ["output.png"],
        "image_delivery": {"output.png": "sent"},
    }]
    store._reconcile_task_image_delivery("task-1")
    assert store._web_tasks["task-1"]["status"] == "delivery_failed"


def test_imported_record_matches_receipts_timing_and_prompt_lookup(tmp_path):
    store = _store(tmp_path)
    store._persist_records = Mock()
    store._log_delivery_receipt_timing = Mock()
    store._context_session_key = lambda event: "group:1"
    path = "nested\\output.png"
    record = {
        "id": "record-1", "task_id": "task-1", "lookup_scope": "group:1",
        "generated_image_paths": [path], "image_delivery": {path: "failed"},
        "generation_success": True, "delivery_failed": True, "status": "delivery_failed",
    }
    store._records = [record]
    absolute = str(Path(store.generated_dir) / "nested" / "output.png")
    assert store._prompt_record_for_file(absolute)["id"] == "record-1"
    assert store._redelivery_record_for_file(None, absolute)["id"] == "record-1"
    assert store._update_generation_records_delivery(
        "task-1", delivered=False, image_outcomes={absolute: (True, "")},
    ) == 1
    assert record["image_delivery"] == {path: "sent"}
    assert record["delivery_success"] is True
    assert store._update_generation_records_delivery_timing(
        "task-1", elapsed_seconds=0.25, paths=[absolute],
    ) == 1
    assert record["stage_timings"]["delivery_receipt"] == 0.25


def test_pending_nested_windows_media_stays_protected_and_can_be_released(tmp_path):
    store = _store(tmp_path)
    image = Path(store.generated_dir) / "nested" / "output.png"
    image.parent.mkdir()
    image.write_bytes(PNG)
    (tmp_path / "pending_request_media.json").write_text(json.dumps({
        "paths": {"nested\\output.png": time.time()},
    }), encoding="utf-8")
    assert store._inflight_media_paths() == ["nested/output.png"]
    assert store._cache_cleanup_plan()["protected_count"] == 1
    store._release_inflight_media(["nested/output.png"])
    assert store._inflight_media_paths() == []
    assert json.loads((tmp_path / "pending_request_media.json").read_text())["paths"] == {}


def test_storage_check_recognizes_nested_windows_paths(tmp_path):
    store = _store(tmp_path)
    image = Path(store.generated_dir) / "nested" / "output.png"
    image.parent.mkdir()
    image.write_bytes(PNG)
    report = inspect_storage_consistency(
        [{"id": "record-1", "generated_image_paths": ["nested\\output.png"]}],
        cache_root=store.generated_dir, sidecar_root=store.media_sources_dir,
    )
    assert report["ok"] is True
    assert report["referenced_cache_count"] == 1


def test_separator_normalization_preserves_symlink_boundary(tmp_path):
    store = _store(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "output.png").write_bytes(PNG)
    (Path(store.generated_dir) / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="非法图片路径"):
        store._cache_absolute_path("link\\output.png")
    assert safe_delete_relative_files(store.generated_dir, ["link\\output.png"]) == []
    assert (outside / "output.png").read_bytes() == PNG
