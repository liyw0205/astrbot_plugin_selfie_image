"""Channel-wide request caps are the only routing capacity setting."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig, ImageModelTarget
from astrbot_plugin_selfie_image.core.providers import ImageGenerateRequest, ImageGenerateResult
from astrbot_plugin_selfie_image.generation import generator
from astrbot_plugin_selfie_image.generation.image_scheduler import ImageJobScheduler
from astrbot_plugin_selfie_image.generation.runtime_service import GenerationRuntimeService


def channel_config(limit=None, *, name="main", priority=()):
    return AICatConfig.from_dict({
        "enabled_image_model_priority": list(priority),
        "image_channels": [{
            "id": "stable", "name": name, "enabled_models": ["one", "two"],
            "concurrency_limit": limit,
        }],
    })


@pytest.mark.parametrize("limit", [1, 2, 3, 10, 12])
def test_channel_limit_is_shared_across_models_and_threads(limit):
    config = channel_config(limit)
    targets = config.get_enabled_image_targets()
    assert all(target.extra["channel_concurrency_limit"] == limit for target in targets)
    assert all("model_concurrency_limit" not in target.extra for target in targets)
    service = GenerationRuntimeService(SimpleNamespace(config=config))
    attempts = targets * 10
    with ThreadPoolExecutor(max_workers=10) as pool:
        admitted = list(pool.map(service.try_acquire_model_slot, attempts))
    assert sum(admitted) == limit
    assert service.model_concurrency_snapshot() == {"active": limit, "limit": limit}
    for target, acquired in zip(attempts, admitted):
        if acquired:
            service.release_model_slot(target)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": limit}


@pytest.mark.parametrize("value,expected", [
    (None, 10), ("", 10), (True, 10), (False, 10), ("invalid", 10),
    (1.5, 10), ("nan", 10), ("inf", 10), ([], 10), ({}, 10),
    ("2", 2), (3.0, 3), (0, 1), (101, 100),
])
def test_channel_limit_normalization_and_config_round_trip(value, expected):
    config = channel_config(value)
    assert config.image_channels[0].concurrency_limit == expected
    assert config.raw["image_channels"][0]["concurrency_limit"] == expected
    assert AICatConfig.from_dict(config.raw).image_channels[0].concurrency_limit == expected
    service = GenerationRuntimeService(SimpleNamespace(config=config))
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": expected or 10}


@pytest.mark.parametrize("limit", [None, 3, 12])
def test_legacy_model_limit_does_not_restrict_channel_capacity(limit):
    config = AICatConfig.from_dict({"image_channels": [{
        "name": "main", "enabled_models": ["one", "two"],
        "concurrency_limit": limit, "model_concurrency_limits": {"one": 1},
    }]})
    one, two = config.get_enabled_image_targets()
    service = GenerationRuntimeService(SimpleNamespace(config=config))
    cap = limit or 10
    for _ in range(cap):
        assert service.try_acquire_model_slot(one)
    assert not service.try_acquire_model_slot(one)
    assert not service.try_acquire_model_slot(two)
    assert service.model_concurrency_snapshot() == {"active": cap, "limit": cap}
    service.release_model_slot(one)
    assert service.try_acquire_model_slot(two)
    assert not service.try_acquire_model_slot(two)
    for _ in range(cap - 1):
        service.release_model_slot(one)
    service.release_model_slot(two)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": cap}


def test_explicit_target_ignores_legacy_model_cap_and_defaults_channel_to_ten():
    target = ImageModelTarget("external", "openai", "https://image.test", "test", "one", 10,
                              extra={"model_concurrency_limit": 1})
    service = GenerationRuntimeService(SimpleNamespace())
    assert all(service.try_acquire_model_slot(target) for _ in range(10))
    assert not service.try_acquire_model_slot(target)
    assert service.model_concurrency_snapshot() == {"active": 10, "limit": 10}
    for _ in range(10):
        service.release_model_slot(target)


def test_hot_channel_limit_and_rename_keep_usage_even_for_stale_targets():
    plugin = SimpleNamespace(config=channel_config(3))
    service = GenerationRuntimeService(plugin)
    one, two = plugin.config.get_enabled_image_targets()
    assert service.try_acquire_model_slot(one)
    assert service.try_acquire_model_slot(two)
    plugin.config = channel_config(1, name="renamed")
    assert not service.try_acquire_model_slot(one)
    assert service.model_concurrency_snapshot() == {"active": 2, "limit": 1}
    service.release_model_slot(one)
    assert not service.try_acquire_model_slot(two)
    service.release_model_slot(two)
    assert service.try_acquire_model_slot(one)
    plugin.config = channel_config(3, name="renamed")
    assert service.try_acquire_model_slot(two)
    plugin.config = channel_config(None, name="renamed")
    assert service.model_concurrency_snapshot() == {"active": 2, "limit": 10}
    service.release_model_slot(one)
    service.release_model_slot(two)


def test_explicit_unrouted_channel_retains_cap_only_while_active():
    config = AICatConfig.from_dict({
        "enabled_image_model_priority": ["main/one"],
        "image_channels": [
            {"id": "main-id", "name": "main", "enabled_models": ["one"], "concurrency_limit": 2},
            {"id": "nai-id", "name": "nai", "enabled_models": ["nai5"], "concurrency_limit": 1},
        ],
    })
    service = GenerationRuntimeService(SimpleNamespace(config=config))
    _, nai = config.get_enabled_image_targets()
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": 2}
    assert service.try_acquire_model_slot(nai)
    assert not service.try_acquire_model_slot(nai)
    assert service.model_concurrency_snapshot() == {"active": 1, "limit": 3}
    service.release_model_slot(nai)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": 2}


def test_explicit_target_without_config_getters_retains_its_channel_cap():
    target = ImageModelTarget("external", "openai", "https://image.test", "test", "one", 10,
                              extra={"channel_concurrency_limit": 1})
    service = GenerationRuntimeService(SimpleNamespace())
    assert service.try_acquire_model_slot(target)
    assert not service.try_acquire_model_slot(target)
    assert service.model_concurrency_snapshot() == {"active": 1, "limit": 1}
    service.release_model_slot(target)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": 0}


def test_api_keys_do_not_multiply_channel_capacity():
    targets = [ImageModelTarget("main", "openai", "https://image.test", key, model, 10,
                               channel_id="stable", extra={"channel_concurrency_limit": 3})
               for model in ("one", "two") for key in ("first", "second")]
    service = GenerationRuntimeService(SimpleNamespace())
    with ThreadPoolExecutor(max_workers=4) as pool:
        admitted = list(pool.map(service.try_acquire_model_slot, targets))
    assert sum(admitted) == 3
    assert service.model_concurrency_snapshot() == {"active": 3, "limit": 3}
    for target, acquired in zip(targets, admitted):
        if acquired:
            service.release_model_slot(target)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": 0}


def test_waiting_job_rechecks_hot_channel_limit_without_releasing_active_work():
    async def run():
        plugin = SimpleNamespace(config=channel_config(1))
        service = GenerationRuntimeService(plugin)
        one, two = plugin.config.get_enabled_image_targets()
        assert service.try_acquire_model_slot(one)
        waiting = asyncio.create_task(service.wait_for_model_slot([two], timeout=3))
        await asyncio.sleep(0)
        assert service._model_slot_waiters
        assert not waiting.done()
        plugin.config = channel_config(2)
        await asyncio.wait_for(waiting, timeout=2)
        assert service.model_concurrency_snapshot() == {"active": 1, "limit": 2}
        assert service.try_acquire_model_slot(two)
        assert not service.try_acquire_model_slot(one)
        service.release_model_slot(one)
        service.release_model_slot(two)
        assert not service._model_slot_waiters

    asyncio.run(run())


@pytest.mark.parametrize("global_limit", [2, 3])
def test_busy_channel_waiter_does_not_block_idle_channel(monkeypatch, global_limit):
    async def run():
        config = AICatConfig.from_dict({"image_channels": [
            {"id": name, "name": name, "enabled_models": ["one"], "concurrency_limit": 1}
            for name in ("A", "B")
        ]})
        scheduler = ImageJobScheduler(global_limit)
        plugin = SimpleNamespace(config=config, _image_scheduler=scheduler,
                                 _set_generation_stage=lambda *_args: None)
        service = GenerationRuntimeService(plugin)
        first_target, second_target = config.get_enabled_image_targets()
        started = {name: asyncio.Event() for name in ("A1", "A2", "B1")}
        release = {name: asyncio.Event() for name in started}
        active, peak = Counter(), Counter()

        async def provider(target, request, *_args):
            channel = target.channel_id
            active[channel] += 1
            peak[channel] = max(peak[channel], active[channel])
            assert sum(active.values()) <= global_limit
            started[request.prompt].set()
            try:
                await release[request.prompt].wait()
                return ImageGenerateResult(images=[b"fixture"])
            finally:
                active[channel] -= 1

        async def generate(prompt, _aspect, _resolution, _refs, targets, *_args, **_kwargs):
            return await generator.generate_image_with_fallback(
                targets, ImageGenerateRequest(prompt=prompt),
                target_slot_acquire=service.try_acquire_model_slot,
                target_slot_release=service.release_model_slot,
                target_slot_wait=service.wait_for_model_slot,
            )

        async def submit(name, target):
            return await service.run_image_generation(
                name, "1:1", "1K", [], targets=[target], record_context={"task_id": name},
            )

        async def channel_waiting():
            while not service._model_slot_waiters:
                await asyncio.sleep(0)

        plugin._run_image_generation_unscheduled = generate
        monkeypatch.setattr(generator, "_try_model", provider)
        jobs = []
        try:
            jobs.append(asyncio.create_task(submit("A1", first_target)))
            await asyncio.wait_for(started["A1"].wait(), timeout=1)
            jobs.append(asyncio.create_task(submit("A2", first_target)))
            await asyncio.wait_for(channel_waiting(), timeout=1)
            jobs.append(asyncio.create_task(submit("B1", second_target)))
            await asyncio.wait_for(started["B1"].wait(), timeout=1)
            assert not started["A2"].is_set()
            snapshot = service.image_scheduler_snapshot()
            assert snapshot["active"] == 2
            assert snapshot["pending"] == snapshot["queued_tasks"] == 1
            assert active["B"] == 1
            release["B1"].set()
            await jobs[2]
            release["A1"].set()
            await asyncio.wait_for(started["A2"].wait(), timeout=1)
            release["A2"].set()
            results = await asyncio.wait_for(asyncio.gather(*jobs), timeout=1)
            assert all(result.images and not result.error for result in results)
            assert peak == {"A": 1, "B": 1}
            assert service.model_concurrency_snapshot()["active"] == 0
            assert not service._model_slot_waiters
        finally:
            for event in release.values():
                event.set()
            await scheduler.aclose()
            await asyncio.gather(*jobs, return_exceptions=True)

    asyncio.run(run())


def test_channel_wait_timeout_returns_global_failure_and_releases_scheduler_capacity(monkeypatch):
    async def run():
        config = channel_config(1)
        target = config.get_enabled_image_targets()[0]
        scheduler = ImageJobScheduler(1)
        service = GenerationRuntimeService(SimpleNamespace(config=config, _image_scheduler=scheduler))
        assert service.try_acquire_model_slot(target)
        calls = []

        async def timed_out(*_args):
            raise asyncio.TimeoutError()

        async def provider(*_args):
            calls.append(True)

        monkeypatch.setattr(service, "_wait_for_model_slot", timed_out)
        monkeypatch.setattr(generator, "_try_model", provider)

        async def job():
            return await generator.generate_image_with_fallback(
                [target], ImageGenerateRequest(prompt="subject"),
                target_slot_acquire=service.try_acquire_model_slot,
                target_slot_release=service.release_model_slot,
                target_slot_wait=service.wait_for_model_slot,
            )

        try:
            result = await scheduler.submit("timeout", job)
            assert result.error and not result.images
            assert len(result.attempts) == 1 and result.attempts[0]["error_category"] == "model_concurrency"
            assert not calls
            assert service.model_concurrency_snapshot()["active"] == 1
        finally:
            service.release_model_slot(target)
            await scheduler.aclose()
        assert scheduler.snapshot_state() == {"limit": 1, "active": 0, "pending": 0, "queued_tasks": 0}

    asyncio.run(run())
