"""Tests for 2-minute user-initiated recall of generated images."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.generation.image_recall import (
    handle_generated_image_recall, recall_command_text,
)
from astrbot_plugin_selfie_image.main import SelfieImagePlugin


def make_event(text, reply_id="555001"):
    chain = [{"type": "reply", "data": {"id": reply_id}}]
    return SimpleNamespace(
        message_str=text,
        message_obj=SimpleNamespace(
            message=chain,
            raw_message={"self_id": 2132965351, "message": chain},
        ),
        unified_msg_origin="default:GroupMessage:709223435",
    )


def make_plugin(records):
    plugin = object.__new__(SelfieImagePlugin)
    plugin._records = records
    plugin.records_path = ""
    import threading
    plugin._records_lock = threading.RLock()
    plugin._record_database = lambda: None
    plugin._record_db_initialization_failed = False
    plugin._context_session_key = lambda event: event.unified_msg_origin
    return plugin


@pytest.mark.parametrize("text,expected", [
    ("撤回", True), ("撤回这个", True), ("/撤回", True), ("/撤回这个", True),
    ("删除这个", True), ("不要发这个", True), ("撤回。", True),
    ("重画一张", False), ("撤回所有图", False), ("删除这个文件并重建", False),
])
def test_recall_phrases(text, expected):
    assert (recall_command_text(make_event(text)) is not None) is expected


def test_normal_user_can_recall_within_two_minutes():
    now = time.time()
    records = [{
        "id": "r1", "image_code": "ABC123", "created_ts": now - 10,
        "group_id": "709223435", "user_id": "2650115317",
        "delivery_messages": [{"scope": "default:GroupMessage:709223435", "message_id": "555001"}],
        "generated_image_paths": ["a.png"],
    }]
    plugin = make_plugin(records)

    async def call_action(action, **kwargs):
        if action == "get_msg":
            return {"message_id": 555001, "time": int(now - 15), "sender": {"user_id": 2132965351}, "message": [{"type": "image", "data": {"file": "a.png"}}]}
        if action == "delete_msg":
            return {}
        raise AssertionError(action)

    event = make_event("撤回这个", "555001")
    event.bot = SimpleNamespace(call_action=AsyncMock(side_effect=call_action))

    result = asyncio.run(handle_generated_image_recall(plugin, event))

    assert result == "已撤回这张图片。"
    calls = [c.args[0] for c in event.bot.call_action.await_args_list]
    assert "delete_msg" in calls
    assert plugin._records[0]["delivery_messages"] == []


def test_expired_image_cannot_be_recalled():
    now = time.time()
    records = [{
        "id": "r1", "created_ts": now - 200,
        "delivery_messages": [{"scope": "default:GroupMessage:709223435", "message_id": "555001"}],
    }]
    plugin = make_plugin(records)

    async def call_action(action, **kwargs):
        if action == "get_msg":
            return {"time": int(now - 180), "sender": {"user_id": 2132965351}, "message": [{"type": "image"}]}
        return {}

    event = make_event("撤回", "555001")
    event.bot = SimpleNamespace(call_action=AsyncMock(side_effect=call_action))
    result = asyncio.run(handle_generated_image_recall(plugin, event))
    assert "超过 2 分钟" in result
    assert not any(c.args[0] == "delete_msg" for c in event.bot.call_action.await_args_list)


def test_quoting_other_users_message_does_not_recall():
    plugin = make_plugin([])

    async def call_action(action, **kwargs):
        if action == "get_msg":
            return {"time": int(time.time() - 5), "sender": {"user_id": 328875447}, "message": [{"type": "image"}]}
        return {}

    event = make_event("撤回", "999999")
    event.bot = SimpleNamespace(call_action=AsyncMock(side_effect=call_action))
    result = asyncio.run(handle_generated_image_recall(plugin, event))
    assert result is None
    assert not any(c.args[0] == "delete_msg" for c in event.bot.call_action.await_args_list)


def test_onebot_delivery_records_message_id(tmp_path, monkeypatch):
    import logging
    from astrbot_plugin_selfie_image.features import reference_media
    monkeypatch.setattr(reference_media, "logger", logging.getLogger("test_reference_media"))
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = SimpleNamespace(image_show_generation_info=False)
    plugin._preview_hidden_enabled_for_event = lambda event: False
    plugin._create_image_component = lambda path: SimpleNamespace(file=f"file://{path}", url="", path=path)

    record = {"id": "rec-1", "task_id": "t1"}
    plugin._records = [record]
    plugin.records_path = ""
    import threading
    plugin._records_lock = threading.RLock()
    plugin._record_database = lambda: None
    plugin._record_db_initialization_failed = False
    plugin._refresh_record_summary_cache = lambda: None
    plugin._context_session_key = lambda event: "default:GroupMessage:709223435"
    plugin._wait_for_image_record = AsyncMock()
    plugin._prompt_record_for_file = lambda p: record
    plugin._update_generation_records_delivery = lambda *a, **kw: None
    import threading
    plugin._send_failures_lock = threading.Lock()
    plugin._send_failures = {}
    plugin._session_key = lambda e: "s"

    class Ev:
        bot = SimpleNamespace(call_action=AsyncMock(return_value={"message_id": 987654}))
        def get_platform_name(self): return "aiocqhttp"
        def get_group_id(self): return "709223435"
        def get_sender_id(self): return "2650115317"
        message_obj = SimpleNamespace(self_id=2132965351, raw_message={"self_id": 2132965351})
        def chain_result(self, chain): return SimpleNamespace(chain=chain, message=lambda *_: None)
        send = AsyncMock(side_effect=AssertionError("should use bot.call_action for OneBot id"))

    from pathlib import Path
    f = tmp_path / "img.png"
    f.write_bytes(b"fake")
    out = asyncio.run(plugin._send_generated_images(Ev(), [str(f)]))
    assert int(out) == 1 and out.failed_count == 0
    assert plugin._records[0]["delivery_messages"] == [
        {"scope": "default:GroupMessage:709223435", "message_id": "987654"},
    ]
