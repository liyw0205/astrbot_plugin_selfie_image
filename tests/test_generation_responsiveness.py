"""Slow generation side work must not monopolize shared locks or the bot loop."""

import asyncio
import base64
from io import BytesIO
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from PIL import Image
import pytest

from astrbot_plugin_selfie_image.core import utils
from astrbot_plugin_selfie_image.core.async_compat import to_thread_complete
from astrbot_plugin_selfie_image.features.reference_collector import download_sources_as_references
from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin
from astrbot_plugin_selfie_image.generation.task_service import GenerationTaskService, start_command_task_async
from astrbot_plugin_selfie_image.tasks import task_manager
from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin
from test_storage import TestStorage as _StorageFixture
from test_task_snapshot_budget import snapshot_plugin
from test_repository_fixes import runtime_plugin


class TaskStore(GenerationStoreMixin, WebTaskMixin):
    pass


@pytest.mark.parametrize("operation", ["terminal", "record_link", "notification", "quota_release", "cancel"])
def test_forced_snapshot_write_releases_task_lock(tmp_path, monkeypatch, operation):
    plugin = TaskStore()
    plugin.__dict__.update(snapshot_plugin(tmp_path).__dict__)
    plugin._web_tasks = {"task": {"task_id": "task", "status": "running"}}
    started, resume = threading.Event(), threading.Event()
    save = task_manager.save_json_file_compact
    errors = []

    def slow_save(*args):
        started.set()
        assert resume.wait(2)
        return save(*args)

    def run():
        try:
            if operation == "terminal":
                plugin._set_web_image_task("task", status="succeeded", success=True)
            elif operation == "record_link":
                plugin._link_generation_record_to_task("task", "record")
            elif operation == "notification":
                plugin._set_task_notification_status("task", "sent")
            elif operation == "quota_release":
                GenerationTaskService(plugin).release_quota_reservation("task")
            else:
                GenerationTaskService(plugin).cancel_image_task("task", is_admin=True)
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(task_manager, "save_json_file_compact", slow_save)
    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert started.wait(1)
        acquired = plugin._web_task_lock.acquire(timeout=0.1)
        if acquired:
            plugin._web_task_lock.release()
        assert acquired, "forced disk writes must not hold the task lock"
    finally:
        resume.set()
        worker.join(2)
    assert not worker.is_alive() and not errors
    assert Path(plugin.tasks_path).exists()
    assert not list(tmp_path.glob("*.tmp"))


def test_media_base64_is_not_scanned_as_secret_text(monkeypatch):
    media = "AIza" + "A" * 1000
    redact = utils.redact_sensitive_text

    def redact_metadata(value):
        assert value != media, "binary media must bypass text redaction"
        return redact(value)

    monkeypatch.setattr(utils, "redact_sensitive_text", redact_metadata)
    data = {"response_data": {"generated_image_sources": [
        {"type": "base64", "value": media, "api_key": "secret-key"},
    ]}, "api_key": "secret-key"}
    result = utils.redact_sensitive_data(data)
    source = result["response_data"]["generated_image_sources"][0]
    assert source["value"] == media
    assert source["api_key"] == result["api_key"] == "[REDACTED]"
    assert data["api_key"] == "secret-key"


def test_long_nonsecret_token_redaction_is_linear():
    text = "A" * 10000
    started = time.perf_counter()
    assert utils.redact_sensitive_text(text) == text
    assert time.perf_counter() - started < 0.2


@pytest.mark.parametrize("container", ["data_url", "base64_url", "base64_field", "typed_source"])
def test_base64_exemption_still_redacts_trailing_secrets(container):
    media = "AAAA"
    tail = " api_key=secret-value-12345"
    if container == "data_url":
        original = "data:image/png;token=header-secret-12345;base64," + media + tail
    elif container == "base64_url":
        original = "base64://" + media + tail
    elif container == "base64_field":
        original = {"b64_json": media + tail}
    else:
        original = {"type": "base64", "value": media + tail}
    result = utils.redact_sensitive_data(original)
    assert "secret-value-12345" not in str(result)
    assert "header-secret-12345" not in str(result)
    assert media in str(result)


@pytest.mark.parametrize("value", [
    "https://user:secret-value-12345@example.test/image.png",
    "api_key=secret-value-12345",
    "password=secret-value-12345",
])
def test_malformed_base64_fields_do_not_hide_sensitive_text(value):
    result = utils.redact_sensitive_data({"b64_json": value, "type": "base64", "value": value})
    assert "secret-value-12345" not in str(result)


@pytest.mark.parametrize("fail", [False, True])
def test_thread_side_effect_finishes_before_repeated_cancellation_exits(fail):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def write():
        started.set()
        assert release.wait(2)
        finished.set()
        if fail:
            raise OSError("disk error")

    async def run():
        work = asyncio.create_task(to_thread_complete(write))
        try:
            while not started.is_set():
                await asyncio.sleep(0.005)
            for _ in range(2):
                work.cancel()
                await asyncio.sleep(0.01)
                assert not work.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await work
            assert finished.is_set()
        finally:
            release.set()
            await asyncio.gather(work, return_exceptions=True)

    asyncio.run(run())


def test_forced_snapshot_waits_for_storage_without_blocking_live_readers(tmp_path, monkeypatch):
    plugin = snapshot_plugin(tmp_path)
    plugin._persistent_state_lock = threading.RLock()
    plugin._web_tasks = {"task": {"task_id": "task", "status": "running"}}
    staged = threading.Event()
    save = task_manager.save_json_file_compact

    def save_staged(*args):
        save(*args)
        staged.set()

    monkeypatch.setattr(task_manager, "save_json_file_compact", save_staged)
    plugin._persistent_state_lock.acquire()
    worker = threading.Thread(target=plugin._set_web_image_task, args=("task",), kwargs={"status": "succeeded"})
    worker.start()
    try:
        assert staged.wait(1)
        acquired = plugin._web_task_lock.acquire(timeout=0.1)
        if acquired:
            plugin._web_task_lock.release()
        assert acquired
        assert plugin.get_web_image_task("task")["status"] == "succeeded"
        assert worker.is_alive()
    finally:
        plugin._persistent_state_lock.release()
        worker.join(2)
    assert not worker.is_alive()


def test_concurrent_forced_snapshots_keep_the_latest_terminal_state(tmp_path, monkeypatch):
    plugin = snapshot_plugin(tmp_path)
    plugin._web_tasks = {"task": {"task_id": "task", "status": "running"}}
    started, release, second_changed = threading.Event(), threading.Event(), threading.Event()
    save = task_manager.save_json_file_compact
    errors = []

    def save_first(path, payload):
        if not started.is_set():
            started.set()
            assert release.wait(2)
        save(path, payload)

    def update(status):
        try:
            plugin._set_web_image_task("task", status=status)
        except BaseException as exc:
            errors.append(exc)

    mark_dirty = plugin._mark_web_task_snapshot_dirty_locked

    def mark_change():
        if plugin._web_tasks["task"]["status"] == "delivery_failed":
            second_changed.set()
        return mark_dirty()

    monkeypatch.setattr(task_manager, "save_json_file_compact", save_first)
    monkeypatch.setattr(plugin, "_mark_web_task_snapshot_dirty_locked", mark_change)
    first = threading.Thread(target=update, args=("succeeded",))
    second = threading.Thread(target=update, args=("delivery_failed",))
    first.start()
    try:
        assert started.wait(1)
        second.start()
        assert second_changed.wait(1)
        assert plugin._web_task_lock.acquire(timeout=0.1)
        plugin._web_task_lock.release()
    finally:
        release.set()
        first.join(2)
        if second.ident is not None:
            second.join(2)
    assert not first.is_alive() and not second.is_alive() and not errors
    snapshot = utils.load_json_file(plugin.tasks_path)
    assert snapshot["tasks"]["task"]["status"] == "delivery_failed"
    assert snapshot["snapshot"]["write_count"] == 2
    assert not list(tmp_path.glob("*.tmp"))


def test_slow_web_task_disk_writes_do_not_pause_bot_heartbeat(tmp_path, monkeypatch):
    plugin = snapshot_plugin(tmp_path)
    plugin._web_tasks = {"task": {"task_id": "task", "status": "queued"}}
    plugin._task_cancel_requested = lambda _task_id: False
    save = task_manager.save_json_file_compact

    def slow_save(*args):
        time.sleep(0.2)
        return save(*args)

    async def generate(_payload):
        return {"success": True, "files": ["image.png"], "succeeded_count": 1}

    plugin.web_test_image = generate
    monkeypatch.setattr(task_manager, "save_json_file_compact", slow_save)

    async def run():
        gaps = []

        async def heartbeat():
            previous = time.perf_counter()
            while True:
                await asyncio.sleep(0.005)
                now = time.perf_counter()
                gaps.append(now - previous)
                previous = now

        ticker = asyncio.create_task(heartbeat())
        try:
            await asyncio.sleep(0)
            await plugin._run_web_image_task("task", {})
            assert len(gaps) >= 10
            assert max(gaps) < 0.08
            assert plugin.get_web_image_task("task")["status"] == "succeeded"
        finally:
            ticker.cancel()
            await asyncio.gather(ticker, return_exceptions=True)

    asyncio.run(run())


def test_async_command_creation_keeps_disk_off_loop_and_runtime_on_loop(tmp_path, monkeypatch):
    plugin = runtime_plugin(tmp_path)
    save = task_manager.save_json_file_compact

    def save_off_loop(*args):
        assert threading.current_thread() is not threading.main_thread()
        return save(*args)

    monkeypatch.setattr(task_manager, "save_json_file_compact", save_off_loop)

    async def run():
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def generate(task_id):
            assert asyncio.get_running_loop() is loop
            calls.append(task_id)
            started.set()
            await release.wait()
            return {"success": True, "files": ["image.png"], "succeeded_count": 1}

        event = SimpleNamespace(group_id="g", user_id="u")
        kwargs = {"source": "test", "summary": {"original_prompt": "portrait"}, "runner": generate}
        try:
            # Minimal plugin has no self.loop; startup must still use this loop.
            task = await start_command_task_async(plugin, event, **kwargs)
            await asyncio.wait_for(started.wait(), 1)
            duplicate = await start_command_task_async(plugin, event, **kwargs)
            assert duplicate["task_id"] == task["task_id"]
            assert duplicate["deduplicated"] is True
            assert calls == [task["task_id"]]
            release.set()
            await plugin._runtime_generation_tasks[task["task_id"]]
            assert plugin.get_web_image_task(task["task_id"])["status"] == "succeeded"
        finally:
            release.set()
            await plugin.terminate()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["running", "succeeded"])
@pytest.mark.parametrize("kind", ["web", "command"])
def test_cancellation_during_snapshot_flush_preserves_final_state(tmp_path, monkeypatch, phase, kind):
    plugin = runtime_plugin(tmp_path) if kind == "command" else snapshot_plugin(tmp_path)
    plugin._web_tasks = {"task": {"task_id": "task", "status": "queued"}}
    plugin._task_cancel_requested = lambda _task_id: False
    started, release = threading.Event(), threading.Event()
    save = task_manager.save_json_file_compact

    def slow_save(path, payload):
        if payload["tasks"]["task"]["status"] == phase:
            started.set()
            assert release.wait(2)
        return save(path, payload)

    async def generate(_payload):
        return {"success": True, "files": ["image.png"], "succeeded_count": 1}

    plugin.web_test_image = generate
    monkeypatch.setattr(task_manager, "save_json_file_compact", slow_save)

    async def run():
        coroutine = (
            GenerationTaskService(plugin).run_command_image_task("task", object(), generate)
            if kind == "command" else plugin._run_web_image_task("task", {})
        )
        work = asyncio.create_task(coroutine)
        try:
            while not started.is_set() and not work.done():
                await asyncio.sleep(0.005)
            assert started.is_set()
            work.cancel()
            await asyncio.sleep(0.01)
            assert not work.done()
            release.set()
            await work
        finally:
            release.set()
            await asyncio.gather(work, return_exceptions=True)

    asyncio.run(run())
    expected = "cancelled" if phase == "running" else "succeeded"
    assert plugin.get_web_image_task("task")["status"] == expected
    assert utils.load_json_file(plugin.tasks_path)["tasks"]["task"]["status"] == expected


def test_web_delivery_database_write_runs_outside_event_loop(tmp_path, monkeypatch):
    plugin = _StorageFixture()._plugin(str(tmp_path))
    plugin._records = [{"id": "record", "task_id": "task", "success": True,
                        "generated_image_paths": ["generated.png"]}]
    database = plugin._record_database()
    upsert = database.upsert_record

    def write(*args, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        return upsert(*args, **kwargs)

    monkeypatch.setattr(database, "upsert_record", write)
    assert asyncio.run(plugin._mark_task_records_delivery("task", delivered=True)) == 1


def test_failure_record_lookup_does_not_wait_on_record_lock_in_bot_loop(tmp_path):
    plugin = runtime_plugin(tmp_path)
    del plugin._ensure_task_failure_record
    plugin._records = [{"task_id": "task", "success": False}]

    class BackgroundLock:
        def __enter__(self):
            assert threading.current_thread() is not threading.main_thread()

        def __exit__(self, *_args):
            pass

    def lookup(_task_id):
        assert threading.current_thread() is not threading.main_thread()
        return {}

    plugin._records_lock = BackgroundLock()
    plugin.get_web_image_task = lookup
    plugin._record_task = lambda _record: pytest.fail("existing failures must not be duplicated")
    asyncio.run(plugin._ensure_task_failure_record("task", error="cancelled"))


def test_gif_reference_conversion_and_validation_run_outside_event_loop(monkeypatch):
    frames = [Image.new("RGB", (32, 32), color) for color in ("red", "green")]
    output = BytesIO()
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], duration=200)
    for frame in frames:
        frame.close()
    source = "data:image/gif;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    save, validate = Image.Image.save, utils.image_geometry_error

    def save_png(image, *args, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        return save(image, *args, **kwargs)

    def validate_image(*args, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        return validate(*args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", save_png)
    monkeypatch.setattr(utils, "image_geometry_error", validate_image)
    refs, failed = asyncio.run(download_sources_as_references([source], object(), max_bytes=1024 * 1024))
    assert failed == 0 and len(refs) == 1 and refs[0].mime_type == "image/png"
