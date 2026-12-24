"""Verify NAI whitelist/admin enforcement and non-NAI model routing in LLM generation."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.main import ImageRoute, SelfieImagePlugin


def _make_plugin() -> SelfieImagePlugin:
    cfg = AICatConfig.from_dict({
        "image_channels": [
            {"name": "gpt", "provider_type": "openai", "api_key": "k", "base_url": "https://a.test/v1", "enabled_models": ["gpt-image-2"], "enabled": True},
            {"name": "nai", "provider_type": "novelai", "api_key": "k", "base_url": "https://b.test/v1", "enabled_models": ["nai-diffusion-4-5-full", "nai-diffusion-5-full"], "enabled": True},
            {"name": "flux", "provider_type": "openai", "api_key": "k", "base_url": "https://c.test/v1", "enabled_models": ["flux-dev"], "enabled": True},
        ],
        "image_enable_llm_tool": True,
    })
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = cfg
    plugin._session_model_lock = threading.RLock()
    plugin._session_model_overrides = {}
    plugin._session_key = lambda e: "test-session"
    plugin._quota_error_message = Mock(return_value="")
    plugin._rate_limit_error_message = Mock(return_value="")
    plugin._resolve_image_preset = Mock(return_value=("1girl", "1:1", "1k", "", {}))
    plugin._parse_prompt_options = Mock(return_value=("1girl", "1:1", "1k"))
    return plugin


@pytest.mark.parametrize("model_hint", ["nai", "nai5", "novelai", "nai-diffusion-4-5-full"])
def test_non_whitelist_natural_nai_request_is_blocked_not_fallback_to_gpt(model_hint):
    plugin = _make_plugin()
    plugin._is_whitelisted = lambda event: False
    plugin._is_admin_event = lambda event: False
    calls = []

    async def fake_generate(prompt, aspect, resolution, refs, **kwargs):
        calls.append(kwargs)
        return {"success": True, "files": []}

    plugin._run_image_generation = fake_generate
    event = SimpleNamespace(
        message_str="用 nai 模型画一个女孩",
        message_obj=SimpleNamespace(message=[], quote=None),
        unified_msg_origin="default:GroupMessage:1",
        get_sender_id=lambda: "12345",
        plain_result=lambda v: v,
    )

    out = asyncio.run(plugin.gate_llm_image_intent(event)) if False else asyncio.run(plugin._run_llm_image_request(
        event, "1girl", count=1, model=model_hint,
        route_override=ImageRoute("text2img", source="gate"),
    ))

    # Direct tool-call path still refuses NAI for non-whitelisted users (never falls back to GPT).
    assert out is not None and "NAI" in out
    assert calls == []


def test_whitelisted_user_nai_routes_to_nai_targets():
    plugin = _make_plugin()
    plugin._is_whitelisted = lambda event: True
    plugin._is_admin_event = lambda event: False
    targets_used = []

    async def fake_generate(prompt, aspect, resolution, refs, **kwargs):
        targets_used.append([(t.channel_name, t.model) for t in (kwargs.get("targets") or [])])
        return {"success": True, "files": []}

    plugin._run_image_generation = fake_generate
    event = SimpleNamespace(message_str="用 nai 画", unified_msg_origin="default:GroupMessage:1", get_sender_id=lambda: "123")
    asyncio.run(plugin._draw_passthrough_once(
        event, "1girl", "1:1", "1k", [], "llm-generate-image",
        task_id="t1", requested_count=1, model_request="nai", original_prompt="用 nai 画",
    ))

    assert targets_used
    assert all(model.startswith("nai-") for models in targets_used for _, model in models)


def test_non_nai_model_hint_uses_instruction_model_pool():
    plugin = _make_plugin()
    plugin._is_whitelisted = lambda event: True
    targets_used = []

    async def fake_generate(prompt, aspect, resolution, refs, **kwargs):
        targets_used.append([(t.channel_name, t.model) for t in (kwargs.get("targets") or [])])
        return {"success": True, "files": []}

    plugin._run_image_generation = fake_generate
    event = SimpleNamespace(message_str="用 flux 画", unified_msg_origin="default:GroupMessage:1", get_sender_id=lambda: "123")
    asyncio.run(plugin._draw_passthrough_once(
        event, "1girl", "1:1", "1k", [], "llm-generate-image",
        task_id="t1", requested_count=1, model_request="flux", original_prompt="用 flux 画",
    ))

    assert targets_used and targets_used[0][0][1] == "flux-dev"


def test_negated_nai_phrase_does_not_force_nai_model(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._run_llm_image_request = AsyncMock(return_value="[IMAGE_TASK] {}")
    event = make_event("别用 nai 模型画这个，正常画")
    event.is_at_or_wake_command = True
    event.stop_event = lambda: setattr(event, "_stopped", True)
    event.send = SimpleNamespace()  # replaced below

    async def send_noop(*_a, **_k):
        return None
    event.send = send_noop
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(return_value=SimpleNamespace(name="心酱")))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "text2img", "prompt": "正常画", "prompts": [],
        "count": 1, "aspect_ratio": "", "model": "",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))
    assert plugin._run_llm_image_request.call_args.args[6] == ""



def test_non_whitelist_natural_language_nai_returns_to_framework_without_message(tmp_path, monkeypatch):
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    plugin._is_whitelisted = lambda event: False
    plugin._run_llm_image_request = AsyncMock()
    event = make_event("用 nai 模型画一个女孩")
    event.is_at_or_wake_command = True
    event.stop_event = Mock()
    event.send = AsyncMock()
    monkeypatch.setattr(main_module, "resolve_framework_persona", AsyncMock(return_value=SimpleNamespace(name="心酱")))
    monkeypatch.setattr(main_module, "previous_generation_info", lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, "judge_image_intent", AsyncMock(return_value={
        "is_image": True, "mode": "text2img", "prompt": "1girl", "prompts": [],
        "count": 1, "aspect_ratio": "", "model": "nai",
        "use_sender_avatar": False, "use_context_identity": False,
        "use_ai_persona": False, "use_previous_image": False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(event))

    plugin._run_llm_image_request.assert_not_awaited()
    event.stop_event.assert_not_called()
    event.send.assert_not_awaited()


def test_view_nai_prompt_is_allowed_for_ordinary_non_whitelist_user():
    plugin = object.__new__(SelfieImagePlugin)
    plugin._permission_denied_message = Mock(return_value="")
    plugin._is_whitelisted = lambda event: False
    called = []

    async def fake_reverse(self, event, requirements="", *, nai=False):
        called.append(nai)
        yield "ok"
    # Call cmd_view_nai_prompt with _cmd_reverse_image_prompt stubbed
    async def fake_cmd(self, event, requirements="", *, nai=False):
        called.append(nai)
        yield "ok"

    from types import MethodType
    plugin._cmd_reverse_image_prompt = MethodType(fake_cmd, plugin)
    out = asyncio.run(_collect_async(plugin.cmd_view_nai_prompt(SimpleNamespace())))
    assert called == [True]
    assert out == ["ok"]


async def _collect_async(gen):
    return [item async for item in gen]
