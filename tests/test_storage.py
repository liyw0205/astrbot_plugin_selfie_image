from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import tempfile
import threading
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot.api import logger

from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin
from astrbot_plugin_selfie_image.generation.record_database import RecordDatabase, RecordStorageUnavailableError
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin


class _StorageTaskHarness(GenerationStoreMixin, WebTaskMixin):
    pass


class TestStorage:
    @pytest.mark.parametrize("batch", [False, True])
    def test_image_fingerprint_does_not_hold_record_or_persistence_locks(self, tmp_path, monkeypatch, batch):
        plugin = self._plugin(str(tmp_path))
        plugin._persistent_state_lock = threading.RLock()
        decoding = threading.Event()
        resume = threading.Event()
        errors = []
        plugin._load_cache_image_bytes = lambda _path: (b"fixture", "image/png")

        def fingerprint(_raw):
            decoding.set()
            assert resume.wait(3)
            return {"sha256": "fixture"}

        monkeypatch.setattr("astrbot_plugin_selfie_image.generation.generation_store.image_fingerprint", fingerprint)

        def commit():
            try:
                method = plugin._commit_generation_records if batch else plugin._commit_generation_record
                method({"id": "slow-image", "success": True, "generated_image_paths": ["fixture.png"]})
            except BaseException as error:
                errors.append(error)

        worker = threading.Thread(target=commit, daemon=True)
        worker.start()
        try:
            assert decoding.wait(3)
            for lock in (plugin._records_lock, plugin._persistent_state_lock):
                acquired = lock.acquire(blocking=False)
                if acquired:
                    lock.release()
                assert acquired, "image decoding must not block task snapshots or the event loop"
        finally:
            resume.set()
            worker.join(3)
        assert not worker.is_alive()
        assert not errors

    def _plugin(self, root: str) -> GenerationStoreMixin:
        plugin = GenerationStoreMixin()
        plugin.data_dir = root
        plugin.records_path = os.path.join(root, "generation_records.json")
        plugin.records_db_path = os.path.join(root, "generation_records.sqlite3")
        plugin.media_sources_dir = os.path.join(root, "media_sources")
        plugin.generated_dir = os.path.join(root, "image_cache")
        plugin.config = SimpleNamespace(image_cache_limit_mb=10, image_cache_limit_count=10)
        plugin._records_lock = threading.RLock()
        plugin._records = []
        plugin._record_seq = 0
        os.makedirs(plugin.generated_dir, exist_ok=True)
        return plugin

    def test_legacy_json_migrates_to_sqlite_and_sidecar(self) -> None:
        # Kept as a unittest-compatible method so this file works in minimal CI.
        with tempfile.TemporaryDirectory() as root:
            inline = "data:image/png;base64," + base64.b64encode(b"x" * 4096).decode("ascii")
            records_path = Path(root) / "generation_records.json"
            records_path.write_text(
                json.dumps(
                    {
                        "records": [
                            {
                                "id": "legacy-1",
                                "success": True,
                                "generated_image_sources": [{"type": "base64", "value": inline}],
                                "generated_image_paths": ["generated.png"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            plugin = self._plugin(root)
            loaded = plugin._load_records()
            assert loaded[0]["id"] == "legacy-1"
            assert (Path(root) / "generation_records.sqlite3").is_file()
            assert (Path(root) / "generation_records.json.bak").is_file()
            payload = (Path(root) / "generation_records.sqlite3").read_bytes()
            assert inline.encode("ascii") not in payload

            plugin._records = loaded
            detail = plugin.get_record_for_web("legacy-1")
            assert detail["generated_image_sources"][0]["value"] == inline
            assert list((Path(root) / "media_sources").glob("*.json"))

    def test_failed_record_migration_loads_readonly_and_never_overwrites_legacy_marker(self, monkeypatch) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            payload = {"id": "legacy-db-record", "time": "2026-11-14 10:00:00", "success": True}
            db_path = Path(plugin.records_db_path)
            with sqlite3.connect(db_path) as connection:
                connection.executescript(
                    """
                    CREATE TABLE generation_records (
                        id TEXT PRIMARY KEY, seq INTEGER NOT NULL, time TEXT NOT NULL DEFAULT '',
                        payload TEXT NOT NULL, favorite INTEGER NOT NULL DEFAULT 0,
                        pinned INTEGER NOT NULL DEFAULT 0, tags TEXT NOT NULL DEFAULT '[]',
                        note TEXT NOT NULL DEFAULT '', created_ts REAL NOT NULL DEFAULT 0
                    );
                    """
                )
                connection.execute(
                    "INSERT INTO generation_records (id, seq, time, payload) VALUES (?, ?, ?, ?)",
                    (payload["id"], 1, payload["time"], json.dumps(payload)),
                )
            marker = {"migrated_to": "generation_records.sqlite3", "backup": "generation_records.json.bak"}
            Path(plugin.records_path).write_text(json.dumps(marker), encoding="utf-8")

            def fail_backfill(_cls, _connection):
                raise sqlite3.OperationalError("simulated schema migration failure")

            monkeypatch.setattr(RecordDatabase, "_backfill_materialized_fields", classmethod(fail_backfill))
            plugin._records = plugin._load_records()

            assert [record["id"] for record in plugin._records] == [payload["id"]]
            health = plugin.get_record_storage_health()
            assert health["status"] == "error"
            assert health["read_only"] is True
            assert health["read_only_source"] == "sqlite"
            assert "migration failure" in health["last_failure_reason"]

            mutations = [
                lambda: plugin._commit_generation_record({"id": "new", "success": True}),
                lambda: plugin.update_record_asset_metadata(payload["id"], {"favorite": True}),
                lambda: plugin.delete_records([payload["id"]]),
                plugin.clear_recent_records,
                lambda: plugin._prompt_record_patch(payload["id"], {"prompt": "changed"}),
            ]
            for mutate in mutations:
                with pytest.raises(RecordStorageUnavailableError, match="只读降级"):
                    mutate()

            plugin._channel_health_lock = threading.RLock()
            plugin._channel_health = {}
            from astrbot_plugin_selfie_image.webui.services import build_health_payload

            health_payload = build_health_payload(plugin)
            assert health_payload["status"] == "degraded"
            storage_health = health_payload["record_storage_health"]
            assert storage_health["status"] == "error"
            assert storage_health["read_only"] is True
            assert storage_health["read_only_source"] == "sqlite"
            assert storage_health["error_type"] == "OperationalError"
            assert storage_health["started_at"]
            assert storage_health["finished_at"]
            assert storage_health["duration_ms"] >= 0
            assert "migration failure" in storage_health["last_failure_reason"]
            assert json.loads(Path(plugin.records_path).read_text(encoding="utf-8")) == marker
            with sqlite3.connect(db_path) as connection:
                assert connection.execute("SELECT id, payload FROM generation_records").fetchone() == (
                    payload["id"], json.dumps(payload)
                )

    def test_failed_migration_reports_empty_readonly_sqlite_as_available(self, monkeypatch) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            with sqlite3.connect(plugin.records_db_path) as connection:
                connection.execute(
                    "CREATE TABLE generation_records ("
                    "id TEXT PRIMARY KEY, seq INTEGER NOT NULL, time TEXT NOT NULL DEFAULT '', "
                    "payload TEXT NOT NULL, favorite INTEGER NOT NULL DEFAULT 0, "
                    "pinned INTEGER NOT NULL DEFAULT 0, tags TEXT NOT NULL DEFAULT '[]', "
                    "note TEXT NOT NULL DEFAULT '', created_ts REAL NOT NULL DEFAULT 0)"
                )

            def fail_backfill(_cls, _connection):
                raise sqlite3.OperationalError("simulated schema migration failure")

            monkeypatch.setattr(RecordDatabase, "_backfill_materialized_fields", classmethod(fail_backfill))
            plugin._records = plugin._load_records()

            assert plugin._records == []
            assert plugin.get_record_storage_health()["read_only_source"] == "sqlite"

    def test_async_record_commit_failure_does_not_escape_task_wait(self, monkeypatch) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)

            def fail_initialize(_self):
                raise sqlite3.OperationalError("simulated schema migration failure")

            monkeypatch.setattr(RecordDatabase, "_initialize", fail_initialize)

            async def exercise() -> int:
                plugin._record_task({"task_id": "async-task", "success": True})
                await plugin._wait_for_record_commits("async-task")
                return await plugin._mark_task_records_delivery("async-task", delivered=True)

            assert asyncio.run(exercise()) == 0
            assert plugin.get_record_storage_health()["read_only"] is True
            assert plugin._records == []

    def test_incremental_commit_upserts_only_new_record_without_replacing_history(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._commit_generation_record({"id": "existing", "success": True, "generated_image_paths": []})
            plugin._commit_generation_record({"id": "new", "success": True, "generated_image_paths": []})

            with sqlite3.connect(plugin.records_db_path) as connection:
                rows = connection.execute(
                    "SELECT id FROM generation_records ORDER BY seq DESC"
                ).fetchall()

            # seq is a positive monotonic counter: the newest record has the
            # largest seq. Older builds stored a negative seq for upserts while
            # table rebuilds stored positive enumerate() values, so "ORDER BY
            # seq ASC" interleaved two different ranges and pruning deleted
            # records from the middle of the history.
            assert rows == [("new",), ("existing",)]

    def test_incremental_commit_does_not_call_full_record_replacement(self, monkeypatch) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            database = plugin._record_database()
            assert database is not None
            monkeypatch.setattr(
                database,
                "replace_records",
                lambda _records: pytest.fail("a single generation record must not rewrite all history"),
            )

            plugin._commit_generation_record({"id": "one", "success": True, "generated_image_paths": []})
            plugin._commit_generation_record({"id": "two", "success": True, "generated_image_paths": []})

            assert [record["id"] for record in plugin._records] == ["two", "one"]

    def test_loading_records_prunes_orphan_media_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._commit_generation_record(
                {
                    "id": "kept",
                    "success": True,
                    "generated_image_paths": [],
                    "generated_image_sources": [{"type": "url", "value": "https://example.test/image.png"}],
                }
            )
            orphan = Path(plugin.media_sources_dir) / "orphan.json"
            orphan.write_text(json.dumps({"record_id": "orphan"}), encoding="utf-8")

            reloaded = self._plugin(root)
            reloaded._records = reloaded._load_records()

            assert not orphan.exists()
            assert (Path(plugin.media_sources_dir) / "kept.json").exists()

    def test_media_sidecar_prune_does_not_hold_record_lock(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._records = [{"id": "keep", "success": True}]
            plugin._media_sources_size_bytes = lambda: plugin._media_sources_limit_bytes() + 1
            entered = threading.Event()
            lock_available = threading.Event()

            def fake_prune(_records):
                entered.set()
                if plugin._records_lock.acquire(timeout=1):
                    lock_available.set()
                    plugin._records_lock.release()

            plugin._prune_orphan_media_sidecars = fake_prune
            plugin._persist_records()

            assert entered.wait(2)
            assert lock_available.wait(2)

    def test_media_sidecar_compacts_base64_to_cache_path(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            image = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            (Path(plugin.generated_dir) / "generated.png").write_bytes(image)
            inline = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
            plugin._commit_generation_record(
                {
                    "id": "compact-1",
                    "success": True,
                    "generated_image_paths": ["generated.png"],
                    "generated_image_sources": [{"type": "base64", "value": inline}],
                }
            )

            sidecar = Path(plugin.media_sources_dir) / "compact-1.json"
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            assert payload["generated_image_sources"] == [{"type": "cache_path", "value": "generated.png"}]
            assert sidecar.stat().st_size < 256

            detail = plugin.get_record_for_web("compact-1")
            assert detail["generated_image_sources"][0]["type"] == "base64"
            assert detail["generated_image_sources"][0]["value"] == inline

    def test_identical_media_sidecar_payload_skips_second_write(self, monkeypatch) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            record = {
                "id": "sidecar-repeat",
                "success": True,
                "generated_image_paths": ["generated.png"],
                "generated_image_sources": [{"type": "url", "value": "https://example.test/image.png"}],
            }
            writes = []
            import astrbot_plugin_selfie_image.generation.generation_store as store_module

            real_save = store_module.save_json_file
            monkeypatch.setattr(
                store_module,
                "save_json_file",
                lambda path, data: (writes.append((path, data)), real_save(path, data))[1],
            )
            first = plugin._write_media_sidecar(record["id"], record)
            second = plugin._write_media_sidecar(record["id"], record)

            assert first == second == "sidecar-repeat.json"
            assert len(writes) == 1

    def test_asset_metadata_round_trips_through_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._commit_generation_record(
                {
                    "id": "asset-1",
                    "success": True,
                    "generated_image_paths": [],
                    "prompt": "a test prompt",
                }
            )
            result = plugin.update_record_asset_metadata(
                "asset-1", {"favorite": True, "pinned": True, "tags": "one, two", "note": "keep"}
            )
            assert result == {
                "id": "asset-1",
                "favorite": True,
                "pinned": True,
                "tags": ["one", "two"],
                "note": "keep",
            }
            reloaded = self._plugin(root)
            reloaded._records = reloaded._load_records()
            assert reloaded.get_asset_records(favorite=True)[0]["tags"] == ["one", "two"]

    def test_delivery_failure_is_visible_in_record_list_and_detail(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._commit_generation_record(
                {
                    "id": "delivery-1",
                    "task_id": "cmd-12345678-1",
                    "success": True,
                    "generation_success": True,
                    "delivery_success": None,
                    "generated_image_paths": ["generated.png"],
                    "response_data": {"success": True},
                }
            )
            changed = plugin._update_generation_records_delivery(
                "cmd-12345678-1",
                delivered=False,
                error="发送失败",
                paths=["generated.png"],
            )
            assert changed == 1
            row = plugin.get_recent_records(summary=True)[0]
            assert row["status"] == "delivery_failed"
            assert row["error"] == "发送失败"
            detail = plugin.get_record_for_web("delivery-1")
            assert detail["delivery_success"] is False
            assert detail["response_data"]["delivery_error"] == "发送失败"

    def test_batch_delivery_outcomes_write_one_record_with_per_image_states(self, monkeypatch) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._commit_generation_record(
                {
                    "id": "delivery-batch",
                    "task_id": "cmd-batch",
                    "success": True,
                    "generation_success": True,
                    "delivery_success": None,
                    "generated_image_paths": ["one.png", "two.png", "three.png"],
                    "response_data": {"success": True},
                }
            )
            database = plugin._record_database()
            assert database is not None
            writes = []
            upsert = database.upsert_record

            def counted_upsert(record, **kwargs):
                writes.append(record["id"])
                return upsert(record, **kwargs)

            monkeypatch.setattr(database, "upsert_record", counted_upsert)
            changed = plugin._update_generation_records_delivery(
                "cmd-batch",
                delivered=None,
                paths=["one.png", "two.png", "three.png"],
                image_outcomes={
                    "one.png": (True, ""),
                    "two.png": (False, "send failed"),
                    "three.png": (None, "receipt timed out"),
                },
            )

            assert changed == 1
            assert writes == ["delivery-batch"]
            record = plugin.get_record_for_web("delivery-batch")
            assert record["image_delivery"] == {
                "one.png": "sent", "two.png": "failed", "three.png": "unknown",
            }
            assert record["delivery_success"] is False
            assert record["delivery_failed"] is True
            assert record["delivery_unknown"] is False
            assert record["delivery_error"] == "send failed"

    @pytest.mark.parametrize("delivered", [True, False])
    def test_confirmed_delivery_timing_survives_restart(self, tmp_path, delivered, monkeypatch) -> None:
        plugin = self._plugin(str(tmp_path))
        plugin._commit_generation_record({
            "id": "timed", "task_id": "task", "trace_id": "gen-12345678", "success": True,
            "generated_image_paths": ["image.png"], "stage_timings": {"prompt_audit": 1.5},
        })
        messages = []
        monkeypatch.setattr(logger, "info", lambda message: messages.append(message))
        assert plugin._update_generation_records_delivery(
            "task", delivered=delivered, paths=["image.png"], delivery_elapsed_seconds=2.5,
        ) == 1
        events = [json.loads(message.removeprefix("[SelfieImage] ")) for message in messages]
        assert events[0]["event"] == "generation.stage"
        assert events[0]["stage"] == "delivery_receipt"
        assert events[0]["elapsed_seconds"] == 2.5
        assert events[0]["trace_id"] == "gen-12345678"
        reloaded = self._plugin(str(tmp_path))._generation_record("timed")
        assert reloaded["delivery_success"] is delivered
        assert reloaded["stage_timings"] == {"prompt_audit": 1.5, "delivery_receipt": 2.5}

    def test_ambiguous_delivery_timing_preserves_state_and_filters_task_and_paths(self, tmp_path, monkeypatch) -> None:
        plugin = self._plugin(str(tmp_path))
        for record_id, task_id, image_path in (("a", "task", "a.png"), ("b", "task", "b.png"), ("c", "other", "a.png")):
            plugin._commit_generation_record({
                "id": record_id, "task_id": task_id, "trace_id": "gen-12345678", "success": True, "generation_success": True,
                "delivery_success": None, "delivery_unknown": True, "generated_image_paths": [image_path],
                "response_data": {"success": True, "delivery_unknown": True},
                "stage_timings": {"output_audit": 1.0},
            })
        plugin._records = plugin._load_records()
        before = {record["id"]: deepcopy(record) for record in plugin._iter_generation_records()}
        messages = []
        monkeypatch.setattr(logger, "info", lambda message: messages.append(message))
        assert plugin._update_generation_records_delivery_timing(
            "task", elapsed_seconds=3.75, paths=[str(Path(plugin.generated_dir) / "a.png")],
        ) == 1
        events = [json.loads(message.removeprefix("[SelfieImage] ")) for message in messages]
        assert events == [{
            "event": "generation.stage",
            "timestamp": events[0]["timestamp"],
            "trace_id": "gen-12345678",
            "task_id": "task",
            "media_type": "image",
            "stage": "delivery_receipt",
            "elapsed_seconds": 3.75,
            "record_count": 1,
        }]
        after = {record["id"]: record for record in self._plugin(str(tmp_path))._iter_generation_records()}
        assert after["a"].pop("stage_timings") == {"output_audit": 1.0, "delivery_receipt": 3.75}
        before["a"].pop("stage_timings")
        assert after == before

    @pytest.mark.parametrize("elapsed", [None, True, "bad", -1, float("inf"), float("nan"), 10 ** 1000])
    def test_invalid_delivery_timing_does_not_mutate_records(self, tmp_path, elapsed) -> None:
        plugin = self._plugin(str(tmp_path))
        plugin._commit_generation_record({"id": "a", "task_id": "task", "success": True})
        before = dict(plugin._records[0])
        assert plugin._update_generation_records_delivery_timing("task", elapsed_seconds=elapsed) == 0
        assert plugin._records[0] == before

    def test_legacy_record_detail_backfills_channel_and_model(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._records = [
                {
                    "id": "legacy-route",
                    "success": True,
                    "used_model": "relay/image-model-v2",
                    "request_data": {"original_prompt": "old row"},
                    "attempts": [
                        {
                            "channel": "relay",
                            "model": "image-model-v2",
                            "success": True,
                        }
                    ],
                }
            ]
            detail = plugin.get_record_for_web("legacy-route")
            assert detail["channel"] == "relay"
            assert detail["model"] == "image-model-v2"
            assert detail["request_data"]["channel"] == "relay"
            assert detail["request_data"]["model"] == "image-model-v2"

    def test_task_links_are_backfilled_for_each_batch_record(self) -> None:
        """A completed batch exposes concrete record IDs, not only its task ID."""
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._web_tasks = {
                "web-12345678-1": {
                    "task_id": "web-12345678-1",
                    "status": "running",
                    "result": {},
                }
            }
            plugin._web_task_lock = threading.RLock()
            persisted = []
            plugin._persist_web_tasks_locked = lambda: persisted.append(True)

            plugin._commit_generation_records(
                {
                    "task_id": "web-12345678-1",
                    "success": True,
                    "count": 2,
                    "generated_image_paths": ["one.png", "two.png"],
                    "response_data": {"success": True, "count": 2},
                }
            )

            linked = plugin._web_tasks["web-12345678-1"]["record_ids"]
            assert len(linked) == 2
            assert set(linked) == {row["id"] for row in plugin._records}
            assert plugin._web_tasks["web-12345678-1"]["record_id"] == linked[0]
            assert plugin._web_tasks["web-12345678-1"]["result"]["record_ids"] == linked
            assert persisted

    def test_record_commit_does_not_invert_task_snapshot_lock_order(self) -> None:
        """Record linking must not hold storage lock while waiting for task lock."""
        with tempfile.TemporaryDirectory() as root:
            plugin = _StorageTaskHarness()
            plugin.data_dir = root
            plugin.records_path = os.path.join(root, "generation_records.json")
            plugin.records_db_path = os.path.join(root, "generation_records.sqlite3")
            plugin.media_sources_dir = os.path.join(root, "media_sources")
            plugin.generated_dir = os.path.join(root, "image_cache")
            plugin.config = SimpleNamespace(image_cache_limit_mb=10, image_cache_limit_count=10)
            plugin._records_lock = threading.RLock()
            plugin._records = []
            plugin._record_seq = 0
            plugin._persistent_state_lock = threading.RLock()
            plugin._web_task_lock = threading.RLock()
            plugin._web_tasks = {"task": {"task_id": "task", "status": "queued"}}
            os.makedirs(plugin.generated_dir, exist_ok=True)

            task_lock_held = threading.Event()
            record_link_started = threading.Event()
            errors = []
            original_link = plugin._link_generation_record_to_task

            def persist_snapshot():
                task_lock_held.set()
                if not record_link_started.wait(timeout=2):
                    raise AssertionError("record commit did not reach task linking")
                if not plugin._persistent_state_lock.acquire(timeout=1):
                    raise AssertionError("task update blocked on storage lock while holding task lock")
                plugin._persistent_state_lock.release()

            def link_record(task_id, record_id):
                record_link_started.set()
                original_link(task_id, record_id)

            plugin._persist_web_tasks_locked = persist_snapshot
            plugin._link_generation_record_to_task = link_record

            def run(operation):
                try:
                    operation()
                except BaseException as exc:
                    errors.append(exc)

            task_update = threading.Thread(
                target=run,
                args=(lambda: plugin._set_web_image_task("task", status="running"),),
                daemon=True,
            )
            record_commit = threading.Thread(
                target=run,
                args=(lambda: plugin._commit_generation_records({"id": "record", "task_id": "task", "success": True}),),
                daemon=True,
            )
            task_update.start()
            assert task_lock_held.wait(timeout=1)
            record_commit.start()
            task_update.join(timeout=3)
            record_commit.join(timeout=3)

            assert not task_update.is_alive()
            assert not record_commit.is_alive()
            assert errors == []
            assert plugin._web_tasks["task"]["record_ids"] == ["record"]

    def test_record_detail_includes_redacted_task_summary(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._web_task_lock = threading.RLock()
            plugin._web_tasks = {
                "web-12345678-2": {
                    "task_id": "web-12345678-2",
                    "status": "partial_success",
                    "source": "web-test",
                    "media_type": "image",
                    "generation_stage": "partial",
                    "generation_stage_label": "部分完成",
                    "requested_count": 3,
                    "completed_count": 2,
                    "succeeded_count": 2,
                    "failed_count": 1,
                    "request_data": {"api_key": "provider-secret"},
                    "result": {},
                }
            }
            plugin._commit_generation_record(
                {
                    "id": "detail-task-record",
                    "task_id": "web-12345678-2",
                    "success": True,
                    "generated_image_paths": [],
                }
            )

            summary = plugin.get_record_for_web("detail-task-record")["task_summary"]
            assert summary["task_id"] == "web-12345678-2"
            assert summary["source_label"] == "Web 试画"
            assert summary["status"] == "partial_success"
            assert summary["completed_count"] == 2
            assert "provider-secret" not in json.dumps(summary, ensure_ascii=False)

    def test_favorite_asset_cache_path_is_protected(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            favorite = Path(plugin.generated_dir) / "favorite.png"
            ordinary = Path(plugin.generated_dir) / "ordinary.png"
            favorite.write_bytes(b"f" * (6 * 1024 * 1024))
            ordinary.write_bytes(b"o" * (6 * 1024 * 1024))
            plugin.config.image_cache_limit_mb = 10
            plugin._commit_generation_record(
                {"id": "fav", "success": True, "favorite": True, "generated_image_paths": ["favorite.png"]}
            )
            preview = plugin.get_cache_cleanup_preview()
            assert all(item["path"] != "favorite.png" for item in preview["would_delete"])

    def test_live_canvas_media_is_protected_until_session_deleted(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio import StudioStore

        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            relationship_store = StudioStore(os.path.join(root, "studio"))
            creative_store = StudioStore(os.path.join(root, "creative"), canvas_mode="creative")
            relationship = relationship_store.create("关系网")
            creative = creative_store.create("创作画布")
            (Path(plugin.generated_dir) / "relationship.png").write_bytes(b"r")
            (Path(plugin.generated_dir) / "creative.png").write_bytes(b"c")
            relationship_store.attach_run_finish(
                relationship["id"], "task-relationship", success=True, result_paths=["relationship.png"]
            )
            creative_store.attach_run_finish(
                creative["id"], "task-creative", success=True, result_paths=["creative.png"]
            )
            plugin.studio = relationship_store
            plugin.creative_canvas = creative_store

            protected = set(plugin._asset_protected_cache_paths())
            assert {"relationship.png", "creative.png"}.issubset(protected)

            relationship_store.delete(relationship["id"])
            protected = set(plugin._asset_protected_cache_paths())
            assert "relationship.png" not in protected
            assert "creative.png" in protected

    def test_cache_cleanup_enforces_count_without_deleting_record_media(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            referenced = Path(plugin.generated_dir) / "referenced.png"
            referenced.write_bytes(b"r")
            plugin._commit_generation_record(
                {"id": "keep", "success": True, "generated_image_paths": ["referenced.png"]}
            )
            for index in range(11):
                path = Path(plugin.generated_dir) / f"orphan-{index:02}.png"
                path.write_bytes(bytes([index]))
                os.utime(path, (1000 + index, 1000 + index))

            preview = plugin.get_cache_cleanup_preview()
            assert preview["total_count"] == 12
            assert preview["would_delete_count"] == 2
            assert all(item["path"] != "referenced.png" for item in preview["would_delete"])

            cleaned = plugin._cleanup_image_cache_if_needed()
            assert len(cleaned["deleted"]) == 2
            assert cleaned["deleted_count"] == 2
            assert cleaned["deleted_bytes"] == 2
            assert cleaned["total_count"] == 10
            assert referenced.exists()

    def test_cache_cleanup_orders_record_media_by_record_time(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin.config.image_cache_limit_count = 10
            old_paths = ["request-old.png", "generated-old.png"] + [f"old-{index:02}.png" for index in range(4)]
            new_paths = ["request-new.png", "generated-new.png"] + [f"new-{index:02}.png" for index in range(4)]
            for index, path_name in enumerate([*old_paths, *new_paths]):
                path = Path(plugin.generated_dir) / path_name
                path.write_bytes(bytes([index]))
            # Make the newest request file look oldest on disk. Cleanup must
            # still use the generation record time for referenced media.
            os.utime(Path(plugin.generated_dir) / "request-new.png", (1000, 1000))
            os.utime(Path(plugin.generated_dir) / "request-old.png", (2000, 2000))
            os.utime(Path(plugin.generated_dir) / "generated-old.png", (2000, 2000))
            plugin._records = [
                {
                    "id": "record-new",
                    "time": "2026-09-12 12:00:00",
                    "created_ts": 1_789_149_567.1792,
                    "success": True,
                    "request_image_paths": ["request-new.png"],
                    "generated_image_paths": [*new_paths[1:]],
                },
                {
                    "id": "record-old",
                    "time": "2026-09-11 12:00:00",
                    "created_ts": 1_789_149_567.1792,
                    "success": True,
                    "request_image_paths": ["request-old.png"],
                    "generated_image_paths": [*old_paths[1:]],
                },
            ]
            plugin._persist_records()

            preview = plugin.get_cache_cleanup_preview()
            assert preview["total_count"] == 12
            # Records are evicted as a whole group: the old record's request
            # image and generated images leave together, never split.
            assert preview["would_delete_count"] == 6
            assert {item["path"] for item in preview["would_delete"]} == set(old_paths)

            cleaned = plugin._cleanup_image_cache_if_needed()
            assert set(cleaned["deleted"]) == set(old_paths)
            for path_name in old_paths:
                assert not (Path(plugin.generated_dir) / path_name).exists()
            for path_name in new_paths:
                assert (Path(plugin.generated_dir) / path_name).exists()

    def test_inflight_request_media_survives_cleanup_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            # A request image written for a request whose record is not
            # committed yet must be protected like referenced media.
            rel_path = plugin._save_cache_image(b"pending", "request", "image/png")
            pending = Path(plugin.generated_dir) / rel_path
            assert pending.exists()

            # Over-limit orphans would normally be deleted; the reservation
            # keeps the pending request file alive.
            for index in range(12):
                path = Path(plugin.generated_dir) / f"orphan-{index:02}.png"
                path.write_bytes(bytes([index]))
                os.utime(path, (1000 + index, 1000 + index))
            plugin._cleanup_image_cache_if_needed()
            assert pending.exists()

            # The reservation survives a fresh instance (restart) via the
            # journal file in the data directory.
            revived = GenerationStoreMixin()
            revived.data_dir = root
            revived.generated_dir = plugin.generated_dir
            assert rel_path in revived._inflight_media_paths()

            # Once a record references the media the reservation is dropped.
            plugin._commit_generation_record(
                {"id": "committed", "success": True, "request_image_paths": [rel_path]}
            )
            assert rel_path not in plugin._inflight_media_paths()
            assert pending.exists()

    def test_cache_limit_below_record_retention_is_reported(self) -> None:
        from astrbot_plugin_selfie_image.webui.services import build_health_payload

        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin.config.image_cache_limit_count = 10
            plugin.config.image_record_keep_limit = 50
            plugin.config_path = os.path.join(root, "selfie_image_config.json")
            plugin.records_path = os.path.join(root, "generation_records.json")
            plugin.records_db_path = os.path.join(root, "generation_records.sqlite3")
            plugin.media_sources_dir = os.path.join(root, "media_sources")
            plugin._channel_health_lock = threading.RLock()
            plugin._channel_health = {}
            payload = build_health_payload(plugin)
            assert payload["record_keep_limit"] == 50
            assert "小于记录保留量" in payload["cache_limit_warning"]

            plugin.config.image_cache_limit_count = 100
            payload = build_health_payload(plugin)
            assert payload["cache_limit_warning"] == ""

    def test_manual_cache_cleanup_requires_matching_preview_token(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            for index in range(11):
                path = Path(plugin.generated_dir) / f"orphan-{index:02}.png"
                path.write_bytes(bytes([index]))
                os.utime(path, (1000 + index, 1000 + index))

            preview = plugin.cleanup_image_cache_from_web()
            assert preview["requires_confirmation"] is True
            plan = preview["preview"]
            assert plan["would_delete_count"] == 1
            assert len(plan["plan_token"]) == 32

            try:
                plugin.cleanup_image_cache_from_web(confirm=True, plan_token="stale-token")
            except ValueError as exc:
                assert "重新预览" in str(exc)
            else:
                raise AssertionError("stale cache cleanup token should be rejected")
            assert len(list(Path(plugin.generated_dir).iterdir())) == 11

            result = plugin.cleanup_image_cache_from_web(confirm=True, plan_token=plan["plan_token"])
            assert result["confirmed"] is True
            assert len(result["result"]["deleted"]) == 1
            assert result["result"]["total_count"] == 10

    def test_manual_cleanup_rejects_plan_when_candidate_is_deleted_or_added(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            for index in range(11):
                path = Path(plugin.generated_dir) / f"orphan-{index:02}.png"
                path.write_bytes(bytes([index]))
                os.utime(path, (1000 + index, 1000 + index))

            preview = plugin.cleanup_image_cache_from_web()
            plan = preview["preview"]
            planned_path = Path(plugin.generated_dir) / plan["would_delete"][0]["path"]
            planned_path.unlink()
            with pytest.raises(ValueError, match="重新预览"):
                plugin.cleanup_image_cache_from_web(confirm=True, plan_token=plan["plan_token"])

            replacement = Path(plugin.generated_dir) / "new.png"
            replacement.write_bytes(b"new")
            with pytest.raises(ValueError, match="重新预览"):
                plugin.cleanup_image_cache_from_web(confirm=True, plan_token=plan["plan_token"])

    def test_cache_cleanup_plan_scans_cache_directory_once(self, monkeypatch) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            for index in range(11):
                (Path(plugin.generated_dir) / f"orphan-{index:02}.png").write_bytes(bytes([index]))

            import astrbot_plugin_selfie_image.generation.generation_store as store_module

            real_walk = store_module.os.walk
            walk_calls = []

            def counting_walk(path):
                walk_calls.append(path)
                yield from real_walk(path)

            monkeypatch.setattr(store_module.os, "walk", counting_walk)
            plan = plugin.get_cache_cleanup_preview()

            assert plan["total_count"] == 11
            # Baseline before the optimization: stats and candidate planning
            # each walked the complete cache directory.
            assert len(walk_calls) == 1

    def test_manual_cleanup_rejects_preview_when_protection_changes(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            for index in range(11):
                path = Path(plugin.generated_dir) / f"orphan-{index:02}.png"
                path.write_bytes(bytes([index]))
                os.utime(path, (1000 + index, 1000 + index))

            preview = plugin.cleanup_image_cache_from_web()
            plan = preview["preview"]
            protected = plan["would_delete"][0]["path"]
            plugin._commit_generation_record(
                {"id": "pin-after-preview", "success": True, "pinned": True, "generated_image_paths": [protected]}
            )
            with pytest.raises(ValueError, match="重新预览"):
                plugin.cleanup_image_cache_from_web(confirm=True, plan_token=plan["plan_token"])

    def test_manual_cleanup_executes_confirmed_nested_video_plan_without_recomputing(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            video_dir = Path(plugin.generated_dir) / "video"
            video_dir.mkdir()
            for index in range(10):
                path = Path(plugin.generated_dir) / f"image-{index:02}.png"
                path.write_bytes(bytes([index]))
                os.utime(path, (1100 + index, 1100 + index))
            video = video_dir / "clip.mp4"
            video.write_bytes(b"video")
            os.utime(video, (1000, 1000))

            preview = plugin.cleanup_image_cache_from_web()
            token = preview["preview"]["plan_token"]
            calls = []
            original_plan = plugin._cache_cleanup_plan

            def counted_plan(*args, **kwargs):
                calls.append(True)
                return original_plan(*args, **kwargs)

            plugin._cache_cleanup_plan = counted_plan
            result = plugin.cleanup_image_cache_from_web(confirm=True, plan_token=token)
            assert result["confirmed"] is True
            assert result["result"]["deleted"] == ["video/clip.mp4"]
            assert not video.exists()
            assert len(calls) == 1

    def test_manual_cleanup_with_no_candidates_is_confirmed_without_deleting_records(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            for index in range(10):
                path = Path(plugin.generated_dir) / f"kept-{index:02}.png"
                path.write_bytes(bytes([index]))
            plugin._commit_generation_record(
                {"id": "kept-record", "success": True, "generated_image_paths": ["kept-00.png"]}
            )

            result = plugin.cleanup_image_cache_from_web(confirm=True, plan_token="")
            assert result["confirmed"] is True
            assert result["result"]["deleted"] == []
            assert len(plugin._records) == 1

    def test_asset_query_paginates_and_combines_filters(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._records = [
                {
                    "id": "asset-a",
                    "time": "2026-09-07 12:00:00",
                    "source": "group",
                    "source_label": "群 A",
                    "used_model": "model-a",
                    "media_type": "image",
                    "success": True,
                    "favorite": True,
                    "tags": ["portrait"],
                    "original_prompt": "blue portrait",
                    "generated_image_paths": ["a.png"],
                },
                {
                    "id": "asset-b",
                    "time": "2026-09-06 12:00:00",
                    "source": "private",
                    "source_label": "私聊",
                    "used_model": "model-b",
                    "media_type": "video",
                    "success": False,
                    "pinned": True,
                    "tags": ["motion"],
                    "original_prompt": "red motion",
                    "generated_video_paths": ["b.mp4"],
                },
                {
                    "id": "asset-c",
                    "time": "2026-09-05 12:00:00",
                    "source": "group",
                    "source_label": "群 B",
                    "used_model": "model-a",
                    "media_type": "image",
                    "success": True,
                    "tags": ["portrait"],
                    "original_prompt": "green portrait",
                    "generated_image_paths": ["c.png"],
                },
            ]
            plugin._persist_records()

            rows, meta = plugin.query_asset_records(
                source="group",
                model="model-a",
                media_type="image",
                success=True,
                tag="portrait",
                keyword="portrait",
                offset=1,
                limit=1,
            )
            assert [row["id"] for row in rows] == ["asset-c"]
            assert meta == {"total": 3, "filtered": 2, "offset": 1, "limit": 1}

    def test_batch_asset_metadata_and_delete_preserve_shared_cache(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            shared = Path(plugin.generated_dir) / "shared.png"
            unique = Path(plugin.generated_dir) / "unique.png"
            shared.write_bytes(b"shared")
            unique.write_bytes(b"unique")
            plugin._records = [
                {"id": "asset-a", "generated_image_paths": ["shared.png", "unique.png"], "success": True},
                {"id": "asset-b", "generated_image_paths": ["shared.png"], "success": True},
            ]
            plugin._persist_records()

            result = plugin.update_records_asset_metadata(
                ["asset-a", "asset-b"], {"favorite": True, "tags": ["batch"]}
            )
            assert result["updated_count"] == 2
            assert all(row["favorite"] for row in plugin.get_asset_records())
            deleted = plugin.delete_records(["asset-a"])
            assert deleted["deleted_count"] == 1
            assert shared.is_file()
            assert not unique.is_file()
            plugin.delete_records(["asset-b"])
            assert not shared.is_file()

    def test_asset_metadata_export_and_import_only_updates_existing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._records = [
                {
                    "id": "asset-a",
                    "success": True,
                    "favorite": True,
                    "pinned": False,
                    "tags": ["old"],
                    "note": "before",
                    "generated_image_sources": [{"type": "base64", "value": "data:image/png;base64,SECRET"}],
                    "generated_image_paths": ["a.png"],
                }
            ]
            plugin._persist_records()
            exported = plugin.export_asset_metadata()
            assert exported["format"] == "selfie-image-asset-metadata"
            assert exported["records"][0]["id"] == "asset-a"
            assert "SECRET" not in json.dumps(exported, ensure_ascii=False)

            imported = plugin.import_asset_metadata(
                {
                    "version": 1,
                    "records": [
                        {"id": "asset-a", "favorite": False, "pinned": True, "tags": ["new"], "note": "after"},
                        {"id": "missing", "favorite": True},
                    ],
                }
            )
            assert imported["updated"] == ["asset-a"]
            assert imported["missing"] == ["missing"]
            assert imported["updated_count"] == 1
            current = plugin.get_asset_records()[0]
            assert current["favorite"] is False
            assert current["pinned"] is True
            assert current["tags"] == ["new"]
            assert current["note"] == "after"

    def test_asset_tag_list_returns_counts(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            plugin = self._plugin(root)
            plugin._records = [
                {"id": "a", "tags": ["portrait", "blue"]},
                {"id": "b", "tags": ["portrait"]},
            ]
            plugin._persist_records()
            assert plugin.list_asset_tags() == [
                {"tag": "portrait", "count": 2},
                {"tag": "blue", "count": 1},
            ]
