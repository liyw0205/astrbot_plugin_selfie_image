"""Regression: quoting a pure-text prompt and replying 'nai' must stay text-to-image."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.nai import commands as nai_commands
from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager
from astrbot_plugin_selfie_image.features.reference_collector import ReferenceCollector, extract_structured_image_sources


QUOTED_TEXT = (
    "这张画面挺干净的，能拆成这一串：\n\n"
    "`1girl, solo, silver hair, very long hair, blue eyes, wide-brimmed hat, blue background, floating hair`\n\n"
    "想保住那种蓝白对比和飘起来的头发，`wide-brimmed hat, blue background, floating hair, wind` 这几个别删。"
)


class Plain:
    type = "plain"
    def __init__(self, text): self.text = text


class At:
    type = "at"
    def __init__(self, qq, name="心酱"): self.qq = qq; self.name = name


class Reply:
    type = "reply"
    def __init__(self, rid, text):
        self.id = rid
        self.chain = [Plain(text)]
        self.message = self.chain
        self.message_str = text


def _make_event():
    reply = Reply("154581050", QUOTED_TEXT)
    at = At(2132965351)
    raw = {
        "self_id": 2132965351,
        "message": [
            {"type": "reply", "data": {"id": "154581050"}},
            {"type": "at", "data": {"qq": "2132965351"}},
            {"type": "text", "data": {"text": " nai"}},
        ],
    }
    return SimpleNamespace(
        message_str="nai",
        message_obj=SimpleNamespace(message=[reply, at, Plain(" nai")], quote=None, raw_message=raw, self_id=2132965351),
        raw_message=raw,
        unified_msg_origin="default:GroupMessage:2650115317_709223435",
        get_sender_id=lambda: "2650115317",
        get_group_id=lambda: "709223435",
        plain_result=lambda v: v,
    )


def test_structured_buckets_have_no_forward_or_extra_from_text_reply():
    event = _make_event()
    buckets = extract_structured_image_sources(event, include_at_avatar=True, allow_sender_avatar=True)
    print("buckets:", buckets)
    assert buckets.get("message") == []
    assert buckets.get("quote") == []
    assert buckets.get("forward") == []


def test_nai_command_with_pure_text_quote_does_not_collect_context_images(tmp_path, monkeypatch):
    """End-to-end seam: run _handle_nai_command and inspect what it passes as reference images."""
    monkeypatch.setattr(nai_commands.prompt_pack, "require_or_start", lambda *_a: True)
    plugin = object.__new__(SelfieImagePlugin)
    plugin.data_dir = str(tmp_path)
    plugin.config = AICatConfig.from_dict({"image_channels": [{
        "name": "n", "provider_type": "novelai", "api_key": "k", "base_url": "https://n.test/v1",
        "enabled_models": ["nai-diffusion-4-5-full"],
    }]})
    plugin.nai_artist_presets = NaiArtistPresetManager(str(tmp_path))
    plugin._session_model_lock = __import__("threading").RLock()
    plugin._claim_media_command_event = Mock()
    plugin._is_whitelisted = lambda _e: True
    plugin._quota_error_message = Mock(return_value="")
    plugin._rate_limit_error_message = Mock(return_value="")
    plugin._session_key = lambda e: e.unified_msg_origin
    plugin._set_web_image_task = Mock()

    # Simulate real collector seeing context sources (a previous image in chat)
    context_url = "https://example.invalid/previous-image.png"

    async def recent_context_sources(*_a, **_k):
        return [context_url]
    plugin._recent_context_image_sources_async = recent_context_sources
    plugin._looks_like_context_image_reference = lambda text: __import__("astrbot_plugin_selfie_image.features.context_routing", fromlist=["looks_like_context_image_reference"]).looks_like_context_image_reference(text)
    plugin._looks_like_edit_bot_result_followup = lambda _t: False
    plugin._looks_like_clothes_followup = lambda _t: False
    plugin._bot_account_ids = lambda _e: ["2132965351"]
    plugin._reference_client_session = lambda: __import__("contextlib").nullcontext(None)
    plugin._remember_reference_failure_reason = lambda *_a: None
    plugin._remember_reference_selection = Mock()
    plugin._call_text_llm = AsyncMock(return_value='{"prompt":"1girl, silver hair"}')
    plugin._run_image_generation = AsyncMock(return_value={"success": True, "files": []})

    # Make download fail so we see source_count / failure, or intercept download to record sources
    import astrbot_plugin_selfie_image.features.reference_collector as rc
    real_download = rc.download_sources_as_references
    seen_sources = []
    async def spy_download(sources, session, **kwargs):
        seen_sources.extend(sources)
        return [], len(sources)
    monkeypatch.setattr(rc, "download_sources_as_references", spy_download)

    captured = {}
    plugin.start_command_image_task = lambda _ev, **kw: captured.update(kw)
    plugin._run_counted_generation_shots = AsyncMock(return_value=[])

    event = _make_event()
    results = asyncio.run(_run_async(plugin.cmd_nai(event)))

    print("seen_sources:", seen_sources)
    print("results:", results)
    assert seen_sources == [], f"Expected NO reference images for pure-text quoted nai, got {seen_sources}"


async def _run_async(gen):
    out = []
    async for item in gen:
        out.append(item)
    return out



def test_nai_pure_text_prompt_explicit_reference_keeps_reference_allowed():
    from astrbot_plugin_selfie_image.nai.commands import _nai_allows_reference_images

    # Explicit "参考上一张" allows context reference images
    assert _nai_allows_reference_images(_make_event(), "参考上一张图改成银发") is True
    # Pure prompt text mentioning "这张" / "别删" (as in quoted bot commentary) does NOT
    assert _nai_allows_reference_images(_make_event(), QUOTED_TEXT) is False
    # Bare "/nai" without prompt still collects attached/quoted/context reference as before
    assert _nai_allows_reference_images(_make_event(), "") is True


def test_nai_attached_image_with_prompt_still_uses_reference(tmp_path, monkeypatch):
    from astrbot_plugin_selfie_image.nai.commands import _nai_allows_reference_images
    event = _make_event()
    event.message_obj.message.append({"type": "image", "data": {"url": "https://cdn.example/ref.png"}})
    assert _nai_allows_reference_images(event, "1girl, silver hair") is True
