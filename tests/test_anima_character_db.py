"""Offline Anima character library: stdlib readers, pack install, anchors."""

from __future__ import annotations

import array
import gzip
import hashlib
import io
import json
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.core import prompt_pack
from astrbot_plugin_selfie_image.generation import anima_character_db as dbmod
from astrbot_plugin_selfie_image.generation.anima_character_db import (
    CharacterDB, CharacterLibraryError, anchor_context, annotate_result,
    character_context, ensure, find_mentions, format_anchor_notes, lookup,
    match_character,
)


def _npy(values, dtype, descr):
    typecode = {"<u4": "I", "<u2": "H", "|u1": "B"}[dtype]
    payload = array.array(typecode, values).tobytes()
    base = f"{{'descr': '{descr}', 'fortran_order': False, 'shape': ({len(values)},), }}".encode("latin1")
    pad = (16 - (10 + len(base) + 1) % 16) % 16
    header = base + b" " * pad + b"\n"
    return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(header)) + header + payload


def _write_db(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    fields = [
        {"id": "character", "label": "character", "count": 1, "group": "who"},
        {"id": "subject", "label": "subject", "count": 2, "group": "who"},
        {"id": "hair", "label": "hair", "count": 3, "group": "looks"},
        {"id": "eyes", "label": "eyes", "count": 4, "group": "looks"},
        {"id": "outfit", "label": "outfit", "count": 2, "group": "looks"},
    ]
    tags = [
        ["1girl", 1, 900, 0.1],
        ["solo", 1, 800, 0.1],
        ["long_hair", 2, 700, 0.1],
        ["aqua_hair", 2, 600, 0.1],
        ["aqua_eyes", 3, 500, 0.1],
        ["white_shirt", 4, 400, 0.1],
    ]
    meta = {
        "built": "test", "fields": fields, "tags": tags, "implies": {"5": [2]},
        "groups": {
            "hair_color": {"tags": [3], "multi": []},
            "hair_length": {"tags": [2], "multi": []},
            "eye_color": {"tags": [4], "multi": []},
            "subject": {"tags": [0, 1], "multi": []},
        },
        "soft": [], "colors": [], "aliases": {"2": ["long_hair"]},
        "series": [["vocaloid", 100]],
    }
    characters = [
        ["hatsune_miku", 100, "vocaloid", ["miku"], 1],
        ["unknown_char", 5, "", [], 1],
    ]
    # Miku lists tags 0,1,2,3,4,5; unknown_char lists only tag 0.
    indptr = [0, 6, 7]
    tag_ids = [0, 1, 2, 3, 4, 5, 0]
    percent = [90, 85, 80, 70, 75, 60, 90]
    (directory / "tags.json.gz").write_bytes(gzip.compress(json.dumps(meta).encode()))
    (directory / "characters.json.gz").write_bytes(gzip.compress(json.dumps(characters).encode()))
    with zipfile.ZipFile(directory / "character_tags.npz", "w") as archive:
        archive.writestr("indptr.npy", _npy(indptr, "<u4", "<u4"))
        archive.writestr("tags.npy", _npy(tag_ids, "<u2", "<u2"))
        archive.writestr("percent.npy", _npy(percent, "|u1", "|u1"))
    (directory / "meta.json").write_text(json.dumps({"version": 1, "license": "MIT"}), encoding="utf-8")
    (directory / "LICENSE").write_text("MIT License", encoding="utf-8")
    return directory


@pytest.fixture(autouse=True)
def _reset_library(monkeypatch):
    dbmod.clear_cache()
    dbmod.configure_data_path(None)
    monkeypatch.setattr(prompt_pack, "_TASKS", {})
    yield
    dbmod.clear_cache()
    dbmod.configure_data_path(None)


def test_character_db_reads_gzip_and_npz_without_numpy(tmp_path):
    directory = _write_db(tmp_path / "db")
    db = CharacterDB(directory).load()
    assert len(db.characters) == 2 and len(db.tags) == 6

    payload = db.lookup("miku")
    assert payload["matched"]["character"] == "hatsune miku"
    assert payload["matched"]["series"] == "vocaloid"
    assert payload["slots"]["character"] == ["hatsune miku"]
    assert "aqua eyes" in payload["identity_tags"]
    assert "white shirt" in payload["default_outfit_tags"]

    result = db.lookup("nobody_named_this")
    assert result["matched"] is None


def test_character_db_lookup_handles_alias_and_unknown(tmp_path):
    directory = _write_db(tmp_path / "db")
    payload = lookup(directory, "miku")
    assert payload["matched"]["character"] == "hatsune miku"
    assert find_mentions(directory, "draw hatsune miku in the rain")[0]["matched"]["character"] == "hatsune miku"


def test_character_db_rejects_broken_files(tmp_path):
    directory = _write_db(tmp_path / "db")
    (directory / "tags.json.gz").write_bytes(gzip.compress(b"{"))
    with pytest.raises(CharacterLibraryError):
        CharacterDB(directory).load()


def test_library_activation_and_detach(tmp_path, monkeypatch):
    directory = _write_db(tmp_path / "installed" / "prompt_packs" / "anima_characters" / "current")
    monkeypatch.setattr(prompt_pack, "data_dir_for", lambda pack, data_dir: directory)
    monkeypatch.setattr(prompt_pack, "_activate", lambda pack, resolved: dbmod.configure_data_path(resolved))
    resolved = prompt_pack.require_or_start(str(tmp_path), "anima_characters")
    assert resolved == directory
    assert dbmod.data_path() == directory
    assert match_character(directory, "miku")["matched"]["character"] == "hatsune miku"

    prompt_pack._deactivate("anima_characters")
    assert dbmod.data_path() is None


def test_missing_library_starts_download_once_and_does_not_block(tmp_path, monkeypatch):
    calls = []

    def fake_require(data_dir, pack):
        calls.append(pack)
        raise prompt_pack.PromptPackError("Anima 角色库数据尚未下载，已自动开始下载。请稍后重试。")

    monkeypatch.setattr(prompt_pack, "require_or_start", fake_require)
    monkeypatch.setattr(prompt_pack, "task_snapshot", lambda pack: {"status": "running"})

    notes, characters, state = anchor_context(str(tmp_path), "hatsune miku")
    assert notes == "" and characters == [] and state == "downloading"
    assert calls == ["anima_characters"]

    # A later call reuses the running task instead of starting another one.
    assert anchor_context(str(tmp_path), "hatsune miku")[2] == "downloading"
    assert calls == ["anima_characters", "anima_characters"]


def test_library_wait_state_is_reported_when_task_not_started(tmp_path, monkeypatch):
    def fake_require(data_dir, pack):
        raise prompt_pack.PromptPackError("所有下载源均失败")

    monkeypatch.setattr(prompt_pack, "require_or_start", fake_require)
    monkeypatch.setattr(prompt_pack, "task_snapshot", lambda pack: {"status": "failed"})
    directory, state = ensure(str(tmp_path))
    assert directory is None and state == "unavailable"


def test_format_anchor_notes_is_bounded_and_lists_slots(tmp_path):
    directory = _write_db(tmp_path / "db")
    presets = find_mentions(directory, "hatsune miku")
    notes = format_anchor_notes(presets)
    assert "hatsune miku（vocaloid）" in notes
    assert "身份/外观" in notes and "常见服饰" in notes
    assert format_anchor_notes([]) == ""


def test_annotate_result_records_library_match(tmp_path):
    directory = _write_db(tmp_path / "db")
    dbmod.configure_data_path(directory)
    result = annotate_result(
        {"character": "hatsune miku", "prompt": "1girl"},
        directory, state="ready", anchors=["hatsune miku"],
    )
    assert result["character_library"] == "ready"
    assert result["character_anchors"] == ["hatsune miku"]
    assert result["character_library_match"]["character"] == "hatsune miku"
    assert annotate_result("plain", directory) == "plain"


def test_prompt_pack_spec_allows_character_library_files():
    spec = prompt_pack.PACK_SPECS["anima_characters"]
    assert ".npz" in spec["extensions"] and ".gz" in spec["extensions"]
    assert spec["max_member_bytes"] >= 5_031_596
    assert prompt_pack.pack_archive("anima_characters") == "anima_characters_pack.zip"
    markers = [path.name for path in prompt_pack._pack_markers("anima_characters", Path("/x"))]
    assert markers == ["meta.json", "characters.json.gz", "tags.json.gz", "character_tags.npz"]


def test_manifest_validation_uses_pack_limits(tmp_path):
    manifest = {
        "version": 1, "pack": "anima_characters",
        "archive": {"name": "anima_characters_pack.zip", "size": 6_000_000, "sha256": "a" * 64},
        "files": {
            "character_tags.npz": {"size": 5_031_596, "sha256": "b" * 64},
            "characters.json.gz": {"size": 663_038, "sha256": "c" * 64},
            "LICENSE": {"size": 1065, "sha256": "d" * 64},
        },
    }
    validated = prompt_pack._validate_manifest("anima_characters", manifest)
    assert validated["pack"] == "anima_characters"

    with pytest.raises(prompt_pack.PromptPackError, match="非法文件"):
        prompt_pack._validate_manifest("anima_characters", {
            **manifest, "files": {"evil.exe": {"size": 10, "sha256": "e" * 64}},
        })
    with pytest.raises(prompt_pack.PromptPackError, match="体积非法"):
        prompt_pack._validate_manifest("anima_characters", {
            **manifest,
            "files": {"character_tags.npz": {"size": 9 * 1024 * 1024, "sha256": "b" * 64}},
        })


def test_anima_instruction_includes_anchors_only_when_given():
    from astrbot_plugin_selfie_image.generation.reverse_prompt import (
        anima_reverse_prompt_instruction, anima_text_prompt_instruction,
    )
    plain = anima_reverse_prompt_instruction()
    anchored = anima_reverse_prompt_instruction(character_notes="- hatsune miku（vocaloid）")
    assert "离线角色库" not in plain
    assert "hatsune miku" in anchored and "不得仅因这些条目" in anchored
    text_anchored = anima_text_prompt_instruction("画初音未来", character_notes="- hatsune miku")
    assert "hatsune miku" in text_anchored and "文字未指定角色" in text_anchored


def test_library_note_mentions_anchors_and_download_state():
    from astrbot_plugin_selfie_image.generation.reverse_prompt import anima_library_note
    assert anima_library_note({"character_anchors": ["hatsune miku"]}) == "离线角色库已锚定：hatsune miku"
    assert "首次下载中" in anima_library_note({"character_library": "downloading"})
    assert anima_library_note(None) == ""
    assert anima_library_note({"character_library": "ready"}) == ""


def test_anima_command_anchors_and_reports_library_state(tmp_path):
    from astrbot_plugin_selfie_image.features.audit_pipeline import AuditMixin

    captured = {}

    async def fake_call(provider, text, **kwargs):
        captured["text"] = text
        return json.dumps({
            "prompt": "1girl, solo, hatsune miku",
            "nl": "A girl with aqua twintails stands on stage.",
            "style": "动漫", "source_type": "动漫", "work": "VOCALOID", "character": "hatsune miku",
            "outfit": "白色上衣",
        }, ensure_ascii=False)

    host = SimpleNamespace(
        data_dir=str(tmp_path), config=SimpleNamespace(image_reverse_prompt_model=""),
        _call_auxiliary_model=AsyncMock(side_effect=fake_call),
        _permission_denied_message=lambda _event: "",
    )
    for name in ("_reverse_anima_image_prompt_with_llm", "_organize_anima_text_with_llm",
                 "_reverse_prompt_with_llm"):
        setattr(host, name, getattr(AuditMixin, name).__get__(host))
    import asyncio
    original = prompt_pack.require_or_start
    prompt_pack.require_or_start = lambda data_dir, pack: (_ for _ in ()).throw(
        prompt_pack.PromptPackError("Anima 角色库数据尚未下载，已自动开始下载。请稍后重试。")
    )
    prompt_pack.task_snapshot = lambda pack: {"status": "running"}
    try:
        result = asyncio.run(host._reverse_prompt_with_llm(
            object(), None, anima=True, source_text="hatsune miku in the rain",
        ))
    finally:
        prompt_pack.require_or_start = original
    assert "离线角色库" not in captured["text"]
    assert result["character_library"] == "downloading"
