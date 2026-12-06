"""Photographic finish regressions without calling an image model."""

import pytest

from astrbot_plugin_selfie_image.cos.cos_looks import build_cos_look_action
from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.prompts.prompt_templates import (
    build_selfie_builtin_prompt,
    photographic_realism_prompt,
)


@pytest.mark.parametrize("medium", ["real", "auto"])
@pytest.mark.parametrize("language,existing_text,skin_rule,independent_rules", [
    ("zh", "不要过度磨皮。", "磨皮", ("蜡质高光", "过度虚化", "过锐的衣料纹理")),
    ("en", "Avoid excessive skin smoothing.", "skin smoothing", ("waxy highlights", "excessive blur", "over-sharpened fabric")),
    ("zh", "请保留美颜滤镜。", "磨皮", ("蜡质高光", "过度虚化", "过锐的衣料纹理")),
    ("en", "Please retain the beauty filter.", "skin smoothing", ("waxy highlights", "excessive blur", "over-sharpened fabric")),
])
def test_retouching_rule_only_suppresses_its_own_default(
    medium, language, existing_text, skin_rule, independent_rules,
):
    prompt = photographic_realism_prompt(
        medium, language=language, existing_text=existing_text,
    )
    assert skin_rule not in prompt
    assert all(rule in prompt for rule in independent_rules)


@pytest.mark.parametrize("medium", ["real", "auto"])
@pytest.mark.parametrize("language,existing_text,reference_rule", [
    ("zh", "皮肤保留局部肤色差异。", "不自动沿用其中的房间"),
    ("en", "Retain local skin-tone variation.", "Do not automatically copy its room"),
])
def test_skin_tone_phrase_does_not_suppress_the_whole_contract(
    medium, language, existing_text, reference_rule,
):
    prompt = photographic_realism_prompt(
        medium, language=language, has_reference_image=True,
        existing_text=existing_text,
    )
    assert reference_rule in prompt
    assert ("white balance" if language == "en" else "白平衡") in prompt
    assert ("contact shadows" if language == "en" else "接触阴影") in prompt


@pytest.mark.parametrize("medium", ["real", "auto", "anime"])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("has_reference", [False, True])
def test_complete_contract_is_idempotent(medium, language, has_reference):
    kwargs = dict(language=language, has_reference_image=has_reference)
    prompt = photographic_realism_prompt(medium, **kwargs)
    assert photographic_realism_prompt(medium, existing_text=prompt, **kwargs) == ""
    wrapped = "Action:\n" + "\n  ".join(prompt.split())
    assert photographic_realism_prompt(medium, existing_text=wrapped, **kwargs) == ""


@pytest.mark.parametrize("medium", ["real", "auto"])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_missing_reference_rule_is_added_without_repeating_existing_finish(medium, language):
    without_reference = photographic_realism_prompt(medium, language=language)
    missing = photographic_realism_prompt(
        medium, language=language, has_reference_image=True,
        existing_text=without_reference,
    )
    assert ("Do not automatically copy its room" if language == "en" else "不自动沿用其中的房间") in missing
    assert ("local skin-tone variation" if language == "en" else "局部肤色差异") not in missing
    assert photographic_realism_prompt(
        medium, language=language, has_reference_image=True,
        existing_text=without_reference + "\n" + missing,
    ) == ""


@pytest.mark.parametrize("medium", ["real", "auto"])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_reference_filter_description_is_not_a_retouching_instruction(medium, language):
    prompt = photographic_realism_prompt(
        medium, language=language, has_reference_image=True,
    )
    reference = next(
        line for line in prompt.splitlines()
        if ("Do not automatically copy its room" if language == "en" else "不自动沿用其中的房间") in line
    )
    missing = photographic_realism_prompt(
        medium, language=language, has_reference_image=True,
        existing_text=reference,
    )
    assert ("skin smoothing" if language == "en" else "磨皮") in missing
    assert reference not in missing


@pytest.mark.parametrize("language", ["zh", "en"])
def test_real_enhancement_is_scoped_to_visible_parts_and_preserves_styling(language):
    prompt = photographic_realism_prompt("real", language=language)
    if language == "en":
        expected = (
            "naturally visible", "occluded or out-of-frame", "feature proportions",
            "makeup, wig, and accessories", "existing hair strands", "leather and metal",
            "subject's shadowed areas", "do not widen the crop",
            "explicit retouching requests",
        )
    else:
        expected = (
            "自然可见", "被遮挡或出画", "五官比例", "妆容、假发和饰品",
            "已有发束", "皮革与金属", "人物暗面", "不拉远镜头",
            "修饰处理按用户明确要求执行",
        )
    assert all(rule in prompt for rule in expected)
    for medium in ("auto", "anime"):
        other = photographic_realism_prompt(medium, language=language)
        assert not any(rule in other for rule in expected)


@pytest.mark.parametrize("user_text", ["", "请拍成精修杂志封面"])
def test_real_cos_english_opening_uses_selected_capture_without_default_cover(user_text):
    action = build_cos_look_action(
        user_text, appearance_type="real", force_id="roxy_cream", camera="third",
    )
    prompt = build_selfie_builtin_prompt(
        action, appearance_type="real", language="en",
        has_reference_image=True, user_text="Retouched magazine cover" if user_text else "",
    )
    assert prompt.startswith("Create one live-action cosplay photograph following the selected camera, pose, framing, scene, and lighting.")
    assert "COS cover photo" not in prompt
    assert action in prompt
    if user_text:
        assert "Retouched magazine cover" in prompt
        assert "an explicitly requested photographic style takes priority" in prompt


def test_auto_cos_and_ordinary_selfie_openings_are_unchanged():
    action = build_cos_look_action("", force_id="roxy_cream", camera="third")
    prompt = build_selfie_builtin_prompt(action, language="en", appearance_type="auto")
    assert prompt.startswith("Create one natural the primary identity reference's visual medium COS cover photo.")
    prompt = build_selfie_builtin_prompt("自拍", language="en", appearance_type="real")
    assert prompt.startswith("Create one natural realistic photographic vertical smartphone cover photo.")


@pytest.mark.parametrize("language", ["zh", "en"])
def test_special_cos_skin_rule_keeps_independent_artifact_limits(tmp_path, language):
    action = build_cos_look_action(
        "", camera="third", appearance_type="real",
        force_id="original_veranda_green_side_profile",
    )
    if language == "en":
        prompt = build_selfie_builtin_prompt(
            action, appearance_type="real", language="en",
        )
        expected = ("waxy highlights", "excessive blur", "over-sharpened fabric")
        assert "skin smoothing" not in prompt
    else:
        persona = PersonaManager(tmp_path)
        persona.set_appearance_type("real")
        prompt = persona.build_selfie_prompt(action, "bot", "tone", False, 0)
        expected = ("蜡质高光", "过度虚化", "过锐的衣料纹理")
    assert prompt.count("磨皮") == 1
    assert all(rule in prompt for rule in expected)
