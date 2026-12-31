"""Bundled NAI artist presets: four loli artist tags added, old ones retired, 鬼针草 fixed."""

import json

from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager


NEW_LEADS = {
    "akashio (loli ace)": "akashio (loli ace)",
    "irori": "artist:irori",
    "kikurage (crayon arts)": "kikurage (crayon arts)",
    "saga inu": "saga inu",
}


def test_new_builtin_artist_presets_present_and_wired(tmp_path):
    manager = NaiArtistPresetManager(str(tmp_path))
    seed = manager._builtin_seed()

    for name, lead in NEW_LEADS.items():
        assert name in seed, f"missing builtin preset: {name}"
        prompt = seed[name]["prompt"]
        assert prompt.strip(), name
        assert lead in prompt, (name, prompt)
        assert seed[name]["description"].strip(), name

    # Old bundled presets are gone; 鬼针草 uses the verified chen bin tag.
    assert "奈夫 naff" not in seed
    assert "cunnyfunky" not in seed
    assert "chen bin" in seed["鬼针草"]["prompt"]

    # Newly added presets ship disabled until the user enables them.
    found = {row["name"]: row for row in manager.list_management()}
    for name in NEW_LEADS:
        assert name in found, name
        assert found[name]["enabled"] is False

    # find_artist resolves them.
    assert manager.find_artist("akashio (loli ace)")[1]
    assert manager.find_artist("ghost")[1] == ""


def test_old_builtin_artist_presets_removed_and_custom_preserved(tmp_path):
    (tmp_path / "nai_artist_presets.json").write_text(json.dumps({
        "奈夫 naff": {"prompt": "artist:y naf, [artist:chronozbergh]"},
        "cunnyfunky": {
            "prompt": (
                "artist:ask (askani), [artist:mika pikazo], [artist:wlop], "
                "realistic skin, subsurface lighting, volumetric lighting, painterly, thick paint"
            )
        },
        "我的自定义": {"prompt": "artist:custom"},
    }, ensure_ascii=False), encoding="utf-8")

    manager = NaiArtistPresetManager(str(tmp_path))
    names = {name for name, _ in manager.list()}

    assert "奈夫 naff" not in names
    assert "cunnyfunky" not in names
    assert "我的自定义" in names
    assert "akashio (loli ace)" in names


def test_legacy_oniharigusa_ghost_prompt_upgrades_to_chen_bin(tmp_path):
    (tmp_path / "nai_artist_presets.json").write_text(json.dumps({
        "鬼针草": {
            "prompt": "artist:oniharigusa, [artist:ke-ta], [artist:shimiba ryonosuke]",
            "description": "old bundled value",
        },
    }, ensure_ascii=False), encoding="utf-8")

    manager = NaiArtistPresetManager(str(tmp_path))
    prompt = manager.find_artist("鬼针草")[1]

    assert "chen bin" in prompt
    # A user-edited 鬼针草 value must not be overwritten.
    (tmp_path / "nai_artist_presets.json").write_text(json.dumps({
        "鬼针草": {"prompt": "artist:my own ghost style"},
    }, ensure_ascii=False), encoding="utf-8")
    manager = NaiArtistPresetManager(str(tmp_path))
    assert manager.find_artist("鬼针草")[1] == "artist:my own ghost style"
