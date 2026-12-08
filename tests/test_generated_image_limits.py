"""Output budgets must not reuse reference-upload restrictions."""

import asyncio
import base64
import json
import struct
import zlib
from io import BytesIO
from types import SimpleNamespace

from PIL import Image
import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import (
    BaseImageAdapter,
    ImageGenerateRequest,
    NovelAIImageAdapter,
    OpenAIImageAdapter,
)
from astrbot_plugin_selfie_image.core.utils import image_geometry_error, image_validation_limits
from test_novelai_native import Session as NovelAISession


@pytest.fixture(scope="module")
def large_png():
    buffer = BytesIO()
    Image.new("RGB", (3072, 3072), (23, 104, 164)).save(buffer, "PNG", compress_level=0)
    image = buffer.getvalue()
    assert len(image) > 25 * 1024 * 1024
    with Image.open(BytesIO(image)) as opened:
        opened.verify()
    return image


def target():
    return SimpleNamespace(extra={}, proxy="", timeout=30)


@pytest.mark.parametrize("adapter_type", [BaseImageAdapter, OpenAIImageAdapter])
def test_default_output_budget_accepts_large_base64_png(large_png, adapter_type):
    payload = {"data": [{"b64_json": base64.b64encode(large_png).decode("ascii")}]}
    adapter = adapter_type(target(), object())
    request = ImageGenerateRequest(prompt="portrait")
    if adapter_type is OpenAIImageAdapter:
        result = asyncio.run(adapter._result_from_openai_images_data(payload, request, ""))
    else:
        result = asyncio.run(adapter.result_from_response(payload, request, "", detailed_error=True))
    assert not result.error
    assert result.images == [large_png]


@pytest.mark.parametrize("content_length", [False, True])
def test_default_response_budget_covers_base64_expansion(large_png, content_length):
    payload = {"data": [{"b64_json": base64.b64encode(large_png).decode("ascii")}]}
    body = json.dumps(payload).encode("utf-8")
    assert len(body) > 32 * 1024 * 1024

    async def chunks(size):
        for offset in range(0, len(body), size):
            yield body[offset:offset + size]

    response = SimpleNamespace(
        status=200, charset="utf-8", headers={"content-length": str(len(body))} if content_length else {},
        content=SimpleNamespace(iter_chunked=chunks),
    )
    parsed, error = asyncio.run(BaseImageAdapter(target(), object()).response_json_or_error(response))
    assert not error
    assert parsed == payload


def test_default_output_budget_accepts_large_url_png(large_png):
    class Response:
        status = 200
        headers = {"content-type": "image/png", "content-length": str(len(large_png))}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def iter_chunked(self, size):
            for offset in range(0, len(large_png), size):
                yield large_png[offset:offset + size]

        @property
        def content(self):
            return self

    session = SimpleNamespace(get=lambda *_args, **_kwargs: Response())
    result = asyncio.run(BaseImageAdapter(target(), session).result_from_response(
        {"data": [{"url": "https://cdn.test/large.png"}]}, ImageGenerateRequest(prompt="portrait"), "",
    ))
    assert not result.error
    assert result.images == [large_png]


def test_default_novelai_output_budget_accepts_large_binary_png(large_png):
    from astrbot_plugin_selfie_image.core.models import ImageModelTarget

    chosen = ImageModelTarget("test", "novelai", "https://native.test/ai/generate-image", "test", "nai", 30)
    result = asyncio.run(NovelAIImageAdapter(chosen, NovelAISession(large_png)).generate(
        ImageGenerateRequest(prompt="portrait"),
    ))
    assert not result.error
    assert result.images == [large_png]


@pytest.mark.parametrize("kind", ["size", "base64", "format"])
@pytest.mark.parametrize("detailed_error", [False, True])
def test_inline_failure_reports_actual_stage_without_payload(kind, detailed_error):
    raw = b"\x89PNG\r\n\x1a\n" + b"0" * 128 if kind == "size" else b"not an image" * 20
    encoded = "A" * 101 if kind == "base64" else base64.b64encode(raw).decode("ascii")
    result = asyncio.run(BaseImageAdapter(target(), object()).result_from_response(
        {"data": [{"b64_json": encoded}]},
        ImageGenerateRequest(prompt="portrait", max_image_bytes=32 if kind == "size" else 1024),
        "", detailed_error=detailed_error,
    ))
    assert not result.images
    assert {"size": "超过", "base64": "解码失败", "format": "不是图片"}[kind] in result.error
    assert encoded not in result.error
    assert "返回预览" not in result.error
    if kind != "base64":
        assert "解码失败" not in result.error


def test_reference_geometry_settings_do_not_limit_generated_output():
    config = AICatConfig.from_dict({"image": {
        "max_image_dimension": 1024, "max_image_pixels": 1_048_576, "max_animation_frames": 1,
    }})
    assert image_validation_limits(config) == (1024, 1_048_576, 1)
    dimension, pixels, frames = image_validation_limits(config, generated=True)
    assert dimension >= 24_576
    assert pixels >= 8192 * 12_288
    assert frames == 256
    assert ImageGenerateRequest(prompt="portrait").max_image_bytes >= 512 * 1024 * 1024


def test_generated_geometry_still_has_resource_ceiling():
    dimension, pixels, frames = image_validation_limits(generated=True)
    buffer = BytesIO()
    Image.new("1", (dimension + 1, 1)).save(buffer, "PNG")
    assert image_geometry_error(
        buffer.getvalue(), max_dimension=dimension, max_pixels=pixels, max_frames=frames,
    ) == "too_large_dimensions"


def test_pillow_pixel_bomb_is_not_treated_as_an_unrecognized_fixture():
    buffer = BytesIO()
    Image.new("1", (1, 1)).save(buffer, "PNG")
    header = bytearray(buffer.getvalue())
    # Header-only inspection must reject this before any pixel allocation.
    header[16:24] = struct.pack(">II", 32_000, 32_000)
    header[29:33] = struct.pack(">I", zlib.crc32(header[12:29]))
    dimension, pixels, frames = image_validation_limits(generated=True)
    assert image_geometry_error(
        bytes(header), max_dimension=dimension, max_pixels=pixels, max_frames=frames,
    ) == "too_many_pixels"


def test_failed_mixed_response_does_not_echo_base64_payload():
    encoded = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 128).decode("ascii")
    result = asyncio.run(BaseImageAdapter(target(), object()).result_from_response(
        {"data": [{"b64_json": encoded}, {"url": "https://cdn.test/unavailable.png"}]},
        ImageGenerateRequest(prompt="portrait", max_image_bytes=32), "", detailed_error=True,
    ))
    assert not result.images
    assert "超过" in result.error
    assert "返回预览" not in result.error
    assert encoded not in result.error
