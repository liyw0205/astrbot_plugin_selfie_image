"""Bare management commands (without '/') must not trigger image generation."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.main import SelfieImagePlugin


@pytest.mark.parametrize("text, expected_handler", [
    ("生图任务", "cmd_image_tasks"),
    ("生图状态", "cmd_image_model_status"),
    ("生图取消", "cmd_image_task_cancel"),
    ("生图任务 历史", "cmd_image_tasks"),
])
def test_bare_management_command_dispatches_to_command_not_image_gen(text, expected_handler, monkeypatch):
    plugin = object.__new__(SelfieImagePlugin)
    calls = []

    async def fake_cmd(self, event, *args):
        calls.append((self, event, args))
        yield f"handled:{expected_handler}"

    monkeypatch.setattr(plugin, "cmd_image_tasks", lambda event, *a: fake_cmd(plugin, event, *a), raising=False)
    monkeypatch.setattr(plugin, "cmd_image_model_status", lambda event, *a: fake_cmd(plugin, event, *a), raising=False)
    monkeypatch.setattr(plugin, "cmd_image_task_cancel", lambda event, *a: fake_cmd(plugin, event, *a), raising=False)
    monkeypatch.setattr(plugin, "_claim_media_command_event", Mock(), raising=False)

    event = SimpleNamespace(
        message_str=text,
        message_obj=SimpleNamespace(message=[], raw_message={"message": [{"type": "text", "data": {"text": text}}]}),
        is_at_or_wake_command=True,
        stop_event=Mock(),
        send=AsyncMock(),
        plain_result=lambda v: v,
    )

    handler = getattr(plugin, "handle_bare_management_command", None)
    assert callable(handler), "Expected handle_bare_management_command to be implemented"
    asyncio.run(handler(event))

    assert calls, "Management command was not invoked"
    assert calls[0][0] is plugin
    event.stop_event.assert_called_once()
