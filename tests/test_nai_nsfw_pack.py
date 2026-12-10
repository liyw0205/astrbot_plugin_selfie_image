"""Optional NSFW pack: build, verify, install, load, delete, mirrors, resume."""

import hashlib
import io
import json
import time
import zipfile

import pytest

from astrbot_plugin_selfie_image.nai import nsfw_pack
from astrbot_plugin_selfie_image.nai import random_prompts as pools


def make_row(index, model):
    return {
        "id": f"qt_{model}_nsfw_{index:04d}",
        "title": f"Recipe {index}",
        "rating": "nsfw",
        "positive": f"1girl, solo, nsfw, scene {index}",
        "negative": "bad hands",
        "character_prompts": [{"label": "char1", "prompt": f"blue hair {index}", "negative": ""}],
        "source": {"collection": "suozhang_r18", "entry_id": f"src-{index}", "author": "test"},
    }


def build_pack(directory, *, tamper_archive=False, manifest_override=None):
    directory.mkdir(parents=True, exist_ok=True)
    files = {}
    blobs = {}
    for stem, model, count in (("random_nai45_nsfw", "nai4.5", 3), ("random_nai5_nsfw", "nai5", 2)):
        rows = [make_row(index, model) for index in range(count)]
        payload = {"version": 1, "model": model, "rating": "nsfw", "count": len(rows),
                   "part": 1, "parts": 1, "items": rows}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        name = f"{stem}_01.json"
        blobs[name] = data
        files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in blobs.items():
            bundle.writestr(name, data)
    archive = buffer.getvalue()
    clean_sha = hashlib.sha256(archive).hexdigest()
    if tamper_archive:
        broken = bytearray(archive)
        broken[60] ^= 0xFF
        archive = bytes(broken)
    manifest = {
        "version": 1, "release": "nai-prompt-pack-v1", "generated_at": "2026-12-10T00:00:00+00:00",
        "archive_size": len(archive), "archive_sha256": clean_sha,
        "counts": {"nai4.5": 3, "nai5": 2}, "files": files,
    }
    if manifest_override:
        manifest_override(manifest)
    return archive, json.dumps(manifest).encode("utf-8")


def fake_stream(archive, manifest, *, fail_first=0):
    calls = {"count": 0}

    def stream(url, destination, *, timeout, progress=None, should_stop=None):
        if should_stop and should_stop():
            raise nsfw_pack.DownloadCancelled("下载已取消")
        calls["count"] += 1
        if calls["count"] <= fail_first:
            raise nsfw_pack.NsfwPackError("加速源不可用：模拟超时")
        body = manifest if url.endswith("json") else archive
        destination.write_bytes(body)
        if progress:
            progress(len(body), len(body))
        return len(body)

    return stream, calls


def prepare(monkeypatch, archive, manifest, *, fail_first=0):
    stream, calls = fake_stream(archive, manifest, fail_first=fail_first)
    monkeypatch.setattr(nsfw_pack, "_stream_to_file", stream)
    monkeypatch.setattr(nsfw_pack, "probe_mirrors", lambda timeout=0: [])
    nsfw_pack._preferred_mirrors = []
    nsfw_pack._task = None
    return calls


def test_install_verify_load_and_delete(tmp_path, monkeypatch):
    archive, manifest = build_pack(tmp_path / "build")
    prepare(monkeypatch, archive, manifest)
    pools.clear_random_nai_cache()

    result = nsfw_pack.install(tmp_path)
    assert result.installed and result.counts == {"nai4.5": 3, "nai5": 2}
    assert result.files == 2

    rows = nsfw_pack.load_pool(tmp_path, "nai5")
    assert len(rows) == 2 and all(row["rating"] == "nsfw" for row in rows)

    items = pools.load_random_nai_nsfw_prompts("nai5", str(tmp_path))
    assert len(items) == 2 and all("nsfw" in item.positive for item in items)

    nsfw_pack.remove(tmp_path)
    pools.clear_random_nai_cache()
    assert not nsfw_pack.status(tmp_path).installed
    with pytest.raises(nsfw_pack.NsfwPackError):
        nsfw_pack.load_pool(tmp_path, "nai5")


def test_install_falls_back_to_next_mirror(tmp_path, monkeypatch):
    archive, manifest = build_pack(tmp_path / "build")
    calls = prepare(monkeypatch, archive, manifest, fail_first=1)
    progress = []
    result = nsfw_pack.install(tmp_path, progress=progress.append)
    assert result.installed
    assert calls["count"] >= 3  # one failed manifest, then manifest + archive
    assert any(row.get("mirror") for row in progress)


def test_install_rejects_tampered_archive(tmp_path, monkeypatch):
    archive, manifest = build_pack(tmp_path / "build", tamper_archive=True)
    prepare(monkeypatch, archive, manifest)
    with pytest.raises(nsfw_pack.NsfwPackError):
        nsfw_pack.install(tmp_path)
    assert not nsfw_pack.status(tmp_path).installed


def test_install_rejects_manifest_with_path_traversal(tmp_path, monkeypatch):
    def add_evil(manifest):
        manifest["files"]["../evil.json"] = manifest["files"].pop("random_nai5_nsfw_01.json")

    archive, manifest = build_pack(tmp_path / "build", manifest_override=add_evil)
    prepare(monkeypatch, archive, manifest)
    with pytest.raises(nsfw_pack.NsfwPackError):
        nsfw_pack.install(tmp_path)


def test_background_task_reports_progress_and_reuses_running_task(tmp_path, monkeypatch):
    archive, manifest = build_pack(tmp_path / "build")
    prepare(monkeypatch, archive, manifest)

    first = nsfw_pack.start_download_task(tmp_path)
    assert first["task_id"]
    second = nsfw_pack.start_download_task(tmp_path)
    assert second["task_id"] == first["task_id"]

    snapshot = {}
    for _ in range(200):
        snapshot = nsfw_pack.task_snapshot() or {}
        if snapshot.get("status") in ("succeeded", "failed", "cancelled"):
            break
        time.sleep(0.05)
    assert snapshot["status"] == "succeeded", snapshot
    assert snapshot["result"]["installed"] is True
    assert nsfw_pack.status(tmp_path).installed


def test_cancel_background_task(tmp_path, monkeypatch):
    def slow_stream(url, destination, *, timeout, progress=None, should_stop=None):
        for _ in range(100):
            if should_stop and should_stop():
                raise nsfw_pack.DownloadCancelled("下载已取消")
            time.sleep(0.05)
        raise nsfw_pack.NsfwPackError("should have been cancelled")

    monkeypatch.setattr(nsfw_pack, "_stream_to_file", slow_stream)
    monkeypatch.setattr(nsfw_pack, "probe_mirrors", lambda timeout=0: [])
    nsfw_pack._preferred_mirrors = []
    nsfw_pack._task = None
    started = nsfw_pack.start_download_task(tmp_path)
    time.sleep(0.05)
    nsfw_pack.cancel_download_task(started["task_id"])
    snapshot = {}
    for _ in range(100):
        snapshot = nsfw_pack.task_snapshot() or {}
        if snapshot.get("status") == "cancelled":
            break
        time.sleep(0.05)
    assert snapshot["status"] == "cancelled"
    assert not nsfw_pack.status(tmp_path).installed


def test_nsfw_pool_requires_download(tmp_path):
    pools.clear_random_nai_cache()
    with pytest.raises(pools.PromptDataError):
        pools.load_random_nai_nsfw_prompts("nai4.5", str(tmp_path))


def test_sampling_switches_pool(tmp_path, monkeypatch):
    archive, manifest = build_pack(tmp_path / "build")
    prepare(monkeypatch, archive, manifest)
    nsfw_pack.install(tmp_path)
    pools.clear_random_nai_cache()
    try:
        sampled = pools.sample_random_nai_prompts("nai4.5", 2, "nsfw", str(tmp_path))
        assert len(sampled) == 2
        assert all("nsfw" in item.positive for item in sampled)
        assert pools.sample_random_nai_prompts("nai4.5", 1)[0].model == "nai4.5"
    finally:
        pools.clear_random_nai_cache()
