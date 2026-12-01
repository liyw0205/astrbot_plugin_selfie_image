"""Preset combinations expand once before COS staging and batch dispatch."""

import asyncio
from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.generation.image_prompt_service import ImagePromptService
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
from astrbot_plugin_selfie_image.studio.studio import action_prompt_presets, upper_prompt_presets


@pytest.fixture
def plugin(tmp_path):
    instance = object.__new__(SelfieImagePlugin)
    instance.config = AICatConfig.from_dict({})
    instance.presets = ImagePresetManager(str(tmp_path))
    return instance


@pytest.mark.parametrize("separator", [" ", "，", "/", "\n"])
@pytest.mark.parametrize("reverse", [False, True])
def test_all_fixed_presets_expand_and_action_controls_cos_pose(plugin, separator, reverse):
    names = ["外八字蹲姿吐舌", "侧胸镂空"]
    if reverse:
        names.reverse()
    expanded, _, _, primary = plugin._expand_cos_user_text_with_preset(separator.join(names))
    for name in names:
        assert plugin.presets.presets[name].prompt in expanded
        assert name not in expanded
    assert primary == "外八字蹲姿吐舌"
    assert expanded.index(plugin.presets.presets[names[0]].prompt) < expanded.index(
        plugin.presets.presets[names[1]].prompt
    )


@pytest.mark.parametrize("cos", [False, True])
def test_fixed_action_and_random_upper_expand_in_every_shot(plugin, monkeypatch, cos):
    selected = upper_prompt_presets()[:3]
    choices = iter(selected)
    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.prompts.preset.random.choice", lambda _: next(choices),
    )
    service = ImagePromptService(plugin)
    expand = service.expand_cos_special_preset_variants if cos else service.expand_dynamic_preset_variants
    variants, _, _, primary = expand("外八字蹲姿吐舌 上身预设", 3)
    assert len(variants) == 3
    assert primary == "外八字蹲姿吐舌"
    for variant, upper in zip(variants, selected):
        assert plugin.presets.presets["外八字蹲姿吐舌"].prompt in variant
        assert upper["prompt"] in variant
        assert "外八字蹲姿吐舌" not in variant
        assert "上身预设" not in variant


@pytest.mark.parametrize("cos", [False, True])
def test_multiple_random_groups_expand_per_shot_with_punctuation(plugin, monkeypatch, cos):
    action = action_prompt_presets()[0]
    upper = upper_prompt_presets()[0]
    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.studio.studio.dynamic_prompt_preset_groups",
        lambda: [("动作预设", [action]), ("上身预设", [upper])],
    )
    service = ImagePromptService(plugin)
    expand = service.expand_cos_special_preset_variants if cos else service.expand_dynamic_preset_variants
    variants, _, _, primary = expand("（上身预设），动作预设", 2)
    assert len(variants) == 2
    assert primary == "动作预设"
    for variant in variants:
        assert action["prompt"] in variant
        assert upper["prompt"] in variant
        assert "动作预设" not in variant and "上身预设" not in variant


def test_longest_complete_names_keep_punctuation_and_multiline_bodies(plugin):
    plugin.presets.add("摄影", "short preset")
    plugin.presets.add("摄影 夜景", "portrait\n  window light\n\nfabric texture")
    plugin.presets.add("动作：转身", "turn toward the door")
    expanded, _, _, name = plugin._expand_user_text_with_preset("摄影 夜景，动作：转身，手持红伞")
    assert expanded == "portrait\n  window light\n\nfabric texture，turn toward the door，手持红伞"
    assert name == "摄影 夜景"


def test_expansion_does_not_reparse_inserted_bodies_or_name_substrings(plugin):
    plugin.presets.add("窗边", "use 捧脸 as a literal word")
    expanded, _, _, _ = plugin._expand_user_text_with_preset("窗边，蓝色背景")
    assert expanded == "use 捧脸 as a literal word，蓝色背景"
    untouched = "不要捧脸，保持原动作；上身预设说明，MY上身预设，动作预设XYZ"
    assert plugin._expand_user_text_with_preset(untouched)[0] == untouched
    assert plugin._expand_cos_special_preset_variants(untouched, 3) == ([], "", "", "")


def test_combined_preset_options_respect_explicit_command_overrides(plugin):
    plugin.presets.add("窗边", "portrait\n  window light 2K")
    plugin.presets.add("纹理", "fabric texture")
    expanded, aspect, resolution, _ = plugin._expand_user_text_with_preset(
        "窗边 纹理 --ar 3:4 -res 4K"
    )
    assert expanded.startswith("portrait\n  window light")
    assert expanded.split() == ["portrait", "window", "light", "fabric", "texture"]
    assert (aspect, resolution) == ("3:4", "4K")


def test_cos_command_combines_action_and_random_upper_before_dispatch(plugin, monkeypatch):
    selected = next(item for item in upper_prompt_presets() if item["title"] == "侧胸镂空")
    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.studio.studio.dynamic_prompt_preset_groups",
        lambda: [("上身预设", [selected])],
    )
    captured = {}

    async def handle(**kwargs):
        captured.update(kwargs)
        if False:
            yield None

    plugin._handle_selfie_command = handle
    event = SimpleNamespace(message_str="/看看COS 外八字蹲姿吐舌 上身预设 3", plain_result=lambda text: text)

    async def invoke():
        return [item async for item in plugin.cmd_look_cos(event)]

    asyncio.run(invoke())
    assert captured["requested_count_override"] == 3
    assert captured["suppress_cos_pose"] is True
    assert "【cos_pose:" not in captured["fallback"]
    assert "人物站在" not in captured["fallback"]
    assert "成年女性角色外八字蹲在地上" in captured["fallback"]
    assert "吐舌头" in captured["fallback"]
    assert "大面积侧向镂空结构" in captured["fallback"]
    assert len(captured["rebuild_special_preset_variants"]) == 3
