"""Separate NAI pools preserve negative prompts and ordered character captions."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageGenerateRequest, ImageGenerateResult, NovelAIImageAdapter
from astrbot_plugin_selfie_image.core.prompt_data import PromptDataError
from astrbot_plugin_selfie_image.core.utils import compact_generation_record, is_image_generation_command
from astrbot_plugin_selfie_image.generation import image_workflow
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.nai import random_prompts as pools
from astrbot_plugin_selfie_image.nai import commands
from astrbot_plugin_selfie_image.tasks.task_views import format_task_list_text


def event(text):
    return SimpleNamespace(message_str=text, unified_msg_origin='test:group:1',
        message_obj=SimpleNamespace(message=[], quote=SimpleNamespace(message=[])),
        get_sender_id=lambda: '12345678', plain_result=lambda text: text)


def plugin():
    p = object.__new__(SelfieImagePlugin)
    p.config = AICatConfig.from_dict({'image': {'resolution': '8K'}, 'image_channels': [{
        'name': 'relay', 'provider_type': 'openai', 'api_key': 'test',
        'base_url': 'https://relay.test/v1', 'enabled_models': ['gpt-image-2', 'nai4.5', 'nai5'],
    }]})
    p._is_whitelisted = Mock(return_value=True)
    p._permission_denied_message = Mock(return_value='')
    p._quota_error_message = Mock(return_value='')
    p._rate_limit_error_message = Mock(return_value='')
    p._claim_media_command_event = Mock()
    p._build_contextual_progress_text = AsyncMock(return_value='progress')
    p._event_reference_images_with_stats = AsyncMock(side_effect=AssertionError('no references'))
    p._call_text_llm = AsyncMock(side_effect=AssertionError('no LLM'))
    p._run_image_generation = AsyncMock(return_value={'success': True, 'files': []})
    p.start_command_image_task = Mock(return_value={'task_id': 'test'})

    async def run_counted(**kwargs):
        return [await kwargs['run_one'](index) for index in range(kwargs['total'])]

    p._run_counted_generation_shots = AsyncMock(side_effect=run_counted)
    return p


async def consume(generator):
    return [value async for value in generator]


@pytest.mark.parametrize('model', ['nai4.5', 'nai5'])
def test_pool_is_distinct_and_lazy_cached(model):
    items = pools.load_random_nai_prompts(model)
    assert len(items) == (2000 if model == 'nai4.5' else 1309)
    assert pools.load_random_nai_prompts(model) is items
    assert len({item.id for item in items}) == len(items)
    assert all(item.model == model and item.positive for item in items)
    payloads = [json.loads((pools.DATA_PATH / file).read_text()) for file in pools.MODEL_FILES[model]]
    assert sum(payload['count'] for payload in payloads) == len(items)
    rows = [row for payload in payloads for row in payload['items']]
    assert all('rating' not in row['source'] for row in rows)
    assert all(not {'images', 'original', 'note', 'per_image_prompts'} & row.keys() for row in rows)
    assert len({pools.prompt_key(item) for item in items}) == len(items)


def test_pools_do_not_overlap():
    first = {pools.prompt_key(item) for item in pools.load_random_nai_prompts('nai4.5')}
    second = {pools.prompt_key(item) for item in pools.load_random_nai_prompts('nai5')}
    assert not first & second


def test_nai_artist_and_reference_settings_follow_installed_pack(tmp_path):
    from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager
    from astrbot_plugin_selfie_image.nai import reference

    (tmp_path / "artist_presets.json").write_text(json.dumps({
        "version": 1,
        "default_artist": "",
        "quality_prompt": "pack quality",
        "translation_template": "",
        "presets": [{"name": "Pack Artist", "prompt": "artist:pack", "description": ""}],
    }), encoding="utf-8")
    (tmp_path / "reference.json").write_text(json.dumps({
        "version": 1,
        "resolve_template": "pack resolve template",
        "control_tags": ["pack-control"],
    }), encoding="utf-8")
    previous = pools._ACTIVE_PATH
    pools.configure_data_path(tmp_path)
    try:
        user_dir = tmp_path / "user"
        user_dir.mkdir()
        manager = NaiArtistPresetManager(str(user_dir))
        assert manager.find_artist("Pack Artist")[1] == "artist:pack"
        assert manager.settings["quality_prompt"] == "pack quality"
        assert reference._data_path() == tmp_path / "reference.json"
        assert json.loads(reference._data_path().read_text())["control_tags"] == ["pack-control"]
    finally:
        pools.configure_data_path(previous)


def test_nai_artist_manager_starts_without_pack_and_seeds_after_download(tmp_path):
    from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager

    empty = tmp_path / "pending"
    user_dir = tmp_path / "user"
    empty.mkdir()
    user_dir.mkdir()
    previous = pools._ACTIVE_PATH
    pools.configure_data_path(empty)
    try:
        manager = NaiArtistPresetManager(str(user_dir))
        assert manager.list_management() == []

        pack = tmp_path / "pack"
        pack.mkdir()
        (pack / "artist_presets.json").write_text(json.dumps({
            "version": 1, "default_artist": "", "quality_prompt": "",
            "translation_template": "",
            "presets": [{"name": "Downloaded Artist", "prompt": "artist:pack", "description": ""}],
        }), encoding="utf-8")
        pools.configure_data_path(pack)
        manager.load()

        assert manager.find_artist("Downloaded Artist")[1] == "artist:pack"
    finally:
        pools.configure_data_path(previous)


def test_loader_fails_closed_for_missing_or_bad_data(tmp_path, monkeypatch):
    monkeypatch.setattr(pools, 'DATA_PATH', tmp_path)
    pools.load_random_nai_prompts.cache_clear()
    try:
        with pytest.raises(PromptDataError):
            pools.load_random_nai_prompts('nai5')
        (tmp_path / 'random_nai5_1.json').write_text(json.dumps({'version': 1, 'model': 'nai5', 'count': 1,
            'items': [{'id': 'bad', 'source': {'rating': 'sensitive'}}]}))
        (tmp_path / 'random_nai5_2.json').write_text((tmp_path / 'random_nai5_1.json').read_text())
        with pytest.raises(PromptDataError):
            pools.load_random_nai_prompts('nai5')
    finally:
        pools.load_random_nai_prompts.cache_clear()


@pytest.mark.parametrize('handler,command,model', [
    ('cmd_random_nai_prompts', '随机nai提示词', 'nai4.5'),
    ('cmd_random_nai5_prompts', '随机nai5提示词', 'nai5'),
])
def test_prompt_commands_send_positive_negative_together_and_do_not_generate(monkeypatch, handler, command, model):
    p = plugin()
    item = replace(pools.load_random_nai_prompts(model)[0], title='test recipe', positive='1girl, 1.2::blue dress::',
        negative='bad anatomy', character_prompts=(pools.NaiCharacterPrompt('char1', 'blue hair', 'red hair'),))
    sample = Mock(return_value=(item,))
    monkeypatch.setattr(commands, 'sample_random_nai_prompts', sample)
    result = asyncio.run(consume(getattr(p, handler)(event('/' + command))))
    assert len(result) == 2
    assert 'test recipe' in result[0] and item.id not in result[0]
    assert '1.2::blue dress::' in result[1] and 'bad anatomy' in result[1]
    assert 'blue hair' in result[1] and 'red hair' in result[1]
    assert sample.call_args.args[:2] == (model, 1)
    p.start_command_image_task.assert_not_called()
    p._quota_error_message.assert_not_called()
    p._call_text_llm.assert_not_called()


@pytest.mark.parametrize('handler,command,model', [
    ('cmd_random_nai_image', '随机nai生图', 'nai4.5'),
    ('cmd_random_nai5_image', '随机nai5生图', 'nai5'),
])
def test_image_commands_freeze_items_and_preserve_nai_fields(monkeypatch, handler, command, model):
    p = plugin()
    p.config.image_nai_size = '1216x832'
    item = replace(pools.load_random_nai_prompts(model)[0], positive='1girl, 1.2::playstation 2 graphics::',
        negative='bad hands', character_prompts=(pools.NaiCharacterPrompt('char1', 'blue dress', 'red dress'),))
    sample = Mock(return_value=(item, replace(item, id='second', positive='1girl, garden')))
    monkeypatch.setattr(commands, 'sample_random_nai_prompts', sample)
    result = asyncio.run(consume(getattr(p, handler)(event('/' + command + ' 2 --res 4K --ar 2:3'))))
    assert result
    assert sample.call_args.args[:2] == (model, 2)
    task = p.start_command_image_task.call_args.kwargs
    assert task['source'] == ('command-random-nai5' if model == 'nai5' else 'command-random-nai')
    assert task['summary']['requested_count'] == 2
    assert task['summary']['generation_mode'] == 'text2img'
    assert task['summary']['reference_image_count'] == 0
    asyncio.run(task['runner']('task-id'))
    asyncio.run(task['runner']('task-id'))
    assert sample.call_count == 1
    calls = p._run_image_generation.call_args_list
    assert [call.args[0] for call in calls] == [item.positive, '1girl, garden'] * 2
    for call in calls:
        assert call.args[1:] == ('1216:832', '1216x832', [])
        assert [target.model for target in call.kwargs['targets']] == ['nai5' if model == 'nai5' else 'nai4.5']
        assert all(not target.extra['prompt_en_enabled'] for target in call.kwargs['targets'])
        assert call.kwargs['record_context']['negative_prompt'] == 'bad hands'
        assert call.kwargs['record_context']['nai_character_prompts'] == [{'label': 'char1', 'prompt': 'blue dress', 'negative': 'red dress'}]
    assert '/' + command in format_task_list_text([{'task_id': 'test', 'source': task['source'], 'status': 'queued', 'request_data': task['summary']}])
    p._event_reference_images_with_stats.assert_not_called()
    p._call_text_llm.assert_not_called()
    p._build_contextual_progress_text.assert_not_called()


@pytest.mark.parametrize('kind,error', [('quota', '额度不足'), ('rate', '请稍后')])
def test_random_nai_generation_honors_limits(kind, error):
    p = plugin()
    getattr(p, '_quota_error_message' if kind == 'quota' else '_rate_limit_error_message').return_value = error
    result = asyncio.run(consume(p.cmd_random_nai_image(event('/随机nai生图 2'))))
    assert result == [error]
    p.start_command_image_task.assert_not_called()


def test_generation_never_falls_back_to_wrong_nai_version():
    p = plugin()
    p.config = AICatConfig.from_dict({'image_channels': [{'name': 'v5', 'api_key': 'key', 'provider_type': 'novelai', 'enabled_models': ['nai5']}]})
    result = asyncio.run(consume(p.cmd_random_nai_image(event('/随机nai生图'))))
    assert len(result) == 1 and 'NAI 4.5' in result[0]
    p.start_command_image_task.assert_not_called()


@pytest.mark.parametrize('command,handler', [
    ('随机nai提示词', 'cmd_random_nai_prompts'), ('随机nai5提示词', 'cmd_random_nai5_prompts'),
    ('随机nai生图', 'cmd_random_nai_image'), ('随机nai5生图', 'cmd_random_nai5_image'),
])
def test_invalid_arguments_and_permission_do_not_submit_task(command, handler):
    p = plugin()
    result = asyncio.run(consume(getattr(p, handler)(event('/' + command + ' unknown'))))
    assert len(result) == 1 and '用法' in result[0]
    p._permission_denied_message.return_value = '没有权限'
    p._is_whitelisted.return_value = False
    p._claim_media_command_event.reset_mock()
    result = asyncio.run(consume(getattr(p, handler)(event('/' + command))))
    if handler in ('cmd_random_nai_image', 'cmd_random_nai5_image'):
        # Non-whitelisted generation commands silently yield to framework LLM chat.
        assert result == []
        p._claim_media_command_event.assert_not_called()
    else:
        assert len(result) == 1
    p.start_command_image_task.assert_not_called()


@pytest.mark.parametrize('model', ['nai4.5', 'nai5'])
def test_different_weights_and_character_orders_do_not_deduplicate(model):
    item = replace(pools.load_random_nai_prompts(model)[0], positive='1girl, 1.2::blue dress::', character_prompts=(
        pools.NaiCharacterPrompt('char1', 'blue hair', ''), pools.NaiCharacterPrompt('char2', 'red hair', ''),
    ))
    assert pools.prompt_key(item) != pools.prompt_key(replace(item, positive='1girl, 1.3::blue dress::'))
    assert pools.prompt_key(item) != pools.prompt_key(replace(item, character_prompts=item.character_prompts[::-1]))


@pytest.mark.parametrize('command', ['随机nai提示词', '随机nai5提示词', '随机nai生图', '随机nai5生图'])
def test_explicit_commands_never_trigger_natural_retry(command):
    for name in (command, command.replace('nai', 'NAI')):
        e = event('/' + name + ' 重新画')
        assert is_image_generation_command(e)
        p = plugin()
        p.tool_retry_last_generation = AsyncMock(side_effect=AssertionError('explicit command must not retry'))
        asyncio.run(p.route_natural_image_retry(e))
        p.tool_retry_last_generation.assert_not_called()


def test_v4_model_is_not_treated_as_v45_for_random_pool():
    p = plugin()
    p.config = AICatConfig.from_dict({'image_channels': [{'name': 'v4', 'api_key': 'key', 'provider_type': 'novelai', 'enabled_models': ['nai-diffusion-4-full']}]})
    result = asyncio.run(consume(p.cmd_random_nai_image(event('/随机nai生图'))))
    assert len(result) == 1 and 'NAI 4.5' in result[0]
    p.start_command_image_task.assert_not_called()


def test_prompt_limit_and_fallback_arguments(monkeypatch):
    p = plugin()
    item = pools.load_random_nai_prompts('nai5')[0]
    sample = Mock(return_value=(item,) * 5)
    monkeypatch.setattr(commands, 'sample_random_nai_prompts', sample)
    result = asyncio.run(consume(p.cmd_random_nai5_prompts(event(''), '-c', '10')))
    assert sample.call_args.args[:2] == ('nai5', 5)
    assert len(result) == 10


@pytest.mark.parametrize('v5', [False, True])
def test_random_image_limit_and_default_nai_size(monkeypatch, v5):
    p = plugin()
    p.config.image_max_batch_count = 3
    model = 'nai5' if v5 else 'nai4.5'
    items = pools.load_random_nai_prompts(model)[:3]
    sample = Mock(return_value=items)
    monkeypatch.setattr(commands, 'sample_random_nai_prompts', sample)
    handler = p.cmd_random_nai5_image if v5 else p.cmd_random_nai_image
    asyncio.run(consume(handler(event(''), '-c', '10')))
    assert sample.call_args.args[:2] == (model, 3)
    summary = p.start_command_image_task.call_args.kwargs['summary']
    assert summary['requested_count'] == 3
    assert summary['resolution'] == '832x1216'
    assert summary['aspect_ratio'] == '832:1216'


@pytest.mark.parametrize('model', ['nai4.5', 'nai5'])
def test_native_and_relay_preserve_ordered_character_captions(model):
    p = plugin()
    target = next(target for target in p.config.get_enabled_image_targets() if target.model == model)
    adapter = NovelAIImageAdapter(target, None)
    request = ImageGenerateRequest(prompt='2girls, garden', negative_prompt='bad hands', nai_character_prompts=[
        {'label': 'char1', 'prompt': 'blue hair, 1.2::blue dress::', 'negative': 'red hair'},
        {'label': 'char2', 'prompt': 'red hair, red dress', 'negative': ''},
    ])
    official = adapter.build_official_payload(request)['parameters']
    relay = json.loads(adapter.build_relay_payload(request)['messages'][1]['content'])
    for payload in (official, relay):
        positive = payload['v4_prompt']['caption']
        negative = payload['v4_negative_prompt']['caption']
        assert positive['base_caption'] == request.prompt
        assert [c['char_caption'] for c in positive['char_captions']] == [c['prompt'] for c in request.nai_character_prompts]
        assert [c['char_caption'] for c in negative['char_captions']] == ['red hair', '']
        assert 'bad hands' in negative['base_caption']
        assert payload['v4_prompt']['use_order'] is True
        assert payload['v4_prompt']['use_coords'] is False
    fallback = adapter.build_relay_fallback_payload(request)
    gateway = adapter.build_gateway_params(request)
    assert '1.2::blue dress::' in fallback['prompt'] and '1.2::blue dress::' in gateway['tag']
    assert 'red hair' in fallback['negative_prompt'] and 'red hair' in gateway['negative']


def test_character_prompts_reach_actual_request_factory_and_records():
    p = plugin()
    records = []
    target = p.config.get_enabled_image_targets()[-1]
    characters = [{'label': 'char1', 'prompt': 'blue hair, blue dress', 'negative': 'red hair'}]
    context = {'nai_character_prompts': characters, 'negative_prompt': 'bad hands', 'random_nai_prompt_id': 'fixture', 'random_nai_model': 'nai5', 'seed': 123456789}
    p._select_healthy_generation_targets = lambda targets: (targets, [])
    p._source_context = lambda *_: {}
    p._record_task = records.append
    p._set_generation_stage = Mock()
    p._save_reference_images_to_cache = lambda _refs: []
    p._composition_metadata = lambda *_: {}
    p._cleanup_image_cache_if_needed = lambda *_: {}
    p._prompt_en_needed = lambda *_, **__: False
    p._audit_prompt = AsyncMock(return_value=(True, ''))
    p._audit_output_images = AsyncMock(return_value=(True, ''))
    p._save_cache_image = lambda *_: 'output.png'
    p._cache_absolute_path = lambda path: path

    async def generate(targets, request, _session, **kwargs):
        assert request.nai_character_prompts == characters
        assert request.seed == 123456789
        for target in targets:
            prepared = kwargs['request_factory'](target)
            assert prepared.nai_character_prompts == characters
            assert prepared.seed == 123456789
            assert prepared.negative_prompt == 'bad hands'
        return ImageGenerateResult(images=[b'\x89PNG\r\n\x1a\n' + b'0' * 128], used_model=target.label)

    result = asyncio.run(image_workflow.run_image_generation_workflow(p, '1girl, garden', '2:3', '4K', [],
        targets=[target], source='command-random-nai5', record_context=context, generate_images=generate))
    assert result['success']
    assert 'blue hair, blue dress' in p._audit_prompt.call_args.args[0]
    assert result['request_data']['nai_character_prompts'] == records[-1]['request_data']['nai_character_prompts'] == characters
    assert result['request_data']['seed'] == records[-1]['request_data']['seed'] == 123456789
    assert result['request_data']['seed_source'] == 'user'
    record = compact_generation_record(records[-1])
    assert record['request_data']['nai_character_prompts'] == characters
    assert record['request_data']['seed'] == 123456789
    assert record['request_data']['seed_source'] == 'user'
    assert record['request_data']['negative_prompt'] == 'bad hands'
    p.get_record_for_web = lambda _id: record
    p._record_retry_reference_data_urls = lambda _record: []
    retry = p.build_record_retry_payload('fixture')
    assert retry['nai_character_prompts'] == characters
    assert retry['negative_prompt'] == 'bad hands'


def test_nai_workflow_uses_fresh_random_seed_per_shot(monkeypatch):
    p = plugin()
    records = []
    target = p.config.get_enabled_image_targets()[-1]
    p._select_healthy_generation_targets = lambda targets: (targets, [])
    p._source_context = lambda *_: {}
    p._record_task = records.append
    p._set_generation_stage = Mock()
    p._save_reference_images_to_cache = lambda _refs: []
    p._composition_metadata = lambda *_: {}
    p._cleanup_image_cache_if_needed = lambda *_: {}
    p._prompt_en_needed = lambda *_, **__: False
    p._audit_prompt = AsyncMock(return_value=(True, ''))
    p._audit_output_images = AsyncMock(return_value=(True, ''))
    p._save_cache_image = lambda *_: 'output.png'
    p._cache_absolute_path = lambda path: path
    seeds = iter((101, 202))
    monkeypatch.setattr(image_workflow, 'random_nai_seed', lambda: next(seeds))
    seen = []

    async def generate(targets, request, _session, **kwargs):
        seen.append(request.seed)
        assert kwargs['request_factory'](targets[0]).seed == request.seed
        return ImageGenerateResult(images=[b'\x89PNG\r\n\x1a\n' + b'0' * 128], used_model=targets[0].label)

    for _ in range(2):
        result = asyncio.run(image_workflow.run_image_generation_workflow(p, '1girl, garden', '2:3', '4K', [],
            targets=[target], source='command-random-nai5', record_context={}, generate_images=generate))
        assert result['success']
        assert result['request_data']['seed_source'] == 'random'

    assert seen == [101, 202]
    assert [record['request_data']['seed'] for record in records] == [101, 202]


def test_random_commands_use_same_pool_without_reference_or_persona_loading(monkeypatch):
    p = plugin()
    item = replace(pools.load_random_nai_prompts('nai4.5')[0], positive='1girl, blue dress, garden', negative='bad hands', character_prompts=())
    sample = Mock(return_value=(item,))
    monkeypatch.setattr(commands, 'sample_random_nai_prompts', sample)
    e = event('/随机NAI生图')
    e.message_obj.quote.message = [SimpleNamespace(type='Image', url='https://example.test/reference.png'),
        SimpleNamespace(type='Plain', text='quoted text cannot become parameters')]
    asyncio.run(consume(p.cmd_random_nai_image(e)))
    task = p.start_command_image_task.call_args.kwargs
    asyncio.run(task['runner']('task-id'))
    assert p._run_image_generation.call_args.args[0] == item.positive
    p._event_reference_images_with_stats.assert_not_called()
    p._call_text_llm.assert_not_called()


def test_random_nai_command_forwards_fixed_seed_to_every_shot(monkeypatch):
    p = plugin()
    item = replace(pools.load_random_nai_prompts('nai4.5')[0], positive='1girl, blue dress, garden', negative='bad hands', character_prompts=())
    monkeypatch.setattr(commands, 'sample_random_nai_prompts', Mock(return_value=(item, item)))
    e = event('/随机NAI生图 -c 2 --seed=987654321')
    e.message_obj.quote.message = []
    asyncio.run(consume(p.cmd_random_nai_image(e)))

    task = p.start_command_image_task.call_args.kwargs
    assert task['summary']['seed'] == 987654321
    assert task['summary']['requested_count'] == 2
    asyncio.run(task['runner']('task-id'))
    assert p._run_image_generation.await_count == 2
    for call in p._run_image_generation.call_args_list:
        assert call.kwargs['record_context']['seed'] == 987654321


def test_random_nai_command_rejects_invalid_seed(monkeypatch):
    p = plugin()
    monkeypatch.setattr(commands, 'sample_random_nai_prompts', Mock(side_effect=AssertionError('must not sample')))
    e = event('/随机NAI生图 portrait --seed nope')
    e.message_obj.quote.message = []
    messages = asyncio.run(consume(p.cmd_random_nai_image(e)))

    assert messages == ['种子参数必须是 0 到 4294967295 之间的整数。']
    p.start_command_image_task.assert_not_called()
