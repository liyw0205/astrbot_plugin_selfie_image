"""Framework model selection across auxiliary features and Web adapters."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig, preflight_config_channels
from astrbot_plugin_selfie_image.main import SelfieImagePlugin


def provider(provider_id="chat/vision", *, enabled=True):
    return SimpleNamespace(
        provider_config={"enable": enabled, "api_key": "never-expose-this"},
        meta=lambda: SimpleNamespace(id=provider_id, model="vision-model"),
    )


def plugin():
    host = object.__new__(SelfieImagePlugin)
    host.config = AICatConfig.from_dict({"image": {
        "enable_prompt_audit": True, "enable_output_audit": True,
        "enable_image_prompt_en": True,
    }})
    host.context = SimpleNamespace(
        get_all_providers=lambda: [provider()],
        get_provider_by_id=lambda value: provider() if value == "chat/vision" else None,
        llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text="description")),
    )
    host._call_text_llm = AsyncMock(return_value="current model")
    host._validate_prompt = lambda *_a: ""
    host._is_audit_exempt = lambda *_a: False
    host._record_auxiliary_health = AsyncMock()
    return host


def test_model_list_only_exposes_enabled_provider_metadata():
    host = plugin()
    host.context.get_all_providers = lambda: [
        provider(), provider("disabled", enabled=False), SimpleNamespace(), provider(),
    ]
    assert host.list_framework_models_for_web() == [{"id": "chat/vision", "model": "vision-model"}]


def test_retired_auxiliary_channels_do_not_block_configuration_preflight():
    report = preflight_config_channels({"audit_channels": [{
        "name": "legacy", "enabled_models": ["old-model"], "base_url": "invalid",
    }]})
    assert report["ok"] is True
    assert report["audit_channels"] == []
    assert report["config"]["audit_channels"][0]["name"] == "legacy"


@pytest.mark.parametrize("feature", ["prompt_audit", "output_audit", "ocr", "reverse_prompt", "prompt_en"])
def test_each_auxiliary_feature_calls_the_selected_framework_model(tmp_path, feature):
    host = plugin()
    setattr(host.config, f"image_{feature}_model", "chat/vision")
    response = '{"allow":true,"percentage":0}' if "audit" in feature else '{"ok":true,"en":"a portrait"}' if feature == "prompt_en" else "description"
    host.context.llm_generate.return_value = SimpleNamespace(completion_text=response)
    event = object()
    image = b"image-bytes"
    if feature == "prompt_audit":
        result = asyncio.run(host._audit_prompt("portrait", event=event))
        assert result[0] is True
    elif feature == "output_audit":
        path = tmp_path / "image.png"
        path.write_bytes(image)
        assert asyncio.run(host._audit_output_images([str(path)], event=event))[0] is True
    elif feature == "ocr":
        assert asyncio.run(host._describe_reference_images_for_generation(None, [image]))[0] == "description"
    elif feature == "reverse_prompt":
        assert asyncio.run(host._reverse_image_prompt_with_llm(event, image)) == "description"
    else:
        assert asyncio.run(host._translate_prompt_to_english("人像", event=None))[0] == "a portrait"
    call = host.context.llm_generate.await_args.kwargs
    assert call["chat_provider_id"] == "chat/vision"
    assert call["system_prompt"] == ""
    if feature in {"output_audit", "ocr", "reverse_prompt"}:
        assert len(call["image_urls"]) == 1
        assert call["image_urls"][0].startswith("data:image/")
    else:
        assert "image_urls" not in call
    host._call_text_llm.assert_not_awaited()


def test_empty_translation_selection_uses_current_model_instead_of_legacy_audit_channel():
    host = plugin()
    host.config = AICatConfig.from_dict({
        "image": {"enable_image_prompt_en": True, "prompt_audit_model": "legacy/audit"},
        "audit_channels": [{"name": "legacy", "enabled_models": ["audit"], "api_key": "old-secret"}],
    })
    host._call_text_llm.return_value = '{"ok":true,"en":"a portrait"}'
    assert asyncio.run(host._translate_prompt_to_english("人像"))[0] == "a portrait"
    host._call_text_llm.assert_awaited_once()
    host.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize("unavailable", ["missing", "disabled", "failed", "empty"])
def test_explicit_selection_never_falls_back_to_another_model(unavailable):
    host = plugin()
    if unavailable == "missing":
        host.context.get_provider_by_id = lambda _value: None
    elif unavailable == "disabled":
        host.context.get_provider_by_id = lambda _value: provider(enabled=False)
    elif unavailable == "failed":
        host.context.llm_generate.side_effect = RuntimeError("provider failed")
    else:
        host.context.llm_generate.return_value = SimpleNamespace(completion_text="")
    with pytest.raises(RuntimeError):
        asyncio.run(host._call_auxiliary_model("chat/vision", "request"))
    host._call_text_llm.assert_not_awaited()
    assert host._record_auxiliary_health.await_args.kwargs["media_type"] == "auxiliary"
    assert host._record_auxiliary_health.await_args.args[0]["success"] is False


def test_older_framework_uses_selected_provider_directly():
    host = plugin()
    selected = provider()
    selected.text_chat = AsyncMock(return_value=SimpleNamespace(completion_text="answer"))
    del host.context.llm_generate
    host.context.get_provider_by_id = lambda _value: selected
    assert asyncio.run(host._call_auxiliary_model("chat/vision", "request")) == "answer"
    selected.text_chat.assert_awaited_once()


@pytest.mark.parametrize("feature", ["prompt_audit", "output_audit", "prompt_en"])
def test_unavailable_model_preserves_audit_and_translation_failure_policies(tmp_path, feature):
    host = plugin()
    setattr(host.config, f"image_{feature}_model", "missing/provider")
    if feature == "prompt_en":
        text, meta = asyncio.run(host._translate_prompt_to_english("人像"))
        assert text == "人像"
        assert meta["applied"] is False
        assert "不可用" in meta["error"]
    else:
        if feature == "output_audit":
            path = tmp_path / "output.png"
            path.write_bytes(b"image")
            result = asyncio.run(host._audit_output_images([str(path)]))
        else:
            result = asyncio.run(host._audit_prompt("portrait"))
        assert result[0] is False
        assert "不可用" in result[1]
    host._call_text_llm.assert_not_awaited()


def test_current_model_prefers_async_framework_provider_api():
    host = plugin()
    del host._call_text_llm
    selected = provider()
    selected.text_chat = AsyncMock(return_value=SimpleNamespace(completion_text="current answer"))
    host.context.get_using_provider_async = AsyncMock(return_value=selected)
    host.context.get_using_provider = Mock(side_effect=AssertionError("deprecated getter"))
    event = SimpleNamespace(unified_msg_origin="test:group:1")
    assert asyncio.run(host._call_auxiliary_model("", "request", event=event)) == "current answer"
    host.context.get_using_provider_async.assert_awaited_once_with(umo="test:group:1")
    host.context.get_using_provider.assert_not_called()
