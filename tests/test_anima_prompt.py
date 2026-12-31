"""Anima hybrid-prompt mode for /查看nai提示词."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.generation.anima_prompt import (
    compose_anima_prompt,
    extract_anima_option,
    sanitize_anima_blocks,
    sanitize_anima_nl,
)
from astrbot_plugin_selfie_image.generation.reverse_prompt import (
    parse_anima_prompt_response,
    reverse_prompt_reply_parts,
)
from test_prompt_lookup import Event, plugin, sample_image


@pytest.mark.parametrize("text,expected", [
    ("--anima 保留头饰", (True, "保留头饰")),
    ("保留头饰 --anima", (True, "保留头饰")),
    ("anima", (True, "")),
    ("保留头饰", (False, "保留头饰")),
    ("anime style 保留头饰", (False, "anime style 保留头饰")),
])
def test_extract_anima_option(text, expected):
    assert extract_anima_option(text) == expected


def test_sanitize_anima_blocks_strips_weights_and_folds_redundant_tags():
    blocks = sanitize_anima_blocks(
        "1girl, solo, artist:someone, masterpiece, blue hair, long hair, 1.2::blue eyes::, "
        "flower, hair flower, blue skirt, pleated skirt"
    )
    assert blocks == [[
        "1girl", "solo", "blue hair", "long hair", "blue eyes",
        "hair flower", "blue skirt", "pleated skirt",
    ]]


def test_sanitize_anima_blocks_requires_english():
    with pytest.raises(ValueError, match="英文"):
        sanitize_anima_blocks("1girl, 蓝色头发")


def test_sanitize_anima_nl_requires_period_and_english():
    assert sanitize_anima_nl('"A girl stands in the rain."') == "A girl stands in the rain."
    assert sanitize_anima_nl("A girl stands in the rain") == "A girl stands in the rain."
    with pytest.raises(ValueError):
        sanitize_anima_nl("")


def test_parse_anima_prompt_response_composes_hybrid_prompt():
    payload = {
        "prompt": "1girl, solo, blue hair, white dress, standing, rain",
        "nl": "A girl with blue hair stands in the rain, looking at the viewer.",
        "style": "动漫", "source_type": "未知", "work": "", "character": "", "outfit": "白色连衣裙",
    }
    result = parse_anima_prompt_response(json.dumps(payload, ensure_ascii=False))
    assert result["prompt"].startswith("1girl, solo, blue hair, white dress, standing, rain,\n\n")
    assert result["prompt"].endswith("A girl with blue hair stands in the rain, looking at the viewer.")
    assert result["prompt_source"] == "anima"
    assert result["style"] == "动漫"


def test_parse_anima_prompt_response_rejects_missing_nl_or_tags():
    with pytest.raises(ValueError):
        parse_anima_prompt_response(json.dumps({"prompt": "1girl", "nl": ""}))
    with pytest.raises(ValueError):
        parse_anima_prompt_response(json.dumps({"prompt": "", "nl": "A girl stands."}))


def test_nai_view_command_anima_mode_uses_anima_reverse_and_saves_format(plugin):
    data = sample_image()
    plugin._event_reference_images.return_value = [ImageReference(data=data)]
    plugin._reverse_anima_image_prompt_with_llm = AsyncMock(return_value={
        "prompt": "1girl, solo, white hair, cloud,\n\nA girl with long white hair stands under a cloud.",
        "nl": "A girl with long white hair stands under a cloud.",
        "style": "动漫", "source_type": "未知", "work": "", "character": "", "outfit": "白色连衣裙",
        "prompt_source": "anima",
    })
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock()

    async def run():
        return [value async for value in plugin.cmd_view_nai_prompt(Event(), "--anima 保留云朵")]

    results = asyncio.run(run())
    assert len(results) == 3
    assert "Anima 混合提示词" in results[1]
    plugin._reverse_anima_image_prompt_with_llm.assert_awaited_once()
    assert plugin._reverse_anima_image_prompt_with_llm.await_args.kwargs == {"requirements": "保留云朵"}
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()
    saved = plugin._prompt_reverse_records[0]
    assert saved["prompt_format"] == "anima"


def test_anima_text_mode_and_reply_label(plugin):
    plugin._call_text_llm = AsyncMock(return_value=json.dumps({
        "prompt": "1girl, white dress, sitting",
        "nl": "A girl in a white dress sits by the window.",
        "style": "动漫", "source_type": "未知", "work": "", "character": "", "outfit": "白色连衣裙",
    }))
    recorded = {}

    def save(event, image, prompt, *, prompt_format="plain", details=None):
        recorded.update(image=image, prompt=prompt, prompt_format=prompt_format, details=details)
        return {"image_code": "ANM123", "prompt": prompt, "prompt_format": prompt_format,
                "prompt_details": details or {}, "negative_prompt": ""}

    plugin._save_reverse_prompt = save
    plugin._organize_anima_text_with_llm = AsyncMock(return_value={
        "prompt": "1girl, white dress, sitting,\n\nA girl in a white dress sits by the window.",
        "style": "动漫", "source_type": "未知", "work": "", "character": "", "outfit": "白色连衣裙",
        "prompt_source": "anima",
    })

    async def run():
        return [value async for value in plugin.cmd_view_nai_prompt(Event(), "--anima 白色连衣裙的女孩坐在窗边")]

    results = asyncio.run(run())
    plugin._organize_anima_text_with_llm.assert_awaited_once()
    assert "Anima 混合提示词" in results[1]
    assert plugin._organize_anima_text_with_llm.await_args.args[1] == "白色连衣裙的女孩坐在窗边"
    assert recorded["prompt_format"] == "anima"
    label, prompts = reverse_prompt_reply_parts({
        **recorded, "image_code": "ANM123", "prompt_format": "anima", "input_type": "text",
    })
    assert "选项" not in label
    assert "Anima 混合提示词" in label
    assert prompts == (recorded["prompt"],)
