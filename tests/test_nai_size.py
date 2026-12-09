"""NAI dimensions are independent of global quality and aspect settings."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig, ImageModelTarget
from astrbot_plugin_selfie_image.core.constants import NAI_SIZES
from astrbot_plugin_selfie_image.core.providers import ImageGenerateRequest, ImageGenerateResult, NovelAIImageAdapter
from astrbot_plugin_selfie_image.core.utils import compact_generation_record
from astrbot_plugin_selfie_image.generation import generator, image_workflow
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("aspect,resolution", [("自动", "4K"), ("16:9", "8K"), ("1:1", "2K")])
def test_nai_default_payload_ignores_global_settings(aspect, resolution):
    target = ImageModelTarget("test", "novelai", "https://relay.test", "test", "nai5", 30)
    adapter = NovelAIImageAdapter(target, None)
    request = ImageGenerateRequest(prompt="a cat", aspect_ratio=aspect, resolution=resolution)
    official = adapter.build_official_payload(request)["parameters"]
    relay = json.loads(adapter.build_relay_payload(request)["messages"][1]["content"])
    assert (official["width"], official["height"]) == (832, 1216)
    assert relay["size"] == [832, 1216]
    assert (relay["width"], relay["height"]) == (832, 1216)
    assert adapter.build_relay_fallback_payload(request)["size"] == "832x1216"
    assert adapter.build_gateway_params(request)["size"] == "竖图"


@pytest.mark.parametrize("value,expected", [
    (None, "832x1216"), ("", "832x1216"), ("4096x4096", "832x1216"),
    ("1216x832", "1216x832"), ("1024x1024", "1024x1024"), ("512x512", "512x512"),
    (" 832×1216 ", "832x1216"), ("1216X832", "1216x832"),
])
def test_nai_size_config_roundtrip(value, expected):
    image = {"default_aspect_ratio": "16:9", "default_resolution": "4K"}
    if value is not None:
        image["nai_size"] = value
    config = AICatConfig.from_dict({"image": image})
    assert config.image_nai_size == expected
    assert config.raw["image"]["nai_size"] == expected
    assert AICatConfig.from_dict(config.raw).image_nai_size == expected
    assert config.image_default_aspect_ratio == "16:9"
    assert config.image_default_resolution == "4K"


@pytest.mark.parametrize("size", NAI_SIZES)
def test_each_nai_size_is_exact_in_every_payload(size):
    adapter = NovelAIImageAdapter(ImageModelTarget("test", "novelai", "https://relay.test", "test", "nai5", 30), None)
    request = ImageGenerateRequest(prompt="a cat", aspect_ratio="21:9", resolution="8K", nai_size=size)
    width, height = map(int, size.split("x"))
    official = adapter.build_official_payload(request)["parameters"]
    relay = json.loads(adapter.build_relay_payload(request)["messages"][1]["content"])
    assert (official["width"], official["height"]) == (width, height)
    assert relay["size"] == [width, height]
    assert adapter.build_relay_fallback_payload(request)["size"] == size
    gateway = adapter.build_gateway_params(request)
    assert (gateway["width"], gateway["height"]) == (str(width), str(height))
    assert gateway["size"] == ("横图" if width > height else "竖图" if width < height else "方图")


@pytest.mark.parametrize("size", NAI_SIZES)
@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_fallback_keeps_nai_size_separate_from_other_models(monkeypatch, size, reverse):
    config = AICatConfig.from_dict({"image_channels": [{
        "name": "test", "provider_type": "openai", "api_key": "test",
        "enabled_models": ["gpt-image-2", "nai-diffusion-4-5-full", "nai5"],
    }]})
    targets = config.get_enabled_image_targets()
    if reverse:
        targets.reverse()
    request = ImageGenerateRequest(prompt="a cat", aspect_ratio="21:9", resolution="4K", nai_size=size)
    captured = []

    async def generate(target, active_request, _budget, _session):
        captured.append((target, active_request))
        return ImageGenerateResult(error="HTTP 500: fixture stop")

    monkeypatch.setattr(generator, "_try_model", generate)
    result = asyncio.run(generator.generate_image_with_fallback(targets, request, session=SimpleNamespace()))
    assert len(captured) == 3
    for (target, active), attempt in zip(captured, result.attempts):
        if target.provider_type == "novelai":
            assert active.aspect_ratio == size.replace("x", ":")
            assert active.resolution == attempt["nai_size"] == attempt["resolution"] == size
            assert (attempt["width"], attempt["height"]) == tuple(map(int, size.split("x")))
        else:
            assert active.aspect_ratio == "21:9"
            assert active.resolution == attempt["resolution"] == "4K"
    assert request.resolution == "4K" and request.aspect_ratio == "21:9"


@pytest.mark.parametrize("source", ["command", "command-cos", "web-test", "studio", "command-nai", "command-nai5"])
@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("selected_nai", [False, True])
@pytest.mark.parametrize("artist_enabled", [False, True])
def test_shared_workflow_applies_saved_nai_size_and_reports_used_model(tmp_path, source, mixed, selected_nai, artist_enabled):
    config = AICatConfig.from_dict({"image": {"nai_size": "1216x832", "default_resolution": "4K"}, "image_channels": [{
        "name": "test", "provider_type": "openai", "api_key": "test", "enabled_models": ["gpt-image-2", "nai5"],
    }]})
    targets = config.get_enabled_image_targets()
    if not mixed:
        targets = targets[1:]
    selected = targets[-1] if selected_nai or not mixed else targets[0]
    records = []
    plugin = SimpleNamespace(
        config=config, _select_healthy_generation_targets=lambda targets: (targets, []),
        _source_context=lambda *_args: {}, _record_task=records.append, _set_generation_stage=Mock(),
        _save_reference_images_to_cache=lambda _refs: [], _composition_metadata=lambda *_args: {},
        _cleanup_image_cache_if_needed=lambda *_args: {}, _prompt_en_needed=lambda *_args, **_kwargs: False,
        _audit_prompt=AsyncMock(return_value=(True, "")), _audit_output_images=AsyncMock(return_value=(True, "")),
        _save_cache_image=lambda *_args: "output.png", _cache_absolute_path=lambda path: path,
    )
    plugin.nai_artist_presets = NaiArtistPresetManager(str(tmp_path))
    plugin.nai_artist_presets.save_management({"name": "A", "prompt": "1.2::artist:a::", "enabled": artist_enabled})
    plugin.nai_artist_presets.save_management({"name": "B", "prompt": "{artist:b}", "enabled": artist_enabled})

    async def generate(candidate_targets, _request, _session, **kwargs):
        for target in candidate_targets:
            prepared = kwargs["request_factory"](target)
            if target.provider_type == "novelai":
                assert (prepared.aspect_ratio, prepared.resolution, prepared.nai_size) == ("1216:832", "1216x832", "1216x832")
                assert prepared.prompt == "a cat"
            else:
                assert (prepared.aspect_ratio, prepared.resolution) == ("21:9", "4K")
                assert prepared.prompt == "a cat"
        return ImageGenerateResult(images=[b"\x89PNG\r\n\x1a\n" + b"0" * 128], used_model=selected.label)

    result = asyncio.run(image_workflow.run_image_generation_workflow(
        plugin, "a cat", "21:9", "4K", [], targets=targets, source=source, generate_images=generate,
    ))
    assert result["success"]
    expected = "1216x832" if selected.provider_type == "novelai" else "4K"
    assert result["request_data"]["resolution"] == records[-1]["request_data"]["resolution"] == expected
    assert result["request_data"]["image_settings_by_model"][targets[-1].label]["resolution"] == "1216x832"
    assert "nai_artist" not in result["request_data"]
    assert config.image_default_resolution == "4K"


def test_compact_records_and_retry_preserve_original_nai_size():
    record = compact_generation_record({
        "id": "record-1", "prompt": "a cat", "request_data": {
            "nai_size": "1216x832", "resolution": "1216x832", "aspect_ratio": "1216:832", "channel": "test", "model": "nai5",
        },
    })
    assert record["request_data"]["nai_size"] == "1216x832"
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({"image": {"nai_size": "512x512"}})
    plugin.get_record_for_web = lambda _id: record
    plugin._record_retry_reference_data_urls = lambda _record: []
    payload = plugin.build_record_retry_payload("record-1")
    assert payload["nai_size"] == "1216x832"


def test_dashboard_nai_size_can_be_loaded_changed_and_saved():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    runtime = (ROOT / "pages/dashboard/source/runtime.js").read_text(encoding="utf-8")
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const elements = {};
const context = {CONFIG: {image:{default_resolution:'4K', default_aspect_ratio:'16:9'}},
  DEFAULT_IMAGE_PROMPT_EN_TEMPLATE: '"ok":true', ASPECTS: ['16:9'], IS_FILLING: false,
  $: id => elements[id] ||= {value: '', checked: false, setAttribute() {}},
  setSelectOptions: (id, values, value) => { elements[id] = {value}; }, textList: () => [],
};
for (const name of ['normalizeChannels', 'updateScheduleInjectionStatus', 'syncMetricAlertForm',
  'setTextList', 'updateGlobalUsableGateUi', 'renderAllChannelLists', 'refreshModelSelectors',
  'renderAllPriorityRows', 'collectChannels', 'prunePriorityList']) context[name] = () => {};
vm.createContext(context);
vm.runInContext(process.argv[2], context);
context.fillForms();
assert.equal(elements.naiSize.value, '832x1216');
for (const size of ['1216x832', '1024x1024', '512x512', '832x1216']) {
  elements.naiSize.value = size;
  context.collectForms();
  context.fillForms();
  assert.equal(context.CONFIG.image.nai_size, size);
  assert.equal(elements.naiSize.value, size);
  assert.equal(elements.testNaiSize.value, size);
  assert.equal(context.CONFIG.image.default_resolution, '4K');
  assert.equal(context.CONFIG.image.default_aspect_ratio, '16:9');
}
"""
    result = subprocess.run(
        [node, "-", runtime[runtime.index("    function ensureConfig() {"):]], input=script,
        text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
