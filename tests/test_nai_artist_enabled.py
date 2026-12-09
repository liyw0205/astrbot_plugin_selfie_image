import json
from unittest.mock import patch

import pytest

from astrbot_plugin_selfie_image.core.persistent_store import PersistentStoreConflictError
from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager


def test_legacy_and_new_artist_presets_default_to_disabled(tmp_path):
    (tmp_path / "nai_artist_presets.json").write_text(json.dumps({
        "legacy": {"prompt": "artist:old"},
    }), encoding="utf-8")
    manager = NaiArtistPresetManager(str(tmp_path))
    assert all(row["enabled"] is False for row in manager.list_management())
    assert manager.enabled_artists() == ([], "")
    assert manager.add("new", "artist:new")[0]
    assert all(row["enabled"] is False for row in manager.list_public())
    image = ImagePresetManager(str(tmp_path))
    assert all("enabled" not in row for row in image.list_management())


def test_multiple_enabled_artists_persist_through_edit_rename_and_import(tmp_path):
    manager = NaiArtistPresetManager(str(tmp_path))
    for name, prompt in (("A", "1.2::artist:a, artist:b::"), ("B", "{artist:c}")):
        assert manager.save_management({"name": name, "prompt": prompt})[0]
        assert manager.save_management({"name": name, "enabled": True})[0]
    manager = NaiArtistPresetManager(str(tmp_path))
    assert manager.enabled_artists() == (["A", "B"], "1.2::artist:a, artist:b::, {artist:c}")
    assert manager.save_management({"original_name": "A", "name": "AA", "prompt": "artist:d"})[0]
    assert manager.save_management({"name": "B", "prompt": "artist:e"})[0]
    exported = manager.list_management()
    imported = NaiArtistPresetManager(str(tmp_path / "imported"))
    imported.import_management(exported)
    assert imported.enabled_artists() == (["AA", "B"], "artist:d, artist:e")
    for name in ("AA", "B"):
        assert imported.save_management({"name": name, "enabled": False})[0]
    assert NaiArtistPresetManager(str(tmp_path / "imported")).enabled_artists() == ([], "")


def test_artist_toggle_keeps_fields_and_rejects_missing_name_or_invalid_boolean(tmp_path):
    manager = NaiArtistPresetManager(str(tmp_path))
    row = manager.list_management()[0]
    assert manager.save_management({"name": row["name"], "enabled": True})[0]
    updated = next(item for item in manager.list_management() if item["name"] == row["name"])
    assert updated == {**row, "enabled": True}
    assert not manager.save_management({"name": "missing", "enabled": True})[0]
    assert not manager.save_management({"name": row["name"], "enabled": "false"})[0]
    manager.remove(row["name"])
    reloaded = NaiArtistPresetManager(str(tmp_path))
    assert not reloaded.has_preset(row["name"])
    assert reloaded.enabled_artists() == ([], "")


def test_artist_toggle_conflict_and_write_failure_roll_back(tmp_path):
    manager = NaiArtistPresetManager(str(tmp_path))
    name = manager.list_management()[0]["name"]
    revision = manager.get_revision()
    newer = NaiArtistPresetManager(str(tmp_path))
    newer.save_management({"name": name, "enabled": True}, expected_revision=revision)
    with pytest.raises(PersistentStoreConflictError):
        manager.save_management({"name": name, "enabled": True}, expected_revision=revision)
    assert manager.enabled_artists() == ([], "")
    manager.load()
    with patch("astrbot_plugin_selfie_image.prompts.preset.save_json_file", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            manager.save_management({"name": name, "enabled": False})
    assert manager.enabled_artists()[0] == [name]
    assert NaiArtistPresetManager(str(tmp_path)).enabled_artists()[0] == [name]
