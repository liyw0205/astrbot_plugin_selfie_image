import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.providers import ImageReference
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
def test_natural_feedback_is_left_to_llm_without_paid_keyword_trigger(text):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.tool_retry_last_generation = AsyncMock(return_value="ok")
    event = _event(text)
    asyncio.run(plugin.route_natural_image_retry(event))
    plugin.tool_retry_last_generation.assert_not_awaited()
    event.stop_event.assert_not_called()


@pytest.mark.parametrize("text", [
    "上一张脸有点糊，先讨论下怎么改", "比例不对，我在说提示词不是让你重画",
    "再来一张这句话作为例子，不要执行",
])
def test_retry_discussion_or_quoted_example_is_not_consumed_by_natural_router(text):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.tool_retry_last_generation = AsyncMock(return_value="ok")
    event = _event(text)
    asyncio.run(plugin.route_natural_image_retry(event))
    plugin.tool_retry_last_generation.assert_not_awaited()
    event.stop_event.assert_not_called()


@pytest.mark.parametrize("plan_location", ["record", "request_data", "effective_prompt"])
def test_second_retry_uses_recorded_effective_plan_prompt_not_original_prompt(plan_location):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = SimpleNamespace(image_enable_llm_tool=True)
    effective = "窗边白裙，第一轮已改成蓝色外套并保留自然比例"
    record = {
        "id": "retry-record-2",
        "image_code": "ABC123",
        "original_prompt": "窗边白裙",
        "generated_image_paths": ["generated/retry-1.png"],
        "request_data": {},
    }
    if plan_location == "record":
        record["retry_plan"] = {"prompt": effective}
    elif plan_location == "request_data":
        record["request_data"]["retry_plan"] = {"prompt": effective}
    else:
        record["request_data"]["effective_prompt"] = effective
        record["request_data"]["retry_plan"] = {"prompt": "stale pre-binding plan"}
    previous = ImageReference(data=b"first-retry-result", mime_type="image/png")
    plugin._llm_retry_source_record = lambda *_args: record
    plugin._load_retry_source_image = lambda *_args: previous
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
    plugin._quoted_reply_ids = lambda *_args: []
    plugin._remember_llm_generation = lambda *_args: None
    plugin._run_llm_image_request = AsyncMock(return_value="ok")
    plugin._call_text_llm = AsyncMock(return_value=(
        '{"prompt":"窗边白裙，蓝色外套，自然比例，加入柔和晨光",'
        '"generation_mode":"img2img","preserve":["蓝色外套","自然比例"],'
        '"change":["加入柔和晨光"],"reference_roles":[{"image_index":1,'
        '"role":"上一轮结果","instruction":"延续已确定的主体、服装和比例"}],'
        '"aspect_ratio":""}'
    ))

    result = asyncio.run(plugin.tool_retry_last_generation(None, "加柔和晨光"))

    assert result == "ok"
    request = plugin._call_text_llm.call_args.args[1]
    assert '"base_prompt": "窗边白裙，第一轮已改成蓝色外套并保留自然比例"' in request
    assert '"base_prompt": "窗边白裙"' not in request
    plugin._run_llm_image_request.assert_awaited_once()
    retry_context = plugin._run_llm_image_request.call_args.kwargs["retry_context"]
    assert retry_context["retry_plan"]["prompt"] == "窗边白裙，蓝色外套，自然比例，加入柔和晨光"
    assert retry_context["reference_roles"] == retry_context["retry_plan"]["reference_roles"]
    assert retry_context["retry_mode"] == "retry_img2img"


def test_retry_record_ownership_does_not_inherit_admin_cross_user_access():
    plugin = object.__new__(SelfieImagePlugin)
    plugin._context_session_key = lambda _event: "qq:group:g1"
    plugin._prompt_record_allowed = lambda _event, _record: True
    event = SimpleNamespace(
        user_id="u1", unified_msg_origin="qq:group:g1",
        get_sender_id=lambda: "u1",
        get_platform_name=lambda: "qq",
        message_obj=SimpleNamespace(self_id="bot-1"),
    )
    own = {"user_id": "u1", "lookup_scope": "qq:group:g1"}
    foreign = {"user_id": "u2", "lookup_scope": "qq:group:g1"}
    other_conversation = {"user_id": "u1", "lookup_scope": "qq:group:g2"}

    assert plugin._retry_record_belongs_to_event(event, own)
    assert not plugin._retry_record_belongs_to_event(event, foreign)
    assert not plugin._retry_record_belongs_to_event(event, other_conversation)


def test_text_only_retry_clears_references_before_identity_role_binding(monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module

    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = SimpleNamespace(image_enable_llm_tool=True)
    plugin._normalize_count = lambda count: count
    plugin._quota_error_message = lambda *_args: None
    plugin._rate_limit_error_message = lambda *_args: None
    plugin._resolve_image_preset = lambda prompt, aspect, resolution: (prompt, aspect, resolution, "", None)
    plugin._send_progress_text = AsyncMock()
    plugin._build_contextual_progress_text = AsyncMock(return_value="")
    plugin._await_command_image_task = AsyncMock(return_value={"success": True, "files": ["out.png"]})
    plugin._remember_llm_generation_result = lambda *_args: None
    plugin._tool_success = lambda *_args: "ok"
    plugin._tool_soft_fail = lambda message, *_args: f"failed: {message}"
    supplied = ImageReference(data=b"must-not-reach-binder", mime_type="image/png")
    captured = {}

    async def fake_start(*_args, **kwargs):
        captured.update(kwargs)
        return {"task_id": "task-text-only", "status": "queued"}

    monkeypatch.setattr(main_module, "start_command_task_async", fake_start)
    binder = AsyncMock(side_effect=AssertionError("text-only retry must bypass identity binder"))
    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.generation.identity_roles.bind_generation_roles", binder,
    )

    result = asyncio.run(main_module.SelfieImagePlugin._run_llm_image_request(
        plugin,
        None,
        "纯文生图提示词",
        1,
        "",
        "",
        "",
        "",
        "",
        original_prompt="纯文生图提示词",
        reference_images=[supplied],
        retry_context={
            "retry_mode": "retry_text_only",
            "retry_plan": {"prompt": "纯文生图提示词", "reference_roles": []},
            "reference_roles": [],
        },
        force_plain_image=True,
    ))

    assert '"accepted": true' in result
    binder.assert_not_awaited()
    assert captured["reference_images"] == []
    assert captured["summary"]["generation_mode"] == "text2img"
    assert captured["summary"]["identity_context"] == {"identity_targets": [], "reference_roles": []}
    assert captured["summary"]["retry_plan"]["reference_roles"] == []


def test_img2img_retry_task_metadata_rebinds_roles_to_real_references(monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module

    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = SimpleNamespace(image_enable_llm_tool=True)
    plugin._normalize_count = lambda count: count
    plugin._quota_error_message = lambda *_args: None
    plugin._rate_limit_error_message = lambda *_args: None
    plugin._resolve_image_preset = lambda prompt, aspect, resolution: (prompt, aspect, resolution, "", None)
    plugin._send_progress_text = AsyncMock()
    plugin._build_contextual_progress_text = AsyncMock(return_value="")
    plugin._await_command_image_task = AsyncMock(return_value={"success": True, "files": ["out.png"]})
    plugin._remember_llm_generation_result = lambda *_args: None
    supplied = ImageReference(data=b"role-bound-input", mime_type="image/png")
    plan = {
        "prompt": "引用图中的主角穿蓝衣，窗边晨光",
        "generation_mode": "img2img",
        "preserve": ["主角身份"],
        "change": ["改为蓝衣", "增加晨光"],
        "reference_roles": [{
            "image_index": 1, "role": "当前引用图主角",
            "instruction": "只保持身份，不迁移旧衣服。",
        }],
        "aspect_ratio": "",
    }
    captured = {}

    async def fake_start(*_args, **kwargs):
        captured.update(kwargs)
        return {"task_id": "task-img2img", "status": "queued"}

    monkeypatch.setattr(main_module, "start_command_task_async", fake_start)
    bound_context = {"identity_targets": [], "reference_roles": [
        {"image_index": 1, "role": "服装参考", "instruction": "沿用新服装，不迁移旧衣服"},
    ], "identity_candidates": []}
    binder = AsyncMock(return_value=(
        plan["prompt"] + "\n参考图1（服装参考）：沿用新服装，不迁移旧衣服",
        [supplied], bound_context,
    ))
    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.generation.identity_roles.bind_generation_roles", binder,
    )
    result = asyncio.run(main_module.SelfieImagePlugin._run_llm_image_request(
        plugin,
        None,
        plan["prompt"] + "\n参考图1（当前引用图主角）：只保持身份，不迁移旧衣服。",
        1,
        "",
        "",
        "",
        "",
        "",
        original_prompt=plan["prompt"],
        reference_images=[supplied],
        retry_context={
            "retry_mode": "retry_img2img",
            "retry_plan": plan,
            "reference_roles": plan["reference_roles"],
            "feedback": "改为蓝衣并增加晨光",
        },
        force_plain_image=True,
    ))

    assert '"accepted": true' in result
    binder.assert_awaited_once()
    assert captured["reference_images"] == [supplied]
    summary = captured["summary"]
    assert summary["retry_plan"] == plan
    assert summary["reference_roles"] == bound_context["reference_roles"]
    assert summary["identity_context"] == bound_context


def test_simple_img2img_retry_keeps_planner_roles_when_binder_skips_llm(monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module

    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = SimpleNamespace(image_enable_llm_tool=True)
    plugin._normalize_count = lambda count: count
    plugin._quota_error_message = lambda *_args: None
    plugin._rate_limit_error_message = lambda *_args: None
    plugin._resolve_image_preset = lambda prompt, aspect, resolution: (prompt, aspect, resolution, "", None)
    plugin._remember_llm_generation_result = lambda *_args: None
    supplied = ImageReference(data=b"single-role-input", mime_type="image/png")
    role = {"image_index": 1, "role": "身份", "instruction": "只锚定身份"}
    captured = {}

    async def fake_start(*_args, **kwargs):
        captured.update(kwargs)
        return {"task_id": "task-simple-retry", "status": "queued"}

    monkeypatch.setattr(main_module, "start_command_task_async", fake_start)
    event = SimpleNamespace(
        message_str="换成蓝色外套", message_obj=SimpleNamespace(message=[]),
        user_id="100", get_sender_id=lambda: "100",
    )
    result = asyncio.run(main_module.SelfieImagePlugin._run_llm_image_request(
        plugin, event, "蓝色外套\n参考图1（身份）：只锚定身份", 1,
        "", "", "", "", "",
        original_prompt="蓝色外套",
        reference_images=[supplied],
        retry_context={
            "retry_mode": "retry_img2img",
            "retry_plan": {"prompt": "蓝色外套", "reference_roles": [role]},
            "reference_roles": [role],
        },
        force_plain_image=True,
    ))

    assert '"accepted": true' in result
    assert captured["summary"]["reference_roles"] == [role]
    assert captured["summary"]["identity_context"]["reference_roles"] == []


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
