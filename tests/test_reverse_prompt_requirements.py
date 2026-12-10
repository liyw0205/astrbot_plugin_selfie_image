"""Reverse commands accept instructions and distinguish failed image reads."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.features.reference_collector import ReferenceCollector
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from test_prompt_lookup import Event, commit, plugin, sample_image


@pytest.mark.parametrize("nai", [False, True])
@pytest.mark.parametrize("provider_id", ["vision/qwen-vl", ""])
@pytest.mark.parametrize("requirements", ["", "重点描述 Sheer fabric 和侧面光影\n忽略背景文字", "eeln82"])
def test_reverse_command_passes_complete_requirements_to_vision(plugin, nai, provider_id, requirements):
    data = sample_image()
    plugin.config = AICatConfig.from_dict({"image": {"reverse_prompt_model": provider_id}})
    del plugin._reverse_image_prompt_with_llm
    plugin._event_reference_images.return_value = [ImageReference(data=data)]
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([ImageReference(data=data)], 1, 0))
    plugin._chat_via_framework_provider = AsyncMock()
    plugin._call_text_llm = AsyncMock()
    caller = plugin._chat_via_framework_provider if provider_id else plugin._call_text_llm
    caller.return_value = json.dumps({"prompt": "white shirt", "negative_prompt": "lowres"})
    plugin._prompt_record_by_code = Mock(side_effect=AssertionError("must not look up a generation code"))
    plugin._reverse_prompt_by_code = Mock(side_effect=AssertionError("must not look up a reverse code"))
    event = Event()
    command = "查看NAI提示词" if nai else "查看生图提示词"
    event.message_str = f"@心酱 /{command} {requirements}"

    async def run():
        method = plugin.cmd_view_nai_prompt if nai else plugin.cmd_reverse_image_prompt
        return [part async for part in method(event, "framework-first-token" if requirements else "")]

    result = asyncio.run(run())

    assert len(result) == 3
    assert "反推编号：" in result[1] and "反推编号：" not in result[2]
    assert result[2] == ("white shirt\n\nlowres" if nai else "white shirt")
    caller.assert_awaited_once()
    instruction = caller.await_args.args[1]
    if requirements:
        assert requirements in instruction
    assert "framework-first-token" not in instruction
    assert "JSON" in instruction
    assert ("negative_prompt" in instruction) == nai
    assert caller.await_args.kwargs["images"] == [data]
    assert not any("重试" in part or "transient error" in part for part in result)


@pytest.mark.parametrize("nai", [False, True])
@pytest.mark.parametrize("provider_id", ["vision/qwen-vl", ""])
def test_reverse_identity_and_small_details_contract_reaches_model_and_copyable_reply(plugin, nai, provider_id):
    data = sample_image()
    plugin.config = AICatConfig.from_dict({"image": {"reverse_prompt_model": provider_id}})
    del plugin._reverse_image_prompt_with_llm
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([ImageReference(data=data)], 1, 0))
    plugin._chat_via_framework_provider = AsyncMock()
    plugin._call_text_llm = AsyncMock()
    plugin._call_auxiliary_model = AsyncMock(wraps=plugin._call_auxiliary_model)
    caller = plugin._chat_via_framework_provider if provider_id else plugin._call_text_llm
    prompt = (
        "1girl, solo, oyama_mahiro, onii-chan_wa_oshimai!, chibi, silver hair, long hair, bangs, "
        "nightcap, pom pom, pink pajamas, white polka dots, long sleeves, collar, yawning, closed eyes"
        if nai else
        "Q版动漫表情包插画，描绘《别当欧尼酱了！》中的绪山真寻。银白披肩长发配齐刘海，"
        "戴粉底白波点尖顶睡帽，帽尾有小绒球，穿浅粉翻领长袖睡衣，困倦地闭眼打哈欠。"
    )
    details = {
        "style": "动漫", "source_type": "动漫", "work": "别当欧尼酱了！", "character": "绪山真寻",
        "outfit": "银白披肩长发配齐刘海，粉底白波点尖顶睡帽，帽尾小绒球，浅粉翻领长袖睡衣；下装被裁切无法确认",
        "prompt": prompt,
    }
    if nai:
        details["negative_prompt"] = "lowres, bad anatomy"
    caller.return_value = json.dumps(details, ensure_ascii=False)

    async def run():
        method = plugin.cmd_view_nai_prompt if nai else plugin.cmd_reverse_image_prompt
        return [part async for part in method(Event())]

    result = asyncio.run(run())

    caller.assert_awaited_once()
    instruction = caller.await_args.args[1]
    assert "已确认的作品名和角色名必须写入正向 prompt" in instruction
    assert "遗漏时补齐 prompt" in instruction and "末端装饰" in instruction
    plugin._call_auxiliary_model.assert_awaited_once()
    assert plugin._call_auxiliary_model.await_args.kwargs["timeout"] == 60
    assert caller.await_args.kwargs["images"] == [data]
    assert len(result) == 3
    assert "作品来源：动漫《别当欧尼酱了！》" in result[1] and "角色：绪山真寻" in result[1]
    assert result[2] == prompt + ("\n\nlowres, bad anatomy" if nai else "")
    assert "服饰细节：" not in result[2] and "下装被裁切无法确认" not in result[2]
    saved = plugin._reverse_prompt_rows()[0]
    assert saved["prompt"] == prompt and saved["prompt_details"]["character"] == "绪山真寻"
    del plugin._prompt_reverse_records
    assert plugin._reverse_prompt_rows()[0] == saved


@pytest.mark.parametrize("nai", [False, True])
@pytest.mark.parametrize("record_kind", ["generated", "reverse"])
def test_reverse_number_argument_never_loads_a_cached_image(plugin, nai, record_kind):
    if record_kind == "generated":
        code = commit(plugin)["image_code"]
    else:
        code = plugin._save_reverse_prompt(Event(), sample_image(), "stored prompt")["image_code"]
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
    plugin._load_cache_image_bytes = Mock(side_effect=AssertionError("must not load cached image"))
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock()
    plugin._organize_text_prompt_with_llm = AsyncMock(return_value={"prompt": "organized text"})

    async def run():
        method = plugin.cmd_view_nai_prompt if nai else plugin.cmd_reverse_image_prompt
        return [part async for part in method(Event(), code)]

    result = asyncio.run(run())
    assert len(result) == 3 and "整理编号：" in result[1]
    plugin._organize_text_prompt_with_llm.assert_awaited_once_with(
        plugin._organize_text_prompt_with_llm.await_args.args[0], code, nai=nai, requirements="",
    )
    plugin._load_cache_image_bytes.assert_not_called()
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


@pytest.mark.parametrize("nai", [False, True])
@pytest.mark.parametrize("reason,expected", [
    ("too_large", "参考图片过大"),
    ("unavailable", "参考图片无法读取"),
    ("invalid_or_unreadable", "无法识别"),
])
def test_reverse_reports_actual_reference_failure_without_calling_model(plugin, nai, reason, expected):
    event = Event()
    plugin._remember_reference_failure_reason(event, [reason])
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 5, 5))
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock()

    async def run():
        method = plugin.cmd_view_nai_prompt if nai else plugin.cmd_reverse_image_prompt
        return [part async for part in method(event)]

    result = asyncio.run(run())
    assert expected in result[-1]
    assert "请引用或附带" not in result[-1]
    if reason == "too_large":
        assert "10MB" in result[-1]
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_checks_permissions_before_fetching_images(plugin, nai):
    plugin._permission_denied_message = lambda _event: "没有权限"
    plugin._quoted_original_content = AsyncMock()
    plugin._organize_text_prompt_with_llm = AsyncMock()

    async def run():
        method = plugin.cmd_view_nai_prompt if nai else plugin.cmd_reverse_image_prompt
        return [part async for part in method(Event(), "只看光影")]

    assert asyncio.run(run()) == ["没有权限"]
    plugin._quoted_original_content.assert_not_awaited()
    plugin._event_reference_images_with_stats.assert_not_awaited()
    plugin._organize_text_prompt_with_llm.assert_not_awaited()


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_large_quoted_file_reaches_size_error_from_real_collector(plugin, tmp_path, nai):
    del plugin._event_reference_images
    del plugin._event_reference_images_with_stats
    path = tmp_path / "large.png"
    with path.open("wb") as handle:
        handle.truncate(10 * 1024 * 1024 + 1)
    plugin.config = AICatConfig.from_dict({})
    event = Event()
    event.message_obj = SimpleNamespace(message=[{
        "type": "reply", "data": {"id": "77"}, "message": [
            {"type": "image", "data": {"file": str(path)}},
        ],
    }])
    plugin._reference_collector = AsyncMock(return_value=ReferenceCollector(
        max_bytes=10 * 1024 * 1024, include_image_alternates=True,
    ))
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock()

    async def run():
        method = plugin.cmd_view_nai_prompt if nai else plugin.cmd_reverse_image_prompt
        return [part async for part in method(event)]

    result = asyncio.run(run())
    assert "参考图片过大" in result[-1] and "10MB" in result[-1]
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


def test_reverse_quote_fetch_does_not_link_generation_records(plugin):
    event = Event()
    event.message_obj = SimpleNamespace(message=[{"type": "reply", "data": {"id": "77"}}])
    event.bot = SimpleNamespace(call_action=AsyncMock(return_value={"message": [
        {"type": "text", "data": {"text": "生图编号：EELN82"}},
        {"type": "image", "data": {"url": "https://cdn.example/image.png"}},
    ]}))
    plugin._prompt_records_from_quote_text = Mock(side_effect=AssertionError("reverse must not query records"))
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 1, 1))

    async def run():
        return [part async for part in plugin.cmd_reverse_image_prompt(event)]

    asyncio.run(run())
    event.bot.call_action.assert_awaited_once_with("get_msg", message_id=77)
    call = plugin._event_reference_images_with_stats.await_args
    assert call.kwargs["extra_sources"] == ["https://cdn.example/image.png"]
    assert call.kwargs["allow_context_fallback"] is False
    assert call.kwargs["include_at_avatar"] is False
    assert call.kwargs["include_persona"] is False
