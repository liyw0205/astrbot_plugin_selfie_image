"""LLM and command preset expansion share aspect-ratio precedence."""

from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.generation.image_prompt_service import ImagePromptService
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager


@pytest.mark.parametrize("default", ["9:16", "1:1"])
@pytest.mark.parametrize("metadata", ["", "4:5"])
@pytest.mark.parametrize("body,expected", [
    ("portrait --ar 16:9", "16:9"),
    ("portrait --aspect_ratio 2:3", "2:3"),
    ("portrait 16:9", "16:9"),
    ("portrait 比例：原比例", "原比例"),
    ("portrait\n\nnatural light --ar 9:16", "9:16"),
    ("subject", ""),
])
@pytest.mark.parametrize("override", ["", " --ar 1:1", " --ar 原比例", " 比例：原比例", " 2:3"])
def test_preset_aspect_precedence_matches_command_and_llm(tmp_path, default, metadata, body, expected, override):
    presets = ImagePresetManager(str(tmp_path))
    assert presets.save_management({"name": "WideFixture", "prompt": body, "aspect_ratio": metadata})[0]
    service = ImagePromptService(SimpleNamespace(
        config=AICatConfig.from_dict({"image": {"default_aspect_ratio": default}}),
        presets=presets,
    ))
    raw = "WideFixture" + override
    expected = {
        " --ar 1:1": "1:1", " --ar 原比例": "原比例",
        " 比例：原比例": "原比例", " 2:3": "2:3",
    }.get(override, expected or metadata or default)
    llm = service.resolve_image_preset(raw)
    command = service.expand_user_text_with_preset(raw)
    assert llm[1] == command[1] == expected
    assert llm[3] == command[3] == "WideFixture"
    assert "--ar" not in llm[0] and "--aspect_ratio" not in llm[0]
    if "\n" in body:
        assert "\n\n" in llm[0] and "\n\n" in command[0]


@pytest.mark.parametrize("aspect", ["9:16", "1:1", "原比例"])
@pytest.mark.parametrize("override,expected", [("", ""), (" --ar 2:3", "2:3")])
def test_llm_explicit_aspect_argument_overrides_preset_but_not_current_options(tmp_path, aspect, override, expected):
    presets = ImagePresetManager(str(tmp_path))
    assert presets.save_management({"name": "WideFixture", "prompt": "portrait --ar 16:9", "aspect_ratio": "4:5"})[0]
    service = ImagePromptService(SimpleNamespace(config=AICatConfig.from_dict({}), presets=presets))
    assert service.resolve_image_preset("WideFixture" + override, aspect_ratio=aspect)[1] == (expected or aspect)
