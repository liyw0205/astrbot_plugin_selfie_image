"""Automatic quality follows each selected model without overriding explicit input."""

import asyncio
import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig, ImageModelTarget
from astrbot_plugin_selfie_image.core.providers import (
    AgnesImageAdapter,
    GrokImageAdapter,
    ImageGenerateRequest,
    ImageGenerateResult,
    OpenAIImageAdapter,
    resolve_image_resolution,
)
from astrbot_plugin_selfie_image.generation import generator
from astrbot_plugin_selfie_image.generation.image_prompt_service import ImagePromptService
from astrbot_plugin_selfie_image.generation.web_test_workflow import WebTestImageWorkflow
from astrbot_plugin_selfie_image.prompts.command_parser import parse_prompt_options


@pytest.mark.parametrize("model,expected", [
    ("gpt-image-2.6-sunburst-4k", "4K"),
    ("gpt-image-2.6-sunburst-2k", "2K"),
    ("GPT-IMAGE-2.6-SUNBURST-1K", "1K"),
    ("model_2K_preview", "2K"),
    ("gpt-image-2", "1K"),
    ("gpt-image-14k", "1K"),
    ("model-2kids", "1K"),
    ("model-3k", "1K"),
    ("", "1K"),
])
@pytest.mark.parametrize("value", ["自动", "auto", "AUTOMATIC", "", "  "])
def test_auto_resolution_uses_model_tier_or_1k(value, model, expected):
    assert resolve_image_resolution(value, model) == expected


@pytest.mark.parametrize("value", [None, "", "自动", "1K", "2K", "4K"])
def test_configuration_and_parser_defaults_keep_manual_choices(value):
    image = {} if value is None else {"default_resolution": value}
    config = AICatConfig.from_dict({"image": image})
    service = ImagePromptService(SimpleNamespace(config=config))
    expected = value or "自动"
    assert config.image_default_resolution == expected
    assert service.parse_prompt_options("a portrait")[2] == expected
    assert AICatConfig.from_dict(config.raw).image_default_resolution == expected


@pytest.mark.parametrize("option", ["--resolution", "--res", "--quality", "--size"])
@pytest.mark.parametrize("value", ["1K", "2k", "4K"])
def test_explicit_command_tier_beats_model_name(option, value):
    prompt, _, resolution = parse_prompt_options(f"a portrait {option} {value}")
    assert prompt == "a portrait"
    assert resolve_image_resolution(resolution, "gpt-image-2.6-sunburst-4k") == value.upper()


@pytest.mark.parametrize("payload,default,expected", [
    ({"prompt": "cat"}, "自动", "自动"),
    ({"prompt": "cat"}, "2K", "2K"),
    ({"prompt": "cat", "resolution": "1K"}, "自动", "1K"),
    ({"prompt": "cat --res 4K", "resolution": "自动"}, "自动", "4K"),
])
def test_web_preparation_preserves_auto_and_explicit_options(payload, default, expected):
    config = AICatConfig.from_dict({"image": {"default_resolution": default}})
    plugin = SimpleNamespace(
        config=config,
        render_creative_prompt=lambda prompt, _options: {"prompt": prompt},
    )
    plugin._parse_prompt_options = ImagePromptService(plugin).parse_prompt_options
    workflow = WebTestImageWorkflow(plugin, payload, appearance_type_for_request=lambda *_a: "auto")
    workflow._prepare_request()
    assert workflow.resolution == expected
    assert workflow.request_summary["resolution"] == expected


def target_for(model, provider="openai"):
    return ImageModelTarget(
        channel_name="test", provider_type=provider, model=model,
        base_url="https://example.invalid", api_key="test", timeout=120,
    )


@pytest.mark.parametrize("use_factory", [False, True])
@pytest.mark.parametrize("resolution,expected", [
    ("自动", ["4K", "2K", "1K"]),
    ("1K", ["1K", "1K", "1K"]),
    ("2k", ["2K", "2K", "2K"]),
])
def test_fallback_resolves_each_actual_model_without_mutating_request(monkeypatch, use_factory, resolution, expected):
    targets = [target_for(model) for model in (
        "gpt-image-2.6-sunburst-4k", "gpt-image-2.6-sunburst-2k", "gpt-image-2",
    )]
    request = ImageGenerateRequest(prompt="cat", resolution=resolution)
    calls = []

    async def attempt(target, active_request, _budget, _session):
        calls.append((target.model, active_request))
        if len(calls) < 3:
            return ImageGenerateResult(error="HTTP 503")
        return ImageGenerateResult(images=[b"generated-image"])

    monkeypatch.setattr(generator, "_try_model", attempt)
    result = asyncio.run(generator.generate_image_with_fallback(
        targets, request, request_factory=(lambda _target: request) if use_factory else None,
    ))
    assert result.images == [b"generated-image"]
    assert [req.resolution for _, req in calls] == expected
    assert [attempt["resolution"] for attempt in result.attempts] == expected
    assert request.resolution == resolution
    assert all(req is not request for _, req in calls)
    assert len({id(req) for _, req in calls}) == 3


@pytest.mark.parametrize("provider,model", [
    ("grok", "grok-imagine-image-4k"),
    ("agnes", "agnes-image-2.1-2k"),
    ("openai", "gpt-image-2.6-sunburst-4k"),
])
def test_resolved_request_reaches_supported_provider_payload(monkeypatch, provider, model):
    adapter_type = {"grok": GrokImageAdapter, "agnes": AgnesImageAdapter, "openai": OpenAIImageAdapter}[provider]
    payloads = []

    async def post(_adapter, _url, payload, **_kwargs):
        payloads.append(payload)
        return None, "HTTP 400"

    monkeypatch.setattr(adapter_type, "post_json_data_or_error", post)
    target = target_for(model, provider)
    asyncio.run(generator.generate_image_with_fallback(
        [target], ImageGenerateRequest(prompt="cat", resolution="自动"),
    ))
    payload = payloads[0]
    assert payload["model"] == model
    assert "自动" not in json.dumps(payload, ensure_ascii=False)
    if provider == "grok":
        assert payload["resolution"] == "4k"
    elif provider == "agnes":
        assert payload["size"] == "2K"
    else:
        assert payload["size"] == "1024x1536"
        assert "resolution" not in payload


def test_dashboard_auto_selection_can_be_loaded_changed_and_saved():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    root = Path(__file__).resolve().parents[1]
    runtime = (root / "pages/dashboard/source/runtime.js").read_text(encoding="utf-8")

    class ResolutionOptions(HTMLParser):
        def __init__(self):
            super().__init__()
            self.select = ""
            self.options = {}

        def handle_starttag(self, tag, attrs):
            if tag == "select":
                self.select = dict(attrs).get("id", "")

        def handle_endtag(self, tag):
            if tag == "select":
                self.select = ""

        def handle_data(self, data):
            if self.select in {"defaultResolution", "testResolution"} and data.strip():
                self.options.setdefault(self.select, []).append(data.strip())

    parser = ResolutionOptions()
    parser.feed((root / "pages/dashboard/index.source.html").read_text(encoding="utf-8"))
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const options = JSON.parse(process.argv[3]);
const elements = {};
const context = {CONFIG: {}, DEFAULT_IMAGE_PROMPT_EN_TEMPLATE: '"ok":true', ASPECTS: ['9:16'], IS_FILLING: false,
  $: id => elements[id] ||= {value: '', checked: false, setAttribute() {}},
  setSelectOptions: (id, values, value) => { elements[id] = {value}; },
  textList: () => [],
};
for (const id of ['defaultResolution', 'testResolution']) {
  let selected = '';
  elements[id] = {get value() {return selected;}, set value(v) {selected = options[id].includes(v) ? v : '';}};
}
for (const name of ['normalizeChannels', 'updateScheduleInjectionStatus', 'syncMetricAlertForm',
  'setTextList', 'updateGlobalUsableGateUi', 'renderAllChannelLists', 'refreshModelSelectors',
  'renderAllPriorityRows', 'collectChannels', 'prunePriorityList']) context[name] = () => {};
vm.createContext(context);
vm.runInContext(process.argv[2], context);
context.fillForms();
assert.equal(context.CONFIG.image.default_resolution, '自动');
assert.equal(elements.defaultResolution.value, '自动');
assert.equal(elements.testResolution.value, '自动');
elements.defaultResolution.value = '2K';
context.collectForms();
context.fillForms();
assert.equal(elements.defaultResolution.value, '2K');
assert.equal(elements.testResolution.value, '2K');
elements.defaultResolution.value = '自动';
context.collectForms();
assert.equal(context.CONFIG.image.default_resolution, '自动');
context.fillForms();
assert.equal(elements.defaultResolution.value, '自动');
"""
    result = subprocess.run(
        [node, "-", runtime[runtime.index("    function ensureConfig() {"):], json.dumps(parser.options)],
        input=script, text=True, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
