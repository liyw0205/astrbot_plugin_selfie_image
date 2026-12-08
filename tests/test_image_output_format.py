"""GIF output keeps animation from the request through cache and delivery."""

import asyncio
import base64
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw, ImageSequence
import pytest

from astrbot_plugin_selfie_image.cos.cos_looks import build_cos_look_action
from astrbot_plugin_selfie_image.core.models import AICatConfig, ImageModelTarget
from astrbot_plugin_selfie_image.core.gif_animation import gif_frames_from_prompt, gif_grid
from astrbot_plugin_selfie_image.core.providers import ImageGenerateRequest, ImageReference, OpenAIImageAdapter
from astrbot_plugin_selfie_image.core.utils import compact_generation_record, image_geometry_error, image_validation_limits, save_image_bytes
from astrbot_plugin_selfie_image.features.reference_media import ReferenceMediaMixin
from astrbot_plugin_selfie_image.generation.generator import generate_image_with_fallback
from astrbot_plugin_selfie_image.generation.image_workflow import run_image_generation_workflow
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts.command_parser import extract_command_count, extract_output_format, merge_quoted_prompt, parse_prompt_options
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
from astrbot_plugin_selfie_image.prompts.prompt_templates import build_selfie_builtin_prompt


BACK_BREEZE_GIF_PROMPT = """生成一位成年 COS 模特的循环 GIF，保持本次人物、衣装和画风。人物背向镜头站立，相机固定在后侧稍偏一边的位置，看到后脑、背肩、衣摆和完整双脚。人物两脚自然分开落地，双臂放松垂下，不回头、不迈步、不旋转骨盆。背景是简洁的走廊或空旷室内，镜头和背景完全静止。

轻风让原有发梢与衣装已有的松散下摆缓缓偏向画面一侧，到达小幅摆动的极点后自然回落，再轻摆到另一侧，最后回到接近起始位置。只移动衣料本来就有的自由边缘；发型主体、腰线、衣装图案和配件固定。没有宽松下摆时，只表现发梢和已有饰带的轻摆，不新加服饰。

人物背部与肩部只保留极轻的呼吸，双腿和脚踝不运动，脚底不滑过地面。衣料摆动保持正常覆盖，不向上掀起，不逐帧缩短或变成不同衣装。整幅画面不能一起平移来模拟风，人物轮廓不生成重影或第二套肢体，首尾衣料位置接近，循环柔和。

16帧gif --format gif --ar 2:3 -res 1K"""


def image_bytes(format="GIF", frames=9):
    images = [Image.new("RGB", (16, 16), (index % 256, index // 256, 160)) for index in range(frames)]
    buffer = BytesIO()
    images[0].save(buffer, format, save_all=frames > 1, append_images=images[1:], duration=100, loop=0)
    return buffer.getvalue()


@asynccontextmanager
async def image_server(handler):
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    try:
        await site.start()
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


def target(base):
    return ImageModelTarget("test", "openai", base, "test-key", "gpt-image-2.6", 30)


@pytest.mark.parametrize("text,prompt,format", [
    ("bounce --format gif", "bounce", "gif"),
    ("--output-format=GIF bounce", "bounce", "gif"),
    ("bounce --output_format 'jpg'", "bounce", "jpeg"),
    ("bounce --format png --format gif", "bounce", "gif"),
    ("生成从1到256的动画，256帧gif", "生成从1到256的动画，256帧gif", "gif"),
    ("生成256 帧 GIF动画", "生成256 帧 GIF动画", "gif"),
    ("生成gif", "生成gif", "gif"),
    ("红色小球 GIF 动图", "红色小球 GIF 动图", "gif"),
    ("256帧gif --format png", "256帧gif", "png"),
    ("0帧gif -24帧gif 2.5帧gif", "0帧gif -24帧gif 2.5帧gif", ""),
    ("abc24帧gif 24帧giffy", "abc24帧gif 24帧giffy", ""),
    ("GIF lettering\nkeep this text", "GIF lettering\nkeep this text", ""),
    ("https://example.test/--format/gif", "https://example.test/--format/gif", ""),
    ("https://example.test/24帧gif.png", "https://example.test/24帧gif.png", ""),
    ("https://example.test/生成gif", "https://example.test/生成gif", ""),
])
def test_output_format_recognition_preserves_prompt_text(text, prompt, format):
    assert extract_output_format(text) == (prompt, format)


@pytest.mark.parametrize("option,format", [
    ("--format gif", "gif"), ("--output-format=GIF", "gif"), ("--output_format 'jpg'", "jpeg"),
])
@pytest.mark.parametrize("suffix", [
    "。保持背景静止。", "，保持背景静止。", ", keep background still.", ". Keep background still.",
    "；保持背景静止。", "; keep background still.", "！保持背景静止。", "! Keep background still.",
    "？保持背景静止。", "? Keep background still.", "、保持背景静止。", "。", ".", "...", "，", ",",
])
def test_output_format_punctuation_boundary_preserves_prompt(option, format, suffix):
    prompt, actual_format = extract_output_format(f"bounce {option}{suffix}")
    assert prompt == "bounce " + suffix
    assert actual_format == format


@pytest.mark.parametrize("prompt,original,expected", [
    ("256帧gif --format png", "256帧gif", "png"),
    ("256帧gif --format png", "256帧gif --format webp", "webp"),
    ("256 frame animation", "256帧gif", "gif"),
    ("256帧gif", "预设名", "gif"),
    ("16帧gif --format gif。 【cam:third】", "16帧gif --format gif", "gif"),
    ("bounce --format gif。", "bounce --format png，保持背景静止。", "png"),
    ("bounce --format png，保持背景静止。", "bounce --format gif。", "gif"),
])
def test_explicit_format_wins_over_inferred_format_across_prompt_expansion(prompt, original, expected):
    assert extract_output_format(prompt, original_text=original)[1] == expected


@pytest.mark.parametrize("prompt", [
    "生成从1到256的动画，256帧gif", "256帧gif 数字动画", "256 帧 GIF 数字动画", "256帧 GIF 数字动画",
])
@pytest.mark.parametrize("attached", [False, True])
def test_gif_frames_are_not_batch_counts(prompt, attached):
    assert extract_command_count(prompt, 10, allow_attached=attached, allow_trailing=True) == (prompt, 1)
    assert extract_command_count(prompt + " -c 2", 10, allow_attached=attached, allow_trailing=True) == (prompt, 2)


@pytest.mark.parametrize("option", [
    "--format", "--format=", "--format。", "--format=，", "--format=mp4", "--output-format invalid",
    "--format mp4。", "--format gif.png", "--format gif-extra", "--format giffy", "--format gif/png",
])
def test_invalid_output_format_is_rejected(option):
    with pytest.raises(ValueError, match="输出格式"):
        extract_output_format("bounce " + option)


def test_format_only_reply_reuses_quote_and_current_format_wins():
    merged = merge_quoted_prompt("--format gif --ar 1:1", "bounce --output-format png --ar 9:16")
    prompt, aspect, _ = parse_prompt_options(merged)
    assert extract_output_format(prompt) == ("bounce", "gif")
    assert aspect == "1:1"


def test_format_only_reply_preserves_quoted_text_next_to_format_punctuation():
    merged = merge_quoted_prompt("--format gif --ar 1:1", "bounce --format png，保持背景静止。 --ar 9:16")
    prompt, aspect, _ = parse_prompt_options(merged)
    assert extract_output_format(prompt) == ("bounce ，保持背景静止。", "gif")
    assert aspect == "1:1"


@pytest.mark.parametrize("entry", ["plain", "cos", "preset", "special_cos"])
@pytest.mark.parametrize("edit", [False, True])
def test_back_breeze_gif_prompt_survives_generation_workflow(tmp_path, entry, edit):
    async def run():
        original = BACK_BREEZE_GIF_PROMPT
        message, count = extract_command_count(original, 10, allow_attached=True, allow_trailing=True)
        prompt, aspect, resolution = parse_prompt_options(message)
        assert (count, aspect, resolution) == (1, "2:3", "1K")
        assert "GIF，保持本次人物、衣装和画风。" in prompt
        if entry == "preset":
            presets = ImagePresetManager(str(tmp_path / "presets"))
            presets.add("微风衣摆", original)
            preset_plugin = object.__new__(SelfieImagePlugin)
            preset_plugin.config = AICatConfig.from_dict({})
            preset_plugin.presets = presets
            original = "微风衣摆"
            prompt, aspect, resolution, _ = preset_plugin._expand_cos_user_text_with_preset(original)
            assert (aspect, resolution) == ("2:3", "1K")
        if entry != "plain":
            look = {"id": "fixture", "title": "fixture costume", "prompt": "蓝色外套，银色纽扣。"}
            if entry == "special_cos":
                look["mode"] = "special"
            action = build_cos_look_action(prompt, edit, camera="third", picker=lambda **_: look)
            assert "--format gif。" in action
            assert extract_output_format(action, original_text=original)[1] == "gif"
            prompt = build_selfie_builtin_prompt(action, language="zh", has_reference_image=edit)

        gif = image_bytes(frames=16)
        calls, records = [], []

        async def handler(request):
            payload = dict(await request.post()) if edit else await request.json()
            calls.append((request.path, payload))
            return web.json_response({"data": [{"b64_json": base64.b64encode(gif).decode()}]})

        async with image_server(handler) as base:
            plugin = SimpleNamespace(
                config=AICatConfig.from_dict({}),
                _select_healthy_generation_targets=lambda targets: (targets, []),
                _source_context=lambda *_args: {}, _record_task=records.append,
                _set_generation_stage=Mock(), _composition_metadata=lambda *_args: {},
                _save_reference_images_to_cache=lambda refs: [],
                _cleanup_image_cache_if_needed=lambda *_args: {},
                _prompt_en_needed=lambda *_args, **_kwargs: False,
                _audit_prompt=AsyncMock(return_value=(True, "")),
                _audit_output_images=AsyncMock(return_value=(True, "")),
                _save_cache_image=lambda data, prefix, mime: save_image_bytes(data, str(tmp_path), prefix=prefix, mime=mime),
                _cache_absolute_path=lambda path: path,
            )
            result = await run_image_generation_workflow(
                plugin, prompt, aspect, resolution,
                [ImageReference(image_bytes("JPEG", 1), "image/jpeg")] if edit else [],
                original_prompt=original, targets=[target(base)], generate_images=generate_image_with_fallback,
            )
        assert result["success"], result.get("error")
        assert len(calls) == 1
        endpoint, payload = calls[0]
        assert endpoint == ("/v1/images/edits" if edit else "/v1/images/generations")
        assert payload["output_format"] == "gif"
        assert int(payload["frame_count"]) == 16
        assert int(payload["frame_duration_ms"]) == 200
        assert int(payload["n"]) == 1
        assert payload["size"] == "1024x1536"
        assert "--format" not in payload["prompt"]
        assert "GIF，保持本次人物、衣装和画风。" in payload["prompt"]
        assert "双腿和脚踝不运动，脚底不滑过地面。" in payload["prompt"]
        assert "首尾衣料位置接近，循环柔和。" in payload["prompt"]
        assert "exactly 16 frames, 200 milliseconds" in payload["prompt"]
        for request in (result["request_data"], records[0]["request_data"]):
            assert request["output_format"] == "gif"
            assert request["frame_count"] == 16
            assert request["aspect_ratio"] == "2:3"
            assert request["resolution"] == "1K"
        assert len(result["files"]) == records[0]["count"] == 1
        assert Path(result["files"][0]).read_bytes() == gif

    asyncio.run(run())


@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("syntax", ["option", "frame_hint", "preset", "fallback", "clamped"])
def test_real_workflow_sends_format_and_keeps_animation_and_static_output(tmp_path, edit, syntax):
    async def run():
        gif, png = image_bytes(frames=256), image_bytes("PNG", 1)
        fallback = syntax in {"fallback", "clamped"}
        if fallback:
            cols, rows = gif_grid(256)
            sheet = Image.new("RGB", (cols * 32, rows * 32), "white")
            draw = ImageDraw.Draw(sheet)
            for index in range(256):
                x, y = index % cols * 32, index // cols * 32
                draw.rectangle((x + 2, y + 2, x + 29, y + 29), fill=(index, 110, 175))
                draw.rectangle((x + 4 + index % 16, y + 12, x + 6 + index % 16, y + 20), fill="black")
            buffer = BytesIO()
            sheet.save(buffer, "PNG")
            png = buffer.getvalue()
        calls, records = [], []
        prompt = "bounce --format gif" if syntax == "option" else "生成从1到256的动画，256帧gif"
        if syntax == "clamped":
            prompt = prompt.replace("256帧gif", "512帧gif")
        original = prompt
        if syntax == "preset":
            presets = ImagePresetManager(str(tmp_path / "presets"))
            presets.add("数字动画", prompt)
            preset_plugin = object.__new__(SelfieImagePlugin)
            preset_plugin.config = AICatConfig.from_dict({})
            preset_plugin.presets = presets
            original = "数字动画"
            prompt, _, _, _, _ = preset_plugin._resolve_image_preset(original, "", "")

        async def handler(request):
            if request.method == "GET":
                return web.Response(body=png, content_type="image/png")
            payload = dict(await request.post()) if edit else await request.json()
            calls.append((request.path, payload))
            outputs = [{"url": "/sheet.png"}]
            if not fallback:
                outputs.insert(0, {"b64_json": base64.b64encode(gif).decode()})
            return web.json_response({"data": outputs})

        async with image_server(handler) as base:
            chosen = target(base)
            plugin = SimpleNamespace(
                config=AICatConfig.from_dict({}),
                _select_healthy_generation_targets=lambda targets: (targets, []),
                _source_context=lambda *_args: {}, _record_task=records.append,
                _set_generation_stage=Mock(), _composition_metadata=lambda *_args: {},
                _save_reference_images_to_cache=lambda refs: [],
                _cleanup_image_cache_if_needed=lambda *_args: {},
                _prompt_en_needed=lambda *_args, **_kwargs: False,
                _audit_prompt=AsyncMock(return_value=(True, "")),
                _audit_output_images=AsyncMock(return_value=(True, "")),
                _save_cache_image=lambda data, prefix, mime: save_image_bytes(data, str(tmp_path), prefix=prefix, mime=mime),
                _cache_absolute_path=lambda path: path,
            )
            result = await run_image_generation_workflow(
                plugin, prompt, "1:1", "1K", [ImageReference(image_bytes("JPEG", 1), "image/jpeg")] if edit else [], original_prompt=original,
                targets=[chosen], generate_images=generate_image_with_fallback,
            )
        assert result["success"]
        assert len(calls) == 1
        endpoint, payload = calls[0]
        assert endpoint == ("/v1/images/edits" if edit else "/v1/images/generations")
        assert payload["output_format"] == "gif"
        expected_frames = 9 if syntax == "option" else 256
        assert payload["prompt"].startswith("bounce" if syntax == "option" else "生成从1到256的动画，256帧gif")
        assert f"exactly {expected_frames} frames, 200 milliseconds" in payload["prompt"]
        assert int(payload["frame_duration_ms"]) == 200
        if expected_frames <= 16:
            assert int(payload["frame_count"]) == expected_frames
        else:
            assert "frame_count" not in payload
        assert ("image[]" in payload) == edit
        assert result["request_data"]["output_format"] == "gif"
        assert result["request_data"]["frame_count"] == expected_frames
        assert result["request_data"]["frame_duration_ms"] == 200
        assert len(result["files"]) == records[0]["count"] == 2
        assert result["attempts"][-1]["image_count"] == 2
        path = Path(result["files"][0])
        assert path.suffix == ".gif"
        if fallback:
            gif = path.read_bytes()
            assert "gif_composition" in records[0]["stage_timings"]
        else:
            assert path.read_bytes() == gif
            assert "gif_composition" not in records[0]["stage_timings"]
        static_path = Path(result["files"][1])
        assert static_path.suffix == ".png" and static_path.read_bytes() == png
        assert base64.b64decode(records[0]["generated_image_sources"][0]["value"]) == gif
        assert records[0]["generated_image_sources"][1] == {"type": "url", "value": base + "/sheet.png"}
        delivery = ReferenceMediaMixin()
        delivery.config = plugin.config
        delivery._create_image_component = lambda file_path: file_path
        assert await delivery._generated_image_component(str(path), records[0]) == str(path)
        assert await delivery._generated_image_component(str(static_path), records[0]) == str(static_path)
        with Image.open(path) as opened:
            assert opened.n_frames == 256 and opened.info["loop"] == 0
            if fallback:
                assert all(frame.info["duration"] == 200 for frame in ImageSequence.Iterator(opened))

    asyncio.run(run())


@pytest.mark.parametrize("response", ["png", "single-frame-gif", "broken-gif"])
def test_gif_request_never_reports_static_or_broken_output_as_success(response):
    async def run():
        data = {"png": image_bytes("PNG", 1), "single-frame-gif": image_bytes(frames=1), "broken-gif": b"GIF89a"}[response]

        async def handler(_request):
            return web.json_response({"data": [{"b64_json": base64.b64encode(data).decode()}]})

        async with image_server(handler) as base, aiohttp.ClientSession() as session:
            result = await OpenAIImageAdapter(target(base), session).generate(ImageGenerateRequest(prompt="bounce", output_format="gif"))
        assert not result.images and not result.source_media
        assert "未返回多帧 GIF" in result.error

    asyncio.run(run())


@pytest.mark.parametrize("profile", ["flexible", "url", "edit"])
@pytest.mark.parametrize("frames", [9, 128])
def test_compatibility_retries_keep_gif_format(profile, frames):
    async def run():
        gif = image_bytes()
        calls = []

        async def handler(request):
            if request.method == "GET":
                return web.Response(body=gif, content_type="image/gif")
            payload = dict(await request.post()) if profile == "edit" else await request.json()
            calls.append(payload)
            if len(calls) == 1:
                error = "only supports response_format=url" if profile == "url" else "unsupported size parameter"
                return web.json_response({"error": {"message": error}}, status=400)
            if profile == "url":
                return web.json_response({"data": [{"url": "/output.gif"}]})
            return web.json_response({"data": [{"b64_json": base64.b64encode(gif).decode()}]})

        async with image_server(handler) as base, aiohttp.ClientSession() as session:
            result = await OpenAIImageAdapter(target(base), session).generate(ImageGenerateRequest(
                prompt="bounce", output_format="gif", frame_count=frames,
                resolution="2K" if profile == "flexible" else "1K",
                images=[ImageReference(image_bytes("PNG", 1))] if profile == "edit" else [],
            ))
        assert result.images == [gif] and not result.error
        assert len(calls) == 2 and all(item["output_format"] == "gif" for item in calls)
        assert all(int(item["frame_duration_ms"]) == 200 for item in calls)
        assert all(f"exactly {frames} frames" in item["prompt"] for item in calls)
        if frames <= 16:
            assert all(int(item["frame_count"]) == frames for item in calls)
        else:
            assert all("frame_count" not in item for item in calls)
        if profile == "url":
            assert calls[1]["response_format"] == "url"
            assert result.source_media == [{"type": "url", "value": base + "/output.gif"}]

    asyncio.run(run())


def test_default_static_request_does_not_add_output_format():
    adapter = OpenAIImageAdapter(target("http://example.test"), None)
    req = ImageGenerateRequest(prompt="portrait")
    assert "output_format" not in adapter.build_image_payload(req)
    assert "output_format" not in {options["name"] for options, _, _ in adapter._build_edit_form(req, "image[]")._fields}


def test_generated_frame_limit_is_separate_and_configurable():
    gif = image_bytes(frames=256)
    config = AICatConfig.from_dict({})
    assert image_geometry_error(gif, max_frames=image_validation_limits(config)[2]) == "too_many_frames"
    assert image_geometry_error(gif, max_frames=image_validation_limits(config, generated=True)[2]) == ""
    assert image_validation_limits(generated=True)[2] == 256
    assert image_geometry_error(image_bytes(frames=257), max_frames=image_validation_limits(config, generated=True)[2]) == "too_many_frames"
    config = AICatConfig.from_dict({"image": {"max_generated_animation_frames": 8}})
    assert image_geometry_error(gif, max_frames=image_validation_limits(config, generated=True)[2]) == "too_many_frames"


@pytest.mark.parametrize("provider,format", [("openai", "mp4"), ("gemini", "gif")])
def test_invalid_format_or_protocol_stops_before_contacting_provider(provider, format):
    chosen = target("https://example.test")
    chosen.provider_type = provider
    generate = AsyncMock()
    plugin = SimpleNamespace(
        _select_healthy_generation_targets=lambda targets: (targets, []),
        _source_context=lambda *_args: {}, _record_task=Mock(), _set_generation_stage=Mock(),
    )
    result = asyncio.run(run_image_generation_workflow(
        plugin, f"bounce --format {format}", "1:1", "1K", [], targets=[chosen], generate_images=generate,
    ))
    assert not result["success"] and result["stage"] == "output_format"
    generate.assert_not_awaited()


def test_record_compaction_and_retry_keep_output_format():
    record = compact_generation_record({
        "id": "record", "media_type": "image", "request_prompt": "bounce 9帧gif", "prompt": "bounce 9帧gif",
        "request_data": {"output_format": "gif", "frame_count": 128, "frame_duration_ms": 200, "channel": "test", "model": "gpt-image-2.6"},
        "stage_timings": {"gif_composition": 0.2},
    })
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({})
    plugin.get_record_for_web = lambda _id: record
    plugin._record_retry_reference_data_urls = lambda _record: []
    payload = plugin.build_record_retry_payload("record")
    assert record["request_data"]["output_format"] == "gif"
    assert extract_output_format(payload["prompt"])[1] == "gif"
    assert gif_frames_from_prompt(payload["prompt"]) == 128
    assert record["request_data"]["frame_duration_ms"] == 200
    assert record["stage_timings"]["gif_composition"] == 0.2


def test_hidden_preview_keeps_256_animation_frames(tmp_path, monkeypatch):
    async def run():
        gif = image_bytes(frames=256)
        path = tmp_path / "animation.gif"
        path.write_bytes(gif)
        delivery = ReferenceMediaMixin()
        delivery.config = AICatConfig.from_dict({"image": {"enable_preview_hidden": True}})
        monkeypatch.setattr("astrbot_plugin_selfie_image.features.reference_media.Image", SimpleNamespace(fromBytes=lambda data: data))
        data = await delivery._generated_image_component(str(path), {})
        with Image.open(BytesIO(data)) as output, Image.open(BytesIO(gif)) as original:
            assert output.n_frames == 257 and output.info["default_image"]
            for index in range(256):
                output.seek(index + 1)
                original.seek(index)
                assert output.convert("RGBA").tobytes() == original.convert("RGBA").tobytes()
                assert output.info["duration"] == original.info["duration"]

    asyncio.run(run())
