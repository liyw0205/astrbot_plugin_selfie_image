"""Original NAI metadata takes precedence over visual prompt reconstruction."""

import asyncio
import json
import struct
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, PngImagePlugin

from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.features.reference_collector import ReferenceCollector
from astrbot_plugin_selfie_image.generation.reverse_prompt import reverse_prompt_reply_parts
from astrbot_plugin_selfie_image.nai.reference import MAX_PROMPT_LENGTH, read_nai_prompt_metadata
from test_prompt_lookup import Event, compress, plugin, sample_image


def metadata_image(*, payload=None, description="", software="NovelAI", image=None, format="PNG", encoding="ascii"):
    output = BytesIO()
    image = image or Image.new("RGB", (2, 2))
    if format == "PNG":
        info = PngImagePlugin.PngInfo()
        if software:
            info.add_text("Software", software)
        if description:
            info.add_text("Description", description)
        if payload is not None:
            info.add_text("Comment", json.dumps(payload) if not isinstance(payload, str) else payload)
        image.save(output, format=format, pnginfo=info)
    else:
        exif = Image.Exif()
        exif[305] = software
        text = json.dumps(payload)
        exif[37510] = b"ASCII\0\0\0" + text.encode() if encoding == "ascii" else b"UNICODE\0" + text.encode("utf-16")
        image.save(output, format=format, exif=exif)
    return output.getvalue()


def run_command(host, *, requirements="", nai=True):
    async def run():
        method = host.cmd_view_nai_prompt if nai else host.cmd_reverse_image_prompt
        return [part async for part in method(Event(), requirements)]
    return asyncio.run(run())


def set_references(host, *images):
    host._event_reference_images_with_stats = AsyncMock(return_value=([ImageReference(data=data) for data in images], len(images), 0))
    host._reverse_nai_image_prompt_with_llm = AsyncMock(return_value={"prompt": "vision prompt", "negative_prompt": "vision negative"})
    host._organize_text_prompt_with_llm = AsyncMock(return_value={"prompt": "edited prompt", "negative_prompt": "edited negative"})


def test_standard_nai_metadata_preserves_original_controls_and_weights():
    prompt = "artist:original, 1.2::blue dress, long hair::, {{best quality}}, 1girl\nstanding"
    negative = "lowres, [bad hands], 0.8::text::"
    result = read_nai_prompt_metadata(metadata_image(payload={"prompt": prompt, "uc": negative}))
    assert result == {"prompt_source": "metadata", "metadata_source": "png_comment", "prompt": prompt,
        "negative_prompt": negative, "character_prompts": []}


@pytest.mark.parametrize("format", ["PNG", "JPEG", "WEBP"])
@pytest.mark.parametrize("encoding", ["ascii", "unicode"])
def test_nai_exif_comment_with_software_marker(format, encoding):
    if format == "PNG":
        exif = Image.Exif()
        exif[305] = "NovelAI"
        text = json.dumps({"prompt": "1girl", "uc": "lowres"})
        exif[37510] = b"ASCII\0\0\0" + text.encode() if encoding == "ascii" else b"UNICODE\0" + text.encode("utf-16")
        stream = BytesIO()
        Image.new("RGB", (2, 2)).save(stream, format="PNG", exif=exif)
        data = stream.getvalue()
    else:
        data = metadata_image(payload={"prompt": "1girl", "uc": "lowres"}, format=format, encoding=encoding)
    result = read_nai_prompt_metadata(data)
    assert result["metadata_source"] == "exif_comment"
    assert result["prompt"] == "1girl"
    assert result["negative_prompt"] == "lowres"


def v4_payload(base="2girls, garden"):
    return {"prompt": "outdated legacy prompt", "uc": "outdated legacy negative",
        "v4_prompt": {"caption": {"base_caption": base, "char_captions": [
            {"char_caption": "red hair, {red dress}"}, {"char_caption": "blue hair, blue dress"}]}},
        "v4_negative_prompt": {"caption": {"base_caption": "bad anatomy", "char_captions": [
            {"char_caption": "hat"}, {"char_caption": "glasses"}]}}}


def test_v4_captions_preserve_both_directions_and_character_order():
    result = read_nai_prompt_metadata(metadata_image(payload=v4_payload(), software=""))
    assert result["prompt"] == "2girls, garden"
    assert result["negative_prompt"] == "bad anatomy"
    assert result["character_prompts"] == [
        {"prompt": "red hair, {red dress}", "negative_prompt": "hat"},
        {"prompt": "blue hair, blue dress", "negative_prompt": "glasses"}]


def test_unmarked_legacy_nai_requires_recognizable_generation_fields():
    data = metadata_image(payload={"prompt": "1girl", "uc": "lowres", "seed": 1, "steps": 28}, software="")
    assert read_nai_prompt_metadata(data)["negative_prompt"] == "lowres"


@pytest.mark.parametrize("payload", ["not JSON", [], {"prompt": "ordinary caption"},
    {"prompt": "SD prompt", "negative_prompt": "lowres", "seed": 1, "steps": 28},
    {"prompt": "", "uc": "negative only"}, {"prompt": ["bad type"], "uc": "lowres"},
    {"prompt": "1girl", "uc": ["bad type"]},
    {"prompt": "x" * (MAX_PROMPT_LENGTH + 1), "uc": "lowres"}])
def test_invalid_or_non_nai_metadata_does_not_become_original_prompt(payload):
    assert read_nai_prompt_metadata(metadata_image(payload=payload, software="")) == {}


def test_description_requires_nai_marker_and_does_not_fabricate_negative():
    assert read_nai_prompt_metadata(metadata_image(description="ordinary caption", software="")) == {}
    result = read_nai_prompt_metadata(metadata_image(description="artist:a, {{1girl}}"))
    assert result["metadata_source"] == "nai_description"
    assert result["prompt"] == "artist:a, {{1girl}}"
    assert result["negative_prompt"] == ""
    assert read_nai_prompt_metadata(b"not an image") == {}


def test_direct_read_skips_all_models_and_keeps_two_final_messages(plugin):
    data = metadata_image(payload={"prompt": "artist:a, {1girl}", "uc": "lowres"})
    set_references(plugin, data)
    plugin._prompt_record_by_code = Mock(side_effect=AssertionError("no code lookup"))
    result = run_command(plugin)
    assert len(result) == 3
    assert "图片元数据" in result[1] and "LLM" not in result[1]
    assert "图片风格" not in result[1] and "服饰细节" not in result[1]
    assert result[2] == "artist:a, {1girl}\n\nlowres"
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()
    plugin._organize_text_prompt_with_llm.assert_not_awaited()
    saved = plugin._reverse_prompt_rows()[0]
    assert saved["prompt_details"]["prompt_source"] == "metadata"
    assert saved["negative_prompt"] == "lowres"
    assert reverse_prompt_reply_parts(saved)[1] == ("artist:a, {1girl}", "lowres")
    del plugin._prompt_reverse_records
    restored = plugin._reverse_prompt_by_code(Event(), saved["image_code"])
    assert restored == saved
    assert "图片元数据" in reverse_prompt_reply_parts(restored)[0]


def test_v4_character_prompts_are_in_one_body_not_the_description(plugin):
    set_references(plugin, metadata_image(payload=v4_payload()))
    result = run_command(plugin)
    assert len(result) == 3
    assert "red hair" not in result[1]
    assert all(text in result[2] for text in ("2girls, garden", "bad anatomy", "red hair, {red dress}", "hat", "blue hair, blue dress", "glasses"))
    assert result[2].index("red hair") < result[2].index("blue hair")
    assert "角色 1" in result[2] and "角色 2" in result[2]
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


def test_character_only_metadata_does_not_require_fake_main_prompt(plugin):
    payload = v4_payload("")
    payload.pop("prompt")
    set_references(plugin, metadata_image(payload=payload))
    result = run_command(plugin)
    assert len(result) == 3 and "图片元数据" in result[1]
    assert "red hair" in result[2]
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


def test_missing_metadata_uses_existing_vision_and_requirements(plugin):
    data = sample_image()
    set_references(plugin, data)
    result = run_command(plugin, requirements="只描述姿势")
    assert "LLM 反推" in result[1]
    assert result[2] == "vision prompt\n\nvision negative"
    plugin._reverse_nai_image_prompt_with_llm.assert_awaited_once_with(plugin._reverse_nai_image_prompt_with_llm.await_args.args[0], data, requirements="只描述姿势")
    plugin._organize_text_prompt_with_llm.assert_not_awaited()


def test_extra_requirements_edit_metadata_as_text_without_vision(plugin):
    set_references(plugin, metadata_image(payload=v4_payload()))
    result = run_command(plugin, requirements="把红裙换成白裙")
    assert "整理编号" in result[1] and "图片元数据" in result[1] and "非原始提示词" in result[1]
    assert result[2] == "edited prompt\n\nedited negative"
    plugin._organize_text_prompt_with_llm.assert_awaited_once()
    source = json.loads(plugin._organize_text_prompt_with_llm.await_args.args[1])
    assert source["negative_prompt"] == "bad anatomy"
    assert source["character_prompts"][0]["prompt"] == "red hair, {red dress}"
    assert plugin._organize_text_prompt_with_llm.await_args.kwargs == {"nai": True, "requirements": "把红裙换成白裙"}
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


def test_same_image_original_alternate_is_read_before_vision(plugin):
    with Image.open(BytesIO(sample_image())) as image:
        original = metadata_image(payload={"prompt": "1girl, original", "uc": "lowres"}, image=image)
    set_references(plugin, compress(original), original)
    result = run_command(plugin)
    assert "图片元数据" in result[1] and "original" in result[2]
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


def test_unrelated_later_image_metadata_cannot_replace_first_image(plugin):
    first = sample_image(1)
    with Image.open(BytesIO(sample_image(2))) as image:
        unrelated = metadata_image(payload={"prompt": "unrelated original", "uc": "lowres"}, image=image)
    set_references(plugin, first, unrelated)
    result = run_command(plugin)
    assert "LLM 反推" in result[1] and "unrelated" not in result[2]
    assert plugin._reverse_nai_image_prompt_with_llm.await_args.args[1] == first


def test_plain_reverse_command_keeps_vision_even_with_nai_metadata(plugin):
    data = metadata_image(payload={"prompt": "1girl", "uc": "lowres"})
    set_references(plugin, data)
    result = run_command(plugin, nai=False)
    assert "LLM 反推" in result[1]
    plugin._reverse_image_prompt_with_llm.assert_awaited_once()
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


@pytest.mark.parametrize("payload", [
    {"prompt": "1girl", "uc": ["invalid"]},
    {"prompt": "x" * (MAX_PROMPT_LENGTH + 1)},
    {"prompt": "1girl", "uc": "x" * (MAX_PROMPT_LENGTH + 1)},
    {"prompt": "1girl", "v4_prompt": {"caption": {"char_captions": [None]}}},
    {"prompt": "1girl", "v4_negative_prompt": {"caption": {"char_captions": "not a list"}}},
    {"prompt": "1girl", "v4_prompt": {"caption": {"char_captions": [{"char_caption": "1girl"}] * 17}}},
])
def test_marked_nai_corrupt_or_oversized_fields_fall_back_without_truncation(payload):
    assert read_nai_prompt_metadata(metadata_image(payload=payload)) == {}


def test_compressed_international_png_text_after_image_data_is_read_without_pixels(monkeypatch):
    metadata = PngImagePlugin.PngInfo()
    metadata.add_itxt("Software", "NovelAI", zip=True)
    metadata.add_itxt("Comment", json.dumps({"prompt": "1girl, {blue dress}", "uc": "lowres"}), zip=True)
    stream = BytesIO()
    Image.new("RGB", (2, 2)).save(stream, format="PNG", pnginfo=metadata)
    data = stream.getvalue()
    # Relocate complete, CRC-preserved text chunks after IDAT, which PNG permits.
    text_chunks, other_chunks = [], []
    offset = 8
    while offset < len(data):
        length = struct.unpack_from(">I", data, offset)[0]
        chunk = data[offset:offset + length + 12]
        (text_chunks if data[offset + 4:offset + 8] == b"iTXt" else other_chunks).append(chunk)
        offset += length + 12
    relocated = data[:8] + b"".join(other_chunks[:-1] + text_chunks + other_chunks[-1:])
    monkeypatch.setattr(Image.Image, "load", Mock(side_effect=AssertionError("metadata must not decode pixels")))
    result = read_nai_prompt_metadata(relocated)
    assert result["prompt"] == "1girl, {blue dress}"
    assert result["negative_prompt"] == "lowres"


def test_v4_missing_negative_character_rows_preserves_positions():
    payload = v4_payload()
    payload["v4_negative_prompt"]["caption"]["char_captions"] = [{"char_caption": "hat"}]
    result = read_nai_prompt_metadata(metadata_image(payload=payload))
    assert [row["negative_prompt"] for row in result["character_prompts"]] == ["hat", ""]


def test_real_quoted_collector_keeps_original_alternate_metadata(plugin, tmp_path):
    del plugin._event_reference_images
    del plugin._event_reference_images_with_stats
    plugin.config = AICatConfig.from_dict({})
    with Image.open(BytesIO(sample_image())) as image:
        original = metadata_image(payload={"prompt": "1girl, original", "uc": "lowres"}, image=image)
    original_path, compressed_path = tmp_path / "original.png", tmp_path / "compressed.jpg"
    original_path.write_bytes(original)
    compressed_path.write_bytes(compress(original))
    event = Event()
    event.message_obj = SimpleNamespace(message=[{"type": "reply", "message": [
        {"type": "image", "data": {"file": str(compressed_path), "url": str(original_path)}}]}])
    plugin._reference_collector = AsyncMock(return_value=ReferenceCollector(max_bytes=10 * 1024 * 1024, include_image_alternates=True))
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock()
    async def run():
        return [part async for part in plugin.cmd_view_nai_prompt(event)]
    result = asyncio.run(run())
    assert len(result) == 3 and "图片元数据" in result[1]
    assert result[2] == "1girl, original\n\nlowres"
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


def test_metadata_text_edit_failure_is_not_retried_or_replaced_by_vision(plugin):
    set_references(plugin, metadata_image(payload={"prompt": "1girl", "uc": "lowres"}))
    plugin._organize_text_prompt_with_llm.side_effect = RuntimeError("text model failed")
    result = run_command(plugin, requirements="白裙")
    assert "text model failed" in result[-1]
    assert "暂时无法整理提示词" in result[-1]
    assert plugin._reverse_prompt_rows() == []
    plugin._organize_text_prompt_with_llm.assert_awaited_once()
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()
