"""Regressions for the quoted-garment selfie request."""

import pytest

from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.prompts.selfie_actions import (
    build_selfie_look_action, build_third_person_look_action,
)


@pytest.mark.parametrize("text", ["看看你穿这条裤子来张自拍", "自拍 看看你穿这条裤子来张自拍"])
def test_explicit_selfie_beats_incidental_look_you(tmp_path, text):
    intent = PersonaManager(tmp_path).analyze_selfie_intent(text)
    assert not intent.is_third_person_photo
    assert intent.change_clothes


@pytest.mark.parametrize("builder", [build_selfie_look_action, build_third_person_look_action])
@pytest.mark.parametrize("has_identity_reference", [True, False])
def test_reference_garment_owns_outfit_but_not_pose(tmp_path, builder, has_identity_reference):
    action = builder("穿引用图里的这条裤子", True)
    prompt = PersonaManager(tmp_path).build_selfie_prompt(action, "AI", "", has_identity_reference, 1, True)
    assert "今日穿搭" not in action
    assert "服装来源：用户指定参考图" in prompt
    assert "替换对应衣物，不叠穿" in prompt
    assert "机位、动作、视线或形象类型" in prompt
    assert "不覆盖本次已锁定的穿搭" not in prompt
    if not has_identity_reference:
        assert "主角身份仍以角色名称和人设为准" in prompt
        assert "主角身份仍以参考图一为准" not in prompt


def test_daily_outfit_remains_locked_without_change(tmp_path):
    action = build_selfie_look_action("按今天的穿搭，参考这张图的光线", True)
    prompt = PersonaManager(tmp_path).build_selfie_prompt(action, "AI", "", True, 1, True)
    assert "不覆盖本次已锁定的穿搭" in prompt
