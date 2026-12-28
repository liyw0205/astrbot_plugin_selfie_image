"""Regression coverage for the three newly added anime appearance styles."""

import asyncio
import tempfile
from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.features.persona import PersonaManager, normalize_appearance_type
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts.appearance_medium import (
    ANIME_STYLE_LABELS,
    ANIME_STYLE_PROMPTS_EN,
    ANIME_STYLE_PROMPTS_ZH,
    ANIME_STYLE_OPENING_EN,
)
from astrbot_plugin_selfie_image.prompts.prompt_templates import resolve_appearance_type

NEW_STYLES = {
    "anime_cool_translucent": "动漫-清冷通透",
    "anime_refined_cel": "动漫-精致赛璐璐",
    "anime_shinkai": "动漫-新海诚",
}


@pytest.mark.parametrize("kind,label", NEW_STYLES.items())
def test_new_style_registered_in_every_table(kind, label):
    assert ANIME_STYLE_LABELS[kind] == label
    assert ANIME_STYLE_PROMPTS_ZH[kind] and ANIME_STYLE_PROMPTS_EN[kind]
    assert ANIME_STYLE_OPENING_EN[kind]
    assert normalize_appearance_type(label) == kind
    assert normalize_appearance_type(label.removeprefix("动漫-")) == kind


@pytest.mark.parametrize("kind,label", NEW_STYLES.items())
def test_new_style_selectable_via_bare_command(tmp_path, kind, label):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.persona = PersonaManager(tmp_path)
    plugin.config = AICatConfig.from_dict({"web": {"enable": False}})

    async def command(text):
        event = SimpleNamespace(message_str=text, plain_result=lambda value: value)
        return [item async for item in plugin.cmd_persona_set(event)]

    reply = asyncio.run(command("/形象设置 " + label))[0]
    assert label in reply
    assert plugin.persona.get_appearance_type() == kind


def test_refined_cel_does_not_collide_with_plain_cel():
    # Bare 赛璐璐 stays anime_cel; the refined variants win over the plain token.
    assert resolve_appearance_type("real", "赛璐璐动漫风格") == "anime_cel"
    assert resolve_appearance_type("real", "动漫-赛璐璐") == "anime_cel"
    assert resolve_appearance_type("real", "我要精致赛璐璐风格") == "anime_refined_cel"
    assert resolve_appearance_type("real", "通透赛璐璐") == "anime_refined_cel"
    assert resolve_appearance_type("real", "复古赛璐璐") == "anime_retro_cel"


def test_shinkai_and_cool_translucent_detected_from_text():
    assert resolve_appearance_type("real", "新海诚画风") == "anime_shinkai"
    assert resolve_appearance_type("real", "makoto shinkai style") == "anime_shinkai"
    assert resolve_appearance_type("real", "清冷通透浅色调") == "anime_cool_translucent"


@pytest.mark.parametrize("kind", list(NEW_STYLES))
def test_new_style_reaches_selfie_and_english_prompts(kind):
    from astrbot_plugin_selfie_image.prompts.prompt_templates import build_selfie_builtin_prompt

    with tempfile.TemporaryDirectory() as tmp:
        persona = PersonaManager(tmp)
        persona.set_appearance_type(kind)
        prompt = persona.build_selfie_prompt("自拍", "", "", True)
    assert ANIME_STYLE_PROMPTS_ZH[kind] in prompt
    english = build_selfie_builtin_prompt("自拍", language="en", appearance_type=kind)
    assert ANIME_STYLE_OPENING_EN[kind] in english


def test_dashboard_page_lists_new_styles():
    from pathlib import Path

    html = Path("pages/dashboard/index.html").read_text(encoding="utf-8")
    for kind, label in NEW_STYLES.items():
        assert f'<option value="{kind}">{label}</option>' in html
        assert f"{kind}:'{label}'" in html
