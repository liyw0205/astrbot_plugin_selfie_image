"""Prompt pack lifecycle, fallback and cache invalidation contracts."""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from astrbot_plugin_selfie_image.core import prompt_pack
from astrbot_plugin_selfie_image.nai import random_prompts
from astrbot_plugin_selfie_image.prompts import random_image_pool


def _test_config_plugin(config):
    from astrbot_plugin_selfie_image.features.config_manager import ConfigurationMixin

    class Server:
        def __init__(self):
            self.started = []

        def start(self, host, port):
            self.started.append((host, port))

    plugin = object.__new__(ConfigurationMixin)
    plugin.config = config
    plugin.web_server = Server()
    return plugin


def _write_pack(root: Path, pack: str) -> Path:
    current = root / "prompt_packs" / pack / "current"
    current.mkdir(parents=True)
    if pack == "cos":
        looks = current / "looks"
        looks.mkdir()
        (looks / "index.json").write_text(
            json.dumps({"schema_version": 1, "files": [], "order": []}), encoding="utf-8"
        )
    elif pack == "random_image":
        (current / "index.json").write_text(
            json.dumps({"version": 1, "total": 0, "categories": []}), encoding="utf-8"
        )
    else:
        for name in ("random_nai45_1.json", "random_nai45_2.json", "random_nai5_1.json", "random_nai5_2.json"):
            (current / name).write_text(
                json.dumps({"version": 1, "model": "nai5" if "nai5" in name else "nai4.5", "count": 0, "items": []}),
                encoding="utf-8",
            )
        (current / "artist_presets.json").write_text(
            json.dumps({
                "version": 1, "default_artist": "", "quality_prompt": "",
                "translation_template": "", "presets": [],
            }),
            encoding="utf-8",
        )
        (current / "reference.json").write_text(
            json.dumps({"version": 1, "resolve_template": "", "control_tags": []}),
            encoding="utf-8",
        )
    (current / "install.json").write_text(
        json.dumps({"version": 1, "pack": pack, "release": "test", "installed_at": "now", "files": 1}),
        encoding="utf-8",
    )
    return current


@pytest.fixture(autouse=True)
def _isolate_runtime_paths(monkeypatch):
    monkeypatch.setattr(prompt_pack, "_TASKS", {})
    monkeypatch.setattr(prompt_pack, "_PREFERRED_MIRRORS", [])
    monkeypatch.setattr(random_image_pool, "_ACTIVE_PATH", None)
    monkeypatch.setattr(random_prompts, "_ACTIVE_PATH", None)
    yield
    prompt_pack.clear_data_caches()


def test_remove_deactivates_runtime_paths_and_clears_caches(tmp_path, monkeypatch):
    monkeypatch.setattr(prompt_pack, "_legacy_dir", lambda pack: None)
    target = _write_pack(tmp_path, "random_image")
    resolved = prompt_pack.require_or_start(str(tmp_path), "random_image")
    assert resolved == target
    assert random_image_pool._ACTIVE_PATH == target

    prompt_pack.remove(str(tmp_path), "random_image")

    assert not target.exists()
    assert random_image_pool._ACTIVE_PATH is None
    assert prompt_pack.data_dir_for("random_image", str(tmp_path)) is None


def test_remove_rejects_active_download_and_preserves_files(tmp_path):
    target = _write_pack(tmp_path, "cos")
    state = prompt_pack.DownloadState(task_id="running", pack="cos", status="running")
    prompt_pack._TASKS["cos"] = state

    with pytest.raises(prompt_pack.PromptPackError, match="正在下载"):
        prompt_pack.remove(str(tmp_path), "cos")
    assert target.is_dir()


def test_corrupt_installed_pack_is_not_reported_as_healthy(tmp_path, monkeypatch):
    monkeypatch.setattr(prompt_pack, "_legacy_dir", lambda pack: None)
    target = _write_pack(tmp_path, "random_image")
    (target / "index.json").write_text("{broken", encoding="utf-8")

    assert prompt_pack.data_dir_for("random_image", str(tmp_path)) is None
    status = prompt_pack.status(str(tmp_path), "random_image")
    assert status["installed"] is False
    assert status["corrupt"] is True


def test_web_startup_rejects_nonlocal_bind_without_token():
    plugin = _test_config_plugin(types.SimpleNamespace(
        web_enable=True, web_host="0.0.0.0", web_port=14514, web_token="",
    ))
    plugin._start_web_server()
    assert plugin.web_server.started == []

    plugin.config.web_host = "127.0.0.1"
    plugin._start_web_server()
    assert plugin.web_server.started == [("127.0.0.1", 14514)]



def test_require_or_start_repairs_activation_failure(tmp_path, monkeypatch):
    target = _write_pack(tmp_path, "cos")
    monkeypatch.setattr(prompt_pack, "_legacy_dir", lambda pack: None)
    monkeypatch.setattr(prompt_pack, "_deactivate", lambda pack: None)
    monkeypatch.setattr(
        prompt_pack, "_activate",
        lambda pack, resolved: (_ for _ in ()).throw(prompt_pack.PromptPackError("损坏")),
    )
    monkeypatch.setattr(
        prompt_pack, "start_download_task",
        lambda data_dir, pack: {"status": "running", "pack": pack},
    )

    with pytest.raises(prompt_pack.PromptPackError, match="自动重新下载"):
        prompt_pack.require_or_start(str(tmp_path), "cos")

    assert not target.exists()
    assert prompt_pack._legacy_disabled_marker(str(tmp_path), "cos").is_file()


def test_healthy_runtime_paths_require_parseable_markers(tmp_path):
    from astrbot_plugin_selfie_image.prompts import random_image_pool

    (tmp_path / "index.json").write_text("{bad", encoding="utf-8")
    assert random_image_pool._healthy_data_path(tmp_path) is False
    (tmp_path / "index.json").write_text("{}", encoding="utf-8")
    assert random_image_pool._healthy_data_path(tmp_path) is True


def test_nai_pack_requires_artist_and_reference_data_markers(tmp_path, monkeypatch):
    monkeypatch.setattr(prompt_pack, "_legacy_dir", lambda pack: None)
    target = _write_pack(tmp_path, "random_nai_sfw")
    assert prompt_pack.data_dir_for("random_nai_sfw", str(tmp_path)) == target

    (target / "reference.json").unlink()

    assert prompt_pack.data_dir_for("random_nai_sfw", str(tmp_path)) is None
    assert prompt_pack.status(str(tmp_path), "random_nai_sfw")["corrupt"] is True


def test_remove_suppresses_bundled_fallback_until_redownload(tmp_path, monkeypatch):
    legacy = tmp_path / "plugin" / "data" / "random_image"
    legacy.mkdir(parents=True)
    (legacy / "index.json").write_text(
        json.dumps({"version": 1, "total": 0, "categories": []}), encoding="utf-8"
    )
    monkeypatch.setattr(prompt_pack, "_legacy_dir", lambda pack: legacy if pack == "random_image" else None)
    target = _write_pack(tmp_path, "random_image")
    prompt_pack.require_or_start(str(tmp_path), "random_image")

    prompt_pack.remove(str(tmp_path), "random_image")

    assert prompt_pack.data_dir_for("random_image", str(tmp_path)) is None
    assert prompt_pack._legacy_disabled_marker(str(tmp_path), "random_image").is_file()
    assert not target.exists()


def test_probe_mirrors_orders_by_measured_speed(monkeypatch):
    labels = [label for label, _base in prompt_pack.MIRRORS]
    slowest, fastest, middle, direct = labels[0], labels[1], labels[2], labels[-1]
    speeds = {slowest: 1.0, fastest: 50.0, middle: 20.0, direct: 5.0}
    for label in labels:
        speeds.setdefault(label, 3.0)

    def fake_head(url, *, timeout, max_bytes=65536):
        label = next(label for label, base in prompt_pack.MIRRORS if url.startswith(base))
        return 4096, speeds[label]

    monkeypatch.setattr(prompt_pack, "_stream_to_head", fake_head)
    order = prompt_pack.probe_mirrors(asset="cos_manifest.json", timeout=5)
    assert [label for label, _base in order] == sorted(labels, key=lambda label: (-speeds[label], label))


def test_probe_mirrors_skips_unreachable_sources(monkeypatch):
    skipped_label, skipped_base = prompt_pack.MIRRORS[1]

    def fake_head(url, *, timeout, max_bytes=65536):
        if url.startswith(skipped_base):
            raise prompt_pack.PromptPackError("HTTP 503")
        return 4096, 10.0

    monkeypatch.setattr(prompt_pack, "_stream_to_head", fake_head)
    order = prompt_pack.probe_mirrors(asset="cos_manifest.json", timeout=5)
    assert all(label != skipped_label for label, _base in order)
    assert len(order) == len(prompt_pack.MIRRORS) - 1


def test_download_uses_probed_order_for_manifest_and_archive(monkeypatch, tmp_path):
    calls = []
    order = [("slow", "https://slow/"), ("fast", "https://fast/")]

    def fake_download(asset, *, mirror_order=None, **kwargs):
        calls.append((asset, [label for label, _base in mirror_order or []]))
        kwargs["destination"].write_bytes(
            b'{"archive":{"size":7,"sha256":"' + b"a" * 64 + b'"}}'
            if asset.endswith("manifest.json") else b"payload"
        )
        return (mirror_order or [("none", "")])[0][0]

    monkeypatch.setattr(prompt_pack, "_download_with_fallback", fake_download)
    monkeypatch.setattr(prompt_pack, "_validate_manifest", lambda pack, value: value)
    monkeypatch.setattr(prompt_pack, "_sha256_file", lambda path: "a" * 64)
    monkeypatch.setattr(prompt_pack, "_extract", lambda archive, manifest, target: None)
    monkeypatch.setattr(prompt_pack, "status", lambda data_dir, pack: {"installed": True})
    monkeypatch.setattr(prompt_pack, "probe_mirrors", lambda **kwargs: order)
    manifest = {"archive": {"size": 7, "sha256": "a" * 64}}
    monkeypatch.setattr(prompt_pack, "_validate_manifest", lambda pack, value: manifest)

    prompt_pack.install(str(tmp_path), "cos")
    assert calls == [
        ("cos_manifest.json", ["slow", "fast"]),
        ("cos_pack.zip", ["slow", "fast"]),
    ]


def test_migrate_legacy_copies_bundled_data_without_overwriting(tmp_path, monkeypatch):
    bundled = tmp_path / "plugin" / "data" / "random_image"
    bundled.mkdir(parents=True)
    index = {"version": 1, "total": 0, "categories": []}
    (bundled / "index.json").write_text(json.dumps(index), encoding="utf-8")
    data_dir = tmp_path / "plugin_data"
    monkeypatch.setattr(prompt_pack, "_legacy_dir", lambda pack: bundled if pack == "random_image" else None)

    report = prompt_pack.migrate_legacy_packs(str(data_dir))
    current = data_dir / "prompt_packs" / "random_image" / "current"
    assert report["migrated"] == ["random_image"]
    assert (current / "index.json").is_file()
    assert prompt_pack.data_dir_for("random_image", str(data_dir)) == current

    report = prompt_pack.migrate_legacy_packs(str(data_dir))
    assert report["migrated"] == []
