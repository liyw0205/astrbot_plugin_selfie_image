"""Isolated synthetic storage benchmark; never opens production data."""

import argparse
import asyncio
import base64
import gc
import hashlib
import importlib.util
import json
from pathlib import Path
import random
import resource
import runpy
import shutil
import sys
import tempfile
import threading
import time
import tracemalloc
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]


def install_baseline(path):
    for name in ("record_database", "prompt_lookup", "generation_store"):
        module_name = "astrbot_plugin_selfie_image.generation." + name
        spec = importlib.util.spec_from_file_location(module_name, path / "generation" / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)


def process_memory():
    result = {"peak_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    try:
        lines = Path("/proc/self/smaps_rollup").read_text().splitlines()
        for line in lines:
            key, _, value = line.partition(":")
            if key in {"Rss", "Pss", "Swap"}:
                result[key.lower() + "_kib"] = int(value.split()[0])
    except OSError:
        result["procfs_unavailable"] = True
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--prepare", type=Path)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--image-fixture", type=Path)
    parser.add_argument("--records", type=int, default=1000)
    args = parser.parse_args()
    runpy.run_path(str(ROOT / "tests" / "conftest.py"))
    if args.baseline:
        install_baseline(args.baseline)
    from astrbot_plugin_selfie_image.generation.record_database import RecordDatabase
    from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin
    from astrbot_plugin_selfie_image.generation.record_cache import estimated_size
    from astrbot_plugin_selfie_image.core.provider_parser import extract_openai_images_data
    from astrbot_plugin_selfie_image.core.media_memory import media_to_thread
    if args.prepare:
        database = RecordDatabase(str(args.prepare))
        database.replace_records([
            {"id": f"r{i}", "time": f"2026-12-07 {i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}",
             "image_code": f"A{i:05d}", "success": True, "task_id": f"t{i}",
             "original_prompt": f"synthetic portrait {i} " + "p" * 20000,
             "request_data": {"request_prompt_en": f"synthetic portrait {i} " + "q" * 20000},
             "favorite": i == 0, "pinned": i == 1}
            for i in reversed(range(args.records))
        ])
        from PIL import Image
        image_path = args.image_fixture or args.prepare.with_suffix(".png")
        with Image.frombytes("L", (1024, 1024), random.Random(0).randbytes(1024 * 1024)) as gray:
            with gray.convert("RGB") as image:
                image.save(image_path, format="PNG")
        print(json.dumps({"prepared_records": args.records, "image_fixture": str(image_path)}))
        return
    if not args.database:
        parser.error("--database is required")
    image_path = args.image_fixture or args.database.with_suffix(".png")
    if not image_path.is_file():
        parser.error("prepare the PNG fixture first or supply --image-fixture")
    with tempfile.TemporaryDirectory(prefix="selfie-memory-") as temporary:
        root = Path(temporary)
        shutil.copy2(args.database, root / "generation_records.sqlite3")
        def store():
            host = GenerationStoreMixin()
            host.data_dir = str(root)
            host.records_path = str(root / "generation_records.json")
            host.records_db_path = str(root / "generation_records.sqlite3")
            host.media_sources_dir = str(root / "media_sources")
            host.generated_dir = str(root / "image_cache")
            Path(host.generated_dir).mkdir(exist_ok=True)
            host.config = SimpleNamespace(image_record_keep_limit=1000, image_cache_limit_mb=200, image_cache_limit_count=100)
            host._records_lock = threading.RLock()
            host._records = []
            host._record_seq = 0
            host._prepare_record_image_fingerprint = lambda _: None
            host._records = host._load_records()
            host._record_seq = host._restore_record_sequence()
            return host
        tracemalloc.start()
        phases = []
        def sample(phase, host=None, duration=None, *, measure_cache=True):
            live, peak = tracemalloc.get_traced_memory()
            row = {"phase": phase, "python_live_bytes": live, "python_peak_bytes": peak, **process_memory()}
            if host is not None:
                database = host._record_database()
                cache = getattr(database, "_detail_cache", None)
                with database._connection() as connection:
                    durable_rows = connection.execute("SELECT COUNT(*) FROM generation_records").fetchone()[0]
                row.update({"summary_rows": len(host._records),
                            "detail_rows": len(cache.rows) if cache else 0, "detail_bytes": cache.size_bytes if cache else 0,
                            "durable_rows": durable_rows})
                if measure_cache:
                    row["record_cache_bytes"] = estimated_size(host._records)
            if duration is not None:
                row["duration_ms"] = round(duration * 1000, 2)
            phases.append(row)
            tracemalloc.reset_peak()
        started = time.monotonic()
        host = store()
        sample("startup", host, time.monotonic() - started)
        gc.collect()
        sample("idle", host)
        started = time.monotonic()
        for i in range(20):
            host.query_asset_records(keyword="portrait", offset=i * 25, limit=25)
            host.get_record_for_web(f"r{i}", view="summary")
        sample("list_polling", host, time.monotonic() - started)
        fixture_bytes = image_path.read_bytes()
        fixture_digest = hashlib.sha256(fixture_bytes).hexdigest()
        encoded = base64.b64encode(fixture_bytes).decode("ascii")
        del fixture_bytes
        async def mock_generation(index):
            decode = asyncio.to_thread if args.baseline else media_to_thread
            images = await decode(extract_openai_images_data, {"data": [{"b64_json": encoded}]})
            path = await asyncio.to_thread(host._save_cache_image, images[0], "mock")
            await asyncio.to_thread(host._commit_generation_records, {
                "id": f"mock{index}", "task_id": f"mock-task{index}", "success": True,
                "original_prompt": "synthetic mock", "generated_image_paths": [path],
                "generated_image_sources": [{"type": "base64", "value": encoded}],
            })
            sample("generation_progress", host, measure_cache=False)
        async def load():
            await asyncio.gather(*(mock_generation(index) for index in range(10)))
        started = time.monotonic()
        asyncio.run(load())
        del encoded
        gc.collect()
        sample("generation_stable", host, time.monotonic() - started)
        del host
        gc.collect()
        sample("unloaded")
        host = store()
        sample("reloaded", host)
        print(json.dumps({"mode": "baseline" if args.baseline else "bounded", "records": args.records,
                          "image_fixture_sha256": fixture_digest,
                          "python": sys.version.split()[0], "phases": phases}, separators=(",", ":")))


if __name__ == "__main__":
    main()
