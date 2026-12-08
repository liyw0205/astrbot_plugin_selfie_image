"""Durable history remains accessible outside bounded in-memory caches."""

import asyncio
import copy
from contextlib import contextmanager
import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin
from astrbot_plugin_selfie_image.generation.record_cache import estimated_size
from astrbot_plugin_selfie_image.generation.record_database import RecordDatabase
from astrbot_plugin_selfie_image.core.media_memory import media_to_thread
from astrbot_plugin_selfie_image.core.utils import redact_generation_record, summarize_record_for_list
from astrbot_plugin_selfie_image.generation.prompt_lookup import CODE_PATTERN
from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin


def make_store(root, count=180):
    store = GenerationStoreMixin()
    store.data_dir = str(root)
    store.records_path = str(root / "generation_records.json")
    store.records_db_path = str(root / "generation_records.sqlite3")
    store.media_sources_dir = str(root / "media_sources")
    store.generated_dir = str(root / "image_cache")
    Path(store.generated_dir).mkdir(exist_ok=True)
    store.config = SimpleNamespace(image_record_keep_limit=1000, image_cache_limit_mb=200, image_cache_limit_count=100)
    store._records_lock = threading.RLock()
    store._records = []
    store._record_seq = 0
    db = store._record_database()
    db.replace_records([
        {"id": f"r{i}", "time": f"2026-12-08 12:{i // 60:02d}:{i % 60:02d}",
         "image_code": f"A{i:05d}", "task_id": f"t{i}", "success": True,
         "original_prompt": f"portrait {i} " + "x" * 20000,
         "request_data": {"request_prompt_en": f"portrait {i} " + "y" * 20000},
         "favorite": i == 0, "pinned": i == 1,
         "request_image_paths": ["shared.png"], "generated_image_paths": [f"result{i}.png"]}
        for i in reversed(range(count))
    ])
    store._records = store._load_records()
    return store


def test_startup_and_list_do_not_parse_full_payload(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    loads = json.loads
    def limited_loads(value, *args, **kwargs):
        assert len(value) < 10000, "list/startup parsed a full detail payload"
        return loads(value, *args, **kwargs)
    monkeypatch.setattr(json, "loads", limited_loads)
    store._records = store._load_records()
    rows, meta = store.query_asset_records(keyword="portrait", offset=120, limit=25)
    assert len(rows) == 25 and meta["total"] == 180
    assert len(store._records) <= 64
    assert estimated_size(store._records) <= 512 * 1024


def test_cache_external_detail_updates_reuse_and_persistence(tmp_path):
    store = make_store(tmp_path)
    assert "r0" not in {row["id"] for row in store._records}
    assert len(store.get_record_for_web("r0")["original_prompt"]) > 20000
    assert len(store.get_record_reuse_payload("r0")["prompt"]) > 20000
    assert store._prompt_record_patch("r0", {"delivery_messages": [{"message_id": "42"}]})
    store.update_record_asset_metadata("r0", {"favorite": True, "tags": ["kept"], "note": "outside"})
    store._persist_records()
    assert store._record_database().count_records() == 180
    assert store._generation_record("r0")["note"] == "outside"
    event = SimpleNamespace()
    store._prompt_record_allowed = lambda event, row: True
    assert store._prompt_record_by_code(event, "A00000")["id"] == "r0"
    assert store.get_generation_metrics()["total_retained_records"] == 180
    assert store.delete_records(["r0"])["deleted_count"] == 1
    assert store._record_database().get_record("r0") is None
    assert store._record_database().count_records() == 179


def test_detail_cache_item_and_byte_limits_and_invalidation(tmp_path):
    store = make_store(tmp_path)
    db = store._record_database()
    for i in range(180):
        row = db.get_record(f"r{i}")
        row["request_data"]["request_prompt_en"] = "mutated"
    cache = db._detail_cache
    assert len(cache.rows) <= 16 and cache.size_bytes <= 2 * 1024 * 1024
    assert db.get_record("r179")["request_data"]["request_prompt_en"] != "mutated"
    db.upsert_record({"id": "huge", "request_data": {"body": "z" * (3 * 1024 * 1024)}})
    assert db.get_record("huge")["request_data"]["body"]
    assert "huge" not in cache.rows
    db.update_metadata("r179", note="fresh")
    assert db.get_record("r179")["note"] == "fresh"
    db.delete_records(["r179"])
    assert db.get_record("r179") is None


@pytest.mark.parametrize("journal", ["WAL", "DELETE"])
def test_legacy_prompt_codes_backfill_without_open_read_cursor(tmp_path, monkeypatch, journal):
    store = make_store(tmp_path, count=220)
    db = store._record_database()
    for index in range(220):
        row = db.get_record(f"r{index}")
        row["image_code"] = "" if index % 3 == 0 else "abc123"
        db.upsert_record(row)
    with db._connection() as connection:
        connection.execute(f"PRAGMA journal_mode={journal}")
    original_connection = db._connection

    @contextmanager
    def quick_connection():
        with original_connection() as connection:
            connection.execute("PRAGMA busy_timeout=50")
            yield connection

    monkeypatch.setattr(db, "_connection", quick_connection)
    store._records = store._load_records()
    codes = db.image_codes()
    assert len(codes) == 220 and all(CODE_PATTERN.fullmatch(code) for code in codes)
    assert len(store._records) <= 64
    assert db.count_records() == 220


def test_migration_excludes_bad_payload_and_repairs_old_writer_projection(tmp_path):
    store = make_store(tmp_path, count=2)
    db = store._record_database()
    with db._connection() as connection:
        connection.execute("UPDATE generation_records SET payload = '{broken', list_summary = '{}' WHERE id = 'r0'")
        connection.execute("UPDATE generation_records SET list_summary = '{}' WHERE id = 'r1'")
        connection.execute("PRAGMA user_version=1")
    migrated = RecordDatabase(db.path)
    rows, meta = migrated.query_records(summary=True)
    assert [row["id"] for row in rows] == ["r1"] and meta["filtered"] == 1
    assert meta["total"] == 2  # The existing unfiltered total counts durable rows.
    assert [row["id"] for row in migrated.iter_records(summary=True)] == ["r1"]
    with migrated._connection() as connection:
        connection.execute("UPDATE generation_records SET list_summary = '{}' WHERE id = 'r1'")
    reopened = RecordDatabase(db.path)
    assert [row["id"] for row in reopened.iter_records(summary=True)] == ["r1"]


@pytest.mark.parametrize("success,location", [(False, "attempts"), (True, "attempts"), (False, "response_data")])
def test_legacy_failure_summary_matches_detail_enrichment(tmp_path, success, location):
    store = make_store(tmp_path, count=2)
    record = {"id": "legacy", "success": success, "image_code": "ABC123"}
    attempts = [{"label": "gateway/nai", "success": False, "error": "The Gems balance is insufficient.", "attempt": 1}]
    if success:
        attempts.append({"label": "fallback/gpt", "success": True, "attempt": 2})
    if location == "response_data":
        record["response_data"] = {"attempts": attempts}
    else:
        record["attempts"] = attempts
    store._record_database().upsert_record(record)
    expected = redact_generation_record(summarize_record_for_list(store._enrich_record_for_web(copy.deepcopy(record))))
    rows, _ = store.query_asset_records()
    assert next(row for row in rows if row["id"] == "legacy") == expected


def test_sequence_restores_above_cache_external_protected_record(tmp_path):
    store = make_store(tmp_path)
    db = store._record_database()
    db.upsert_record(db.get_record("r0"), sequence=9000)
    assert "r0" not in {row["id"] for row in store._records}
    store._record_seq = store._restore_record_sequence()
    store._commit_generation_records({"id": "fresh", "success": True, "time": "2026-12-08 13:00:00"})
    with db._connection() as connection:
        assert connection.execute("SELECT seq FROM generation_records WHERE id = 'fresh'").fetchone()[0] == 9001
    assert db.get_record("r0")["favorite"]


@pytest.mark.parametrize("status", ["queued", "running", "succeeded", "failed", "cancelled", "expired"])
def test_terminal_task_media_compacts_only_saved_files_without_mutation(tmp_path, status):
    store = make_store(tmp_path, count=2)
    Path(store.generated_dir, "saved.png").write_bytes(b"fixture")
    tasks = WebTaskMixin()
    tasks._compact_media_sources = store._compact_media_sources
    sources = [{"type": "base64", "value": "inline"}, {"type": "base64", "value": "missing-file"}]
    task = {"status": status, "result": {
        "generated_image_paths": ["saved.png", "missing.png"], "generated_image_sources": sources,
        "response_data": {"generated_image_sources": copy.deepcopy(sources), "error": "retry evidence"},
        "request_data": {"prompt": "same request"}, "attempts": [{"success": False, "error": "upstream"}],
    }}
    original = copy.deepcopy(task)
    reduced = tasks._compact_finished_task_media(task)
    assert task == original
    if status in {"queued", "running"}:
        assert reduced is task
        return
    for node in (reduced["result"], reduced["result"]["response_data"]):
        assert node["generated_image_sources"] == [{"type": "cache_path", "value": "saved.png"}, sources[1]]
    assert reduced["result"]["request_data"] == original["result"]["request_data"]
    assert reduced["result"]["attempts"] == original["result"]["attempts"]


def test_media_outside_cache_and_canvas_inflight_protection(tmp_path):
    store = make_store(tmp_path)
    shared = Path(store.generated_dir) / "shared.png"
    shared.write_bytes(b"media")
    outside = Path(store.generated_dir) / "result0.png"
    outside.write_bytes(b"media")
    sidecar = Path(store._sidecar_path("r0"))
    sidecar.write_text(json.dumps({"generated_image_sources": [{"type": "cache_path", "value": "result0.png"}]}))
    store._prune_orphan_media_sidecars(store._records)
    assert sidecar.exists() and "result0.png" in store._asset_protected_cache_paths()
    store.studio = SimpleNamespace(referenced_cache_paths=lambda: [str(outside)])
    store._register_inflight_media(["shared.png"])
    store.delete_records(["r0"])
    assert shared.exists() and outside.exists()
    store.clear_recent_records()
    assert shared.exists() and outside.exists()


def test_media_backpressure_waits_for_cancelled_worker_and_releases_slots():
    lock = threading.Lock()
    release = threading.Event()
    entered = threading.Event()
    active = peak = count = 0
    def work():
        nonlocal active, peak, count
        with lock:
            active += 1
            count += 1
            peak = max(peak, active)
            if active == 2:
                entered.set()
        try:
            assert release.wait(3)
        finally:
            with lock:
                active -= 1
        return b"decoded"
    async def run():
        tasks = [asyncio.create_task(media_to_thread(work)) for _ in range(6)]
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            tasks[0].cancel()
            await asyncio.sleep(0.03)
            assert count == 2 and not tasks[0].done()
        finally:
            release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert isinstance(results[0], asyncio.CancelledError)
        assert results[1:] == [b"decoded"] * 5
        assert await media_to_thread(lambda: "released") == "released"
    asyncio.run(run())
    assert peak == 2 and active == 0
