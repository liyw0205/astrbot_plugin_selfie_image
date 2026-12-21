"""Paid-task identity and factual tool replies never call a live provider."""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.generation.request_identity import (
    existing_event_task, generation_request_key, generation_scope, llm_task_response,
)
from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin
from astrbot_plugin_selfie_image.main import SelfieImagePlugin


def event(user="u1", origin="qq:group:g1", bot="b1", message="m1"):
    return SimpleNamespace(user_id=user, unified_msg_origin=origin,
                           message_obj=SimpleNamespace(message_id=message, self_id=bot))


def plugin():
    host = object.__new__(SelfieImagePlugin)
    host._web_task_lock = threading.RLock()
    host._web_tasks = {}
    host._context_session_key = lambda value: value.unified_msg_origin
    return host


@pytest.mark.parametrize("other", [event(user="u2"), event(origin="qq:group:g2"),
                                    event(origin="discord:group:g1"), event(bot="b2"), event(message="m2")])
def test_request_identity_is_scoped_by_user_conversation_transport_bot_message(other):
    host = plugin()
    assert generation_request_key(host, event()) != generation_request_key(host, other)


def test_same_message_is_idempotent_even_after_completion_and_changes_to_arguments():
    host = plugin()
    first = event()
    host._web_tasks["t1"] = {"task_id": "t1", "status": "failed", "request_key": generation_request_key(host, first)}
    assert existing_event_task(host, event())["task_id"] == "t1"
    assert not existing_event_task(host, event(message="m2"))


def test_live_event_fallback_does_not_hash_identical_text():
    host = plugin()
    first, second = event(message=""), event(message="")
    assert generation_request_key(host, first) == generation_request_key(host, first)
    assert generation_request_key(host, first) != generation_request_key(host, second)


@pytest.mark.parametrize("task,state,confirmed", [
    ({"task_id": "t1", "status": "queued"}, "queued", False),
    ({"task_id": "t1", "status": "running"}, "running", False),
    ({"task_id": "t1", "status": "succeeded", "generation_success": True,
      "result": {"files": ["image.png"]}}, "generated", False),
    ({"task_id": "t1", "status": "delivery_failed", "delivery_failed": True}, "delivery_failed", False),
    ({"task_id": "t1", "status": "succeeded", "delivery_unknown": True}, "delivery_unknown", False),
    ({"task_id": "t1", "status": "succeeded", "delivery_success": True}, "delivery_confirmed", True),
])
def test_tool_reply_uses_delivery_evidence_not_files(task, state, confirmed):
    text = llm_task_response(task)
    facts = json.loads(text.splitlines()[0].removeprefix("[IMAGE_TASK] "))
    assert facts["state"] == state
    assert facts["delivery_confirmed"] is confirmed


def test_preflight_rejection_is_not_reported_as_an_accepted_task():
    facts = json.loads(llm_task_response({
        "task_id": "t1", "status": "failed", "quota_error": "今日额度不足",
    }).splitlines()[0].removeprefix("[IMAGE_TASK] "))
    assert facts["accepted"] is False
    assert facts["status"] == "failed"


def test_tool_duplicate_is_returned_before_quota_routing_or_waiting():
    host = plugin()
    current = event()
    host._web_tasks["t1"] = {"task_id": "t1", "status": "running", "request_key": generation_request_key(host, current)}
    host._await_command_image_task = AsyncMock(side_effect=AssertionError("must not wait"))
    result = asyncio.run(host._run_llm_image_request(current, "different paraphrase"))
    assert '"task_id": "t1"' in result and '"deduplicated": true' in result
    host._await_command_image_task.assert_not_called()


def test_fingerprint_duplicate_window_remains_bounded_for_new_messages():
    host = WebTaskMixin()
    host._web_tasks = {"t1": {"task_id": "t1", "status": "running", "request_fingerprint": "same", "created_ts": 1}}
    assert host._find_recent_duplicate_task_locked("same", now=500) is None


def test_generation_cache_does_not_leak_between_group_users_or_bot_instances():
    host = plugin()
    host._llm_generation_lock = threading.RLock()
    host._remember_llm_generation(event(), "image", {"prompt": "private prompt"})
    assert host._last_llm_generation(event())["params"]["prompt"] == "private prompt"
    assert host._last_llm_generation(event(user="u2"))["params"] == {}
    assert host._last_llm_generation(event(bot="b2"))["params"] == {}


def test_failed_request_does_not_replace_last_successful_snapshot():
    host = plugin()
    host._llm_generation_lock = threading.RLock()
    current = event()
    host._remember_llm_generation(current, "image", {"prompt": "original"})
    snapshot = {"kind": "image", "params": {"prompt": "successful edited prompt"}, "source_record_id": "r1"}
    host._last_llm_generations[generation_scope(host, current)]["last_successful"] = snapshot
    host._remember_llm_generation(current, "image", {"prompt": "failed attempt"})
    assert host._last_llm_generation(current)["params"]["prompt"] == "successful edited prompt"
