"""Chat task summaries show user requests and live slot usage without task IDs."""

import asyncio
import copy
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.generation.image_scheduler import ImageJobScheduler
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
from astrbot_plugin_selfie_image.tasks.task_views import format_task_detail_text, format_task_list_text


def task_row(**request):
    return {
        "task_id": "cmd-private-task-id", "source": "command-selfie", "status": "running",
        "request_data": {"original_prompt": "INTERNAL_ASSEMBLED_ACTION", **request},
        "result": {"final_prompt": "INTERNAL_FINAL_PROMPT"},
    }


@pytest.mark.parametrize("prompt_fields,expected", [
    ({"user_prompt": "雨夜 微笑"}, "雨夜 微笑"),
    ({"user_prompt": "", "raw_original_prompt": "HIDDEN_RAW"}, ""),
    ({"raw_original_prompt": "上身预设"}, "上身预设"),
    ({"raw_original_prompt": ""}, ""),
    ({}, ""),
])
def test_task_views_only_show_user_prompt_and_hide_internal_fallback(prompt_fields, expected):
    task = task_row(**prompt_fields)
    before = copy.deepcopy(task)
    for text in (format_task_list_text([task]), format_task_detail_text(task, sequence=1)):
        assert "cmd-private-task-id" not in text
        assert "任务号" not in text
        assert "INTERNAL_" not in text
        assert "/自拍" in text
        assert ("提示词：" in text) is bool(expected)
        if expected:
            assert "提示词：" + expected in text
    assert format_task_detail_text(task, sequence=1).startswith("任务 1\n")
    assert task == before


@pytest.mark.parametrize("source,label", [
    ("command-draw", "/画"), ("command-raw-text-to-image", "/文生图"),
    ("command-raw-image-to-image", "/图生图"), ("command-look-cos", "/看看COS"),
    ("command-look-legs", "/看看腿"), ("command-look-you", "/看看你"),
    ("command-group-selfie", "/合影"), ("command-nai", "/nai"), ("command-nai5", "/nai5"),
    ("llm-generate-image", "LLM 生图"), ("web-test", "Web 试画"),
])
def test_task_commands_have_readable_labels(source, label):
    task = task_row(user_prompt="portrait") | {"source": source}
    assert label in format_task_list_text([task])
    assert "指令：" + label in format_task_detail_text(task)


@pytest.mark.parametrize("length", [0, 59, 60, 61, 120, 121, 500])
def test_prompt_preview_has_bounded_length_and_marks_truncation(length):
    task = task_row(user_prompt="中" * length)
    for text, limit in ((format_task_list_text([task]), 60), (format_task_detail_text(task), 120)):
        prompts = [line.removeprefix("提示词：") for line in text.splitlines() if line.startswith("提示词：")]
        assert len(prompts) == int(length > 0)
        if prompts:
            assert len(prompts[0]) == min(length, limit)
            assert prompts[0].endswith("…") is (length > limit)


def test_prompt_preview_collapses_newlines_and_whitespace():
    text = format_task_list_text([task_row(user_prompt="雨夜\n\n  窗边\t微笑")])
    assert "提示词：雨夜 窗边 微笑" in text


@pytest.mark.parametrize("history", [False, True])
@pytest.mark.parametrize("tasks", [[], [task_row(user_prompt="")]])
def test_live_concurrency_is_the_last_line_for_active_history_and_empty_lists(history, tasks):
    text = format_task_list_text(tasks, include_finished=history, concurrency={"active": 1, "limit": 10})
    assert text.splitlines()[-1] == "生图并发：1/10"
    assert "private-task-id" not in text


def test_channel_concurrency_is_aggregated_after_global_task_concurrency():
    text = format_task_list_text(
        [], concurrency={"active": 1, "limit": 5, "channel_active": 2, "channel_limit": 13}
    )
    assert text.splitlines()[-2:] == ["渠道并发：2/13", "生图并发：1/5"]


def test_task_cancel_ids_follow_the_displayed_sequence_without_changing_task_text():
    tasks = [task_row(user_prompt="first"), task_row(user_prompt="second") | {"task_id": "other-private-task-id"}]
    text = format_task_list_text(tasks)

    assert SelfieImagePlugin._task_cancel_ids(tasks) == {
        1: "cmd-private-task-id",
        2: "other-private-task-id",
    }
    assert "cmd-private-task-id" not in text
    assert "other-private-task-id" not in text


def command_plugin(tmp_path):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({"web": {"enable": False}, "image_channels": [{
        "name": "relay", "provider_type": "openai", "api_key": "test",
        "base_url": "https://relay.test/v1", "enabled_models": ["nai5"],
    }]})
    plugin.context = SimpleNamespace()
    plugin.data_dir = str(tmp_path)
    plugin._web_task_lock = threading.RLock()
    plugin._web_tasks = {}
    plugin._web_task_seq = 0
    plugin.tasks_path = str(tmp_path / "tasks.json")
    plugin._runtime_generation_tasks = {}
    plugin._image_scheduler = ImageJobScheduler(2)
    plugin._get_session_model_override = lambda _event: ""
    plugin._reserve_quota_for_task = lambda *_a, **_kw: ""
    plugin._quota_error_message = lambda *_a: ""
    plugin._permission_denied_message = lambda _event: ""
    plugin._rate_limit_error_message = lambda *_a: ""
    plugin._is_whitelisted = lambda _event: True
    plugin._start_runtime_generation = lambda _task_id, coroutine: coroutine.close()
    plugin._build_contextual_progress_text = AsyncMock(return_value="progress")
    plugin._record_bot_text_context = lambda *_a: None
    plugin._ensure_daily_selfie_schedule = AsyncMock()
    plugin.persona = PersonaManager(tmp_path)
    plugin.presets = ImagePresetManager(tmp_path)
    plugin.nai_artist_presets = NaiArtistPresetManager(str(tmp_path))
    plugin._session_model_lock = threading.RLock()
    refs = [ImageReference(data=b"reference", mime_type="image/png")]
    plugin._event_reference_images = AsyncMock(return_value=refs)
    plugin._event_reference_images_with_stats = AsyncMock(return_value=(refs, 1, 0))
    plugin._persona_identity_reference = lambda **_kw: refs[0]
    return plugin


def event_for(message):
    return SimpleNamespace(
        message_str=message, group_id="100", user_id="user", plain_result=lambda text: text,
        unified_msg_origin="qq:GroupMessage:100",
    )


@pytest.mark.parametrize("command,label,extra", [
    ("cmd_draw", "画", "雨夜"), ("cmd_draw", "画", ""),
    ("cmd_raw_text_to_image", "文生图", "雨夜"), ("cmd_raw_image_to_image", "图生图", "雨夜"),
    ("cmd_selfie", "自拍", ""), ("cmd_selfie", "自拍", "雨夜"),
    ("cmd_look_cos", "看看COS", ""), ("cmd_look_legs", "看看腿", ""),
    ("cmd_look_you", "看看你", ""), ("cmd_group_selfie", "合影", ""),
    ("cmd_group_selfie", "合影", "雨夜"), ("cmd_nai", "nai", ""), ("cmd_nai5", "nai5", "雨夜"),
])
def test_real_command_task_creation_preserves_only_original_user_prompt(tmp_path, command, label, extra):
    plugin = command_plugin(tmp_path)
    event = event_for(f"/{label} {extra} --ar 3:4 --res 2K -c 2")

    async def run():
        return [item async for item in getattr(plugin, command)(event)]

    asyncio.run(run())
    assert len(plugin._web_tasks) == 1
    task = next(iter(plugin._web_tasks.values()))
    assert task["request_data"]["user_prompt"] == extra
    text = plugin._format_task_list_text([task])
    assert f"/{label}" in text
    assert ("提示词：" in text) is bool(extra)
    assert text.splitlines()[-1] == "生图并发：0/2"
    assert task["task_id"] not in text
    # Display metadata must survive the normal persisted task snapshot.
    import json
    stored = json.loads((tmp_path / "tasks.json").read_text(encoding="utf-8"))
    assert stored["tasks"][task["task_id"]]["request_data"]["user_prompt"] == extra


def test_preset_names_are_shown_without_expanding_the_prompt_preview(tmp_path):
    plugin = command_plugin(tmp_path)
    plugin.presets.add("测试预设", "INTERNAL_EXPANDED_PRESET")

    async def run():
        return [item async for item in plugin.cmd_selfie(event_for("/自拍 测试预设"))]

    asyncio.run(run())
    task = next(iter(plugin._web_tasks.values()))
    assert "INTERNAL_EXPANDED_PRESET" in task["request_data"]["original_prompt"]
    text = plugin._format_task_list_text([task])
    assert "提示词：测试预设" in text
    assert "INTERNAL_EXPANDED_PRESET" not in text


def test_real_random_command_task_persists_choices_and_stays_text_only(tmp_path):
    import json

    plugin = command_plugin(tmp_path)
    event = event_for("/随机生图 摄影 2 --ar 4:3 --res 2K")

    async def run():
        return [item async for item in plugin.cmd_random_image(event)]

    asyncio.run(run())
    task, = plugin._web_tasks.values()
    request = task["request_data"]
    assert task["source"] == "command-random-image"
    assert request["generation_mode"] == "text2img"
    assert request["reference_image_count"] == 0
    assert request["requested_count"] == 2
    assert request["aspect_ratio"] == "4:3" and request["resolution"] == "2K"
    assert len({item["id"] for item in request["random_prompt_items"]}) == 2
    assert {item["category"] for item in request["random_prompt_items"]} == {"photography"}
    plugin._event_reference_images.assert_not_called()
    plugin._event_reference_images_with_stats.assert_not_called()
    stored = json.loads((tmp_path / "tasks.json").read_text(encoding="utf-8"))
    assert stored["tasks"][task["task_id"]]["request_data"]["random_prompt_items"] == request["random_prompt_items"]
    assert "/随机生图" in plugin._format_task_list_text([task])


@pytest.mark.parametrize("command,label", [("cmd_raw_image_to_image", "图生图"), ("cmd_draw", "画")])
@pytest.mark.parametrize("body", ["改成水彩 ", ""])
def test_reference_aspect_command_reaches_the_queued_request(tmp_path, command, label, body):
    plugin = command_plugin(tmp_path)
    event = event_for(f"/{label} {body}原比例")

    async def run():
        return [item async for item in getattr(plugin, command)(event)]

    asyncio.run(run())
    task, = plugin._web_tasks.values()
    assert task["request_data"]["aspect_ratio"] == "原比例"
    assert task["request_data"]["reference_image_count"] == 1


@pytest.mark.parametrize("query,header", [("", "进行中的任务："), ("1", "任务 1"), ("历史", "最近的任务："), ("历史 1", "任务 1")])
def test_task_query_uses_sequence_and_preserves_session_filtering(tmp_path, query, header):
    plugin = command_plugin(tmp_path)
    event = event_for("/生图任务 " + query)
    other_event = event_for("/生图任务")
    other_event.group_id = "200"
    other_event.unified_msg_origin = "qq:GroupMessage:200"
    plugin._web_tasks = {
        "own-task": task_row(user_prompt="本会话提示词") | {
            "task_id": "own-task", "owner_session": plugin._session_key(event), "created_ts": 1,
        },
        "other-task": task_row(user_prompt="OTHER_SESSION_PRIVATE") | {
            "task_id": "other-task", "owner_session": plugin._session_key(other_event), "created_ts": 2,
        },
    }

    async def run():
        return [item async for item in plugin.cmd_image_tasks(event)]

    output = asyncio.run(run())
    assert len(output) == 1
    assert output[0].startswith(header)
    assert "本会话提示词" in output[0]
    assert "OTHER_SESSION_PRIVATE" not in output[0]
    assert "own-task" not in output[0]
    assert output[0].endswith("生图并发：0/2")


def test_runtime_snapshot_distinguishes_running_slots_from_queued_tasks(tmp_path):
    async def run():
        plugin = command_plugin(tmp_path)
        scheduler = plugin._image_scheduler
        release = asyncio.Event()
        started = asyncio.Event()

        async def job():
            started.set()
            await release.wait()

        first = asyncio.create_task(scheduler.submit("first", job))
        await started.wait()
        await asyncio.sleep(0)
        assert plugin._format_task_list_text([]).endswith("生图并发：1/2")
        second = asyncio.create_task(scheduler.submit("second", job))
        third = asyncio.create_task(scheduler.submit("third", job))
        for _ in range(10):
            if plugin._image_scheduler_snapshot()["active"] == 2:
                break
            await asyncio.sleep(0)
        snapshot = plugin._image_scheduler_snapshot()
        assert snapshot["active"] == 2
        assert snapshot["pending"] == 1
        assert plugin._format_task_list_text([]).endswith("生图并发：2/2")
        release.set()
        await asyncio.gather(first, second, third)
        await scheduler.aclose()
        assert plugin._format_task_list_text([]).endswith("生图并发：0/2")

    asyncio.run(run())


def test_legacy_semaphore_snapshot_counts_actual_slots():
    async def run():
        plugin = object.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(image_max_concurrent_tasks=3)
        plugin._image_batch_gate = asyncio.Semaphore(3)
        await plugin._image_batch_gate.acquire()
        assert plugin._format_task_list_text([]).endswith("生图并发：1/3")
        plugin._image_batch_gate.release()
        assert plugin._format_task_list_text([]).endswith("生图并发：0/3")

    asyncio.run(run())
