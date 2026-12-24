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
    assert "按这个风格生成自拍" in GATE_SYSTEM
    assert "看看自拍" in GATE_SYSTEM
    assert "quoted_text" in GATE_SYSTEM
    assert "只发一段具体画面" in GATE_SYSTEM
    assert "不能替代 AI 形象" in GATE_SYSTEM


def test_identity_planner_accepts_ai_persona_image_index():
    from astrbot_plugin_selfie_image.generation.identity_roles import IDENTITY_ROLE_SYSTEM

    assert "ai_persona_image_index" in IDENTITY_ROLE_SYSTEM
    assert "AI 形象参考图" in IDENTITY_ROLE_SYSTEM
    assert "不套用 /自拍 /看看COS /看看腿 /合影 指令的合同与规则" in IDENTITY_ROLE_SYSTEM


def test_gate_authentication_and_previous_generation_are_separate_from_ai_persona():
    from astrbot_plugin_selfie_image.generation.image_intent_gate import (
        gate_rejects_ai_persona, replace_ai_subject,
    )

    ai_names = ["心酱+个人版", "心酱"]
    assert gate_rejects_ai_persona("画一个析哩的版本", ai_names) == (True, "析哩")
    assert gate_rejects_ai_persona("画一个我的版本", ai_names) == (True, "")
    assert gate_rejects_ai_persona("画一个你的版本", ai_names) == (False, "")
    assert gate_rejects_ai_persona("画一个心酱的版本", ai_names) == (False, "")
    assert gate_rejects_ai_persona("画一只猫", ai_names) == (False, "")

    assert replace_ai_subject(
        "参考附图1的构图、场景与风格，画一个心酱的版本，主体为心酱，保持原图整体氛围。",
        "析哩", ai_names,
    ) == "参考附图1的构图、场景与风格，画一个析哩的版本，主体为析哩，保持原图整体氛围。"


def test_previous_generation_info_exposes_recent_request_and_image():
    import time

    from astrbot_plugin_selfie_image.generation.image_intent_gate import previous_generation_info

    record = {
        "id": "r1",
        "generated_image_paths": ["generated_prev.png"],
        "request_data": {"audit_prompt": "画一个我的版本"},
        "time": "2026-12-23 11:47:37",
        "created_ts": time.time() - 60,
        "image_code": "SYXG6J",
    }
    plugin = SimpleNamespace(
        _last_llm_generation=lambda event: {"source_record_id": "r1"},
        get_record_for_web=lambda record_id: record if record_id == "r1" else None,
        get_cached_image_info=lambda path: {"exists": True},
        recent_generated_record_for_event=lambda event: None,
    )

    info = previous_generation_info(plugin, object())

    assert info["available"] is True
    assert info["request"] == "画一个我的版本"
    assert info["image_path"] == "generated_prev.png"
    assert info["image_code"] == "SYXG6J"

    stale = dict(record, created_ts=time.time() - 7 * 3600)
    plugin.get_record_for_web = lambda record_id: stale
    assert previous_generation_info(plugin, object()) is None


def test_previous_generation_info_extracts_prior_template_and_excludes_identity():
    import time

    from astrbot_plugin_selfie_image.generation.image_intent_gate import previous_generation_info

    record = {
        "id": "r1",
        "generated_image_paths": ["generated_prev.png"],
        "request_data": {
            "audit_prompt": "画一个1106558506的版本",
            "request_image_paths": ["request_template.png", "request_avatar.png"],
            "identity_context": {
                "identity_targets": [{"user_id": "1106558506", "image_index": 2}],
                "reference_roles": [
                    {"image_index": 1, "role": "底图/场景/画风", "instruction": "保留构图和画风"},
                    {"image_index": 2, "role": "主体身份", "instruction": "使用头像身份"},
                ],
            },
        },
        "time": "2026-12-23 14:12:10",
        "created_ts": time.time() - 60,
    }
    plugin = SimpleNamespace(
        _last_llm_generation=lambda event: {"source_record_id": "r1"},
        get_record_for_web=lambda record_id: record,
        get_cached_image_info=lambda path: {"exists": True},
    )

    info = previous_generation_info(plugin, object())

    assert info["template_paths"] == ["request_template.png"]
    assert info["image_path"] == "generated_prev.png"
    assert info["reference_kind"] == "previous_template"
    assert info["template_available"] is True

    record["request_data"]["identity_context"]["reference_roles"] = []
    info = previous_generation_info(plugin, object())
    assert info["template_paths"] == []
    assert info["reference_kind"] == "previous_generation"


def test_judge_payload_includes_previous_generation_without_internal_path():
    from astrbot_plugin_selfie_image.generation.image_intent_gate import judge_image_intent

    plugin = SimpleNamespace(
        _call_text_llm=AsyncMock(return_value='{"is_image":false}'),
        _recent_context_records_async=AsyncMock(return_value=[]),
    )
    asyncio.run(judge_image_intent(
        plugin, None, request_text="画一个析哩的版本", has_refs=False,
        previous_generation={
            "available": True, "request": "画一个我的版本",
            "image_code": "SYXG6J", "time": "2026-12-23 11:47:37",
            "image_path": "generated_prev.png",
        },
        ai_names=["心酱+个人版"],
    ))

    payload = json.loads(plugin._call_text_llm.await_args.args[1])
    assert payload["previous_generation"]["request"] == "画一个我的版本"
    assert "image_path" not in payload["previous_generation"]
    assert "心酱" in payload["ai_names"]
    system = plugin._call_text_llm.await_args.kwargs["system"]
    assert "previous_generation" in system and "use_previous_image" in system
    assert "不要把上一张生成图或上一次引用图当成 AI 自身形象" in system


def test_gate_uses_previous_generated_image_for_named_third_party(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    plugin._send_progress_text = AsyncMock()
    event = make_event("画一个析哩的版本")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: {
        "available": True, "request": "画一个我的版本", "image_code": "SYXG6J",
        "time": "2026-12-23 11:47:37", "age_seconds": 900,
        "image_path": "generated_c1307b49e4e0b2.png", "record_id": "r1",
    })
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True,
        "mode": "img2img",
        "prompt": "参考附图1的构图、场景与风格，画一个心酱的版本，主体为心酱，保持原图整体氛围。",
        "count": 1,
        "aspect_ratio": "",
        "use_sender_avatar": False,
        "use_context_identity": False,
        "use_ai_persona": True,
        "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    assert getattr(event, "_stopped", False) is True
    plugin._run_llm_image_request.assert_awaited_once()
    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_ai_persona is False
    assert route.use_previous_image is True
    assert route.mode == "img2img"
    assert route.previous_image_source == "generated_c1307b49e4e0b2.png"
    assert call.args[1].startswith("参考附图1的构图、场景与风格，画一个析哩的版本，主体为析哩")
    event.send.assert_awaited_once()


def test_version_followup_fallback_uses_previous_image_when_gate_does_not(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("画一个析哩的版本")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: {
        "available": True, "request": "画一个我的版本", "image_path": "generated_prev.png",
    })
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "text2img", "prompt": "画一个析哩的版本", "count": 1,
        "aspect_ratio": "", "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_previous_image is True
    assert route.mode == "img2img"
    assert route.previous_image_source == "generated_prev.png"


def test_gate_keeps_ai_persona_for_explicit_self_request(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("画一个你的版本")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: {
        "available": True, "request": "画一个我的版本", "image_path": "generated_prev.png",
    })
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "img2img", "prompt": "画一个心酱的版本", "count": 1,
        "aspect_ratio": "", "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": True, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_ai_persona is True
    assert route.use_previous_image is False
    assert call.args[1] == "画一个心酱的版本"


def test_gate_ignores_bot_at_avatar_and_reuses_previous_quoted_template(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("画一个木杉的版本")
    event.self_id = "2132965351"
    event.message_obj.message = [{"type": "at", "data": {"qq": "2132965351", "name": "心酱"}}]
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: {
        "available": True, "request": "画一个1106558506的版本",
        "image_code": "X", "time": "2026-12-23 14:12:10", "age_seconds": 7,
        "image_path": "generated_prev.png",
        "template_paths": ["request_template.png"],
        "reference_kind": "previous_template", "template_available": True,
    })
    judge = AsyncMock(return_value={
        "is_image": True, "mode": "img2img",
        "prompt": "参考附图1的构图、场景与风格，画一个心酱的版本，主体为心酱。",
        "count": 1, "aspect_ratio": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": True, "use_previous_image": False,
    })
    monkeypatch.setattr(main_module, "judge_image_intent", judge)

    asyncio.run(plugin.gate_llm_image_intent(event))

    assert judge.await_args.kwargs["has_refs"] is False
    assert judge.await_args.kwargs["reference_sources"] == {}
    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_previous_image is True
    assert route.previous_image_source == "request_template.png"
    assert route.previous_image_sources == ("request_template.png",)
    assert route.use_ai_persona is False
    assert "木杉" in call.args[1] and "心酱" not in call.args[1]
    event.send.assert_awaited_once()


@pytest.mark.parametrize("text, expected", [
    ("按这个风格生成自拍", True),
    ("@心酱 按这个风格生成自拍", True),
    ("@木杉 按这个风格生成自拍", False),
    ("生成自拍", True),
    ("生成一张自拍", True),
    ("拍一张自拍", True),
    ("画一个你的自拍", True),
    ("画一个心酱的自拍", True),
    ("看看自拍 穿这套", True),
    ("画一个女孩自拍", False),
    ("我的自拍", False),
    ("生成一张我的自拍", False),
    ("画一个木杉的自拍", False),
])
def test_ai_selfie_request_only_captures_bot_self_requests(text, expected):
    from astrbot_plugin_selfie_image.generation.image_intent_gate import ai_selfie_request

    assert ai_selfie_request(text, ["心酱+个人版", "心酱"]) is expected


def test_gate_adds_ai_persona_for_style_selfie_with_reference(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("按这个风格生成自拍", images=["https://cdn.example/style.png"])
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    judge = AsyncMock(return_value={
        "is_image": True, "mode": "img2img",
        "prompt": "参考图1的风格生成一张自拍照片，画面中一位浅金长卷发女性，微笑看向镜头。",
        "count": 1, "aspect_ratio": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    })
    monkeypatch.setattr(main_module, "judge_image_intent", judge)

    asyncio.run(plugin.gate_llm_image_intent(event))

    assert judge.await_args.kwargs["has_refs"] is True
    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_ai_persona is True
    assert route.mode == "img2img"
    assert "AI 自己" in call.args[1]
    assert "浅金长卷发女性" not in call.args[1]
    assert "参考图仅作为风格、构图、色调与氛围参考" in call.args[1]


def test_gate_direct_selfie_overrides_misclassified_sender_avatar(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("帮我生成自拍")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "text2img", "prompt": "帮我生成自拍",
        "count": 1, "aspect_ratio": "",
        "use_sender_avatar": True, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_sender_avatar is False
    assert route.use_ai_persona is True
    assert "AI 自己" in call.args[1]


def test_gate_passes_quoted_text_to_judge(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("画这个")
    event.message_obj.quote = {
        "type": "reply",
        "message": [{"type": "text", "data": {"text": "1girl, red dress, cherry blossoms"}}],
    }
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    judge = AsyncMock(return_value={
        "is_image": True, "mode": "text2img",
        "prompt": "1girl, red dress, cherry blossoms",
        "count": 1, "aspect_ratio": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    })
    monkeypatch.setattr(main_module, "judge_image_intent", judge)

    asyncio.run(plugin.gate_llm_image_intent(event))

    assert judge.await_args.kwargs["quoted_text"] == "1girl, red dress, cherry blossoms"
    call = plugin._run_llm_image_request.await_args
    assert call.args[1] == "1girl, red dress, cherry blossoms"


def test_judge_payload_includes_quoted_text():
    from astrbot_plugin_selfie_image.generation.image_intent_gate import judge_image_intent

    plugin = SimpleNamespace(
        _call_text_llm=AsyncMock(return_value='{"is_image":false}'),
        _recent_context_records_async=AsyncMock(return_value=[]),
    )
    asyncio.run(judge_image_intent(
        plugin, None, request_text="按这个画", has_refs=False,
        quoted_text="1girl, red dress, cherry blossoms",
    ))

    payload = json.loads(plugin._call_text_llm.await_args.args[1])
    assert payload["quoted_text"] == "1girl, red dress, cherry blossoms"


@pytest.mark.parametrize("text, expected", [
    ("画一个我的版本", True),
    ("我的自拍", True),
    ("生成一张我的自拍", True),
    ("画一个我自己的版本", True),
    ("画我", True),
    ("画一个我和你合影", False),
    ("帮我生成自拍", False),
    ("画一个你的版本", False),
    ("画一个女孩自拍", False),
])
def test_sender_self_image_request_detection(text, expected):
    from astrbot_plugin_selfie_image.generation.image_intent_gate import sender_self_image_request

    assert sender_self_image_request(text, ["心酱+个人版", "心酱"]) is expected


def test_gate_binds_sender_for_my_version_and_overrides_ai_persona(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("画一个我的版本", images=["https://cdn.example/template.png"])
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "img2img",
        "prompt": "画一个AI的版本，保持参考图构图。",
        "count": 1, "aspect_ratio": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": True, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_sender_avatar is True
    assert route.use_ai_persona is False
    assert route.mode == "img2img"
    assert call.args[1] == "画一个我的版本"


def test_gate_binds_sender_for_my_selfie(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("我的自拍")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "text2img", "prompt": "我的自拍",
        "count": 1, "aspect_ratio": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": True, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_sender_avatar is True
    assert route.use_ai_persona is False
    assert route.mode == "img2img"
    assert call.args[1] == "我的自拍"


def test_gate_expands_quoted_forward_text_and_images(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("画这个")
    event.message_obj.quote = {
        "type": "reply",
        "chain": [{"type": "forward", "data": {"id": "fw-1"}}],
    }
    event.bot = SimpleNamespace(call_action=AsyncMock(return_value={
        "status": "ok", "retcode": 0,
        "data": {"messages": [
            {"type": "node", "data": {"content": [{"type": "text", "data": {"text": "1girl, red dress"}}]}},
            {"type": "node", "data": {"content": [
                {"type": "image", "data": {"url": "https://cdn.example/forward.png"}},
            ]}},
        ]},
    }))
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    judge = AsyncMock(return_value={
        "is_image": True, "mode": "img2img", "prompt": "1girl, red dress",
        "count": 1, "aspect_ratio": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    })
    monkeypatch.setattr(main_module, "judge_image_intent", judge)

    asyncio.run(plugin.gate_llm_image_intent(event))

    assert judge.await_args.kwargs["has_refs"] is True
    assert "1girl, red dress" in judge.await_args.kwargs["quoted_text"]
    assert judge.await_args.kwargs["reference_sources"].get("forward") == 1
    call = plugin._run_llm_image_request.await_args
    assert call.args[1] == "1girl, red dress"
    assert call.kwargs["route_override"].mode == "img2img"


def test_reference_collector_uses_cached_forward_image_sources(tmp_path):
    from astrbot_plugin_selfie_image.generation.forward_materials import (
        LLM_FORWARD_MATERIAL_ATTR, parse_forward_materials,
    )
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    event = make_event("画这个")
    material = parse_forward_materials(SimpleNamespace(
        message_obj=SimpleNamespace(message=[{
            "type": "forward", "data": {"content": [{
                "type": "node", "data": {"content": [{
                    "type": "image", "data": {"url": "https://cdn.example/fwd.png"},
                }]},
            }]},
        }]),
        quote=None, bot=None,
    ))
    setattr(event, LLM_FORWARD_MATERIAL_ATTR, material)

    collector = asyncio.run(plugin._reference_collector(
        event, include_at_avatar=True, filter_at_avatars=True,
        context_hint="", allow_context_fallback=False, include_persona=False,
        extra_sources=None, include_image_alternates=False,
        allow_sender_avatar=False,
    ))
    buckets = collector.collect_source_buckets(event)
    assert buckets["forward"] == ["https://cdn.example/fwd.png"]


def test_quote_text_draw_followup_ignores_unrelated_previous_template(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    # Quote "喵宝，画无限大的塔菲" (pure text) and say "你也画一个"
    event = make_event("你也画一个")
    quote = {
        "type": "reply", "id": "555",
        "message": [{"type": "text", "data": {"text": "喵宝，画无限大的塔菲"}}],
        "message_str": "喵宝，画无限大的塔菲",
    }
    event.message_obj.quote = quote
    event.message_obj.message.append(quote)
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(
        return_value=SimpleNamespace(name="心酱+个人版"),
    ))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: {
        "available": True, "request": "之前某张图", "image_code": "OLD001",
        "image_path": "generated_old.png", "template_paths": ["request_template.png"],
        "reference_kind": "previous_template", "template_available": True,
    })
    # Simulate the LLM gate making the exact mistake observed in group 1040935367.
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "img2img",
        "prompt": "参考图1（上一次引用的模板图）的风格与构图，画「无限大的塔菲」",
        "count": 1, "aspect_ratio": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": True,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    call = plugin._run_llm_image_request.await_args
    route = call.kwargs["route_override"]
    assert route.use_previous_image is False
    assert route.mode == "text2img"
    assert call.args[1] == "无限大的塔菲"


@pytest.mark.parametrize("current,expected", [
    ("你也画一个", "无限大的塔菲"),
    ("也画一个", "无限大的塔菲"),
    ("画一个", "无限大的塔菲"),
    ("你也画一个，参考刚才那张图", ""),
    ("按这张图的风格画", ""),
])
def test_quoted_text_draw_subject_guard(current, expected):
    from astrbot_plugin_selfie_image.generation.image_intent_gate import quoted_text_draw_subject

    assert quoted_text_draw_subject("喵宝，画无限大的塔菲", current) == expected


def test_parse_gate_decision_supports_multiple_scene_prompts():
    from astrbot_plugin_selfie_image.generation.image_intent_gate import parse_gate_decision

    decision = parse_gate_decision('{"is_image": true, "mode": "text2img", "prompt": "scene1", "prompts": ["scene1 prompt", "scene2 prompt"], "count": 1, "aspect_ratio": "", "use_sender_avatar": false, "use_context_identity": false, "use_ai_persona": false, "use_previous_image": false}')
    assert decision is not None
    assert decision["prompts"] == ["scene1 prompt", "scene2 prompt"]
    assert decision["count"] == 2
    assert decision["prompt"] == "scene1 prompt"


def test_gate_passes_scene_prompts_as_variants_and_ignores_stickers(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true, "status": "queued"}')
    event = make_event("给里面两件事生成两个动漫情景图")
    event.message_obj.quote = {"type": "reply", "chain": [{"type": "forward", "data": {"id": "fw-stories"}}]}
    event.bot = SimpleNamespace(call_action=AsyncMock(return_value={
        "status": "ok", "retcode": 0,
        "data": {"messages": [
            {"type": "node", "data": {"content": [{"type": "image", "data": {"file": "sticker.gif", "url": "https://example/sticker.gif"}}]}},
            {"type": "node", "data": {"content": [{"type": "text", "data": {"text": "故事A：医院里丈夫抱着女儿。"}}]}},
            {"type": "node", "data": {"content": [{"type": "text", "data": {"text": "故事B：另一件事。"}}]}},
        ]},
    }))
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(return_value=SimpleNamespace(name="心酱+个人版")))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "text2img",
        "prompt": "故事A动漫图",
        "prompts": ["故事A动漫图：医院走廊丈夫抱女儿", "故事B动漫图：第二个情景"],
        "count": 2, "aspect_ratio": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    call = plugin._run_llm_image_request.await_args
    assert call.args[2] == 2
    assert call.kwargs["prompt_variants"] == ["故事A动漫图：医院走廊丈夫抱女儿", "故事B动漫图：第二个情景"]
    route = call.kwargs["route_override"]
    assert route.mode == "text2img"
    # Even though forward has sticker images, gate text2img collects no refs and never fails on them.
    from astrbot_plugin_selfie_image.generation.auto_image_router import AutoImageRouter
    refs, err = asyncio.run(AutoImageRouter(plugin).references(event, "故事A", route))
    assert refs == [] and err == ""


@pytest.mark.parametrize("text,expected", [
    ("用第一个和nai模型生图", (1, 1)),
    ("可以把2-5的也生成出来看看", (2, 5)),
    ("把第2到第5个生成出来", (2, 5)),
    ("画一个女孩", None),
])
def test_parse_prompt_index_range_cases(text, expected):
    from astrbot_plugin_selfie_image.generation.image_intent_gate import parse_prompt_index_range

    assert parse_prompt_index_range(text) == expected


def test_gate_nai_model_request_passes_model_and_blocks_gpt_for_non_whitelist(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin.config.image_channels = []
    plugin._is_whitelisted = lambda event: False
    plugin._run_llm_image_request = AsyncMock(return_value="[TOOL_FAILED] 普通用户不可指定 NAI")
    event = make_event("用第一个和nai模型生图")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(return_value=SimpleNamespace(name="心酱")))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "text2img", "prompt": "1girl, teacup", "prompts": [],
        "count": 1, "aspect_ratio": "", "model": "nai",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    # Non-whitelisted natural-language NAI requests yield silently to framework LLM chat.
    plugin._run_llm_image_request.assert_not_awaited()
    event.send.assert_not_awaited()


def test_gate_whitelisted_nai_request_passes_model_param(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._is_whitelisted = lambda event: True
    plugin._run_llm_image_request = AsyncMock(return_value="[IMAGE_TASK] {}")
    event = make_event("用 nai 模型画一个女孩")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(return_value=SimpleNamespace(name="心酱")))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "text2img", "prompt": "1girl, teacup", "prompts": [],
        "count": 1, "aspect_ratio": "", "model": "nai",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))
    call = plugin._run_llm_image_request.await_args
    assert call.args[6] == "nai"


def test_gate_fallback_extracts_indexed_prompts_when_llm_misjudges(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value='[IMAGE_TASK] {"accepted": true}')
    event = make_event("可以把2-5的也生成出来看看")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(return_value=SimpleNamespace(name="心酱")))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    sample_list = "\n".join([
        f"**{m} 标题**\n```text\n1girl, scene number {idx}, test tags\n```"
        for idx, m in enumerate(("①", "②", "③", "④", "⑤"), 1)
    ])
    monkeypatch.setattr(main_module, "recent_bot_prompt_list", AsyncMock(return_value=sample_list))
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value=None))

    asyncio.run(plugin.gate_llm_image_intent(event))

    call = plugin._run_llm_image_request.await_args
    assert call.args[2] == 4
    assert call.kwargs["prompt_variants"] == [
        "1girl, scene number 2, test tags",
        "1girl, scene number 3, test tags",
        "1girl, scene number 4, test tags",
        "1girl, scene number 5, test tags",
    ]


def test_judge_payload_sets_mandatory_flag_for_explicit_scene_prompts():
    from astrbot_plugin_selfie_image.generation.image_intent_gate import judge_image_intent

    plugin = SimpleNamespace(
        _call_text_llm=AsyncMock(return_value='{"is_image":false}'),
        _recent_context_records_async=AsyncMock(return_value=[]),
    )
    decision = asyncio.run(judge_image_intent(
        plugin, None, request_text="给里面两件事生成两个动漫情景图", has_refs=True,
        quoted_text="故事一…… 故事二……",
    ))
    assert decision == {"is_image": False}
    payload = json.loads(plugin._call_text_llm.await_args.args[1])
    assert payload["mandatory_image_request"] is True
    assert "故事一" in payload["quoted_text"]


def test_parse_gate_decision_accepts_prompts_when_prompt_field_is_empty():
    from astrbot_plugin_selfie_image.generation.image_intent_gate import parse_gate_decision

    decision = parse_gate_decision(
        '{"is_image":true,"mode":"text2img","prompt":"","prompts":["情景一","情景二"],"count":1,"aspect_ratio":"","model":""}'
    )
    assert decision is not None
    assert decision["count"] == 2
    assert decision["prompt"] == "情景一"
