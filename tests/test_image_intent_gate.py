"""Single-shot image intent gate regressions."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.generation.image_intent_gate import (
    collect_gate_context,
    parse_gate_decision,
)


def test_parse_gate_decision_accepts_image_and_rejects_garbage():
    decision = parse_gate_decision('```json\n{"is_image":true,"mode":"img2img","prompt":"画一只白猫","count":2}\n```')
    assert decision["is_image"] and decision["mode"] == "img2img"
    assert decision["prompt"] == "画一只白猫" and decision["count"] == 2

    assert parse_gate_decision('{"is_image":false}') == {"is_image": False}
    assert parse_gate_decision("not json") is None
    assert parse_gate_decision('{"is_image":true,"mode":"bogus","prompt":"x"}') is None
    assert parse_gate_decision('{"is_image":true,"mode":"img2img","prompt":""}') is None


def test_gate_context_keeps_five_triggered_and_ten_others():
    records = []
    for index in range(10):
        records.append({"is_bot": False, "sender_name": "user", "content": f"其他消息{index}"})
    for index in range(6):
        records.append({"is_bot": False, "sender_name": "user", "content": f"触发消息{index}"})
        records.append({"is_bot": True, "sender_name": "[Bot]", "content": f"回复{index}"})
    plugin = SimpleNamespace(_recent_context_records_async=AsyncMock(return_value=records))

    text = asyncio.run(collect_gate_context(plugin, None))

    lines = text.splitlines()
    assert len(lines) == 15
    # All five most recent bot-triggering user messages are included, and the
    # oldest one may be dropped in favour of newer non-triggering context.
    for index in range(1, 6):
        assert any(f"触发消息{index}" in line for line in lines)
    assert any("其他消息9" in line for line in lines)


def test_gate_executes_once_without_tool_loop(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    plugin._send_progress_text = AsyncMock()
    event = make_event("帮我画一只白猫")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "img2img", "prompt": "一只白猫", "count": 1,
        "aspect_ratio": "", "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    assert getattr(event, "_stopped", False) is True
    plugin._run_llm_image_request.assert_awaited_once()
    call = plugin._run_llm_image_request.await_args
    assert call.args[1] == "一只白猫"
    assert call.kwargs["route_override"].mode == "img2img"
    event.send.assert_awaited_once()

def test_gate_does_not_stop_or_generate_when_not_image(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin.tool_generate_image = AsyncMock()
    plugin.tool_generate_selfie = AsyncMock()
    event = make_event("今天天气怎么样")
    event.is_at_or_wake_command = True
    stopped = []
    event.stop_event = lambda: stopped.append(True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={"is_image": False}))

    asyncio.run(plugin.gate_llm_image_intent(event))

    assert stopped == []
    plugin.tool_generate_image.assert_not_awaited()
    plugin.tool_generate_selfie.assert_not_awaited()
    event.send.assert_not_awaited()


def test_gate_payload_includes_identity_candidates_and_reference_origins():
    from astrbot_plugin_selfie_image.generation.image_intent_gate import judge_image_intent

    plugin = SimpleNamespace(
        _call_text_llm=AsyncMock(return_value='{"is_image":false}'),
        _recent_context_records_async=AsyncMock(return_value=[]),
    )
    asyncio.run(judge_image_intent(
        plugin, None, request_text="画一个@Freiheit的版本", has_refs=True,
        identity_candidates=[{"user_id": "2430735537", "label": "Freiheit", "kind": "mentioned_user"}],
        reference_sources={"forward": 1},
    ))

    payload = json.loads(plugin._call_text_llm.await_args.args[1])
    assert payload["identity_candidates"] == [{"label": "Freiheit", "kind": "mentioned_user"}]
    assert payload["reference_sources"] == {"forward": 1}
    system = plugin._call_text_llm.await_args.kwargs["system"]
    assert "参考图1中的人物作为" in system
    assert "身份候选" in system or "identity_candidates" in system


def test_gate_prompt_restricts_llm_image_to_plain_modes():
    from astrbot_plugin_selfie_image.generation.image_intent_gate import GATE_SYSTEM

    assert "LLM 生图只支持 text2img 和 img2img" in GATE_SYSTEM
    assert "不要输出 selfie/group/cos/legs/look" in GATE_SYSTEM
    assert "use_ai_persona=true" in GATE_SYSTEM
    assert "/自拍、/看看COS、/看看腿、/合影、/看看你 是独立指令" in GATE_SYSTEM


def test_identity_planner_accepts_ai_persona_image_index():
    from astrbot_plugin_selfie_image.generation.identity_roles import IDENTITY_ROLE_SYSTEM

    assert "ai_persona_image_index" in IDENTITY_ROLE_SYSTEM
    assert "AI 形象参考图" in IDENTITY_ROLE_SYSTEM
    assert "不套用 /自拍 /看看COS /看看腿 /合影 指令的合同与规则" in IDENTITY_ROLE_SYSTEM
