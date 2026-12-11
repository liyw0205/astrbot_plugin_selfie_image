"""Prompt lookup across transport conversion, restart and concurrent delivery."""

import asyncio
import copy
import hashlib
import json
import random
import re
import shutil
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from PIL import Image, ImageDraw, PngImagePlugin

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.core.utils import (
    prompt_reference_image_data,
    save_json_file,
    summarize_record_for_list,
)
from astrbot_plugin_selfie_image.features.reference_media import _generated_image_info_text
from astrbot_plugin_selfie_image.generation.prompt_lookup import (
    CODE_PATTERN, fingerprint_distance, image_fingerprint, new_image_code, record_final_prompt,
)
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.webui.services import record_matches_query


class Chain(list):
    def message(self, text):
        self.append(text)
        return self


class Event:
    user_id = "u1"
    group_id = "g1"
    role = "member"
    message_str = ""
    unified_msg_origin = "qq:group:g1"

    def __init__(self):
        self.sent = []

    def plain_result(self, text):
        return text

    def chain_result(self, components):
        return Chain(components)

    async def send(self, message):
        self.sent.append(message)
        return {"data": {"message_id": 700 + len(self.sent)}}


def test_retry_prompt_lookup_returns_copyable_prompt_without_extra_labels():
    record = {
        "original_prompt": "base prompt",
        "request_data": {
            "retry_mode": "retry_img2img",
            "request_prompt": "base prompt\n\nfeedback correction block",
        },
    }
    assert record_final_prompt(record) == "base prompt\n\nfeedback correction block"


@pytest.fixture
def plugin(tmp_path):
    obj = object.__new__(SelfieImagePlugin)
    obj.data_dir = str(tmp_path)
    obj.generated_dir = str(tmp_path / "images")
    Path(obj.generated_dir).mkdir()
    obj.records_path = str(tmp_path / "records.json")
    obj.records_db_path = str(tmp_path / "records.sqlite3")
    obj._records_lock = threading.RLock()
    obj._records = []
    obj._record_seq = 0
    obj._send_failures = {}
    obj._send_failures_lock = threading.RLock()
    obj.config = SimpleNamespace(image_record_keep_limit=1000)
    obj._permission_denied_message = lambda _event: ""
    obj._record_bot_image_context = lambda *_args: None
    obj._create_image_component = lambda path: ("image", path)
    obj._event_reference_images = AsyncMock(return_value=[])
    async def reference_stats(event, **kwargs):
        refs = await obj._event_reference_images(event, **kwargs)
        return refs, len(refs), 0

    obj._event_reference_images_with_stats = AsyncMock(side_effect=reference_stats)
    obj._reverse_image_prompt_with_llm = AsyncMock(return_value="reversed prompt")
    return obj


def sample_image(seed=1):
    rng = random.Random(seed)
    image = Image.new("RGB", (240, 400), (210, 210, 220))
    draw = ImageDraw.Draw(image)
    for _ in range(24):
        x, y = rng.randrange(200), rng.randrange(360)
        draw.rectangle((x, y, x + 35, y + 35), fill=tuple(rng.randrange(256) for _ in range(3)))
    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def sample_apng(*, with_metadata=False):
    with Image.new("RGBA", (240, 400), (255, 0, 0, 255)) as first, Image.open(
        BytesIO(sample_image(7))
    ).convert("RGBA") as second:
        info = PngImagePlugin.PngInfo()
        if with_metadata:
            info.add_text("Software", "NovelAI")
            info.add_text("Comment", json.dumps({
                "prompt": "1girl, silver hair, blue eyes",
                "uc": "lowres, bad anatomy",
                "seed": 42,
                "steps": 28,
                "sampler": "k_euler",
                "scale": 5,
            }))
        output = BytesIO()
        first.save(
            output,
            "PNG",
            save_all=True,
            append_images=[second],
            duration=100,
            loop=0,
            pnginfo=info,
        )
        return output.getvalue()


def assert_selected_frame(data, expected):
    with Image.open(BytesIO(data)) as image, Image.open(BytesIO(expected)) as wanted:
        assert getattr(image, "n_frames", 1) == 1
        assert image.convert("RGBA").tobytes() == wanted.convert("RGBA").tobytes()


def compress(data):
    output = BytesIO()
    with Image.open(BytesIO(data)) as image:
        image.resize((120, 200)).save(output, "JPEG", quality=70)
    return output.getvalue()


def commit(plugin, data=None, **extra):
    data = data or sample_image()
    filename = f"generated_{len(plugin._records)}.png"
    (Path(plugin.generated_dir) / filename).write_bytes(data)
    payload = {
        "success": True, "generated_image_paths": [filename],
        "md5": hashlib.md5(data).hexdigest(), "user_id": "u1", "group_id": "g1",
        "lookup_scope": Event.unified_msg_origin, "original_prompt": "【pose:seated】【cam:third】 input",
        "request_prompt": "before translation", "request_data": {"request_prompt_en": "final actual prompt"},
    }
    payload.update(extra)
    plugin._commit_generation_records(payload)
    return plugin._generation_record(plugin._records[0]["id"])


def test_codes_have_letters_and_digits_and_retry_collisions():
    codes = {new_image_code(set()) for _ in range(200)}
    assert len(codes) == 200
    assert all(CODE_PATTERN.fullmatch(code) for code in codes)
    with patch("astrbot_plugin_selfie_image.generation.prompt_lookup.secrets.choice", side_effect=list("ABC234DEF567")):
        assert new_image_code({"ABC234"}) == "DEF567"


def test_legacy_codes_backfill_once_without_reordering_database(plugin):
    database = plugin._record_database()
    database.upsert_record({"id": "old", "request_prompt": "old"}, sequence=7)
    database.upsert_record({"id": "new", "request_prompt": "new"}, sequence=20)
    first = plugin._load_records()
    second = plugin._load_records()
    assert [(r["id"], r["image_code"]) for r in first] == [(r["id"], r["image_code"]) for r in second]
    assert [r["id"] for r in second] == ["new", "old"]
    assert database.max_sequence() == 20


def test_json_migration_reserves_existing_codes_before_backfilling(plugin):
    save_json_file(plugin.records_path, {"records": [{"id": "missing"}, {"id": "existing", "image_code": "ABC234"}]})
    with patch("astrbot_plugin_selfie_image.generation.prompt_lookup.secrets.choice", side_effect=list("ABC234DEF567")):
        rows = plugin._load_records()
    assert [r["image_code"] for r in rows] == ["DEF567", "ABC234"]
    assert [r["image_code"] for r in plugin._load_records()] == ["DEF567", "ABC234"]


def test_batch_and_concurrent_commits_allocate_independent_codes(plugin):
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(plugin._commit_generation_records, [
            {"success": True, "generated_image_paths": [f"{i}-a.png", f"{i}-b.png"]} for i in range(8)
        ]))
    assert len(plugin._records) == 16
    assert len({r["image_code"] for r in plugin._records}) == 16
    assert len({r["id"] for r in plugin._records}) == 16


def test_qq_compression_matches_but_similar_candidates_require_confirmation(plugin):
    data = sample_image()
    row = commit(plugin, data)
    refs = [ImageReference(data=compress(data), mime_type="image/jpeg")]
    assert hashlib.md5(refs[0].data).hexdigest() != row["md5"]
    matched, method, candidates = plugin._lookup_prompt_image(Event(), refs, [])
    assert matched["id"] == row["id"]
    assert method == "图片相似匹配"
    assert not candidates
    commit(plugin, data, original_prompt="a different prompt")
    matched, _, candidates = plugin._lookup_prompt_image(Event(), refs, [])
    assert matched is None
    assert len(candidates) == 2


@pytest.mark.parametrize("receipt", [None, {"message_id": "hidden-preview"}])
def test_hidden_preview_delivery_alias_survives_restart_and_resolves_original(plugin, receipt):
    plugin.config.image_enable_preview_hidden = True
    row = commit(plugin)
    event = Event()

    async def send(message):
        event.sent.append(message)
        return receipt

    event.send = send
    path = str(Path(plugin.generated_dir) / row["generated_image_paths"][0])
    before = Path(path).read_bytes()
    with patch("astrbot_plugin_selfie_image.features.reference_media.Image", SimpleNamespace(fromBytes=lambda data: data)):
        assert int(asyncio.run(plugin._send_generated_images(event, [path]))) == 1
    wrapped = event.sent[0][0]
    digest = hashlib.md5(wrapped).hexdigest()
    plugin._records = plugin._load_records()
    assert digest in plugin._generation_record(row["id"])["image_alias_md5s"]
    assert plugin._records[0]["md5"] == row["md5"]
    matched, method, _ = plugin._lookup_prompt_image(
        event, [ImageReference(data=wrapped, mime_type="image/png")], [],
    )
    assert matched["id"] == row["id"]
    assert method == "图片校验"
    assert plugin._find_generation_record_by_md5(digest)["id"] == row["id"]
    assert Path(path).read_bytes() == before


def test_lazy_old_fingerprints_and_jpeg_variants_remain_compatible(plugin):
    data = sample_image()
    row = commit(plugin, data)
    plugin._prompt_record_patch(row["id"], {"image_fingerprint": {}})
    refs = [ImageReference(data=compress(data), mime_type="image/jpeg")]
    matched, _, _ = plugin._lookup_prompt_image(Event(), refs, [])
    assert matched["id"] == row["id"]
    assert plugin._record_database().load_records()[0]["image_fingerprint"]


def test_permission_scope_and_recent_do_not_leak_other_users_or_web(plugin):
    first = commit(plugin)
    commit(plugin, user_id="u2")
    commit(plugin, lookup_scope="qq:group:g2")
    commit(plugin, user_id="", group_id="", lookup_scope="")
    assert plugin._recent_prompt_record(Event())["id"] == first["id"]
    assert len(plugin._prompt_records_for_event(Event())) == 1
    admin = Event()
    admin.role = "admin"
    assert len(plugin._prompt_records_for_event(admin)) == 4
    assert plugin._recent_prompt_record(admin)["id"] == first["id"]


def test_delivery_receipt_quote_and_confirmed_alias_survive_restart_and_delete(plugin):
    data = sample_image()
    row = commit(plugin, data)
    plugin._remember_prompt_delivery(Event(), row, None)
    assert not plugin._records[0].get("delivery_messages")
    plugin._remember_prompt_delivery(Event(), row, {"data": {"message_id": 123}})
    ref = ImageReference(data=compress(data), mime_type="image/jpeg")
    record, method, _ = plugin._lookup_prompt_image(Event(), [ref], ["123"])
    assert method == "引用消息"
    assert record["image_code"] == row["image_code"]
    plugin._records = plugin._load_records()
    assert plugin._lookup_prompt_image(Event(), [ref], [])[1] == "图片校验"
    plugin.delete_records([row["id"]])
    assert plugin._prompt_record_by_code(Event(), row["image_code"]) is None
    assert plugin._lookup_prompt_image(Event(), [ref], ["123"])[0] is None


def test_batch_delivery_receipts_persist_once_and_ignore_duplicates(plugin, monkeypatch):
    row = commit(plugin, generated_image_paths=["one.png", "two.png"])
    database = plugin._record_database()
    writes = []
    upsert = database.upsert_record

    def counted_upsert(record, **kwargs):
        writes.append(record["id"])
        return upsert(record, **kwargs)

    monkeypatch.setattr(database, "upsert_record", counted_upsert)
    deliveries = [
        (row, {"message_id": "701"}),
        (row, {"data": {"message_id": "702"}}),
    ]
    plugin._remember_prompt_deliveries(Event(), deliveries)

    assert writes == [row["id"]]
    assert plugin._generation_record(plugin._records[0]["id"])["delivery_messages"] == [
        {"scope": Event.unified_msg_origin, "message_id": "701"},
        {"scope": Event.unified_msg_origin, "message_id": "702"},
    ]
    plugin._remember_prompt_deliveries(Event(), deliveries)
    assert writes == [row["id"]]


def test_quote_label_works_without_adapter_receipt(plugin):
    row = commit(plugin)
    event = Event()
    event.message_obj = SimpleNamespace(quote={"message": [{"type": "text", "data": {"text": "生图编号：" + row["image_code"]}}]})
    matched, method, _ = plugin._lookup_prompt_image(event, [], [])
    assert matched["id"] == row["id"]
    assert method == "引用消息编号"


def test_onebot_get_msg_recovers_label_and_links_reply_id(plugin):
    row = commit(plugin)
    event = Event()
    event.message_obj = SimpleNamespace(message=[{"type": "reply", "data": {"id": 42}}])
    event.bot = SimpleNamespace(call_action=AsyncMock(return_value={"data": {"message": [
        {"type": "text", "data": {"text": "生图编号：" + row["image_code"]}},
    ]}}))

    async def run():
        return [value async for value in plugin.cmd_view_prompt(event)]

    results = asyncio.run(run())
    assert len(results) == 2
    assert results[1] == "final actual prompt"
    assert "引用消息" in results[0]
    assert plugin._generation_record(row["id"])["delivery_messages"][0]["message_id"] == "42"


def test_candidate_confirmation_learns_only_for_current_user_and_expires(plugin):
    data = sample_image()
    row = commit(plugin, data)
    commit(plugin, data)
    refs = [ImageReference(data=compress(data), mime_type="image/jpeg")]
    _, _, candidates = plugin._lookup_prompt_image(Event(), refs, [])
    plugin._remember_prompt_candidates(Event(), refs, candidates)
    other = Event()
    other.user_id = "u2"
    plugin._confirm_prompt_candidate(other, row)
    assert not plugin._records[1].get("image_alias_md5s")
    plugin._confirm_prompt_candidate(Event(), row)
    assert plugin._lookup_prompt_image(Event(), refs, [])[0]["id"] == row["id"]
    plugin._remember_prompt_candidates(Event(), refs, candidates)
    for pending in plugin._prompt_confirmations.values():
        pending["created"] -= 601
    plugin._prompt_record_patch(row["id"], {"image_alias_md5s": []})
    plugin._confirm_prompt_candidate(Event(), row)
    assert plugin._lookup_prompt_image(Event(), refs, [])[0] is None


def test_invalid_and_flat_fingerprints_cannot_auto_match(plugin):
    assert image_fingerprint(b"bad bytes") == {}
    assert fingerprint_distance({"gray": []}, {}) is None
    output = BytesIO()
    Image.new("RGB", (240, 400), "white").save(output, "PNG")
    row = commit(plugin, output.getvalue())
    refs = [ImageReference(data=compress(output.getvalue()), mime_type="image/jpeg")]
    matched, _, candidates = plugin._lookup_prompt_image(Event(), refs, [])
    assert matched is None
    assert candidates[0]["id"] == row["id"]


def test_view_by_code_sends_metadata_then_exact_final_prompt_without_llm(plugin):
    row = commit(plugin, used_model="噜皮生图/gpt-image-2.5-flare")
    plugin._event_reference_images.side_effect = AssertionError("code lookup must not download images")

    async def run():
        return [value async for value in plugin.cmd_view_prompt(Event(), row["image_code"].lower())]

    results = asyncio.run(run())
    assert len(results) == 2
    assert row["image_code"] in results[0]
    assert "模型：gpt-image-2.5-flare" in results[0]
    assert "噜皮生图" not in results[0]
    assert results[1] == "final actual prompt"
    assert plugin._records[0]["used_model"] == "噜皮生图/gpt-image-2.5-flare"
    assert plugin._generation_record(row["id"])["prompt_selection"] == {"pose": "seated", "cam": "third"}
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()


@pytest.mark.parametrize("used_model,resolved_model,expected", [
    ("channel/vendor/model", "other-model", "vendor/model"),
    ("gpt-image-2.5-flare", "", "gpt-image-2.5-flare"),
    ("", "vendor/model", "vendor/model"),
    ("", "", ""),
])
def test_view_prompt_model_display_preserves_model_paths_and_fallback(plugin, used_model, resolved_model, expected):
    row = commit(plugin, used_model=used_model, resolved_model=resolved_model)

    async def run():
        return [value async for value in plugin.cmd_view_prompt(Event(), row["image_code"])]

    metadata, prompt = asyncio.run(run())
    model_lines = [line for line in metadata.splitlines() if line.startswith("模型：")]
    assert model_lines == ([f"模型：{expected}"] if expected else [])
    assert prompt == "final actual prompt"


def test_view_prompt_preserves_original_clothing_terms_and_route_metadata(plugin):
    original = "背景和构图。" * 1200 + "黑色蕾丝细带内裤配吊袜带，赤脚穿黑色细高跟。"
    row = commit(
        plugin,
        original_prompt=original,
        request_prompt="translated and normalized",
        final_prompt="actual provider prompt",
        requested_model="nai",
        resolved_model="nai-diffusion-4-5-full",
        model_match_mode="nai_alias",
        used_model="NovelAI/nai-diffusion-4-5-full",
    )

    async def run():
        return [value async for value in plugin.cmd_view_prompt(Event(), row["image_code"])]

    results = asyncio.run(run())
    assert len(results) == 2
    assert results[1] == "actual provider prompt"
    saved = plugin._prompt_record_by_code(Event(), row["image_code"])
    assert saved["original_prompt"] == original
    assert saved["requested_model"] == "nai"
    assert saved["resolved_model"] == "nai-diffusion-4-5-full"
    assert saved["model_match_mode"] == "nai_alias"
    assert saved["final_prompt"] == "actual provider prompt"


def test_legacy_leg_prompt_lookup_shows_only_basic_metadata_and_actual_sent_text(plugin):
    from astrbot_plugin_selfie_image.cos.leg_focus import build_leg_focus_action

    original = build_leg_focus_action("combo_06")
    row = commit(plugin, original_prompt=original, final_prompt="actual sent prompt", used_model="test/model")
    plugin._prompt_record_patch(row["id"], {"prompt_selection": {"pose": "obsolete"}})

    async def run():
        return [value async for value in plugin.cmd_view_prompt(Event(), row["image_code"])]

    metadata, prompts = asyncio.run(run())
    assert metadata.splitlines() == [
        f"生图编号：{row['image_code']}", f"时间：{row['time']}",
        "匹配方式：编号查询", "模型：model",
    ]
    assert prompts == "actual sent prompt"
    assert row["original_prompt"] == original
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()


def test_unknown_image_does_not_silently_reverse_or_use_recent(plugin):
    commit(plugin)
    plugin._event_reference_images.return_value = [ImageReference(data=sample_image(99), mime_type="image/png")]

    async def run():
        return [value async for value in plugin.cmd_view_prompt(Event())]

    result = asyncio.run(run())
    assert len(result) == 1 and "未找到" in result[0]
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()


def test_prompt_reference_uses_second_apng_frame():
    animation = sample_apng()
    selected = prompt_reference_image_data(animation)

    with Image.open(BytesIO(animation)) as source, Image.open(BytesIO(selected)) as result:
        assert getattr(source, "n_frames", 1) == 2
        source.seek(1)
        assert getattr(result, "n_frames", 1) == 1
        assert result.format == "PNG"
        assert result.convert("RGBA").tobytes() == source.convert("RGBA").tobytes()
    assert image_fingerprint(animation) == image_fingerprint(selected)


def test_prompt_reference_keeps_static_and_uses_first_gif_frame():
    static = sample_image()
    assert prompt_reference_image_data(static) == static

    first = Image.new("RGB", (12, 9), (255, 0, 0))
    second = Image.new("RGB", (12, 9), (0, 255, 0))
    output = BytesIO()
    first.save(output, "GIF", save_all=True, append_images=[second], duration=40)
    selected = prompt_reference_image_data(output.getvalue())

    with Image.open(BytesIO(output.getvalue())) as source, Image.open(BytesIO(selected)) as result:
        assert getattr(source, "n_frames", 1) == 2
        assert result.convert("RGBA").tobytes() == source.convert("RGBA").tobytes()


def test_view_prompt_matches_apng_second_frame(plugin):
    animation = sample_apng()
    second_frame = prompt_reference_image_data(animation)
    row = commit(
        plugin,
        data=second_frame,
        original_prompt="prompt from second frame",
        final_prompt="prompt from second frame",
        request_prompt="",
        request_data={},
    )
    plugin._event_reference_images.return_value = [
        ImageReference(data=animation, mime_type="image/png")
    ]

    async def run():
        return [value async for value in plugin.cmd_view_prompt(Event())]

    metadata, prompt = asyncio.run(run())
    assert f"生图编号：{row['image_code']}" in metadata
    assert prompt == "prompt from second frame"


def test_plain_reverse_uses_apng_second_frame(plugin):
    animation = sample_apng()
    expected = prompt_reference_image_data(animation)
    plugin._event_reference_images.return_value = [
        ImageReference(data=animation, mime_type="image/png")
    ]

    async def run():
        return [value async for value in plugin.cmd_reverse_image_prompt(Event())]

    results = asyncio.run(run())
    assert results[-1] == "reversed prompt"
    image = plugin._reverse_image_prompt_with_llm.await_args.args[1]
    assert image != animation
    assert_selected_frame(image, expected)


def test_nai_reverse_falls_back_with_apng_second_frame(plugin):
    animation = sample_apng()
    expected = prompt_reference_image_data(animation)
    plugin._event_reference_images.return_value = [
        ImageReference(data=animation, mime_type="image/png")
    ]
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock(return_value={
        "style": "动漫", "source_type": "未知", "work": "", "character": "",
        "outfit": "无法确认", "prompt": "1girl, solo", "negative_prompt": "lowres",
    })

    async def run():
        return [value async for value in plugin.cmd_view_nai_prompt(Event())]

    asyncio.run(run())
    image = plugin._reverse_nai_image_prompt_with_llm.await_args.args[1]
    assert image != animation
    assert_selected_frame(image, expected)


def test_nai_metadata_and_saved_image_use_apng_second_frame(plugin):
    animation = sample_apng(with_metadata=True)
    expected = prompt_reference_image_data(animation)
    plugin._event_reference_images.return_value = [
        ImageReference(data=animation, mime_type="image/png")
    ]
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock()

    async def run():
        return [value async for value in plugin.cmd_view_nai_prompt(Event())]

    results = asyncio.run(run())
    assert "图片元数据读取结果" in results[1]
    assert results[2] == "1girl, silver hair, blue eyes\n\nlowres, bad anatomy"
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()
    saved = plugin._prompt_reverse_records[0]
    assert saved["md5"] != hashlib.md5(animation).hexdigest()
    assert saved["md5"] == hashlib.md5(expected).hexdigest()


def test_reverse_codes_are_separate_and_persistent(plugin):
    plugin._event_reference_images.return_value = [ImageReference(data=sample_image(), mime_type="image/png")]

    async def run(code=""):
        return [value async for value in plugin.cmd_reverse_image_prompt(Event(), code)]

    results = asyncio.run(run())
    assert len(results) == 3 and results[-1] == "reversed prompt"
    assert results[0] == "稍等，我整理一下提示词。"
    assert "非原始提示词" in results[1]
    code = re.search(r"[A-Z0-9]{6}", results[1])[0]
    assert plugin._records == []
    del plugin._prompt_reverse_records
    assert plugin._reverse_prompt_by_code(Event(), code)["prompt"] == "reversed prompt"
    assert plugin._reverse_image_prompt_with_llm.await_count == 1


def test_plain_reverse_persists_description_separately_from_prompt(plugin):
    data = sample_image()
    plugin._event_reference_images.return_value = [ImageReference(data=data, mime_type="image/png")]
    details = {
        "style": "动漫", "source_type": "未知", "work": "", "character": "",
        "outfit": "白色长袖衬衫，黑色领结；下装无法确认",
        "prompt": "白发角色戴格子帽，身穿白色衬衫和黑色领结。",
    }
    plugin.config = AICatConfig.from_dict({"image": {"reverse_prompt_model": ""}})
    plugin._call_text_llm = AsyncMock(return_value=json.dumps(details, ensure_ascii=False))

    async def reverse(event, image, **kwargs):
        return await SelfieImagePlugin._reverse_image_prompt_with_llm(plugin, event, image, **kwargs)

    plugin._reverse_image_prompt_with_llm = AsyncMock(side_effect=reverse)

    async def run(code=""):
        return [value async for value in plugin.cmd_reverse_image_prompt(Event(), code)]

    results = asyncio.run(run())
    assert len(results) == 3
    assert results[0] == "稍等，我整理一下提示词。"
    assert "图片风格：动漫" in results[1]
    assert "作品来源：无法确认（不等同于原创）" in results[1]
    assert "服饰细节：" + details["outfit"] in results[1]
    assert details["prompt"] not in results[1]
    assert results[2] == details["prompt"]
    code = re.search(r"反推编号：([A-Z0-9]{6})", results[1])[1]
    saved = plugin._reverse_prompt_by_code(Event(), code)
    assert saved["prompt"] == details["prompt"]
    assert saved["prompt_details"]["outfit"] == details["outfit"]
    assert "prompt" not in saved["prompt_details"]
    del plugin._prompt_reverse_records
    assert plugin._reverse_prompt_by_code(Event(), code) == saved
    plugin._reverse_image_prompt_with_llm.assert_awaited_once()
    plugin._call_text_llm.assert_awaited_once()
    assert plugin._call_text_llm.await_args.kwargs["images"] == [data]


def test_cached_legacy_plain_reverse_moves_description_without_rewriting_record(plugin):
    from astrbot_plugin_selfie_image.generation.reverse_prompt import reverse_prompt_reply_parts

    description = "图片风格：动漫\n作品来源：无法确认（不等同于原创）\n角色：无法确认 / 不适用\n服饰细节：白色衬衫"
    prompt = "白发角色戴格子帽，身穿白色衬衫。"
    rendered = description + "\n\n提示词：\n" + prompt
    saved = plugin._save_reverse_prompt(Event(), sample_image(), rendered)
    del plugin._prompt_reverse_records

    label, prompts = reverse_prompt_reply_parts(plugin._reverse_prompt_by_code(Event(), saved["image_code"]))
    assert description in label
    assert "反推编号：" + saved["image_code"] in label
    assert prompts == (prompt,)
    assert plugin._reverse_prompt_by_code(Event(), saved["image_code"])["prompt"] == rendered
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()


@pytest.mark.parametrize("simple", [True, False])
@pytest.mark.parametrize("requirements", ["", "描述侧光"])
def test_reverse_prompt_acknowledges_before_loading_images_and_calling_llm(plugin, simple, requirements):
    plugin.config.group_chat_configs = {Event.group_id: {"simple_mode": simple}}
    data = sample_image()
    plugin._event_reference_images.return_value = [ImageReference(data=data)]
    plugin._load_cache_image_bytes = Mock(return_value=(data, "image/png"))

    async def run():
        command = plugin.cmd_reverse_image_prompt(Event(), requirements)
        assert await anext(command) == "稍等，我整理一下提示词。"
        plugin._event_reference_images_with_stats.assert_not_awaited()
        plugin._load_cache_image_bytes.assert_not_called()
        plugin._reverse_image_prompt_with_llm.assert_not_awaited()
        return [item async for item in command]

    result = asyncio.run(run())
    assert len(result) == 2 and result[-1] == "reversed prompt"
    assert "反推编号：" in result[0]
    plugin._reverse_image_prompt_with_llm.assert_awaited_once()
    assert plugin._reverse_image_prompt_with_llm.await_args.kwargs == {"requirements": requirements}
    plugin._load_cache_image_bytes.assert_not_called()


def test_reverse_prompt_uses_selected_framework_vision_model(plugin):
    image = sample_image()
    plugin.config = AICatConfig.from_dict({
        "image": {"reverse_prompt_model": "vision/qwen-vl"},
        "audit_channels": [{
            "name": "vision",
            "provider_type": "openai",
            "base_url": "https://vision.test",
            "api_key": "sk-test",
            "enabled_models": ["qwen-vl"],
        }],
    })
    plugin._chat_via_framework_provider = AsyncMock(return_value="```\n人物站在窗边，柔和自然光\n```")
    plugin._call_text_llm = AsyncMock(return_value="unexpected chat model result")

    result = asyncio.run(SelfieImagePlugin._reverse_image_prompt_with_llm(plugin, Event(), image))

    assert result == "人物站在窗边，柔和自然光"
    provider_id, = plugin._chat_via_framework_provider.await_args.args[:1]
    assert provider_id == "vision/qwen-vl"
    assert plugin._chat_via_framework_provider.await_args.kwargs["images"] == [image]
    plugin._call_text_llm.assert_not_awaited()


def test_reverse_prompt_without_selected_model_uses_current_chat_llm(plugin):
    image = sample_image(7)
    event = Event()
    plugin.config = AICatConfig.from_dict({"image": {"reverse_prompt_model": ""}})
    plugin._chat_via_framework_provider = AsyncMock()
    plugin._call_text_llm = AsyncMock(return_value="```\n人物穿着白衬衫\n```")

    result = asyncio.run(SelfieImagePlugin._reverse_image_prompt_with_llm(plugin, event, image))

    assert result == "人物穿着白衬衫"
    call = plugin._call_text_llm.await_args
    assert call.args[0] is event
    assert len(call.args) == 2
    assert "反推出一个适合图像生成模型使用的中文提示词" in call.args[1]
    assert call.kwargs == {"timeout": 60, "images": [image], "allow_provider_fallback": False}
    plugin._chat_via_framework_provider.assert_not_awaited()


def test_reverse_instructions_describe_style_source_and_cos_outfit_structure(plugin):
    plugin.config = AICatConfig.from_dict({"image": {"reverse_prompt_model": ""}})
    plugin._call_text_llm = AsyncMock(return_value="description")
    asyncio.run(SelfieImagePlugin._reverse_image_prompt_with_llm(plugin, Event(), sample_image()))
    request = plugin._call_text_llm.await_args.args[1]
    for term in ("风景", "人像", "动漫", "影视", "游戏", "原创", "COS 池", "材质", "剪裁", "鞋靴", "无法确认"):
        assert term in request


def test_nai_reverse_persists_both_prompts_and_sends_them_together(plugin):
    data = sample_image()
    plugin._event_reference_images.return_value = [ImageReference(data=data, mime_type="image/png")]
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock(return_value={
        "style": "动漫", "source_type": "动漫", "work": "葬送的芙莉莲", "character": "芙莉莲",
        "outfit": "白色高领短披衣、金色滚边、黑色长裤与棕色短靴",
        "prompt": "1girl, frieren, white capelet, gold trim, black pants, brown boots",
        "negative_prompt": "lowres, bad anatomy, text, watermark",
    })

    async def run(code=""):
        return [value async for value in plugin.cmd_view_nai_prompt(Event(), code)]

    results = asyncio.run(run())
    assert len(results) == 3
    assert "图片风格：动漫" in results[1]
    assert "动漫《葬送的芙莉莲》" in results[1] and "角色：芙莉莲" in results[1]
    assert "金色滚边" in results[1]
    details = plugin._reverse_nai_image_prompt_with_llm.return_value
    assert results[2] == details["prompt"] + "\n\n" + details["negative_prompt"]
    assert details["prompt"] not in results[1]
    assert "反推编号：" not in results[2] and "服饰细节：" not in results[2]
    code = re.search(r"反推编号：([A-Z0-9]{6})", results[1])[1]
    assert plugin._records == []
    del plugin._prompt_reverse_records
    saved = plugin._reverse_prompt_by_code(Event(), code)
    assert saved["prompt_format"] == "nai"
    assert saved["prompt"] == details["prompt"]
    assert saved["negative_prompt"] == details["negative_prompt"]
    assert plugin._reverse_nai_image_prompt_with_llm.await_count == 1
    assert plugin._reverse_nai_image_prompt_with_llm.await_args.args[1] == data
    plugin._reverse_image_prompt_with_llm.assert_not_awaited()


@pytest.mark.parametrize("denied", [False, True])
def test_nai_reverse_requires_material_and_obeys_permission_before_loading(plugin, denied):
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock()
    if denied:
        plugin._permission_denied_message = lambda _event: "没有权限"

    async def run():
        return [value async for value in plugin.cmd_view_nai_prompt(Event())]

    result = asyncio.run(run())
    assert result == (["没有权限"] if denied else [
        "稍等，我整理一下提示词。", "请引用或附带图片或文字，或在 /查看nai提示词 后输入待整理内容。",
    ])
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()
    if denied:
        plugin._event_reference_images.assert_not_awaited()


@pytest.mark.parametrize("nai", [False, True])
def test_reverse_code_from_other_format_is_an_extra_requirement(plugin, nai):
    saved = plugin._save_reverse_prompt(
        Event(), sample_image(), "1girl, white dress" if nai else "人物穿白裙",
        prompt_format="nai" if nai else "plain",
    )
    plugin._event_reference_images.return_value = [ImageReference(data=sample_image())]
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock(return_value={"prompt": "white dress"})

    async def run():
        method = plugin.cmd_reverse_image_prompt if nai else plugin.cmd_view_nai_prompt
        return [value async for value in method(Event(), saved["image_code"])]

    result = asyncio.run(run())
    assert len(result) == 3
    method = plugin._reverse_image_prompt_with_llm if nai else plugin._reverse_nai_image_prompt_with_llm
    method.assert_awaited_once()
    assert method.await_args.kwargs == {"requirements": saved["image_code"]}
    assert saved["image_code"] not in result[1]


@pytest.mark.parametrize("requirements", ["", "描述侧光"])
def test_nai_reverse_acknowledges_before_loading_and_does_not_generate(plugin, requirements):
    data = sample_image()
    plugin._event_reference_images.return_value = [ImageReference(data=data)]
    plugin._load_cache_image_bytes = Mock(return_value=(data, "image/png"))
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock(return_value={
        "style": "人像", "source_type": "未知", "outfit": "白色衬衫，鞋靴被裁切无法确认",
        "prompt": "1girl, white shirt, portrait, photo", "negative_prompt": "",
    })
    plugin._run_image_generation = AsyncMock()

    async def run():
        command = plugin.cmd_view_nai_prompt(Event(), requirements)
        assert await anext(command) == "稍等，我整理一下提示词。"
        plugin._event_reference_images_with_stats.assert_not_awaited()
        plugin._load_cache_image_bytes.assert_not_called()
        plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()
        return [value async for value in command]

    result = asyncio.run(run())
    assert len(result) == 2 and result[1] == "1girl, white shirt, portrait, photo"
    assert "不等同于原创" in result[0] and "鞋靴被裁切" in result[0] and "负向为空" in result[0]
    plugin._event_reference_images_with_stats.assert_awaited_once()
    plugin._load_cache_image_bytes.assert_not_called()
    plugin._reverse_nai_image_prompt_with_llm.assert_awaited_once()
    assert plugin._reverse_nai_image_prompt_with_llm.await_args.kwargs == {"requirements": requirements}
    plugin._run_image_generation.assert_not_awaited()


@pytest.mark.parametrize("admin", [False, True])
def test_nai_reverse_saved_results_keep_session_permissions(plugin, admin):
    owner = Event()
    saved = plugin._save_reverse_prompt(owner, sample_image(), "1girl", prompt_format="nai")
    other = Event()
    other.user_id = "other-user"
    other.unified_msg_origin = "qq:group:g2"
    other.group_id = "g2"
    other.role = "admin" if admin else "member"
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock()

    result = plugin._reverse_prompt_by_code(other, saved["image_code"])
    assert bool(result) == admin
    if admin:
        assert result["prompt"] == "1girl"
    plugin._reverse_nai_image_prompt_with_llm.assert_not_awaited()


def test_nai_reverse_uses_selected_vision_model_and_redacts_failures(plugin):
    data = sample_image()
    plugin.config = AICatConfig.from_dict({"image": {"reverse_prompt_model": "vision/qwen-vl"}})
    plugin._chat_via_framework_provider = AsyncMock(return_value=json.dumps({
        "style": "人像", "source_type": "未知", "prompt": "1girl, white dress, photo", "negative_prompt": "lowres",
    }))
    plugin._call_text_llm = AsyncMock()
    result = asyncio.run(SelfieImagePlugin._reverse_nai_image_prompt_with_llm(plugin, Event(), data))
    assert result["prompt"] == "1girl, white dress, photo"
    call = plugin._chat_via_framework_provider.await_args
    assert call.args[0] == "vision/qwen-vl" and call.kwargs["images"] == [data]
    assert "negative_prompt" in call.args[1]
    plugin._call_text_llm.assert_not_awaited()

    plugin._event_reference_images.return_value = [ImageReference(data=data)]
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock(side_effect=RuntimeError("API key sk-abcdefghijklmnopqrstuv failed"))

    async def run():
        return [value async for value in plugin.cmd_view_nai_prompt(Event())]

    result = asyncio.run(run())
    assert len(result) == 2 and "暂时无法反推提示词" in result[-1]
    assert "sk-abcdefghijklmnopqrstuv" not in result[-1]
    assert plugin._reverse_prompt_rows() == []


@pytest.mark.parametrize("nai", [False, True])
@pytest.mark.parametrize("provider_id", ["vision/qwen-vl", ""])
@pytest.mark.parametrize("succeeds", [False, True])
def test_reverse_prompt_single_request_shows_only_progress_until_result(plugin, nai, provider_id, succeeds):
    data = sample_image()
    plugin.config = AICatConfig.from_dict({"image": {"reverse_prompt_model": provider_id}})
    del plugin._reverse_image_prompt_with_llm
    plugin._event_reference_images.return_value = [ImageReference(data=data)]
    plugin._record_auxiliary_health = AsyncMock()
    plugin._chat_via_framework_provider = AsyncMock()
    plugin._call_text_llm = AsyncMock()
    caller = plugin._chat_via_framework_provider if provider_id else plugin._call_text_llm
    plugin._run_image_generation = AsyncMock()
    event = Event()
    messages = []

    async def run():
        entered_request = asyncio.Event()
        release_request = asyncio.Event()

        async def respond(*_args, **_kwargs):
            entered_request.set()
            await release_request.wait()
            if not succeeds:
                raise RuntimeError("final provider failure with API key sk-abcdefghijklmnopqrstuv")
            return json.dumps({"prompt": "1girl, white shirt", "negative_prompt": "lowres"})

        caller.side_effect = respond

        async def collect():
            method = plugin.cmd_view_nai_prompt if nai else plugin.cmd_reverse_image_prompt
            async for message in method(event):
                messages.append(message)

        task = asyncio.create_task(collect())
        try:
            await asyncio.wait_for(entered_request.wait(), timeout=1)
            assert messages == ["稍等，我整理一下提示词。"]
            assert plugin._reverse_prompt_rows() == []
        finally:
            release_request.set()
            await task

    asyncio.run(run())

    caller.assert_awaited_once()
    assert all(call.kwargs["images"] == [data] for call in caller.await_args_list)
    assert event.sent == []
    assert all("intermediate provider failure" not in message for message in messages)
    assert all(word not in message for message in messages for word in ("重试", "两次", "第1次", "第2次"))
    if succeeds:
        assert len(messages) == 3 and "反推编号：" in messages[1]
        expected_prompt = "1girl, white shirt\n\nlowres" if nai else "1girl, white shirt"
        assert messages[2] == expected_prompt
        assert len(plugin._reverse_prompt_rows()) == 1
    else:
        assert len(messages) == 2 and "暂时无法反推提示词：final provider failure" in messages[-1]
        assert "sk-abcdefghijklmnopqrstuv" not in messages[-1]
        assert plugin._reverse_prompt_rows() == []
    plugin._run_image_generation.assert_not_awaited()


def test_uppercase_nai_command_extracts_requirements_from_message(plugin):
    plugin._event_reference_images.return_value = [ImageReference(data=sample_image())]
    plugin._reverse_nai_image_prompt_with_llm = AsyncMock(return_value={"prompt": "1girl"})
    event = Event()
    event.message_str = "/查看NAI提示词 保留 Sheer fabric 细节"

    async def run():
        return [value async for value in plugin.cmd_view_nai_prompt(event)]

    result = asyncio.run(run())
    assert len(result) == 3
    assert "反推编号：" in result[1]
    assert result[2] == "1girl"
    assert plugin._reverse_nai_image_prompt_with_llm.await_args.kwargs == {"requirements": "保留 Sheer fabric 细节"}


@pytest.mark.parametrize("show_generation_info", [False, True])
@pytest.mark.parametrize("source", ["command-draw", "llm-generate-image", "llm-generate-selfie"])
def test_send_awaits_current_image_commit_and_records_message_id(plugin, show_generation_info, source):
    event = Event()
    plugin.config.image_show_generation_info = show_generation_info
    data = sample_image()
    path = Path(plugin.generated_dir) / "delayed.png"
    path.write_bytes(data)
    entered = threading.Event()
    release = threading.Event()
    original_commit = plugin._commit_generation_records

    def delayed(payload):
        entered.set()
        assert release.wait(5)
        original_commit(payload)

    plugin._commit_generation_records = delayed

    async def run():
        plugin._record_task({
            "success": True, "task_id": "delayed", "generated_image_paths": [path.name],
            "source": source, "user_id": event.user_id, "group_id": event.group_id,
            "lookup_scope": event.unified_msg_origin,
        })
        assert await asyncio.to_thread(entered.wait, 3)
        await plugin._wait_for_record_commits("delayed", timeout=0.01)
        assert all(not task.cancelled() for task in plugin._pending_record_commits["delayed"])
        sending = asyncio.create_task(plugin._send_generated_images(event, [str(path)]))
        await asyncio.sleep(0)
        assert not event.sent
        release.set()
        assert await sending == 1

    asyncio.run(run())
    record = plugin._records[0]
    expected_message = [("image", str(path))]
    if show_generation_info:
        expected_message.append("\n生图编号：" + record["image_code"] + "\n画质：低于1k\nsize：240x400")
    assert event.sent == [expected_message]
    assert plugin._generation_record(record["id"])["delivery_messages"][0]["message_id"] == "701"
    matched, method, candidates = plugin._lookup_prompt_image(event, [], ["701"])
    assert matched["image_code"] == record["image_code"]
    assert method == "引用消息" and not candidates
    assert not plugin._pending_image_record_commits


@pytest.mark.parametrize("show_info", [False, True])
def test_delivery_reports_each_returned_images_pixels_for_a_fixed_4k_request(plugin, show_info):
    plugin.config.image_show_generation_info = show_info
    paths, expected = [], []
    for width, height, tier in [(1024, 1536, "1k"), (2400, 1024, "2k"), (2160, 3840, "4k")]:
        data = BytesIO()
        Image.new("1", (width, height)).save(data, "PNG")
        record = commit(
            plugin, data.getvalue(), used_model="relay/gpt-image-4k",
            request_data={"resolution": "4K", "size": "4096x6144"},
            attempts=[{"success": True, "resolution": "4K"}],
        )
        path = str(Path(plugin.generated_dir) / record["generated_image_paths"][0])
        paths.append(path)
        message = [("image", path)]
        if show_info:
            message.append(f"\n生图编号：{record['image_code']}\n画质：{tier}\nsize：{width}x{height}")
        expected.append(message)
    event = Event()

    assert int(asyncio.run(plugin._send_generated_images(event, paths))) == len(paths)
    assert event.sent == expected


def test_image_info_reads_pixels_without_a_record_and_omits_unreadable_measurements(tmp_path):
    path = tmp_path / "output.png"
    Image.new("1", (7680, 4320)).save(path)
    assert _generated_image_info_text(str(path), None) == "画质：8k\nsize：7680x4320"
    path.write_bytes(b"invalid image")
    record = {"image_code": "ABC234", "request_data": {"resolution": "4K"}}
    assert _generated_image_info_text(str(path), record) == "生图编号：ABC234"


def test_code_in_list_and_both_search_paths(plugin):
    row = commit(plugin)
    assert summarize_record_for_list(row)["image_code"] == row["image_code"]
    assert record_matches_query(row, "", "", "", row["image_code"].lower())
    rows, _ = plugin.query_asset_records(keyword=row["image_code"].lower())
    assert [r["id"] for r in rows] == [row["id"]]


def test_diagnostics_copy_omits_request_secrets_and_javascript_is_valid(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for dashboard JavaScript verification")
    page = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text()
    for script in re.findall(r"<script(?:\s[^>]*)?>([\s\S]*?)</script>", page):
        if script.strip():
            subprocess.run([node, "--check"], input=script, text=True, capture_output=True, check=True)
    function = page.split("    function recordDiagnosticsText(r) {", 1)[1].split("    async function copyRecordDiagnostics", 1)[0]
    result = subprocess.run([node, "-e", "function recordDiagnosticsText(r) {" + function + "\nprocess.stdout.write(recordDiagnosticsText(" + json.dumps({
        "image_code": "ABC234", "final_prompt": "actual prompt", "original_prompt": "input",
        "prompt_selection": {"cos_pose": "pose1"}, "request_data": {"api_key": "SECRET_KEY", "headers": {"Authorization": "SECRET_AUTH"}},
    }) + "));"], text=True, capture_output=True, check=True).stdout
    assert "ABC234" in result and "actual prompt" in result and "pose1" in result
    assert "SECRET" not in result
