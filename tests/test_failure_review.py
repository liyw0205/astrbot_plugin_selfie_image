"""Focused coverage for optional failed-image reviews."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image import main
from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.generation.counted_workflow import CountedGenerationWorkflow


class Event:
    def __init__(self, group_id="200"):
        self.group_id = group_id
        self.unified_msg_origin = f"qq:GroupMessage:{group_id}" if group_id else "qq:FriendMessage:1"


def review_plugin(*, enabled=True, simple=False):
    plugin = object.__new__(main.SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({
        "image": {"failure_review_enabled": enabled},
        "group_chat_configs": {"100": {"simple_mode": simple}},
    })
    plugin._call_text_llm = AsyncMock(return_value="服务器刚跑完这张马拉松，先歇一会儿再重试看看。")
    return plugin


def test_review_uses_persona_prompt_and_error_when_enabled():
    plugin = review_plugin()
    event = Event()
    result = asyncio.run(plugin._failure_review_message(
        event, prompt="雨天海边自拍", error="HTTP 503 server unavailable",
    ))

    assert result == "服务器刚跑完这张马拉松，先歇一会儿再重试看看。"
    assert "锐评：" not in result and "优化：" not in result
    plugin._call_text_llm.assert_awaited_once()
    call = plugin._call_text_llm.await_args
    assert call.kwargs["use_persona"] is True
    assert "雨天海边自拍" in call.args[1]
    assert "HTTP 503 server unavailable" in call.args[1]


@pytest.mark.parametrize("enabled,simple,expected_calls", [
    (False, False, 0),
    (True, True, 0),
])
def test_review_is_skipped_when_disabled_or_group_is_concise(enabled, simple, expected_calls):
    plugin = review_plugin(enabled=enabled, simple=simple)
    result = asyncio.run(plugin._failure_review_message(
        Event("100"), prompt="自拍", error="生成失败",
    ))
    assert result == ""
    assert plugin._call_text_llm.await_count == expected_calls


@pytest.mark.parametrize("reply", ["", "请重试", "锐评：" + "长" * 130 + "优化：检查渠道"])
def test_malformed_review_falls_back_without_replacing_failure_notice(reply):
    plugin = review_plugin()
    plugin._call_text_llm.return_value = reply
    result = asyncio.run(plugin._failure_review_message(
        Event(), prompt="自拍", error="上游超时",
    ))
    assert result == ""


def test_counted_failure_sends_original_notice_and_review_separately():
    plugin = review_plugin()
    plugin._friendly_user_error_message = lambda error, _fallback: error
    plugin._batch_failure_policy = lambda: ("skip", 2)
    plugin._batch_shot_fail_text = lambda **_kwargs: "第 1/1 张失败：上游超时"
    plugin._send_task_notification = AsyncMock()
    plugin._set_web_image_task = Mock()
    plugin._image_inflight_limit = lambda: 1
    plugin._task_cancel_requested = lambda _task_id: False
    plugin._web_task_lock = Mock()
    plugin._web_tasks = {"task": {}}
    flow = CountedGenerationWorkflow(
        plugin, task_id="task", event=Event(), total=1, fail_label="生图失败",
        run_one=Mock(), log_prefix="test", log_info=lambda _message: None,
    )

    asyncio.run(flow._handle_failure(0, {
        "success": False, "error": "上游超时", "final_prompt": "雨天海边自拍",
    }))

    messages = [call.args[2] for call in plugin._send_task_notification.await_args_list]
    assert messages == [
        "第 1/1 张失败：上游超时",
        "服务器刚跑完这张马拉松，先歇一会儿再重试看看。",
    ]
