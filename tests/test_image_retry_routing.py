import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.main import SelfieImagePlugin


def _event(text, *, private=True, wake=False, stopped=False):
    return SimpleNamespace(
        message_str=text,
        is_private_chat=lambda: private,
        is_at_or_wake_command=wake,
        is_stopped=lambda: stopped,
        stop_event=Mock(),
        send=AsyncMock(),
        plain_result=lambda value: value,
    )


@pytest.mark.parametrize("command", [
    "看看COS", "看看cos", "看看Cos", "看看腿", "看看你", "自拍", "看看",
    "合影", "合照", "画", "生图", "文生图", "图生图", "nai", "NAI", "nai5", "NAI5",
])
@pytest.mark.parametrize("prefix", ["", "/", "!", "！", ".", "[CQ:at,qq=123] ", "@bot "])
def test_image_command_with_retry_words_does_not_trigger_retry(command, prefix):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.tool_retry_last_generation = AsyncMock(return_value="ok")
    event = _event(f"{prefix}{command} 窗边白裙，再来一张")
    asyncio.run(plugin.route_natural_image_retry(event))
    plugin.tool_retry_last_generation.assert_not_awaited()
    event.stop_event.assert_not_called()


@pytest.mark.parametrize("text", ["这张重画", "比例不对，重新画", "再来一张"])
def test_natural_feedback_can_still_retry(text):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.tool_retry_last_generation = AsyncMock(return_value="ok")
    event = _event(text)
    asyncio.run(plugin.route_natural_image_retry(event))
    plugin.tool_retry_last_generation.assert_awaited_once_with(event, text)
    event.stop_event.assert_called_once()


def test_normalized_message_does_not_hide_command_in_raw_content():
    plugin = object.__new__(SelfieImagePlugin)
    plugin.tool_retry_last_generation = AsyncMock(return_value="ok")
    event = _event("再来一张")
    event.message_obj = {"raw_message": {"content": "[CQ:at,qq=123] 合影 再来一张"}}
    asyncio.run(plugin.route_natural_image_retry(event))
    plugin.tool_retry_last_generation.assert_not_awaited()
    event.stop_event.assert_not_called()


@pytest.mark.parametrize("kwargs,text", [
    ({"private": False}, "重新画"),
    ({"stopped": True}, "重新画"),
    ({}, "不要重新画"),
])
def test_retry_respects_event_state_and_negation(kwargs, text):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.tool_retry_last_generation = AsyncMock(return_value="ok")
    event = _event(text, **kwargs)
    asyncio.run(plugin.route_natural_image_retry(event))
    plugin.tool_retry_last_generation.assert_not_awaited()
    event.stop_event.assert_not_called()
