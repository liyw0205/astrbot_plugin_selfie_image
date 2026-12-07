"""Partial face finish stays opt-in without changing capture or identity rules."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.cos.cos_looks import build_cos_look_action
from astrbot_plugin_selfie_image.cos.leg_focus import build_leg_focus_action, leg_focus_appearance_prompt
from astrbot_plugin_selfie_image.features.persona import (
    PersonaManager, appearance_type_output_instruction, normalize_appearance_type,
)
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts.prompt_templates import (
    PARTIAL_FACE_MOSAIC_PROMPTS, build_selfie_builtin_prompt, extract_user_prompt,
    partial_face_mosaic_prompt, photographic_realism_prompt, resolve_appearance_type,
)
from astrbot_plugin_selfie_image.prompts.selfie_actions import (
    build_group_selfie_action, build_selfie_look_action, build_third_person_look_action,
)


@pytest.mark.parametrize("value", ["real_mosaic", "真人-马赛克遮脸", "真人马赛克遮脸", "马赛克遮脸"])
def test_mosaic_type_aliases_round_trip(tmp_path, value):
    persona = PersonaManager(tmp_path)
    before = persona.get()
    assert normalize_appearance_type(value) == "real_mosaic"
    assert resolve_appearance_type(value) == "real_mosaic"
    assert persona.set_appearance_type(value) == "real_mosaic"
    for key in before.keys() - {"appearance_type", "updated_at"}:
        assert persona.get()[key] == before[key]
    reloaded = PersonaManager(tmp_path)
    assert reloaded.get_appearance_type() == "real_mosaic"
    assert reloaded.appearance_type_label() == "真人-马赛克遮脸"


@pytest.mark.parametrize("configured,user_text,expected", [
    ("real_mosaic", "自然自拍", "real_mosaic"),
    ("real_mosaic", "更真实一点", "real_mosaic"),
    ("real_mosaic", "真人照片", "real_mosaic"),
    ("real_mosaic", "more realistic", "real_mosaic"),
    ("real_mosaic", "改成动漫风格", "anime"),
    ("real_mosaic", "不要动漫风格", "real_mosaic"),
    ("real_mosaic", "取消马赛克", "real"),
    ("real_mosaic", "取消马赛克遮脸", "real"),
    ("real_mosaic", "不加局部马赛克遮脸", "real"),
    ("real_mosaic", "不要马赛克遮脸，真人照片", "real"),
    ("real_mosaic", "no face mosaic", "real"),
    ("real_mosaic", "without partial face mosaic", "real"),
    ("real_mosaic", "不要取消马赛克", "real_mosaic"),
    ("anime", "取消马赛克", "anime"),
    ("auto", "不要马赛克", "auto"),
    ("anime", "真人-马赛克遮脸", "real_mosaic"),
    ("real", "partial face mosaic", "real_mosaic"),
    ("real", "局部马赛克遮脸，然后改成动漫风格", "anime"),
    ("real", "动漫风格，然后用局部马赛克遮脸", "real_mosaic"),
])
def test_mosaic_request_override_preserves_medium_semantics(configured, user_text, expected):
    assert resolve_appearance_type(configured, user_text) == expected


@pytest.mark.parametrize("language", ["zh", "en"])
def test_mosaic_finish_is_partial_and_idempotent(language):
    rule = partial_face_mosaic_prompt("real_mosaic", language=language)
    assert rule == PARTIAL_FACE_MOSAIC_PROMPTS[language]
    assert partial_face_mosaic_prompt("real_mosaic", language=language, existing_text=rule) == ""
    assert partial_face_mosaic_prompt("real_mosaic", language=language, existing_text="\n  ".join(rule.split())) == ""
    for medium in ("auto", "real", "anime"):
        assert partial_face_mosaic_prompt(medium, language=language) == ""
    terms = (
        ("四分之一至五分之二", "原面部肤色与明暗", "嘴部", "不铺满整张脸", "不模糊整张照片", "不强行补脸", "仅处理 AI 主角")
        if language == "zh" else
        ("one quarter to two fifths", "original skin colors and shading", "mouth", "never the entire face", "not whole-image blur", "invent a face", "only the AI main subject")
    )
    assert all(term in rule for term in terms)
    assert photographic_realism_prompt("real_mosaic", language=language) == photographic_realism_prompt("real", language=language)
    assert leg_focus_appearance_prompt("real_mosaic", language) == leg_focus_appearance_prompt("real", language)
    assert appearance_type_output_instruction("real_mosaic") == appearance_type_output_instruction("real")


def _action(mode, request="", medium="real_mosaic"):
    if mode == "raw":
        return "自拍 " + request
    if mode == "cos":
        return build_cos_look_action(request, appearance_type=medium, force_id="roxy_cream", camera="third")
    if mode == "group":
        return build_group_selfie_action(request, appearance_type=medium, has_identity_reference=True)
    if mode == "legs":
        return build_leg_focus_action(request, force_pose="kneeling_sit_back")
    if mode == "third":
        return build_third_person_look_action(request, appearance_type=medium)
    return build_selfie_look_action(request, appearance_type=medium)


@pytest.mark.parametrize("mode", ["selfie", "third", "cos", "group", "legs"])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_builtin_paths_add_exactly_one_partial_face_rule(mode, language):
    action = _action(mode)
    assert extract_user_prompt(action) == ""
    prompt = build_selfie_builtin_prompt(action, language=language, has_reference_image=True, appearance_type="real_mosaic")
    assert prompt.count(PARTIAL_FACE_MOSAIC_PROMPTS[language]) == 1
    if mode == "group":
        assert "distinct live-action adult identity" in prompt or "彼此不同的成年真人身份" in prompt
    if language == "en" and mode != "legs":
        assert "primary reference's visual medium" not in prompt
    # A rule present in a raw action omitted by the compact ZH scaffold must
    # not suppress the final rule that is actually sent to the image model.
    with_rule = action + "\n" + PARTIAL_FACE_MOSAIC_PROMPTS[language]
    prompt = build_selfie_builtin_prompt(with_rule, language=language, has_reference_image=True, appearance_type="real_mosaic")
    assert prompt.count(PARTIAL_FACE_MOSAIC_PROMPTS[language]) == 1


@pytest.mark.parametrize("mode", ["raw", "selfie", "third", "cos", "group", "legs"])
@pytest.mark.parametrize("english", [False, True])
@pytest.mark.parametrize("user_text,expected_rule", [("", True), ("取消马赛克", False), ("动漫风格", False)])
def test_final_command_and_llm_prompt_paths(tmp_path, mode, english, user_text, expected_rule):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.persona = PersonaManager(tmp_path)
    plugin.persona.set_appearance_type("real_mosaic")
    plugin.config = SimpleNamespace(image_max_batch_count=10)
    plugin._ensure_daily_selfie_schedule = AsyncMock()
    identity = ImageReference(data=b"identity", mime_type="image/png")
    plugin._persona_identity_reference = lambda **_kw: identity
    plugin._prompt_en_needed = lambda *_a, **_kw: english
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": True}))
    action = _action(mode, user_text, resolve_appearance_type("real_mosaic", user_text))
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    rule = PARTIAL_FACE_MOSAIC_PROMPTS["en" if english else "zh"]
    assert prompt.count(rule) == int(expected_rule)
    assert refs == [identity]
    assert plugin.persona.get_appearance_type() == "real_mosaic"
    llm_prompt = plugin.persona.build_selfie_prompt(action, bot_name="Test", personality="", has_reference_image=True)
    assert llm_prompt.count(PARTIAL_FACE_MOSAIC_PROMPTS["zh"]) == int(expected_rule)


def test_mosaic_type_is_available_in_command_and_web(tmp_path):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.persona = PersonaManager(tmp_path)
    plugin.config = AICatConfig.from_dict({"web": {"enable": False}})

    async def command(text):
        event = SimpleNamespace(message_str=text, plain_result=lambda value: value)
        return [item async for item in plugin.cmd_persona_set(event)]

    assert "真人-马赛克遮脸" in asyncio.run(command("/形象设置 真人-马赛克遮脸"))[0]
    assert plugin.persona.get_appearance_type() == "real_mosaic"
    assert "形象类型已设为真人。" in asyncio.run(command("/形象设置 真人"))[0]
    changed = plugin.set_selfie_appearance_type_from_web({"appearance_type": "real_mosaic"})
    assert changed["appearance_type"] == "real_mosaic"
    assert changed["appearance_type_label"] == "真人-马赛克遮脸"
    assert PersonaManager(tmp_path).get_appearance_type() == "real_mosaic"


def test_mosaic_type_is_not_overruled_by_generic_clear_face_defaults(tmp_path):
    persona = PersonaManager(tmp_path)
    persona.set_appearance_type("real_mosaic")
    prompt = persona.build_selfie_prompt(
        "换衣服", bot_name="Test", personality="", has_reference_image=False,
    )
    assert "默认面部清晰可见" not in prompt
    assert "未指定时保持面部清晰" not in prompt
    assert PARTIAL_FACE_MOSAIC_PROMPTS["zh"] in prompt
