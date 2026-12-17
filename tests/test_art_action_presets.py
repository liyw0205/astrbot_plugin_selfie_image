"""Art actions stay discoverable and retain their authored staging on use."""

import json
import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from astrbot_plugin_selfie_image.cos import cos_looks as cos
from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.features.creative_features import parse_variation_request
from astrbot_plugin_selfie_image.generation.image_prompt_service import ImagePromptService
from astrbot_plugin_selfie_image.prompts.command_parser import expand_user_text_with_preset
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
from astrbot_plugin_selfie_image.studio.studio import (
    BUILTIN_PROMPTS,
    global_prompt_presets,
    prompt_owns_staging,
)
from astrbot_plugin_selfie_image.webui.prompt_controller import PromptCatalogController


ART_ACTION_IDS = (
    "preset_art_overhead_prone_diagonal",
    "preset_defeat_wall_seated_slump",
    "preset_defeat_mat_side_lying",
    "preset_defeat_table_head_down",
    "preset_art_low_key_rimlight_portrait",
    "preset_shoji_doorway_caught_snapshot",
)
BUILTINS_BY_ID = {item["id"]: item for item in BUILTIN_PROMPTS}
ART_ACTIONS = [BUILTINS_BY_ID[preset_id] for preset_id in ART_ACTION_IDS]


@pytest.mark.parametrize("existing", [False, True])
def test_art_actions_seed_and_appear_in_managed_special_action_filters(tmp_path, existing):
    if existing:
        (tmp_path / ImagePresetManager.PRESET_FILENAME).write_text(
            json.dumps({"custom": {"prompt": "keep my custom prompt"}}), encoding="utf-8",
        )
    manager = ImagePresetManager(str(tmp_path))
    controller = PromptCatalogController(SimpleNamespace(
        list_managed_prompt_presets_for_web=lambda _: manager.list_management(),
    ))
    visible = {row["id"]: row for row in global_prompt_presets()}
    for preset_filter in ("special", "action"):
        for preset in ART_ACTIONS:
            page = controller.list_presets({
                "kind": "image", "preset_filter": preset_filter,
                "search": preset["title"], "offset": "0", "limit": "1",
            }, managed=True).data
            assert page["total"] == 1
            row = page["items"][0]
            assert row["name"] == preset["title"]
            assert row["prompt"] == preset["prompt"]
            assert row["preset_group"] == row["special_group"] == "action"
            assert row["source"] == "builtin"
            assert row["aspect_ratio"] == row["resolution"] == ""
            assert visible[preset["id"]]["preset_group"] == "action"

    # Newly seeded defaults must survive reopening an existing store.
    reopened = ImagePresetManager(str(tmp_path))
    for preset in ART_ACTIONS:
        assert reopened.resolve(preset["title"])["prompt"] == preset["prompt"]
    if existing:
        assert reopened.resolve("custom")["prompt"] == "keep my custom prompt"


@pytest.mark.parametrize("preset", ART_ACTIONS, ids=lambda item: item["id"])
@pytest.mark.parametrize("selection", ["named", "动作预设", "特殊预设"])
@pytest.mark.parametrize("has_refs", [False, True])
def test_art_action_expansion_preserves_body_and_overrides_random_cos_staging(
    tmp_path, preset, selection, has_refs,
):
    manager = ImagePresetManager(str(tmp_path))
    name = preset["title"] if selection == "named" else selection

    def choose(choices):
        assert preset in choices
        return preset

    with patch("astrbot_plugin_selfie_image.prompts.preset.random.choice", side_effect=choose):
        expanded, aspect, resolution, resolved_name = expand_user_text_with_preset(
            name + " --ar 3:2 -res 8K", presets=manager,
            default_aspect_ratio="9:16", default_resolution="1K",
        )
    assert expanded == preset["prompt"]
    assert (aspect, resolution, resolved_name) == ("3:2", "8K", name)
    assert prompt_owns_staging(expanded)

    look = {"id": "fixture", "title": "fixture costume", "prompt": "蓝色外套，银色纽扣。"}
    with (
        patch.object(cos, "pick_cos_variation", side_effect=AssertionError("random staging")),
        patch.object(cos, "pick_cos_framing", side_effect=AssertionError("random crop")),
    ):
        action = cos.build_cos_look_action(
            expanded, has_refs, camera="selfie", picker=lambda **_: look,
        )
        web = cos.build_cos_third_person_prompt("COS 换装：" + look["prompt"] + expanded)
        for prompt in (action, web):
            assert prompt.count(preset["prompt"]) == 1
            assert look["prompt"] in prompt
            assert "【cam:third】" in prompt
            assert "【cos_staging:preset】" in prompt
            assert not re.search(r"【cos_(?:pose|scene|framing|combo|view|lighting):", prompt)
            assert cos.build_cos_third_person_prompt(prompt) == prompt


@pytest.mark.parametrize("preset", ART_ACTIONS, ids=lambda item: item["id"])
@pytest.mark.parametrize("variation_option", ["", " --vary pose"])
def test_shared_web_and_batch_parsing_keeps_multiline_staging(preset, variation_option):
    service = ImagePromptService(SimpleNamespace(config=AICatConfig.from_dict({})))
    text, aspect, resolution = service.parse_prompt_options(
        preset["prompt"] + " --ar 3:2 -res 8K" + variation_option,
    )
    text, enabled, field = parse_variation_request(text)
    assert text == preset["prompt"]
    assert prompt_owns_staging(text)
    assert (aspect, resolution) == ("3:2", "8K")
    assert (enabled, field) == (bool(variation_option), "pose" if variation_option else "")


@pytest.mark.parametrize("preset", ART_ACTIONS, ids=lambda item: item["id"])
def test_art_action_upgrade_preserves_user_edits_and_explicit_deletions(tmp_path, preset):
    path = tmp_path / ImagePresetManager.PRESET_FILENAME
    edited = preset["prompt"] + "\nkeep my custom lighting"
    path.write_text(json.dumps({preset["title"]: {"prompt": edited}}), encoding="utf-8")
    manager = ImagePresetManager(str(tmp_path))
    assert manager.resolve(preset["title"])["prompt"] == edited
    assert manager.remove(preset["title"])[0]
    reopened = ImagePresetManager(str(tmp_path))
    assert not reopened.has_preset(preset["title"])
    assert reopened.is_builtin_deleted(preset["title"])
