"""QQ presentation must remain opt-in per reply and isolated by adapter."""

from __future__ import annotations

import asyncio
import json
import re
import threading
from enum import Enum
from html import escape
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.cos.cos_looks import COS_LOOK_SETS, find_cos_look_prompts, format_cos_look_list
from astrbot_plugin_selfie_image.features.config_manager import ConfigurationMixin
from astrbot_plugin_selfie_image.features.qq_markdown import connected_platforms, format_qq_markdown, reply_result
from astrbot_plugin_selfie_image.generation.selfie_workflow import SelfieWorkflowService
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.webui.services import build_health_payload


class Result:
    def __init__(self, text):
        self.text = text
        self.use_markdown_ = self.use_t2i_ = None

    def use_markdown(self, value):
        self.use_markdown_ = value
        return self

    def use_t2i(self, value):
        self.use_t2i_ = value
        return self


class Event:
    def __init__(self, platform="qq_official"):
        self.platform = platform
        self.sent = []

    def get_platform_name(self):
        return self.platform

    def plain_result(self, text):
        return Result(text)

    async def send(self, result):
        self.sent.append(result)


@pytest.mark.parametrize("value,expected", [(None, True), (True, True), (False, False), ("false", False), ("true", True), (0, False)])
def test_setting_defaults_and_normalizes(value, expected):
    image = {} if value is None else {"qq_official_markdown": value}
    config = AICatConfig.from_dict({"image": image})
    assert config.image_qq_official_markdown is expected
    assert config.raw["image"]["qq_official_markdown"] is expected


def test_workbench_setting_persists_and_reloads(tmp_path):
    def create():
        plugin = ConfigurationMixin()
        plugin._config_lock = threading.RLock()
        plugin.config_path = str(tmp_path / "config.json")
        plugin.key_config = {"web": {"enable": False}}
        return plugin

    plugin = create()
    plugin._apply_raw_config({})
    assert plugin.get_config_for_web()["image"]["qq_official_markdown"] is True
    saved = plugin.update_config_from_web({"image": {"qq_official_markdown": False}})
    assert saved["image"]["qq_official_markdown"] is False
    assert json.loads((tmp_path / "config.json").read_text())["image"]["qq_official_markdown"] is False
    restored = create()
    _, config = restored._load_initial_config_state()
    assert config.image_qq_official_markdown is False


@pytest.mark.parametrize("platform,enabled", [("qq_official", False), ("aiocqhttp", True), ("telegram", True), ("qq_official_webhook", True)])
def test_disabled_or_other_adapters_remain_unchanged(platform, enabled):
    plugin = SimpleNamespace(config=AICatConfig.from_dict({"image": {"qq_official_markdown": enabled}}))
    text = "进行中的任务：\n1. [绘制中/合影] /合影\n提示词：雨夜"
    result = reply_result(plugin, Event(platform), text, task_cancel_ids={1: "cmd-private-task-id"})
    assert result.text == text
    assert result.use_markdown_ is result.use_t2i_ is None


def test_official_reply_uses_markdown_and_disables_text_to_image():
    event = Event()
    plugin = SimpleNamespace(config=AICatConfig.from_dict({}))
    unrelated = event.plain_result("其他插件：/自拍")
    result = reply_result(plugin, event, "生图任务\n请先 /生图任务 查看列表。")
    assert result.text.startswith("**生图任务**\n")
    assert '<qqbot-cmd-input text="/生图任务" show="/生图任务" />' in result.text
    assert result.use_markdown_ is True
    assert result.use_t2i_ is False
    assert unrelated.text == "其他插件：/自拍"
    assert unrelated.use_markdown_ is unrelated.use_t2i_ is None


def test_raw_prompt_and_preset_details_are_unchanged():
    text = "原始提示词\n【标题】\n/自拍 & <tag>\n"
    result = reply_result(SimpleNamespace(), Event(), text, raw=True)
    assert result.text == text
    assert result.use_markdown_ is result.use_t2i_ is None


def test_long_content_can_be_sent_as_a_code_block_without_changing_other_adapters():
    plugin = SimpleNamespace(config=AICatConfig.from_dict({}))
    prompt = "角色提示词\n/自拍 & <tag>"
    result = reply_result(plugin, Event(), prompt, code_block=True)
    assert result.text == "```text\n" + prompt + "\n```"
    assert result.use_markdown_ is True and result.use_t2i_ is False

    other = Event("aiocqhttp")
    plain = reply_result(plugin, other, prompt, code_block=True)
    assert plain.text == prompt
    assert plain.use_markdown_ is plain.use_t2i_ is None


@pytest.mark.parametrize("platform,enabled", [
    ("qq_official", True), ("qq_official", False), ("aiocqhttp", True),
])
def test_prompt_only_message_keeps_both_blocks_without_rewriting_tags(platform, enabled):
    plugin = SimpleNamespace(config=AICatConfig.from_dict({"image": {"qq_official_markdown": enabled}}))
    prompts = ("1girl, {silver hair}, 1.2::white capelet, gold trim::", "lowres, bad anatomy")
    result = reply_result(plugin, Event(platform), "", code_blocks=prompts)
    if platform == "qq_official" and enabled:
        assert result.text == "\n\n".join(
            "```text\n" + prompt + "\n```" for prompt in prompts
        )
        assert result.use_markdown_ is True and result.use_t2i_ is False
    else:
        assert result.text == "\n\n".join(prompts)
        assert result.use_markdown_ is result.use_t2i_ is None


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_commands_separate_numbered_metadata_and_one_prompt_message(nai):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({})
    plugin._permission_denied_message = lambda _event: ""
    prompt = "1girl, {silver hair}" if nai else "银发角色\n/自拍 & <tag>\n【保留正文】"
    negative = "lowres, bad anatomy" if nai else ""
    plugin._save_reverse_prompt = Mock(return_value={
        "image_code": "X88HHD", "prompt_format": "nai" if nai else "plain",
        "prompt": prompt, "negative_prompt": negative,
        "prompt_details": {"style": "动漫", "source_type": "未知", "outfit": "白色披衣"},
    })
    plugin._quoted_original_image_sources = AsyncMock(return_value=[])
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([ImageReference(data=b"image")], 1, 0))
    details = {"prompt": prompt, "negative_prompt": negative}
    plugin._reverse_image_prompt_with_llm = AsyncMock(return_value=details)
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock(return_value=details)

    async def run():
        command = plugin.cmd_view_nai_prompt if nai else plugin.cmd_reverse_image_prompt
        return [result async for result in command(Event())]

    results = asyncio.run(run())
    assert len(results) == 3
    results = results[1:]
    assert "反推编号：X88HHD" in results[0].text
    assert "LLM 反推结果，非原始提示词。" in results[0].text
    assert "图片风格：动漫" in results[0].text and "服饰细节：白色披衣" in results[0].text
    assert prompt not in results[0].text
    assert "反推编号：" not in results[1].text and "服饰细节：" not in results[1].text
    assert "```text\n" + prompt + "\n```" in results[1].text
    assert results[1].text.count("```text\n") == (2 if nai else 1)
    if nai:
        assert results[1].text.endswith("```text\n" + negative + "\n```")
    assert all(result.use_markdown_ is True and result.use_t2i_ is False for result in results)
    called = plugin._reverse_nai_image_prompt_with_llm if nai else plugin._reverse_image_prompt_with_llm
    called.assert_awaited_once()


def test_blue_commands_preserve_paging_arguments_and_escape_preset_names():
    text = '生图预设\n下一页：/预设 2\n状态：/生图状态 24h 3\n预设名：\n【动作】\n1. 名称" & <姿势>'
    formatted = format_qq_markdown(text)
    assert 'text="/预设 2" show="/预设 2"' in formatted
    assert 'text="/生图状态 24h 3"' in formatted
    assert '**【动作】**' in formatted
    assert 'text="/画 名称&quot; &amp; &lt;姿势&gt;"' in formatted
    assert 'show="名称&quot; &amp; &lt;姿势&gt;"' in formatted


def test_cos_catalog_titles_and_browse_pages_are_clickable_with_arguments():
    formatted = format_qq_markdown(
        "看看COS 随机池（1套）：\n1. 王昭君·精灵公主\n下一页：/看看COS 全部 2"
    )
    assert 'text="/看看COS 查看 王昭君·精灵公主" show="王昭君·精灵公主"' in formatted
    assert 'text="/看看COS 全部 2"' in formatted


def test_every_cos_catalog_page_retains_clickable_names_within_message_limit():
    for start in range(0, len(COS_LOOK_SETS), 20):
        formatted = format_qq_markdown(format_cos_look_list(start // 20 + 1))
        assert len(formatted) <= 2000
        for item in COS_LOOK_SETS[start:start + 20]:
            assert f'text="{escape("/看看COS 查看 " + item["title"], quote=True)}"' in formatted
            assert find_cos_look_prompts(item["title"]) == [item]
            assert find_cos_look_prompts(item["id"]) == [item]


@pytest.mark.parametrize("argument,index", [("查看", 0), ("查看 2", 1)])
def test_cos_prompt_pages_use_code_blocks_and_clickable_navigation(argument, index):
    plugin = SimpleNamespace(config=AICatConfig.from_dict({}))
    workflow = SelfieWorkflowService(plugin, command_message_parser=lambda *_a, **_kw: argument)

    async def invoke():
        return [result async for result in workflow.look_cos(Event())]

    header, body = asyncio.run(invoke())
    assert COS_LOOK_SETS[index]["title"] in header.text
    assert f'text="/看看COS 查看 {index + 2}"' in header.text
    assert body.text == "```text\n" + COS_LOOK_SETS[index]["prompt"] + "\n```"
    assert body.use_markdown_ is True


def test_cos_prompt_lookup_by_title_never_dispatches_generation():
    item = COS_LOOK_SETS[0]
    plugin = SimpleNamespace(config=AICatConfig.from_dict({}))
    argument = "查看 " + item["title"]
    workflow = SelfieWorkflowService(plugin, command_message_parser=lambda *_a, **_kw: argument)

    async def invoke():
        return [result async for result in workflow.look_cos(Event())]

    header, body = asyncio.run(invoke())
    assert item["title"] in header.text
    assert body.text == "```text\n" + item["prompt"] + "\n```"


def test_blue_commands_do_not_rewrite_urls_or_existing_tags():
    text = '用法：请看 https://example.test/画 或 /自拍。'
    formatted = format_qq_markdown(text)
    assert 'https://example.test/画' in formatted
    assert formatted.count('<qqbot-cmd-input') == 1
    assert format_qq_markdown(formatted) == formatted


def test_command_hints_work_without_a_special_context_keyword():
    formatted = format_qq_markdown("先 /生图任务 看列表\n然后继续")
    assert 'text="/生图任务"' in formatted


def test_task_commands_keep_the_selected_sequence():
    formatted = format_qq_markdown("查看：/生图任务 2；取消：/生图取消 2")
    assert 'text="/生图任务 2"' in formatted
    assert 'text="/生图取消 2"' in formatted


def test_active_task_sequence_cancels_hidden_task_id_and_separates_paragraphs():
    text = (
        "请跟列表里的序号。\n进行中的任务：\n1. [绘制中/合影] /合影\n"
        "提示词：雨夜窗边\n查看：/生图任务 序号；取消：/生图取消 序号\n"
        "渠道并发：2/13\n生图并发：1/5"
    )
    plugin = SimpleNamespace(config=AICatConfig.from_dict({}))
    formatted = reply_result(plugin, Event(), text, task_cancel_ids={1: "cmd-private-task-id"}).text

    assert 'text="/生图取消 cmd-private-task-id" show="1."' in formatted
    visible_text = re.sub(r'<qqbot-cmd-input\b[^>]*/>', "", formatted)
    assert "cmd-private-task-id" not in visible_text
    assert "\n\n**进行中的任务：**" in formatted
    assert "\n\n提示词：雨夜窗边" in formatted
    assert "\n\n查看：/生图任务 序号；取消：/生图取消 序号" in formatted
    assert "\n\n渠道并发：2/13" in formatted
    assert "\n\n生图并发：1/5" in formatted
    assert 'text="/生图任务"' not in formatted
    assert 'text="/生图取消"' not in formatted


def test_active_status_is_clickable_and_task_metadata_stays_plain():
    text = "进行中的任务：\n1. [进行中/图片] /合影\n提示词：/自拍"
    formatted = format_qq_markdown(text, task_cancel_ids={1: "cmd-private-task-id"})

    assert formatted.count("<qqbot-cmd-input") == 2
    assert 'text="/生图取消 cmd-private-task-id" show="进行中"' in formatted
    assert 'text="/生图取消 cmd-private-task-id" show="1."' in formatted
    assert "提示词：/自拍" in formatted
    assert "/合影" in formatted
    assert 'text="/自拍"' not in formatted
    assert 'text="/合影"' not in formatted
    visible_text = re.sub(r'<qqbot-cmd-input\b[^>]*/>', "", formatted)
    assert "cmd-private-task-id" not in visible_text


def test_task_detail_command_and_prompt_values_are_not_command_inputs():
    formatted = format_qq_markdown("任务 1\n指令：/合影\n提示词：/自拍")

    assert "指令：/合影" in formatted
    assert "提示词：/自拍" in formatted
    assert "<qqbot-cmd-input" not in formatted


def test_more_command_arguments_are_blue_without_rewriting_placeholders():
    formatted = format_qq_markdown("切换模型：/生图模型 relay/nai5；清除：/生图模型 清除；反推：/查看生图提示词 abc123")
    assert 'text="/生图模型 relay/nai5"' in formatted
    assert 'text="/生图模型 清除"' in formatted
    assert 'text="/查看生图提示词"' in formatted
    assert 'text="/生图任务"' not in format_qq_markdown("查看：/生图任务 序号")


@pytest.mark.parametrize("command", ["查看生图提示词", "查看nai提示词", "查看NAI提示词"])
def test_reverse_command_links_leave_optional_requirements_as_text(command):
    formatted = format_qq_markdown(f"/{command} [额外要求]")
    assert f'text="/{command}"' in formatted
    assert "[额外要求]" in formatted


def test_preset_name_containing_a_command_does_not_nest_blue_tags():
    formatted = format_qq_markdown("生图预设\n预设名：\n1. /自拍 练习")
    assert formatted.count('<qqbot-cmd-input') == 1
    assert 'text="/画 /自拍 练习" show="/自拍 练习"' in formatted


def test_long_lists_keep_navigation_and_do_not_truncate_text():
    text = "生图预设\n下一页：/预设 2\n预设名：\n" + "\n".join(f"{i}. 动作预设{i}" for i in range(1, 21))
    formatted = format_qq_markdown(text)
    assert 'text="/预设 2"' in formatted
    assert 'show="动作预设20"' in formatted
    assert len(formatted) <= 2000
    oversized = "标题\n" + "原始长内容" * 500
    assert format_qq_markdown(oversized) == oversized


def test_direct_notifications_use_the_same_qq_formatting():
    plugin = SimpleNamespace(config=AICatConfig.from_dict({}), _progress_text_allowed=lambda _: True)
    event = Event()

    async def run():
        await SelfieImagePlugin._send_progress_text(plugin, event, "任务进度\n请先 /生图任务 查看列表。")
        assert await SelfieImagePlugin._send_task_notification(plugin, "task-id", event, "任务失败，可用 /生图重发。")

    asyncio.run(run())
    assert len(event.sent) == 2
    assert all(result.use_markdown_ is True and result.use_t2i_ is False for result in event.sent)
    assert all('<qqbot-cmd-input' in result.text for result in event.sent)


def test_health_returns_only_adapter_metadata_and_status():
    class Status(Enum):
        RUNNING = "running"

    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="qq-main", name="qq_official", adapter_display_name=""),
        status=Status.RUNNING,
        config={"token": "private-secret"},
    )
    plugin = SimpleNamespace(
        config=AICatConfig.from_dict({}),
        context=SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=[platform])),
    )
    rows = build_health_payload(plugin)["platforms"]
    assert rows == [{"id": "qq-main", "name": "qq_official", "display_name": "", "status": "running"}]
    assert "private-secret" not in json.dumps(rows)


def test_adapter_discovery_handles_legacy_and_faulty_instances():
    class BrokenPlatform:
        def meta(self):
            raise RuntimeError("broken metadata")

        @property
        def status(self):
            raise RuntimeError("broken status")

    old = SimpleNamespace(meta=lambda: SimpleNamespace(name="aiocqhttp"))
    plugin = SimpleNamespace(context=SimpleNamespace(platform_manager=SimpleNamespace(get_insts=lambda: [old, BrokenPlatform()])))
    rows = connected_platforms(plugin)
    assert rows[0]["name"] == "aiocqhttp"
    assert all(row["status"] == "unknown" for row in rows)
    assert connected_platforms(SimpleNamespace()) == []
