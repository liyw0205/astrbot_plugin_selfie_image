"""Random commands stay text-only and reuse task generation, not intent routing."""

import asyncio
import random
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.generation import image_command_service as commands
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts.random_image_pool import load_random_image_prompts
from astrbot_plugin_selfie_image.tasks.task_views import format_task_detail_text, format_task_list_text


async def consume(generator):
    return [value async for value in generator]


def make_plugin():
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({})
    plugin._quota_error_message = Mock(return_value="")
    plugin._rate_limit_error_message = Mock(return_value="")
    plugin._permission_denied_message = Mock(return_value="")
    plugin._build_contextual_progress_text = AsyncMock(return_value="progress")
    plugin._draw_passthrough_once = AsyncMock(return_value={"success": True, "files": ["image.png"]})
    plugin._event_reference_images_with_stats = AsyncMock(side_effect=AssertionError("no reference images"))
    plugin._collect_event_references = AsyncMock(side_effect=AssertionError("no reference images"))
    plugin._call_text_llm = AsyncMock(side_effect=AssertionError("no intent routing"))
    plugin._render_command_template = Mock(side_effect=AssertionError("no variable rendering"))
    plugin._expand_dynamic_preset_variants = Mock(side_effect=AssertionError("no COS or presets"))
    plugin.start_command_image_task = Mock(return_value={"task_id": "test"})

    async def run_batch(**kwargs):
        return await asyncio.gather(*(kwargs["run_one"](index) for index in range(kwargs["total"])))

    plugin._run_counted_generation_shots = AsyncMock(side_effect=run_batch)
    return plugin


def make_event(text):
    return SimpleNamespace(
        message_str=text, message_obj=SimpleNamespace(message=[], quote=SimpleNamespace(
            message=[SimpleNamespace(type="Plain", text="引用的正文，不能当类别"),
                     SimpleNamespace(type="Image", url="https://example.com/reference.png")],
        )),
        unified_msg_origin="test:group:1", get_sender_id=lambda: "12345678",
        plain_result=lambda text: text,
    )


def test_random_image_freezes_distinct_prompts_before_task_and_preserves_body(monkeypatch):
    plugin = make_plugin()
    items = tuple(replace(item, prompt=body) for item, body in zip(load_random_image_prompts()[:2], [
        '{"prompt": "我的自拍 --ar 16:9", "count": 8}\n{argument name="role" default="adult"}\n2K',
        'COS 角色 [subject]\n--随机变量\n引用图片保持一致 5',
    ]))
    sample = Mock(return_value=items)
    monkeypatch.setattr(commands, "sample_random_image_prompts", sample)
    event = make_event("/随机生图 摄影 2 --ar 4:3 --res 2K")
    assert asyncio.run(consume(plugin.cmd_random_image(event))) == ["progress"]
    assert sample.call_args.args[:2] == ("photography", 2)
    plugin._quota_error_message.assert_called_once_with(event, 2)
    task = plugin.start_command_image_task.call_args.kwargs
    assert task["source"] == "command-random-image"
    assert "reference_images" not in task
    assert task["summary"]["generation_mode"] == "text2img"
    assert task["summary"]["reference_image_count"] == 0
    assert task["summary"]["requested_count"] == 2
    assert [item["id"] for item in task["summary"]["random_prompt_items"]] == [item.id for item in items]
    asyncio.run(task["runner"]("task-id"))
    # Retries of the runner use the frozen choices, never draw new prompts.
    asyncio.run(task["runner"]("task-id"))
    assert sample.call_count == 1
    calls = plugin._draw_passthrough_once.call_args_list
    assert [call.args[1] for call in calls] == [item.prompt for item in items] * 2
    for call in calls:
        assert call.args[2:] == ("4:3", "2K", [], "command-random-image")
        assert call.kwargs["original_prompt"] == call.args[1]
        assert call.kwargs["task_id"] == "task-id"
        assert call.kwargs["requested_count"] == 2
    plugin._collect_event_references.assert_not_called()
    plugin._call_text_llm.assert_not_called()
    plugin._render_command_template.assert_not_called()
    plugin._expand_dynamic_preset_variants.assert_not_called()


@pytest.mark.parametrize("payload,category,count", [("", "", 1), ("3", "", 3), ("3D 2", "3d", 2), ("摄影3", "photography", 3)])
def test_random_image_accepts_omitted_category_and_fallback_arguments(payload, category, count):
    plugin = make_plugin()
    # Framework fallback parameters still work when the event has no raw text.
    event = make_event("")
    asyncio.run(consume(plugin.cmd_random_image(event, *payload.split())))
    summary = plugin.start_command_image_task.call_args.kwargs["summary"]
    assert summary["random_category"] == category
    assert summary["requested_count"] == count
    assert len({item["id"] for item in summary["random_prompt_items"]}) == count


@pytest.mark.parametrize("category,category_id,expected_count", [
    ("", "", 4282), ("UI", "ui", 202), ("摄影", "photography", 686),
])
def test_both_random_commands_draw_from_the_same_curated_candidates(monkeypatch, category, category_id, expected_count):
    expected = tuple(item for item in load_random_image_prompts() if not category_id or item.category == category_id)
    assert len(expected) == expected_count
    calls = []

    def sample(candidates, count):
        calls.append((candidates, count))
        return candidates[:count]

    monkeypatch.setattr(random, "sample", sample)
    image_plugin = make_plugin()
    asyncio.run(consume(image_plugin.cmd_random_image(make_event(f"/随机生图 {category} 2"))))
    summary = image_plugin.start_command_image_task.call_args.kwargs["summary"]
    assert [item["id"] for item in summary["random_prompt_items"]] == [item.id for item in expected[:2]]
    prompt_plugin = make_plugin()
    result = asyncio.run(consume(prompt_plugin.cmd_random_prompts(make_event(f"/随机提示词 {category} 2"))))
    assert result[1::2] == [item.prompt for item in expected[:2]]
    assert calls == [(expected, 2), (expected, 2)]
    image_plugin._draw_passthrough_once.assert_not_called()
    prompt_plugin._draw_passthrough_once.assert_not_called()


@pytest.mark.parametrize("item_id", ["qqsrc_14538", "qqsrc_14775"])
def test_browser_source_is_available_to_both_commands_without_rewriting(monkeypatch, item_id):
    item = next(item for item in load_random_image_prompts() if item.id == item_id)

    def sample(candidates, count):
        assert count == 1 and item in candidates
        return [item]

    monkeypatch.setattr(random, "sample", sample)
    prompt_plugin = make_plugin()
    result = asyncio.run(consume(prompt_plugin.cmd_random_prompts(make_event(f"/随机提示词 {item.category}"))))
    assert result[1] == item.prompt
    assert item.title in result[0] and item.id not in result[0]
    assert "作者：" not in result[0] and "英文标题：" not in result[0]
    image_plugin = make_plugin()
    asyncio.run(consume(image_plugin.cmd_random_image(make_event(f"/随机生图 {item.category}"))))
    task = image_plugin.start_command_image_task.call_args.kwargs
    assert task["summary"]["generation_mode"] == "text2img"
    assert task["summary"]["random_prompt_items"][0]["id"] == item.id
    asyncio.run(task["runner"]("task-id"))
    call = image_plugin._draw_passthrough_once.call_args
    assert call.args[1] == call.kwargs["original_prompt"] == item.prompt
    assert call.args[4] == []
    image_plugin._collect_event_references.assert_not_called()
    image_plugin._call_text_llm.assert_not_called()
    image_plugin._render_command_template.assert_not_called()


@pytest.mark.parametrize("kind,error", [("quota", "额度不足"), ("rate", "请稍后再试")])
def test_random_image_honors_existing_quota_and_rate_limits(kind, error):
    plugin = make_plugin()
    getattr(plugin, "_quota_error_message" if kind == "quota" else "_rate_limit_error_message").return_value = error
    assert asyncio.run(consume(plugin.cmd_random_image(make_event("/随机生图 2")))) == [error]
    plugin.start_command_image_task.assert_not_called()


def test_random_image_honors_configured_batch_limit():
    plugin = make_plugin()
    plugin.config.image_max_batch_count = 3
    asyncio.run(consume(plugin.cmd_random_image(make_event("/随机生图 -c 10"))))
    assert plugin.start_command_image_task.call_args.kwargs["summary"]["requested_count"] == 3


def test_random_prompt_output_keeps_full_body_and_hides_internal_id_without_generation(monkeypatch):
    plugin = make_plugin()
    plugin.config.image_max_batch_count = 1
    item = replace(load_random_image_prompts()[0], prompt="full prompt\n" * 700 + "https://example.com/original-link")
    sample = Mock(return_value=(item,) * 5)
    monkeypatch.setattr(commands, "sample_random_image_prompts", sample)
    result = asyncio.run(consume(plugin.cmd_random_prompts(make_event("/随机提示词 摄影 -c 10"))))
    assert sample.call_args.args[:2] == ("photography", 5)
    assert len(result) == 10
    assert result[1::2] == [item.prompt] * 5
    for header in result[0::2]:
        assert item.title in header
        assert item.title_en in header
        assert item.author in header
        assert item.id not in header
        assert "编号：" not in header
        assert "来源：" not in header and "示例图：" not in header
    plugin.start_command_image_task.assert_not_called()
    plugin._draw_passthrough_once.assert_not_called()
    plugin._collect_event_references.assert_not_called()
    plugin._quota_error_message.assert_not_called()
    plugin._rate_limit_error_message.assert_not_called()


def test_random_prompts_checks_permission_without_using_generation_quota():
    plugin = make_plugin()
    plugin._permission_denied_message.return_value = "没有权限"
    assert asyncio.run(consume(plugin.cmd_random_prompts(make_event("/随机提示词")))) == ["没有权限"]
    plugin._quota_error_message.assert_not_called()


@pytest.mark.parametrize("handler", ["cmd_random_image", "cmd_random_prompts"])
def test_invalid_category_returns_error_and_does_not_submit_task(handler):
    plugin = make_plugin()
    results = asyncio.run(consume(getattr(plugin, handler)(make_event("/随机" + ("生图" if handler == "cmd_random_image" else "提示词") + " 不存在 2"))))
    assert len(results) == 1 and "未知类别" in results[0]
    plugin.start_command_image_task.assert_not_called()


def test_random_task_displays_its_command_name():
    task = {
        "task_id": "test", "status": "queued", "source": "command-random-image",
        "request_data": {"raw_original_prompt": "摄影 2", "requested_count": 2,
                         "random_prompt_items": [{"id": "INTERNAL_POOL_ID", "title": "Title", "category": "photography"}]},
    }
    for text in (format_task_list_text([task]), format_task_detail_text(task)):
        assert "/随机生图" in text
        assert "INTERNAL_POOL_ID" not in text


@pytest.mark.parametrize("command", ["随机生图", "随机提示词"])
def test_explicit_random_commands_never_trigger_natural_image_retry(command):
    plugin = make_plugin()
    plugin.tool_retry_last_generation = AsyncMock(side_effect=AssertionError("explicit command must not retry"))
    event = make_event(f"{command} 摄影 重新画")
    asyncio.run(plugin.route_natural_image_retry(event))
    plugin.tool_retry_last_generation.assert_not_called()
