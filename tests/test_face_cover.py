"""Full-face overlays preserve the selected identity, medium, and framing."""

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
    FACE_COVER_PROMPTS, build_selfie_builtin_prompt, extract_user_prompt,
    face_cover_prompt, photographic_realism_prompt, resolve_appearance_type,
)
from astrbot_plugin_selfie_image.prompts.selfie_actions import (
    build_group_selfie_action, build_selfie_look_action, build_third_person_look_action,
)


@pytest.mark.parametrize("kind,label,aliases", [
    ("real_emoji", "真人-emoji", ["real_emoji", "真人-emoji", "真人EMOJI", "emoji遮脸"]),
    ("real_white_circle", "真人-白色圆块", [
        "real_white_circle", "真人-白色圆块", "真人白色圆块", "白色圆块",
        "real_mosaic", "真人-马赛克遮脸", "真人马赛克遮脸", "马赛克遮脸",
    ]),
])
def test_face_cover_type_aliases_round_trip(tmp_path, kind, label, aliases):
    persona = PersonaManager(tmp_path)
    before = persona.get()
    for value in aliases:
        assert normalize_appearance_type(value) == kind
        assert resolve_appearance_type(value) == kind
        assert persona.set_appearance_type(value) == kind
    for key in before.keys() - {"appearance_type", "updated_at"}:
        assert persona.get()[key] == before[key]
    reloaded = PersonaManager(tmp_path)
    assert reloaded.get_appearance_type() == kind
    assert reloaded.appearance_type_label() == label


def test_saved_mosaic_migrates_without_changing_identity_or_schedule(tmp_path):
    persona = PersonaManager(tmp_path)
    asyncio.run(persona.ensure_daily_selfie_profile("migration-test"))
    before = persona.get()
    schedule_before = persona.daily_schedule_store.current.to_dict()
    persona.data["appearance_type"] = "real_mosaic"
    persona.save()
    reloaded = PersonaManager(tmp_path)
    assert reloaded.get_appearance_type() == "real_white_circle"
    for key in before.keys() - {"appearance_type"}:
        assert reloaded.get()[key] == before[key]
    assert reloaded.daily_schedule_store.current.to_dict() == schedule_before
    reloaded.save()
    assert PersonaManager(tmp_path).get_appearance_type() == "real_white_circle"


@pytest.mark.parametrize("configured,user_text,expected", [
    ("real_emoji", "自然自拍", "real_emoji"),
    ("real_white_circle", "更真实一点", "real_white_circle"),
    ("real_emoji", "真人照片", "real_emoji"),
    ("real_white_circle", "more realistic", "real_white_circle"),
    ("real_emoji", "改成动漫风格", "anime"),
    ("real_white_circle", "不要动漫风格", "real_white_circle"),
    ("real_emoji", "取消遮脸", "real"),
    ("real_emoji", "取消emoji", "real"),
    ("real_emoji", "不加emoji遮脸", "real"),
    ("real_white_circle", "不要白色圆块，真人照片", "real"),
    ("real_white_circle", "取消白色圆块", "real"),
    ("real_emoji", "no face cover", "real"),
    ("real_emoji", "remove the emoji sticker", "real"),
    ("real_white_circle", "without white circle", "real"),
    ("real_white_circle", "不要取消白色圆块", "real_white_circle"),
    ("real_emoji", "不要取消emoji遮脸", "real_emoji"),
    ("real_white_circle", "don't remove white circle face cover", "real_white_circle"),
    ("real_emoji", "不要取消遮脸", "real_emoji"),
    ("anime", "取消遮脸", "anime"),
    ("auto", "不要白色圆块", "auto"),
    ("anime", "真人-emoji", "real_emoji"),
    ("real", "white circle face cover", "real_white_circle"),
    ("real", "真人-白色圆块，然后改成动漫风格", "anime"),
    ("real", "动漫风格，然后用真人-emoji", "real_emoji"),
    ("real_emoji", "改成白色圆块", "real_white_circle"),
    ("real_white_circle", "改成真人-emoji", "real_emoji"),
])
def test_face_cover_request_override_preserves_medium_semantics(configured, user_text, expected):
    assert resolve_appearance_type(configured, user_text) == expected


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", FACE_COVER_PROMPTS)
def test_face_cover_finish_is_full_and_idempotent(kind, language):
    rule = face_cover_prompt(kind, language=language)
    assert FACE_COVER_PROMPTS[kind][language] in rule
    assert face_cover_prompt(kind, language=language, existing_text=rule) == ""
    assert face_cover_prompt(kind, language=language, existing_text="\n  ".join(rule.split())) == ""
    for medium in ("auto", "real", "anime"):
        assert face_cover_prompt(medium, language=language) == ""
    terms = (
        ("完整遮住", "不透明", "平面", "仅处理 AI 主角，不处理同伴", "脸未入画或已完全被遮挡", "保持选定的姿势和裁切")
        if language == "zh" else
        ("fully cover", "opaque", "flat", "only to the AI main subject, not companions", "out of frame or already fully hidden", "Keep the selected pose and crop")
    )
    assert all(term in rule for term in terms)
    if kind == "real_emoji":
        assert rule.count("🥵") == 1
        assert ("每张照片只使用一枚贴纸" if language == "zh" else "only one sticker per photo") in rule
    else:
        assert ("纯白色、不透明的实心圆块" if language == "zh" else "pure white, opaque, solid circle") in rule
        assert ("没有文字、图案或立体阴影" if language == "zh" else "no text, patterns, or three-dimensional shadows") in rule
    assert "马赛克" not in rule and "mosaic" not in rule
    assert photographic_realism_prompt(kind, language=language) == photographic_realism_prompt("real", language=language)
    assert leg_focus_appearance_prompt(kind, language) == leg_focus_appearance_prompt("real", language)
    assert appearance_type_output_instruction(kind) == appearance_type_output_instruction("real")


def _action(mode, request="", medium="real_emoji"):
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
@pytest.mark.parametrize("kind", FACE_COVER_PROMPTS)
def test_builtin_paths_add_exactly_one_face_cover_rule(mode, language, kind):
    action = _action(mode, medium=kind)
    assert extract_user_prompt(action) == ""
    rule = FACE_COVER_PROMPTS[kind][language]
    prompt = build_selfie_builtin_prompt(action, language=language, has_reference_image=True, appearance_type=kind)
    assert prompt.count(rule) == 1
    if mode == "group":
        assert "distinct live-action adult identity" in prompt or "彼此不同的成年真人身份" in prompt
    if language == "en" and mode != "legs":
        assert "primary reference's visual medium" not in prompt
    # A rule present in a raw action omitted by the compact ZH scaffold must
    # not suppress the final rule that is actually sent to the image model.
    with_rule = action + "\n" + face_cover_prompt(kind, language=language)
    prompt = build_selfie_builtin_prompt(with_rule, language=language, has_reference_image=True, appearance_type=kind)
    assert prompt.count(rule) == 1


@pytest.mark.parametrize("mode", ["raw", "selfie", "third", "cos", "group", "legs"])
@pytest.mark.parametrize("english", [False, True])
@pytest.mark.parametrize("kind", FACE_COVER_PROMPTS)
def test_final_command_and_llm_prompt_paths(tmp_path, mode, english, kind):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.persona = PersonaManager(tmp_path)
    plugin.persona.set_appearance_type(kind)
    plugin.config = SimpleNamespace(image_max_batch_count=10)
    plugin._ensure_daily_selfie_schedule = AsyncMock()
    identity = ImageReference(data=b"identity", mime_type="image/png")
    plugin._persona_identity_reference = lambda **_kw: identity
    plugin._prompt_en_needed = lambda *_a, **_kw: english
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": True}))
    action = _action(mode, medium=kind)
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    rule = FACE_COVER_PROMPTS[kind]["en" if english else "zh"]
    assert prompt.count(rule) == 1
    assert refs == [identity]
    assert plugin.persona.get_appearance_type() == kind
    llm_prompt = plugin.persona.build_selfie_prompt(action, bot_name="Test", personality="", has_reference_image=True)
    assert llm_prompt.count(FACE_COVER_PROMPTS[kind]["zh"]) == 1


@pytest.mark.parametrize("configured,user_text,expected", [
    ("real_emoji", "取消遮脸", "real"),
    ("real_white_circle", "取消白色圆块", "real"),
    ("real_emoji", "动漫风格", "anime"),
    ("real_white_circle", "动漫风格", "anime"),
    ("real_emoji", "改成白色圆块", "real_white_circle"),
    ("real_white_circle", "改成真人-emoji", "real_emoji"),
])
def test_request_override_does_not_reappear_in_generated_scaffolding(tmp_path, configured, user_text, expected):
    persona = PersonaManager(tmp_path)
    persona.set_appearance_type(configured)
    for mode in ("raw", "selfie", "third", "cos", "group", "legs"):
        action = _action(mode, user_text, resolve_appearance_type(configured, user_text))
        prompts = [persona.build_selfie_prompt(action, bot_name="Test", personality="", has_reference_image=True)]
        prompts.extend(build_selfie_builtin_prompt(
            action, language=language, has_reference_image=True, appearance_type=configured,
        ) for language in ("zh", "en"))
        for prompt in prompts:
            for kind, effects in FACE_COVER_PROMPTS.items():
                assert sum(prompt.count(effect) for effect in effects.values()) == int(kind == expected), mode
    assert persona.get_appearance_type() == configured


@pytest.mark.parametrize("kind,label", [("real_emoji", "真人-emoji"), ("real_white_circle", "真人-白色圆块")])
def test_face_cover_type_is_available_in_command_and_web(tmp_path, kind, label):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.persona = PersonaManager(tmp_path)
    plugin.config = AICatConfig.from_dict({"web": {"enable": False}})

    async def command(text):
        event = SimpleNamespace(message_str=text, plain_result=lambda value: value)
        return [item async for item in plugin.cmd_persona_set(event)]

    assert label in asyncio.run(command("/形象设置 " + label))[0]
    assert plugin.persona.get_appearance_type() == kind
    assert "形象类型已设为真人。" in asyncio.run(command("/形象设置 真人"))[0]
    changed = plugin.set_selfie_appearance_type_from_web({"appearance_type": kind})
    assert changed["appearance_type"] == kind
    assert changed["appearance_type_label"] == label
    assert PersonaManager(tmp_path).get_appearance_type() == kind


@pytest.mark.parametrize("kind", FACE_COVER_PROMPTS)
def test_face_cover_type_is_not_overruled_by_generic_clear_face_defaults(tmp_path, kind):
    persona = PersonaManager(tmp_path)
    persona.set_appearance_type(kind)
    prompt = persona.build_selfie_prompt(
        "换衣服", bot_name="Test", personality="", has_reference_image=False,
    )
    assert "默认面部清晰可见" not in prompt
    assert "未指定时保持面部清晰" not in prompt
    assert FACE_COVER_PROMPTS[kind]["zh"] in prompt
