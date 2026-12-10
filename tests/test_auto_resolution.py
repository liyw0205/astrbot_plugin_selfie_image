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
    GeminiImageAdapter,
    GrokImageAdapter,
    ImageGenerateRequest,
    ImageGenerateResult,
    ImageReference,
    NovelAIImageAdapter,
    OpenAIImageAdapter,
    resolve_image_resolution,
)
from astrbot_plugin_selfie_image.generation import generator
from astrbot_plugin_selfie_image.generation.image_prompt_service import ImagePromptService
from astrbot_plugin_selfie_image.generation.selfie_workflow import SelfieWorkflowService
from astrbot_plugin_selfie_image.generation.web_test_workflow import WebTestImageWorkflow
from astrbot_plugin_selfie_image.prompts.command_parser import (
    expand_user_text_with_preset,
    merge_quoted_prompt,
    parse_prompt_options,
)


@pytest.mark.parametrize("model,expected", [
    ("gpt-image-2.6-sunburst-4k", "4K"),
    ("gpt-image-2.6-sunburst-2k", "2K"),
    ("GPT-IMAGE-2.6-SUNBURST-1K", "1K"),
    ("gpt-image-2.6-sunburst-8k", "8K"),
    ("  model_2K  ", "2K"),
    ("model_2K_preview", "1K"),
    ("gpt-image-2.6-sunburst-4k-preview", "1K"),
    ("gpt-image-2.6-4k-sunburst", "1K"),
    ("gpt-image-2.6-sunburst", "1K"),
    ("gpt-image-2.6-sunburst-hd", "1K"),
    ("gpt-image-2.6-4k-sunburst-2k", "2K"),
    ("gpt-image-2.6-4k-sunburst-8k", "8K"),
    ("gpt-image-2", "1K"),
    ("gpt-image-14k", "1K"),
    ("model-24k", "1K"),
    ("model-preview4k", "1K"),
    ("model-2kids", "1K"),
    ("model-3k", "1K"),
    ("", "1K"),
])
@pytest.mark.parametrize("value", ["自动", "auto", "AUTOMATIC", "", "  "])
def test_auto_resolution_uses_model_tier_or_1k(value, model, expected):
    assert resolve_image_resolution(value, model) == expected


@pytest.mark.parametrize("value", [None, "", "自动", "1K", "2K", "4K", "8K"])
def test_configuration_and_parser_defaults_keep_manual_choices(value):
    image = {} if value is None else {"default_resolution": value}
    config = AICatConfig.from_dict({"image": image})
    service = ImagePromptService(SimpleNamespace(config=config))
    expected = value or "自动"
    assert config.image_default_resolution == expected
    assert service.parse_prompt_options("a portrait")[2] == expected
    assert AICatConfig.from_dict(config.raw).image_default_resolution == expected


@pytest.mark.parametrize("option", ["--resolution", "--res", "-res", "--quality", "--size"])
@pytest.mark.parametrize("value", ["1K", "2k", "4K", "8k"])
@pytest.mark.parametrize("model", ["gpt-image-2.6-sunburst-4k", "gpt-image-2.6-sunburst-8k"])
def test_explicit_command_tier_beats_model_name(option, value, model):
    prompt, _, resolution = parse_prompt_options(f"a portrait {option} {value}")
    assert prompt == "a portrait"
    assert resolve_image_resolution(resolution, model) == value.upper()


@pytest.mark.parametrize(
    "prompt,base,expected",
    [
        ("a portrait 分辨率: 4K", "2K", "4K"),
        ("a portrait --resolution 2K --res 4K", "1K", "4K"),
        ("a portrait -res=1K --resolution 4K", "2K", "1K"),
        ("a portrait 清晰度：2K -res 4K", "4K", "4K"),
        ("a portrait 4k", "2K", "4K"),
        ("a portrait --res 1K 4K", "2K", "1K"),
        ("a portrait 4K -res 2K", "1K", "2K"),
        ("a portrait --res 2K --res 1K 4K", "4K", "1K"),
        ("a portrait size:4096x2048", "1K", "4K"),
        ("a portrait 8k", "自动", "8K"),
        ("a portrait 清晰度：8k", "2K", "8K"),
    ],
)
def test_resolution_source_precedence(prompt, base, expected):
    cleaned, _, resolution = parse_prompt_options(prompt, resolution=base)
    assert cleaned == "a portrait"
    assert resolution == expected


def test_resolution_fields_after_chinese_punctuation_and_non_resolution_names():
    cleaned, _, resolution = parse_prompt_options("人像，分辨率：4K；夜景", resolution="1K")
    assert "4K" not in cleaned and "分辨率" not in cleaned
    assert resolution == "4K"
    assert parse_prompt_options("model-4k 4kids 14k", resolution="2K") == (
        "model-4k 4kids 14k", "9:16", "2K",
    )


@pytest.mark.parametrize("inline,expected", [("4k", "4K"), ("-res 4K", "4K"), ("分辨率:4K", "4K"), ("8k", "8K")])
def test_current_resolution_overrides_quoted_resolution(inline, expected):
    prompt = merge_quoted_prompt(inline, "a portrait --res 1K 2K")
    assert parse_prompt_options(prompt) == ("a portrait", "9:16", expected)


@pytest.mark.parametrize("field", ["原比例", "比例：原比例", "比例: 原比例", "画面比例：原比例"])
def test_reference_aspect_field_with_quotes_flags_and_presets(tmp_path, field):
    from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

    assert parse_prompt_options(f"重绘\n{field}")[:2] == ("重绘", "原比例")
    assert parse_prompt_options(f"重绘 {field} --ar 1:1")[:2] == ("重绘", "1:1")
    assert parse_prompt_options(merge_quoted_prompt(field, "改成素描 --ar 1:1"))[:2] == ("改成素描", "原比例")
    assert parse_prompt_options(merge_quoted_prompt("--ar 1:1", f"改成素描 {field}"))[:2] == ("改成素描", "1:1")
    presets = ImagePresetManager(str(tmp_path))
    presets.add("素描预设", "铅笔素描 16:9")
    presets.add("沿用画幅", f"曝光稍亮 {field}")
    service = ImagePromptService(SimpleNamespace(config=AICatConfig.from_dict({}), presets=presets))
    for parse in (service.expand_user_text_with_preset, service.resolve_image_preset):
        assert parse(f"素描预设 {field}")[1] == "原比例"
        assert parse("沿用画幅")[1] == "原比例"
        assert parse("沿用画幅 --ar 4:5")[1] == "4:5"


def test_original_aspect_is_only_consumed_as_a_separate_option():
    assert parse_prompt_options("保留原比例的标志")[:2] == ("保留原比例的标志", "9:16")
    prompt, ratio, _ = parse_prompt_options("去掉背景，原比例。")
    assert ratio == "原比例" and "去掉背景" in prompt and "原比例" not in prompt


@pytest.mark.parametrize("raw,expected", [
    ("清晰人像", "2K"),
    ("清晰人像 1K", "1K"),
    ("清晰人像 --res 4K", "4K"),
    ("--res 4K 清晰人像", "4K"),
])
def test_preset_prompt_resolution_and_current_command_precedence(tmp_path, raw, expected):
    from astrbot_plugin_selfie_image.prompts.preset import ImagePreset, ImagePresetManager

    config = AICatConfig.from_dict({"image": {"default_resolution": "4K"}})
    presets = ImagePresetManager(str(tmp_path))
    presets.presets["清晰人像"] = ImagePreset(prompt="a portrait 2K", resolution="1K")
    service = ImagePromptService(SimpleNamespace(config=config, presets=presets))
    prompt, _, resolution, name, _ = service.resolve_image_preset(raw)
    assert (prompt, resolution, name) == ("a portrait", expected, "清晰人像")


@pytest.mark.parametrize("prefix", ["", "night scene "])
@pytest.mark.parametrize("option", ["2K", "分辨率:2K", "--res 2K"])
@pytest.mark.parametrize("override,expected", [("", "2K"), (" -res 4K", "4K")])
def test_multiline_preset_keeps_format_while_resolving_resolution(tmp_path, prefix, option, override, expected):
    from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

    body = "a portrait\n  natural light\n\nfabric texture"
    presets = ImagePresetManager(str(tmp_path))
    presets.add("清晰人像", f"{body} {option}")
    prompt, _, resolution, name = expand_user_text_with_preset(
        f"{prefix}清晰人像{override}", presets=presets,
        default_aspect_ratio="9:16", default_resolution="1K",
    )
    assert prompt == prefix + body
    assert (resolution, name) == (expected, "清晰人像")


@pytest.mark.parametrize("raw,expected", [
    ("动作预设", "2K"),
    ("动作预设 4K", "4K"),
    ("--res 1K 动作预设 4K", "1K"),
    ("动作预设 4K -res 1K", "1K"),
])
def test_dynamic_preset_resolution_uses_prompt_then_command(monkeypatch, tmp_path, raw, expected):
    from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.studio.studio.dynamic_prompt_preset_groups",
        lambda: [("动作预设", [{"title": "人像", "prompt": "a portrait 2K"}])],
    )
    plugin = SimpleNamespace(
        config=AICatConfig.from_dict({"image": {"default_resolution": "4K"}}),
        presets=ImagePresetManager(str(tmp_path)),
    )
    variants, _, resolution, name = ImagePromptService(plugin).expand_dynamic_preset_variants(raw, 2)
    assert variants == ["a portrait", "a portrait"]
    assert (resolution, name) == (expected, "动作预设")


@pytest.mark.parametrize("body,raw,base,expected", [
    ("a portrait", "", "自动", "自动"),
    ("a portrait", "", "2K", "2K"),
    ("a portrait 4K", "", "2K", "4K"),
    ("a portrait 4K", "-res 1K", "2K", "1K"),
    ("a portrait 4K", "--res 1K --resolution 2K", "2K", "1K"),
])
def test_cos_resolution_uses_set_prompt_then_current_command(body, raw, base, expected):
    plugin = SimpleNamespace(config=AICatConfig.from_dict({"image": {"default_resolution": base}}))
    plugin._parse_prompt_options = ImagePromptService(plugin).parse_prompt_options
    workflow = SelfieWorkflowService(plugin, command_message_parser=lambda *_a, **_kw: raw)
    action, _, resolution = workflow._resolve_action_options(
        None, "看看COS", "", body, "command-look-cos", "", "", "", raw,
    )
    assert (action, resolution) == ("a portrait", expected)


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


def test_measured_aspect_is_encoded_in_provider_specific_fields():
    req = ImageGenerateRequest(prompt="sketch", images=[ImageReference(b"ref")], aspect_ratio="4:3")
    gemini = GeminiImageAdapter(target_for("gemini-image", "gemini"), None)
    assert gemini.build_payload(req)["generationConfig"]["imageConfig"]["aspectRatio"] == "4:3"
    agnes = AgnesImageAdapter(target_for("agnes-image-2.0", "agnes"), None)
    assert agnes.build_payload(req)["size"] == "1024x768"
    nai = NovelAIImageAdapter(target_for("nai-diffusion-4-5-full", "novelai"), None)
    params = nai.build_official_payload(req)["parameters"]
    assert (params["width"], params["height"]) == (832, 1216)

    req.aspect_ratio = "4031:3023"
    assert "imageConfig" not in gemini.build_payload(req)["generationConfig"]
    gpt = OpenAIImageAdapter(target_for("gpt-image-2"), None)
    assert gpt.build_image_payload(req)["size"] == "1536x1152"


@pytest.mark.parametrize("ratio,expected", [
    ("16:9", "3072x1728"), ("9／16", "1728x3072"), ("1920x1080", "3072x1728"),
    ("自动", "auto"), ("0:3", "2048x2048"),
])
def test_configured_aspect_reaches_gpt_generation_and_edit(ratio, expected):
    config = AICatConfig.from_dict({"image": {"default_aspect_ratio": ratio, "default_resolution": "2K"}})
    service = ImagePromptService(SimpleNamespace(config=config))
    prompt, aspect, resolution = service.parse_prompt_options("水彩风景")
    req = ImageGenerateRequest(prompt=prompt, aspect_ratio=aspect, resolution=resolution)
    adapter = OpenAIImageAdapter(target_for("gpt-image-2"), None)
    assert adapter.build_image_payload(req)["size"] == expected
    fields = {options["name"]: value for options, _, value in adapter._build_edit_form(req, "image[]")._fields}
    assert fields["size"] == expected


@pytest.mark.parametrize("use_factory", [False, True])
@pytest.mark.parametrize("resolution,expected", [
    ("自动", ["8K", "4K", "1K", "2K", "1K"]),
    ("1K", ["1K"] * 5),
    ("2k", ["2K"] * 5),
])
def test_fallback_resolves_each_actual_model_without_mutating_request(monkeypatch, use_factory, resolution, expected):
    targets = [target_for(model) for model in (
        "gpt-image-2.6-sunburst-8k", "gpt-image-2.6-sunburst-4k",
        "gpt-image-2.6-sunburst-4k-preview", "gpt-image-2.6-sunburst-2k", "gpt-image-2",
    )]
    request = ImageGenerateRequest(prompt="cat", resolution=resolution)
    calls = []

    async def attempt(target, active_request, _budget, _session):
        calls.append((target.model, active_request))
        if len(calls) < len(targets):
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
    assert len({id(req) for _, req in calls}) == len(targets)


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
        session=SimpleNamespace(),
    ))
    payload = payloads[0]
    assert payload["model"] == model
    assert "自动" not in json.dumps(payload, ensure_ascii=False)
    if provider == "grok":
        assert payload["resolution"] == "4k"
    elif provider == "agnes":
        assert payload["size"] == "2K"
    else:
        assert payload["size"] == "3456x6144"
        assert payload["resolution"] == "4k"


@pytest.mark.parametrize("model,resolution,expected,sizes", [
    ("gpt-image-2", "1K", None, ("1024x1024", "1024x1536", "1536x1024")),
    ("gpt-image-2", "2k", "2k", ("2048x2048", "2048x3072", "3072x2048")),
    ("gpt-image-2", "4K", "4k", ("4096x4096", "4096x6144", "6144x4096")),
    ("gpt-image-2.6-sunburst-4k", "1K", "1k", ("1024x1024", "1024x1536", "1536x1024")),
    ("gpt-image-2.6-sunburst-4k", "2K", "2k", ("2048x2048", "2048x3072", "3072x2048")),
    ("gpt-image-2.6-sunburst-4k", "自动", "4k", ("4096x4096", "4096x6144", "6144x4096")),
    ("gpt-image-2.6-sunburst-2k", "auto", "2k", ("2048x2048", "2048x3072", "3072x2048")),
    ("gpt-image-2.6-sunburst-8k", "自动", "8k", ("8192x8192", "8192x12288", "12288x8192")),
    ("gpt-image-2", "8k", "8k", ("8192x8192", "8192x12288", "12288x8192")),
    ("gpt-image-2.6-sunburst-8k", "1K", "1k", ("1024x1024", "1024x1536", "1536x1024")),
    ("gpt-image-2.6-sunburst", "自动", None, ("1024x1024", "1024x1536", "1536x1024")),
    ("gpt-image-2.6-sunburst-4k-preview", "自动", None, ("1024x1024", "1024x1536", "1536x1024")),
    ("gpt-image-2.6-4k-sunburst", "自动", None, ("1024x1024", "1024x1536", "1536x1024")),
])
@pytest.mark.parametrize("aspect,size_index", [("1:1", 0), ("2:3", 1), ("自动", 1), ("3:2", 2)])
def test_gpt_image_tiers_reach_both_generation_and_edit_requests(
    monkeypatch, model, resolution, expected, sizes, aspect, size_index,
):
    fields = {}
    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.core.providers.aiohttp.FormData",
        lambda: SimpleNamespace(add_field=lambda name, value, **_kw: fields.update({name: value})),
    )
    adapter = OpenAIImageAdapter(target_for(model), None)
    request = ImageGenerateRequest(
        prompt="portrait", resolution=resolution, aspect_ratio=aspect,
        images=[ImageReference(data=b"reference", mime_type="image/png")],
    )
    payload = adapter.build_image_payload(request)
    adapter._build_edit_form(request, "image[]")
    assert payload.get("resolution") == fields.get("resolution") == expected
    assert payload["size"] == fields["size"] == ("auto" if aspect == "自动" else sizes[size_index])


@pytest.mark.parametrize("allow_retry", [False, True])
@pytest.mark.parametrize("tier,size", [("4k", "3456x6144"), ("8k", "6912x12288")])
def test_high_resolution_generation_retry_never_drops_tier(monkeypatch, allow_retry, tier, size):
    payloads = []

    async def post(_adapter, _url, payload, **_kwargs):
        payloads.append(payload)
        if "size" in payload:
            return None, "HTTP 400: unsupported size"
        return {"data": []}, ""

    async def result(*_args):
        return ImageGenerateResult(images=[b"generated"])

    monkeypatch.setattr(OpenAIImageAdapter, "post_json_data_or_error", post)
    monkeypatch.setattr(OpenAIImageAdapter, "_result_from_openai_images_data", result)
    adapter = OpenAIImageAdapter(target_for(f"gpt-image-2.6-sunburst-{tier}"), None)
    generated = asyncio.run(adapter.generate(ImageGenerateRequest(
        prompt="portrait", resolution="自动", allow_compat_retry=allow_retry,
    )))
    assert payloads[0]["size"] == size
    assert all(payload["resolution"] == tier for payload in payloads)
    assert len(payloads) == (2 if allow_retry else 1)
    if allow_retry:
        assert "size" not in payloads[-1]
        assert "9:16" in payloads[-1]["prompt"]
        assert generated.images == [b"generated"]
    else:
        assert generated.error == "HTTP 400: unsupported size"


@pytest.mark.parametrize("tier,size", [("4k", "3456x6144"), ("8k", "6912x12288")])
def test_auto_high_resolution_edit_keeps_tier_through_generator_and_compatibility_retries(monkeypatch, tier, size):
    fields = []
    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.core.providers.aiohttp.FormData",
        lambda: SimpleNamespace(add_field=lambda name, value, **_kw: fields[-1].update({name: value})),
    )

    async def post_edit(adapter, _url, request, field_name, **kwargs):
        fields.append({})
        adapter._build_edit_form(request, field_name, **kwargs)
        if "size" in fields[-1]:
            return None, "HTTP 400: unsupported size"
        return {"data": []}, ""

    async def result(*_args):
        return ImageGenerateResult(images=[b"generated"])

    monkeypatch.setattr(OpenAIImageAdapter, "_post_edit_form", post_edit)
    monkeypatch.setattr(OpenAIImageAdapter, "_result_from_openai_images_data", result)
    generated = asyncio.run(generator.generate_image_with_fallback(
        [target_for(f"gpt-image-2.6-sunburst-{tier}")],
        ImageGenerateRequest(
            prompt="portrait", resolution="自动", reference_fidelity="low",
            images=[ImageReference(data=b"reference")],
        ),
        session=SimpleNamespace(),
    ))
    assert generated.images == [b"generated"]
    assert generated.attempts[0]["resolution"] == tier.upper()
    assert len(fields) == 4
    assert all(form["resolution"] == tier for form in fields)
    assert all(form["size"] == size for form in fields[:-1])
    assert "size" not in fields[-1]
    assert "9:16" in fields[-1]["prompt"]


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
elements.defaultResolution.value = '8K';
context.collectForms();
context.fillForms();
assert.equal(elements.defaultResolution.value, '8K');
assert.equal(elements.testResolution.value, '8K');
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
