import asyncio
import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig, ImageModelTarget
from astrbot_plugin_selfie_image.core.providers import ImageGenerateRequest, ImageGenerateResult
from astrbot_plugin_selfie_image.generation import generator
from astrbot_plugin_selfie_image.generation.image_scheduler import ImageJobScheduler
from astrbot_plugin_selfie_image.generation.runtime_service import GenerationRuntimeService
from astrbot_plugin_selfie_image.main import SelfieImagePlugin


def test_legacy_model_concurrency_is_preserved_but_targets_use_channel_default():
    config = AICatConfig.from_dict({
        "image_channels": [{
            "name": "main",
            "api_key": "key",
            "enabled_models": ["default", "limited", "clamped"],
            "model_concurrency_limits": {"limited": 3, "clamped": 120, "removed": 1},
        }],
    })

    assert config.image_channels[0].model_concurrency_limits == {"limited": 3, "clamped": 100}
    targets = config.get_enabled_image_targets()
    assert all(target.extra["channel_concurrency_limit"] == 10 for target in targets)
    assert all("model_concurrency_limit" not in target.extra for target in targets)


def test_channel_slots_are_shared_without_hidden_model_limits():
    config = AICatConfig.from_dict({
        "image_channels": [{
            "name": "main",
            "api_key": "key",
            "enabled_models": ["small", "large"],
            "model_concurrency_limits": {"small": 2},
        }],
    })
    service = GenerationRuntimeService(SimpleNamespace(config=config))
    small, large = config.get_enabled_image_targets()

    for _ in range(5):
        assert service.try_acquire_model_slot(small)
        assert service.try_acquire_model_slot(large)
    assert not service.try_acquire_model_slot(small)
    assert not service.try_acquire_model_slot(large)
    assert service.model_concurrency_snapshot() == {"active": 10, "limit": 10}

    service.release_model_slot(small)
    assert service.try_acquire_model_slot(small)
    for _ in range(5):
        service.release_model_slot(small)
        service.release_model_slot(large)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": 10}


@pytest.mark.parametrize("priority,mode,expected", [
    (["main/one", "main/two", "backup/three", "third/four"], "sequence", 30),
    (["main/one", "main/two", "backup/three", "third/four"], "random", 30),
    (["main/one", "main/two", "backup/three", "third/four"], "fixed", 10),
    (["main:one", "two", "backup/three", "third/four", "third/four"], "sequence", 30),
    ([], "sequence", 50),
    ([], "random", 50),
    ([], "fixed", 10),
    (["missing/model", "disabled/model"], "sequence", 0),
])
def test_snapshot_uses_routed_channels_instead_of_all_enabled_models(priority, mode, expected):
    config = AICatConfig.from_dict({
        "image_model_call_mode": mode,
        "enabled_image_model_priority": priority,
        "image_channels": [
            {"name": name, "enabled_models": models}
            for name, models in (
                ("main", ["one", "two"]), ("backup", ["three"]),
                ("third", ["four"]), ("unused", ["five"]), ("unused2", ["six"]),
            )
        ] + [{"name": "disabled", "enabled_models": ["model"], "enabled": False}],
    })
    service = GenerationRuntimeService(SimpleNamespace(config=config))
    with patch("random.choice", side_effect=AssertionError("snapshot must not choose a random target")):
        assert service.model_concurrency_snapshot() == {"active": 0, "limit": expected}


def test_same_channel_admission_is_atomic_across_models_and_threads():
    config = AICatConfig.from_dict({"image_channels": [{
        "name": "main", "enabled_models": ["one", "two"],
        "concurrency_limit": 3,
    }]})
    service = GenerationRuntimeService(SimpleNamespace(config=config))
    one, two = config.get_enabled_image_targets()
    targets = [one, two] * 10
    with ThreadPoolExecutor(max_workers=10) as pool:
        admitted = list(pool.map(service.try_acquire_model_slot, targets))
    assert sum(admitted) == 3
    assert service.model_concurrency_snapshot() == {"active": 3, "limit": 3}
    for target, acquired in zip(targets, admitted):
        if acquired:
            service.release_model_slot(target)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": 3}


def test_unrouted_models_do_not_inflate_limits_but_live_explicit_routes_are_counted():
    config = AICatConfig.from_dict({
        "enabled_image_model_priority": ["main/limited"],
        "image_channels": [
            {"name": "main", "enabled_models": ["limited", "unused"], "concurrency_limit": 3},
            {"name": "explicit", "enabled_models": ["chosen"], "concurrency_limit": 2},
        ],
    })
    service = GenerationRuntimeService(SimpleNamespace(config=config))
    limited, _unused, explicit = config.get_enabled_image_targets()
    assert all(service.try_acquire_model_slot(limited) for _ in range(3))
    assert not service.try_acquire_model_slot(limited)
    assert service.model_concurrency_snapshot() == {"active": 3, "limit": 3}
    assert service.try_acquire_model_slot(explicit)
    assert service.model_concurrency_snapshot() == {"active": 4, "limit": 5}
    service.release_model_slot(explicit)
    assert service.model_concurrency_snapshot() == {"active": 3, "limit": 3}


def test_hot_limits_and_channel_rename_keep_existing_usage():
    def config(name, limit):
        return AICatConfig.from_dict({"image_channels": [{
            "id": "stable-channel", "name": name, "enabled_models": ["one", "two"],
            "concurrency_limit": limit,
        }]})

    plugin = SimpleNamespace(config=config("main", 3))
    service = GenerationRuntimeService(plugin)
    one, two = plugin.config.get_enabled_image_targets()
    assert one.channel_id == two.channel_id == "stable-channel"
    assert service.try_acquire_model_slot(one)
    assert service.try_acquire_model_slot(two)
    plugin.config = config("renamed", 2)
    renamed_one, renamed_two = plugin.config.get_enabled_image_targets()
    assert not service.try_acquire_model_slot(renamed_one)
    assert not service.try_acquire_model_slot(two)
    assert service.model_concurrency_snapshot() == {"active": 2, "limit": 2}
    service.release_model_slot(one)
    assert service.try_acquire_model_slot(renamed_two)
    service.release_model_slot(two)
    service.release_model_slot(renamed_two)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": 2}


def test_full_model_is_skipped_and_fallback_uses_next_model():
    async def run():
        first = ImageModelTarget("main", "openai", "https://one.test", "key", "first", 30)
        second = ImageModelTarget("backup", "openai", "https://two.test", "key", "second", 30)
        admitted = {"first": False, "second": True}
        released = []

        async def try_model(target, *_args):
            return ImageGenerateResult(images=[b"image"]) if target.model == "second" else ImageGenerateResult(error="unexpected")

        with patch.object(generator, "_try_model", side_effect=try_model):
            result = await generator.generate_image_with_fallback(
                [first, second],
                ImageGenerateRequest(prompt="test"),
                target_slot_acquire=lambda target: admitted[target.model],
                target_slot_release=lambda target: released.append(target.model),
            )

        assert result.used_model == "backup/second"
        assert [attempt.get("error_category") for attempt in result.attempts] == ["model_concurrency", None]
        assert result.attempts[0]["error_user_message"] == "渠道并发已达上限，已跳过"
        assert released == ["second"]

    asyncio.run(run())


def test_model_slot_releases_when_provider_call_is_cancelled():
    async def run():
        target = ImageModelTarget("main", "openai", "https://one.test", "key", "model", 30)
        started = asyncio.Event()
        released = []

        async def blocked(*_args):
            started.set()
            await asyncio.Event().wait()

        with patch.object(generator, "_try_model", side_effect=blocked):
            task = asyncio.create_task(generator.generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="test"),
                target_slot_acquire=lambda _target: True,
                target_slot_release=lambda released_target: released.append(released_target.model),
            ))
            await started.wait()
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        assert released == ["model"]

    asyncio.run(run())


@pytest.mark.parametrize("channel_count", [1, 2])
@pytest.mark.parametrize("legacy_model_limits", [False, True])
def test_ten_image_jobs_obey_channel_limit_three_and_finish_after_waiting(tmp_path, channel_count, legacy_model_limits):
    async def run():
        plugin = object.__new__(SelfieImagePlugin)
        channels = [{
            "id": "main-id", "name": "main", "enabled_models": ["one", "two"],
            "concurrency_limit": 3, "api_keys": ["key-one", "key-two"],
        }]
        priority = ["main/one", "main/two"]
        if channel_count == 2:
            channels.append({"name": "backup", "enabled_models": ["three"], "concurrency_limit": 3})
            priority.append("backup/three")
        if legacy_model_limits:
            for channel in channels:
                channel["model_concurrency_limits"] = {model: 1 for model in channel["enabled_models"]}
        channels.append({"name": "unused", "enabled_models": ["spare"]})
        plugin.config = AICatConfig.from_dict({
            "image": {"max_concurrent_tasks": 10}, "image_channels": channels,
            "enabled_image_model_priority": priority,
        })
        plugin.data_dir = str(tmp_path)
        plugin._image_scheduler = ImageJobScheduler(plugin.config.image_max_concurrent_tasks)
        plugin._ensure_generation_available = Mock()
        plugin._select_healthy_generation_targets = lambda targets: (targets, [])
        plugin._source_context = lambda *_args: {}
        plugin._record_task = Mock()
        plugin._set_web_image_task = Mock()
        plugin._record_channel_health = Mock()
        plugin._save_reference_images_to_cache = lambda *_args: []
        plugin._cleanup_image_cache_if_needed = lambda *_args: {}
        plugin._composition_metadata = lambda *_args: {}
        plugin._prompt_en_needed = lambda *_args, **_kwargs: False
        plugin._audit_prompt = AsyncMock(return_value=(True, ""))
        plugin._audit_output_images = AsyncMock(return_value=(True, ""))
        plugin._save_cache_image = lambda *_args: "generated/result.png"
        plugin._cache_absolute_path = lambda path: path
        waiting = set()
        all_waiting = asyncio.Event()
        release = asyncio.Event()
        active, peak, calls = Counter(), Counter(), Counter()
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jf00AAAAASUVORK5CYII=")

        def stage(context, _stage, label):
            if label == "等待渠道并发槽位":
                waiting.add(context["task_id"])
                if len(waiting) == 10 - channel_count * 3:
                    all_waiting.set()

        plugin._set_generation_stage = stage

        async def provider(target, *_args):
            channel = target.channel_name
            active[channel] += 1
            calls[channel] += 1
            peak[channel] = max(peak[channel], active[channel])
            try:
                await release.wait()
                return ImageGenerateResult(images=[png])
            finally:
                active[channel] -= 1

        jobs = []
        try:
            with patch.object(generator, "_try_model", side_effect=provider):
                jobs = [asyncio.create_task(plugin._run_image_generation(
                    "portrait", "1:1", "1K", [], targets=plugin.config.get_prioritized_targets(),
                    record_context={"task_id": f"job-{index}", "trace_id": "test"},
                )) for index in range(10)]
                try:
                    await asyncio.wait_for(all_waiting.wait(), timeout=5)
                except TimeoutError:
                    for job in jobs:
                        if job.done():
                            job.result()
                    raise
                async def all_parked():
                    while plugin._image_scheduler_snapshot()["active"] != 3 * channel_count:
                        await asyncio.sleep(0)

                await asyncio.wait_for(all_parked(), timeout=5)
                snapshot = plugin._image_scheduler_snapshot()
                assert (snapshot["active"], snapshot["limit"]) == (3 * channel_count, 10)
                assert snapshot["pending"] == 10 - 3 * channel_count
                assert (snapshot["channel_active"], snapshot["channel_limit"]) == (3 * channel_count, 3 * channel_count)
                assert plugin._format_task_list_text([]).splitlines()[-2:] == [
                    f"渠道并发：{3 * channel_count}/{3 * channel_count}", f"生图并发：{3 * channel_count}/10",
                ]
                assert all(value == 3 for value in active.values())
                assert "unused" not in calls
                release.set()
                results = await asyncio.wait_for(asyncio.gather(*jobs), timeout=5)
            assert all(result["success"] and result["retry_count"] == 0 for result in results)
            assert sum(calls.values()) == 10
            assert all(value == 3 for value in peak.values())
            assert plugin._model_concurrency_snapshot() == {"active": 0, "limit": 3 * channel_count}
            assert not plugin._get_generation_runtime_service()._model_slot_waiters
        finally:
            release.set()
            await plugin._image_scheduler.aclose()
            await asyncio.gather(*jobs, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["request", "provider"])
def test_slot_released_on_request_preparation_or_provider_exception(failure):
    async def run():
        config = AICatConfig.from_dict({"image_channels": [{"name": "main", "enabled_models": ["one"]}]})
        service = GenerationRuntimeService(SimpleNamespace(config=config))
        target, = config.get_enabled_image_targets()

        def request_factory(_target):
            if failure == "request":
                raise ValueError("request failed")
            return ImageGenerateRequest(prompt="test")

        with patch.object(generator, "_try_model", side_effect=ValueError("provider failed")):
            with pytest.raises(ValueError, match=failure + " failed"):
                await generator.generate_image_with_fallback(
                    [target], ImageGenerateRequest(prompt="test"), request_factory=request_factory,
                    target_slot_acquire=service.try_acquire_model_slot,
                    target_slot_release=service.release_model_slot,
                    target_slot_wait=service.wait_for_model_slot,
                )
        assert service.model_concurrency_snapshot()["active"] == 0

    asyncio.run(run())


def test_cancelled_channel_waiter_never_contacts_provider_or_releases_another_slot():
    async def run():
        config = AICatConfig.from_dict({"image_channels": [{
            "name": "main", "enabled_models": ["one"], "concurrency_limit": 1,
        }]})
        service = GenerationRuntimeService(SimpleNamespace(config=config))
        target, = config.get_enabled_image_targets()
        assert service.try_acquire_model_slot(target)
        waiting = asyncio.Event()

        async def wait(targets, timeout):
            waiting.set()
            await service.wait_for_model_slot(targets, timeout)

        with patch.object(generator, "_try_model", new_callable=AsyncMock) as provider:
            job = asyncio.create_task(generator.generate_image_with_fallback(
                [target], ImageGenerateRequest(prompt="test"),
                target_slot_acquire=service.try_acquire_model_slot,
                target_slot_release=service.release_model_slot, target_slot_wait=wait,
            ))
            await asyncio.wait_for(waiting.wait(), timeout=1)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            provider.assert_not_awaited()
        assert service.model_concurrency_snapshot() == {"active": 1, "limit": 1}
        assert not service._model_slot_waiters
        service.release_model_slot(target)
        assert service.try_acquire_model_slot(target)
        service.release_model_slot(target)

    asyncio.run(run())


def test_channel_wait_has_one_deadline_and_does_not_retry_failed_providers():
    async def run():
        targets = [ImageModelTarget(name, "openai", "https://image.test", "key", "model", 10) for name in ("failed", "busy")]
        clock = [0.0]
        waits = []

        async def wait(deferred, remaining):
            waits.append(([target.channel_name for target in deferred], remaining))
            clock[0] += 4

        with (
            patch.object(generator, "time", SimpleNamespace(monotonic=lambda: clock[0])),
            patch.object(generator, "_try_model", new_callable=AsyncMock, return_value=ImageGenerateResult(error="HTTP 500")) as provider,
        ):
            result = await generator.generate_image_with_fallback(
                targets, ImageGenerateRequest(prompt="test"), global_timeout=10,
                target_slot_acquire=lambda target: target.channel_name != "busy",
                target_slot_release=lambda _target: None, target_slot_wait=wait,
            )
        assert waits == [(["busy"], 10), (["busy"], 6), (["busy"], 2)]
        assert "超时" in result.error
        assert provider.await_count == 1
        assert len(result.attempts) == 2

    asyncio.run(run())


def test_wait_during_key_rotation_resumes_the_untried_key():
    async def run():
        target = ImageModelTarget("main", "openai", "https://image.test", "first", "model", 10, api_keys=["first", "second"])
        available = [True]
        called = []

        async def provider(active, *_args):
            called.append(active.api_key)
            if active.api_key == "first":
                available[0] = False
                return ImageGenerateResult(error="HTTP 401 invalid api key")
            return ImageGenerateResult(images=[b"image"])

        async def wait(_targets, _timeout):
            available[0] = True

        with patch.object(generator, "_try_model", side_effect=provider):
            result = await generator.generate_image_with_fallback(
                [target], ImageGenerateRequest(prompt="test"),
                target_slot_acquire=lambda _target: available[0],
                target_slot_release=lambda _target: None, target_slot_wait=wait,
            )
        assert called == ["first", "second"]
        assert result.images and not result.error
        assert result.retry_count == 1

    asyncio.run(run())
