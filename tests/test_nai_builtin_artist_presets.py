"""Bundled NAI artist presets include the newly added naff / oniharigusa / cunnyfunky chains."""

from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager


def test_new_builtin_artist_presets_present_and_wired(tmp_path):
    manager = NaiArtistPresetManager(str(tmp_path))
    seed = manager._builtin_seed()

    expected_lead = {
        "奈夫 naff": "y naf",
        "鬼针草": "oniharigusa",
        "cunnyfunky": "ask (askani)",
    }
    for name, lead in expected_lead.items():
        assert name in seed, f"missing builtin preset: {name}"
        prompt = seed[name]["prompt"]
        assert prompt.strip(), name
        assert lead in prompt, (name, prompt)
        assert seed[name]["description"].strip(), name

    # Newly added presets ship disabled until the user enables them.
    found = {row["name"]: row for row in manager.list_management()}
    for name in expected_lead:
        assert name in found, name
        assert found[name]["enabled"] is False

    # find_artist resolves them (case-insensitive on the ascii name).
    assert manager.find_artist("cunnyfunky")[0] == "cunnyfunky"
    assert manager.find_artist("奈夫 naff")[1]
