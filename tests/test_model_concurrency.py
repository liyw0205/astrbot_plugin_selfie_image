import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from astrbot_plugin_selfie_image.core.models import AICatConfig, ImageModelTarget
from astrbot_plugin_selfie_image.core.providers import ImageGenerateRequest, ImageGenerateResult
from astrbot_plugin_selfie_image.generation import generator
from astrbot_plugin_selfie_image.generation.runtime_service import GenerationRuntimeService


def test_model_concurrency_defaults_to_ten_and_normalizes_configured_limits():
    config = AICatConfig.from_dict({
        "image_channels": [{
            "name": "main",
            "api_key": "key",
            "enabled_models": ["default", "limited", "clamped"],
            "model_concurrency_limits": {"limited": 3, "clamped": 120, "removed": 1},
        }],
    })

    limits = {target.model: target.extra["model_concurrency_limit"] for target in config.get_enabled_image_targets()}
    assert limits == {"default": 10, "limited": 3, "clamped": 100}


def test_model_slots_are_atomic_and_snapshot_aggregates_enabled_models():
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

    assert service.try_acquire_model_slot(small)
    assert service.try_acquire_model_slot(small)
    assert not service.try_acquire_model_slot(small)
    assert service.try_acquire_model_slot(large)
    assert service.model_concurrency_snapshot() == {"active": 3, "limit": 12}

    service.release_model_slot(small)
    assert service.try_acquire_model_slot(small)
    service.release_model_slot(small)
    service.release_model_slot(small)
    service.release_model_slot(large)
    assert service.model_concurrency_snapshot() == {"active": 0, "limit": 12}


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
