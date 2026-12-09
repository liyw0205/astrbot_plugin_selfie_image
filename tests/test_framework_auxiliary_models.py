"""Framework model selection across auxiliary features and Web adapters."""

import asyncio
import json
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


def test_restored_auxiliary_channels_are_included_in_configuration_preflight():
    report = preflight_config_channels({"audit_channels": [{
        "name": "legacy", "enabled_models": ["old-model"], "base_url": "invalid",
    }]})
    assert report["ok"] is False
    assert len(report["audit_channels"]) == 1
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


@pytest.fixture(params=["chat/vision", ""], ids=["selected", "current"])
def reverse_model(request):
    host = plugin()
    host.config.image_reverse_prompt_model = request.param
    host._chat_via_framework_provider = AsyncMock()
    caller = host._chat_via_framework_provider if request.param else host._call_text_llm
    return host, caller


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_prompt_first_success_uses_one_60_second_call(reverse_model, monkeypatch, nai):
    host, caller = reverse_model
    caller.return_value = json.dumps({"prompt": "1girl, white shirt", "negative_prompt": "lowres"})
    wait_for = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    reverse = host._reverse_nai_image_prompt_with_llm if nai else host._reverse_image_prompt_with_llm

    result = asyncio.run(reverse(object(), b"image-bytes"))

    assert result["prompt"] == "1girl, white shirt"
    caller.assert_awaited_once()
    assert caller.await_args.kwargs["images"] == [b"image-bytes"]
    assert [call.kwargs["timeout"] for call in wait_for.await_args_list] == [60]
    if not host.config.image_reverse_prompt_model:
        assert caller.await_args.kwargs["timeout"] == 60


@pytest.mark.parametrize("nai", [False, True])
@pytest.mark.parametrize(
    "failure", [RuntimeError("provider failed"), "", "```\n\n```", '{"prompt":""}'],
    ids=["request-error", "empty", "empty-fence", "invalid-prompt"],
)
def test_reverse_prompt_does_not_retry_call_or_invalid_response(reverse_model, monkeypatch, nai, failure):
    host, caller = reverse_model
    caller.side_effect = [failure, json.dumps({"prompt": "1girl, white shirt", "negative_prompt": "lowres"})]
    wait_for = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    reverse = host._reverse_nai_image_prompt_with_llm if nai else host._reverse_image_prompt_with_llm

    with pytest.raises((RuntimeError, ValueError)):
        asyncio.run(reverse(object(), b"image-bytes"))

    caller.assert_awaited_once()
    assert [call.kwargs["timeout"] for call in wait_for.await_args_list] == [60]
    if not host.config.image_reverse_prompt_model:
        assert caller.await_args.kwargs["timeout"] == 60


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_prompt_raises_first_failure_without_another_call(reverse_model, nai):
    host, caller = reverse_model
    first_error = RuntimeError("first provider failure")
    caller.side_effect = [first_error, RuntimeError("must not reach second call")]
    reverse = host._reverse_nai_image_prompt_with_llm if nai else host._reverse_image_prompt_with_llm

    with pytest.raises(RuntimeError, match="^first provider failure$") as caught:
        asyncio.run(reverse(object(), b"image-bytes"))

    assert caught.value is first_error
    caller.assert_awaited_once()
    assert [call.args[0]["success"] for call in host._record_auxiliary_health.await_args_list] == [False]


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_prompt_timeout_cancels_the_only_request(reverse_model, monkeypatch, nai):
    host, caller = reverse_model
    configured_timeouts = []
    cancelled = []
    real_wait_for = asyncio.wait_for

    async def short_wait_for(awaitable, *, timeout):
        configured_timeouts.append(timeout)
        return await real_wait_for(awaitable, timeout=0.01)

    async def respond(*_args, **_kwargs):
        attempt = caller.await_count
        assert len(cancelled) == attempt - 1
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.append(attempt)
            raise

    caller.side_effect = respond
    monkeypatch.setattr(asyncio, "wait_for", short_wait_for)
    reverse = host._reverse_nai_image_prompt_with_llm if nai else host._reverse_image_prompt_with_llm

    with pytest.raises(RuntimeError, match=r"^框架模型调用超时（60s）$"):
        asyncio.run(reverse(object(), b"image-bytes"))
    assert cancelled == [1]
    caller.assert_awaited_once()
    assert configured_timeouts == [60]
    assert [call.args[0]["success"] for call in host._record_auxiliary_health.await_args_list] == [False]


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_prompt_does_not_retry_cancellation(reverse_model, nai):
    host, caller = reverse_model
    caller.side_effect = asyncio.CancelledError()
    reverse = host._reverse_nai_image_prompt_with_llm if nai else host._reverse_image_prompt_with_llm

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(reverse(object(), b"image-bytes"))

    caller.assert_awaited_once()
    host._record_auxiliary_health.assert_not_awaited()


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_prompt_missing_event_does_not_call_a_model(reverse_model, nai):
    host, caller = reverse_model
    reverse = host._reverse_nai_image_prompt_with_llm if nai else host._reverse_image_prompt_with_llm

    with pytest.raises(RuntimeError, match="当前会话不可用"):
        asyncio.run(reverse(None, b"image-bytes"))

    caller.assert_not_awaited()
    host._record_auxiliary_health.assert_not_awaited()


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_timeout_through_real_current_llm_is_bounded(monkeypatch, nai):
    host = plugin()
    del host._call_text_llm
    selected = provider()
    selected.text_chat = AsyncMock()
    host.context.get_using_provider_async = AsyncMock(return_value=selected)
    configured_timeouts = []
    cancelled = []
    real_wait_for = asyncio.wait_for

    async def short_wait_for(awaitable, *, timeout):
        configured_timeouts.append(timeout)
        return await real_wait_for(awaitable, timeout=0.01)

    async def respond(**_kwargs):
        attempt = selected.text_chat.await_count
        assert len(cancelled) == attempt - 1
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.append(attempt)
            raise

    selected.text_chat.side_effect = respond
    monkeypatch.setattr(asyncio, "wait_for", short_wait_for)
    reverse = host._reverse_nai_image_prompt_with_llm if nai else host._reverse_image_prompt_with_llm
    event = SimpleNamespace(unified_msg_origin="test:group:1")

    with pytest.raises(RuntimeError, match=r"^框架模型调用超时（60s）$"):
        asyncio.run(reverse(event, b"image-bytes"))
    assert cancelled == [1]
    assert configured_timeouts == [60, 60]
    selected.text_chat.assert_awaited_once()
    assert len(selected.text_chat.await_args.kwargs["image_urls"]) == 1
    host.context.llm_generate.assert_not_awaited()


def test_other_auxiliary_calls_keep_30_seconds_and_no_retry(reverse_model, monkeypatch):
    host, caller = reverse_model
    caller.side_effect = RuntimeError("provider failed")
    wait_for = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr(asyncio, "wait_for", wait_for)

    with pytest.raises(RuntimeError, match="provider failed"):
        asyncio.run(host._call_auxiliary_model(host.config.image_reverse_prompt_model, "request"))

    caller.assert_awaited_once()
    assert [call.kwargs["timeout"] for call in wait_for.await_args_list] == [30]
    if not host.config.image_reverse_prompt_model:
        assert caller.await_args.kwargs["timeout"] == 30


@pytest.mark.parametrize("nai", [False, True])
@pytest.mark.parametrize("text_only", [False, True])
def test_reverse_real_current_provider_error_does_not_make_fallback_request(nai, text_only):
    host = plugin()
    del host._call_text_llm
    selected = provider()
    selected.text_chat = AsyncMock(side_effect=RuntimeError("one provider request failed"))
    host.context.get_using_provider_async = AsyncMock(return_value=selected)
    host.context.llm_generate.return_value = SimpleNamespace(completion_text='{"prompt":"must not retry"}')
    event = SimpleNamespace(unified_msg_origin="test:group:1")

    with pytest.raises(RuntimeError, match="one provider request failed"):
        if text_only:
            asyncio.run(host._organize_text_prompt_with_llm(event, "white shirt", nai=nai))
        else:
            reverse = host._reverse_nai_image_prompt_with_llm if nai else host._reverse_image_prompt_with_llm
            asyncio.run(reverse(event, b"image-bytes"))

    selected.text_chat.assert_awaited_once()
    host.context.llm_generate.assert_not_awaited()
    assert ("image_urls" in selected.text_chat.await_args.kwargs) != text_only


def test_unrelated_current_model_calls_keep_provider_fallback():
    host = plugin()
    del host._call_text_llm
    selected = provider()
    selected.text_chat = AsyncMock(side_effect=RuntimeError("provider failed"))
    host.context.get_using_provider_async = AsyncMock(return_value=selected)
    host.context.llm_generate.return_value = SimpleNamespace(completion_text="fallback answer")
    assert asyncio.run(host._call_auxiliary_model("", "request")) == "fallback answer"
    selected.text_chat.assert_awaited_once()
    host.context.llm_generate.assert_awaited_once()


@pytest.mark.parametrize("nai", [False, True])
def test_text_organization_real_current_timeout_is_60_seconds_once(monkeypatch, nai):
    host = plugin()
    del host._call_text_llm
    host.config.image_reverse_prompt_model = "chat/vision"
    selected = provider()
    selected.text_chat = AsyncMock()
    host.context.get_using_provider_async = AsyncMock(return_value=selected)
    configured_timeouts = []
    cancelled = []
    real_wait_for = asyncio.wait_for

    async def short_wait_for(awaitable, *, timeout):
        configured_timeouts.append(timeout)
        return await real_wait_for(awaitable, timeout=0.01)

    async def respond(**_kwargs):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    selected.text_chat.side_effect = respond
    monkeypatch.setattr(asyncio, "wait_for", short_wait_for)
    event = SimpleNamespace(unified_msg_origin="test:group:1")
    with pytest.raises(RuntimeError, match=r"^框架模型调用超时（60s）$"):
        asyncio.run(host._organize_text_prompt_with_llm(event, "white shirt", nai=nai))
    assert configured_timeouts == [60, 60] and cancelled == [True]
    selected.text_chat.assert_awaited_once()
    assert "image_urls" not in selected.text_chat.await_args.kwargs
    host.context.llm_generate.assert_not_awaited()
