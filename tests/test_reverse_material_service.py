"""Offline parser-to-organizer regressions, with I/O and model boundaries mocked."""

import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, PngImagePlugin

from astrbot_plugin_selfie_image.generation import reverse_material_service as service
from astrbot_plugin_selfie_image.generation.forward_materials import (
    ForwardMaterialError, parse_forward_materials,
)


def png(color="red", *, metadata=False):
    stream = BytesIO()
    info = PngImagePlugin.PngInfo()
    if metadata:
        info.add_text("Software", "NovelAI")
        info.add_text("Comment", json.dumps({"prompt": "1girl, red dress", "uc": "lowres"}))
    with Image.new("RGB", (20, 20), color) as image:
        image.save(stream, "PNG", pnginfo=info)
    return stream.getvalue()


def picture(file="expired.image", url="https://original"):
    return {"type": "image", "data": {"file": file, "url": url}}


def bundle(*messages):
    nodes = [{"type": "node", "data": {"content": list(parts)}} for parts in messages]
    event = SimpleNamespace(message_obj=SimpleNamespace(message=[{"type": "forward", "data": {"content": nodes}}]))
    return parse_forward_materials(event)


def host():
    def save(_event, image, prompt, *, prompt_format="plain", details=None):
        row = {"image_code": "ABC234", "prompt": prompt, "prompt_format": prompt_format,
               "prompt_details": details or {}, "negative_prompt": (details or {}).get("negative_prompt", "")}
        if image is None:
            row["input_type"] = "text"
        return row

    return SimpleNamespace(
        config=SimpleNamespace(image_max_image_size_mb=10),
        _deduplicate_image_references=lambda refs: list({ref.data: ref for ref in refs}.values()),
        _save_reverse_prompt=Mock(side_effect=save),
        _reverse_image_prompt_with_llm=AsyncMock(return_value={"prompt": "图片提示词"}),
        _reverse_nai_image_prompt_with_llm=AsyncMock(return_value={"prompt": "1girl", "negative_prompt": "lowres"}),
        _organize_text_prompt_with_llm=AsyncMock(return_value={"prompt": "整理结果"}),
        _call_auxiliary_model=AsyncMock(return_value=json.dumps({"prompt": "结合图文的提示词"}, ensure_ascii=False)),
    )


def run(plugin, materials, **kwargs):
    async def collect():
        return [output async for output in service.organize_forward_messages(plugin, object(), materials, **kwargs)]
    return asyncio.run(collect())


@pytest.mark.parametrize("file_failure", [None, OSError("file id is not a local path")])
def test_same_picture_file_failure_uses_url_and_produces_one_prompt(monkeypatch, file_failure):
    data = png()
    fetch = AsyncMock(side_effect=[file_failure, (data, "image/png")])
    monkeypatch.setattr(service, "fetch_image_source", fetch)
    plugin = host()

    outputs = run(plugin, bundle([picture()]))

    assert len(outputs) == 1
    assert [args.args[0] for args in fetch.await_args_list] == ["expired.image", "https://original"]
    plugin._reverse_image_prompt_with_llm.assert_awaited_once()
    assert plugin._reverse_image_prompt_with_llm.await_args.args[1] == data
    plugin._save_reverse_prompt.assert_called_once()


def test_parser_preserves_each_image_and_its_alternates_as_a_group():
    materials = bundle([picture("file-a.image", "https://a"), picture("file-b.image", "https://b")])
    message = materials.messages[0]
    assert message.image_groups == [["file-a.image", "https://a"], ["file-b.image", "https://b"]]
    assert message.image_sources == ["file-a.image", "https://a", "file-b.image", "https://b"]


def test_pure_text_forward_message_uses_text_organizer_without_image_io(monkeypatch):
    fetch = AsyncMock(side_effect=AssertionError("pure text must not download images"))
    monkeypatch.setattr(service, "fetch_image_source", fetch)
    plugin = host()
    materials = bundle([{"type": "text", "data": {"text": "这是一条纯文字消息"}}])

    outputs = run(plugin, materials)

    assert len(outputs) == 1
    assert outputs[0][0].startswith("消息 1\n整理编号：ABC234")
    assert outputs[0][1] == ("整理结果",)
    plugin._organize_text_prompt_with_llm.assert_awaited_once()
    assert plugin._organize_text_prompt_with_llm.await_args.args[1] == "这是一条纯文字消息"
    fetch.assert_not_awaited()
    plugin._save_reverse_prompt.assert_called_once()


def test_messages_keep_independent_images_and_associated_text(monkeypatch):
    red, blue = png("red"), png("blue")
    fetch = AsyncMock(side_effect=[(red, "image/png"), (red, "image/png"),
                                  (red, "image/png"), (red, "image/png"),
                                  (blue, "image/png"), (blue, "image/png")])
    monkeypatch.setattr(service, "fetch_image_source", fetch)
    plugin = host()
    plugin._reverse_image_prompt_with_llm.side_effect = [
        {"prompt": "red one"}, {"prompt": "red two"}, {"prompt": "blue"},
    ]
    materials = bundle(
        [picture("r1", "https://r1"), picture("r2", "https://r2"), {"type": "text", "data": {"text": "caption one"}}],
        [picture("b1", "https://b1"), {"type": "text", "data": {"text": "caption two"}}],
    )

    outputs = run(plugin, materials)

    assert len(outputs) == 3
    assert [output[0].splitlines()[0] for output in outputs] == [
        "消息 1 · 图片 1", "消息 1 · 图片 2", "消息 2 · 图片 1",
    ]
    calls = plugin._call_auxiliary_model.await_args_list
    assert [json.loads(call.args[1].rsplit("\n", 1)[1]) for call in calls] == [
        {"source_text": "caption one"}, {"source_text": "caption one"}, {"source_text": "caption two"},
    ]
    assert [call.kwargs["images"] for call in calls] == [[red], [red], [blue]]
    assert plugin._save_reverse_prompt.call_count == 3


def test_message_selection_limits_work_to_selected_message_and_image(monkeypatch):
    red, blue = png("red"), png("blue")
    fetch = AsyncMock(side_effect=[None, (blue, "image/png")])
    monkeypatch.setattr(service, "fetch_image_source", fetch)
    plugin = host()
    materials = bundle(
        [{"type": "text", "data": {"text": "first only"}}, picture("not-read", "https://unused-a")],
        [{"type": "text", "data": {"text": "second caption"}}, picture("bad", "https://selected")],
    ).select(2)

    outputs = run(plugin, materials)

    assert len(outputs) == 1 and outputs[0][0].startswith("消息 2 · 图片 1")
    assert [call.args[0] for call in fetch.await_args_list] == ["bad", "https://selected"]
    assert json.loads(plugin._call_auxiliary_model.await_args.args[1].rsplit("\n", 1)[1]) == {
        "source_text": "second caption",
    }
    assert plugin._save_reverse_prompt.call_count == 1


def test_nai_metadata_is_used_once_for_one_picture_not_each_alternate(monkeypatch):
    metadata = png(metadata=True)
    # Both successful representations are alternatives of the same component;
    # metadata is found on the second candidate and only one result is saved.
    fetch = AsyncMock(side_effect=[(png("red"), "image/png"), (metadata, "image/png")])
    monkeypatch.setattr(service, "fetch_image_source", fetch)
    plugin = host()
    materials = bundle([picture("compressed.image", "https://original")])

    outputs = run(plugin, materials, nai=True)

    assert len(outputs) == 1
    assert "图片元数据读取结果" in outputs[0][0]
    assert outputs[0][1] == ("1girl, red dress", "lowres")
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()
    plugin._organize_text_prompt_with_llm.assert_not_awaited()
    plugin._save_reverse_prompt.assert_called_once()


def test_all_alternates_failed_is_error_but_later_independent_image_not_used_as_substitute(monkeypatch):
    fetch = AsyncMock(side_effect=[None, OSError("missing")])
    monkeypatch.setattr(service, "fetch_image_source", fetch)
    materials = bundle([picture("failed-file", "https://failed"), picture("later-file", "https://later")])
    plugin = host()

    with pytest.raises(ForwardMaterialError) as caught:
        run(plugin, materials)

    assert caught.value.code == "image_unavailable"
    assert [call.args[0] for call in fetch.await_args_list] == ["failed-file", "https://failed"]
    plugin._save_reverse_prompt.assert_not_called()


def test_multiple_pure_text_forward_messages_are_organized_together():
    plugin = host()
    plugin._organize_text_prompt_with_llm.return_value = {
        "prompt": "1girl, solo, silver hair", "negative_prompt": "lowres",
    }
    materials = bundle(
        [{"type": "text", "data": {"text": "主正向提示词："}}],
        [{"type": "text", "data": {"text": "1girl, solo"}}],
        [{"type": "text", "data": {"text": "主负向提示词：lowres"}}],
    )

    outputs = run(plugin, materials, nai=True)

    assert len(outputs) == 1
    assert outputs[0][0].startswith("消息 1-3\n整理编号：ABC234")
    plugin._organize_text_prompt_with_llm.assert_awaited_once()
    source_text = plugin._organize_text_prompt_with_llm.await_args.args[1]
    assert "主正向提示词" in source_text
    assert "1girl, solo" in source_text
    assert "主负向提示词" in source_text
    assert source_text == materials.text
    plugin._save_reverse_prompt.assert_called_once()
