"""Regression coverage for merged-forward support across prompt/image commands."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.nai import commands as nai_commands
from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager


def _json_card(resid="resid-merge-1"):
    card = {
        "app": "com.tencent.multimsg",
        "meta": {"detail": {"resid": resid, "source": "群聊的聊天记录", "summary": "查看2条转发消息"}},
    }
    return {"type": "json", "data": {"data": json.dumps(card, ensure_ascii=False)}}


def _node(*parts):
    return {"type": "node", "data": {"content": list(parts)}}


def _text(value):
    return {"type": "text", "data": {"text": value}}


def _image(url):
    return {"type": "image", "data": {"url": url, "file": url.rsplit("/", 1)[-1]}}


def _make_event(command_text, forward_nodes, *, json_card=True):
    if json_card:
        quote_chain = [_json_card()]
    else:
        quote_chain = [{"type": "forward", "data": {"id": "fw-merge-1"}}]
    quote_seg = {
        "type": "reply", "id": "1001", "chain": quote_chain,
        "data": {"id": "1001", "content": quote_chain},
    }
    bot = SimpleNamespace(call_action=AsyncMock(return_value={
        "status": "ok", "retcode": 0, "data": {"messages": forward_nodes},
    }))
    return SimpleNamespace(
        message_str=command_text,
        message_obj=SimpleNamespace(message=[quote_seg], raw_message={"self_id": 2132965351, "message": [{"type": "reply", "data": {"id": "1001"}}]}),
        bot=bot,
        unified_msg_origin="default:GroupMessage:709223435",
        plain_result=lambda v: v,
        get_sender_id=lambda: "2650115317",
        stop_event=lambda: None,
    )


def _text_plugin(tmp_path, monkeypatch):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.data_dir = str(tmp_path)
    plugin.config = AICatConfig.from_dict({})
    plugin._permission_denied_message = Mock(return_value="")
    plugin._claim_media_command_event = Mock()
    plugin._reverse_prompt_rows = Mock(return_value=[])
    plugin._organize_text_prompt_with_llm = AsyncMock(return_value={"prompt": "organized tag"})
    plugin._save_reverse_prompt = Mock(return_value={"image_code": "ABC123", "prompt": "organized tag"})
    plugin._reverse_image_prompt_with_llm = AsyncMock(return_value={"prompt": "vision prompt"})
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
    return plugin


@pytest.mark.parametrize("cmd_name,nai", [
    ("cmd_reverse_image_prompt", False), ("cmd_view_nai_prompt", True),
])
@pytest.mark.parametrize("json_card", [True, False])
def test_prompt_view_commands_read_forward_json_card_and_forward(tmp_path, monkeypatch, cmd_name, nai, json_card):
    plugin = _text_plugin(tmp_path, monkeypatch)
    nodes = [_node(_text("1girl, red dress, cherry blossoms"))]
    event = _make_event("", nodes, json_card=json_card)

    # Prevent real network download / reverse prompt metadata reading
    async def collect_refs(event, **kwargs):
        extra = kwargs.get("extra_sources") or []
        return ([ImageReference(data=b"img", source_url=extra[0])] if extra else []), len(extra), 0
    plugin._event_reference_images_with_stats = collect_refs
    from astrbot_plugin_selfie_image.generation import reverse_material_service as rms
    monkeypatch.setattr(rms, "read_nai_prompt_from_references", lambda refs: (b"img", {}))
    monkeypatch.setattr(rms, "fetch_image_source", AsyncMock(return_value=(b"img", "image/png")))
    monkeypatch.setattr("astrbot_plugin_selfie_image.main.fetch_image_source", AsyncMock(return_value=(b"img", "image/png")))

    # Pure text forward without image uses text organizer
    async def run():
        return [r async for r in getattr(plugin, cmd_name)(event)]
    results = asyncio.run(run())

    assert plugin._organize_text_prompt_with_llm.await_count == 1
    source_arg = plugin._organize_text_prompt_with_llm.await_args.args[1]
    assert "1girl, red dress, cherry blossoms" in source_arg
    assert not any("没有可读取" in str(r) or "请输入" in str(r) for r in results)


@pytest.mark.parametrize("command_name,v5_only", [("cmd_nai", False), ("cmd_nai5", True)])
def test_nai_and_nai5_commands_use_forward_text(tmp_path, monkeypatch, command_name, v5_only):
    models = ["nai5", "nai4.5"] if v5_only else ["nai4.5"]
    config = AICatConfig.from_dict({"image_channels": [{
        "name": "n", "provider_type": "novelai", "api_key": "k", "base_url": "https://n.test/v1",
        "enabled_models": models,
    }]})
    plugin = object.__new__(SelfieImagePlugin)
    plugin.data_dir = str(tmp_path)
    plugin.config = config
    plugin.nai_artist_presets = NaiArtistPresetManager(str(tmp_path))
    plugin._session_model_lock = __import__("threading").RLock()
    plugin._claim_media_command_event = Mock()
    plugin._is_whitelisted = lambda _e: True
    plugin._quota_error_message = Mock(return_value="")
    plugin._rate_limit_error_message = Mock(return_value="")
    plugin._session_key = lambda e: e.unified_msg_origin
    plugin._set_web_image_task = Mock()
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
    plugin._call_text_llm = AsyncMock(return_value='{"prompt":"tag"}')
    plugin._run_image_generation = AsyncMock(return_value={"success": True, "files": []})
    monkeypatch.setattr(nai_commands.prompt_pack, "require_or_start", lambda *_a: True)
    captured = {}

    def start(_ev, **kw):
        captured.update(kw)
        return {"id": "t"}
    plugin.start_command_image_task = start

    nodes = [_node(_text("1girl, solo, twintails, cherry blossoms"))]
    event = _make_event("nai", nodes, json_card=True)
    results = asyncio.run(_collect(getattr(plugin, command_name)(event)))

    assert results and "请输入提示词" not in results[0]
    assert "twintails" in captured["summary"]["user_prompt"]


async def _collect(gen):
    return [item async for item in gen]


def test_raw_text_to_image_uses_forward_text(tmp_path):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.data_dir = str(tmp_path)
    plugin.config = AICatConfig.from_dict({})
    plugin._claim_media_command_event = Mock()
    plugin._quota_error_message = Mock(return_value="")
    plugin._rate_limit_error_message = Mock(return_value="")
    plugin._extract_command_count = lambda text, **kw: (text, 1)
    plugin._render_command_template = lambda text: (text, {}, False, "")
    plugin._expand_dynamic_preset_variants = Mock(return_value=([], "", "", ""))
    plugin._expand_user_text_with_preset = lambda text: (text, "1:1", "1K", "")
    plugin.render_creative_prompt = lambda text, _ctx: {"prompt": text}
    plugin._build_contextual_progress_text = AsyncMock(return_value="生成中")
    captured = {}

    start_task = AsyncMock(return_value=None)
    import astrbot_plugin_selfie_image.generation.image_command_service as ics
    original_start = ics.start_command_task_async
    ics.start_command_task_async = start_task
    try:
        nodes = [_node(_text("1girl, cat ears, school uniform"))]
        event = _make_event("文生图", nodes, json_card=True)
        results = asyncio.run(_collect(plugin.cmd_raw_text_to_image(event)))
    finally:
        ics.start_command_task_async = original_start
    captured.update(start_task.await_args.kwargs)
    assert captured.get("summary", {}).get("original_prompt") == "1girl, cat ears, school uniform"


def test_raw_image_to_image_uses_forward_images_and_text(tmp_path):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.data_dir = str(tmp_path)
    plugin.config = AICatConfig.from_dict({})
    plugin._claim_media_command_event = Mock()
    plugin._quota_error_message = Mock(return_value="")
    plugin._rate_limit_error_message = Mock(return_value="")
    plugin._extract_command_count = lambda text, **kw: (text, 1)
    plugin._render_command_template = lambda text: (text, {}, False, "")
    plugin._expand_dynamic_preset_variants = Mock(return_value=([], "", "", ""))
    plugin._expand_user_text_with_preset = lambda text: (text, "1:1", "1K", "")
    plugin.render_creative_prompt = lambda text, _ctx: {"prompt": text}
    plugin._build_contextual_progress_text = AsyncMock(return_value="生成中")

    # Simulate collector finding the forwarded image via forward_sources
    from astrbot_plugin_selfie_image.generation.forward_materials import cached_forward_materials, forward_image_sources
    async def collect_refs(ev, **kw):
        material = cached_forward_materials(ev)
        sources = forward_image_sources(material)
        return ([ImageReference(data=b"img", source_url=s) for s in sources], len(sources), 0) if sources else ([], 0, 0)
    plugin._event_reference_images_with_stats = collect_refs

    captured = {}
    start_task = AsyncMock(return_value=None)
    import astrbot_plugin_selfie_image.generation.image_command_service as ics
    original_start = ics.start_command_task_async
    ics.start_command_task_async = start_task
    try:
        nodes = [
            _node(_text("把这张图改成赛博朋克风格")),
            _node(_image("https://example.invalid/pic1.png")),
        ]
        event = _make_event("图生图", nodes, json_card=False)
        results = asyncio.run(_collect(plugin.cmd_raw_image_to_image(event)))
    finally:
        ics.start_command_task_async = original_start
    captured.update(start_task.await_args.kwargs)
    assert captured.get("summary", {}).get("original_prompt") == "把这张图改成赛博朋克风格"
    assert captured.get("summary", {}).get("reference_image_count") == 1


def test_network_story_forward_generates_multiple_scenes_without_stickers(tmp_path, monkeypatch):
    """Reproduce group 885883955: story forward mixed with chat stickers."""
    import astrbot_plugin_selfie_image.main as main_module
    from tests.test_auto_image_routing import make_plugin

    plugin = make_plugin(tmp_path)
    plugin.config.image_enable_llm_tool = True
    captured = {}

    async def fake_run(event, *args, **kwargs):
        from astrbot_plugin_selfie_image.generation.auto_image_router import AutoImageRouter
        captured['args'] = args
        captured['kwargs'] = kwargs
        refs, err = await AutoImageRouter(plugin).references(
            event, kwargs.get('prompt') or args[0], kwargs['route_override'],
        )
        captured['refs'] = refs
        captured['ref_err'] = err
        return '[IMAGE_TASK] {"accepted": true, "status": "queued"}'
    plugin._run_llm_image_request = fake_run

    class Reply:
        type = 'reply'
        def __init__(self, cid, chain):
            self.id, self.chain, self.message, self.message_str = cid, chain, chain, ''

    class Fwd:
        type = 'forward'
        def __init__(self, fid):
            self.id, self.data, self.content = fid, {'id': fid}, None

    ev = SimpleNamespace(
        message_str='给里面两件事生成两个动漫情景图',
        message_obj=SimpleNamespace(
            message=[Reply('1086055134', [Fwd('7722771796246389764')])],
            raw_message={'self_id': 2132965351, 'message': [{'type': 'reply', 'data': {'id': '1086055134'}}]},
        ),
        unified_msg_origin='default:GroupMessage:885883955',
        is_at_or_wake_command=True, send=AsyncMock(), stop_event=lambda: None,
    )
    ev.bot = SimpleNamespace(call_action=AsyncMock(return_value={
        'status': 'ok', 'retcode': 0,
        'data': {'messages': [
            {'sender': {'user_id': 1}, 'message': [
                {'type': 'image', 'data': {'file': 'sticker_hash.gif', 'url': 'https://multimedia.nt.qq.com.cn/x.gif'}},
            ]},
            {'sender': {'user_id': 1}, 'message': [{'type': 'text', 'data': {'text': '故事一：急诊抢救室实习'}}]},
            {'sender': {'user_id': 1}, 'message': [{'type': 'text', 'data': {'text': '故事二：另一件事'}}]},
        ]},
    }))
    monkeypatch.setattr(main_module, 'resolve_framework_persona', AsyncMock(return_value=SimpleNamespace(name='心酱+个人版')))
    monkeypatch.setattr(main_module, 'previous_generation_info', lambda *_a, **_k: None)
    monkeypatch.setattr(main_module, 'judge_image_intent', AsyncMock(return_value={
        'is_image': True, 'mode': 'text2img',
        'prompt': '情景1提示词',
        'prompts': ['情景1提示词：走廊抱女儿', '情景2提示词：第二个故事画面'],
        'count': 2, 'aspect_ratio': '',
        'use_sender_avatar': False, 'use_context_identity': False,
        'use_ai_persona': False, 'use_previous_image': False,
    }))

    asyncio.run(plugin.gate_llm_image_intent(ev))

    assert captured['ref_err'] == ''
    assert captured['refs'] == []
    assert captured['args'][1] == 2
    assert captured['kwargs']['prompt_variants'] == ['情景1提示词：走廊抱女儿', '情景2提示词：第二个故事画面']
