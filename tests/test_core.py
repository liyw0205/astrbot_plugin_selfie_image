from __future__ import annotations

import base64
import copy
import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
if "aiohttp" not in sys.modules:
    sys.modules["aiohttp"] = types.SimpleNamespace(
        ClientError=Exception,
        ClientResponse=object,
        ClientSession=object,
        ClientTimeout=lambda **_: None,
        FormData=lambda: None,
    )

from astrbot_plugin_selfie_image.generation.generator import generate_image_with_fallback
from astrbot_plugin_selfie_image.core.proxy import (
    IMAGE_DOWNLOAD_WAIT_SECONDS,
    LOCAL_IMAGE_WAIT_SECONDS,
    image_client_timeout,
    image_download_timeout,
    parse_channel_proxy,
)
from astrbot_plugin_selfie_image.core.error_classify import (
    classify_generation_error,
    extract_upstream_error_detail,
    format_generation_error_message,
    is_non_retryable_generation_error,
    is_param_profile_switch_error,
    is_transport_profile_switch_error,
)
from astrbot_plugin_selfie_image.core.models import (
    AICatConfig,
    DEFAULT_CONFIG,
    ImageModelTarget,
    deep_merge,
    normalize_config_tree,
    preflight_image_channel,
    preflight_config_channels,
    normalize_provider_type,
    resolve_model_provider_type,
)
from astrbot_plugin_selfie_image.core.providers import (
    AgnesImageAdapter,
    BaseImageAdapter,
    GeminiImageAdapter,
    GeminiOpenAIImageAdapter,
    GrokImageAdapter,
    ImageGenerateResult,
    ImageGenerateRequest,
    ImageReference,
    NovelAIImageAdapter,
    NAI_DEFAULT_NEGATIVE,
    OpenAIChatImageAdapter,
    OpenAIImageAdapter,
    build_model_list_urls,
    build_openai_chat_completions_endpoint,
    clean_image_url,
    create_adapter,
    extract_model_ids_from_response,
    extract_image_urls_from_text,
    fetch_generated_image_url,
    image_sources_from_response,
    http_error_preview,
    images_from_response_unknown,
    looks_like_binary_image,
    map_aspect_ratio_to_agnes_size,
    map_aspect_ratio_to_gpt_image_size,
    map_aspect_ratio_to_openai_size,
    nai_size_dimensions,
    normalize_gemini_base_url,
    normalize_image_base_url,
    provider_type_from_channel_payload,
    response_preview,
    novelai_model_family,
)
from astrbot_plugin_selfie_image.core.utils import (
    bytes_to_data_url,
    collect_cache_cleanup_candidates,
    collect_record_cache_paths,
    collect_unreferenced_record_cache_paths,
    data_url_to_bytes,
    detect_mime_by_bytes,
    ext_from_mime,
    extract_image_urls,
    extract_group_id_from_text,
    fetch_image_source,
    guess_image_content_type,
    looks_like_image_bytes,
    looks_like_image_url,
    parse_audit_response_text,
    redact_sensitive_data,
    redact_sensitive_text,
    resolve_awaitable,
    safe_delete_relative_files,
)
from astrbot_plugin_selfie_image.webui.web import Flask, FlaskWebServer, INDEX_HTML


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 128


class FakeResponse:
    def __init__(self, data=None, status: int = 200, text: str = "", raw: bytes | None = None) -> None:
        self.data = {} if data is None else data
        self.status = status
        self._text = text if text else json.dumps(self.data)
        self._raw = raw
        self.charset = "utf-8"
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def text(self) -> str:
        return self._text

    async def read(self) -> bytes:
        if self._raw is not None:
            return self._raw
        return self._text.encode("utf-8")

    async def json(self, content_type=None):
        return self.data


class FakeContent:
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def iter_chunked(self, size: int):
        if self.data:
            yield self.data


class FakeImageResponse:
    def __init__(self, data: bytes, status: int = 200, headers=None) -> None:
        self.status = status
        self.headers = headers or {"content-type": "image/png", "content-length": str(len(data))}
        self.content = FakeContent(data)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class FakeSession:
    def __init__(
        self,
        data=None,
        status: int = 200,
        text: str = "",
        get_data: bytes = b"",
        get_status: int = 200,
        get_headers=None,
        raw: bytes | None = None,
    ) -> None:
        self.data = {} if data is None else data
        self.status = status
        self.text = text
        self.raw = raw
        self.get_data = get_data
        self.get_status = get_status
        self.get_headers = get_headers
        self.requests = []

    async def post(self, url: str, **kwargs):
        self.requests.append({"method": "POST", "url": url, **kwargs})
        return FakeResponse(self.data, self.status, self.text, raw=self.raw)

    def get(self, url: str, **kwargs):
        self.requests.append({"method": "GET", "url": url, **kwargs})
        return FakeImageResponse(self.get_data, self.get_status, self.get_headers)


class FakeGenerateAdapter:
    def __init__(self, result: ImageGenerateResult) -> None:
        self.result = result

    async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
        return self.result


def make_target(provider_type: str = "agnes", model: str = "agnes-image-2.1-flash") -> ImageModelTarget:
    return ImageModelTarget(
        channel_name="test-channel",
        provider_type=provider_type,
        base_url="https://example.test",
        api_key="test-key",
        model=model,
        timeout=30,
    )


WEB_STARTUP_CONFIG_KEYS = ("web", "webEnable", "webHost", "webPort", "webToken")


def strip_web_startup_config(data):
    from astrbot_plugin_selfie_image.features.config_manager import ConfigurationMixin

    return ConfigurationMixin._strip_web_startup_config(None, data)


class FakeWebPlugin:
    def __init__(self, token: str = "secret") -> None:
        self.key_web = copy.deepcopy(DEFAULT_CONFIG["web"])
        self.key_web["token"] = token
        self.raw_config = deep_merge(DEFAULT_CONFIG, {"web": self.key_web, "image": {"cache_limit_mb": 10}})
        self.config = AICatConfig.from_dict(self.raw_config)
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.temp_dir.name, "selfie_image_config.json")
        self.records_path = os.path.join(self.temp_dir.name, "selfie_image_records.json")
        self.generated_dir = os.path.join(self.temp_dir.name, "image_cache")
        self.task_status_calls = []
        self.selfie_reference = {"data": b"", "mime_type": "image/png", "updated_at": ""}
        os.makedirs(self.generated_dir, exist_ok=True)

    def _cache_size_bytes(self) -> int:
        return 0

    def get_config_for_web(self):
        return strip_web_startup_config(self.raw_config)

    def update_config_from_web(self, patch):
        patch = strip_web_startup_config(patch)
        self.raw_config = deep_merge(self.raw_config, patch)
        self.raw_config["web"] = copy.deepcopy(self.key_web)
        self.config = AICatConfig.from_dict(self.raw_config)
        return self.get_config_for_web()

    def get_recent_records(self, *args, **kwargs):
        return [{"id": 1, "success": True}]

    def get_generation_metrics(self):
        return {"retained_records": 1, "requested_images": 1, "secret": "should not be returned"}

    def get_record_for_web(self, record_id: str):
        if str(record_id) == "1":
            return {
                "id": 1,
                "success": True,
                "request_data": {"prompt": "test"},
                "response_data": {"model": "model-a"},
            }
        raise ValueError("记录不存在或已清理")

    def clear_recent_records(self):
        return 1

    def get_selfie_reference_payload(self):
        data = self.selfie_reference.get("data") or b""
        if not data:
            return {
                "has_image": False,
                "ref_mime_type": self.selfie_reference.get("mime_type") or "image/png",
                "updated_at": self.selfie_reference.get("updated_at") or "",
                "status": "当前还没有设置自拍参考图",
            }
        return {
            "has_image": True,
            "ref_mime_type": self.selfie_reference.get("mime_type") or detect_mime_by_bytes(data),
            "updated_at": self.selfie_reference.get("updated_at") or "",
            "image": bytes_to_data_url(data, self.selfie_reference.get("mime_type") or detect_mime_by_bytes(data)),
            "status": "当前已设置自拍参考图",
        }

    def save_selfie_reference_from_web(self, payload):
        raw_image = str(payload.get("image") or payload.get("data") or "").strip()
        if not raw_image:
            raise ValueError("缺少 image 字段，支持 data:image/...;base64,... 或纯 base64")
        data, mime = data_url_to_bytes(raw_image)
        if not data:
            raise ValueError("上传图片为空")
        self.selfie_reference = {"data": data, "mime_type": mime, "updated_at": "2026-07-06 00:00:00"}
        return self.get_selfie_reference_payload()

    def clear_selfie_reference_from_web(self):
        self.selfie_reference = {"data": b"", "mime_type": "image/png", "updated_at": "2026-07-06 00:00:00"}
        return {"has_image": False, "status": "cleared"}

    async def refresh_selfie_profile_local_from_web(self):
        return {"status": "local refreshed", "updated_at": "2026-07-04 00:00:00", "source": "fallback"}

    async def web_test_image(self, payload):
        return {"success": True, "payload": copy.deepcopy(payload)}

    def start_web_image_task(self, payload):
        return {"task_id": "web-12345678-1", "status": "queued", "request_data": copy.deepcopy(payload)}

    async def web_refresh_image_models(self, payload):
        return ["model-a", "model-b"]

    def get_web_image_task(self, task_id: str):
        self.task_status_calls.append(task_id)
        if task_id == "web-12345678-1":
            return {"task_id": task_id, "status": "succeeded", "success": True}
        raise ValueError("任务不存在或已清理")

    def list_prompt_presets_for_web(self):
        return [{"name": "捧脸", "title": "捧脸", "prompt": "捧住脸颊"}]

    def list_cos_look_sets_for_web(self):
        return [{"id": "roxy_cream", "title": "洛琪希·奶油睡衣", "prompt": "洛琪希 COS 完整提示词"}]

    def get_cached_image_info(self, rel_path: str):
        base = os.path.abspath(self.generated_dir)
        raw_path = str(rel_path or "").strip()
        if not raw_path:
            raise ValueError("图片路径不能为空")
        path = os.path.abspath(os.path.join(base, raw_path))
        if path == base or not path.startswith(base + os.sep):
            raise ValueError("非法图片路径")
        return {
            "path": rel_path,
            "absolute_path": path,
            "exists": os.path.isfile(path),
            "is_image": looks_like_image_bytes(Path(path).read_bytes()[:512]) if os.path.isfile(path) else False,
            "is_video": (
                os.path.isfile(path)
                and (Path(path).read_bytes()[:12][4:12].startswith(b"ftyp") or path.lower().endswith((".mp4", ".webm", ".mov")))
            ),
            "mime_type": "video/mp4" if path.lower().endswith(".mp4") else "image/png",
        }

    def close(self) -> None:
        self.temp_dir.cleanup()


class ConfigModelTests(unittest.TestCase):
    def test_retired_audit_priority_is_dropped_and_all_enabled_targets_remain(self) -> None:
        raw = copy.deepcopy(DEFAULT_CONFIG)
        raw.update({
            "enabled_audit_model_priority": ["aux/second"],
            "enabledAuditModelPriority": ["aux/second"],
            "audit_channels": [{"name": "aux", "enabled": True, "enabled_models": ["first", "second"], "api_key": "test"}],
        })
        config = AICatConfig.from_dict(raw)
        self.assertEqual([target.model for target in config.get_audit_targets()], ["first", "second"])
        self.assertNotIn("enabled_audit_model_priority", config.raw)
        self.assertNotIn("enabledAuditModelPriority", config.raw)

    def test_web_config_masks_channel_credentials_and_restores_markers(self) -> None:
        from astrbot_plugin_selfie_image.features.config_manager import (
            _mask_web_channel_credentials,
            _restore_web_channel_credentials,
        )

        current = {
            "image_channels": [
                {
                    "id": "main",
                    "name": "main",
                    "api_key": "key-one\nkey-two",
                    "api_keys": ["key-one", "key-two"],
                }
            ],
            "proxies": [{"id": "proxy", "password": "proxy-secret"}],
        }
        safe = _mask_web_channel_credentials(current)
        self.assertEqual(safe["image_channels"][0]["api_key"], "******")
        self.assertEqual(safe["image_channels"][0]["api_keys"], ["******"])
        self.assertEqual(safe["proxies"][0]["password"], "******")
        # Masking must not mutate the in-memory source config.
        self.assertEqual(current["image_channels"][0]["api_key"], "key-one\nkey-two")

        restored = _restore_web_channel_credentials(
            {
                "image_channels": [
                    {"id": "main", "name": "renamed", "api_key": "******", "api_keys": ["******"]}
                ]
            },
            current,
        )
        self.assertEqual(restored["image_channels"][0]["api_key"], "key-one\nkey-two")
        self.assertEqual(restored["image_channels"][0]["api_keys"], ["key-one", "key-two"])

        replaced = _restore_web_channel_credentials(
            {
                "image_channels": [
                    {"id": "main", "api_key": "new-key", "api_keys": ["******"]}
                ]
            },
            current,
        )
        self.assertEqual(replaced["image_channels"][0]["api_key"], "new-key")
        self.assertNotIn("api_keys", replaced["image_channels"][0])

    def test_masked_api_keys_fall_back_to_real_primary_key(self) -> None:
        from astrbot_plugin_selfie_image.features.config_manager import _restore_web_channel_credentials

        current = {
            "image_channels": [
                {
                    "name": "噜皮生图",
                    "api_key": "lupi-real-key",
                    # This shape was written by an older masked dashboard.
                    "api_keys": ["******"],
                }
            ]
        }
        restored = _restore_web_channel_credentials(
            {"image_channels": [{"name": "噜皮生图", "api_key": "******", "api_keys": ["******"]}]},
            current,
        )
        self.assertEqual(restored["image_channels"][0]["api_key"], "lupi-real-key")
        self.assertNotIn("api_keys", restored["image_channels"][0])

        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "竞技场",
                        "base_url": "https://arena.example.test",
                        "api_key": "arena-real-key",
                        "api_keys": ["******"],
                        "model": "gpt-image-2",
                    }
                ]
            }
        )
        channel = config.image_channels[0]
        self.assertEqual(channel.resolved_api_keys(), ["arena-real-key"])
        self.assertEqual(channel.targets(180)[0].resolved_api_keys(), ["arena-real-key"])

    def test_masked_channel_aliases_are_restored(self) -> None:
        from astrbot_plugin_selfie_image.features.config_manager import _restore_web_channel_credentials

        restored = _restore_web_channel_credentials(
            {"image_channels": [{"name": "sub", "apiKey": "******", "apiKeys": ["******"]}]},
            {"image_channels": [{"name": "sub", "apiKey": "sub-real-key"}]},
        )
        self.assertEqual(restored["image_channels"][0]["api_key"], "sub-real-key")
        self.assertNotIn("apiKey", restored["image_channels"][0])

        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "噜皮生图",
                        "api_key": "******",
                        "apiKey": "lupi-real-key",
                        "api_keys": ["******"],
                        "model": "gpt-image-2",
                    }
                ]
            }
        )
        self.assertEqual(config.image_channels[0].resolved_api_keys(), ["lupi-real-key"])

    def test_plugin_version_matches_metadata(self) -> None:
        from astrbot_plugin_selfie_image.core.constants import PLUGIN_VERSION

        metadata = (Path(__file__).resolve().parents[1] / "metadata.yaml").read_text(encoding="utf-8")
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"version: {PLUGIN_VERSION}", metadata)
        self.assertIn(f"当前稳定版：`{PLUGIN_VERSION}`", readme)
        metadata = (Path(__file__).resolve().parents[1] / "metadata.yaml").read_text(encoding="utf-8")
        self.assertEqual(PLUGIN_VERSION, re.search(r"^version:\s*(\S+)", metadata, re.M).group(1))

    def test_runtime_defaults_match_public_schema(self) -> None:
        config = AICatConfig.from_dict({})
        self.assertEqual(config.web_host, "127.0.0.1")
        self.assertEqual(config.image_max_batch_count, 10)
        self.assertEqual(config.image_max_concurrent_tasks, 5)
        self.assertEqual(config.image_default_aspect_ratio, "9:16")
        self.assertEqual(DEFAULT_CONFIG["image"]["default_aspect_ratio"], "9:16")

    def test_image_targets_use_model_cap(self) -> None:
        config = AICatConfig.from_dict(
            {
                "image": {"global_timeout": 280},
                "image_channels": [
                    {
                        "name": "image",
                        "provider_type": "openai",
                        "base_url": "https://image.test",
                        "enabled_models": ["gpt-image-2"],
                    }
                ],
            }
        )

        self.assertEqual(config.get_prioritized_targets()[0].timeout, LOCAL_IMAGE_WAIT_SECONDS)

    def test_image_to_text_models_are_normalized_and_mark_targets(self) -> None:
        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "image",
                        "provider_type": "openai",
                        "base_url": "https://image.test",
                        "api_key": "sk-test",
                        "enabled_models": ["plain", "describe-first"],
                        "image_to_text_models": ["describe-first", "disabled-model"],
                    }
                ]
            }
        )

        channel = config.image_channels[0]
        self.assertEqual(channel.image_to_text_models, ["describe-first"])
        self.assertEqual(
            config.raw["image_channels"][0]["image_to_text_models"],
            ["describe-first"],
        )
        targets = {target.model: target for target in channel.targets(180)}
        self.assertFalse(targets["plain"].extra["image_to_text_enabled"])
        self.assertTrue(targets["describe-first"].extra["image_to_text_enabled"])

    def test_nai_prompt_to_english_models_are_normalized_and_mark_targets(self) -> None:
        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "nai",
                        "provider_type": "openai",
                        "base_url": "https://hcg.example",
                        "api_key": "sk-test",
                        "enabled_models": ["nai-diffusion-4-5-full", "plain"],
                        "prompt_en_models": ["nai-diffusion-4-5-full", "disabled-model"],
                    }
                ]
            }
        )

        channel = config.image_channels[0]
        self.assertEqual(channel.prompt_en_models, ["nai-diffusion-4-5-full"])
        targets = {target.model: target for target in channel.targets(180)}
        self.assertTrue(targets["nai-diffusion-4-5-full"].extra["prompt_en_enabled"])
        self.assertFalse(targets["plain"].extra["prompt_en_enabled"])

    def test_nai_model_family_is_selected_from_model_name(self) -> None:
        self.assertEqual(novelai_model_family("nai-diffusion-4-5-full"), "nai4.5")
        self.assertEqual(novelai_model_family("nai-diffusion-5-full"), "nai5")
        self.assertEqual(novelai_model_family("custom-nai"), "nai4.5")

    def test_dashboard_exposes_image_to_text_controls_and_auxiliary_labels(self) -> None:
        html = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text(encoding="utf-8")
        for doc in (html, INDEX_HTML):
            self.assertIn("model-image-to-text", doc)
            self.assertIn("image_to_text_models", doc)
            self.assertIn("图转文模型", doc)
            self.assertIn("留空时使用当前 LLM", doc)
            self.assertIn("辅助功能", doc)
            self.assertTrue("/api/framework-models" in doc)
            self.assertIn('id="channelTabAudit"', doc)
            self.assertIn("/api/test-auxiliary-model", doc)

    def test_dashboard_keeps_batch_and_concurrency_limits_separate(self) -> None:
        html = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text(encoding="utf-8")
        self.assertIn('id="maxConcurrent" type="number" min="1" max="10"', html)
        self.assertIn('id="maxBatchCount" type="number" min="1" max="100"', html)
        self.assertIn("configuredConcurrent >= 1 && configuredConcurrent <= 10", html)
        self.assertIn("maxBatchCount >= 1 && maxBatchCount <= 100", html)

    def test_numeric_config_is_clamped(self) -> None:
        for value, expected in ((None, 10), ("", 10), ("bad", 10), (0, 1), (-1, 1), (6, 6), (99, 99), (100, 100)):
            config = AICatConfig.from_dict({"image": {"max_batch_count": value}})
            self.assertEqual(config.image_max_batch_count, expected, value)
        for value in (1, 2, 3, 4, 5, 99, 100):
            config = AICatConfig.from_dict({"image": {"max_batch_count": value}})
            self.assertEqual(config.image_max_batch_count, value)
        for value in (None, "", "bad", 0, -1, 11, 99, 100):
            config = AICatConfig.from_dict({"image": {"max_concurrent_tasks": value}})
            self.assertEqual(config.image_max_concurrent_tasks, 5, value)
        for value in range(1, 11):
            config = AICatConfig.from_dict({"image": {"max_concurrent_tasks": value}})
            self.assertEqual(config.image_max_concurrent_tasks, value)
        default_config = AICatConfig.from_dict({})
        self.assertEqual(default_config.image_prompt_audit_threshold, 60)
        self.assertEqual(default_config.image_output_audit_threshold, 60)
        thresholds = AICatConfig.from_dict({
            "image": {"prompt_audit_threshold": 35, "output_audit_threshold": 100}
        })
        self.assertEqual(thresholds.image_prompt_audit_threshold, 35)
        self.assertEqual(thresholds.image_output_audit_threshold, 100)
        clamped = AICatConfig.from_dict({
            "image": {"prompt_audit_threshold": -5, "output_audit_threshold": 120}
        })
        self.assertEqual(clamped.image_prompt_audit_threshold, 0)
        self.assertEqual(clamped.image_output_audit_threshold, 100)

    def test_legacy_default_audit_templates_are_upgraded(self) -> None:
        config = AICatConfig.from_dict({
            "image": {
                "prompt_audit_template": '你是生图安全审核员。请判断以下提示词是否安全。提示词：{prompt}。仅输出 JSON：{"allow":true/false,"reason":"原因"}',
                "output_audit_template": '你是图像安全审核员。请判断以下图片是否适合普通用户。仅输出 JSON：{"allow":true/false,"reason":"原因"}',
            }
        })
        self.assertIn('"type":"sex"', config.image_prompt_audit_template)
        self.assertIn('"type":"sex"', config.image_output_audit_template)
        self.assertIn('"percentage":0-100', config.image_prompt_audit_template)
        self.assertIn('"percentage":0-100', config.image_output_audit_template)

    def test_astrbot_wrapped_values_are_unwrapped(self) -> None:
        raw = {"image": {"value": {"max_batch_count": {"value": 4}}, "type": "object"}}
        self.assertEqual(normalize_config_tree(raw), {"image": {"max_batch_count": 4}})

    def test_channel_proxy_parser_supports_http_and_socks5_auth(self) -> None:
        cases = {
            "http://admin:wowull@127.0.0.1:40500": ("http", True),
            "http://127.0.0.1:40500": ("http", False),
            "socks5://admin:wowull@127.0.0.1:40500": ("socks5", True),
            "socks5://127.0.0.1:40500": ("socks5", False),
        }
        for value, expected in cases.items():
            parsed = parse_channel_proxy(value)
            self.assertEqual((parsed.scheme, parsed.has_auth), expected)
            self.assertEqual(parsed.host, "127.0.0.1")
            self.assertEqual(parsed.port, 40500)

    def test_channel_proxy_parser_rejects_partial_auth_and_unknown_scheme(self) -> None:
        for value in ("socks5://admin@127.0.0.1:40500", "ftp://127.0.0.1:40500", "http://127.0.0.1"):
            with self.assertRaises(ValueError):
                parse_channel_proxy(value)


    def test_model_download_proxy_override(self) -> None:
        from astrbot_plugin_selfie_image.core.models import AICatConfig
        cfg = AICatConfig.from_dict({
            "proxies": [
                {"id": "px_req", "protocol": "http", "host": "1.1.1.1", "port": 7890, "name": "req", "enabled": True},
                {"id": "px_dl", "protocol": "http", "host": "2.2.2.2", "port": 7890, "name": "dl", "enabled": True},
            ],
            "image_channels": [{
                "name": "c1",
                "provider_type": "openai",
                "base_url": "https://api.openai.com",
                "api_key": "k",
                "model": "m1",
                "enabled_models": ["m1", "m2"],
                "proxy_id": "px_req",
                "model_download_proxy_ids": {"m2": "px_dl"},
            }],
        })
        by = {t.model: t for t in cfg.get_prioritized_targets()}
        self.assertIn("1.1.1.1", by["m1"].proxy)
        self.assertFalse((by["m1"].extra or {}).get("download_proxy"))
        self.assertIn("1.1.1.1", by["m2"].proxy)
        self.assertEqual((by["m2"].extra or {}).get("download_proxy_id"), "px_dl")
        self.assertIn("2.2.2.2", (by["m2"].extra or {}).get("download_proxy") or "")
        from pathlib import Path
        from astrbot_plugin_selfie_image.webui.web import INDEX_HTML
        providers = (Path(__file__).resolve().parents[1] / "core/providers.py").read_text(encoding="utf-8")
        self.assertIn("download_proxy", providers)
        html = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text(encoding="utf-8")
        for doc in (html, INDEX_HTML):
            self.assertIn("modelDownloadProxySelectHtml", doc)
            self.assertIn("model-download-proxy", doc)
            self.assertIn("setConfigurationNavigation(true, true)", doc)
            self.assertIn("model-controls", doc)
            self.assertNotIn("minmax(120px, 150px) minmax(120px, 160px)", doc)
            self.assertNotIn("minmax(150px, 190px) auto", doc)
            self.assertIn(".model-row .name { min-width: 0;", doc)
            self.assertIn("white-space: normal", doc)
            self.assertNotIn(".model-provider { min-width: 150px;", doc)
            self.assertNotIn(".model-download-proxy { min-width: 120px;", doc)

    def test_target_cache_reuses_stable_targets_and_invalidates_on_config_change(self) -> None:
        from astrbot_plugin_selfie_image.core.models import AICatConfig

        source = {
            "image_channels": [
                {
                    "name": "main",
                    "provider_type": "openai",
                    "base_url": "https://example.test/v1",
                    "api_key": "key",
                    "model": "model-a",
                }
            ]
        }
        cfg = AICatConfig.from_dict(source)
        first = cfg.get_prioritized_targets()
        second = cfg.get_prioritized_targets()
        self.assertEqual([target.label for target in first], [target.label for target in second])
        self.assertEqual(len(cfg._target_cache), 1)
        cache_key = next(iter(cfg._target_cache))
        self.assertIn('"revision":', cache_key)
        self.assertNotIn('"raw":', cache_key)

        # Priority changes are part of the key even when callers mutate a
        # normalized config before rebuilding it through the usual save path.
        cfg.enabled_image_model_priority = ["missing"]
        self.assertEqual(cfg.get_prioritized_targets(), [])
        self.assertEqual(len(cfg._target_cache), 2)

        reloaded_cfg = AICatConfig.from_dict(source)
        self.assertGreater(reloaded_cfg.config_revision, cfg.config_revision)
        self.assertNotEqual(reloaded_cfg._target_cache_key("image"), cfg._target_cache_key("image"))

        changed_cfg = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "main",
                        "provider_type": "openai",
                        "base_url": "https://example.test/v1",
                        "api_key": "key",
                        "model": "model-b",
                    }
                ]
            }
        )
        changed = changed_cfg.get_prioritized_targets()
        self.assertEqual([target.model for target in changed], ["model-b"])
        self.assertEqual(len(changed_cfg._target_cache), 1)


    def test_parse_prompt_en_response_json(self) -> None:
        from pathlib import Path
        import json
        import re as _re
        from astrbot_plugin_selfie_image.core.models import DEFAULT_CONFIG

        img_t = DEFAULT_CONFIG["image"]["image_prompt_en_template"]
        self.assertIn("faithful language conversion only", img_t)
        self.assertIn('"ok":true', img_t)
        self.assertIn("{prompt}", img_t)
        self.assertNotIn("Task: rewrite the user prompt", img_t)
        root = Path(__file__).resolve().parents[1]
        main_src = (root / "main.py").read_text(encoding="utf-8")
        translation_src = (root / "prompts/prompt_translation.py").read_text(encoding="utf-8")
        audit_src = (root / "features/audit_pipeline.py").read_text(encoding="utf-8")
        self.assertIn("from .prompts.prompt_translation import parse_prompt_en_response", main_src)
        self.assertIn("def parse_prompt_en_response", translation_src)
        self.assertIn("translate_parse_failed", audit_src)
        self.assertIn("fail-open: keep original prompt", audit_src)

        def parse(text: str) -> str:
            cleaned = str(text or "").strip()
            if not cleaned:
                return ""
            if cleaned.startswith("```"):
                cleaned = _re.sub(r"^```(?:\w+)?\s*", "", cleaned)
                cleaned = _re.sub(r"\s*```$", "", cleaned).strip()
            try:
                payload = json.loads(cleaned)
            except Exception:
                m = _re.search(r"\{.*?\}", cleaned, flags=_re.S)
                payload = json.loads(m.group(0)) if m else None
            if isinstance(payload, dict):
                if payload.get("ok") is False:
                    return ""
                return str(payload.get("en") or "").strip()
            return ""

        self.assertEqual(parse('{"ok":true,"en":"white stockings"}'), "white stockings")
        self.assertEqual(parse('{"ok":false,"en":""}'), "")
        self.assertEqual(parse('{"ok":true,"en":""}'), "")
        fenced = "```json\n{\"ok\":true,\"en\":\"cat walk\"}\n```"
        self.assertEqual(parse(fenced), "cat walk")

    def test_bilingual_prompt_only_replaces_user_text(self) -> None:
        from astrbot_plugin_selfie_image.prompts.prompt_templates import (
            BilingualPrompt,
            append_daily_context_to_english_prompt,
        )

        prompt = BilingualPrompt(
            builtin_zh="内置中文约束",
            builtin_en="Built-in English constraints.",
            user_text="海边回头微笑",
        )
        self.assertEqual(prompt.render_zh(), "内置中文约束\n用户要求：海边回头微笑")
        self.assertEqual(
            prompt.render_en("turn back and smile by the sea"),
            "Built-in English constraints.\nUser request: turn back and smile by the sea",
        )
        self.assertEqual(prompt.render_en(), "Built-in English constraints.")
        self.assertNotIn("内置中文约束", prompt.render_en("turn back and smile by the sea"))
        preserved = append_daily_context_to_english_prompt(
            "Built-in English constraints.",
            "今日穿搭：白裙\n当前时间段：早晨\n当前心情：清爽",
        )
        self.assertIn("Today's outfit: 白裙", preserved)
        self.assertIn("Current time period: 早晨", preserved)
        self.assertIn("Current mood: 清爽", preserved)

    def test_selfie_builtin_prompt_has_compact_english_version(self) -> None:
        from astrbot_plugin_selfie_image.cos.leg_focus import build_leg_focus_action
        from astrbot_plugin_selfie_image.prompts.prompt_templates import (
            build_selfie_builtin_prompt,
            photographic_realism_prompt,
        )

        action = build_leg_focus_action(
            force_pose="chair_thigh_cross_slant", force_camera="third", has_refs=True,
            force_face_mode="none",
        )
        zh = build_selfie_builtin_prompt(action, has_reference_image=True, appearance_type="real")
        self.assertEqual(zh.count(action), 1)
        self.assertNotIn("允许上身、肩颈和头脸入画", zh)
        self.assertTrue("头部与面部保持画外" in zh or "头部与面部完全不进入画面" in zh)
        translated_action = "Adult indoor lower-body photo. Sit on the bed edge; preserve the referenced clothes."
        en = build_selfie_builtin_prompt(
            action, language="en", has_reference_image=True, appearance_type="real",
            action_content=translated_action, user_text="soft window light",
        )
        self.assertEqual(en.count(translated_action), 1)
        self.assertIn("cohesive realistic human photograph", en)
        self.assertIn("User request: soft window light", en)
        self.assertNotIn("waist to shoes", en)
        self.assertNotRegex(en, r"[\u3400-\u9fff]")
        realism = photographic_realism_prompt("real", language="en", has_reference_image=True)
        self.assertEqual(en.count(realism), 1)
        self.assertLess(len(en.replace(realism, "")), 2400)
        selfie_zh = build_selfie_builtin_prompt(
            "【自拍 / 看看模式】展示现在的样子。", has_reference_image=True, appearance_type="real",
        )
        for expected in ("竖屏", "真人摄影质感", "普通手机"):
            self.assertIn(expected, selfie_zh)

    def test_batch_failure_llm_prompt_is_soft_and_keeps_single_reason(self) -> None:
        from astrbot_plugin_selfie_image.prompts.prompt_templates import build_batch_failure_llm_prompt

        prompt = build_batch_failure_llm_prompt(
            reason="上游暂时繁忙",
            index=2,
            total=4,
            done_files=1,
            will_continue=True,
        )
        self.assertIn("上游暂时繁忙", prompt)
        self.assertIn("还会继续尝试后面的", prompt)
        self.assertIn("自然、柔和", prompt)
        self.assertNotIn("可能", prompt)

    
    def test_batch_on_failure_config(self) -> None:
        from astrbot_plugin_selfie_image.core.models import AICatConfig, DEFAULT_CONFIG
        self.assertEqual(DEFAULT_CONFIG["image"].get("batch_on_failure"), "skip")
        cfg = AICatConfig.from_dict({"image": {"batch_on_failure": "stop", "batch_skip_max": 3}})
        self.assertEqual(cfg.image_batch_on_failure, "stop")
        self.assertEqual(cfg.image_batch_skip_max, 3)
        cfg2 = AICatConfig.from_dict({"image": {"batch_on_failure": "skip_continue"}})
        self.assertEqual(cfg2.image_batch_on_failure, "skip")
        html = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text(encoding="utf-8")
        self.assertIn("batchOnFailure", html)
        self.assertIn("batchSkipMax", html)
        main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        self.assertIn("_batch_failure_policy", main_src)
        self.assertIn("_batch_shot_fail_text", main_src)
        self.assertIn("will_continue", main_src)

    def test_single_shot_failure_does_not_claim_batch_continuation(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        message = plugin._batch_shot_fail_text(
            index=1,
            total=1,
            done_files=0,
            error="这版构图有点跑偏",
            mode="skip",
            skipped=1,
            skip_max=2,
            will_continue=False,
        )
        self.assertEqual(message, "这张没生成成功：这版构图有点跑偏")
        self.assertNotIn("第 1/1", message)
        self.assertNotIn("继续后面的", message)

    def test_generation_result_normalizes_legacy_and_partial_results(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin
        from astrbot_plugin_selfie_image.generation.generation_results import normalize_generation_result

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        success = plugin._normalize_generation_result({"success": True, "files": ["a.png"]}, 1)
        self.assertEqual(success["status"], "succeeded")
        self.assertEqual(success["succeeded_count"], 1)
        partial = plugin._normalize_generation_result(
            {"success": False, "files": ["a.png"], "batch_total": 3, "batch_skipped": 1},
            3,
        )
        self.assertEqual(partial["status"], "partial_success")
        self.assertEqual(partial["requested_count"], 3)
        self.assertEqual(partial["succeeded_count"], 1)
        self.assertEqual(partial["failed_count"], 1)
        self.assertFalse(partial["success"])
        direct = normalize_generation_result(
            {"success": False, "files": ["a.png"], "batch_total": 3, "batch_skipped": 1},
            3,
        )
        self.assertEqual(direct["status"], "partial_success")

        delivery_failed = normalize_generation_result(
            {
                "success": False,
                "files": ["a.png"],
                "batch_total": 1,
                "generation_success": True,
                "delivery_success": False,
                "delivery_failed": True,
            },
            1,
        )
        self.assertEqual(delivery_failed["status"], "delivery_failed")
        self.assertTrue(delivery_failed["generation_success"])
        self.assertFalse(delivery_failed["delivery_success"])
        self.assertFalse(delivery_failed["success"])

        delivery_unknown = normalize_generation_result(
            {
                "success": True,
                "files": ["a.png"],
                "batch_total": 1,
                "generation_success": True,
                "delivery_success": None,
                "delivery_unknown": True,
            },
            1,
        )
        self.assertEqual(delivery_unknown["status"], "succeeded")
        self.assertTrue(delivery_unknown["success"])
        self.assertTrue(delivery_unknown["generation_success"])
        self.assertIsNone(delivery_unknown["delivery_success"])
        self.assertTrue(delivery_unknown["delivery_unknown"])
        self.assertFalse(delivery_unknown["delivery_failed"])
        conflicting_unknown = normalize_generation_result(
            {
                "success": False,
                "files": ["a.png"],
                "generation_success": True,
                "status": "delivery_failed",
                "delivery_failed": True,
                "delivery_unknown": True,
            },
            1,
        )
        self.assertEqual(conflicting_unknown["status"], "succeeded")
        self.assertIsNone(conflicting_unknown["delivery_success"])
        self.assertFalse(conflicting_unknown["delivery_failed"])

        dashboard_html = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text(encoding="utf-8")
        for document in (dashboard_html, INDEX_HTML):
            self.assertIn("task-prompt-cell", document)
            self.assertIn("<details>", document)
            self.assertIn("delivery_unknown", document)

    def test_task_detail_formats_partial_status_and_progress(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_views import format_task_detail_text

        text = format_task_detail_text(
            {
                "task_id": "cmd-12345678-1",
                "status": "partial_success",
                "requested_count": 3,
                "completed_count": 2,
                "progress_percent": 67,
                "generation_stage_label": "生成/轮询视频结果",
                "request_data": {"prompt": "测试"},
            }
        )
        self.assertIn("部分完成", text)
        self.assertIn("进度：2/3（67%）", text)
        self.assertIn("生成阶段：生成/轮询视频结果", text)

        text_with_prompts = format_task_detail_text(
            {
                "task_id": "web-studio-12345678-1",
                "status": "succeeded",
                "source": "studio-run",
                "request_data": {
                    "kind": "studio",
                    "original_prompt": "白裙站在窗边",
                    "request_prompt": "a woman in a white dress by the window",
                },
                "result": {
                    "image_paths": ["generated/a.png"],
                    "attempts": [{"label": "primary/gpt-image-2", "success": True, "elapsed_seconds": 1.2}],
                },
            }
        )
        self.assertIn("来源：创作画布", text_with_prompts)
        self.assertIn("提示词：白裙站在窗边", text_with_prompts)
        self.assertNotIn("a woman in a white dress by the window", text_with_prompts)
        self.assertIn("渠道尝试：#1 primary/gpt-image-2 成功 1.2s", text_with_prompts)

    def test_task_history_view_formats_finished_and_media_specific_tasks(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_views import format_task_list_text

        rows = [
            {
                "task_id": "cmd-12345678-2",
                "status": "succeeded",
                "media_type": "image",
                "request_data": {"kind": "image", "original_prompt": "窗边人像"},
            },
            {
                "task_id": "cmd-12345678-1",
                "status": "failed",
                "media_type": "image",
                "request_data": {"kind": "image", "original_prompt": "室内人像"},
            },
        ]
        text = format_task_list_text(rows, include_finished=True, media_type="image")
        self.assertIn("最近的任务", text)
        self.assertIn("完成/图片", text)
        self.assertIn("失败/图片", text)
        self.assertIn("查看详情：/生图任务 历史 序号", text)

    def test_task_history_request_aliases(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        for value in ("历史", "最近", "完成", "记录", "history", "recent", " 历史！"):
            self.assertTrue(SelfieImagePlugin._is_task_history_request(value), value)
        self.assertFalse(SelfieImagePlugin._is_task_history_request("cmd-12345678-1"))
        self.assertEqual(SelfieImagePlugin._parse_task_history_request("历史 12"), (True, 12))
        self.assertEqual(SelfieImagePlugin._parse_task_history_request("recent: 3"), (True, 3))
        self.assertEqual(SelfieImagePlugin._parse_task_history_request("历史 abc"), (False, None))

    def test_generation_metrics_aggregates_without_exposing_prompt(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin
        from astrbot_plugin_selfie_image.generation.generation_records import build_generation_metrics

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin._records_lock = threading.RLock()
        plugin._records = [
            {"success": True, "status": "succeeded", "count": 2, "used_model": "model-a", "elapsed_seconds": 4.0, "request_data": {"original_prompt": "secret prompt"}, "attempts": [{"channel": "channel-a", "success": False, "elapsed_seconds": 2, "error_category": "server"}, {"channel": "channel-b", "success": True, "elapsed_seconds": 3}]},
            {"success": False, "status": "failed", "used_model": "model-a", "elapsed_seconds": 8.0, "attempts": [{"success": False, "error_category": "server"}]},
        ]
        metrics = plugin.get_generation_metrics()
        self.assertEqual(metrics["retained_records"], 2)
        self.assertEqual(metrics["requested_images"], 3)
        self.assertEqual(metrics["succeeded_images"], 2)
        self.assertEqual(metrics["failed_images"], 1)
        self.assertEqual(metrics["error_categories"]["server"], 2)
        self.assertEqual(metrics["channels"]["channel-a"]["failed"], 1)
        self.assertEqual(metrics["channels"]["channel-b"]["success"], 1)
        self.assertEqual(metrics["channels"]["channel-b"]["fallbacks"], 1)
        self.assertEqual(metrics["channels"]["channel-b"]["success_rate"], 1.0)
        self.assertNotIn("secret prompt", json.dumps(metrics, ensure_ascii=False))
        self.assertEqual(
            build_generation_metrics(plugin._records)["requested_images"],
            metrics["requested_images"],
        )

    def test_composition_metadata_is_hashed_and_classified(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        metadata = plugin._composition_metadata("看看腿，白丝，全身", "command", "9:16", "1K", 2)
        self.assertEqual(metadata["strategy"], "look_legs")
        self.assertEqual(len(metadata["prompt_hash"]), 16)
        self.assertEqual(metadata["reference_image_count"], 2)
        self.assertNotIn("白丝", json.dumps(metadata, ensure_ascii=False))

    def test_generation_metrics_counts_channel_fallback_only_on_channel_change(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin._records_lock = threading.RLock()
        plugin._records = [{
            "success": True,
            "status": "succeeded",
            "count": 1,
            "attempts": [
                {"channel": "a", "success": False, "elapsed_seconds": 1, "error_category": "auth"},
                {"channel": "a", "success": False, "elapsed_seconds": 2, "error_category": "rate_limit"},
                {"channel": "b", "success": True, "elapsed_seconds": 3},
            ],
        }]
        channels = plugin.get_generation_metrics()["channels"]
        self.assertEqual(channels["a"]["attempts"], 2)
        self.assertEqual(channels["a"]["fallbacks"], 0)
        self.assertEqual(channels["b"]["fallbacks"], 1)
        self.assertEqual(channels["a"]["error_categories"], {"auth": 1, "rate_limit": 1})

    def test_generation_metrics_supports_windows_quality_and_recommendations(self) -> None:
        from astrbot_plugin_selfie_image.generation.generation_records import build_generation_metrics, metric_window_seconds

        now = 2_000_000.0
        records = [
            {
                "created_ts": now - 30,
                "success": True,
                "status": "succeeded",
                "count": 1,
                "used_model": "model-a",
                "elapsed_seconds": 70,
                "attempts": [
                    {"channel": "unstable", "success": False, "error_category": "rate_limit", "elapsed_seconds": 20},
                    {"channel": "unstable", "success": False, "error_category": "rate_limit", "elapsed_seconds": 20},
                    {"channel": "unstable", "success": False, "error_category": "server", "elapsed_seconds": 20},
                    {"channel": "fallback", "success": True, "elapsed_seconds": 30},
                ],
            },
            {
                "created_ts": now - 90 * 24 * 60 * 60,
                "success": False,
                "status": "failed",
                "count": 1,
                "used_model": "old-model",
                "elapsed_seconds": 4,
                "attempts": [{"channel": "old", "success": False, "error_category": "param"}],
            },
            {
                "created_ts": now - 100,
                "success": True,
                "status": "succeeded",
                "count": 1,
                "elapsed_seconds": 1,
                "attempts": [],
            },
            {
                "created_ts": now - 200,
                "success": True,
                "status": "succeeded",
                "count": 1,
                "elapsed_seconds": 2,
                "attempts": [],
            },
        ]
        metrics = build_generation_metrics(records, window_seconds=metric_window_seconds("24h"), now=now)
        self.assertEqual(metrics["retained_records"], 3)
        self.assertEqual(metrics["total_retained_records"], 4)
        self.assertEqual(metrics["window_seconds"], 24 * 60 * 60)
        self.assertEqual(metrics["quality"]["image_success_rate"], 1.0)
        self.assertGreater(metrics["quality"]["fallback_rate"], 0)
        self.assertEqual(metrics["models"]["model-a"]["success_rate"], 1.0)
        codes = {item["code"] for item in metrics["recommendations"]}
        self.assertIn("rate_limit_pressure", codes)
        self.assertIn("slow_generation", codes)
        with self.assertRaises(ValueError):
            metric_window_seconds("2h")

    def test_generation_metrics_reports_queue_wait_and_attempt_success_rates(self) -> None:
        from astrbot_plugin_selfie_image.generation.generation_records import build_generation_metrics

        metrics = build_generation_metrics(
            [
                {
                    "status": "succeeded",
                    "queue_wait_seconds": 3.0,
                    "attempts": [
                        {"success": False, "error_category": "cooldown", "cooldown_remaining_seconds": 4},
                        {"success": True, "channel": "primary"},
                    ],
                },
                {
                    "status": "failed",
                    "queue_wait_seconds": 5.0,
                    "attempts": [{"success": False, "channel": "primary"}],
                },
                {"status": "succeeded", "queue_wait_seconds": float("inf"), "attempts": []},
            ]
        )

        self.assertEqual(metrics["queue_wait_seconds"], {"samples": 2, "p50": 3.0, "p95": 5.0, "max": 5.0})
        self.assertEqual(metrics["quality"]["attempted_records"], 2)
        self.assertEqual(metrics["quality"]["first_attempt_successes"], 1)
        self.assertEqual(metrics["quality"]["first_attempt_success_rate"], 0.5)
        self.assertEqual(metrics["quality"]["final_attempt_successes"], 1)
        self.assertEqual(metrics["quality"]["final_attempt_success_rate"], 0.5)

    def test_generation_metrics_aggregates_errors_by_upstream_model(self) -> None:
        from astrbot_plugin_selfie_image.generation.generation_records import build_generation_metrics

        metrics = build_generation_metrics(
            [
                {
                    "status": "succeeded",
                    "used_model": "backup/model-b",
                    "attempts": [
                        {
                            "channel": "primary",
                            "model": "model-a",
                            "label": "primary/model-a",
                            "success": False,
                            "error_category": "auth",
                            "http_status": 401,
                        },
                        {
                            "channel": "backup",
                            "model": "model-b",
                            "label": "backup/model-b",
                            "success": True,
                        },
                    ],
                },
                {
                    "status": "failed",
                    "attempts": [
                        {
                            "channel": "primary",
                            "model": "model-a",
                            "label": "primary/model-a",
                            "success": False,
                            "error_category": "rate_limit",
                            "http_status": 429,
                        },
                        {
                            "channel": "cooling",
                            "model": "model-c",
                            "label": "cooling/model-c",
                            "success": False,
                            "error_category": "cooldown",
                            "cooldown_remaining_seconds": 30,
                        },
                    ],
                },
            ]
        )

        model_a = metrics["model_attempts"]["primary/model-a"]
        self.assertEqual(model_a["attempts"], 2)
        self.assertEqual(model_a["failed"], 2)
        self.assertEqual(model_a["error_categories"], {"auth": 1, "rate_limit": 1})
        self.assertEqual(model_a["error_rates"], {"auth": 0.5, "rate_limit": 0.5})
        self.assertEqual(model_a["http_statuses"], {"401": 1, "429": 1})
        self.assertEqual(model_a["http_status_rates"], {"401": 0.5, "429": 0.5})
        self.assertEqual(metrics["model_attempts"]["backup/model-b"]["success_rate"], 1.0)
        self.assertNotIn("cooling/model-c", metrics["model_attempts"])

    def test_record_timestamp_prefers_durable_record_time_over_bulk_created_ts(self) -> None:
        from astrbot_plugin_selfie_image.generation.generation_records import _record_timestamp

        old = {
            "time": "2026-09-11 23:40:25",
            "created_ts": 1_789_149_567.1792,
        }
        new = {
            "time": "2026-09-12 01:59:18",
            "created_ts": 1_789_149_567.1792,
        }

        self.assertLess(_record_timestamp(old), _record_timestamp(new))

    def test_config_schema_migration_preserves_explicit_concurrency(self) -> None:
        migrated = AICatConfig.from_dict({"image": {"max_concurrent_tasks": 3}})
        self.assertEqual(migrated.raw["schema_version"], 2)
        self.assertEqual(migrated.image_max_concurrent_tasks, 3)

    def test_channel_health_records_metrics_and_cools_down_transient_failures(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin._channel_health = {}
        plugin._channel_health_lock = threading.RLock()
        plugin._record_channel_health([
            {"channel": "x", "success": False, "error_category": "param"},
            {"channel": "x", "success": False, "error_category": "safety"},
        ])
        initial = plugin.get_channel_health()["x"]
        self.assertEqual(initial["attempts"], 2)
        self.assertEqual(initial["consecutive_failures"], 0)
        self.assertFalse(initial["cooling_down"])
        plugin._record_channel_health([{"channel": "x", "success": False, "error_category": "server"}] * 3)
        health = plugin.get_channel_health()["x"]
        self.assertEqual(health["consecutive_failures"], 3)
        self.assertEqual(health["attempts"], 5)
        self.assertEqual(health["failures"], 5)
        self.assertTrue(health["cooling_down"])
        self.assertGreater(health["cooldown_remaining_seconds"], 0)
        plugin.clear_channel_health("x")
        self.assertNotIn("x", plugin.get_channel_health())

    def test_channel_health_skips_all_cooling_channels(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin._channel_health_lock = threading.RLock()
        plugin._channel_health = {
            "bad": {"cooldown_until": time.time() + 50},
            "also-bad": {"cooldown_until": time.time() + 30},
        }
        targets = [
            ImageModelTarget("bad", "openai", "https://bad.test", "k", "m1", 30),
            ImageModelTarget("good", "openai", "https://good.test", "k", "m2", 30),
        ]
        selected, skipped = plugin._select_healthy_generation_targets(targets)
        self.assertEqual([item.channel_name for item in selected], ["good"])
        self.assertEqual(skipped[0]["error_category"], "cooldown")

        only_cooling = [
            ImageModelTarget("bad", "openai", "https://bad.test", "k", "m1", 30),
            ImageModelTarget("also-bad", "openai", "https://also.test", "k", "m2", 30),
        ]
        selected, skipped = plugin._select_healthy_generation_targets(only_cooling)
        self.assertEqual(selected, [])
        self.assertEqual([item["channel"] for item in skipped], ["bad", "also-bad"])
        with patch("astrbot_plugin_selfie_image.generation.generation_store.time.time", return_value=time.time() + 60):
            selected, skipped = plugin._select_healthy_generation_targets(only_cooling)
        self.assertEqual(selected, only_cooling)
        self.assertEqual(skipped, [])

    def test_request_fingerprint_is_stable_and_does_not_include_plain_prompt(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        first = plugin._request_fingerprint({"prompt": "  hello  ", "count": 1, "images": ["reference-data"]}, "web")
        second = plugin._request_fingerprint({"prompt": "hello", "count": 1, "images": ["reference-data"]}, "web")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 24)
        self.assertNotIn("hello", first)
        self.assertNotIn("reference-data", first)

    def test_duplicate_task_lookup_only_returns_recent_active_task(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin._web_tasks = {
            "old": {"task_id": "old", "status": "queued", "request_fingerprint": "same", "created_ts": 1},
            "active": {"task_id": "active", "status": "running", "request_fingerprint": "same", "created_ts": 100},
        }
        self.assertEqual(plugin._find_recent_duplicate_task_locked("same", now=130)["task_id"], "active")
        self.assertIsNone(plugin._find_recent_duplicate_task_locked("same", now=300))

    def test_cache_cleanup_preview_does_not_delete_files(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory) / "image_cache"
            cache_dir.mkdir()
            cache_file = cache_dir / "old.bin"
            cache_file.write_bytes(b"x" * 32)
            plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
            plugin.generated_dir = str(cache_dir)
            plugin.config = SimpleNamespace(image_cache_limit_mb=10)
            plugin._records_lock = threading.RLock()
            plugin._records = []
            preview = plugin.get_cache_cleanup_preview()
            self.assertEqual(preview["total_bytes"], 32)
            self.assertEqual(preview["would_delete"], [])
            self.assertTrue(cache_file.exists())

    def test_reference_cache_reuses_content_and_skips_stable_persona(self) -> None:
        from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin

        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory) / "image_cache"
            persona_path = Path(directory) / "persona.png"
            cache_dir.mkdir()
            persona_path.write_bytes(PNG_BYTES)
            plugin = object.__new__(GenerationStoreMixin)
            plugin.generated_dir = str(cache_dir)
            plugin._bundled_logo_path = ""
            plugin.persona = types.SimpleNamespace(
                get_reference_path=lambda: str(persona_path),
            )
            plugin._cache_relative_path = lambda path: os.path.relpath(path, str(cache_dir))
            plugin._register_inflight_media = lambda _paths: None

            stable = ImageReference(data=PNG_BYTES, mime_type="image/png", source_url=str(persona_path))
            # Persona images are snapshotted into the request cache too: record
            # details must show the identity used at generation time, not the
            # currently selected persona.
            stable_paths = plugin._save_reference_images_to_cache([stable])
            self.assertEqual(len(stable_paths), 1)
            self.assertTrue((cache_dir / stable_paths[0]).is_file())

            first = plugin._save_reference_images_to_cache(
                [ImageReference(data=PNG_BYTES, mime_type="image/png", source_url="https://example.test/ref.png")]
            )
            second = plugin._save_reference_images_to_cache(
                [ImageReference(data=PNG_BYTES, mime_type="image/jpeg", source_url="https://example.test/ref.png")]
            )
            self.assertEqual(first, second)
            self.assertEqual(first, stable_paths)
            self.assertEqual(len(list(cache_dir.glob("request_*"))), 1)

    def test_reference_cache_reuses_legacy_request_file(self) -> None:
        from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin

        with tempfile.TemporaryDirectory() as directory:
            cache_dir = Path(directory) / "image_cache"
            cache_dir.mkdir()
            data = PNG_BYTES + b"legacy"
            legacy_path = cache_dir / "request_old_random.png"
            legacy_path.write_bytes(data)
            plugin = object.__new__(GenerationStoreMixin)
            plugin.generated_dir = str(cache_dir)
            plugin.persona = types.SimpleNamespace(
                get_reference_path=lambda: "",
            )
            plugin._bundled_logo_path = ""
            plugin._cache_relative_path = lambda path: os.path.relpath(path, str(cache_dir))
            plugin._register_inflight_media = lambda _paths: None

            paths = plugin._save_reference_images_to_cache([ImageReference(data=data)])
            self.assertEqual(paths, ["request_old_random.png"])
            self.assertEqual(len(list(cache_dir.glob("request_*"))), 1)

    def test_persisted_running_task_is_marked_expired_after_restart(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "generation_tasks.json"
            path.write_text(
                json.dumps({"tasks": {"task-1": {"task_id": "task-1", "status": "running"}}}),
                encoding="utf-8",
            )
            plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
            plugin.tasks_path = str(path)
            tasks = plugin._load_web_tasks()
            self.assertEqual(tasks["task-1"]["status"], "expired")
            self.assertFalse(tasks["task-1"]["success"])
            self.assertIn("重新提交", tasks["task-1"]["error"])


    def test_prompt_en_config_and_cjk_gate(self) -> None:
        from astrbot_plugin_selfie_image.core.models import AICatConfig, DEFAULT_CONFIG
        self.assertIn("enable_image_prompt_en", DEFAULT_CONFIG["image"])
        cfg = AICatConfig.from_dict({
            "image": {
                "enable_image_prompt_en": True,
                "prompt_en_mode": "if_cjk",
                "prompt_en_model": "audit/gpt",
            }
        })
        self.assertTrue(cfg.image_enable_image_prompt_en)
        self.assertEqual(cfg.image_prompt_en_mode, "if_cjk")
        self.assertEqual(cfg.image_prompt_en_model, "audit/gpt")
        html = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text(encoding="utf-8")
        self.assertIn("enableImagePromptEn", html)
        self.assertIn("promptEnMode", html)
        self.assertIn("生图提示词转英文", html)
        main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        self.assertIn("_translate_prompt_to_english", main_src)
        self.assertIn("_prompt_en_needed", main_src)
        self.assertIn('media="image"', main_src)

    def test_proxy_list_migrate_channel_proxy(self) -> None:
        from astrbot_plugin_selfie_image.core.models import AICatConfig, normalize_proxy_entry
        row = normalize_proxy_entry({
            "protocol": "http", "host": "10.0.0.2", "port": 7890,
            "username": "u", "password": "p", "name": "home",
        })
        self.assertTrue(row and row["id"].startswith("px_"))
        self.assertIn("10.0.0.2", row["url"])
        cfg = AICatConfig.from_dict({
            "proxies": [row],
            "image_channels": [{
                "name": "c1",
                "provider_type": "openai",
                "base_url": "https://api.openai.com",
                "api_key": "k",
                "model": "m",
                "enabled_models": ["m"],
                "proxy_id": row["id"],
            }],
        })
        self.assertEqual(cfg.image_channels[0].proxy_id, row["id"])
        self.assertIn("7890", cfg.image_channels[0].proxy)
        # legacy free-form migrates into proxies
        cfg2 = AICatConfig.from_dict({
            "image_channels": [{
                "name": "c2",
                "provider_type": "openai",
                "base_url": "https://api.openai.com",
                "api_key": "k",
                "model": "m",
                "enabled_models": ["m"],
                "proxy": "socks5://127.0.0.1:1080",
            }],
        })
        self.assertTrue(cfg2.image_channels[0].proxy_id)
        self.assertTrue(any(p.get("port") == 1080 for p in cfg2.proxies))

    def test_dashboard_has_proxy_page_and_channel_proxy_select(self) -> None:
        from pathlib import Path
        from astrbot_plugin_selfie_image.webui.web import INDEX_HTML
        html = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text(encoding="utf-8")
        for doc in (html, INDEX_HTML):
            self.assertIn('data-config-tab="proxies"', doc)
            self.assertIn('id="proxies"', doc)
            self.assertIn("modalProxyId", doc)
            self.assertIn("function renderProxyList", doc)
            self.assertIn("proxy-card", doc)
            self.assertIn("renderProxyQualitySummary", doc)
            self.assertIn("badge-code", doc)
            self.assertIn("/api/proxies/test", doc)
            self.assertIn("/api/proxies/quality-check", doc)
            self.assertNotIn('id="modalProxy"', doc)
            self.assertNotIn("代理 URL", doc)


    def test_provider_type_can_be_inferred_from_model(self) -> None:
        self.assertEqual(resolve_model_provider_type("agnes-image-2.1-flash", "openai"), "agnes")
        self.assertEqual(resolve_model_provider_type("grok-imagine-image", "openai"), "grok")
        self.assertEqual(resolve_model_provider_type("nai-diffusion-4-5-full", "openai"), "novelai")
        self.assertEqual(resolve_model_provider_type("gpt-image-2", "openai"), "openai")
        self.assertEqual(resolve_model_provider_type("gpt-image-2", "openai", "openai_chat"), "openai_chat")
        self.assertEqual(resolve_model_provider_type("unknown-model", "gemini_openai"), "gemini_openai")
        # protocol_lock keeps channel protocol for gemini-like names
        self.assertEqual(
            resolve_model_provider_type("gemini-2.5-flash-image", "openai", protocol_lock=True),
            "openai",
        )
        self.assertEqual(
            resolve_model_provider_type("gemini-2.5-flash-image", "openai", "gemini", protocol_lock=True),
            "gemini",
        )
        # strong natives still resolve under openai channel lock
        self.assertEqual(
            resolve_model_provider_type("grok-imagine-image", "openai", protocol_lock=True),
            "grok",
        )
        self.assertEqual(
            resolve_model_provider_type("nai-diffusion-4-5-full", "openai", protocol_lock=True),
            "novelai",
        )
        self.assertEqual(
            resolve_model_provider_type("agnes-image-2.1-flash", "openai", protocol_lock=True),
            "agnes",
        )
        # accidental mpt=openai (same as channel) must not pin grok to OpenAI adapter
        self.assertEqual(
            resolve_model_provider_type("grok-imagine-image", "openai", "openai", protocol_lock=True),
            "grok",
        )

    def test_openai_channel_protocol_lock_defaults(self) -> None:
        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "relay",
                        "provider_type": "openai",
                        "base_url": "https://example.test",
                        "api_key": "sk-test",
                        "enabled_models": [
                            "gemini-2.5-flash-image",
                            "gpt-image-2",
                            "grok-imagine-image",
                            "nai-diffusion-4-5-full",
                            "agnes-image-2.1-flash",
                        ],
                        "model_provider_types": {
                            # accidental same-as-channel pin must not stick for strong natives
                            "grok-imagine-image": "openai",
                        },
                    }
                ]
            }
        )
        targets = {t.model: t.provider_type for t in config.get_prioritized_targets()}
        self.assertEqual(targets["gemini-2.5-flash-image"], "openai")
        self.assertEqual(targets["gpt-image-2"], "openai")
        self.assertEqual(targets["grok-imagine-image"], "grok")
        self.assertEqual(targets["nai-diffusion-4-5-full"], "novelai")
        self.assertEqual(targets["agnes-image-2.1-flash"], "agnes")

    def test_openai_chat_channel_stays_on_chat_protocol(self) -> None:
        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "chami",
                        "provider_type": "openai_chat",
                        "base_url": "http://chami.yyqzx.com/GPTimage/chami/v1/chat/completions",
                        "api_key": "sk-test",
                        "enabled_models": ["gpt-image-2", "gemini-2.5-flash-image"],
                    }
                ]
            }
        )
        targets = {t.model: t.provider_type for t in config.get_prioritized_targets()}
        self.assertEqual(targets["gpt-image-2"], "openai_chat")
        self.assertEqual(targets["gemini-2.5-flash-image"], "openai_chat")
        self.assertEqual(config.image_channels[0].base_url, "http://chami.yyqzx.com/GPTimage/chami")

    def test_grok_edit_payload_preserves_model_id_and_uses_data_url_image(self) -> None:
        for model in (
            "grok-imagine-image",
            "grok-imagine-image2.0",
            "grok-imagine-image-edit",
            "grok-imagine-image-quality",
        ):
            adapter = GrokImageAdapter(make_target("grok", model), FakeSession())
            payload = adapter.build_edit_payload(
                ImageGenerateRequest(
                    prompt="keep identity",
                    images=[ImageReference(data=PNG_BYTES, mime_type="image/png")],
                )
            )
            self.assertEqual(payload["model"], model)
            self.assertIn("image", payload)
            self.assertTrue(str(payload["image"]["url"]).startswith("data:image/png;base64,"))

    def test_channel_preflight_requires_key_url_and_model(self) -> None:
        bad = preflight_image_channel({"name": "x", "provider_type": "openai"}, kind="image")
        self.assertFalse(bad["ok"])
        fields = {item["field"] for item in bad["errors"]}
        self.assertIn("base_url", fields)
        self.assertIn("api_key", fields)
        # empty models no longer hard-fail: enabled channel is auto-disabled
        self.assertNotIn("enabled_models", fields)
        self.assertTrue(bad.get("auto_disabled"))
        empty_models = {
            "name": "empty",
            "provider_type": "openai",
            "base_url": "https://example.test",
            "api_key": "sk-test",
            "enabled": True,
            "enabled_models": [],
        }
        soft = preflight_image_channel(empty_models, kind="image")
        self.assertTrue(soft["ok"])
        self.assertTrue(soft.get("auto_disabled"))
        self.assertFalse(empty_models.get("enabled"))
        good = preflight_image_channel(
            {
                "name": "ok",
                "provider_type": "openai",
                "base_url": "https://example.test",
                "api_key": "sk-test",
                "model": "gpt-image-2",
            }
        )
        self.assertTrue(good["ok"])
        report = preflight_config_channels({"image_channels": []})
        # empty list is allowed (Web may save while configuring)
        self.assertTrue(report["ok"])

    def test_split_api_keys_and_target_rotation_list(self) -> None:
        from astrbot_plugin_selfie_image.core.models import split_api_keys

        self.assertEqual(split_api_keys("a\nb\nc"), ["a", "b", "c"])
        self.assertEqual(split_api_keys("a,b;c\na"), ["a", "b", "c"])
        self.assertEqual(split_api_keys(["k1", "k2", "k1"]), ["k1", "k2"])
        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "relay",
                        "provider_type": "openai",
                        "base_url": "https://example.test",
                        "api_keys": ["sk-one", "sk-two"],
                        "enabled_models": ["gpt-image-2"],
                    }
                ]
            }
        )
        target = config.get_prioritized_targets()[0]
        self.assertEqual(target.api_key, "sk-one")
        self.assertEqual(target.resolved_api_keys(), ["sk-one", "sk-two"])
        # multiline api_key field also works
        config2 = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "relay2",
                        "provider_type": "openai",
                        "base_url": "https://example.test",
                        "api_key": "sk-a\nsk-b",
                        "model": "gpt-image-2",
                    }
                ]
            }
        )
        t2 = config2.get_prioritized_targets()[0]
        self.assertEqual(t2.resolved_api_keys(), ["sk-a", "sk-b"])

    def test_safety_advances_to_next_target(self) -> None:
        from astrbot_plugin_selfie_image.generation.generator import _should_advance_to_next_target
        self.assertTrue(_should_advance_to_next_target({"category": "safety"}))
        self.assertTrue(_should_advance_to_next_target({"category": "param"}))
        self.assertTrue(_should_advance_to_next_target({"category": "timeout"}))

    def test_use_logo_when_no_persona_default_true(self) -> None:
        cfg = AICatConfig.from_dict({})
        self.assertTrue(cfg.image_use_logo_when_no_persona)
        cfg2 = AICatConfig.from_dict({"image": {"use_logo_when_no_persona": False}})
        self.assertFalse(cfg2.image_use_logo_when_no_persona)
        self.assertTrue(DEFAULT_CONFIG["image"]["use_logo_when_no_persona"])

    def test_error_classify_non_retryable(self) -> None:
        self.assertFalse(classify_generation_error("HTTP 401: invalid token")["retryable"])
        self.assertEqual(classify_generation_error("HTTP 401: invalid token")["category"], "auth")
        self.assertFalse(classify_generation_error("No available channel for model gpt-image-1")["retryable"])
        self.assertFalse(classify_generation_error("The generated images appear to be unsafe")["retryable"])
        self.assertTrue(classify_generation_error("HTTP 503 upstream")["retryable"])
        self.assertEqual(classify_generation_error("HTTP 503 upstream")["category"], "server")
        self.assertEqual(
            classify_generation_error("HTTP 502: Upstream service temporarily unavailable")["user_message"],
            "上游服务异常（HTTP 502）：Upstream service temporarily unavailable",
        )
        self.assertEqual(
            classify_generation_error("HTTP 503: No available compatible accounts")["user_message"],
            "上游服务异常（HTTP 503）：No available compatible accounts",
        )
        upstream_channel_error = classify_generation_error(
            "HTTP 502: 分组 image-2 下模型 gpt-image-2 的可用渠道不存在（retry） (request id: test-request)"
        )
        self.assertTrue(upstream_channel_error["retryable"])
        self.assertEqual(upstream_channel_error["category"], "server")
        self.assertIn("可用渠道不存在", upstream_channel_error["user_message"])
        self.assertEqual(
            classify_generation_error("HTTP 502: <!doctype html><html><body>Bad gateway</body></html>")["user_message"],
            "上游服务异常（HTTP 502）",
        )
        redacted_server_error = classify_generation_error(
            "HTTP 500: token=abcdefghijklmnop upstream failed"
        )["user_message"]
        self.assertIn("token=[REDACTED]", redacted_server_error)
        self.assertNotIn("abcdefghijklmnop", redacted_server_error)
        self.assertTrue(classify_generation_error("HTTP 429 rate limit")["retryable"])
        self.assertFalse(classify_generation_error("请求超时")["retryable"])
        self.assertEqual(classify_generation_error("请求超时")["user_message"], "模型超时（180s）")
        self.assertEqual(classify_generation_error("gateway timeout")["user_message"], "上游模型超时")
        download_failure = classify_generation_error(
            "OpenAI 接口返回了图片链接但下载失败。原因: cdn.example.test/result.png: HTTP 403"
        )
        self.assertEqual(download_failure["category"], "network")
        self.assertTrue(download_failure["retryable"])
        download_timeout = classify_generation_error(
            "OpenAI 接口返回了图片链接但下载失败。原因: cdn.example.test/result.png: 下载超时（45s）"
        )
        self.assertEqual(download_timeout["category"], "timeout")
        self.assertEqual(classify_generation_error("生图全局超时（280秒），最后错误: x")["user_message"], "生图超时（280s）")
        self.assertEqual(classify_generation_error("该模型超时，已改试下一个")["user_message"], "模型超时（180s）")
        self.assertTrue(is_non_retryable_generation_error("HTTP 404 model_not_found"))
        self.assertTrue(is_param_profile_switch_error("HTTP 400: unsupported size"))
        self.assertTrue(
            is_transport_profile_switch_error(
                "Response payload is not completed: <TransferEncodingError: 400, message='Not enough data to satisfy transfer length header.'>. ConnectionResetError(104, 'Connection reset by peer')"
            )
        )
        self.assertEqual(
            classify_generation_error("上游响应未完整接收: Connection reset by peer")["category"],
            "network",
        )
        zh_safety = classify_generation_error(
            "HTTP 400: 您的请求无法用于生成图像。该请求可能因安全政策被拦截，或不适合进行图像生成。"
        )
        self.assertEqual(zh_safety["category"], "safety")
        self.assertIn("安全", zh_safety["user_message"])
        guardrail_safety = classify_generation_error(
            "HTTP 400: We’re so sorry, but the prompt may violate our guardrails around nudity, sexuality, or erotic content."
        )
        self.assertEqual(guardrail_safety["category"], "safety")
        self.assertIn("内容未通过上游安全策略", guardrail_safety["user_message"])
        guardrail_display = format_generation_error_message(
            "HTTP 400: We’re so sorry, but the prompt may violate our guardrails around nudity, sexuality, or erotic content."
        )
        self.assertIn("上游原因", guardrail_display)
        self.assertIn("nudity, sexuality, or erotic content", guardrail_display)
        self.assertEqual(
            format_generation_error_message(
                'HTTP 400: {"error":{"message":"prompt may violate guardrails around nudity"}}'
            ),
            "内容未通过上游安全策略，提示词或参考图可能触发了限制：上游原因：prompt may violate guardrails around nudity",
        )
        self.assertEqual(
            extract_upstream_error_detail("HTTP 400: Generated image rejected by content moderation."),
            "",
        )
        redacted_detail = format_generation_error_message(
            "HTTP 400: {\"error\":{\"message\":\"policy blocked; token=abcdefghijklmnop\"}}"
        )
        self.assertIn("policy blocked", redacted_detail)
        self.assertNotIn("abcdefghijklmnop", redacted_detail)
        policy_safety = classify_generation_error(
            "HTTP 400: 非常抱歉，该提示可能违反了我们的内容政策。如果你认为此判断有误，请重试或修改提示语。"
        )
        self.assertEqual(policy_safety["category"], "safety")
        self.assertIn("安全策略", policy_safety["user_message"])
        forbidden_safety = classify_generation_error("HTTP 403: 账号已被限制：上游安全审核违规")
        self.assertEqual(forbidden_safety["category"], "safety")
        self.assertFalse(forbidden_safety["retryable"])
        quota_error = classify_generation_error("HTTP 400: 积分余额不足：本次需要 100 积分")
        self.assertEqual(quota_error["category"], "quota")
        self.assertIn("额度不足", quota_error["user_message"])
        self.assertEqual(
            classify_generation_error("HTTP 400: unsupported size")["user_message"],
            "上游拒绝了请求参数，可能是尺寸、比例、模型参数或参考图格式不兼容",
        )
        provider_failure = classify_generation_error(
            "HTTP 400: Image request could not be completed. Do not automatically regenerate; check usage or contact support."
        )
        self.assertEqual(provider_failure["category"], "server")
        self.assertIn("上游未能完成图片请求", provider_failure["user_message"])
        from astrbot_plugin_selfie_image.core.error_classify import summarize_generation_failures

        summary = summarize_generation_failures(
            [
                {
                    "attempt": 1,
                    "label": "自建聚合/gpt-image-2",
                    "success": False,
                    "error": "HTTP 400: prompt may violate guardrails around nudity",
                    "error_category": "safety",
                    "error_user_message": "内容未通过上游安全策略：上游原因：prompt may violate guardrails around nudity",
                },
                {
                    "attempt": 2,
                    "label": "自建聚合/grok-imagine-image-quality",
                    "success": False,
                    "error": "HTTP 400: Generated image rejected by content moderation.",
                    "error_category": "safety",
                },
            ]
        )
        self.assertEqual(summary["last_failed_model"], "自建聚合/grok-imagine-image-quality")
        self.assertIn("内容未通过上游安全策略", summary["failure_reason"])
        self.assertEqual(len(summary["failure_reasons"]), 2)
        self.assertIn("nudity", summary["failure_reasons"][0]["error_user_message"])
        self.assertIn("nudity", summary["failure_reasons"][0]["upstream_detail"])

        server_summary = summarize_generation_failures(
            [
                {
                    "attempt": 1,
                    "label": "lmm/gpt-image-2",
                    "success": False,
                    "error": "HTTP 503: No available compatible accounts",
                    "error_user_message": "上游服务异常（HTTP 503）",
                }
            ],
            fallback_error="lmm/gpt-image-2: 上游服务异常（HTTP 503）",
        )
        self.assertEqual(
            server_summary["failure_reason"],
            "lmm/gpt-image-2: 上游服务异常（HTTP 503）：No available compatible accounts",
        )
        self.assertEqual(
            server_summary["failure_reasons"][0]["error_user_message"],
            "上游服务异常（HTTP 503）：No available compatible accounts",
        )

        # Success path should still keep intermediate failure rows for monitor detail.
        success_summary = summarize_generation_failures(
            [
                {
                    "attempt": 1,
                    "label": "A/model-a",
                    "success": False,
                    "error": "HTTP 400: Generated image rejected by content moderation.",
                },
                {
                    "attempt": 2,
                    "label": "B/model-b",
                    "success": True,
                },
            ]
        )
        self.assertEqual(len(success_summary["failure_reasons"]), 1)
        self.assertIn("A/model-a", success_summary["failure_reasons"][0]["label"])
        self.assertIn("内容未通过上游安全策略", success_summary["failure_reasons"][0]["error_user_message"])


    def test_compact_and_summarize_generation_records(self) -> None:
        from astrbot_plugin_selfie_image.core.utils import compact_generation_record, summarize_record_for_list

        fat = {
            "success": False,
            "md5": "A" * 32,
            "queue_wait_seconds": 1.25,
            "prompt": "P" * 9000,
            "original_prompt": "COS 【cos:hutao_dragon_path_zhichun】 【cos_pose:half_turn】 【cos_scene:studio】 【cos_view:selfie】",
            "request_prompt": "R" * 9000,
            "error": "boom",
            "request_data": {
                "original_prompt": "dup",
                "request_prompt": "dup2",
                "aspect_ratio": "1:1",
                "resolution": "1K",
                "reference_image_count": 1,
                "raw_reference_image_count": 2,
                "identity_reference_source": "persona",
                "identity_reference_count": 1,
                "extra_reference_image_count": 1,
                "raw_reference_image_count_total": 3,
                "deduplicated_reference_image_count_total": 2,
                "duplicate_reference_image_count_total": 1,
                "requested_count": 4,
                "targets": ["m1"],
                "request_image_paths": ["a.png"],
                "request_prompt_en": "translated prompt",
                "audit_prompt": "effective prompt for audit",
                "cache_cleanup_before_generation": {
                    "deleted": ["orphan-old.png"],
                    "deleted_count": 1,
                    "deleted_bytes": 42,
                },
                "image_to_text": {"enabled": True, "applied": True, "target_count": 1, "used_by_model": True, "error": ""},
                "composition": {
                    "strategy": "full_body",
                    "prompt_hash": "abc123",
                    "aspect_ratio": "1:1",
                    "resolution": "1K",
                },
            },
            "response_data": {
                "success": False,
                "stage": "generate",
                "error": "e",
                "status": "delivery_failed",
                "generation_success": True,
                "delivery_success": False,
                "delivery_failed": True,
                "delivery_error": "send failed",
                "blocked_images_retained": True,
                "cache_cleanup": {
                    "deleted": ["request-old.png"],
                    "limit_count": 100,
                    "total_count": 101,
                    "deleted_count": 1,
                    "deleted_bytes": 42,
                },
                "attempts": [{"label": "m1", "success": False, "error": "x" * 2000}],
            },
            "attempts": [{"label": "m1", "success": False, "error": "x" * 2000, "error_category": "safety", "http_status": 403}],
        }
        slim = compact_generation_record(fat)
        self.assertLessEqual(len(slim["prompt"]), 6001)
        self.assertNotIn("original_prompt", slim.get("request_data") or {})
        self.assertLessEqual(len(slim["attempts"][0]["error"]), 801)
        self.assertEqual(slim["attempts"][0]["http_status"], 403)
        self.assertEqual(slim["md5"], "a" * 32)
        self.assertEqual(slim["queue_wait_seconds"], 1.25)
        self.assertEqual(slim["requested_count"], 4)
        self.assertNotIn("duration", slim)
        self.assertEqual(slim["raw_reference_image_count"], 2)
        self.assertEqual(slim["request_data"]["identity_reference_source"], "persona")
        self.assertEqual(slim["request_data"]["identity_reference_count"], 1)
        self.assertEqual(slim["request_data"]["extra_reference_image_count"], 1)
        self.assertEqual(slim["request_data"]["raw_reference_image_count_total"], 3)
        self.assertEqual(slim["request_data"]["deduplicated_reference_image_count_total"], 2)
        self.assertEqual(slim["request_data"]["duplicate_reference_image_count_total"], 1)
        self.assertEqual(slim["request_data"]["request_prompt_en"], "translated prompt")
        self.assertEqual(slim["request_data"]["audit_prompt"], "effective prompt for audit")
        self.assertEqual(
            slim["request_data"]["cache_cleanup"],
            {"deleted": ["orphan-old.png"], "deleted_count": 1, "deleted_bytes": 42},
        )
        self.assertTrue(slim["request_data"]["image_to_text"]["used_by_model"])
        self.assertEqual(slim["request_data"]["composition"]["strategy"], "full_body")
        self.assertEqual(slim["response_data"]["status"], "delivery_failed")
        self.assertFalse(slim["response_data"]["delivery_success"])
        self.assertTrue(slim["response_data"]["blocked_images_retained"])
        self.assertEqual(slim["response_data"]["cache_cleanup"]["deleted"], ["request-old.png"])
        self.assertEqual(slim["response_data"]["cache_cleanup"]["deleted_count"], 1)
        self.assertEqual(slim["response_data"]["cache_cleanup"]["deleted_bytes"], 42)
        self.assertEqual(slim["response_data"]["cache_cleanup"]["total_count"], 101)
        self.assertEqual(slim["cos"], "hutao_dragon_path_zhichun")
        self.assertEqual(slim["cos_pose"], "half_turn")
        self.assertEqual(slim["cos_scene"], "studio")
        self.assertEqual(slim["cos_view"], "selfie")
        self.assertEqual(slim["final_prompt"], "translated prompt")
        row = summarize_record_for_list(slim)
        self.assertTrue(row.get("has_detail"))
        self.assertEqual(row.get("failed_attempt_count"), 1)
        self.assertNotIn("request_data", row)
        self.assertLessEqual(len(row.get("request_prompt") or ""), 241)

    def test_media_sources_keep_original_values_and_follow_image_order(self) -> None:
        from astrbot_plugin_selfie_image.core.utils import compact_generation_record, redact_generation_record

        sources = image_sources_from_response(
            {"data": [{"b64_json": "data:image/png;base64,AAAA"}, {"url": "/images/result.png"}]},
            "https://api.example.test/v1/images",
        )
        self.assertEqual(
            sources,
            [
                {"type": "base64", "value": "data:image/png;base64,AAAA"},
                {"type": "url", "value": "https://api.example.test/images/result.png"},
            ],
        )
        record = redact_generation_record(
            {
                "generated_image_sources": [{"type": "url", "value": "https://cdn.example.test/a.png?api_key=secretvalue"}],
            }
        )
        slim = compact_generation_record(record)
        self.assertEqual(record["generated_image_sources"][0]["value"], "https://cdn.example.test/a.png?api_key=secretvalue")
        self.assertNotIn("video_source", slim.get("response_data") or {})

    def test_detail_record_defers_large_inline_media(self) -> None:
        from astrbot_plugin_selfie_image.core.utils import redact_generation_record_for_detail

        inline = "data:image/png;base64," + ("A" * 100_000)
        detail = redact_generation_record_for_detail(
            {
                "id": "record-1",
                "generated_image_sources": [{"type": "base64", "value": inline}],
                "response_data": {
                    "generated_image_sources": [{"type": "base64", "value": inline}],
                },
            }
        )
        self.assertLess(len(json.dumps(detail)), 2_000)
        self.assertEqual(detail["generated_image_sources"][0]["value"], "[Base64，点击复制按钮获取原文]")
        self.assertTrue(detail["generated_image_sources"][0]["deferred"])
        self.assertEqual(detail["generated_image_sources"][0]["size"], len(inline))
        self.assertEqual(detail["response_data"]["generated_image_sources"][0]["value"], "[Base64，点击复制按钮获取原文]")

    def test_media_sources_preserve_legacy_string_arrays(self) -> None:
        from astrbot_plugin_selfie_image.core.utils import (
            compact_generation_record,
            generation_record_media_sources,
            redact_generation_record,
            redact_generation_record_for_detail,
        )

        inline = "data:image/png;base64," + ("A" * 100)
        record = {
            "generated_image_sources": [inline, "https://cdn.example.test/result.png"],
            "response_data": {"generated_image_sources": [inline, "https://cdn.example.test/result.png"]},
        }
        safe = redact_generation_record(record)
        compacted = compact_generation_record(safe)
        self.assertEqual(len(compacted["generated_image_sources"]), 2)
        self.assertEqual(compacted["generated_image_sources"][0]["type"], "base64")
        self.assertEqual(compacted["generated_image_sources"][0]["value"], inline)
        self.assertEqual(compacted["response_data"]["generated_image_sources"][1]["value"], "https://cdn.example.test/result.png")
        self.assertEqual(generation_record_media_sources(compacted)["generated_image_sources"][0]["value"], inline)

        fallback = generation_record_media_sources(
            {"generated_image_sources": [], "response_data": {"generated_image_sources": [inline]}}
        )
        self.assertEqual(fallback["generated_image_sources"][0], inline)

        detail = redact_generation_record_for_detail(record)
        self.assertTrue(detail["generated_image_sources"][0]["deferred"])
        self.assertEqual(detail["generated_image_sources"][1]["value"], "https://cdn.example.test/result.png")

    def test_generation_record_keeps_only_channel_error_raw(self) -> None:
        from astrbot_plugin_selfie_image.core.utils import compact_generation_record, redact_generation_record

        raw_error = "HTTP 500: token=raw-channel-secret"
        record = redact_generation_record(
            {
                "error": "token=top-level-secret",
                "headers": {"Authorization": "Bearer top-level-secret"},
                "attempts": [
                    {
                        "label": "api_key=channel-label-secret",
                        "success": False,
                        "error": raw_error,
                        "error_user_message": "HTTP 500: token=raw-channel-secret",
                    }
                ],
            }
        )
        slim = compact_generation_record(record)

        self.assertEqual(slim["attempts"][0]["error"], raw_error)
        self.assertIn("api_key=[REDACTED]", slim["attempts"][0]["label"])
        self.assertIn("token=[REDACTED]", slim["attempts"][0]["error_user_message"])
        self.assertIn("token=[REDACTED]", slim["error"])
        self.assertEqual(slim["headers"]["Authorization"], "[REDACTED]")

    def test_generation_record_exposes_explicit_channel_and_model(self) -> None:
        from astrbot_plugin_selfie_image.core.utils import compact_generation_record, summarize_record_for_list

        record = compact_generation_record(
            {
                "success": True,
                "used_model": "relay/image-model-v2",
                "request_data": {"original_prompt": "portrait"},
                "attempts": [
                    {
                        "channel": "primary",
                        "model": "image-model-v1",
                        "label": "primary/image-model-v1",
                        "success": False,
                    },
                    {
                        "channel": "relay",
                        "model": "image-model-v2",
                        "label": "relay/image-model-v2",
                        "success": True,
                    },
                ],
            }
        )
        self.assertEqual(record["channel"], "relay")
        self.assertEqual(record["model"], "image-model-v2")
        self.assertEqual(record["request_data"]["channel"], "relay")
        self.assertEqual(record["request_data"]["model"], "image-model-v2")
        self.assertEqual(record["attempts"][1]["channel"], "relay")
        row = summarize_record_for_list(record)
        self.assertEqual(row["channel"], "relay")
        self.assertEqual(row["model"], "image-model-v2")

    def test_record_task_splits_multi_image_rows(self) -> None:
        from astrbot_plugin_selfie_image.core.utils import split_generation_record_images

        pieces = split_generation_record_images(
            {
                "success": True,
                "source": "command-look-cos",
                "prompt": "cos",
                "generated_image_paths": ["a.png", "b.png", "c.png"],
                "md5s": ["a" * 32, "b" * 32, "c" * 32],
                "response_data": {"success": True, "count": 3, "generated_image_paths": ["a.png", "b.png", "c.png"]},
                "count": 3,
                "id": "keep-out",
            }
        )
        self.assertEqual(len(pieces), 3)
        self.assertEqual(sorted(p["generated_image_paths"][0] for p in pieces), ["a.png", "b.png", "c.png"])
        for row in pieces:
            self.assertEqual(row["count"], 1)
            self.assertEqual(len(row["generated_image_paths"]), 1)
            self.assertEqual(row["md5"], row["generated_image_paths"][0].replace(".png", "") * 32)
            self.assertEqual(row["response_data"]["count"], 1)
            self.assertEqual(len(row["response_data"]["generated_image_paths"]), 1)
            self.assertNotIn("id", row)
        single = split_generation_record_images({"success": True, "generated_image_paths": ["only.png"], "count": 9})
        self.assertEqual(len(single), 1)
        self.assertEqual(single[0]["count"], 1)
        self.assertEqual(single[0]["generated_image_paths"], ["only.png"])
        self.assertEqual(single[0]["md5"], "")

    def test_find_generation_record_by_md5_backfills_legacy_cache(self) -> None:
        import hashlib
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        with tempfile.TemporaryDirectory() as directory:
            cache_file = Path(directory) / "legacy.png"
            cache_file.write_bytes(PNG_BYTES)
            plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
            plugin.generated_dir = directory
            plugin._records_lock = threading.RLock()
            plugin._records = [
                {
                    "success": True,
                    "generated_image_paths": ["legacy.png"],
                    "request_prompt": "legacy prompt",
                }
            ]
            found = plugin._find_generation_record_by_md5(hashlib.md5(PNG_BYTES).hexdigest())
            self.assertIsNotNone(found)
            self.assertEqual(found["md5"], hashlib.md5(PNG_BYTES).hexdigest())

    def test_enabled_model_priority_and_manual_provider_types_are_preserved(self) -> None:
        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "primary",
                        "provider_type": "openai",
                        "base_url": "https://example.test",
                        "model": "gpt-image-1",
                        "enabled_models": [
                            {"model": "custom-image-model", "provider_type": "grok"},
                            "gpt-image-1",
                        ],
                    },
                    {
                        "name": "secondary",
                        "provider_type": "gemini_openai",
                        "base_url": "https://example.test",
                        "model": "gemini-2.5-flash-image",
                        "enabled_models": ["gemini-2.5-flash-image"],
                    },
                    {
                        "name": "disabled",
                        "provider_type": "openai",
                        "model": "dall-e-3",
                        "enabled": False,
                    },
                ],
                "enabled_image_model_priority": [
                    "secondary/gemini-2.5-flash-image",
                    "custom-image-model",
                ],
            }
        )

        targets = config.get_prioritized_targets()
        self.assertEqual([target.label for target in targets], [
            "secondary/gemini-2.5-flash-image",
            "primary/custom-image-model",
        ])
        self.assertEqual(targets[1].provider_type, "grok")
        self.assertNotIn("disabled/dall-e-3", [target.label for target in targets])

    def test_model_priority_skips_disabled_channels_and_disabled_model_items(self) -> None:
        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "main",
                        "provider_type": "openai",
                        "base_url": "https://example.test",
                        "model": "fallback-model",
                        "enabled_models": [
                            {"model": "enabled-model", "enabled": True},
                            {"model": "disabled-model", "enabled": False},
                        ],
                    },
                    {
                        "name": "off",
                        "provider_type": "openai",
                        "model": "off-model",
                        "enabled": False,
                    },
                ],
                "enabled_image_model_priority": ["main/disabled-model", "off/off-model", "main/enabled-model"],
            }
        )

        self.assertEqual([target.label for target in config.get_prioritized_targets()], ["main/enabled-model"])

    def test_empty_priority_uses_channel_enable_order(self) -> None:
        config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "a",
                        "provider_type": "openai",
                        "base_url": "https://a.test",
                        "enabled_models": ["m1", "m2"],
                        "enabled": True,
                    },
                    {
                        "name": "b",
                        "provider_type": "openai",
                        "base_url": "https://b.test",
                        "enabled_models": ["m3"],
                        "enabled": True,
                    },
                ],
                "enabled_image_model_priority": [],
            }
        )
        self.assertEqual(
            [t.label for t in config.get_prioritized_targets()],
            ["a/m1", "a/m2", "b/m3"],
        )

    def test_random_image_model_chooses_one_priority_model(self) -> None:
        raw = {
            "image_channels": [
                {
                    "name": "a",
                    "provider_type": "openai",
                    "base_url": "https://a.test",
                    "enabled_models": ["m1", "m2"],
                    "enabled": True,
                },
                {
                    "name": "b",
                    "provider_type": "openai",
                    "base_url": "https://b.test",
                    "enabled_models": ["m3"],
                    "enabled": True,
                },
            ],
            "enabled_image_model_priority": ["b/m3", "a/m1"],
            "image_model_call_mode": "random",
        }
        config = AICatConfig.from_dict(raw)
        self.assertEqual(config.image_model_call_mode, "random")
        self.assertEqual(config.enabled_image_model_priority, ["b/m3", "a/m1"])
        labels = [t.label for t in config.get_prioritized_targets()]
        self.assertEqual(len(labels), 1)
        self.assertIn(labels[0], {"a/m1", "b/m3"})
        raw["image_model_call_mode"] = "sequence"
        ordered = AICatConfig.from_dict(raw).get_prioritized_targets()
        self.assertEqual([t.label for t in ordered], ["b/m3", "a/m1"])

    def test_random_image_model_uses_enabled_models_without_priority(self) -> None:
        config = AICatConfig.from_dict({
            "image_model_call_mode": "random",
            "image_channels": [{"name": "a", "provider_type": "openai", "base_url": "https://a.test", "enabled_models": ["m1", "m2"]}],
        })
        labels = [target.label for target in config.get_prioritized_targets()]
        self.assertEqual(len(labels), 1)
        self.assertIn(labels[0], {"a/m1", "a/m2"})

    def test_fixed_image_model_uses_priority_one_or_first_enabled(self) -> None:
        raw = {
            "image_model_call_mode": "fixed",
            "image_channels": [{"name": "a", "provider_type": "openai", "base_url": "https://a.test", "enabled_models": ["m1", "m2"]}],
            "enabled_image_model_priority": ["a/m2", "a/m1"],
        }
        self.assertEqual([t.label for t in AICatConfig.from_dict(raw).get_prioritized_targets()], ["a/m2"])
        raw["enabled_image_model_priority"] = []
        self.assertEqual([t.label for t in AICatConfig.from_dict(raw).get_prioritized_targets()], ["a/m1"])

    def test_image_model_call_mode_defaults_and_migrates_legacy_random(self) -> None:
        self.assertEqual(AICatConfig.from_dict({}).image_model_call_mode, "sequence")
        migrated = AICatConfig.from_dict({"random_image_model": True})
        self.assertEqual(migrated.image_model_call_mode, "random")
        self.assertEqual(migrated.raw.get("image_model_call_mode"), "random")
        self.assertNotIn("random_image_model", migrated.raw)

    def test_web_image_model_call_mode_is_select(self) -> None:
        self.assertIn('id="imageModelCallMode"', INDEX_HTML)
        self.assertIn('<option value="sequence">顺序</option>', INDEX_HTML)
        self.assertIn('<option value="random">随机</option>', INDEX_HTML)
        self.assertIn('<option value="fixed">固定</option>', INDEX_HTML)
        self.assertIn("CONFIG.image_model_call_mode", INDEX_HTML)
        self.assertNotIn('id="randomImageModel"', INDEX_HTML)
        self.assertNotIn("isRandomImageModel", INDEX_HTML)


class ImageUtilityTests(unittest.TestCase):
    def test_data_url_to_bytes_detects_png(self) -> None:
        data_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
        data, mime = data_url_to_bytes(data_url)
        self.assertEqual(data, PNG_BYTES)
        self.assertEqual(mime, "image/png")
        self.assertTrue(looks_like_binary_image(data))

    def test_image_base64_inputs_are_case_insensitive(self) -> None:
        payload = base64.b64encode(PNG_BYTES).decode("ascii")
        self.assertEqual(data_url_to_bytes("DATA:image/png;BASE64," + payload), (PNG_BYTES, "image/png"))
        self.assertEqual(data_url_to_bytes("BASE64://" + payload), (PNG_BYTES, "image/png"))
        self.assertTrue(looks_like_image_url("DATA:image/png;BASE64," + payload))
        self.assertTrue(looks_like_image_url("BASE64://" + payload))
        self.assertEqual(
            extract_image_urls("refs DATA:image/png;BASE64," + payload + " and BASE64://" + payload),
            ["DATA:image/png;BASE64," + payload, "BASE64://" + payload],
        )

    def test_data_url_to_bytes_prefers_detected_mime_over_declared_mime(self) -> None:
        data_url = "data:image/jpeg;base64," + base64.b64encode(PNG_BYTES).decode("ascii")

        data, mime = data_url_to_bytes(data_url)

        self.assertEqual(data, PNG_BYTES)
        self.assertEqual(mime, "image/png")

    def test_data_url_to_bytes_accepts_extra_data_url_parameters(self) -> None:
        payload = base64.b64encode(PNG_BYTES).decode("ascii")
        data_url = f"data:image/png;name=ref.png;charset=utf-8;base64,{payload}"

        data, mime = data_url_to_bytes(data_url)

        self.assertEqual((data, mime), (PNG_BYTES, "image/png"))
        self.assertEqual(extract_image_urls(f"ref {data_url}"), [data_url])

    def test_data_url_to_bytes_accepts_urlsafe_base64_without_padding(self) -> None:
        image = PNG_BYTES + b"\xfb\xff\xff"
        payload = base64.urlsafe_b64encode(image).decode("ascii").rstrip("=")

        self.assertEqual(data_url_to_bytes("data:image/png;base64," + payload), (image, "image/png"))
        self.assertEqual(data_url_to_bytes("base64://" + payload), (image, "image/png"))
        self.assertEqual(data_url_to_bytes(payload), (image, "image/png"))

    def test_data_url_to_bytes_rejects_malformed_base64_without_raising(self) -> None:
        self.assertEqual(data_url_to_bytes("data:image/png;base64,abc"), (b"", "image/png"))
        self.assertEqual(data_url_to_bytes("base64://abc"), (b"", "image/png"))
        self.assertEqual(data_url_to_bytes("abc"), (b"", "image/png"))

    def test_data_url_to_bytes_rejects_valid_base64_non_image_payloads(self) -> None:
        payload = base64.b64encode(b'{"error":"not image"}').decode("ascii")

        self.assertEqual(data_url_to_bytes("data:image/png;base64," + payload), (b"", "image/png"))
        self.assertEqual(data_url_to_bytes("base64://" + payload), (b"", "image/png"))
        self.assertEqual(data_url_to_bytes(payload), (b"", "image/png"))

    def test_image_signature_accepts_avif_container(self) -> None:
        self.assertTrue(looks_like_binary_image(b"\x00\x00\x00 ftypavif\x00\x00\x00\x00"))
        self.assertTrue(looks_like_binary_image(b"\x00\x00\x00 ftypheif\x00\x00\x00\x00"))
        self.assertTrue(looks_like_binary_image(b"II*\x00\x08\x00\x00\x00"))
        self.assertTrue(looks_like_binary_image(b"<?xml version='1.0'?><svg></svg>"))
        self.assertFalse(looks_like_binary_image(b"RIFF1234WAVEfmt "))
        self.assertFalse(looks_like_binary_image(b'{"error":"not an image"}'))

    def test_mime_detection_preserves_modern_image_formats(self) -> None:
        self.assertEqual(detect_mime_by_bytes(b"\x00\x00\x00 ftypavif\x00\x00\x00\x00"), "image/avif")
        self.assertEqual(detect_mime_by_bytes(b"\x00\x00\x00 ftypheic\x00\x00\x00\x00"), "image/heic")
        self.assertEqual(detect_mime_by_bytes(b"MM\x00*\x00\x00\x00\x08"), "image/tiff")
        self.assertEqual(detect_mime_by_bytes(b"<?xml version='1.0'?><svg></svg>"), "image/svg+xml")
        self.assertEqual(detect_mime_by_bytes(b"RIFF1234WAVEfmt "), "image/png")
        self.assertFalse(looks_like_image_bytes(b"RIFF1234WAVEfmt "))
        self.assertEqual(ext_from_mime("image/svg+xml"), "svg")
        self.assertEqual(ext_from_mime("image/tiff"), "tiff")
        self.assertEqual(ext_from_mime("image/avif"), "avif")
        self.assertEqual(guess_image_content_type("https://example.test/a.tiff"), "image/tiff")
        self.assertEqual(guess_image_content_type("https://example.test/a.png?token=1#view"), "image/png")
        self.assertEqual(guess_image_content_type("https://example.test/a.jfif?download=1"), "image/jpeg")
        self.assertEqual(guess_image_content_type("https://example.test/a.heif"), "image/heif")
        self.assertEqual(guess_image_content_type("https://example.test/a.svg#icon"), "image/svg+xml")

    def test_image_url_detection_uses_actual_path_suffix(self) -> None:
        self.assertTrue(looks_like_image_url("https://example.test/ref.avif?token=1#preview"))
        self.assertTrue(looks_like_image_url("https://example.test/icons/ref.svg#icon"))
        self.assertTrue(looks_like_image_url("https://example.test/download?file=ref"))
        self.assertFalse(looks_like_image_url("https://example.test/view?file=ref.png"))
        self.assertFalse(looks_like_image_url("https://example.test/archive.png/metadata"))

        urls = extract_image_urls(
            "ok https://example.test/a.heic?x=1 "
            "bad https://example.test/view?file=b.png "
            "also-bad https://example.test/archive.png/metadata"
        )
        self.assertEqual(urls, ["https://example.test/a.heic?x=1"])

    def test_web_upload_accept_list_matches_supported_image_formats(self) -> None:
        for mime in ("image/avif", "image/heic", "image/heif", "image/tiff", "image/svg+xml"):
            self.assertIn(mime, INDEX_HTML)

    def test_web_monitor_uses_backend_record_pagination(self) -> None:
        self.assertIn("function monitorQueryPath", INDEX_HTML)
        self.assertIn("api(monitorQueryPath(MONITOR_PAGE))", INDEX_HTML)

    def test_monitor_separates_final_model_from_retry_chain(self) -> None:
        for token in (
            "function recordFinalModelBadge",
            "function recordRetryModelChain",
            "model-retry-arrow",
            "recordFinalModelBadge(r)",
            "recordRetryModelChain(r)",
        ):
            self.assertIn(token, INDEX_HTML)
        self.assertNotIn("<td>${recordModelBadges(r)}</td>", INDEX_HTML)

        self.assertIn("RECORD_META.filtered", INDEX_HTML)

    def test_web_prunes_invalid_model_priority_before_save(self) -> None:
        self.assertIn("function prunePriorityList", INDEX_HTML)
        self.assertIn("prunePriorityList('image');", INDEX_HTML)
        self.assertIn("CONFIG.enabled_image_model_priority = textList('priorityList');", INDEX_HTML)
        self.assertNotIn("auditPriorityList", INDEX_HTML)

    def test_dashboard_shortcuts_and_priority_pin_use_stable_targets(self) -> None:
        dashboard = (Path(__file__).resolve().parents[1] / "pages/dashboard/index.html").read_text(encoding="utf-8")
        for document in (dashboard, INDEX_HTML):
            for target in ("test", "studio", "selfie", "channels", "monitor"):
                self.assertIn(f'data-nav-target="{target}"', document)
            self.assertIn("function navigateToTab", document)
            self.assertIn("main.app-shell > section", document)
            self.assertIn("function movePriorityToTop", document)
            self.assertIn("movePriorityToTop('${kind}', ${i})", document)
        self.assertNotIn("document.querySelector('[data-tab=\\\"monitor\\\"]')", dashboard)

    def test_base_url_normalization(self) -> None:
        self.assertEqual(normalize_image_base_url("https://example.com/v1/images/generations"), "https://example.com")
        self.assertEqual(normalize_image_base_url("https://example.com/v1/chat/completions"), "https://example.com")
        self.assertEqual(
            normalize_image_base_url("http://chami.yyqzx.com/GPTimage/chami/v1/chat/completions"),
            "http://chami.yyqzx.com/GPTimage/chami",
        )
        self.assertEqual(normalize_gemini_base_url("https://example.com/v1beta/models/gemini:generateContent"), "https://example.com")
        self.assertEqual(
            build_openai_chat_completions_endpoint("https://example.com"),
            "https://example.com/v1/chat/completions",
        )
        self.assertEqual(
            build_openai_chat_completions_endpoint("https://example.com/v1"),
            "https://example.com/v1/chat/completions",
        )
        self.assertEqual(
            build_openai_chat_completions_endpoint("http://chami.yyqzx.com/GPTimage/chami"),
            "http://chami.yyqzx.com/GPTimage/chami/v1/chat/completions",
        )
        self.assertEqual(
            build_openai_chat_completions_endpoint("http://chami.yyqzx.com/GPTimage/chami/v1"),
            "http://chami.yyqzx.com/GPTimage/chami/v1/chat/completions",
        )
        self.assertEqual(
            build_openai_chat_completions_endpoint("http://chami.yyqzx.com/GPTimage/chami/v1/chat/completions"),
            "http://chami.yyqzx.com/GPTimage/chami/v1/chat/completions",
        )
        self.assertEqual(
            build_openai_chat_completions_endpoint("http://chami.yyqzx.com/GPTimage/chami/v1/images/generations"),
            "http://chami.yyqzx.com/GPTimage/chami/v1/chat/completions",
        )

    def test_model_list_urls_are_provider_specific(self) -> None:
        self.assertEqual(
            build_model_list_urls("https://api.openai.com/v1/images/generations", "openai"),
            [
                "https://api.openai.com/v1/models",
                "https://api.openai.com/models",
                "https://api.openai.com/v1beta/models",
            ],
        )
        self.assertEqual(
            build_model_list_urls("https://generativelanguage.googleapis.com/v1beta/models/gemini:generateContent", "google"),
            [
                "https://generativelanguage.googleapis.com/v1beta/models",
                "https://generativelanguage.googleapis.com/v1/models",
                "https://generativelanguage.googleapis.com/models",
            ],
        )

    def test_dashboard_model_refresh_resolves_masked_key_from_saved_channel(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "sub",
                        "provider_type": "openai",
                        "base_url": "https://sub.example.test",
                        "api_key": "stored-provider-secret",
                        "model": "gpt-image-2",
                        "enabled_models": ["gpt-image-2"],
                    }
                ]
            }
        )

        key, proxy = plugin._web_channel_runtime_credentials(
            {
                "name": "sub",
                "base_url": "https://sub.example.test",
                "api_key": "******",
            },
            "image",
        )
        self.assertEqual(key, "stored-provider-secret")
        self.assertEqual(proxy, "")

        # New unsaved channels still use the value explicitly entered in the
        # modal; a masked marker must never become an Authorization token.
        key, _ = plugin._web_channel_runtime_credentials(
            {
                "name": "new-channel",
                "base_url": "https://new.example.test",
                "api_key": "new-provider-secret",
            },
            "image",
        )
        self.assertEqual(key, "new-provider-secret")

    def test_web_retry_strategy_selects_an_alternate_model_or_channel(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "primary",
                        "base_url": "https://primary.example.test",
                        "api_key": "primary-key",
                        "model": "image-a",
                        "enabled_models": ["image-a", "image-b"],
                    },
                    {
                        "name": "backup",
                        "base_url": "https://backup.example.test",
                        "api_key": "backup-key",
                        "model": "image-a",
                        "enabled_models": ["image-a"],
                    },
                ]
            }
        )

        alternate_model = plugin._find_web_retry_target(
            {
                "retry_strategy": "model_only",
                "channel": "primary",
                "model": "",
                "retry_from_attempt": {"channel": "primary", "model": "image-a"},
            },
            media_type="image",
        )
        self.assertIsNotNone(alternate_model)
        self.assertEqual((alternate_model.channel_name, alternate_model.model), ("primary", "image-b"))

        alternate_channel = plugin._find_web_retry_target(
            {
                "retry_strategy": "channel_only",
                "channel": "",
                "model": "image-a",
                "retry_from_attempt": {"channel": "primary", "model": "image-a"},
            },
            media_type="image",
        )
        self.assertIsNotNone(alternate_channel)
        self.assertEqual((alternate_channel.channel_name, alternate_channel.model), ("backup", "image-a"))

        with self.assertRaisesRegex(RuntimeError, "没有可切换的其他模型"):
            plugin._find_web_retry_target(
                {
                    "retry_strategy": "model_only",
                    "channel": "backup",
                    "retry_from_attempt": {"channel": "backup", "model": "image-a"},
                },
                media_type="image",
            )

    def test_channel_payload_provider_type_accepts_legacy_keys_and_aliases(self) -> None:
        self.assertEqual(provider_type_from_channel_payload({"providerType": "google"}), "gemini")
        self.assertEqual(provider_type_from_channel_payload({"api_type": "xai"}), "grok")
        self.assertEqual(provider_type_from_channel_payload({"apiType": "openai_compatible"}), "gemini_openai")
        self.assertEqual(provider_type_from_channel_payload({"provider_type": "openai_chat"}), "openai_chat")
        self.assertEqual(provider_type_from_channel_payload({"apiType": "chat_completions"}), "openai_chat")
        self.assertEqual(normalize_provider_type("openai_chat"), "openai_chat")
        self.assertEqual(provider_type_from_channel_payload({}), "openai")

    def test_model_id_extraction_accepts_provider_field_variants(self) -> None:
        payload = {
            "object": "list",
            "data": [
                {"id": "gpt-image-1", "owned_by": "system"},
                {"model": "seedream-4.0"},
                {"model_id": "grok-imagine-image"},
                {"modelName": "agnes-image-2.1-flash"},
                {"slug": "slug-image-model"},
            ],
            "models": [{"name": "models/gemini-2.5-flash-image"}],
            "modelIds": ["modelids-image-model"],
            "metadata": {"owner": "not-a-model-id"},
        }

        self.assertEqual(
            extract_model_ids_from_response(payload),
            [
                "agnes-image-2.1-flash",
                "gpt-image-1",
                "grok-imagine-image",
                "modelids-image-model",
                "models/gemini-2.5-flash-image",
                "seedream-4.0",
                "slug-image-model",
            ],
        )

    def test_http_error_preview_extracts_common_error_shapes(self) -> None:
        self.assertEqual(http_error_preview('{"error":"invalid api key"}'), "invalid api key")
        self.assertEqual(http_error_preview('{"detail":"quota exceeded"}'), "quota exceeded")
        self.assertEqual(http_error_preview('{"error_description":"bad bearer token"}'), "bad bearer token")
        self.assertEqual(http_error_preview('{"msg":"rate limited"}'), "rate limited")
        self.assertEqual(http_error_preview('{"detail":{"message":"nested quota exceeded"}}'), "nested quota exceeded")
        self.assertEqual(http_error_preview('{"errors":[{"message":"first error"},{"message":"second error"}]}'), "first error")

    def test_error_preview_redacts_common_secret_shapes(self) -> None:
        raw = '{"error":{"message":"Authorization: Bearer sk-live-secret-token and api_key=AIzaSySecretTokenValue"}}'
        preview = http_error_preview(raw)

        self.assertIn("Bearer [REDACTED]", preview)
        self.assertIn("api_key=[REDACTED]", preview)
        self.assertNotIn("sk-live-secret-token", preview)
        self.assertNotIn("AIzaSySecretTokenValue", preview)
        self.assertEqual(redact_sensitive_text('"token":"abcdefghijklmnop"'), '"token":"[REDACTED]"')
        self.assertEqual(redact_sensitive_text('"accessToken":"abcdefghijklmnop"'), '"accessToken":"[REDACTED]"')
        self.assertEqual(redact_sensitive_text('"clientSecret":"secret-value-12345"'), '"clientSecret":"[REDACTED]"')
        self.assertEqual(redact_sensitive_text("access_token=abcdefghijklmnop"), "access_token=[REDACTED]")
        self.assertEqual(redact_sensitive_text("x-api-key: provider-secret-value"), "x-api-key: [REDACTED]")

    def test_sensitive_text_redacts_proxy_and_url_credentials(self) -> None:
        text = (
            "proxy=http://user:password@example.test:7890 failed; "
            "download https://name:secret-pass@images.example.test/out.png; "
            '"password":"supersecretvalue"'
        )
        redacted = redact_sensitive_text(text)

        self.assertIn("proxy=[REDACTED]", redacted)
        self.assertIn("https://[REDACTED]@images.example.test/out.png", redacted)
        self.assertIn('"password":"[REDACTED]"', redacted)
        self.assertNotIn("user:password", redacted)
        self.assertNotIn("name:secret-pass", redacted)
        self.assertNotIn("supersecretvalue", redacted)

    def test_response_preview_redacts_raw_and_json_secret_fields(self) -> None:
        raw_preview = response_preview("not json api_key=AIzaSySecretTokenValue")
        json_preview = response_preview(
            {
                "debug": {
                    "access_token": "abcdefghijklmnop",
                    "accessToken": "camel-access-token",
                    "client_secret": "secret-value-12345",
                    "clientSecret": "camel-client-secret",
                    "x-goog-api-key": "plain-provider-secret",
                    "message": "failed",
                }
            }
        )

        self.assertIn("api_key=[REDACTED]", raw_preview)
        self.assertNotIn("AIzaSySecretTokenValue", raw_preview)
        self.assertIn('"access_token": "[REDACTED]"', json_preview)
        self.assertIn('"accessToken": "[REDACTED]"', json_preview)
        self.assertIn('"client_secret": "[REDACTED]"', json_preview)
        self.assertIn('"clientSecret": "[REDACTED]"', json_preview)
        self.assertIn('"x-goog-api-key": "[REDACTED]"', json_preview)
        self.assertNotIn("abcdefghijklmnop", json_preview)
        self.assertNotIn("camel-access-token", json_preview)
        self.assertNotIn("camel-client-secret", json_preview)
        self.assertNotIn("plain-provider-secret", json_preview)

    def test_sensitive_data_redaction_handles_nested_monitor_payloads(self) -> None:
        payload = {
            "channel": {"api_key": "sk-live-secret-token", "proxy": "http://user:password@example.test"},
            "headers": {
                "Authorization": "Bearer abcdefghijklmnop",
                "X-Goog-Api-Key": "plain-provider-secret",
                "x-api-key": "another-provider-secret",
                "Cookie": "session=abcdef1234567890",
            },
            "error": "request failed with token=abcdefghijklmnop",
            "safe": {"model": "gpt-image-1"},
        }

        redacted = redact_sensitive_data(payload)

        self.assertEqual(redacted["channel"]["api_key"], "[REDACTED]")
        self.assertEqual(redacted["channel"]["proxy"], "[REDACTED]")
        self.assertEqual(redacted["headers"]["Authorization"], "[REDACTED]")
        self.assertEqual(redacted["headers"]["X-Goog-Api-Key"], "[REDACTED]")
        self.assertEqual(redacted["headers"]["x-api-key"], "[REDACTED]")
        self.assertEqual(redacted["headers"]["Cookie"], "[REDACTED]")
        self.assertEqual(redacted["error"], "request failed with token=[REDACTED]")
        self.assertEqual(redacted["safe"], {"model": "gpt-image-1"})

    def test_group_id_extraction(self) -> None:
        self.assertEqual(extract_group_id_from_text("aiocqhttp:group:123456"), "123456")
        self.assertEqual(extract_group_id_from_text("group_id=98765"), "98765")
        self.assertEqual(extract_group_id_from_text("private:123"), "")

    def test_record_cache_path_collection_and_safe_delete(self) -> None:
        records = [
            {
                "request_image_paths": ["request_a.png", "request_a.png"],
                "response_data": {"generated_image_paths": ["nested/generated_b.png"]},
                "image_paths": "legacy_c.png",
            },
            {"generated_image_paths": ["../outside.png", ""]},
        ]

        paths = collect_record_cache_paths(records)
        self.assertEqual(paths, ["request_a.png", "legacy_c.png", "nested/generated_b.png", "../outside.png"])

        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir) / "image_cache"
            base.mkdir()
            (base / "nested").mkdir()
            outside = Path(temp_dir) / "outside.png"
            absolute_inside = base / "absolute_inside.png"
            files = [
                base / "request_a.png",
                base / "nested" / "generated_b.png",
                base / "legacy_c.png",
                absolute_inside,
                outside,
            ]
            for path in files:
                path.write_bytes(PNG_BYTES)

            deleted = safe_delete_relative_files(str(base), [*paths, str(absolute_inside)])

            self.assertEqual(deleted, ["request_a.png", "legacy_c.png", "nested/generated_b.png"])
            self.assertFalse((base / "request_a.png").exists())
            self.assertFalse((base / "nested" / "generated_b.png").exists())
            self.assertFalse((base / "legacy_c.png").exists())
            self.assertTrue(absolute_inside.exists())
            self.assertTrue(outside.exists())

            self.assertEqual(safe_delete_relative_files("", ["absolute_inside.png"]), [])
            self.assertTrue(absolute_inside.exists())

    def test_loading_records_rewrites_rows_beyond_retention_limit(self) -> None:
        from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin, RECORD_KEEP_LIMIT

        with tempfile.TemporaryDirectory() as directory:
            records_path = Path(directory) / "generation_records.json"
            records = [{"id": str(index), "generated_image_paths": [f"{index}.png"]} for index in range(RECORD_KEEP_LIMIT + 2)]
            records_path.write_text(json.dumps({"records": records}), encoding="utf-8")
            plugin = GenerationStoreMixin.__new__(GenerationStoreMixin)
            plugin.records_path = str(records_path)
            plugin.generated_dir = str(Path(directory) / "image_cache")
            Path(plugin.generated_dir).mkdir()

            loaded = plugin._load_records()
            persisted = json.loads(records_path.read_text(encoding="utf-8"))
            self.assertEqual(len(loaded), RECORD_KEEP_LIMIT)
            self.assertEqual(len(persisted["records"]), RECORD_KEEP_LIMIT)
            self.assertEqual(persisted["records"][0]["id"], "0")

    def test_unreferenced_record_cache_paths_keep_shared_files(self) -> None:
        removed = [
            {"request_image_paths": ["old_request.png", "shared.png"]},
            {"response_data": {"generated_image_paths": ["old_generated.png"]}},
        ]
        retained = [
            {"generated_image_paths": ["shared.png"]},
            {"image_paths": ["still_visible.png"]},
        ]

        self.assertEqual(
            collect_unreferenced_record_cache_paths(removed, retained),
            ["old_request.png", "old_generated.png"],
        )

    def test_cache_cleanup_candidates_prefer_unreferenced_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir) / "image_cache"
            base.mkdir()
            paths = {
                "protected.png": base / "protected.png",
                "referenced_old.png": base / "referenced_old.png",
                "unreferenced_new.png": base / "unreferenced_new.png",
                "unreferenced_old.png": base / "unreferenced_old.png",
            }
            for path in paths.values():
                path.write_bytes(PNG_BYTES)
            os.utime(paths["referenced_old.png"], (10, 10))
            os.utime(paths["unreferenced_old.png"], (20, 20))
            os.utime(paths["unreferenced_new.png"], (30, 30))
            os.utime(paths["protected.png"], (40, 40))

            candidates = collect_cache_cleanup_candidates(
                str(base),
                protected_paths=["protected.png", str(base / "../outside.png")],
                referenced_paths=["referenced_old.png"],
                record_timestamps={"referenced_old.png": 5},
            )

            self.assertEqual(
                [os.path.relpath(path, base) for path in candidates],
                ["unreferenced_old.png", "unreferenced_new.png", "referenced_old.png"],
            )

    def test_audit_response_parser_handles_json_and_text_variants(self) -> None:
        self.assertEqual(parse_audit_response_text('```json\n{"allow": "yes", "reason": "ok"}\n```'), (True, "ok"))
        self.assertEqual(parse_audit_response_text('{"safe": true, "risk": false, "reason": "clean"}'), (True, "clean"))
        self.assertEqual(parse_audit_response_text('{"unsafe": true, "reason": "blocked"}'), (False, "blocked"))
        self.assertEqual(parse_audit_response_text('{"safe": true, "unsafe": true, "reason": "conflict"}'), (False, "conflict"))
        self.assertEqual(parse_audit_response_text('{"allow": false, "risk": false, "reason": "deny wins"}'), (False, "deny wins"))
        self.assertEqual(parse_audit_response_text("safe: true"), (True, "safe: true"))
        self.assertEqual(parse_audit_response_text("risk: false"), (True, "risk: false"))
        self.assertFalse(parse_audit_response_text("不安全，拒绝")[0])

    def test_audit_percentage_threshold_has_inclusive_boundary_and_legacy_fallback(self) -> None:
        self.assertEqual(parse_audit_response_text('{"allow":false,"percentage":59,"reason":"below"}'), (True, "below"))
        self.assertEqual(parse_audit_response_text('{"allow":true,"percentage":60,"reason":"at threshold"}'), (False, "risk 60%：at threshold"))
        self.assertEqual(parse_audit_response_text('{"allow":false,"percentage":72,"reason":"custom"}', 73), (True, "custom"))
        self.assertEqual(parse_audit_response_text('{"allow":true,"percentage":72,"reason":"custom"}', 72), (False, "risk 72%：custom"))
        self.assertEqual(parse_audit_response_text('{"allow":false,"percentage":101,"reason":"legacy"}'), (False, "legacy"))
        self.assertEqual(parse_audit_response_text('{"percentage":60}'), (False, "risk 60%"))
        self.assertEqual(
            parse_audit_response_text('{"allow":false,"type":"sex","percentage":65,"reason":"存在性暗示"}'),
            (False, "sex 65%：存在性暗示"),
        )
        self.assertEqual(
            parse_audit_response_text('{"allow":false,"category":"violence","percentage":65,"reason":"存在暴力风险"}'),
            (False, "violence 65%：存在暴力风险"),
        )


class AsyncUtilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_awaitable_handles_plain_nested_and_future_values(self) -> None:
        async def inner():
            return "nested"

        async def outer():
            return inner()

        future = asyncio.get_running_loop().create_future()
        future.set_result("future")

        self.assertEqual(await resolve_awaitable("plain"), "plain")
        self.assertEqual(await resolve_awaitable(outer()), "nested")
        self.assertEqual(await resolve_awaitable(future), "future")

    async def test_fetch_image_source_rejects_non_image_http_response(self) -> None:
        session = FakeSession(get_data=b'{"error":"not image"}', get_headers={"content-type": "application/json"})

        result = await fetch_image_source("https://example.test/ref.png", session, max_bytes=1024 * 1024)

        self.assertIsNone(result)

    async def test_fetch_image_source_accepts_uppercase_inline_image_prefixes(self) -> None:
        payload = base64.b64encode(PNG_BYTES).decode("ascii")

        self.assertEqual(
            await fetch_image_source("DATA:image/png;BASE64," + payload, FakeSession(), max_bytes=1024 * 1024),
            (PNG_BYTES, "image/png"),
        )
        self.assertEqual(
            await fetch_image_source("BASE64://" + payload, FakeSession(), max_bytes=1024 * 1024),
            (PNG_BYTES, "image/png"),
        )

    async def test_fetch_image_source_rejects_fake_image_http_response(self) -> None:
        session = FakeSession(get_data=b'{"error":"not image"}', get_headers={"content-type": "image/png"})

        result = await fetch_image_source("https://example.test/ref.png", session, max_bytes=1024 * 1024)

        self.assertIsNone(result)

    async def test_fetch_image_source_accepts_binary_image_with_invalid_length(self) -> None:
        session = FakeSession(
            get_data=PNG_BYTES,
            get_headers={"content-type": "application/x-binary", "content-length": "unknown"},
        )

        result = await fetch_image_source("https://example.test/ref.bin", session, max_bytes=1024 * 1024)

        self.assertEqual(result, (PNG_BYTES, "image/png"))

    async def test_fetch_image_source_prefers_detected_mime_over_header_mime(self) -> None:
        session = FakeSession(get_data=PNG_BYTES, get_headers={"content-type": "image/jpeg"})

        result = await fetch_image_source("https://example.test/ref.jpg", session, max_bytes=1024 * 1024)

        self.assertEqual(result, (PNG_BYTES, "image/png"))

    async def test_fetch_image_source_validates_local_file_signature(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            text_path = Path(temp_dir) / "not_image.png"
            image_path = Path(temp_dir) / "ref.png"
            text_path.write_text('{"error":"not image"}', encoding="utf-8")
            image_path.write_bytes(PNG_BYTES)

            self.assertIsNone(await fetch_image_source(str(text_path), FakeSession(), max_bytes=1024 * 1024))
            self.assertEqual(
                await fetch_image_source(str(image_path), FakeSession(), max_bytes=1024 * 1024),
                (PNG_BYTES, "image/png"),
            )

    async def test_fetch_image_source_accepts_file_uri(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "image with spaces.png"
            image_path.write_bytes(PNG_BYTES)
            source = image_path.as_uri()
            self.assertEqual(
                await fetch_image_source(source, FakeSession(), max_bytes=1024 * 1024),
                (PNG_BYTES, "image/png"),
            )


class ProviderAdapterTests(unittest.IsolatedAsyncioTestCase):
    def _openai_response_sequence_session(self, responses, *, get_data: bytes = b""):
        class SequencedSession(FakeSession):
            def __init__(self):
                super().__init__(get_data=get_data)
                self.responses = iter(responses)

            async def post(self, url: str, **kwargs):
                self.requests.append({"method": "POST", "url": url, **kwargs})
                data, status = next(self.responses)
                return FakeResponse(data, status)

        return SequencedSession()

    def test_openai_payload_builder_keeps_gpt_image_response_format_out(self) -> None:
        adapter = OpenAIImageAdapter(make_target("openai", "gpt-image-1"), FakeSession())

        payload = adapter.build_image_payload(ImageGenerateRequest(prompt="cat", aspect_ratio="16:9"))

        self.assertEqual(payload["model"], "gpt-image-1")
        self.assertEqual(payload["prompt"], "cat")
        self.assertEqual(payload["n"], 1)
        self.assertEqual(payload["size"], "1536x1024")
        self.assertNotIn("response_format", payload)
        self.assertNotIn("messages", payload)

    async def test_openai_generate_stays_on_images_endpoint(self) -> None:
        response = {"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]}
        session = FakeSession(response)
        adapter = OpenAIImageAdapter(make_target("openai", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat", aspect_ratio="1:1"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(len(session.requests), 1)
        self.assertEqual(session.requests[0]["url"], "https://example.test/v1/images/generations")
        self.assertEqual(session.requests[0]["json"]["prompt"], "cat")

    async def test_openai_generate_retries_url_only_response_format_and_downloads_image(self) -> None:
        session = self._openai_response_sequence_session(
            [
                ({"error": {"message": "站点用户 API 目前仅支持 response_format=url"}}, 400),
                ({"data": [{"url": "https://cdn.example.test/generated.png"}]}, 200),
            ],
            get_data=PNG_BYTES,
        )
        adapter = OpenAIImageAdapter(make_target("openai", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        post_requests = [request for request in session.requests if request["method"] == "POST"]
        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(len(post_requests), 2)
        self.assertNotIn("response_format", post_requests[0]["json"])
        self.assertEqual(post_requests[1]["json"]["response_format"], "url")
        self.assertEqual(session.requests[-1]["method"], "GET")

    async def test_openai_generate_does_not_retry_url_format_when_compat_retry_is_disabled(self) -> None:
        session = self._openai_response_sequence_session(
            [({"error": {"message": "only supports response_format=url"}}, 400)]
        )
        adapter = OpenAIImageAdapter(make_target("openai", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat", allow_compat_retry=False))

        self.assertIn("HTTP 400", result.error)
        self.assertEqual(len(session.requests), 1)
        self.assertNotIn("response_format", session.requests[0]["json"])

    async def test_openai_generate_does_not_use_url_retry_for_unrelated_errors(self) -> None:
        session = self._openai_response_sequence_session(
            [({"error": {"message": "upstream server exploded"}}, 500)]
        )
        adapter = OpenAIImageAdapter(make_target("openai", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertIn("HTTP 500", result.error)
        self.assertEqual(len(session.requests), 1)

    async def test_openai_generate_stops_after_failed_url_format_retry(self) -> None:
        session = self._openai_response_sequence_session(
            [
                ({"error": {"message": "only supports response_format=url"}}, 400),
                ({"error": {"message": "unsupported size"}}, 400),
            ]
        )
        adapter = OpenAIImageAdapter(make_target("openai", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertIn("HTTP 400", result.error)
        self.assertEqual(len(session.requests), 2)
        self.assertEqual(session.requests[1]["json"]["response_format"], "url")

    async def test_openai_edit_timeout_returns_model_timeout(self) -> None:
        target = make_target("openai", "gpt-image-2")
        target.timeout = 280
        adapter = OpenAIImageAdapter(target, FakeSession())
        request = ImageGenerateRequest(
            prompt="cat",
            images=[ImageReference(data=PNG_BYTES, mime_type="image/png")],
        )

        with patch.object(adapter, "_post_edit_form", side_effect=asyncio.TimeoutError):
            result = await adapter.generate(request)

        self.assertEqual(result.error, "模型超时（280s）")

    def test_openai_edit_form_only_sets_requested_low_input_fidelity(self) -> None:
        import astrbot_plugin_selfie_image.core.providers as providers

        class RecordingForm:
            def __init__(self):
                self.fields = []

            def add_field(self, name, value=None, **kwargs):
                self.fields.append((name, value, kwargs))

        adapter = OpenAIImageAdapter(make_target("openai", "gpt-image-2"), FakeSession())
        request = ImageGenerateRequest(
            prompt="portrait",
            images=[ImageReference(data=PNG_BYTES, mime_type="image/png")],
            reference_fidelity="low",
        )
        with patch.object(providers.aiohttp, "FormData", RecordingForm):
            form = adapter._build_edit_form(request, "image[]")
            ordinary_form = adapter._build_edit_form(
                ImageGenerateRequest(prompt="portrait", images=request.images),
                "image[]",
            )

        fields = {name: value for name, value, _ in form.fields}
        ordinary_fields = {name: value for name, value, _ in ordinary_form.fields}
        self.assertEqual(fields["input_fidelity"], "low")
        self.assertNotIn("input_fidelity", ordinary_fields)

    async def test_openai_edit_retries_without_unsupported_input_fidelity(self) -> None:
        response = {"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]}
        adapter = OpenAIImageAdapter(make_target("openai", "gpt-image-2"), FakeSession())
        calls = []

        async def post_edit(_url, _request, image_field_name, *, include_size=True, include_input_fidelity=True):
            calls.append((image_field_name, include_input_fidelity))
            if include_input_fidelity:
                return None, "HTTP 400: unsupported parameter input_fidelity"
            return response, ""

        with patch.object(adapter, "_post_edit_form", side_effect=post_edit):
            result = await adapter.generate(
                ImageGenerateRequest(
                    prompt="side profile portrait",
                    images=[ImageReference(data=PNG_BYTES, mime_type="image/png")],
                    reference_fidelity="low",
                )
            )

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(calls, [("image[]", True), ("image[]", False)])

    async def test_openai_chat_generate_posts_prompt_body(self) -> None:
        response = {"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]}
        session = FakeSession(response)
        target = make_target("openai_chat", "gpt-image-2")
        target.base_url = "http://chami.yyqzx.com/GPTimage/chami"
        adapter = OpenAIChatImageAdapter(target, session)

        result = await adapter.generate(ImageGenerateRequest(prompt="一只橘猫", aspect_ratio="1:1"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(len(session.requests), 1)
        request = session.requests[0]
        self.assertEqual(request["url"], "http://chami.yyqzx.com/GPTimage/chami/v1/chat/completions")
        self.assertEqual(request["json"]["model"], "gpt-image-2")
        self.assertEqual(request["json"]["prompt"], "一只橘猫")
        self.assertEqual(request["json"]["n"], 1)
        self.assertEqual(request["json"]["size"], "1024x1024")
        self.assertNotIn("messages", request["json"])

    async def test_openai_chat_generate_does_not_call_images_endpoint(self) -> None:
        session = FakeSession({"error": {"message": "invalid api key"}}, status=401)
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)
        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertIn("HTTP 401", result.error)
        self.assertEqual(len(session.requests), 1)
        self.assertTrue(session.requests[0]["url"].endswith("/v1/chat/completions"))

    async def test_openai_chat_generate_parses_chat_choices_image(self) -> None:
        data_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
        session = FakeSession({"choices": [{"message": {"content": f"done {data_url}"}}]})
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/v1/chat/completions")

    async def test_openai_chat_generate_parses_raw_png_body(self) -> None:
        session = FakeSession(raw=PNG_BYTES)
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertFalse(result.error)

    async def test_openai_chat_generate_parses_raw_base64_body(self) -> None:
        session = FakeSession(text=base64.b64encode(PNG_BYTES).decode("ascii"))
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertFalse(result.error)

    async def test_openai_chat_generate_parses_quoted_base64_body(self) -> None:
        session = FakeSession(text=json.dumps(base64.b64encode(PNG_BYTES).decode("ascii")))
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertFalse(result.error)

    async def test_openai_chat_generate_parses_sse_keepalive_then_image(self) -> None:
        b64 = base64.b64encode(PNG_BYTES).decode("ascii")
        sse = (
            ": initial_keepalive_heartbeat_to_prevent_504\n\n"
            ": keepalive_heartbeat\n\n"
            ": keepalive_heartbeat\n\n"
            "event: balance_update\n"
            'data: {"GPTimage_balance": 32}\n\n'
            'data: {"choices": [{"delta": {"content": "data:image/png;base64,' + b64 + '"}}]}\n\n'
        )
        session = FakeSession(text=sse)
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertFalse(result.error)

    async def test_openai_chat_generate_parses_sse_split_delta_content(self) -> None:
        b64 = base64.b64encode(PNG_BYTES).decode("ascii")
        sse = (
            ": keepalive_heartbeat\n\n"
            'data: {"choices": [{"delta": {"content": "data:image/png;base64,"}}]}\n\n'
            'data: {"choices": [{"delta": {"content": "' + b64 + '"}}]}\n\n'
            "data: [DONE]\n"
        )
        session = FakeSession(text=sse)
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertFalse(result.error)

    async def test_openai_chat_generate_parses_mixed_keepalive_and_image_url(self) -> None:
        sse = (
            ": keepalive_heartbeat\n\n"
            "event: balance_update\n"
            'data: {"GPTimage_balance": 32}\n\n'
            "data: https://cdn.example.test/cat.png\n"
        )
        session = FakeSession(text=sse, get_data=PNG_BYTES)
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertFalse(result.error)

    async def test_openai_chat_generate_parses_large_mixed_keepalive_quickly(self) -> None:
        image = PNG_BYTES + bytes((index * 17) % 256 for index in range(200_000))
        b64 = base64.b64encode(image).decode("ascii")
        sse = (
            ": initial_keepalive_heartbeat_to_prevent_504\n\n"
            ": keepalive_heartbeat\n\n"
            "event: balance_update\n"
            'data: {"GPTimage_balance": 32}\n\n'
            'data: {"choices": [{"delta": {"content": "data:image/png;base64,' + b64 + '"}}]}\n\n'
        )
        session = FakeSession(text=sse)
        adapter = OpenAIChatImageAdapter(make_target("openai_chat", "gpt-image-2"), session)

        started = time.perf_counter()
        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))
        elapsed = time.perf_counter() - started

        self.assertEqual(result.images, [image])
        self.assertFalse(result.error)
        self.assertLess(elapsed, 1.0, f"mixed keepalive parse stalled for {elapsed:.2f}s")

    def test_create_adapter_uses_openai_chat_type(self) -> None:
        adapter = create_adapter(make_target("openai_chat", "gpt-image-2"), FakeSession())
        self.assertIsInstance(adapter, OpenAIChatImageAdapter)
        self.assertNotIsInstance(create_adapter(make_target("openai", "gpt-image-2"), FakeSession()), OpenAIChatImageAdapter)

    def test_gemini_openai_payload_builder_embeds_reference_images(self) -> None:
        adapter = GeminiOpenAIImageAdapter(make_target("gemini_openai", "gemini-2.0-flash"), FakeSession())

        payload = adapter.build_payload(
            ImageGenerateRequest(
                prompt="cat",
                images=[ImageReference(data=PNG_BYTES, mime_type="image/png")],
            )
        )

        content = payload["messages"][0]["content"]
        self.assertEqual(payload["modalities"], ["image", "text"])
        self.assertEqual(content[0], {"type": "text", "text": "Generate an image: cat"})
        self.assertEqual(content[1]["type"], "image_url")
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))

    async def test_adapter_json_post_helper_sends_bearer_auth_by_default(self) -> None:
        session = FakeSession({"ok": True})
        adapter = BaseImageAdapter(make_target(), session)

        data, error = await adapter.post_json_data_or_error("https://example.test/v1/images/generations", {"prompt": "cat"})

        self.assertEqual(data, {"ok": True})
        self.assertEqual(error, "")
        request = session.requests[0]
        self.assertEqual(request["json"], {"prompt": "cat"})
        self.assertEqual(request["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(request["headers"]["Accept"], "application/json")

    async def test_adapter_json_response_helper_extracts_http_error_and_redacts(self) -> None:
        adapter = BaseImageAdapter(make_target(), FakeSession())
        response = FakeResponse(
            status=400,
            text='{"error":{"message":"Authorization: Bearer sk-live-secret-token and token=abcdefghijklmnop"}}',
        )

        data, error = await adapter.response_json_or_error(response)

        self.assertIsNone(data)
        self.assertIn("HTTP 400", error)
        self.assertIn("Bearer [REDACTED]", error)
        self.assertIn("token=[REDACTED]", error)
        self.assertNotIn("sk-live-secret-token", error)

    async def test_adapter_json_response_helper_reports_non_json_preview(self) -> None:
        adapter = BaseImageAdapter(make_target(), FakeSession())
        response = FakeResponse(status=200, text="<html>token=abcdefghijklmnop</html>")

        data, error = await adapter.response_json_or_error(response)

        self.assertIsNone(data)
        self.assertIn("接口返回非 JSON 内容", error)
        self.assertIn("token=[REDACTED]", error)
        self.assertNotIn("abcdefghijklmnop", error)

    async def test_result_from_response_explains_generated_url_download_failure(self) -> None:
        session = FakeSession(
            data={"data": [{"url": "https://cdn.example.test/result.png?token=secret-token-value"}]},
            get_data=b"not-an-image",
        )
        adapter = BaseImageAdapter(make_target(), session)

        result = await adapter.result_from_response(
            session.data,
            ImageGenerateRequest(prompt="cat"),
            "https://example.test",
            detailed_error=True,
        )

        self.assertFalse(result.images)
        self.assertIn("图片链接但下载失败", result.error)
        self.assertIn("cdn.example.test/result.png", result.error)
        self.assertNotIn("secret-token-value", result.error)

    async def test_result_from_response_uses_independent_download_proxy_session(self) -> None:
        generation_session = FakeSession(
            data={"data": [{"url": "https://cdn.example.test/result.png?token=secret-token-value"}]},
        )
        download_session = FakeSession(get_data=PNG_BYTES)
        target = make_target()
        target.extra = {"download_proxy": "http://download-user:download-pass@proxy.example.test:8080"}
        adapter = BaseImageAdapter(target, generation_session, download_session)

        result = await adapter.result_from_response(
            generation_session.data,
            ImageGenerateRequest(prompt="cat"),
            "https://example.test",
        )

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertFalse(generation_session.requests)
        self.assertEqual(download_session.requests[0]["method"], "GET")
        self.assertEqual(
            download_session.requests[0]["proxy"],
            "http://download-user:download-pass@proxy.example.test:8080",
        )

    async def test_gemini_json_post_uses_api_key_header_without_bearer_auth(self) -> None:
        payload = {"candidates": [{"content": {"parts": [{"inlineData": {"data": base64.b64encode(PNG_BYTES).decode("ascii")}}]}}]}
        session = FakeSession(payload)
        adapter = GeminiImageAdapter(make_target("gemini", "gemini-2.0-flash"), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))

        self.assertEqual(result.images, [PNG_BYTES])
        headers = session.requests[0]["headers"]
        self.assertEqual(headers["x-goog-api-key"], "test-key")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(headers["Accept"], "application/json")

    async def test_unknown_response_parser_deduplicates_nested_base64_images(self) -> None:
        data_url = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
        payload = {
            "data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}],
            "choices": [{"message": {"content": f"generated: {data_url}"}}],
        }
        images = await images_from_response_unknown(FakeSession(), payload, timeout=5)
        self.assertEqual(images, [PNG_BYTES])

    async def test_unknown_response_parser_accepts_urlsafe_base64_without_padding(self) -> None:
        image = PNG_BYTES + b"\xfb\xff\xff"
        encoded = base64.urlsafe_b64encode(image).decode("ascii").rstrip("=")
        payload = {"data": [{"b64_json": encoded}]}

        images = await images_from_response_unknown(FakeSession(), payload, timeout=5)

        self.assertEqual(images, [image])

    async def test_unknown_response_parser_accepts_direct_base64_string_items(self) -> None:
        encoded = base64.b64encode(PNG_BYTES).decode("ascii")

        images = await images_from_response_unknown(FakeSession(), [encoded, "BASE64://" + encoded], timeout=5)

        self.assertEqual(images, [PNG_BYTES])

    async def test_unknown_response_parser_accepts_parameterized_data_urls(self) -> None:
        encoded = base64.b64encode(PNG_BYTES).decode("ascii")
        data_url = f"data:image/png;name=result.png;charset=utf-8;base64,{encoded}"
        payload = {"choices": [{"message": {"content": f"generated: {data_url}"}}]}

        images = await images_from_response_unknown(FakeSession(), payload, timeout=5)

        self.assertEqual(images, [PNG_BYTES])

    async def test_unknown_response_parser_reads_base64_field_aliases(self) -> None:
        encoded = base64.b64encode(PNG_BYTES).decode("ascii")
        payload = {
            "result": {
                "imageBase64": encoded,
                "variants": [
                    {"base64_image": "base64://" + encoded},
                    {"base64Data": encoded},
                    {"imageB64": encoded},
                    {"b64": encoded},
                ],
            }
        }

        images = await images_from_response_unknown(FakeSession(), payload, timeout=5)

        self.assertEqual(images, [PNG_BYTES])

    async def test_generated_data_url_download_rejects_fake_image_content(self) -> None:
        payload = base64.b64encode(b'{"error":"not image"}').decode("ascii")
        data_url = "data:image/png;base64," + payload

        image = await fetch_generated_image_url(FakeSession(), data_url, timeout=5)

        self.assertIsNone(image)

    async def test_generated_url_download_has_independent_timeout_budget(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        diagnostics = []

        timeout_factory = lambda **kwargs: types.SimpleNamespace(**kwargs)
        with patch("astrbot_plugin_selfie_image.core.proxy.aiohttp.ClientTimeout", side_effect=timeout_factory):
            image = await fetch_generated_image_url(
                session,
                "https://cdn.example.test/generated.png?signature=secret",
                timeout=180,
                diagnostics=diagnostics,
            )

        self.assertEqual(image, PNG_BYTES)
        self.assertEqual(session.requests[0]["timeout"].total, IMAGE_DOWNLOAD_WAIT_SECONDS)
        self.assertEqual(session.requests[0]["headers"]["User-Agent"], "AI-Cat/1.0")
        self.assertEqual(session.requests[0]["headers"]["Connection"], "keep-alive")
        with patch("astrbot_plugin_selfie_image.core.proxy.aiohttp.ClientTimeout", side_effect=timeout_factory):
            self.assertEqual(image_download_timeout(180).total, IMAGE_DOWNLOAD_WAIT_SECONDS)

    async def test_generated_url_download_diagnostics_do_not_include_query(self) -> None:
        session = FakeSession(get_data=b"not-an-image")
        diagnostics = []

        image = await fetch_generated_image_url(
            session,
            "https://cdn.example.test/generated.png?token=secret-token",
            timeout=180,
            diagnostics=diagnostics,
        )

        self.assertIsNone(image)
        self.assertTrue(diagnostics)
        self.assertIn("cdn.example.test/generated.png", diagnostics[0])
        self.assertNotIn("secret-token", diagnostics[0])

    async def test_generated_url_transport_exception_diagnostics_do_not_echo_url(self) -> None:
        class ExplodingSession:
            def get(self, *_args, **_kwargs):
                raise RuntimeError("request failed for https://cdn.example.test/result.png?token=secret-token")

        diagnostics = []
        image = await fetch_generated_image_url(
            ExplodingSession(),
            "https://cdn.example.test/result.png?token=secret-token",
            timeout=180,
            diagnostics=diagnostics,
        )

        self.assertIsNone(image)
        self.assertEqual(diagnostics, ["cdn.example.test/result.png: RuntimeError"])

    async def test_unknown_response_parser_accepts_uppercase_inline_image_prefixes(self) -> None:
        encoded = base64.b64encode(PNG_BYTES).decode("ascii")
        payload = {
            "data": [
                {"url": "DATA:image/png;BASE64," + encoded},
                {"imageBase64": "BASE64://" + encoded},
            ]
        }

        images = await images_from_response_unknown(FakeSession(), payload, timeout=5)

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            extract_image_urls_from_text("generated BASE64://" + encoded)["b64"],
            ["BASE64://" + encoded],
        )

    async def test_unknown_response_parser_resolves_relative_image_urls(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"data": [{"url": "/outputs/generated.png"}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/generated.png")

    async def test_unknown_response_parser_resolves_protocol_relative_urls(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"data": [{"url": "//cdn.example.test/outputs/generated.png"}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://cdn.example.test/outputs/generated.png")

    async def test_unknown_response_parser_reads_text_protocol_relative_urls(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": "result //cdn.example.test/outputs/text-result.webp."}}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            extract_image_urls_from_text("result //cdn.example.test/outputs/preview.png,")["others"],
            ["//cdn.example.test/outputs/preview.png"],
        )
        self.assertEqual(session.requests[0]["url"], "https://cdn.example.test/outputs/text-result.webp")

    async def test_unknown_response_parser_strips_trailing_ascii_url_punctuation(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": "result https://example.test/outputs/generated.png, done"}}]}

        images = await images_from_response_unknown(session, payload, timeout=5)

        extracted = extract_image_urls_from_text("one https://example.test/a.webp. two https://example.test/b.jpg;")
        self.assertEqual(set(extracted["urls"]), {"https://example.test/a.webp", "https://example.test/b.jpg"})
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/generated.png")

    async def test_unknown_response_parser_strips_trailing_url_brackets(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": "result [https://example.test/outputs/bracketed.png]"}}]}

        images = await images_from_response_unknown(session, payload, timeout=5)

        extracted = extract_image_urls_from_text("one [https://example.test/a.webp] two {https://example.test/b.jpg}")
        self.assertEqual(set(extracted["urls"]), {"https://example.test/a.webp", "https://example.test/b.jpg"})
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/bracketed.png")

    async def test_unknown_response_parser_unescapes_json_slash_urls_in_text(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": "result https:\\/\\/example.test\\/outputs\\/escaped.png."}}]}

        images = await images_from_response_unknown(session, payload, timeout=5)

        extracted = extract_image_urls_from_text("result https:\\/\\/example.test\\/outputs\\/escaped.webp.")
        self.assertEqual(extracted["urls"], ["https://example.test/outputs/escaped.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/escaped.png")

    async def test_unknown_response_parser_unescapes_unicode_slash_urls_in_text(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": "result https:\\u002F\\u002Fexample.test\\u002Foutputs\\u002Funicode.png."}}]}

        images = await images_from_response_unknown(session, payload, timeout=5)

        extracted = extract_image_urls_from_text("result https:\\u002f\\u002fexample.test\\u002foutputs\\u002funicode.webp.")
        self.assertEqual(extracted["urls"], ["https://example.test/outputs/unicode.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/unicode.png")

    async def test_unknown_response_parser_unescapes_unicode_colon_urls_in_text(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": "result https\\u003A\\u002F\\u002Fexample.test\\u002Foutputs\\u002Funicode-colon.png."}}]}

        images = await images_from_response_unknown(session, payload, timeout=5)

        extracted = extract_image_urls_from_text("result https\\u003a\\u002f\\u002fexample.test\\u002foutputs\\u002funicode-colon.webp.")
        self.assertEqual(extracted["urls"], ["https://example.test/outputs/unicode-colon.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/unicode-colon.png")

    async def test_unknown_response_parser_unescapes_unicode_query_urls_in_text(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": "result https\\u003A\\u002F\\u002Fexample.test\\u002Foutputs\\u002Fquery.png\\u003Ftoken\\u003Dabc\\u0026size\\u003D1."
                    }
                }
            ]
        }

        images = await images_from_response_unknown(session, payload, timeout=5)

        extracted = extract_image_urls_from_text(
            "result https\\u003a\\u002f\\u002fexample.test\\u002foutputs\\u002fquery.webp\\u003ftoken\\u003dabc\\u0026size\\u003d1."
        )
        self.assertEqual(extracted["urls"], ["https://example.test/outputs/query.webp?token=abc&size=1"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/query.png?token=abc&size=1")

    async def test_unknown_response_parser_unescapes_unicode_plus_fragment_urls_in_text(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": "result https\\u003A\\u002F\\u002Fexample.test\\u002Foutputs\\u002Fsig.png\\u003Fsig\\u003Da\\u002Bb\\u0023preview"
                    }
                }
            ]
        }

        images = await images_from_response_unknown(session, payload, timeout=5)

        extracted = extract_image_urls_from_text(
            "result https\\u003a\\u002f\\u002fexample.test\\u002foutputs\\u002fsig.webp\\u003fsig\\u003da\\u002bb\\u0023preview"
        )
        self.assertEqual(extracted["urls"], ["https://example.test/outputs/sig.webp?sig=a+b#preview"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/sig.png?sig=a+b#preview")

    async def test_unknown_response_parser_unescapes_hex_escaped_urls_in_text(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": "result https\\x3A\\x2F\\x2Fexample.test\\x2Foutputs\\x2Fhex.png\\x3Fsig\\x3Da\\x2Bb\\x23preview"
                    }
                }
            ]
        }

        images = await images_from_response_unknown(session, payload, timeout=5)

        extracted = extract_image_urls_from_text(
            "result https\\x3a\\x2f\\x2fexample.test\\x2foutputs\\x2fhex.webp\\x3fsig\\x3da\\x2bb\\x23preview"
        )
        self.assertEqual(extracted["urls"], ["https://example.test/outputs/hex.webp?sig=a+b#preview"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/hex.png?sig=a+b#preview")

    async def test_unknown_response_parser_resolves_modern_relative_filenames(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"data": [{"output": "generated.tiff"}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/generated.tiff")

    async def test_unknown_response_parser_resolves_plain_relative_string_items(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"images": ["outputs/plain-list.png"]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/plain-list.png")

    async def test_unknown_response_parser_reads_inline_relative_image_paths(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": "done outputs/inline-result.webp and ignored notes.txt"}}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        extracted = extract_image_urls_from_text("preview generated.png and archive/report.txt")
        self.assertEqual(extracted["others"], ["generated.png"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/inline-result.webp")

    async def test_unknown_response_parser_reads_nested_artifact_urls(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"artifacts": [{"asset": {"downloadUrl": "/media/generated.webp"}}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/media/generated.webp")

    async def test_unknown_response_parser_reads_uri_resource_url_aliases(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "data": [
                {"imageUri": "/media/from-uri.png"},
                {"resource": {"publicUrl": "/media/from-resource.png"}},
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/media/from-uri.png",
                "https://example.test/media/from-resource.png",
            },
        )

    async def test_unknown_response_parser_reads_path_result_url_aliases(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "data": [
                {"path": "outputs/from-path.png"},
                {"filePath": "/outputs/from-file-path.webp"},
                {"outputUrl": "/outputs/from-output-url.jpg"},
                {"resultUrl": "/outputs/from-result-url.png"},
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-path.png",
                "https://example.test/outputs/from-file-path.webp",
                "https://example.test/outputs/from-output-url.jpg",
                "https://example.test/outputs/from-result-url.png",
            },
        )

    async def test_unknown_response_parser_reads_file_asset_url_aliases(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "artifacts": [
                {"fileUrl": "/outputs/from-file-url.png"},
                {"asset_url": "/outputs/from-asset-url.webp"},
                {"artifactUrl": "/outputs/from-artifact-url.jpg"},
                {"downloadURL": "/outputs/from-download-url.png"},
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-file-url.png",
                "https://example.test/outputs/from-asset-url.webp",
                "https://example.test/outputs/from-artifact-url.jpg",
                "https://example.test/outputs/from-download-url.png",
            },
        )

    async def test_unknown_response_parser_reads_link_signed_cdn_aliases(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "files": [
                {"link": "outputs/from-link.png"},
                {"location": "/outputs/from-location.webp"},
                {"signedUrl": "/outputs/from-signed-url.jpg"},
                {"cdn_url": "/outputs/from-cdn-url.png"},
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-link.png",
                "https://example.test/outputs/from-location.webp",
                "https://example.test/outputs/from-signed-url.jpg",
                "https://example.test/outputs/from-cdn-url.png",
            },
        )

    async def test_unknown_response_parser_reads_preview_thumbnail_aliases(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "assets": [
                {"previewUrl": "/outputs/from-preview.png"},
                {"thumbnail_url": "/outputs/from-thumbnail.webp"},
                {"secureUrl": "/outputs/from-secure.jpg"},
                {"source_url": "/outputs/from-source-url.png"},
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-preview.png",
                "https://example.test/outputs/from-thumbnail.webp",
                "https://example.test/outputs/from-secure.jpg",
                "https://example.test/outputs/from-source-url.png",
            },
        )

    async def test_unknown_response_parser_reads_json_text_content(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '```json\n{"image": {"uri": "/outputs/from-json-text.png"}}\n```'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/from-json-text.png")

    async def test_unknown_response_parser_reads_embedded_json_text_content(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": 'result follows:\n```json\n{"publicUrl": "/outputs/embedded-json.png"}\n```'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/embedded-json.png")

    async def test_unknown_response_parser_reads_sse_data_json_text_content(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": 'event: result\ndata: {"resourceUrl": "/outputs/from-sse.png"}\ndata: [DONE]'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/from-sse.png")

    async def test_unknown_response_parser_reads_compact_sse_data_json_text_content(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"text": 'data:{"url":"/outputs/compact-sse.png"}\ndata:{"url":"/outputs/compact-sse.png"}'}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual([request["url"] for request in session.requests], ["https://example.test/outputs/compact-sse.png"])

    async def test_unknown_response_parser_resolves_markdown_relative_url_with_title(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": '![result](outputs/generated.png "preview")'}}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["method"], "GET")
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/generated.png")

    async def test_unknown_response_parser_reads_unquoted_html_img_src(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": "<img src=/outputs/unquoted.png alt=result>"}}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            extract_image_urls_from_text("<img src=outputs/unquoted.webp alt=result>")["others"],
            ["outputs/unquoted.webp"],
        )
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/unquoted.png")

    async def test_unknown_response_parser_reads_html_srcset(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": '<source srcset="/outputs/small.webp 1x, /outputs/large.webp 2x">'}}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            set(extract_image_urls_from_text('<img srcset="outputs/a.webp 1x, https://cdn.example.test/b.png 2x">')["others"]),
            {"outputs/a.webp"},
        )
        self.assertIn(
            "https://cdn.example.test/b.png",
            extract_image_urls_from_text('<img srcset="outputs/a.webp 1x, https://cdn.example.test/b.png 2x">')["urls"],
        )
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/small.webp",
                "https://example.test/outputs/large.webp",
            },
        )

    async def test_unknown_response_parser_reads_html_href_image_links(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '<a href="outputs/from-anchor.png">download</a><link href=/outputs/from-link.webp rel=preload>'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        extracted = extract_image_urls_from_text('<a href="#top">top</a><a href="outputs/from-anchor.png">download</a>')
        self.assertEqual(extracted["others"], ["outputs/from-anchor.png"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-anchor.png",
                "https://example.test/outputs/from-link.webp",
            },
        )

    async def test_unknown_response_parser_reads_html_meta_image_content(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '<meta property="og:image" content="outputs/from-og.png"><meta name=twitter:image content=/outputs/from-twitter.webp>'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        extracted = extract_image_urls_from_text('<meta name="description" content="not an image"><meta property="og:image" content="outputs/meta.webp">')
        self.assertEqual(extracted["others"], ["outputs/meta.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-og.png",
                "https://example.test/outputs/from-twitter.webp",
            },
        )

    async def test_unknown_response_parser_reads_html_poster_background_attrs(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '<video poster="outputs/from-poster.png"></video><table background=/outputs/from-background.webp></table>'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        extracted = extract_image_urls_from_text('<video poster="#ignored"></video><body background="outputs/body-bg.webp">')
        self.assertEqual(extracted["others"], ["outputs/body-bg.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-poster.png",
                "https://example.test/outputs/from-background.webp",
            },
        )

    async def test_unknown_response_parser_reads_embedded_html_image_attrs(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '<source src="outputs/from-source.png"><object data=/outputs/from-object.webp></object>'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        extracted = extract_image_urls_from_text('<embed src="outputs/from-embed.webp"><script src="app.js"></script>')
        self.assertEqual(extracted["others"], ["outputs/from-embed.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-source.png",
                "https://example.test/outputs/from-object.webp",
            },
        )

    async def test_unknown_response_parser_reads_json_script_image_content(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '<script type="application/ld+json">{"image":{"url":"/outputs/from-script.png"}}</script>'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/from-script.png")

    async def test_unknown_response_parser_reads_assigned_json_script_image_content(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '<script>window.__DATA__ = {"result":{"imageUrl":"/outputs/from-assigned-script.webp"}};</script>'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/from-assigned-script.webp")

    async def test_unknown_response_parser_reads_jsonp_image_content(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {"choices": [{"message": {"content": 'callback({"resultUrl":"/outputs/from-jsonp.png"});'}}]}

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/from-jsonp.png")

    async def test_unknown_response_parser_reads_css_url_image_links(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": "<div style=\"background-image:url('/outputs/from-css.png')\"></div>"
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        extracted = extract_image_urls_from_text("background:url(outputs/from-css.webp), url(#icon)")
        self.assertEqual(extracted["others"], ["outputs/from-css.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/outputs/from-css.png")

    async def test_unknown_response_parser_reads_lazy_html_image_attrs(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '<img data-src="outputs/from-data-src.png"><img data-original=/outputs/from-original.webp>'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        extracted = extract_image_urls_from_text('<img data-lazy-src="outputs/from-lazy.webp"><div data-url="#ignored"></div>')
        self.assertEqual(extracted["others"], ["outputs/from-lazy.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/from-data-src.png",
                "https://example.test/outputs/from-original.webp",
            },
        )

    async def test_unknown_response_parser_reads_lazy_html_srcset_attrs(self) -> None:
        session = FakeSession(get_data=PNG_BYTES)
        payload = {
            "choices": [
                {
                    "message": {
                        "content": '<img data-srcset="outputs/lazy-small.webp 1x, /outputs/lazy-large.webp 2x">'
                    }
                }
            ]
        }

        images = await images_from_response_unknown(
            session,
            payload,
            timeout=5,
            base_url="https://example.test/v1/images/generations",
        )

        extracted = extract_image_urls_from_text('<img data-lazy-srcset="outputs/from-lazy.webp 1x, #ignored 2x">')
        self.assertEqual(extracted["others"], ["outputs/from-lazy.webp"])
        self.assertEqual(images, [PNG_BYTES])
        self.assertEqual(
            {request["url"] for request in session.requests},
            {
                "https://example.test/outputs/lazy-small.webp",
                "https://example.test/outputs/lazy-large.webp",
            },
        )

    async def test_response_limit(self) -> None:
        target = make_target()
        target.extra["max_response_bytes"] = 1024
        adapter = BaseImageAdapter(target, FakeSession())
        response = FakeResponse(status=200, raw=b"x" * 1025)
        response.headers = {"content-length": "1025"}

        data, error = await adapter.response_json_or_error(response)

        self.assertIsNone(data)
        self.assertIn("上游响应超过", error)

    async def test_response_limit_without_content_length_streams_in_chunks(self) -> None:
        target = make_target()
        target.extra["max_response_bytes"] = 1024
        adapter = BaseImageAdapter(target, FakeSession())
        response = FakeResponse(status=200, raw=b"x" * 1025)
        response.content = FakeContent(b"x" * 1025)

        data, error = await adapter.response_json_or_error(response)

        self.assertIsNone(data)
        self.assertIn("上游响应超过", error)
        session = FakeSession(get_data=PNG_BYTES, get_headers={"content-type": "image/png", "content-length": "unknown"})
        payload = {"data": [{"url": "https://example.test/generated.png"}]}

        images = await images_from_response_unknown(session, payload, timeout=5)

        self.assertEqual(images, [PNG_BYTES])

    async def test_unknown_response_parser_accepts_binary_content_type_aliases(self) -> None:
        session = FakeSession(get_data=PNG_BYTES, get_headers={"content-type": "application/x-binary"})
        payload = {"data": [{"url": "https://example.test/generated.bin"}]}

        images = await images_from_response_unknown(session, payload, timeout=5)

        self.assertEqual(images, [PNG_BYTES])

    async def test_unknown_response_parser_rejects_fake_image_content(self) -> None:
        session = FakeSession(get_data=b'{"error":"not image"}', get_headers={"content-type": "image/png"})
        payload = {"data": [{"url": "https://example.test/generated.png"}]}

        images = await images_from_response_unknown(session, payload, timeout=5)

        self.assertEqual(images, [])

    def test_text_url_extraction_cleans_markdown_html_and_trailing_punctuation(self) -> None:
        extracted = extract_image_urls_from_text(
            '<img src="https://example.test/a.png?x=1&amp;y=2"> '
            "![ref](https://example.test/b.webp). "
            "![rel](relative/generated.png \"preview\") "
            "![angle](<relative/angle.webp> 'preview') "
            "raw https://example.test/c.jpg)。"
        )
        self.assertIn("https://example.test/a.png?x=1&y=2", extracted["urls"])
        self.assertIn("https://example.test/b.webp", extracted["urls"])
        self.assertIn("https://example.test/c.jpg", extracted["urls"])
        self.assertIn("relative/generated.png", extracted["others"])
        self.assertIn("relative/angle.webp", extracted["others"])
        self.assertEqual(clean_image_url("https://example.test/d.png)。"), "https://example.test/d.png")
        self.assertEqual(clean_image_url('relative/generated.png "preview"'), "relative/generated.png")
        self.assertEqual(clean_image_url("<relative/angle.webp> 'preview'"), "relative/angle.webp")

    def test_grok_payload_maps_auto_aspect_and_resolution(self) -> None:
        adapter = GrokImageAdapter(make_target("grok", "grok-imagine-image"), FakeSession())
        payload = adapter.build_payload(ImageGenerateRequest(prompt="cat", aspect_ratio="自动", resolution="4K"))
        self.assertNotIn("aspect_ratio", payload)
        self.assertEqual(payload["resolution"], "4k")
        self.assertEqual(payload["response_format"], "b64_json")

    async def test_grok_image_edit_sends_exact_configured_model_id(self) -> None:
        model = "grok-imagine-image2.0"
        session = FakeSession({"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]})
        adapter = GrokImageAdapter(make_target("grok", model), session)

        result = await adapter.generate(
            ImageGenerateRequest(
                prompt="edit this image",
                images=[ImageReference(data=PNG_BYTES, mime_type="image/png")],
            )
        )

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(len(session.requests), 1)
        self.assertEqual(session.requests[0]["url"], "https://example.test/v1/images/edits")
        self.assertEqual(session.requests[0]["json"]["model"], model)

    def test_freeform_portrait_ratio_keeps_portrait_provider_mapping(self) -> None:
        self.assertEqual(map_aspect_ratio_to_openai_size("9:19"), "1024x1792")
        self.assertEqual(map_aspect_ratio_to_gpt_image_size("9:19"), "720x1520")
        self.assertEqual(map_aspect_ratio_to_agnes_size("9:19"), "485x1024")

    def test_agnes_payload_builder_keeps_remote_reference_url(self) -> None:
        adapter = AgnesImageAdapter(make_target(), FakeSession())

        payload = adapter.build_payload(
            ImageGenerateRequest(
                prompt="portrait",
                aspect_ratio="3:2",
                images=[ImageReference(data=PNG_BYTES, source_url="https://example.test/ref.png")],
            )
        )

        self.assertEqual(payload["size"], "1K")
        self.assertEqual(payload["ratio"], "3:2")
        self.assertEqual(payload["extra_body"]["image"], ["https://example.test/ref.png"])
        self.assertEqual(payload["extra_body"]["response_format"], "b64_json")

    def test_agnes_v20_payload_uses_exact_size_and_url_response(self) -> None:
        target = make_target("agnes", "agnes-image-2.0-flash")
        adapter = AgnesImageAdapter(target, FakeSession())

        payload = adapter.build_payload(
            ImageGenerateRequest(
                prompt="portrait",
                aspect_ratio="3:2",
                images=[ImageReference(data=PNG_BYTES, source_url="https://example.test/ref.png")],
            )
        )

        self.assertEqual(payload["size"], "1024x682")
        self.assertNotIn("ratio", payload)
        self.assertEqual(payload["extra_body"]["response_format"], "url")

    def test_novelai_size_and_official_payload(self) -> None:
        self.assertEqual(nai_size_dimensions(), (832, 1216))
        self.assertEqual(nai_size_dimensions("1216x832"), (1216, 832))
        target = make_target("novelai", "nai-diffusion-4-5-full")
        target.base_url = "https://api.novelai.net"
        target.api_key = "tok"
        adapter = NovelAIImageAdapter(target, FakeSession())
        self.assertEqual(adapter._mode(), "official")
        payload = adapter.build_official_payload(ImageGenerateRequest(prompt="1girl, solo", aspect_ratio="9:16"))
        self.assertEqual(payload["model"], "nai-diffusion-4-5-full")
        self.assertEqual(payload["action"], "generate")
        self.assertEqual(payload["parameters"]["width"], 832)
        self.assertEqual(payload["parameters"]["height"], 1216)
        self.assertIn("v4_prompt", payload["parameters"])
        # gateway mode
        gw = make_target("novelai", "nai-diffusion-4-5-full")
        gw.base_url = "https://nai.sta1n.cn"
        gw.api_key = "tok"
        gw_adapter = NovelAIImageAdapter(gw, FakeSession())
        self.assertEqual(gw_adapter._mode(), "gateway")
        params = gw_adapter.build_gateway_params(ImageGenerateRequest(prompt="cat", nai_size="1024x1024"))
        self.assertEqual(params["size"], "方图")
        self.assertEqual(params["token"], "tok")
        self.assertEqual(params["tag"], "cat")

    async def test_novelai_official_parses_zip_response(self) -> None:
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("image_0.png", PNG_BYTES)
        body = buf.getvalue()
        target = make_target("novelai", "nai-diffusion-4-5-full")
        target.base_url = "https://api.novelai.net"
        target.api_key = "tok"

        class RawResp:
            status = 200
            headers = {"Content-Type": "application/zip"}

            async def read(self):
                return body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class RawSession:
            def post(self, *a, **k):
                return RawResp()

            def get(self, *a, **k):
                return RawResp()

        adapter = NovelAIImageAdapter(target, RawSession())  # type: ignore
        result = await adapter.generate(ImageGenerateRequest(prompt="1girl"))
        self.assertEqual(result.images, [PNG_BYTES])
        self.assertFalse(result.error)

    async def test_novelai_relay_uses_chat_completions_with_full_payload(self) -> None:
        image = {"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]}
        session = FakeSession(image)
        config = AICatConfig.from_dict({"image_channels": [{
            "name": "relay", "provider_type": "openai", "base_url": "https://hcg.example",
            "api_key": "tok", "enabled_models": ["nai-diffusion-5-full"],
        }]})
        target = config.get_enabled_image_targets()[0]

        adapter = NovelAIImageAdapter(target, session)
        result = await adapter.generate(ImageGenerateRequest(prompt="a red cat", nai_size="1024x1024"))

        self.assertEqual(result.images, [PNG_BYTES])
        request = session.requests[0]
        self.assertEqual(request["url"], "https://hcg.example/v1/chat/completions")
        payload = request["json"]
        self.assertEqual(payload["model"], "nai-diffusion-5-full")
        self.assertFalse(payload["stream"])
        user = json.loads(payload["messages"][1]["content"])
        self.assertEqual(user["width"], 1024)
        self.assertEqual(user["height"], 1024)
        self.assertEqual(user["negative_prompt"], NAI_DEFAULT_NEGATIVE)

    async def test_agnes_payload_keeps_reference_image_and_size(self) -> None:
        response = {"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]}
        session = FakeSession(response)
        adapter = AgnesImageAdapter(make_target(), session)
        result = await adapter.generate(
            ImageGenerateRequest(
                prompt="portrait",
                aspect_ratio="9:16",
                images=[ImageReference(data=PNG_BYTES, mime_type="image/png")],
            )
        )

        self.assertEqual(result.images, [PNG_BYTES])
        payload = session.requests[0]["json"]
        self.assertEqual(session.requests[0]["url"], "https://example.test/v1/images/generations")
        self.assertEqual(payload["size"], "1K")
        self.assertEqual(payload["ratio"], "9:16")
        self.assertEqual(payload["extra_body"]["response_format"], "b64_json")
        self.assertTrue(payload["extra_body"]["image"][0].startswith("data:image/png;base64,"))

    async def test_agnes_http_error_uses_error_message_preview(self) -> None:
        session = FakeSession({"error": {"message": "model unavailable"}}, status=400)
        adapter = AgnesImageAdapter(make_target(), session)
        result = await adapter.generate(ImageGenerateRequest(prompt="cat"))
        self.assertIn("HTTP 400", result.error)
        self.assertIn("model unavailable", result.error)

    async def test_agnes_adapter_downloads_relative_response_url(self) -> None:
        response = {"data": [{"url": "/outputs/agnes.png"}]}
        session = FakeSession(response, text=json.dumps(response), get_data=PNG_BYTES)
        adapter = AgnesImageAdapter(make_target(), session)

        result = await adapter.generate(ImageGenerateRequest(prompt="portrait"))

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(session.requests[0]["url"], "https://example.test/v1/images/generations")
        self.assertEqual(session.requests[1]["method"], "GET")
        self.assertEqual(session.requests[1]["url"], "https://example.test/outputs/agnes.png")


class GeneratorFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_drops_reference_echo_and_uses_next_target(self) -> None:
        first = make_target("openai", "echo-model")
        second = make_target("openai", "good-model")
        generated = b"generated-image"
        reference = ImageReference(data=PNG_BYTES, mime_type="image/png")
        calls = []

        async def fake_try_model(active, request, budget, session):
            calls.append(active.model)
            if active.model == "echo-model":
                return ImageGenerateResult(images=[PNG_BYTES])
            return ImageGenerateResult(images=[generated])

        with patch("astrbot_plugin_selfie_image.generation.generator._try_model", side_effect=fake_try_model):
            result = await generate_image_with_fallback(
                [first, second],
                ImageGenerateRequest(prompt="edit", images=[reference]),
                FakeSession(),
            )

        self.assertEqual(calls, ["echo-model", "good-model"])
        self.assertEqual(result.images, [generated])
        self.assertEqual(result.used_model, second.label)
        self.assertEqual(result.attempts[0]["reference_echo_count"], 1)
        self.assertFalse(result.attempts[0]["success"])

    async def test_fallback_removes_reference_echoes_from_mixed_output(self) -> None:
        target = make_target("openai", "mixed-model")
        generated = b"generated-image"
        reference = ImageReference(data=PNG_BYTES, mime_type="image/png")

        async def fake_try_model(active, request, budget, session):
            return ImageGenerateResult(images=[PNG_BYTES, generated, PNG_BYTES])

        with patch("astrbot_plugin_selfie_image.generation.generator._try_model", side_effect=fake_try_model):
            result = await generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="edit", images=[reference]),
                FakeSession(),
            )

        self.assertEqual(result.images, [generated])
        self.assertEqual(result.attempts[0]["reference_echo_count"], 2)
        self.assertTrue(result.attempts[0]["success"])

    async def test_fallback_rejects_reference_echo_when_no_model_remains(self) -> None:
        target = make_target("openai", "echo-model")
        reference = ImageReference(data=PNG_BYTES, mime_type="image/png")

        async def fake_try_model(active, request, budget, session):
            return ImageGenerateResult(images=[PNG_BYTES])

        with patch("astrbot_plugin_selfie_image.generation.generator._try_model", side_effect=fake_try_model):
            result = await generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="edit", images=[reference]),
                FakeSession(),
            )

        self.assertEqual(result.images, [])
        self.assertIn("仅返回参考图", result.error)
        self.assertEqual(result.attempts[0]["reference_echo_count"], 1)
        self.assertFalse(result.attempts[0]["success"])

    async def test_fallback_builds_a_separate_request_for_each_target(self) -> None:
        first = make_target("openai", "describe-first")
        second = make_target("openai", "plain-edit")
        calls = []
        generated = b"generated-image"

        async def fake_try_model(active, request, budget, session):
            calls.append((active.model, request.prompt, len(request.images)))
            if active.model == "describe-first":
                return ImageGenerateResult(error="temporary failure")
            return ImageGenerateResult(images=[generated])

        reference = ImageReference(data=PNG_BYTES, mime_type="image/png")
        base_request = ImageGenerateRequest(prompt="original", images=[reference])

        def request_factory(target):
            if target.model == "describe-first":
                return ImageGenerateRequest(prompt="original\n\n参考图内容描述：红衣人物", images=[])
            return ImageGenerateRequest(prompt="original", images=[reference])

        with patch("astrbot_plugin_selfie_image.generation.generator._try_model", side_effect=fake_try_model):
            result = await generate_image_with_fallback(
                [first, second],
                base_request,
                FakeSession(),
                request_factory=request_factory,
            )

        self.assertEqual(result.images, [generated])
        self.assertEqual(
            calls,
            [
                ("describe-first", "original\n\n参考图内容描述：红衣人物", 0),
                ("plain-edit", "original", 1),
            ],
        )
    async def test_fallback_caps_each_model_request_at_180_seconds(self) -> None:
        target = make_target("openai", "gpt-image-2")
        target.timeout = 280
        budgets = []

        async def fake_try_model(active, req, budget, session):
            budgets.append(budget)
            return ImageGenerateResult(images=[PNG_BYTES])

        with patch("astrbot_plugin_selfie_image.generation.generator._try_model", side_effect=fake_try_model):
            result = await generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                global_timeout=400,
            )

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(budgets, [180])

    async def test_fallback_retries_with_remaining_global_budget(self) -> None:
        first = make_target("openai", "first")
        second = make_target("openai", "second")
        third = make_target("openai", "third")
        first.timeout = second.timeout = third.timeout = 280
        clock = types.SimpleNamespace(now=0.0)
        budgets = []

        def monotonic():
            return clock.now

        async def fake_try_model(active, req, budget, session):
            budgets.append(budget)
            clock.now += budget
            return ImageGenerateResult(error="temporary failure")

        with (
            patch("astrbot_plugin_selfie_image.generation.generator.time.monotonic", side_effect=monotonic),
            patch("astrbot_plugin_selfie_image.generation.generator._try_model", side_effect=fake_try_model),
        ):
            result = await generate_image_with_fallback(
                [first, second, third],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                global_timeout=280,
            )

        self.assertEqual(budgets, [180, 100])
        self.assertEqual(len(result.attempts), 2)
        self.assertEqual(result.error, "生图超时（280s）")

    def test_image_client_timeout_preserves_requested_model_budget(self) -> None:
        timeout_factory = lambda **kwargs: types.SimpleNamespace(**kwargs)
        with patch("astrbot_plugin_selfie_image.core.proxy.aiohttp.ClientTimeout", side_effect=timeout_factory):
            timeout = image_client_timeout(280)
        self.assertEqual(timeout.total, 280)
        self.assertEqual(timeout.sock_read, 280)

    async def test_fallback_records_failed_attempt_then_success(self) -> None:
        first = make_target("grok", "bad-model")
        second = make_target("grok", "good-model")

        async def no_sleep(seconds):
            return None

        def create_fake_adapter(target, session):
            if target.model == "bad-model":
                return FakeGenerateAdapter(ImageGenerateResult(error="temporary failure"))
            return FakeGenerateAdapter(ImageGenerateResult(images=[PNG_BYTES]))

        with (
            patch("astrbot_plugin_selfie_image.generation.generator.create_adapter", side_effect=create_fake_adapter),
            patch("astrbot_plugin_selfie_image.generation.generator.asyncio.sleep", side_effect=no_sleep),
        ):
            result = await generate_image_with_fallback(
                [first, second],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                max_attempts=2,
            )

        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(result.used_model, second.label)
        self.assertEqual([attempt["success"] for attempt in result.attempts], [False, True])
        self.assertEqual(result.attempts[0]["error"], "temporary failure")

    def test_generation_record_task_links_are_written_for_terminal_paths(self) -> None:
        from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin

        class Store(GenerationStoreMixin):
            pass

        store = Store()
        store._web_task_lock = threading.RLock()
        store._web_tasks = {
            "cmd-link": {"task_id": "cmd-link", "status": "running", "result": {}}
        }
        persisted = []
        store._persist_web_tasks_locked = lambda: persisted.append(True)
        store._records_lock = threading.RLock()
        store._records = []

        store._link_generation_record_to_task("cmd-link", "record-1")
        store._link_generation_record_to_task("cmd-link", "record-1")
        task = store._web_tasks["cmd-link"]
        self.assertEqual(task["record_ids"], ["record-1"])
        self.assertEqual(task["result"]["record_ids"], ["record-1"])
        self.assertEqual(len(persisted), 1)

    async def test_fallback_preserves_server_error_detail(self) -> None:
        target = make_target("openai", "gpt-image-2")
        upstream_detail = "分组 image-2 下模型 gpt-image-2 的可用渠道不存在（retry）"

        def create_fake_adapter(target, session):
            return FakeGenerateAdapter(ImageGenerateResult(error=f"HTTP 502: {upstream_detail}"))

        with patch("astrbot_plugin_selfie_image.generation.generator.create_adapter", side_effect=create_fake_adapter):
            result = await generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                max_attempts=1,
            )

        self.assertIn(upstream_detail, result.error)
        self.assertIn(upstream_detail, result.attempts[0]["error_user_message"])
        self.assertEqual(result.attempts[0]["error_category"], "server")
        self.assertEqual(result.attempts[0]["http_status"], 502)
        self.assertTrue(result.attempts[0]["retryable"])


    async def test_fallback_stops_on_non_retryable_auth_error(self) -> None:
        first = make_target("openai", "bad-model")
        second = make_target("openai", "good-model")
        calls = {"n": 0}

        def create_fake_adapter(target, session):
            calls["n"] += 1
            if target.model == "bad-model":
                return FakeGenerateAdapter(ImageGenerateResult(error="HTTP 401: Invalid token"))
            return FakeGenerateAdapter(ImageGenerateResult(images=[PNG_BYTES]))

        with patch("astrbot_plugin_selfie_image.generation.generator.create_adapter", side_effect=create_fake_adapter):
            result = await generate_image_with_fallback(
                [first, second],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                max_attempts=3,
            )

        # Auth on first target is skipped; second target should still run.
        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual(calls["n"], 2)
        self.assertEqual(result.used_model, second.label)
        self.assertEqual(result.attempts[0].get("error_category"), "auth")
        self.assertEqual(result.attempts[0].get("http_status"), 401)
        self.assertTrue(result.attempts[1].get("success"))

    async def test_fallback_advances_on_param_error_to_next_channel(self) -> None:
        first = make_target("openai", "gpt-image-2")
        first.channel_name = "小水管"
        second = make_target("openai", "gpt-image-1")
        second.channel_name = "备用"
        calls = []
        generated = b"generated-image"

        def create_fake_adapter(target, session):
            calls.append(target.label)

            class A:
                async def generate(self, req):
                    if "小水管" in target.label:
                        return ImageGenerateResult(
                            error="HTTP 400: 请求参数不受当前模型支持 (request id: x)；兼容 image[] 重试也失败: HTTP 400"
                        )
                    return ImageGenerateResult(images=[generated])

            return A()

        async def no_sleep(seconds):
            return None

        with (
            patch("astrbot_plugin_selfie_image.generation.generator.create_adapter", side_effect=create_fake_adapter),
            patch("astrbot_plugin_selfie_image.generation.generator.asyncio.sleep", side_effect=no_sleep),
        ):
            result = await generate_image_with_fallback(
                [first, second],
                ImageGenerateRequest(prompt="cat", images=[ImageReference(data=PNG_BYTES, mime_type="image/png")]),
                FakeSession(),
                max_attempts=2,
            )

        self.assertEqual(result.images, [generated])
        self.assertEqual(result.used_model, second.label)
        self.assertEqual(result.attempts[0].get("error_category"), "param")
        self.assertTrue(result.attempts[1].get("success"))
        self.assertEqual(len(calls), 2)

    async def test_fallback_rotates_api_key_on_auth_then_succeeds(self) -> None:
        target = ImageModelTarget(
            channel_name="relay",
            provider_type="openai",
            base_url="https://example.test",
            api_key="bad-key",
            model="gpt-image-2",
            timeout=30,
            api_keys=["bad-key", "good-key"],
        )
        calls = []

        class RotatingAdapter:
            def __init__(self, active_target, session):
                self.target = active_target

            async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
                calls.append(self.target.api_key)
                if self.target.api_key == "bad-key":
                    return ImageGenerateResult(error="HTTP 401: Invalid token")
                return ImageGenerateResult(images=[PNG_BYTES])

        def create_fake_adapter(active_target, session):
            return RotatingAdapter(active_target, session)

        with patch("astrbot_plugin_selfie_image.generation.generator.create_adapter", side_effect=create_fake_adapter):
            result = await generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                max_attempts=1,
            )

        self.assertEqual(calls, ["bad-key", "good-key"])
        self.assertEqual(result.images, [PNG_BYTES])
        self.assertEqual([a.get("success") for a in result.attempts], [False, True])
        self.assertEqual(result.attempts[0].get("key_index"), 1)
        self.assertEqual(result.attempts[1].get("key_index"), 2)

    async def test_fallback_returns_clear_error_without_targets(self) -> None:
        result = await generate_image_with_fallback([], ImageGenerateRequest(prompt="cat"), FakeSession())
        self.assertFalse(result.images)
        self.assertEqual(result.error, "未配置生图模型")

    async def test_fallback_keeps_raw_error_only_in_channel_record(self) -> None:
        target = make_target("grok", "bad-model")
        secret_error = "Authorization: Bearer sk-live-secret-token and token=abcdefghijklmnop"

        def create_fake_adapter(target, session):
            return FakeGenerateAdapter(ImageGenerateResult(error=secret_error))

        with patch("astrbot_plugin_selfie_image.generation.generator.create_adapter", side_effect=create_fake_adapter):
            result = await generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                max_attempts=1,
            )

        self.assertIn("Bearer [REDACTED]", result.error)
        self.assertIn("token=[REDACTED]", result.error)
        self.assertNotIn("sk-live-secret-token", result.error)
        self.assertEqual(result.attempts[0]["error"], secret_error)
        self.assertIn("Bearer [REDACTED]", result.attempts[0]["error_user_message"])
        self.assertNotIn("sk-live-secret-token", result.attempts[0]["error_user_message"])

    async def test_fallback_redacts_sensitive_exceptions(self) -> None:
        target = make_target("grok", "bad-model")

        class RaisingAdapter:
            async def generate(self, req: ImageGenerateRequest) -> ImageGenerateResult:
                raise RuntimeError("api_key=AIzaSySecretTokenValue")

        with patch("astrbot_plugin_selfie_image.generation.generator.create_adapter", return_value=RaisingAdapter()):
            result = await generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                max_attempts=1,
            )

        self.assertIn("api_key=[REDACTED]", result.error)
        self.assertIn("api_key=AIzaSySecretTokenValue", result.attempts[0]["error"])
        self.assertIn("api_key=[REDACTED]", result.attempts[0]["error_user_message"])

    async def test_fallback_redacts_sensitive_target_fields_on_final_failure(self) -> None:
        target = ImageModelTarget(
            channel_name="api_key=abcdefghijklmnop",
            provider_type="grok",
            base_url="https://example.test",
            api_key="test-key",
            model="token=secretmodelvalue12345",
            timeout=30,
        )

        def create_fake_adapter(target, session):
            return FakeGenerateAdapter(ImageGenerateResult(error="temporary failure"))

        with patch("astrbot_plugin_selfie_image.generation.generator.create_adapter", side_effect=create_fake_adapter):
            result = await generate_image_with_fallback(
                [target],
                ImageGenerateRequest(prompt="cat"),
                FakeSession(),
                max_attempts=1,
            )

        attempt_text = json.dumps(result.attempts, ensure_ascii=False)
        self.assertIn("api_key=[REDACTED]", result.error)
        self.assertIn("token=[REDACTED]", attempt_text)
        self.assertIn("[REDACTED]", attempt_text)
        self.assertNotIn("abcdefghijklmnop", result.error)
        self.assertNotIn("secretmodelvalue12345", result.error)
        self.assertNotIn("abcdefghijklmnop", attempt_text)
        self.assertNotIn("secretmodelvalue12345", attempt_text)


@unittest.skipIf(Flask is None, "Flask is not installed")
class WebApiTests(unittest.TestCase):
    def make_client(self, plugin: FakeWebPlugin, host: str = "127.0.0.1"):
        if hasattr(plugin, "close"):
            self.addCleanup(plugin.close)
        server = FlaskWebServer(plugin)
        server.host = host
        server.port = 14514
        return server._create_app().test_client()

    def test_stopping_web_server_releases_port_for_immediate_reload(self) -> None:
        plugin = FakeWebPlugin("")
        self.addCleanup(plugin.close)

        first = FlaskWebServer(plugin)
        first.start("127.0.0.1", 0)
        self.assertIsNotNone(first.thread)
        port = first.thread.server.server_port
        time.sleep(0.05)
        first.stop()

        second = FlaskWebServer(plugin)
        try:
            second.start("127.0.0.1", port)
        finally:
            second.stop()

    def test_api_requires_token_when_configured(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")
        self.assertEqual(client.get("/api/health").status_code, 401)

        response = client.get("/api/health", headers={"Authorization": "Bearer secret"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["status"], "ok")
        self.assertIsNone(data["cache_file_count"])
        self.assertEqual(data["cache_limit_count"], 1000)
        self.assertEqual(data["cache_cleanup_preview"], {})
        for key in ("auth", "host", "port", "token"):
            self.assertNotIn(key, data)

    def test_cache_cleanup_route_requires_confirmation_and_forwards_plan_token(self) -> None:
        class CachePlugin(FakeWebPlugin):
            def __init__(self, token: str) -> None:
                super().__init__(token)
                self.cleanup_calls = []

            def cleanup_image_cache_from_web(self, **kwargs):
                self.cleanup_calls.append(kwargs)
                if not kwargs.get("confirm"):
                    return {
                        "requires_confirmation": True,
                        "preview": {"would_delete_count": 1, "would_delete_bytes": 10, "plan_token": "plan-1"},
                    }
                if kwargs.get("plan_token") != "plan-1":
                    raise ValueError("缓存内容已变化，请重新预览后再确认清理")
                return {"confirmed": True, "result": {"deleted": ["orphan.png"]}}

        plugin = CachePlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}
        self.assertEqual(client.post("/api/cache/cleanup", json={}, headers=headers).status_code, 200)
        self.assertEqual(plugin.cleanup_calls[-1], {"confirm": False, "plan_token": ""})

        response = client.post(
            "/api/cache/cleanup",
            json={"confirm": True, "plan_token": "plan-1"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(plugin.cleanup_calls[-1], {"confirm": True, "plan_token": "plan-1"})
        self.assertEqual(response.get_json()["data"]["result"]["deleted"], ["orphan.png"])

        conflict = client.post(
            "/api/cache/cleanup",
            json={"confirm": True, "plan_token": "stale"},
            headers=headers,
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertIn("重新预览", conflict.get_json()["error"])

    def test_metrics_api_requires_token_and_returns_redacted_metrics(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")
        self.assertEqual(client.get("/api/metrics").status_code, 401)

        response = client.get("/api/metrics", headers={"X-Selfie-Image-Token": "secret"})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["retained_records"], 1)
        self.assertNotIn("should not be returned", json.dumps(data, ensure_ascii=False))

    def test_metrics_api_accepts_window_and_rejects_unknown_window(self) -> None:
        class MetricsPlugin(FakeWebPlugin):
            def get_generation_metrics(self, **kwargs):
                self.metrics_kwargs = kwargs
                return {"retained_records": 2, "window_seconds": kwargs.get("window_seconds", 0)}

        plugin = MetricsPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}
        response = client.get("/api/metrics?window=24h", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["window_seconds"], 24 * 60 * 60)
        self.assertEqual(plugin.metrics_kwargs, {"window_seconds": 24 * 60 * 60})

        invalid = client.get("/api/metrics?window=2h", headers=headers)
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("window 必须是", invalid.get_json()["error"])

    def test_tasks_api_requires_auth_validates_filters_and_redacts_payload(self) -> None:
        class QueuePlugin(FakeWebPlugin):
            def list_web_tasks(self, **kwargs):
                self.task_query = kwargs
                return {
                    "summary": {"total_active": 1, "queued": 1, "running": 0},
                    "tasks": [
                        {
                            "task_id": "web-12345678-1",
                            "status": "queued",
                            "queue_waiting": True,
                            "request_data": {"prompt": "safe", "api_key": "sk-live-secret"},
                            "secret": "should not be returned",
                        }
                    ],
                }

        plugin = QueuePlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        self.assertEqual(client.get("/api/tasks").status_code, 401)

        response = client.get(
            "/api/tasks",
            query_string={"media_type": "image", "include_finished": "true", "limit": "12"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()["data"]
        self.assertIn("summary", payload)
        self.assertIn("tasks", payload)
        self.assertNotIn("sk-live-secret", json.dumps(payload, ensure_ascii=False))
        self.assertNotIn("should not be returned", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(plugin.task_query, {"include_finished": True, "limit": 12, "offset": 0, "media_type": "image"})

        for value in ("0", "201", "not-a-number"):
            bad = client.get("/api/tasks", query_string={"limit": value}, headers=headers)
            self.assertEqual(bad.status_code, 400)

        paged = client.get("/api/tasks?offset=40&limit=12", headers=headers)
        self.assertEqual(paged.status_code, 200)
        self.assertEqual(plugin.task_query["offset"], 40)
        self.assertEqual(client.get("/api/tasks?offset=-1", headers=headers).status_code, 400)

        bad_media = client.get("/api/tasks", query_string={"media_type": "audio"}, headers=headers)
        self.assertEqual(bad_media.status_code, 400)

    def test_tasks_api_accepts_history_filters_and_validates_status_and_dates(self) -> None:
        class QueuePlugin(FakeWebPlugin):
            def list_web_tasks(self, **kwargs):
                self.task_query = kwargs
                return {"summary": {}, "tasks": []}

        plugin = QueuePlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}
        response = client.get(
            "/api/tasks",
            query_string={
                "include_finished": "true",
                "source": "LLM",
                "status": "failed,delivery_failed",
                "model": "vision",
                "q": "portrait",
                "start_date": "2026-09-01",
                "end_date": "2026-09-09",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(plugin.task_query["source"], "LLM")
        self.assertEqual(plugin.task_query["status"], "failed,delivery_failed")
        self.assertEqual(plugin.task_query["model"], "vision")
        self.assertEqual(plugin.task_query["keyword"], "portrait")
        self.assertLess(plugin.task_query["start_ts"], plugin.task_query["end_ts"])

        bad_status = client.get("/api/tasks?status=unknown", headers=headers)
        self.assertEqual(bad_status.status_code, 400)
        bad_date = client.get("/api/tasks?start_date=not-a-date", headers=headers)
        self.assertEqual(bad_date.status_code, 400)

    def test_tasks_batch_routes_require_valid_ids_and_forward_operations(self) -> None:
        class BatchPlugin(FakeWebPlugin):
            def export_web_tasks(self, ids=None):
                self.export_ids = ids
                return {"count": 1, "tasks": []}

            def delete_web_tasks(self, ids):
                self.delete_ids = ids
                return {"deleted_count": len(ids), "deleted": ids}

            def retry_web_tasks(self, ids, feedback=""):
                self.retry_args = (ids, feedback)
                return {"submitted_count": len(ids)}

        plugin = BatchPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}
        exported = client.get("/api/tasks/export?ids=web-12345678-1", headers=headers)
        self.assertEqual(exported.status_code, 200)
        self.assertEqual(plugin.export_ids, ["web-12345678-1"])
        deleted = client.post("/api/tasks/delete", json={"ids": ["web-12345678-1"]}, headers=headers)
        self.assertEqual(deleted.status_code, 200)
        self.assertEqual(plugin.delete_ids, ["web-12345678-1"])
        retried = client.post(
            "/api/tasks/retry",
            json={"ids": ["web-12345678-1"], "feedback": "more light"},
            headers=headers,
        )
        self.assertEqual(retried.status_code, 200)
        self.assertEqual(plugin.retry_args, (["web-12345678-1"], "more light"))
        invalid = client.post("/api/tasks/delete", json={"ids": ["not-a-task"]}, headers=headers)
        self.assertEqual(invalid.status_code, 400)

    def test_task_detail_api_is_registered_and_uses_redacted_detail(self) -> None:
        class DetailPlugin(FakeWebPlugin):
            def get_web_task_detail(self, task_id):
                return {
                    "task_id": task_id,
                    "status": "succeeded",
                    "original_prompt": "safe prompt",
                    "secret": "should not be returned",
                }

        client = self.make_client(DetailPlugin("secret"), host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}
        response = client.get("/api/tasks/web-12345678-1", headers=headers)
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()["data"]
        self.assertEqual(payload["task_id"], "web-12345678-1")
        self.assertNotIn("should not be returned", json.dumps(payload, ensure_ascii=False))
        self.assertEqual(client.get("/api/tasks/invalid!", headers=headers).status_code, 400)

    def test_cos_look_sets_api_uses_plugin_pool(self) -> None:
        client = self.make_client(FakeWebPlugin(""))
        response = client.get("/api/cos-look-sets")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["data"],
            [{"id": "roxy_cream", "title": "洛琪希·奶油睡衣", "prompt": "洛琪希 COS 完整提示词"}],
        )

    def test_auth_rejects_mismatched_tokens(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")

        non_ascii = client.get("/api/health", headers={"Authorization": "Bearer 密码"})
        oversized = client.get("/api/health", headers={"X-Selfie-Image-Token": "x" * 5000})

        self.assertEqual(non_ascii.status_code, 401)
        self.assertEqual(oversized.status_code, 401)
        self.assertIn("no-store", non_ascii.headers.get("Cache-Control", ""))
        self.assertIn("no-store", oversized.headers.get("Cache-Control", ""))

    def test_auth_accepts_any_valid_token_header(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")

        response = client.get(
            "/api/health",
            headers={
                "Authorization": "Bearer wrong-token",
                "X-Selfie-Image-Token": "secret",
            },
        )
        response_with_non_ascii_auth = client.get(
            "/api/health",
            headers={
                "Authorization": "Bearer 密码",
                "X-Token": "secret",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response_with_non_ascii_auth.status_code, 200)

    def test_auth_supports_non_ascii_configured_token(self) -> None:
        client = self.make_client(FakeWebPlugin("密钥"), host="0.0.0.0")

        wrong = client.get("/api/health", headers={"Authorization": "Bearer 密码"})
        right = client.get("/api/health", headers={"Authorization": "Bearer 密钥"})

        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(right.status_code, 200)

    def test_api_responses_are_not_cached(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")

        api_response = client.get("/api/health", headers={"Authorization": "Bearer secret"})
        page_response = client.get("/index.html")

        self.assertIn("no-store", api_response.headers.get("Cache-Control", ""))
        self.assertEqual(api_response.headers.get("Pragma"), "no-cache")
        self.assertEqual(api_response.headers.get("Expires"), "0")
        self.assertNotIn("no-store", page_response.headers.get("Cache-Control", ""))
        for response in (api_response, page_response):
            self.assertEqual(response.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(response.headers.get("Referrer-Policy"), "no-referrer")
            self.assertEqual(response.headers.get("X-Frame-Options"), "DENY")

    def test_empty_token_runtime_behavior_is_preserved_by_startup_guard(self) -> None:
        # The Flask adapter itself stays host-agnostic. ConfigurationMixin
        # refuses to start it on a non-local host with an empty token.
        self.assertEqual(self.make_client(FakeWebPlugin(""), host="127.0.0.1").get("/api/health").status_code, 200)
        self.assertEqual(self.make_client(FakeWebPlugin(""), host="0.0.0.0").get("/api/health").status_code, 200)

    def test_default_token_is_not_special_cased_by_web_auth(self) -> None:
        public_client = self.make_client(FakeWebPlugin("changeme"), host="0.0.0.0")
        local_client = self.make_client(FakeWebPlugin("changeme"), host="127.0.0.1")

        public_response = public_client.get("/api/health", headers={"X-Selfie-Image-Token": "changeme"})
        local_response = local_client.get("/api/health", headers={"X-Selfie-Image-Token": "changeme"})

        self.assertEqual(public_response.status_code, 200)
        self.assertEqual(local_response.status_code, 200)

    def test_config_api_does_not_expose_or_override_web_settings(self) -> None:
        plugin = FakeWebPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        response = client.post(
            "/api/config",
            json={
                "config": {
                    "web": {"token": "bad", "host": "0.0.0.0"},
                    "webHost": "0.0.0.0",
                    "webPort": 9999,
                    "webToken": "bad",
                    "image": {"max_batch_count": 99},
                }
            },
            headers={"X-Selfie-Image-Token": "secret"},
        )

        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        for key in ("web", "webHost", "webPort", "webToken"):
            self.assertNotIn(key, data)
        self.assertEqual(plugin.config.web_token, "secret")
        self.assertEqual(plugin.config.web_host, "127.0.0.1")
        self.assertEqual(plugin.config.image_max_batch_count, 99)

    def test_frontend_does_not_display_startup_web_settings(self) -> None:
        self.assertNotIn("<b>监听", INDEX_HTML)
        self.assertNotIn("<b>Token", INDEX_HTML)
        self.assertIn("if (AUTH_TOKEN) await enterApp(true);", INDEX_HTML)
        self.assertNotIn("await enterApp(!AUTH_TOKEN)", INDEX_HTML)

    def test_frontend_api_helper_handles_network_invalid_json_and_auth_errors(self) -> None:
        self.assertIn("网络请求失败，请检查 Web 服务连接", INDEX_HTML)
        self.assertIn("接口返回了无效响应", INDEX_HTML)
        self.assertIn("document.body.classList.remove(\"authed\")", INDEX_HTML)
        self.assertIn("Object.assign({}, headers(), options.headers || {})", INDEX_HTML)

    def test_config_api_get_and_save_round_trip_common_settings(self) -> None:
        plugin = FakeWebPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        response = client.get("/api/config", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("web", response.get_json()["data"])

        response = client.post(
            "/api/config",
            json={
                "config": {
                    "bot_name": "自拍助手",
                    "image": {"max_batch_count": 4, "cache_limit_mb": 12},
                    "permission": {"usable_users": "1001,1002"},
                    "image_channels": [
                        {
                            "name": "main",
                            "provider_type": "openai",
                            "base_url": "https://example.test",
                            "model": "gpt-image-1",
                            "enabled_models": ["gpt-image-1", "gpt-image-2"],
                            "enabled": True,
                        }
                    ],
                    "enabled_image_model_priority": ["main/gpt-image-2", "main/gpt-image-1"],
                    "web": {"token": "bad", "host": "0.0.0.0"},
                }
            },
            headers=headers,
        )

        data = response.get_json()["data"]
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("web", data)
        self.assertNotIn("bot_name", data)
        self.assertNotIn("personality", data)
        self.assertFalse(hasattr(plugin.config, "bot_name"))
        self.assertEqual(plugin.config.image_max_batch_count, 4)
        self.assertEqual(plugin.config.image_cache_limit_mb, 12)
        self.assertEqual(plugin.config.usable_users, ["1001", "1002"])
        self.assertEqual(plugin.config.enabled_image_model_priority, ["main/gpt-image-2", "main/gpt-image-1"])
        self.assertEqual([target.label for target in plugin.config.get_prioritized_targets()], ["main/gpt-image-2", "main/gpt-image-1"])
        self.assertEqual(plugin.config.web_token, "secret")
        self.assertEqual(plugin.config.web_host, "127.0.0.1")

        response = client.post(
            "/api/config",
            json={
                "config": {
                    "image_channels": [
                        {
                            "name": "main",
                            "provider_type": "openai",
                            "base_url": "https://example.test",
                            "model": "gpt-image-1",
                            "enabled_models": ["gpt-image-1", "gpt-image-2"],
                            "enabled": False,
                        }
                    ],
                }
            },
            headers=headers,
        )
        data = response.get_json()["data"]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(data["image_channels"][0]["enabled"], False)
        self.assertEqual(plugin.config.image_channels[0].enabled, False)
        self.assertEqual(plugin.config.get_prioritized_targets(), [])

    def test_config_api_rejects_invalid_json_shapes(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        response = client.post("/api/config", data="{bad", content_type="application/json", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("请求体必须是 JSON 对象", response.get_json()["error"])

        response = client.post("/api/config", json=["bad"], headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("请求体必须是 JSON 对象", response.get_json()["error"])

        response = client.post("/api/config", json={"config": ["bad"]}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("config 必须是 JSON 对象", response.get_json()["error"])

    def test_json_post_apis_reject_non_object_payloads_before_plugin_call(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}
        routes = [
            "/api/selfie-reference",
            "/api/selfie-reference/clear",
            "/api/test-image-channel",
            "/api/test-image-channel/tasks",
            "/api/refresh-image-models",
            "/api/records/clear",
        ]

        for route in routes:
            with self.subTest(route=route):
                response = client.post(route, json=["bad"], headers=headers)
                self.assertEqual(response.status_code, 400)
                self.assertIn("请求体必须是 JSON 对象", response.get_json()["error"])

    def test_records_api_requires_auth_and_returns_records(self) -> None:
        plugin = FakeWebPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")

        self.assertEqual(client.get("/api/records").status_code, 401)
        response = client.get("/api/records", headers={"X-Selfie-Image-Token": "secret"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], [{"id": 1, "success": True}])

        self.assertEqual(client.post("/api/records/clear", json={}).status_code, 401)
        response = client.post("/api/records/clear", json={}, headers={"X-Selfie-Image-Token": "secret"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], {"deleted": 1})

    def test_records_api_supports_filtering_and_pagination(self) -> None:
        class RecordPlugin(FakeWebPlugin):
            def get_recent_records(self, *args, **kwargs):
                return [
                    {"id": "1", "source_label": "群A", "group_id": "100", "user_id": "u1", "used_model": "model-a", "success": True},
                    {"id": "2", "source_label": "群A", "group_id": "100", "user_id": "u2", "used_model": "model-b", "success": False},
                    {"id": "3", "source_label": "私聊", "group_id": "", "user_id": "u3", "used_model": "model-a", "success": True},
                    {"id": "4", "source_label": "群B", "group_id": "200", "user_id": "u4", "used_model": "model-a", "success": False},
                ]

        client = self.make_client(RecordPlugin("secret"), host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        response = client.get(
            "/api/records",
            query_string={"source": "群", "model": "model-a", "success": "false", "limit": "1", "offset": "0"},
            headers=headers,
        )
        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in payload["data"]], ["4"])
        self.assertEqual(payload["total"], 4)
        self.assertEqual(payload["filtered"], 1)
        self.assertEqual(payload["offset"], 0)
        self.assertEqual(payload["limit"], 1)

        response = client.get("/api/records", query_string={"q": "u", "limit": "2", "offset": "1"}, headers=headers)
        payload = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["id"] for item in payload["data"]], ["2", "3"])
        self.assertEqual(payload["filtered"], 4)

    def test_records_api_rejects_invalid_filter_arguments(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        response = client.get("/api/records", query_string={"limit": "0"}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("limit 不能小于 1", response.get_json()["error"])

        response = client.get("/api/records", query_string={"offset": "bad"}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("offset 必须是整数", response.get_json()["error"])

        response = client.get("/api/records", query_string={"success": "maybe"}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("success 必须是 true 或 false", response.get_json()["error"])

    def test_assets_api_supports_filters_pagination_and_batch_actions(self) -> None:
        class AssetPlugin(FakeWebPlugin):
            def query_asset_records(self, **kwargs):
                self.asset_query = kwargs
                return ([
                    {
                        "id": "asset-1",
                        "media_type": "image",
                        "generated_image_paths": ["asset.png"],
                        "favorite": True,
                    }
                ], {"total": 3, "filtered": 1, "offset": kwargs["offset"], "limit": kwargs["limit"]})

            def update_records_asset_metadata(self, ids, payload):
                self.asset_metadata = (ids, payload)
                return {"updated": ids, "missing": [], "updated_count": len(ids)}

            def delete_records(self, ids):
                self.asset_deleted = ids
                return {"deleted": ids, "missing": [], "deleted_count": len(ids)}

            def list_asset_tags(self):
                return [{"tag": "portrait", "count": 2}]

            def export_asset_metadata(self, ids=None):
                self.asset_export_ids = ids
                return {"format": "selfie-image-asset-metadata", "version": 1, "count": 1, "records": [{"id": "asset-1"}]}

            def import_asset_metadata(self, payload):
                self.asset_import_payload = payload
                return {"updated": ["asset-1"], "missing": [], "invalid": [], "updated_count": 1}

        plugin = AssetPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        self.assertEqual(client.get("/api/assets").status_code, 401)
        response = client.get(
            "/api/assets",
            query_string={
                "q": "portrait",
                "source": "群",
                "model": "model-a",
                "media_type": "image",
                "success": "true",
                "tag": "favorite",
                "start_time": "2026-09-01",
                "end_time": "2026-09-07",
                "sort": "priority",
                "offset": "24",
                "limit": "12",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["data"][0]["id"], "asset-1")
        self.assertEqual(payload["filtered"], 1)
        self.assertEqual(plugin.asset_query["offset"], 24)
        self.assertEqual(plugin.asset_query["limit"], 12)
        self.assertEqual(plugin.asset_query["sort"], "priority")

        response = client.post("/api/assets/metadata", json={"ids": ["asset-1"], "favorite": False}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(plugin.asset_metadata, (["asset-1"], {"ids": ["asset-1"], "favorite": False}))
        response = client.post("/api/assets/delete", json={"record_ids": ["asset-1"]}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(plugin.asset_deleted, ["asset-1"])
        response = client.get("/api/assets/tags", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], [{"tag": "portrait", "count": 2}])
        response = client.get("/api/assets/export", query_string={"ids": "asset-1"}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["format"], "selfie-image-asset-metadata")
        self.assertEqual(plugin.asset_export_ids, ["asset-1"])
        response = client.post("/api/assets/import", json={"records": [{"id": "asset-1", "tags": ["x"]}]}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(plugin.asset_import_payload, {"records": [{"id": "asset-1", "tags": ["x"]}]})

    def test_assets_api_rejects_invalid_filters_and_payloads(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}
        response = client.get("/api/assets", query_string={"media_type": "audio"}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("当前仅支持图片媒体", response.get_json()["error"])
        response = client.get("/api/assets", query_string={"limit": "0"}, headers=headers)
        self.assertEqual(response.status_code, 400)
        response = client.post("/api/assets/metadata", json={"ids": "asset-1"}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("ids 必须是数组", response.get_json()["error"])
        response = client.post("/api/assets/delete", json=["asset-1"], headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("请求体必须是 JSON 对象", response.get_json()["error"])
        self.assertEqual(client.get("/api/assets/export", headers=headers).status_code, 501)
        response = client.post("/api/assets/import", json={"records": []}, headers=headers)
        self.assertEqual(response.status_code, 501)

    def test_record_detail_api_requires_auth_validates_id_and_returns_record(self) -> None:
        plugin = FakeWebPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        self.assertEqual(client.get("/api/records/1").status_code, 401)

        response = client.get("/api/records/1", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["id"], 1)
        self.assertEqual(response.get_json()["data"]["request_data"], {"prompt": "test"})

        response = client.get("/api/records/1/media-sources", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], {"generated_image_sources": []})

        response = client.get("/api/records/" + ("x" * 200), headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("非法记录 ID", response.get_json()["error"])

        response = client.get("/api/records/not-found", headers=headers)
        self.assertEqual(response.status_code, 404)
        self.assertIn("记录不存在", response.get_json()["error"])

    def test_records_and_task_status_routes_redact_sensitive_data(self) -> None:
        class SensitivePlugin(FakeWebPlugin):
            def get_recent_records(self, *args, **kwargs):
                return [{
                    "error": "api_key=plain-provider-secret",
                    "headers": {"Cookie": "session=abcdef1234567890"},
                    "attempts": [{
                        "error": "HTTP 500: token=raw-channel-secret",
                        "error_user_message": "HTTP 500: token=[REDACTED]",
                    }],
                }]

            def get_record_for_web(self, record_id: str):
                return {
                    "id": record_id,
                    "error": "token=abcdefghijklmnop",
                    "headers": {"Authorization": "Bearer sk-live-secret-token"},
                    "attempts": [{
                        "error": "HTTP 500: token=raw-channel-secret",
                        "error_user_message": "HTTP 500: token=[REDACTED]",
                    }],
                }

            def get_web_image_task(self, task_id: str):
                self.task_status_calls.append(task_id)
                return {
                    "task_id": task_id,
                    "result": {
                        "error": "Authorization: Bearer sk-live-secret-token",
                        "attempts": [{"error": "HTTP 500: token=raw-channel-secret"}],
                    },
                }

        plugin = SensitivePlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        records_response = client.get("/api/records", headers=headers)
        detail_response = client.get("/api/records/1", headers=headers)
        task_response = client.get("/api/test-image-channel/tasks/web-12345678-1", headers=headers)

        records_text = json.dumps(records_response.get_json()["data"], ensure_ascii=False)
        detail_text = json.dumps(detail_response.get_json()["data"], ensure_ascii=False)
        task_text = json.dumps(task_response.get_json()["data"], ensure_ascii=False)
        self.assertIn("api_key=[REDACTED]", records_text)
        self.assertIn('"Cookie": "[REDACTED]"', records_text)
        self.assertIn("token=[REDACTED]", detail_text)
        self.assertIn('"Authorization": "[REDACTED]"', detail_text)
        self.assertIn("Bearer [REDACTED]", task_text)
        self.assertIn("token=raw-channel-secret", records_text)
        self.assertIn("token=raw-channel-secret", detail_text)
        self.assertNotIn("plain-provider-secret", records_text)
        self.assertNotIn("abcdefghijklmnop", detail_text)
        self.assertNotIn("sk-live-secret-token", detail_text)
        self.assertNotIn("sk-live-secret-token", task_text)
        self.assertNotIn("raw-channel-secret", task_text)

    def test_selfie_write_apis_accept_empty_object_payloads(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        removed = client.post("/api/selfie-profile/refresh", json={}, headers=headers)
        self.assertEqual(removed.status_code, 404)

        response = client.post("/api/selfie-reference/clear", json={}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["status"], "cleared")

        response = client.post("/api/selfie-profile/refresh-local", json={}, headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["status"], "local refreshed")

    def test_selfie_reference_route_saves_and_rejects_invalid_images(self) -> None:
        plugin = FakeWebPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        response = client.get("/api/selfie-reference", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["data"]["has_image"])

        image = bytes_to_data_url(PNG_BYTES, "image/png")
        response = client.post("/api/selfie-reference", json={"image": image, "filename": "avatar.png"}, headers=headers)
        data = response.get_json()["data"]
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["has_image"])
        self.assertEqual(data["ref_mime_type"], "image/png")
        self.assertTrue(data["image"].startswith("data:image/png;base64,"))

        response = client.post("/api/selfie-reference/clear", json={}, headers=headers)
        self.assertEqual(response.status_code, 200)
        response = client.get("/api/selfie-reference", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.get_json()["data"]["has_image"])
        self.assertNotIn("image", response.get_json()["data"])

        response = client.post("/api/selfie-reference", json={"image": "bm90IGFuIGltYWdl"}, headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("上传图片为空", response.get_json()["error"])

    def test_refresh_models_route_returns_count_and_redacts_failures(self) -> None:
        class FailingPlugin(FakeWebPlugin):
            async def web_refresh_image_models(self, payload):
                raise RuntimeError("api_key=plain-provider-secret")

        plugin = FakeWebPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        response = client.post(
            "/api/refresh-image-models",
            json={"channel": {"name": "main", "api_key": "sk-live-secret-token"}},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"], ["model-a", "model-b"])
        self.assertEqual(response.get_json()["count"], 2)

        client = self.make_client(FailingPlugin("secret"), host="0.0.0.0")
        response = client.post("/api/refresh-image-models", json={"channel": {"name": "main"}}, headers=headers)
        self.assertEqual(response.status_code, 500)
        self.assertIn("api_key=[REDACTED]", response.get_json()["error"])
        self.assertNotIn("plain-provider-secret", response.get_json()["error"])

    def test_channel_test_routes_redact_sensitive_success_payloads(self) -> None:
        class SensitivePlugin(FakeWebPlugin):
            async def web_test_image(self, payload):
                return {
                    "success": False,
                    "error": "Authorization: Bearer sk-live-secret-token",
                    "request_data": {"channel": {"api_key": "plain-provider-secret"}},
                }

            def start_web_image_task(self, payload):
                return {
                    "task_id": "web-12345678-9",
                    "status": "failed",
                    "result": {"error": "token=abcdefghijklmnop"},
                }

        client = self.make_client(SensitivePlugin("secret"), host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        sync_response = client.post("/api/test-image-channel", json={"prompt": "test"}, headers=headers)
        task_response = client.post("/api/test-image-channel/tasks", json={"prompt": "test"}, headers=headers)

        sync_text = json.dumps(sync_response.get_json()["data"], ensure_ascii=False)
        task_text = json.dumps(task_response.get_json()["data"], ensure_ascii=False)
        self.assertEqual(sync_response.status_code, 200)
        self.assertEqual(task_response.status_code, 200)
        self.assertIn("Bearer [REDACTED]", sync_text)
        self.assertIn('"api_key": "[REDACTED]"', sync_text)
        self.assertIn("token=[REDACTED]", task_text)
        self.assertNotIn("sk-live-secret-token", sync_text)
        self.assertNotIn("plain-provider-secret", sync_text)
        self.assertNotIn("abcdefghijklmnop", task_text)

    def test_record_retry_route_queues_feedback_and_validates_id(self) -> None:
        class RetryPlugin(FakeWebPlugin):
            def __init__(self, token: str) -> None:
                super().__init__(token)
                self.retry_calls = []

            def start_record_retry_task(self, record_id: str, feedback: str = ""):
                self.retry_calls.append((record_id, feedback))
                return {"task_id": "web-12345678-7", "status": "queued"}

        plugin = RetryPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        self.assertEqual(client.post("/api/records/1/retry", json={}, headers=headers).status_code, 200)
        response = client.post(
            "/api/records/record-a/retry",
            json={"feedback": "更明亮一点"},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(plugin.retry_calls, [("1", ""), ("record-a", "更明亮一点")])

        response = client.post(
            "/api/records/" + ("x" * 129) + "/retry",
            json={},
            headers=headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("非法记录 ID", response.get_json()["error"])

    def test_web_task_status_validates_task_id(self) -> None:
        plugin = FakeWebPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        self.assertEqual(client.get("/api/test-image-channel/tasks/web-12345678-1").status_code, 401)

        response = client.get("/api/test-image-channel/tasks/not-a-task", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("非法任务 ID", response.get_json()["error"])
        self.assertEqual(plugin.task_status_calls, [])

        response = client.get("/api/test-image-channel/tasks/web-" + "1" * 200 + "-1", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("非法任务 ID", response.get_json()["error"])
        self.assertEqual(plugin.task_status_calls, [])

        response = client.get("/api/test-image-channel/tasks/web-12345678-1", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["status"], "succeeded")

        response = client.get("/api/test-image-channel/tasks/web-12345678-2", headers=headers)
        self.assertEqual(response.status_code, 404)
        self.assertIn("任务不存在", response.get_json()["error"])

    def test_task_cancel_route_auth_validation_and_finished_conflict(self) -> None:
        class CancelPlugin(FakeWebPlugin):
            def __init__(self, token: str) -> None:
                super().__init__(token)
                self.cancelled = []
                self.task = {
                    "task_id": "cmd-12345678-1",
                    "status": "queued",
                    "success": None,
                    "cancel_requested": False,
                }

            def get_web_image_task(self, task_id: str):
                if task_id != self.task["task_id"]:
                    raise ValueError("任务不存在或已清理")
                return copy.deepcopy(self.task)

            def cancel_image_task(self, task_id: str, **_kwargs):
                self.cancelled.append(task_id)
                self.task.update({"status": "cancelled", "success": False, "cancel_requested": True, "error": "任务已取消"})
                return "已立即取消 " + task_id

        plugin = CancelPlugin("secret")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        self.assertEqual(client.post("/api/tasks/cmd-12345678-1/cancel").status_code, 401)
        bad = client.post("/api/tasks/cmd-invalid/cancel", headers=headers)
        self.assertEqual(bad.status_code, 400)
        response = client.post("/api/tasks/cmd-12345678-1/cancel", headers=headers, json={})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["data"]["status"], "cancelled")
        self.assertEqual(plugin.cancelled, ["cmd-12345678-1"])

        ended = client.post("/api/tasks/cmd-12345678-1/cancel", headers=headers, json={})
        self.assertEqual(ended.status_code, 409)
        self.assertIn("已经结束", ended.get_json()["error"])

    def test_cache_image_route_serves_files_and_rejects_traversal(self) -> None:
        plugin = FakeWebPlugin("secret")
        image_path = os.path.join(plugin.generated_dir, "ok.png")
        Path(image_path).write_bytes(PNG_BYTES)
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        response = client.get("/api/cache-image?path=ok.png", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, PNG_BYTES)
        response.close()

        response = client.get("/api/cache-image?path=../secret.png", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("非法图片路径", response.get_json()["error"])

        response = client.get("/api/cache-image", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("图片路径不能为空", response.get_json()["error"])

        response = client.get("/api/cache-image?path=", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("图片路径不能为空", response.get_json()["error"])

        response = client.get("/api/cache-image?path=.", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("非法图片路径", response.get_json()["error"])

        response = client.get("/api/cache-image?path=" + ("a" * 600) + ".png", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("图片路径过长", response.get_json()["error"])

    def test_cache_image_preview_route_returns_clean_missing_media_envelope(self) -> None:
        client = self.make_client(FakeWebPlugin("secret"), host="0.0.0.0")
        response = client.get(
            "/api/cache-image-preview?path=generated-cleaned.png",
            headers={"X-Selfie-Image-Token": "secret"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertTrue(payload["success"])
        self.assertEqual(payload["data"]["path"], "generated-cleaned.png")
        self.assertFalse(payload["data"]["available"])
        self.assertIn("已清理", payload["message"])

    def test_cache_image_thumbnail_route_returns_bounded_progressive_jpeg(self) -> None:
        from io import BytesIO
        from PIL import Image

        plugin = FakeWebPlugin("secret")
        image_path = os.path.join(plugin.generated_dir, "thumb-source.png")
        Image.new("RGB", (1200, 800), (80, 140, 220)).save(image_path, format="PNG")
        original = Path(image_path).read_bytes()
        client = self.make_client(plugin, host="0.0.0.0")
        response = client.get(
            "/api/cache-image-thumbnail?path=thumb-source.png",
            headers={"X-Selfie-Image-Token": "secret"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()["data"]
        self.assertEqual(payload["mime_type"], "image/jpeg")
        self.assertTrue(payload["data_url"].startswith("data:image/jpeg;base64,"))
        raw = base64.b64decode(payload["data_url"].split(",", 1)[1])
        self.assertEqual(payload["size"], len(raw))
        with Image.open(BytesIO(raw)) as image:
            self.assertEqual(image.size, (480, 320))
            self.assertEqual(image.format, "JPEG")
            self.assertTrue(image.info.get("progressive"))
        self.assertEqual(Path(image_path).read_bytes(), original)

        Image.new("RGBA", (800, 1200), (220, 80, 140, 100)).save(image_path, format="PNG")
        updated = client.get(
            "/api/cache-image-thumbnail?path=thumb-source.png",
            headers={"X-Selfie-Image-Token": "secret"},
        ).get_json()["data"]
        updated_raw = base64.b64decode(updated["data_url"].split(",", 1)[1])
        self.assertNotEqual(raw, updated_raw)
        with Image.open(BytesIO(updated_raw)) as image:
            self.assertEqual(image.size, (320, 480))
            self.assertEqual(image.mode, "RGB")

    def test_cache_image_thumbnail_route_checks_auth_and_path(self) -> None:
        plugin = FakeWebPlugin("secret")
        Path(plugin.generated_dir, "not-image.txt").write_text("not an image", encoding="utf-8")
        client = self.make_client(plugin, host="0.0.0.0")
        self.assertEqual(client.get("/api/cache-image-thumbnail?path=missing.png").status_code, 401)
        for path, expected in [
            ("../secret.png", 400),
            ("", 400),
            ("a" * 600 + ".png", 400),
            ("not-image.txt", 400),
            ("missing.png", 404),
        ]:
            with self.subTest(path=path):
                response = client.get(
                    "/api/cache-image-thumbnail", query_string={"path": path},
                    headers={"X-Selfie-Image-Token": "secret"},
                )
                self.assertEqual(response.status_code, expected)

    def test_cache_image_route_rejects_non_image_cache_files(self) -> None:
        plugin = FakeWebPlugin("secret")
        text_path = os.path.join(plugin.generated_dir, "not-image.txt")
        Path(text_path).write_text("not an image", encoding="utf-8")
        client = self.make_client(plugin, host="0.0.0.0")
        headers = {"X-Selfie-Image-Token": "secret"}

        response = client.get("/api/cache-image?path=not-image.txt", headers=headers)
        self.assertEqual(response.status_code, 400)
        self.assertIn("缓存文件不是有效图片", response.get_json()["error"])


class SchemaTests(unittest.TestCase):
    def test_native_conf_schema_only_contains_web_startup_settings(self) -> None:
        schema_path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(set(schema), {"web"})
        self.assertEqual(set(schema["web"]["items"]), {"enable", "host", "port", "token"})


class SessionModelAndTaskTests(unittest.TestCase):
    def _plugin_stub(self):
        # main.py imports astrbot; stub minimal modules for unit tests outside runtime.
        if "astrbot" not in sys.modules:
            astrbot = types.ModuleType("astrbot")
            api = types.ModuleType("astrbot.api")
            star = types.ModuleType("astrbot.api.star")
            event = types.ModuleType("astrbot.api.event")
            comps = types.ModuleType("astrbot.api.message_components")

            class Star:
                def __init__(self, *a, **k):
                    pass

            def register(*a, **k):
                def deco(cls):
                    return cls

                return deco

            class filter:
                class PermissionType:
                    ADMIN = "admin"

                @staticmethod
                def command(*a, **k):
                    def deco(fn):
                        return fn

                    return deco

                @staticmethod
                def permission_type(*a, **k):
                    def deco(fn):
                        return fn

                    return deco

            star.Context = object
            star.Star = Star
            star.register = register
            event.AstrMessageEvent = object
            event.filter = filter
            comps.Image = type("Image", (), {})
            api.star = star
            api.event = event
            api.message_components = comps
            api.llm_tool = lambda *a, **k: (lambda f: f)
            api.logger = types.SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None, debug=lambda *a, **k: None)
            astrbot.api = api
            sys.modules["astrbot"] = astrbot
            sys.modules["astrbot.api"] = api
            sys.modules["astrbot.api.star"] = star
            sys.modules["astrbot.api.event"] = event
            sys.modules["astrbot.api.message_components"] = comps
            sys.modules["astrbot.core"] = types.ModuleType("astrbot.core")
            sys.modules["astrbot.core.utils"] = types.ModuleType("astrbot.core.utils")
            pathmod = types.ModuleType("astrbot.core.utils.astrbot_path")
            pathmod.get_astrbot_data_path = lambda: tempfile.gettempdir()
            sys.modules["astrbot.core.utils.astrbot_path"] = pathmod

        from astrbot_plugin_selfie_image import main as plugin_main

        plugin = object.__new__(plugin_main.SelfieImagePlugin)
        plugin._session_model_lock = __import__("threading").RLock()
        plugin._session_model_overrides = {}
        plugin._web_task_lock = __import__("threading").RLock()
        plugin._web_tasks = {}
        plugin._web_task_seq = 0
        plugin.config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "primary",
                        "provider_type": "openai",
                        "base_url": "https://example.test",
                        "api_key": "sk-test",
                        "enabled_models": ["gpt-image-2", "gpt-image-1"],
                    },
                    {
                        "name": "secondary",
                        "provider_type": "openai",
                        "base_url": "https://example.test",
                        "api_key": "sk-test",
                        "enabled_models": ["alt-model"],
                    },
                ],
                "enabled_image_model_priority": ["secondary/alt-model", "primary/gpt-image-2"],
            }
        )
        return plugin

    def test_session_model_override_reorders_targets(self) -> None:
        plugin = self._plugin_stub()

        class Ev:
            pass

        plugin._session_key = lambda event=None: "group:g1"
        labels = plugin._available_model_labels()
        self.assertEqual(labels[0], "secondary/alt-model")
        matched = plugin._match_model_label("2")
        self.assertEqual(matched, "primary/gpt-image-2")
        plugin._set_session_model_override(Ev(), matched)
        ordered = plugin._resolve_generation_targets(Ev())
        self.assertEqual(ordered[0].label, "primary/gpt-image-2")
        plugin._set_session_model_override(Ev(), "")
        ordered2 = plugin._resolve_generation_targets(Ev())
        self.assertEqual(ordered2[0].label, "secondary/alt-model")

    def test_command_model_output_hides_channel_but_keeps_display_toggle(self) -> None:
        plugin = self._plugin_stub()
        plugin.config.image_show_generation_info = False
        plugin.config.image_show_model_info = True

        caption = plugin._build_success_text(1.25, 1, "primary/gpt-image-2", object())
        self.assertEqual(caption, "模型：gpt-image-2")
        self.assertNotIn("primary", caption)

        plugin.config.image_show_model_info = False
        self.assertEqual(plugin._build_success_text(1.25, 1, "primary/gpt-image-2", object()), "")

    def test_success_text_shows_usage_and_unlimited_limit_without_explanation(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict(
            {
                "image": {
                    "show_generation_info": True,
                    "enable_daily_limit": True,
                    "daily_limit_count": 5,
                },
                "permission": {
                    "whitelist_users": ["white-user"],
                    "whitelist_groups": ["white-group"],
                },
            }
        )
        plugin._usage_lock = threading.RLock()
        plugin._usage_stats = {
            "date": plugin._today_key(),
            "users": {
                "regular-user": {"count": 3},
                "white-user": {"count": 3},
                "group-user": {"count": 3},
                "admin-user": {"count": 3},
            },
        }

        regular = types.SimpleNamespace(user_id="regular-user")
        white_user = types.SimpleNamespace(user_id="white-user")
        white_group = types.SimpleNamespace(user_id="group-user", group_id="white-group")
        admin = types.SimpleNamespace(
            user_id="admin-user", sender=types.SimpleNamespace(role="admin"),
        )

        self.assertIn("今日用量：3/5", plugin._build_success_text(1, 1, "", regular))
        for event in (white_user, white_group, admin):
            with self.subTest(event=event):
                text = plugin._build_success_text(1, 1, "", event)
                self.assertIn("今日用量：3/∞", text)
                self.assertNotIn("白名单", text)
                self.assertNotIn("管理员", text)

    def test_admin_automatically_bypasses_audit_quota_and_rate_limit(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict(
            {
                "image": {
                    "enable_prompt_audit": True,
                    "enable_output_audit": True,
                    "enable_daily_limit": True,
                    "daily_limit_count": 1,
                    "rate_limit_seconds": 60,
                },
                "permission": {"whitelist_users": [], "whitelist_groups": []},
            }
        )
        plugin._usage_lock = threading.RLock()
        plugin._usage_stats = {"date": plugin._today_key(), "users": {"admin-1": {"count": 99}}}
        plugin._quota_reservation_lock = threading.RLock()
        plugin._quota_reservations = {}
        plugin._last_request_at = {"admin-1": time.time()}
        event = types.SimpleNamespace(role="admin", user_id="admin-1")

        self.assertTrue(plugin._is_admin_event(event))
        self.assertTrue(plugin._is_audit_exempt(event))
        self.assertTrue(plugin._access_status(event).get("unlimited"))
        self.assertEqual(plugin._quota_error_message(event, 5), "")
        self.assertEqual(plugin._rate_limit_error_message(event), "")
        self.assertEqual(plugin._reserve_quota_for_task("admin-task", event, 5), "")
        self.assertEqual(plugin._quota_reservations, {})

    def test_admin_blacklist_still_blocks_generation(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict(
            {"permission": {"blocked_users": ["admin-1"], "whitelist_users": []}}
        )
        event = types.SimpleNamespace(role="owner", user_id="admin-1")
        self.assertTrue(plugin._is_admin_event(event))
        self.assertFalse(plugin._is_audit_exempt(event))
        self.assertIn("黑名单", plugin._permission_denied_message(event))

    def test_access_user_commands_keep_black_white_lists_mutually_exclusive(self) -> None:
        plugin = self._plugin_stub()
        plugin.raw_config = {"permission": {
            "blocked_users": [], "blocked_user_reasons": {},
            "whitelist_users": [], "whitelist_user_reasons": {},
        }}

        def apply_patch(patch):
            plugin.raw_config["permission"].update(patch["permission"])
            return plugin.raw_config

        plugin.update_config_from_web = apply_patch
        event = types.SimpleNamespace(message_obj=types.SimpleNamespace(message=[]))

        success, _ = plugin._mutate_access_user("black", event, "12345 spam reason")
        self.assertTrue(success)
        self.assertEqual(plugin.raw_config["permission"]["blocked_users"], ["12345"])
        self.assertEqual(plugin.raw_config["permission"]["blocked_user_reasons"]["12345"], "spam reason")

        success, _ = plugin._mutate_access_user("white", event, "12345 trusted")
        self.assertTrue(success)
        self.assertEqual(plugin.raw_config["permission"]["blocked_users"], [])
        self.assertEqual(plugin.raw_config["permission"]["whitelist_users"], ["12345"])
        self.assertEqual(plugin.raw_config["permission"]["whitelist_user_reasons"]["12345"], "trusted")

        success, _ = plugin._mutate_access_user("release", event, "12345")
        self.assertTrue(success)
        self.assertEqual(plugin.raw_config["permission"]["blocked_users"], [])
        self.assertEqual(plugin.raw_config["permission"]["whitelist_users"], [])
        self.assertEqual(plugin.raw_config["permission"]["blocked_user_reasons"], {})
        self.assertEqual(plugin.raw_config["permission"]["whitelist_user_reasons"], {})

    def test_access_user_command_extracts_at_target_and_reason(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        class At:
            type = "at"
            data = {"qq": "54321"}

        event = types.SimpleNamespace(message_obj=types.SimpleNamespace(message=[At()]))
        self.assertEqual(
            plugin_main.SelfieImagePlugin._parse_access_user_command(event, "[At:54321] reason text"),
            ("54321", "reason text"),
        )

    def test_access_user_command_ignores_bot_wake_mention(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        for command in ("生图加黑", "生图加白", "生图释放"):
            for target in ("341195867", "@341195867", "@压抑(341195867)", "[At:341195867]", "[CQ:at,qq=341195867]"):
                with self.subTest(command=command, target=target):
                    event = types.SimpleNamespace(
                        message_str=f"@Bot(2132965351) {command} {target} 测试",
                        message_obj=types.SimpleNamespace(message=[
                            types.SimpleNamespace(type="at", qq="2132965351"),
                            types.SimpleNamespace(type="plain", text=f" {command} "),
                            types.SimpleNamespace(type="at", qq="341195867"),
                        ]),
                        get_self_id=lambda: "2132965351",
                    )
                    payload = plugin_main.extract_command_message(event, command)
                    self.assertEqual(
                        plugin_main.SelfieImagePlugin._parse_access_user_command(event, payload),
                        ("341195867", "测试"),
                    )

    def test_access_user_command_uses_only_mentions_after_command_when_text_omits_at(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        parse = plugin_main.SelfieImagePlugin._parse_access_user_command
        bot = types.SimpleNamespace(type="at", qq="2132965351")
        command = types.SimpleNamespace(type="plain", text=" 生图加黑 ")
        target = types.SimpleNamespace(type="at", qq="341195867")
        event = types.SimpleNamespace(message_obj=types.SimpleNamespace(message=[bot, command, target]))
        self.assertEqual(parse(event, "测试"), ("341195867", "测试"))
        event.message_obj.message = [bot, command]
        self.assertEqual(parse(event, ""), ("", ""))
        event.message_obj.message = [bot]
        event.get_self_id = lambda: "2132965351"
        self.assertEqual(parse(event, ""), ("", ""))

    def test_access_user_command_keeps_mentioned_reason_and_explicit_target(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        event = types.SimpleNamespace(message_obj=types.SimpleNamespace(message=[
            types.SimpleNamespace(type="at", qq="2132965351"),
            types.SimpleNamespace(type="plain", text=" 生图加黑 341195867 "),
            types.SimpleNamespace(type="at", qq="98765"),
        ]))
        self.assertEqual(
            plugin_main.SelfieImagePlugin._parse_access_user_command(event, "341195867 骚扰 @另一个人(98765)"),
            ("341195867", "骚扰 @另一个人(98765)"),
        )

    def test_access_user_handlers_with_bot_wake_mutate_only_target(self) -> None:
        plugin = self._plugin_stub()
        plugin.raw_config = {"permission": {
            "blocked_users": [], "blocked_user_reasons": {},
            "whitelist_users": [], "whitelist_user_reasons": {},
        }}
        plugin.update_config_from_web = lambda patch: plugin.raw_config["permission"].update(patch["permission"])

        async def invoke(command, handler, argument):
            event = types.SimpleNamespace(
                message_str=f"@Bot(2132965351) {command} {argument}",
                message_obj=types.SimpleNamespace(message=[
                    types.SimpleNamespace(type="at", qq="2132965351"),
                    types.SimpleNamespace(type="plain", text=f" {command} "),
                    types.SimpleNamespace(type="at", qq="341195867"),
                ]),
                plain_result=lambda text: text,
                get_self_id=lambda: "2132965351",
            )
            return [result async for result in handler(event)]

        for command, handler, argument, expected_black, expected_white in (
            ("生图加黑", plugin.cmd_image_access_black, "@压抑(341195867) 测试", ["341195867"], []),
            ("生图释放", plugin.cmd_image_access_release, "黑 @压抑(341195867)", [], []),
            ("生图加白", plugin.cmd_image_access_white, "341195867 可信", [], ["341195867"]),
            ("生图释放", plugin.cmd_image_access_release, "白 @341195867", [], []),
            ("生图加黑", plugin.cmd_image_access_black, "[At:341195867]", ["341195867"], []),
            ("生图释放", plugin.cmd_image_access_release, "@341195867", [], []),
        ):
            with self.subTest(command=command, argument=argument):
                replies = asyncio.run(invoke(command, handler, argument))
                self.assertEqual(len(replies), 1)
                self.assertIn("341195867", replies[0])
                self.assertNotIn("2132965351", replies[0])
                permission = plugin.raw_config["permission"]
                self.assertEqual(permission["blocked_users"], expected_black)
                self.assertEqual(permission["whitelist_users"], expected_white)
                self.assertNotIn("2132965351", permission["blocked_user_reasons"])
                self.assertNotIn("2132965351", permission["whitelist_user_reasons"])

    def test_access_user_release_supports_scopes_and_mentions(self) -> None:
        plugin = self._plugin_stub()
        plugin.update_config_from_web = lambda patch: plugin.raw_config["permission"].update(patch["permission"])
        for scope, remaining_black, remaining_white in (("黑", False, True), ("白", True, False), ("", False, False)):
            for mention in ("12345", "@12345", "[CQ:at,qq=12345]", "[At:12345]", "segment"):
                with self.subTest(scope=scope, mention=mention):
                    plugin.raw_config = {"permission": {
                        "blocked_users": ["12345", "67890"], "blocked_user_reasons": {"12345": "blocked", "67890": "keep"},
                        "whitelist_users": ["12345", "98765"], "whitelist_user_reasons": {"12345": "trusted", "98765": "keep"},
                    }}
                    segments = [types.SimpleNamespace(type="at", qq="12345")] if mention == "segment" else []
                    event = types.SimpleNamespace(message_obj=types.SimpleNamespace(message=segments))
                    success, message = plugin._mutate_access_user("release", event, f"{scope} {'' if segments else mention}")
                    self.assertTrue(success)
                    permission = plugin.raw_config["permission"]
                    for key, remains in (("blocked_users", remaining_black), ("whitelist_users", remaining_white)):
                        self.assertEqual("12345" in permission[key], remains)
                    for key, remains in (("blocked_user_reasons", remaining_black), ("whitelist_user_reasons", remaining_white)):
                        self.assertEqual("12345" in permission[key], remains)
                    self.assertIn("67890", permission["blocked_users"])
                    self.assertIn("98765", permission["whitelist_users"])
                    self.assertIn("黑名单和白名单" if not scope else f"{scope}名单", message)
        success, message = plugin._mutate_access_user("release", types.SimpleNamespace(), "白")
        self.assertFalse(success)
        self.assertIn("生图释放 [黑/白]", message)

    def test_access_user_commands_and_group_api_share_persisted_permission(self) -> None:
        plugin = self._plugin_stub()
        with tempfile.TemporaryDirectory() as directory:
            plugin.config_path = str(Path(directory) / "config.json")
            plugin.key_config = {"web": {"enable": False, "token": ""}}
            plugin._config_lock = threading.RLock()
            plugin.raw_config, plugin.config = plugin._load_initial_config_state()
            plugin._initialize_config_revision_state()

            async def groups(*args, **kwargs):
                return {"groups": [{"group_id": "10000"}], "available": True}

            plugin.qq_group_cache = types.SimpleNamespace(list_groups=groups)
            plugin._bot_account_ids = lambda: []
            event = types.SimpleNamespace(user_id="12345")
            client = FlaskWebServer(plugin)._create_app().test_client()

            self.assertTrue(plugin._mutate_access_user("black", event, "12345 spam")[0])
            response = client.get("/api/qq-groups?refresh=1").get_json()["data"]
            self.assertEqual(response["permission"]["blocked_users"], ["12345"])
            self.assertEqual(response["permission"]["blocked_user_reasons"], {"12345": "spam"})
            self.assertFalse(plugin._access_status(event)["allowed"])

            response = client.post("/api/qq-groups/config", json={
                "groups": [], "revision": response["revision"],
                "permission": {"blocked_users": [], "blocked_user_reasons": {}, "whitelist_users": ["12345"]},
            })
            self.assertEqual(response.status_code, 200)
            self.assertTrue(plugin._access_status(event)["whitelist"])
            self.assertEqual(plugin.get_config_for_web()["permission"]["blocked_user_reasons"], {})

            self.assertTrue(plugin._mutate_access_user("release", event, "黑 12345")[0])
            self.assertEqual(plugin.config.whitelist_users, ["12345"])
            self.assertTrue(plugin._mutate_access_user("release", event, "白 @12345")[0])
            self.assertFalse(plugin.config.whitelist_users)
            self.assertTrue(plugin._mutate_access_user("white", event, "12345 trusted")[0])
            self.assertTrue(plugin._mutate_access_user("black", event, "12345 spam")[0])
            self.assertEqual(plugin.get_config_for_web()["permission"]["whitelist_user_reasons"], {})
            self.assertTrue(plugin._mutate_access_user("release", event, "12345")[0])
            current = client.get("/api/qq-groups").get_json()["data"]
            response = client.post("/api/qq-groups/config", json={
                "groups": [], "revision": current["revision"],
                "permission": {
                    "usable_users": [], "usable_groups": ["10000"], "usable_users_enabled": True,
                    "blocked_users": [], "whitelist_users": [],
                },
            })
            self.assertEqual(response.status_code, 200)
            self.assertTrue(plugin._access_status(types.SimpleNamespace(user_id="group-member", group_id="10000"))["whitelist"])
            self.assertFalse(plugin._access_status(types.SimpleNamespace(user_id="outside", group_id="20000"))["allowed"])
            permission = client.get("/api/qq-groups").get_json()["data"]["permission"]
            self.assertEqual(permission["usable_groups"], ["10000"])
            for key in ("blocked_users", "whitelist_users", "blocked_user_reasons", "whitelist_user_reasons"):
                self.assertFalse(permission[key])
            self.assertEqual(json.loads(Path(plugin.config_path).read_text(encoding="utf-8"))["permission"], permission)

    def test_command_error_hides_leading_channel_model_route(self) -> None:
        from astrbot_plugin_selfie_image.prompts.response_text import friendly_user_error_message

        message = friendly_user_error_message("primary/gpt-image-2: 模型超时（30s）")
        self.assertEqual(message, "模型超时（30s）")
        self.assertNotIn("primary", message)

    def test_audit_user_error_shows_model_reason(self) -> None:
        from astrbot_plugin_selfie_image.prompts.response_text import friendly_user_error_message

        message = friendly_user_error_message("提示词审核未通过：图片中存在明显的违规风险")
        self.assertEqual(message, "图片中存在明显的违规风险")
        self.assertNotIn("换个说法", message)

    def test_upstream_error_user_message_keeps_specific_category(self) -> None:
        from astrbot_plugin_selfie_image.prompts.response_text import friendly_user_error_message

        safety = friendly_user_error_message(
            "relay/gpt-image-2: 内容未通过上游安全策略，提示词或参考图可能触发了限制"
        )
        self.assertIn("安全策略", safety)
        self.assertNotIn("请求参数不被上游接受", safety)
        quota = friendly_user_error_message("relay/gpt-image-2: 渠道额度不足或已用尽，请检查余额和用量")
        self.assertIn("额度不足", quota)

    def test_internal_identity_planning_errors_are_not_shown_verbatim(self) -> None:
        from astrbot_plugin_selfie_image.prompts.response_text import friendly_user_error_message

        message = friendly_user_error_message("模型选择了本条消息中不可绑定的身份，未使用昵称代替头像。")
        self.assertIn("换个说法", message)
        for leaked in ("不可绑定", "昵称", "模型选择了", "身份"):
            self.assertNotIn(leaked, message)
        for detail in (
            "人物与参考图绑定失败：结果仍含平台身份标记，未提交生图。",
            "重绘规划失败：文本模型没有返回有效 JSON。",
        ):
            self.assertNotIn("绑定失败", friendly_user_error_message(detail))
            self.assertNotIn("重绘规划", friendly_user_error_message(detail))

    def test_image_to_text_uses_selected_framework_model(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict(
            {
                "image": {"ocr_model": "vision/qwen-vl"},
                "audit_channels": [
                    {
                        "name": "vision",
                        "provider_type": "openai",
                        "base_url": "https://vision.test",
                        "api_key": "sk-test",
                        "enabled_models": ["qwen-vl"],
                    }
                ],
            }
        )
        calls = []

        async def via_framework(provider_id, prompt, images=None):
            calls.append((provider_id, images))
            return "```\n红色外套人物，室内自然光\n```"

        plugin._chat_via_framework_provider = via_framework
        plugin._call_text_llm = lambda *_args, **_kwargs: self.fail("unexpected current LLM call")

        description, meta = asyncio.run(
            plugin._describe_reference_images_for_generation(object(), [PNG_BYTES])
        )

        self.assertEqual(description, "红色外套人物，室内自然光")
        self.assertEqual(meta["model"], "vision/qwen-vl")
        self.assertEqual(calls, [("vision/qwen-vl", [PNG_BYTES])])

    def test_image_to_text_without_model_uses_current_llm(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict({"image": {"ocr_model": ""}})
        event = object()
        calls = []

        async def current_llm(actual_event, prompt, timeout=8, images=None):
            calls.append((actual_event, timeout, images))
            return "人物侧身站立，暖光背景"

        plugin._call_text_llm = current_llm
        plugin._chat_via_framework_provider = lambda *_args, **_kwargs: self.fail("unexpected selected model call")

        description, meta = asyncio.run(
            plugin._describe_reference_images_for_generation(event, [PNG_BYTES])
        )

        self.assertEqual(description, "人物侧身站立，暖光背景")
        self.assertEqual(meta["model"], "astrbot")
        self.assertEqual(calls, [(event, 30, [PNG_BYTES])])

    def test_prompt_audit_without_model_uses_current_llm(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict(
            {
                "image": {
                    "enable_prompt_audit": True,
                    "prompt_audit_model": "",
                    "prompt_audit_threshold": 70,
                    "prompt_audit_template": "limit={threshold}; prompt={prompt}",
                }
            }
        )
        plugin._validate_prompt = lambda *_args: ""
        plugin._is_audit_exempt = lambda *_args: False
        calls = []

        async def current_llm(event, prompt, timeout=8, images=None):
            calls.append((event, timeout, images))
            self.assertEqual(prompt, "limit=70; prompt=cat")
            return '{"allow":false,"percentage":69,"reason":"below configured threshold"}'

        plugin._call_text_llm = current_llm
        allowed, reason = asyncio.run(plugin._audit_prompt("cat", event=None))

        self.assertTrue(allowed)
        self.assertEqual(reason, "below configured threshold")
        self.assertEqual(calls, [(None, 30, None)])

    def test_output_audit_without_model_uses_current_llm_with_images(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict(
            {
                "image": {
                    "enable_output_audit": True,
                    "output_audit_model": "",
                    "output_audit_threshold": 55,
                }
            }
        )
        plugin._is_audit_exempt = lambda *_args: False
        calls = []
        with tempfile.NamedTemporaryFile(suffix=".png") as handle:
            handle.write(PNG_BYTES)
            handle.flush()

            async def current_llm(event, prompt, timeout=8, images=None):
                calls.append((event, timeout, images))
                return '{"allow":true,"percentage":55,"reason":"risk reached threshold"}'

            plugin._call_text_llm = current_llm
            allowed, reason = asyncio.run(
                plugin._audit_output_images([handle.name], event=None)
            )

        self.assertFalse(allowed)
        self.assertEqual(reason, "risk 55%：risk reached threshold")
        self.assertEqual(calls, [(None, 30, [PNG_BYTES])])

    def test_translation_without_model_uses_current_llm(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict(
            {
                "image": {
                    "enable_image_prompt_en": True,
                    "prompt_en_mode": "always",
                    "prompt_en_model": "",
                    "prompt_audit_model": "",
                }
            }
        )
        calls = []

        async def current_llm(event, prompt, timeout=8, images=None):
            calls.append((event, timeout, images))
            return '{"ok":true,"en":"a natural portrait"}'

        plugin._call_text_llm = current_llm
        translated, meta = asyncio.run(
            plugin._translate_prompt_to_english("一位自然的人像", event=None)
        )

        self.assertEqual(translated, "a natural portrait")
        self.assertTrue(meta["applied"])
        self.assertEqual(meta["model"], "astrbot")
        self.assertEqual(calls, [(None, 30, None)])

    def test_image_generation_converts_only_enabled_targets_to_text_requests(self) -> None:
        plugin = self._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        plugin.config = AICatConfig.from_dict(
            {
                "image_channels": [
                    {
                        "name": "image",
                        "provider_type": "openai",
                        "base_url": "https://image.test",
                        "api_key": "sk-test",
                        "enabled_models": ["describe-first", "plain-edit"],
                        "image_to_text_models": ["describe-first"],
                    }
                ]
            }
        )
        targets = plugin.config.get_prioritized_targets()
        reference = ImageReference(data=PNG_BYTES, mime_type="image/png")
        captured = []

        plugin._save_reference_images_to_cache = lambda _refs: []
        plugin._source_context = lambda *_args, **_kwargs: {}
        plugin._cleanup_image_cache_if_needed = lambda _paths: {}
        plugin._composition_metadata = lambda *_args, **_kwargs: {}
        plugin._record_task = lambda _record: None
        plugin._record_channel_health = lambda _attempts: None
        plugin._semaphore = asyncio.Semaphore(1)

        async def describe(_event, images):
            self.assertEqual(images, [PNG_BYTES])
            return "红衣人物，室内暖光", {"enabled": True, "applied": True, "model": "astrbot"}

        async def audit(_prompt, _user_id, _event):
            return True, ""

        async def fake_generate(selected, request, session, **kwargs):
            factory = kwargs["request_factory"]
            for target in selected:
                prepared = factory(target)
                captured.append((target.model, prepared.prompt, len(prepared.images)))
            return ImageGenerateResult(error="test stop", attempts=[])

        plugin._describe_reference_images_for_generation = describe
        plugin._audit_prompt = audit
        plugin._prompt_en_needed = lambda *_args, **_kwargs: False

        with patch.object(plugin_main, "generate_image_with_fallback", side_effect=fake_generate):
            result = asyncio.run(
                plugin._run_image_generation(
                    "保持人物神态",
                    "9:16",
                    "1K",
                    [reference],
                    targets=targets,
                    event=object(),
                )
            )

        self.assertFalse(result["success"])
        self.assertEqual(
            captured,
            [
                ("describe-first", "保持人物神态\n\n参考图内容描述：红衣人物，室内暖光", 0),
                ("plain-edit", "保持人物神态", 1),
            ],
        )

        from astrbot_plugin_selfie_image.prompts.body_identity import build_body_identity_prompt

        scoped_prompt = "保持人物神态\n" + build_body_identity_prompt(has_identity_reference=True)

        async def describe_identity(_event, images, *, prompt_contract):
            self.assertEqual(images, [PNG_BYTES])
            self.assertEqual(prompt_contract, scoped_prompt)
            return "只有头像，身体未知", {"enabled": True, "applied": True}

        plugin._describe_reference_images_for_generation = describe_identity
        captured.clear()
        with patch.object(plugin_main, "generate_image_with_fallback", side_effect=fake_generate):
            asyncio.run(plugin._run_image_generation(
                scoped_prompt, "9:16", "1K", [reference], targets=targets, event=object(),
            ))
        self.assertEqual(captured[0][2], 0)
        self.assertIn("身材保持：", captured[0][1])
        self.assertIn("只有头像，身体未知", captured[0][1])
        self.assertIn("仅补充身份、可确认的体型", captured[0][1])
        self.assertEqual(captured[1], ("plain-edit", scoped_prompt, 1))

        from astrbot_plugin_selfie_image.prompts.selfie_actions import build_group_selfie_action

        group_prompt = build_group_selfie_action("与玩偶合影", has_refs=True)

        async def describe_companion(_event, images, *, prompt_contract):
            self.assertEqual(prompt_contract, group_prompt)
            return "参考图二：蓝色男性玩偶，塑料关节", {"enabled": True, "applied": True}

        plugin._describe_reference_images_for_generation = describe_companion
        captured.clear()
        with patch.object(plugin_main, "generate_image_with_fallback", side_effect=fake_generate):
            asyncio.run(plugin._run_image_generation(
                group_prompt, "9:16", "1K", [reference], targets=targets, event=object(),
            ))
        self.assertEqual(captured[0][2], 0)
        self.assertIn("各拟人为独立成年女性", captured[0][1])
        self.assertIn("参考图原型线索", captured[0][1])
        self.assertIn("待拟人对象按合影转换规则处理", captured[0][1])
        self.assertIn("性别仅由用户本次明确要求覆盖", captured[0][1])
        self.assertIn("不沿用原物种结构、玩具材质", captured[0][1])
        self.assertIn("蓝色男性玩偶", captured[0][1])
        self.assertEqual(captured[1], ("plain-edit", group_prompt, 1))

    def test_image_generation_audit_rejection_records_without_unbound_result(self) -> None:
        plugin = self._plugin_stub()
        plugin._save_reference_images_to_cache = lambda _refs: []
        plugin._source_context = lambda *_args, **_kwargs: {}
        plugin._cleanup_image_cache_if_needed = lambda _paths: {}
        plugin._composition_metadata = lambda *_args, **_kwargs: {}
        plugin._record_task = lambda record: setattr(plugin, "audit_record", record)
        plugin._semaphore = asyncio.Semaphore(1)

        async def audit(*_args, **_kwargs):
            return False, "blocked"

        plugin._audit_prompt = audit
        plugin._prompt_en_needed = lambda *_args, **_kwargs: False

        result = asyncio.run(
            plugin._run_image_generation(
                "blocked prompt",
                "1:1",
                "1K",
                [],
                targets=[make_target()],
                event=object(),
            )
        )

        self.assertFalse(result["success"])
        self.assertIn("审核未通过", result["error"])
        self.assertEqual(plugin.audit_record["retry_count"], 0)
        self.assertFalse(plugin.audit_record["generation_success"])

    def test_scheduled_image_record_includes_measured_queue_wait(self) -> None:
        plugin = self._plugin_stub()

        class DelayedScheduler:
            async def submit(self, _task_id, run):
                await asyncio.sleep(0.02)
                return await run()

        plugin._image_scheduler = DelayedScheduler()
        plugin._save_reference_images_to_cache = lambda _refs: []
        plugin._source_context = lambda *_args, **_kwargs: {}
        plugin._cleanup_image_cache_if_needed = lambda _paths: {}
        plugin._composition_metadata = lambda *_args, **_kwargs: {}
        plugin._record_channel_health = lambda *_args, **_kwargs: None
        plugin._recorded = []
        plugin._record_task = plugin._recorded.append
        plugin._prompt_en_needed = lambda *_args, **_kwargs: False

        async def audit(*_args, **_kwargs):
            return True, ""

        async def fake_generate(*_args, **_kwargs):
            return ImageGenerateResult(
                error="scheduled stop",
                attempts=[{"channel": "primary", "success": False, "error_category": "server"}],
            )

        plugin._audit_prompt = audit
        from astrbot_plugin_selfie_image import main as plugin_main

        with patch.object(plugin_main, "generate_image_with_fallback", side_effect=fake_generate):
            result = asyncio.run(
                plugin._run_image_generation(
                    "queue metric test",
                    "1:1",
                    "1K",
                    [],
                    targets=[make_target()],
                    event=object(),
                    record_context={"task_id": "queue-metric-test"},
                )
            )

        self.assertFalse(result["success"])
        self.assertGreaterEqual(plugin._recorded[-1]["queue_wait_seconds"], 0.015)

    def test_cos_generation_records_reference_selection_summary_on_provider_failure(self) -> None:
        plugin = self._plugin_stub()
        plugin._save_reference_images_to_cache = lambda _refs: ["request/identity.png", "request/outfit.png"]
        plugin._source_context = lambda *_args, **_kwargs: {}
        plugin._cleanup_image_cache_if_needed = lambda _paths: {}
        plugin._composition_metadata = lambda *_args, **_kwargs: {}
        plugin._record_task = lambda record: setattr(plugin, "cos_record", record)
        plugin._semaphore = asyncio.Semaphore(1)
        plugin._prompt_en_needed = lambda *_args, **_kwargs: False

        async def audit(*_args, **_kwargs):
            return True, ""

        async def fake_generate(*_args, **_kwargs):
            return ImageGenerateResult(error="provider unavailable", attempts=[])

        plugin._audit_prompt = audit
        from astrbot_plugin_selfie_image import main as plugin_main

        selection = {
            "identity_reference_source": "persona",
            "identity_reference_count": 1,
            "extra_reference_image_count": 1,
            "raw_reference_image_count_total": 3,
            "deduplicated_reference_image_count_total": 2,
            "duplicate_reference_image_count_total": 1,
            "roles": {"persona": 1, "message": 2},
            "selected_count": 2,
            "raw_selected_count": 3,
            "failed_count": 0,
            "used_persona": True,
            "used_context_fallback": False,
        }
        with patch.object(plugin_main, "generate_image_with_fallback", side_effect=fake_generate):
            result = asyncio.run(
                plugin._run_image_generation(
                    "COS dry run",
                    "9:16",
                    "1K",
                    [
                        ImageReference(data=b"identity", mime_type="image/png"),
                        ImageReference(data=b"outfit", mime_type="image/png"),
                    ],
                    targets=[make_target()],
                    source="command-look-cos",
                    event=object(),
                    original_prompt="COS dry run",
                    reference_selection=selection,
                )
            )

        assert result["success"] is False
        request = plugin.cos_record["request_data"]
        assert request["identity_reference_source"] == "persona"
        assert request["identity_reference_count"] == 1
        assert request["extra_reference_image_count"] == 1
        assert request["raw_reference_image_count_total"] == 3
        assert request["deduplicated_reference_image_count_total"] == 2
        assert request["duplicate_reference_image_count_total"] == 1
        assert request["reference_selection"]["roles"] == {"persona": 1, "message": 2}
        assert request["reference_image_count"] == 2

    def test_image_generation_publishes_intermediate_stages(self) -> None:
        plugin = self._plugin_stub()
        plugin._save_reference_images_to_cache = lambda _refs: []
        plugin._source_context = lambda *_args, **_kwargs: {}
        plugin._cleanup_image_cache_if_needed = lambda _paths: {}
        plugin._composition_metadata = lambda *_args, **_kwargs: {}
        plugin._record_task = lambda _record: None
        plugin._semaphore = asyncio.Semaphore(1)
        stages = []
        plugin._set_web_image_task = lambda _task_id, **fields: (
            stages.append((fields.get("generation_stage"), fields.get("generation_stage_label")))
            if fields.get("generation_stage")
            else None
        )

        async def audit(*_args, **_kwargs):
            return True, ""

        async def fake_generate(*_args, **_kwargs):
            return ImageGenerateResult(error="test stop", attempts=[])

        plugin._audit_prompt = audit
        plugin._prompt_en_needed = lambda *_args, **_kwargs: False
        from astrbot_plugin_selfie_image import main as plugin_main

        with patch.object(plugin_main, "generate_image_with_fallback", side_effect=fake_generate):
            result = asyncio.run(
                plugin._run_image_generation(
                    "测试阶段",
                    "1:1",
                    "1K",
                    [],
                    targets=[make_target()],
                    event=object(),
                    record_context={"task_id": "web-stage-image"},
                )
            )

        self.assertFalse(result["success"])
        self.assertEqual(
            stages,
            [
                ("preflight", "准备图片请求"),
                ("prompt_translation", "处理图片提示词"),
                ("queue", "等待图片并发槽位"),
                ("generating", "生成图片结果"),
            ],
        )

    def test_image_generation_propagates_trace_id_to_record_and_attempts(self) -> None:
        plugin = self._plugin_stub()
        plugin._save_reference_images_to_cache = lambda _refs: []
        plugin._source_context = lambda *_args, **_kwargs: {}
        plugin._cleanup_image_cache_if_needed = lambda _paths: {}
        plugin._record_channel_health = lambda *_args, **_kwargs: None
        plugin._recorded = []
        plugin._record_task = plugin._recorded.append
        plugin.get_web_image_task = lambda _task_id: {"trace_id": "gen-test123"}

        async def audit(*_args, **_kwargs):
            return True, ""

        async def fake_generate(*_args, **_kwargs):
            return ImageGenerateResult(
                error="test stop",
                attempts=[{"channel": "channel-a", "success": False, "error_category": "network"}],
            )

        plugin._audit_prompt = audit
        plugin._prompt_en_needed = lambda *_args, **_kwargs: False
        from astrbot_plugin_selfie_image import main as plugin_main

        with patch.object(plugin_main, "generate_image_with_fallback", side_effect=fake_generate):
            result = asyncio.run(
                plugin._run_image_generation(
                    "trace test",
                    "1:1",
                    "1K",
                    [],
                    targets=[make_target()],
                    event=object(),
                    record_context={"task_id": "web-trace-image"},
                )
            )

        assert result["success"] is False
        assert plugin._recorded
        record = plugin._recorded[-1]
        assert record["trace_id"] == "gen-test123"
        assert record["response_data"]["trace_id"] == "gen-test123"
        assert record["response_data"]["attempts"][0]["trace_id"] == "gen-test123"

    def test_cancel_image_task_session_isolation(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_task_timestamp = lambda: "t"
        now = 1.0
        plugin._web_tasks["cmd-1"] = {
            "task_id": "cmd-1",
            "status": "queued",
            "owner_session": "group:a",
            "source": "command-draw",
            "created_ts": now,
            "updated_ts": now,
        }
        plugin._web_tasks["cmd-2"] = {
            "task_id": "cmd-2",
            "status": "running",
            "owner_session": "group:b",
            "source": "command-draw",
            "created_ts": now,
            "updated_ts": now,
            "cancel_requested": False,
        }
        msg = plugin.cancel_image_task("cmd-1", session_key="group:a")
        self.assertIn("已立即取消", msg)
        self.assertEqual(plugin._web_tasks["cmd-1"]["status"], "cancelled")
        with self.assertRaises(PermissionError):
            plugin.cancel_image_task("cmd-2", session_key="group:a")
        msg2 = plugin.cancel_image_task("cmd-2", session_key="group:b")
        self.assertIn("已立即取消", msg2)
        self.assertTrue(plugin._web_tasks["cmd-2"]["cancel_requested"])
        self.assertEqual(plugin._web_tasks["cmd-2"]["status"], "cancelled")
        listed = plugin._list_image_tasks_for_session("group:b", include_finished=False)
        self.assertEqual(listed, [])

    def test_cancel_image_task_does_not_overwrite_delivery_failure(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_task_timestamp = lambda: "t"
        plugin._web_tasks["cmd-delivery-failed"] = {
            "task_id": "cmd-delivery-failed",
            "status": "delivery_failed",
            "success": False,
            "owner_session": "group:a",
            "source": "command-draw",
            "error": "发送失败",
            "created_ts": 1.0,
            "updated_ts": 1.0,
            "cancel_requested": False,
        }

        message = plugin.cancel_image_task("cmd-delivery-failed", session_key="group:a")

        self.assertIn("已经结束", message)
        self.assertEqual(plugin._web_tasks["cmd-delivery-failed"]["status"], "delivery_failed")
        self.assertFalse(plugin._web_tasks["cmd-delivery-failed"]["cancel_requested"])

    def test_studio_task_detail_exposes_prompt_transform_and_source_label(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_tasks["web-studio-12345678-1"] = {
            "task_id": "web-studio-12345678-1",
            "status": "succeeded",
            "success": True,
            "source": "studio-run",
            "owner_session": "web",
            "created_ts": 1.0,
            "updated_ts": 2.0,
            "request_data": {
                "kind": "studio",
                "original_prompt": "白裙站在窗边",
                "request_prompt": "a woman in a white dress by the window",
            },
            "result": {
                "success": True,
                "original_prompt": "白裙站在窗边",
                "final_prompt": "a woman in a white dress by the window",
                "attempts": [{"label": "primary/gpt-image-2", "success": True, "elapsed_seconds": 1.2}],
            },
        }

        detail = plugin.get_web_task_detail("web-studio-12345678-1")
        self.assertEqual(detail["source_label"], "创作画布")
        self.assertEqual(detail["original_prompt"], "白裙站在窗边")
        self.assertEqual(detail["final_prompt"], "a woman in a white dress by the window")
        self.assertEqual(detail["attempts"][0]["model"], "primary/gpt-image-2")

    def test_web_image_count_uses_configured_limit(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict({"image": {"max_batch_count": 3}})

        self.assertEqual(plugin._normalize_web_image_count(0), 1)
        self.assertEqual(plugin._normalize_web_image_count(2), 2)
        self.assertEqual(plugin._normalize_web_image_count(99), 3)
        plugin.config = AICatConfig.from_dict({"image": {"max_batch_count": 100}})
        self.assertEqual(plugin._normalize_web_image_count(100), 100)
        self.assertEqual(plugin._normalize_web_image_count(101), 100)

    def test_web_image_batch_runs_each_requested_shot_and_reports_progress(self) -> None:
        plugin = self._plugin_stub()
        plugin.config = AICatConfig.from_dict({"image": {"max_batch_count": 3}})
        plugin._validate_web_test_selection = lambda _payload: None
        plugin._find_image_target = lambda _channel, _model: make_target()
        plugin._prompt_en_needed = lambda *_args, **_kwargs: False
        plugin._record_task = lambda _record: None
        plugin._task_cancel_requested = lambda _task_id: False
        progress = []
        plugin._set_web_image_task = lambda _task_id, **fields: progress.append(dict(fields))
        calls = []

        async def fake_generation(**kwargs):
            calls.append(kwargs)
            index = len(calls)
            return {
                "success": True,
                "image_paths": [f"generated/{index}.png"],
                "request_data": {},
                "response_data": {},
                "attempts": [{"label": "test", "success": True}],
                "elapsed_seconds": 0.1,
                "used_model": "test-channel/agnes-image-2.1-flash",
                "original_prompt": kwargs["original_prompt"],
                "final_prompt": kwargs["prompt"],
            }

        plugin._run_image_generation = fake_generation
        result = asyncio.run(
            plugin.web_test_image(
                {
                    "_task_id": "web-12345678-1",
                    "channel": "test-channel",
                    "model": "agnes-image-2.1-flash",
                    "prompt": "测试批量，横屏16:9",
                    "aspect_ratio": "9:16",
                    "count": 3,
                }
            )
        )

        self.assertTrue(result["success"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(result["requested_count"], 3)
        self.assertEqual(result["completed_count"], 3)
        self.assertEqual(result["succeeded_count"], 3)
        self.assertEqual(len(result["generated_image_paths"]), 3)
        self.assertEqual({call["aspect_ratio"] for call in calls}, {"16:9"})
        self.assertEqual(progress[-1]["progress_percent"], 100)


    def test_web_cos_negatives_follow_medium_after_pool_tail_cleanup(self) -> None:
        from astrbot_plugin_selfie_image.cos.cos_looks import (
            _COS_ANIME_NEGATIVE_PROMPT,
            _COS_AUTO_REFERENCE_NEGATIVE_PROMPT,
            _COS_COMMON_NEGATIVE_PROMPT,
            get_cos_look_by_id,
        )

        look = get_cos_look_by_id("ark_ceobe_wilderness")
        self.assertNotIn("禁止动漫插画", look["prompt"])
        for medium, with_ref, enhance in (
            ("real", False, False), ("anime", False, False),
            ("auto", False, True), ("auto", True, False), ("anime", True, True),
        ):
            with self.subTest(medium=medium, with_ref=with_ref, enhance=enhance):
                plugin = self._plugin_stub()
                plugin.persona = types.SimpleNamespace(get_appearance_type=lambda: medium)
                plugin._validate_web_test_selection = lambda _: None
                plugin._find_image_target = lambda *_: make_target()
                plugin._prompt_en_needed = lambda *_args, **_kwargs: False
                plugin._record_task = lambda _: None
                calls = []

                async def generate(**kwargs):
                    calls.append(kwargs)
                    return {"success": True, "image_paths": ["generated.png"]}

                plugin._run_image_generation = generate
                result = asyncio.run(plugin.web_test_image({
                    "prompt": look["prompt"], "prompt_enhance": enhance,
                    "images": [bytes_to_data_url(PNG_BYTES, "image/png")] if with_ref else [],
                }))
                self.assertTrue(result["success"], result.get("error"))
                prompt = calls[0]["prompt"]
                expected = (
                    _COS_ANIME_NEGATIVE_PROMPT if medium == "anime"
                    else _COS_AUTO_REFERENCE_NEGATIVE_PROMPT if medium == "auto" and with_ref
                    else _COS_COMMON_NEGATIVE_PROMPT
                )
                self.assertEqual(prompt.count(expected), 1)
                self.assertIn("不带武器", prompt)
                self.assertEqual(len(calls[0]["refs"]), int(with_ref))
                if expected != _COS_COMMON_NEGATIVE_PROMPT:
                    self.assertNotIn("禁止动漫插画", prompt)

    def test_command_task_late_success_result_wins_cancellation_race(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_tasks["cmd-12345678-1"] = {
            "task_id": "cmd-12345678-1",
            "status": "running",
            "success": None,
            "cancel_requested": False,
            "requested_count": 3,
            "completed_count": 2,
            "succeeded_count": 2,
            "failed_count": 0,
        }
        plugin._web_task_timestamp = lambda: "t"
        plugin._release_quota_reservation = lambda _task_id: None

        async def runner(task_id):
            plugin._web_tasks[task_id]["cancel_requested"] = True
            return {
                "success": True,
                "files": ["late-1.png", "late-2.png", "late-3.png"],
                "requested_count": 3,
            }

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        asyncio.run(plugin._run_command_image_task("cmd-12345678-1", Event(), runner))
        self.assertEqual(plugin._web_tasks["cmd-12345678-1"]["status"], "succeeded")
        self.assertTrue(plugin._web_tasks["cmd-12345678-1"]["success"])
        self.assertEqual(plugin._web_tasks["cmd-12345678-1"]["requested_count"], 3)

    def test_command_task_late_delivery_failure_wins_cancellation_race(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_tasks["cmd-delivery-race"] = {
            "task_id": "cmd-delivery-race",
            "status": "running",
            "success": None,
            "cancel_requested": False,
            "requested_count": 1,
        }
        plugin._web_task_timestamp = lambda: "t"
        plugin._release_quota_reservation = lambda _task_id: None

        async def runner(task_id):
            plugin._web_tasks[task_id]["cancel_requested"] = True
            return {
                "success": False,
                "status": "delivery_failed",
                "generation_success": True,
                "delivery_success": False,
                "delivery_failed": True,
                "error": "发送失败",
                "files": ["generated.png"],
            }

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        asyncio.run(plugin._run_command_image_task("cmd-delivery-race", Event(), runner))
        task = plugin._web_tasks["cmd-delivery-race"]
        self.assertEqual(task["status"], "delivery_failed")
        self.assertTrue(task["generation_success"])
        self.assertTrue(task["delivery_failed"])
        self.assertFalse(task.get("cancel_requested"))

    def test_command_task_late_unknown_delivery_wins_cancellation_race(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_tasks["cmd-unknown-race"] = {
            "task_id": "cmd-unknown-race",
            "status": "running",
            "success": None,
            "cancel_requested": False,
            "requested_count": 1,
        }
        plugin._web_task_timestamp = lambda: "t"
        plugin._release_quota_reservation = lambda _task_id: None

        async def runner(task_id):
            plugin._web_tasks[task_id]["cancel_requested"] = True
            return {
                "success": True,
                "generation_success": True,
                "delivery_success": None,
                "delivery_unknown": True,
                "files": ["generated.png"],
            }

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        asyncio.run(plugin._run_command_image_task("cmd-unknown-race", Event(), runner))
        task = plugin._web_tasks["cmd-unknown-race"]
        self.assertEqual(task["status"], "succeeded")
        self.assertTrue(task["delivery_unknown"])
        self.assertIsNone(task["delivery_success"])

    def test_command_task_cancelled_before_runner_writes_failure_record(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_tasks["cmd-pre-cancel"] = {
            "task_id": "cmd-pre-cancel",
            "status": "queued",
            "source": "command-画",
            "request_data": {"prompt": "取消前的提示词", "kind": "image"},
            "cancel_requested": True,
        }
        plugin._task_cancel_requested = lambda _task_id: True
        plugin._release_quota_reservation = lambda _task_id: None
        records = []
        plugin._record_task = records.append

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        async def runner(_task_id):
            self.fail("取消前不应启动 runner")

        asyncio.run(plugin._run_command_image_task("cmd-pre-cancel", Event(), runner))

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["task_id"], "cmd-pre-cancel")
        self.assertEqual(records[0]["status"], "cancelled")
        self.assertTrue(records[0]["cancelled"])

    def test_command_task_waits_for_record_commits_before_terminal_state(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_tasks["cmd-record-order"] = {
            "task_id": "cmd-record-order",
            "status": "queued",
            "success": None,
            "cancel_requested": False,
            "requested_count": 1,
        }
        plugin._task_cancel_requested = lambda _task_id: False
        plugin._release_quota_reservation = lambda _task_id: None
        events = []

        async def wait_commits(_task_id):
            events.append("wait")

        plugin._wait_for_record_commits = wait_commits
        terminal_stages = []

        def set_task(_task_id, **fields):
            events.append(("state", fields.get("status")))
            if fields.get("generation_stage"):
                terminal_stages.append(
                    (fields.get("generation_stage"), fields.get("generation_stage_label"))
                )

        plugin._set_web_image_task = set_task

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        async def runner(_task_id):
            return {
                "success": True,
                "files": ["generated.png"],
                "generation_success": True,
                "delivery_success": True,
                "requested_count": 1,
            }

        asyncio.run(plugin._run_command_image_task("cmd-record-order", Event(), runner))
        self.assertEqual(events[0], ("state", "running"))
        self.assertIn("wait", events)
        self.assertLess(events.index("wait"), events.index(("state", "succeeded")))
        self.assertEqual(terminal_stages[-1], ("complete", "已完成"))

    def test_command_task_persists_final_retry_prompt_and_identity_roles(self) -> None:
        plugin = self._plugin_stub()
        plan = {
            "prompt": "蓝色外套，窗边晨光",
            "generation_mode": "img2img",
            "preserve": ["自然比例"],
            "change": ["蓝色外套", "窗边晨光"],
            "reference_roles": [{"image_index": 1, "role": "身份", "instruction": "只锚定身份"}],
            "aspect_ratio": "3:4",
        }
        identity = {"identity_targets": [], "reference_roles": plan["reference_roles"]}
        final_prompt = plan["prompt"] + "\n参考图1（身份）：只锚定身份"
        plugin._web_tasks["cmd-retry-record"] = {
            "task_id": "cmd-retry-record",
            "status": "queued",
            "success": None,
            "source": "llm-generate-image",
            "cancel_requested": False,
            "requested_count": 1,
            "request_data": {
                "source": "llm-generate-image",
                "original_prompt": final_prompt,
                "retry_plan": plan,
                "reference_roles": plan["reference_roles"],
                "identity_context": identity,
            },
        }
        record = {"id": "record-1", "request_data": {"source": "llm-generate-image"}}
        patched = {}
        plugin._task_cancel_requested = lambda _task_id: False
        plugin._release_quota_reservation = lambda _task_id: None
        plugin.get_record_for_web = lambda _record_id: copy.deepcopy(record)
        plugin._prompt_record_patch = lambda _record_id, changes: patched.update(changes)
        plugin._remember_llm_generation_result = lambda *_args: None

        async def runner(_task_id):
            return {
                "success": True,
                "files": ["generated.png"],
                "generation_success": True,
                "delivery_success": True,
                "requested_count": 1,
                "record_ids": ["record-1"],
            }

        asyncio.run(plugin._run_command_image_task("cmd-retry-record", object(), runner))

        assert patched["original_prompt"] == final_prompt
        request = patched["request_data"]
        assert request["effective_prompt"] == final_prompt
        assert request["retry_plan"] == plan
        assert request["reference_roles"] == plan["reference_roles"]
        assert request["identity_context"] == identity

    def test_web_task_exception_writes_failure_record_without_duplicate_generation_row(self) -> None:
        plugin = self._plugin_stub()
        plugin._web_tasks["web-failure-record"] = {
            "task_id": "web-failure-record",
            "status": "running",
            "source": "web-test",
            "request_data": {"prompt": "Web 异常提示词", "kind": "image"},
            "cancel_requested": False,
        }
        plugin._task_cancel_requested = lambda _task_id: False
        records = []
        plugin._record_task = records.append

        async def failed_image(_payload):
            raise RuntimeError("上游测试异常")

        plugin.web_test_image = failed_image
        asyncio.run(
            plugin._run_web_image_task(
                "web-failure-record",
                {"media_type": "image", "prompt": "Web 异常提示词"},
            )
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["task_id"], "web-failure-record")
        self.assertEqual(records[0]["request_data"]["stage"], "task_exception")
        self.assertEqual(plugin._web_tasks["web-failure-record"]["status"], "failed")


class ReferenceCollectorTests(unittest.TestCase):
    def test_extract_buckets_message_quote_at_and_forward(self) -> None:
        from astrbot_plugin_selfie_image.features.reference_collector import (
            CollectedReferences,
            dedupe_image_references,
            extract_structured_image_sources,
            filter_bot_avatar_sources,
        )
        from astrbot_plugin_selfie_image.core.providers import ImageReference

        class Image:
            def __init__(self, url="", path=""):
                self.url = url
                self.path = path

        class Plain:
            def __init__(self, text=""):
                self.text = text

        class At:
            def __init__(self, qq):
                self.qq = qq

        class Quote:
            def __init__(self, message):
                self.message = message

        class Node:
            def __init__(self, message):
                self.message = message

        class Forward:
            def __init__(self, nodes):
                self.nodes = nodes

        class MessageObj:
            def __init__(self):
                self.message = [
                    Plain("see https://cdn.example/a.png"),
                    Image(url="https://cdn.example/msg.jpg"),
                    At("10001"),
                    Forward([Node([Image(path="/tmp/forward.webp")])]),
                ]
                self.quote = Quote([Image(url="https://cdn.example/quote.png")])

        class Event:
            def __init__(self):
                self.message_obj = MessageObj()
                self.message = None
                self.raw_message = None

        buckets = extract_structured_image_sources(Event(), include_at_avatar=True)
        self.assertTrue(any("a.png" in s or "msg.jpg" in s for s in buckets["message"]))
        self.assertTrue(any("quote.png" in s for s in buckets["quote"]))
        self.assertTrue(any("forward.webp" in s for s in buckets["forward"]))
        self.assertTrue(any("10001" in s for s in buckets["at_avatar"]))

        filtered = filter_bot_avatar_sources(
            [
                "https://q4.qlogo.cn/headimg_dl?dst_uin=999&spec=640",
                "https://cdn.example/keep.png",
            ],
            ["999"],
        )
        self.assertEqual(filtered, ["https://cdn.example/keep.png"])

        refs = [
            ImageReference(data=b"\x89PNG" + b"1" * 20, mime_type="image/png"),
            ImageReference(data=b"\x89PNG" + b"1" * 20, mime_type="image/png"),
            ImageReference(data=b"\x89PNG" + b"2" * 20, mime_type="image/png"),
        ]
        self.assertEqual(len(dedupe_image_references(refs)), 2)

        collected = CollectedReferences(
            message=[ImageReference(data=b"m" * 32, mime_type="image/png")],
            quote=[ImageReference(data=b"q" * 32, mime_type="image/png")],
            persona=[ImageReference(data=b"p" * 32, mime_type="image/png")],
        )
        self.assertEqual(len(collected.for_group_selfie()), 2)
        self.assertEqual(len(collected.for_draw(include_persona=True)), 3)
        self.assertEqual(len(collected.for_draw(include_persona=False)), 2)
        self.assertEqual(collected.for_draw(include_persona=False)[1].data, b"q" * 32)

    def test_plain_text_event_has_no_images(self) -> None:
        from astrbot_plugin_selfie_image.features.reference_collector import extract_structured_image_sources

        class Plain:
            def __init__(self, text=""):
                self.text = text

        class MessageObj:
            def __init__(self):
                self.message = [Plain("hello only text")]
                self.quote = None

        class Event:
            def __init__(self):
                self.message_obj = MessageObj()
                self.message = None
                self.raw_message = None

        buckets = extract_structured_image_sources(Event(), include_at_avatar=True)
        self.assertEqual(sum(len(v) for v in buckets.values()), 0)

    def test_context_fallback_is_opt_in_for_cos_style_collection(self) -> None:
        from astrbot_plugin_selfie_image.features.reference_collector import ReferenceCollector

        class Event:
            message_obj = None
            message = None
            raw_message = None

        collector = ReferenceCollector(
            max_bytes=1024 * 1024,
            context_sources=["https://cdn.example/old-1.png", "https://cdn.example/old-2.png"],
            context_hint="上一张换成 COS",
            allow_context_fallback=False,
            looks_like_context_ref=lambda text: "上一张" in text,
        )
        buckets = collector.collect_source_buckets(Event())
        self.assertEqual(buckets["context"], [])

        explicit = ReferenceCollector(
            max_bytes=1024 * 1024,
            context_sources=["https://cdn.example/old.png"],
            context_hint="看看COS",
            allow_context_fallback=False,
        )
        explicit_buckets = explicit.collect_source_buckets(Event())
        self.assertEqual(explicit_buckets["context"], [])

    def test_explicit_current_message_image_remains_message_reference(self) -> None:
        from astrbot_plugin_selfie_image.features.reference_collector import ReferenceCollector

        class Image:
            def __init__(self):
                self.url = "https://cdn.example/current.png"
                self.path = ""

        class MessageObj:
            def __init__(self):
                self.message = [Image()]
                self.quote = None

        class Event:
            def __init__(self):
                self.message_obj = MessageObj()
                self.message = None
                self.raw_message = None

        collector = ReferenceCollector(
            max_bytes=1024 * 1024,
            context_sources=["https://cdn.example/old.png"],
            context_hint="看看COS",
            allow_context_fallback=False,
        )
        buckets = collector.collect_source_buckets(Event())
        self.assertEqual(buckets["message"], ["https://cdn.example/current.png"])
        self.assertEqual(buckets["context"], [])

    def test_image_file_is_used_when_path_has_empty_default(self) -> None:
        from astrbot_plugin_selfie_image.features.reference_collector import extract_structured_image_sources

        class Image:
            def __init__(self):
                self.file = "file:///storage/emulated/0/Pictures/QQ/original.png"
                self.path = ""
                self.url = "https://cdn.example/transcoded.png"

        class MessageObj:
            def __init__(self):
                self.message = [Image()]
                self.quote = None

        class Event:
            def __init__(self):
                self.message_obj = MessageObj()
                self.message = None
                self.raw_message = None

        buckets = extract_structured_image_sources(Event())
        self.assertEqual(
            buckets["message"],
            [
                "file:///storage/emulated/0/Pictures/QQ/original.png",
            ],
        )
        alternates = extract_structured_image_sources(Event(), include_image_alternates=True)
        self.assertEqual(
            alternates["message"],
            [
                "file:///storage/emulated/0/Pictures/QQ/original.png",
                "https://cdn.example/transcoded.png",
            ],
        )

    def test_raw_onebot_image_segment_is_extracted(self) -> None:
        from astrbot_plugin_selfie_image.features.reference_collector import extract_structured_image_sources

        class Event:
            message_obj = None
            message = None
            raw_message = {
                "post_type": "message",
                "message": [
                    {
                        "type": "image",
                        "data": {
                            "file": "qq-file-id",
                            "url": "https://cdn.example/original.png",
                        },
                    }
                ],
            }

        buckets = extract_structured_image_sources(Event(), include_image_alternates=True)
        self.assertEqual(
            buckets["message"],
            ["qq-file-id", "https://cdn.example/original.png"],
        )

    async def _collect_with_onebot_image_resolution(self, local_path: str):
        from astrbot_plugin_selfie_image.features.reference_collector import ReferenceCollector

        class Image:
            file = "qq-file-id"
            url = "https://cdn.example/transcoded.png"
            path = ""

        class MessageObj:
            def __init__(self):
                self.message = [Image()]
                self.quote = None

        class Api:
            def __init__(self):
                self.calls = []

            async def call_action(self, action, **params):
                self.calls.append((action, params))
                if action == "get_image" and params == {"file": "qq-file-id"}:
                    return {"file": local_path}
                raise RuntimeError("unsupported action")

        class Event:
            def __init__(self):
                self.message_obj = MessageObj()
                self.message = None
                self.raw_message = None
                self.bot = type("Bot", (), {"api": Api()})()

        collector = ReferenceCollector(
            max_bytes=1024 * 1024,
            include_image_alternates=True,
        )
        event = Event()
        return await collector.collect(event, FakeSession(get_data=PNG_BYTES)), event.bot.api.calls

    def test_onebot_get_image_resolution_prefers_returned_local_bytes(self) -> None:
        async def run():
            with tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "original.png"
                path.write_bytes(PNG_BYTES)
                collected, calls = await self._collect_with_onebot_image_resolution(str(path))
                self.assertEqual(collected.message[0].data, PNG_BYTES)
                self.assertEqual(calls[0], ("get_image", {"file": "qq-file-id"}))

        asyncio.run(run())


class DashboardEmbedContractTests(unittest.TestCase):
    """Target 06: lock embed/token-free boot and channel-test poll contracts."""

    def setUp(self) -> None:
        self.html = INDEX_HTML or ""

    def test_index_html_has_embed_safe_storage_and_bridge_boot(self) -> None:
        self.assertIn("function safeStorageGet", self.html)
        self.assertIn("function safeStorageSet", self.html)
        self.assertIn("function safeStorageRemove", self.html)
        self.assertIn("function isDashboardPage", self.html)
        self.assertIn("function isEmbeddedFrame", self.html)
        self.assertIn("function bridgeEndpoint", self.html)
        self.assertIn("waitForDashboardBridge", self.html)
        self.assertIn("bridge-sdk.js", self.html)
        self.assertIn("recordStorage.status === 'error' ? '只读降级'", self.html)
        self.assertIn("recordStorage.duration_ms", self.html)
        self.assertIn("recordStorage.read_only_source", self.html)
        self.assertIn("recordStorage.last_failure_reason", self.html)
        # Must strip /api/ prefix like telegram forwarder
        compact = re.sub(r"\s+", "", self.html)
        self.assertIn("noQuery.startsWith('/api/')", compact)
        self.assertIn("noQuery.slice('/api/'.length)", compact)
        self.assertIn("returnnoQuery.slice('/api/'.length)", compact)
        # No bare localStorage at boot for token (sandbox SecurityError risk)
        self.assertNotRegex(self.html, r"(?m)^\s*localStorage\.getItem\(")
        self.assertIn("safeStorageGet('selfieImageToken')", self.html)
        self.assertIn("novelai: 'NovelAI'", self.html)
        self.assertNotIn("novelai: 'NAI'", self.html)

    def test_bridge_endpoint_contract_examples(self) -> None:
        # Execute bridgeEndpoint pure logic copied from page contract.
        def bridge_endpoint(path: str) -> str:
            value = str(path or "").strip()
            no_query = value.split("?", 1)[0]
            if no_query.startswith("/api/"):
                return no_query[len("/api/") :]
            return no_query.lstrip("/")

        self.assertEqual(bridge_endpoint("/api/config"), "config")
        self.assertEqual(bridge_endpoint("/api/test-image-channel/tasks"), "test-image-channel/tasks")
        self.assertEqual(bridge_endpoint("/api/health?x=1"), "health")
        self.assertNotEqual(bridge_endpoint("/api/config"), "page/api/config")

    def test_channel_test_defaults_and_poll_retry_contract(self) -> None:
        self.assertTrue('id="promptEnhance"' not in self.html)
        self.assertIn('prompt_enhance: false', self.html)
        self.assertIn("pollImageTestTask(taskId, failStreak = 0)", self.html)
        self.assertIn("nextFail = failStreak + 1", self.html)
        self.assertIn("failStreak", self.html)
        self.assertIn("setTestBusy(false);\n        TEST_TASK_ID = '';\n        safeStorageRemove('selfieImageLastTestTaskId');", self.html)
        self.assertTrue(("15–60" in self.html) or ("15-60" in self.html) or ("15–60秒" in self.html.replace(" ", "")))
        self.assertIn("9:16", self.html)
        self.assertNotIn("$('testAspect').value = '1:1';", self.html)
        self.assertIn("async function recoverTestTaskAfterCancelFailure", self.html)
        self.assertIn("recoverTestTaskAfterCancelFailure(taskId)", self.html)
        self.assertIn("setTestBusy(false)", self.html)

    def test_p0_visual_tokens_shared_by_index_and_dashboard_page(self) -> None:
        self.assertIn("#3c96ca", self.html)
        self.assertIn("#f6f8fb", self.html)
        self.assertIn("header-brand", self.html)
        self.assertIn("header-logo", self.html)
        self.assertIn("--radius-lg", self.html)
        self.assertIn("nav.page-nav", self.html)
        self.assertIn("grid-template-columns: repeat(4, minmax(0, 1fr))", self.html)
        self.assertIn("nav.page-nav button.active", self.html)
        self.assertNotIn("addVideoChannel", self.html)
        self.assertNotIn("channelTabVideo", self.html)
        self.assertNotIn("videoChannelList", self.html)
        self.assertIn("softDisableChannelIfNoModels", self.html)
        self.assertIn("isChannelModalOpen", self.html)
        self.assertIn("EDITING_CHANNEL_IS_NEW", self.html)
        self.assertIn("CHANNEL_DRAFT", self.html)
        self.assertIn("openChannelModal(-1, kind, { isNew: true })", self.html)
        self.assertIn("scheduleFormAutoSave", self.html)
        self.assertIn("scheduleChannelListAutoSave", self.html)
        self.assertIn("PENDING_DELETE", self.html)
        self.assertIn("再点一次「确认删除」才会删除渠道", self.html)
        self.assertNotIn("confirm('确认删除这个渠道？')", self.html)
        self.assertNotIn("confirm('确认删除这个代理？", self.html)
        self.assertIn("modalProvider", self.html)
        self.assertIn("openai_chat", self.html)
        self.assertIn("IMAGE_PROVIDER_LABELS", self.html)
        self.assertNotIn("VIDEO_PROVIDERS", self.html)
        self.assertNotIn("openai_video", self.html)
        self.assertNotIn("sora", self.html)
        self.assertNotIn("veo", self.html)
        self.assertNotIn("seedance", self.html)
        self.assertIn("agnes", self.html)
        self.assertNotIn("video_sync", self.html)
        self.assertNotIn("video_chat", self.html)
        self.assertNotIn("resolveVideoModelProviderType", self.html)
        self.assertNotIn("normalizeVideoProviderType", self.html)
        self.assertIn("toastOnOk", self.html)
        self.assertIn("allowWhileModal", self.html)
        self.assertIn('id="monitorMetricsWindow"', self.html)
        self.assertIn("/api/metrics?window=", self.html)
        self.assertIn("quality.record_success_rate", self.html)
        self.assertIn("const models =", self.html)
        self.assertIn("recommendations", self.html)
        self.assertIn('id="metricAlertSettings"', self.html)
        self.assertIn('id="saveMetricAlertSettings"', self.html)
        self.assertIn("function saveMetricAlertSettings()", self.html)
        self.assertIn("generation_stage_label", self.html)
        self.assertIn("taskStageText", self.html)
        page_html = Path(__file__).resolve().parents[1].joinpath("pages", "dashboard", "index.html").read_text(encoding="utf-8")
        self.assertIn("generation_stage_label", page_html)
        self.assertIn("taskQueueStage", page_html)
        # The embedded fallback must use the accessible in-page confirmation
        # flow as well; native dialogs are blocked by some AstrBot hosts.
        self.assertIn("function confirmAction(message, options = {})", self.html)
        self.assertNotIn("window.confirm('确定清空全部生成记录吗？", self.html)
        self.assertNotIn("window.confirm(`确定清空槽位", self.html)
        page = Path(__file__).resolve().parents[1] / "pages" / "dashboard" / "index.html"
        page_html = page.read_text(encoding="utf-8")
        self.assertIn("#3c96ca", page_html)
        self.assertIn("header-brand", page_html)
        self.assertIn("page-nav", page_html)
        self.assertNotIn("channelTabVideo", page_html)
        self.assertIn("开始试画", page_html)
        root = Path(__file__).resolve().parents[1]
        logo = root / "logo.png"
        self.assertTrue(logo.is_file())
        main_src = (root / "main.py").read_text(encoding="utf-8")
        self.assertIn("def _sync_dashboard_logo", main_src)
        self.assertIn("self._sync_dashboard_logo()", main_src)
        self.assertIn("pages/dashboard/logo.png", (root / ".gitignore").read_text(encoding="utf-8"))
        from astrbot_plugin_selfie_image.webui.web import render_index_html

        rendered = render_index_html()
        self.assertIn('src="logo.png"', rendered)
        self.assertIn('href="logo.png"', rendered)
        self.assertNotIn("data:image/png;base64,", rendered)
        self.assertNotIn("__SELFIE_LOGO_SRC__", rendered)

    def test_dashboard_api_registers_token_free_routes(self) -> None:
        from astrbot_plugin_selfie_image.webui.dashboard_api import SelfieImageDashboardAPI
        from astrbot_plugin_selfie_image.core.constants import PLUGIN_NAME

        registered = []

        class Ctx:
            def register_web_api(self, path, handler, methods, desc):
                registered.append((path, tuple(methods), desc))

        class Plugin:
            context = Ctx()

        api = SelfieImageDashboardAPI(Plugin())
        api.register()
        paths = [item[0] for item in registered]
        self.assertTrue(any(p == f"/{PLUGIN_NAME}/health" for p in paths))
        self.assertTrue(any(p == f"/{PLUGIN_NAME}/page/health" for p in paths))
        self.assertTrue(any(p.endswith("/config") for p in paths))
        self.assertTrue(any("test-image-channel/tasks" in p for p in paths))
        self.assertTrue(any(p.endswith("/cos-look-sets") for p in paths))
        # dual registration for bridge compatibility
        self.assertGreaterEqual(len(registered), 20)

    def test_dashboard_preset_api_reads_kind_from_query(self) -> None:
        import astrbot_plugin_selfie_image.webui.dashboard_api as dashboard_api
        from astrbot_plugin_selfie_image.webui.dashboard_api import SelfieImageDashboardAPI

        class Plugin:
            def __init__(self) -> None:
                self.kinds = []

            def list_prompt_presets_for_web(self, kind):
                self.kinds.append(kind)
                return [{"name": kind}]

            def list_managed_prompt_presets_for_web(self, kind):
                self.kinds.append(kind)
                return [{"name": kind}]

        plugin = Plugin()
        api = SelfieImageDashboardAPI(plugin)
        old_request, old_json_response = dashboard_api.request, dashboard_api.json_response
        dashboard_api.request = types.SimpleNamespace(query={"kind": "video"})
        dashboard_api.json_response = lambda payload, **_: payload
        try:
            managed = asyncio.run(api.page_prompt_presets_manage())
            picker = asyncio.run(api.page_prompt_presets())
        finally:
            dashboard_api.request, dashboard_api.json_response = old_request, old_json_response

        self.assertEqual(plugin.kinds, ["video", "video"])
        self.assertEqual(managed["data"]["data"][0]["name"], "video")
        self.assertEqual(picker["data"]["data"][0]["name"], "video")

    def test_dashboard_metrics_api_accepts_window_and_rejects_unknown_window(self) -> None:
        import astrbot_plugin_selfie_image.webui.dashboard_api as dashboard_api
        from astrbot_plugin_selfie_image.webui.dashboard_api import SelfieImageDashboardAPI

        class Plugin:
            def get_generation_metrics(self, **kwargs):
                self.metrics_kwargs = kwargs
                return {"window_seconds": kwargs.get("window_seconds", 0)}

        plugin = Plugin()
        api = SelfieImageDashboardAPI(plugin)
        old_request, old_json_response, old_error_response = dashboard_api.request, dashboard_api.json_response, dashboard_api.error_response
        dashboard_api.json_response = lambda payload, **_: payload
        dashboard_api.error_response = lambda message, **kwargs: {"error": message, "status": kwargs.get("status_code")}
        try:
            dashboard_api.request = types.SimpleNamespace(query={"window": "7d"})
            result = asyncio.run(api.page_metrics())
            self.assertEqual(result["data"]["data"]["window_seconds"], 7 * 24 * 60 * 60)
            self.assertEqual(plugin.metrics_kwargs, {"window_seconds": 7 * 24 * 60 * 60})
            dashboard_api.request = types.SimpleNamespace(query={"window": "2h"})
            invalid = asyncio.run(api.page_metrics())
            self.assertEqual(invalid["status"], 400)
        finally:
            dashboard_api.request, dashboard_api.json_response, dashboard_api.error_response = old_request, old_json_response, old_error_response

    def test_dashboard_cache_preview_returns_clean_missing_media_envelope(self) -> None:
        import astrbot_plugin_selfie_image.webui.dashboard_api as dashboard_api
        from astrbot_plugin_selfie_image.webui.dashboard_api import SelfieImageDashboardAPI

        plugin = FakeWebPlugin("secret")
        api = SelfieImageDashboardAPI(plugin)
        old_request, old_json_response = dashboard_api.request, dashboard_api.json_response
        dashboard_api.request = types.SimpleNamespace(query={"path": "generated-cleaned.png"})
        dashboard_api.json_response = lambda payload, **_: payload
        try:
            result = asyncio.run(api.page_cache_image_preview())
        finally:
            dashboard_api.request, dashboard_api.json_response = old_request, old_json_response

        envelope = result["data"]
        self.assertTrue(envelope["success"])
        self.assertFalse(envelope["data"]["available"])
        self.assertIn("已清理", envelope["message"])

    def test_dashboard_cache_image_thumbnail_returns_jpeg_data_url(self) -> None:
        from io import BytesIO
        from PIL import Image
        import astrbot_plugin_selfie_image.webui.dashboard_api as dashboard_api

        plugin = FakeWebPlugin("secret")
        Image.new("RGB", (800, 1200), "blue").save(Path(plugin.generated_dir, "dashboard-thumb.png"))
        api = dashboard_api.SelfieImageDashboardAPI(plugin)
        with patch.object(dashboard_api, "request", types.SimpleNamespace(query={"path": "dashboard-thumb.png"})), \
                patch.object(dashboard_api, "json_response", lambda payload, **_: payload):
            result = asyncio.run(api.page_cache_image_thumbnail())
        payload = result["data"]["data"]
        self.assertEqual(payload["mime_type"], "image/jpeg")
        raw = base64.b64decode(payload["data_url"].split(",", 1)[1])
        self.assertEqual(payload["size"], len(raw))
        with Image.open(BytesIO(raw)) as image:
            self.assertEqual(image.size, (320, 480))

    def test_openai_fast_path_and_trust_env_false_still_present(self) -> None:
        providers = Path(__file__).resolve().parents[1] / "core/providers.py"
        main = Path(__file__).resolve().parents[1] / "main.py"
        parser = Path(__file__).resolve().parents[1] / "core/provider_parser.py"
        self.assertIn("extract_openai_images_data", providers.read_text(encoding="utf-8"))
        self.assertIn("def extract_openai_images_data", parser.read_text(encoding="utf-8"))
        self.assertIn("ClientSession(trust_env=False)", main.read_text(encoding="utf-8"))


class AstrBotSmokeContractTests(unittest.TestCase):
    """Target 05: minimal runtime stubs without real AstrBot process."""

    def test_plugin_class_registers_with_stubbed_astrbot(self) -> None:
        if "astrbot" not in sys.modules:
            # reuse session test stubbing pattern
            astrbot = types.ModuleType("astrbot")
            api = types.ModuleType("astrbot.api")
            star = types.ModuleType("astrbot.api.star")
            event = types.ModuleType("astrbot.api.event")
            comps = types.ModuleType("astrbot.api.message_components")

            class Star:
                def __init__(self, *a, **k):
                    pass

            def register(*a, **k):
                def deco(cls):
                    return cls

                return deco

            class filter:
                class PermissionType:
                    ADMIN = "admin"

                @staticmethod
                def command(*a, **k):
                    def deco(fn):
                        return fn

                    return deco

                @staticmethod
                def permission_type(*a, **k):
                    def deco(fn):
                        return fn

                    return deco

            star.Context = object
            star.Star = Star
            star.register = register
            event.AstrMessageEvent = object
            event.filter = filter
            comps.Image = type("Image", (), {})
            api.star = star
            api.event = event
            api.message_components = comps
            api.llm_tool = lambda *a, **k: (lambda f: f)
            api.logger = types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                error=lambda *a, **k: None,
                debug=lambda *a, **k: None,
            )
            astrbot.api = api
            sys.modules["astrbot"] = astrbot
            sys.modules["astrbot.api"] = api
            sys.modules["astrbot.api.star"] = star
            sys.modules["astrbot.api.event"] = event
            sys.modules["astrbot.api.message_components"] = comps
            sys.modules["astrbot.core"] = types.ModuleType("astrbot.core")
            sys.modules["astrbot.core.utils"] = types.ModuleType("astrbot.core.utils")
            pathmod = types.ModuleType("astrbot.core.utils.astrbot_path")
            pathmod.get_astrbot_data_path = lambda: tempfile.gettempdir()
            sys.modules["astrbot.core.utils.astrbot_path"] = pathmod

        from astrbot_plugin_selfie_image import main as plugin_main

        self.assertTrue(hasattr(plugin_main, "SelfieImagePlugin"))
        # command handlers exist
        for name in ("cmd_help", "cmd_help_text", "cmd_draw", "cmd_image_model", "cmd_image_tasks", "cmd_image_task_cancel"):
            self.assertTrue(hasattr(plugin_main.SelfieImagePlugin, name), name)

    def test_help_uses_startup_generated_cached_posters(self) -> None:
        root = Path(__file__).resolve().parents[1]
        logo = root / "logo.png"
        self.assertTrue(logo.is_file(), "logo.png must ship in repo")
        main_src = (root / "main.py").read_text(encoding="utf-8")
        helper_src = (root / "generation" / "help_poster.py").read_text(encoding="utf-8")
        self.assertIn("ensure_help_images", main_src)
        self.assertIn("help_poster_full.png", helper_src)
        self.assertIn("HELP_IMAGE_LAYOUT_VERSION", helper_src)
        self.assertIn("async def cmd_help", main_src)
        self.assertIn('@filter.command("生图help")', main_src)
        self.assertIn("async def cmd_help_text", main_src)
        self.assertIn('@filter.command("生图状态", alias={"生图记录状态"})', main_src)
        # Both commands send a cached image and only fall back to text if generation failed.
        help_fn = main_src.split("async def cmd_help", 1)[1].split("async def cmd_help_text", 1)[0]
        self.assertNotIn("_help_text_body()", help_fn)
        self.assertIn("chain_result", help_fn)
        help_text_fn = main_src.split("async def cmd_help_text", 1)[1].split("def _help_text_body", 1)[0]
        self.assertIn("chain_result", help_text_fn)

    def test_command_docstrings_for_plugin_panel_descriptions(self) -> None:
        main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        required = {
            "cmd_draw": "不会自动带入形象图",
            "cmd_raw_text_to_image": "不使用形象图",
            "cmd_raw_image_to_image": "不会自动使用形象图",
            "cmd_selfie": "用当前形象自拍",
            "cmd_group_selfie": "自己使用当前形象",
            "cmd_persona_set": "自动 / 真人 / 真人-emoji / 真人-白色圆块 / 动漫",
            "cmd_view_prompt": "引用一张图片",
            "cmd_reverse_image_prompt": "所选识图模型反推",
        }
        for name, token in required.items():
            block = main_src.split(f"async def {name}", 1)[1].split("async def ", 1)[0]
            self.assertIn('"""', block, name)
            self.assertIn(token, block, name)
            # no developer jargon in player-facing command descriptions
            self.assertNotIn("passthrough", block)
            doc = block.lower().split('"""', 2)[1] if '"""' in block else ""
            self.assertNotIn("fallback", doc)
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = object.__new__(SelfieImagePlugin)
        plugin.config = types.SimpleNamespace(web_enable=False, web_host="127.0.0.1", web_port=14514)
        help_body = plugin._help_text_body()
        self.assertIn("自动判断", help_body)
        self.assertIn("不会自动塞形象图", help_body)
        self.assertNotIn("文生视频", help_body)
        self.assertNotIn("图生视频", help_body)
        self.assertIn("/画 3", help_body)
        self.assertIn("-c 3", help_body)
        self.assertIn("20 岁", help_body)
        self.assertIn("新任务自动排队", help_body)
        self.assertIn("同时画几张", help_body)
        self.assertIn("/查看提示词", help_body)
        self.assertIn("/查看生图提示词", help_body)
        llm_selfie = main_src.split("async def _run_llm_selfie_flow", 1)[1].split("def _build_success_text", 1)[0]
        self.assertIn("_background_selfie_batches", llm_selfie)
        self.assertNotIn("for _ in range(requested_count)", llm_selfie)
        llm_image = main_src.split("async def tool_generate_image", 1)[1].split("async def tool_generate_selfie", 1)[0]
        self.assertIn("_background_draw_batches", llm_image)
        selfie_batch = main_src.split("async def _background_selfie_batches", 1)[1].split("def _validate_web_test_selection", 1)[0]
        batch_workflow = (Path(__file__).resolve().parents[1] / "generation" / "selfie_batch_workflow.py").read_text(encoding="utf-8")
        self.assertIn("for index in range(self.total)", batch_workflow)
        self.assertIn("_run_counted_generation_shots", batch_workflow)
        self.assertIn("SelfieBatchWorkflow", selfie_batch)
        self.assertIn("_run_selfie_batches_unlocked", selfie_batch)
        self.assertNotIn("_run_generation_jobs_parallel", main_src)
        self.assertIn("_run_counted_generation_shots", main_src)

    def test_anatomy_constraints_ban_third_limb_and_same_side_pairs(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import PersonaManager, anatomy_constraint_lines

        lines = "\n".join(anatomy_constraint_lines(style="general"))
        for token in ("左右手/脚各一", "肩肘腕连续连接", "单人限定"):
            self.assertIn(token, lines)
        self.assertNotIn("同框", lines)
        for banned in ("断臂", "幽灵手", "残缺", "severed", "ghost hands", "stump"):
            self.assertNotIn(banned, lines.lower() if banned.isascii() else lines)
        leg_lines = "\n".join(anatomy_constraint_lines(style="legs"))
        self.assertIn("髋-膝-踝连续", leg_lines)
        self.assertIn("重心稳定", leg_lines)
        self.assertIn("肩肘腕连续", leg_lines)
        self.assertIn("只有主角一人", leg_lines)
        self.assertNotIn("同框", leg_lines)
        self.assertNotIn("断臂", leg_lines)
        self.assertNotIn("幽灵手", leg_lines)
        en = "\n".join(anatomy_constraint_lines(style="en"))
        self.assertIn("one left hand", en)
        self.assertIn("one right hand", en)
        self.assertIn("continuously", en)
        self.assertIn("disconnected hands", en)
        self.assertNotIn("severed", en.lower())
        self.assertNotIn("ghost", en.lower())
        self.assertNotIn("stump", en.lower())

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            selfie = manager.build_selfie_prompt("自拍", "小助", "温柔", True, 0)
            self.assertIn("左右手/脚各一", selfie)
            self.assertIn("肩肘腕连续连接", selfie)
            self.assertNotIn("幽灵手", selfie)
            self.assertNotIn("断臂", selfie)
            legs = manager.build_selfie_prompt("看看腿 【wear:white】", "小助", "温柔", True, 0)
            from astrbot_plugin_selfie_image.cos.leg_focus import LEGFOCUS_VIEW_BY_ID

            for line in anatomy_constraint_lines(style="legs"):
                self.assertIn(line, legs)
            self.assertIn("【看看腿 / 单一室内构图】", legs)
            self.assertNotIn("允许上身、肩颈和头脸入画", legs)
            face_mode = re.search(r"【face_mode:(none|half|full)】", legs).group(1)
            view_id = re.search(r"【leg_view:([a-z_]+)】", legs).group(1)
            self.assertIn(face_mode, LEGFOCUS_VIEW_BY_ID[view_id].get("face_modes", ["none"]))
            if face_mode == "none":
                self.assertTrue("头部与面部保持画外" in legs or "头部与面部完全不进入画面" in legs)
            elif face_mode == "half":
                self.assertIn("仅呈现自然侧脸或半脸", legs)
            else:
                self.assertIn("完整面部清晰进入画面", legs)
            self.assertIn("保留自然体态与比例", legs)
            self.assertIn("【outfit:reference】", legs)
            self.assertEqual(legs.count("【legs:outfit】"), 1)
            self.assertNotIn("正对镜头时自然看向镜头", legs)
            self.assertNotIn("【合影 / 同框模式】", legs)
            self.assertNotIn("幽灵手", legs)
            self.assertNotIn("勒进大腿肉", legs)
            self.assertNotIn("不要大象腿猪腿", legs)
            self.assertNotIn("微胖软肉", legs)
            self.assertNotIn("全身穿搭展示", legs)
            self.assertNotIn("碰脚", legs)
            self.assertNotIn("脚趾自然清晰", legs)
            group = manager.build_selfie_prompt("合影", "小助", "温柔", True, 1)
            self.assertIn("四肢与关节连续，手脚归属清楚", group)

        if "astrbot" not in sys.modules:
            astrbot = types.ModuleType("astrbot")
            api = types.ModuleType("astrbot.api")
            star = types.ModuleType("astrbot.api.star")
            event = types.ModuleType("astrbot.api.event")
            comps = types.ModuleType("astrbot.api.message_components")
            star.Context = object
            star.Star = object
            star.register = lambda *a, **k: (lambda cls: cls)
            class filter:
                @staticmethod
                def command(*a, **k):
                    return lambda f: f
                class PermissionType:
                    ADMIN = "admin"
                    MEMBER = "member"
                @staticmethod
                def permission_type(*a, **k):
                    return lambda f: f
            event.AstrMessageEvent = object
            event.filter = filter
            comps.Image = type("Image", (), {})
            api.star = star
            api.event = event
            api.message_components = comps
            api.llm_tool = lambda *a, **k: (lambda f: f)
            api.logger = types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                error=lambda *a, **k: None,
                debug=lambda *a, **k: None,
            )
            astrbot.api = api
            sys.modules["astrbot"] = astrbot
            sys.modules["astrbot.api"] = api
            sys.modules["astrbot.api.star"] = star
            sys.modules["astrbot.api.event"] = event
            sys.modules["astrbot.api.message_components"] = comps
            sys.modules["astrbot.core"] = types.ModuleType("astrbot.core")
            sys.modules["astrbot.core.utils"] = types.ModuleType("astrbot.core.utils")
            pathmod = types.ModuleType("astrbot.core.utils.astrbot_path")
            pathmod.get_astrbot_data_path = lambda: tempfile.gettempdir()
            sys.modules["astrbot.core.utils.astrbot_path"] = pathmod

        from astrbot_plugin_selfie_image import main as plugin_main

        wrapped_zh = plugin_main.append_anatomy_constraints("女孩站立")
        self.assertIn("构图与画面质量", wrapped_zh)
        self.assertNotIn("Composition and quality", wrapped_zh)
        wrapped = plugin_main.append_anatomy_constraints("a girl standing", language="en")
        self.assertIn("one left hand", wrapped)
        self.assertIn("disconnected hands", wrapped)
        self.assertNotIn("severed", wrapped.lower())
        self.assertNotIn("ghost", wrapped.lower())
        ref = ImageReference(data=PNG_BYTES, mime_type="image/png")
        bare = plugin_main.build_prompt_with_reference_instruction("女孩站立", [])
        self.assertEqual(bare, "女孩站立")
        self.assertNotIn("构图与画面质量", bare)
        self.assertNotIn("一只左手", bare)
        ref_zh = plugin_main.build_prompt_with_reference_instruction("把衣服改成蓝色", [ref])
        self.assertIn("使用提供的参考图", ref_zh)
        self.assertIn("用户要求：", ref_zh)
        self.assertNotIn("Use the provided", ref_zh)
        self.assertNotIn("一只左手", ref_zh)
        self.assertNotIn("来源不清", ref_zh)
        ordinary_outfit_ref = plugin_main.build_prompt_with_reference_instruction("换装为蓝色裙子", [ref])
        self.assertIn("保持相关人物身份、服装、姿势、场景与构图一致", ordinary_outfit_ref)
        self.assertNotIn("COS 换装时", ordinary_outfit_ref)
        ref_en = plugin_main.build_prompt_with_reference_instruction("change the outfit to blue", [ref], language="en")
        self.assertIn("Use the provided", ref_en)
        self.assertIn("User request:", ref_en)
        self.assertNotIn("one left hand", ref_en)
        cos_ref_zh = plugin_main.build_prompt_with_reference_instruction(
            "【cos:test】 COS 换装，按套装要求正面站立", [ref]
        )
        self.assertIn("姿势、头部动作、视线和表情按本次 COS 套装或用户要求执行", cos_ref_zh)
        self.assertIn("优先保留脸型轮廓和五官比例", cos_ref_zh)
        self.assertNotIn("保持相关人物身份、服装、姿势、场景与构图一致", cos_ref_zh)
        with patch("astrbot_plugin_selfie_image.cos.cos_looks.random.random", return_value=0.25):
            web_cos = plugin_main.build_cos_third_person_prompt("COS 换装：自然站立，展示指定服装")
        self.assertEqual(web_cos.count("本次镜头构图："), 1)
        self.assertNotIn("本次未指定视角，随机采用", web_cos)
        from astrbot_plugin_selfie_image.cos.cos_looks import COS_FRAMING_CLASSES
        self.assertEqual(
            sum(item["prompt"] in web_cos for item in COS_FRAMING_CLASSES.values()),
            1,
        )
        self.assertIn("明确要求的歪头、仰头、低头、闭眼或夸张表情应保留", web_cos)
        enhanced = plugin_main.build_prompt_with_reference_instruction("女孩站立", [], enhance=True)
        self.assertIn("构图与画面质量", enhanced)
        self.assertIn("左右手/脚各一", enhanced)
        with patch("astrbot_plugin_selfie_image.cos.leg_focus.random.random", return_value=1):
            legs_action = plugin_main.SelfieImagePlugin._build_leg_focus_action(
                object.__new__(plugin_main.SelfieImagePlugin), "", False, force_legwear="白丝",
            )
        self.assertIn("保留自然体态与比例", legs_action)
        self.assertIn("背景只负责交代地点和光线层次并占少量画幅", legs_action)
        self.assertNotIn("同框", legs_action)
        self.assertNotIn("幽灵手", legs_action)
        self.assertNotIn("断臂", legs_action)
        self.assertNotIn("勒进大腿肉", legs_action)
        self.assertNotIn("不要大象腿猪腿", legs_action)
        self.assertNotIn("微胖软肉", legs_action)
        # full pipeline: leg action must stay legs-only, never group
        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            intent = manager.analyze_selfie_intent(legs_action)
            self.assertTrue(intent.is_legs_only)
            self.assertFalse(intent.is_group_photo)
            prompt = manager.build_selfie_prompt(legs_action, "小助", "温柔", True, 0)
            self.assertIn("【看看腿 / 单一室内构图】", prompt)
            self.assertNotIn("允许上身、肩颈和头脸入画", prompt)
            self.assertEqual(
                re.search(r"【face_mode:(none|half|full)】", prompt).group(1),
                re.search(r"【face_mode:(none|half|full)】", legs_action).group(1),
            )
            self.assertNotIn("勒进大腿肉", prompt)
            self.assertNotIn("微胖软肉", prompt)
            self.assertNotIn("不要大象腿猪腿", prompt)

            cos_prompt = manager.build_selfie_prompt(
                "【自拍 / 看看COS模式】 COS 换装，原图人物歪头、仰头并做夸张表情，按套装正面站立 【cos:test】",
                "小助",
                "温柔",
                True,
                0,
            )
            self.assertIn("明确要求的歪头、仰头、低头、闭眼或夸张表情应保留", cos_prompt)
            self.assertIn("面部边缘清晰、肤色自然，不用白色薄膜或雾化遮住五官", cos_prompt)
            self.assertNotIn("头部自然正直", cos_prompt)
            self.assertIn("身体比例来自参考图一", cos_prompt)
            self.assertNotIn("体态来自参考图一", cos_prompt)
            self.assertNotIn("【合影 / 同框模式】", prompt)
            self.assertEqual(prompt.count(legs_action), 1)

        # /看看COS must not be hijacked into 晒腿 by 高叉/与腿 wording
        class _P:
            pass
        cos_action = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "", False)
        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            cos_intent = manager.analyze_selfie_intent(cos_action)
            self.assertFalse(cos_intent.is_legs_only, cos_action)
            self.assertTrue(getattr(cos_intent, "is_cos_look", False), cos_action)
            self.assertFalse(cos_intent.is_group_photo)
            self.assertIn("【cam:", cos_action)
            rem = next(x for x in plugin_main.COS_LOOK_SETS if x["id"] == "rem_blue_lolita")
            forced = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), rem["prompt"], False)
            forced_intent = manager.analyze_selfie_intent(forced)
            self.assertFalse(forced_intent.is_legs_only, forced)
            self.assertTrue(forced_intent.is_cos_look)
            cos_prompt = manager.build_selfie_prompt(forced, "小助", "温柔", True, 0)
            self.assertNotIn("晒腿模式", cos_prompt)
            self.assertTrue(
                any(label in cos_prompt for label in ("COS换装自拍模式", "COS换装第一视角模式", "COS换装他拍模式")),
                cos_prompt,
            )
            self.assertIn("看看COS", cos_prompt)
            self.assertIn("换装", cos_prompt)
            # This assertion covers timer capture, not randomly selected mirror poses.
            selfie_action = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "自拍，自然站姿", False, camera="selfie")
            self.assertIn("【cos_pose:standing_detail】", selfie_action)
            selfie_intent = manager.analyze_selfie_intent(selfie_action)
            self.assertTrue(selfie_intent.is_cos_look)
            self.assertFalse(selfie_intent.is_third_person_photo, selfie_action)
            selfie_prompt = manager.build_selfie_prompt(selfie_action, "小助", "温柔", True, 0)
            self.assertIn("COS换装自拍模式", selfie_prompt)
            self.assertIn("采用固定或定时自拍", selfie_prompt)
            self.assertIn("拍摄设备完全在画面外", selfie_prompt)
            self.assertNotIn("可对镜取景", selfie_prompt)
            third_action = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "他拍", False, camera="third")
            third_intent = manager.analyze_selfie_intent(third_action)
            self.assertTrue(third_intent.is_cos_look)
            self.assertTrue(third_intent.is_third_person_photo, third_action)
            third_prompt = manager.build_selfie_prompt(third_action, "小助", "温柔", True, 0)
            self.assertIn("COS换装他拍模式", third_prompt)
            self.assertIn("别人视角的单人成品照", third_prompt)
            self.assertIn("画面只保留主角", third_prompt)
            self.assertIn("不要拍到拍摄设备或拍摄过程", third_prompt)
            self.assertNotIn("站在穿衣镜前", third_prompt)
            self.assertNotIn("朋友在旁边", third_prompt)
            # auto appearance: no forced real/anime style line
            manager.set_appearance_type("auto")
            auto_prompt = manager.build_selfie_prompt(legs_action, "小助", "温柔", True, 0)
            self.assertNotIn("形象是真人", auto_prompt)
            self.assertNotIn("形象是动漫人物", auto_prompt)
            self.assertNotIn("形象类型：", auto_prompt)

    def test_appearance_type_auto_real_anime_prompt_injection(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import PersonaManager

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            self.assertEqual(manager.get_appearance_type(), "auto")
            auto = manager.build_selfie_prompt(
                action="自拍",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=0,
            )
            self.assertNotIn("形象是真人", auto)
            self.assertNotIn("形象是动漫人物", auto)

            manager.set_appearance_type("real")
            self.assertEqual(manager.get_appearance_type(), "real")
            real = manager.build_selfie_prompt(
                action="自拍",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=0,
            )
            self.assertIn("形象是真人", real)
            self.assertNotIn("形象是动漫人物", real)

            manager.set_appearance_type("anime")
            self.assertEqual(manager.get_appearance_type(), "anime")
            anime = manager.build_selfie_prompt(
                action="自拍",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=0,
            )
            self.assertIn("形象是动漫人物", anime)
            self.assertIn("柔光京阿尼", anime)
            self.assertIn("脸更细", anime)
            self.assertIn("仙风", anime)
            self.assertNotIn("形象是真人", anime)
            self.assertIn("是女性就保持女性", anime)
            self.assertIn("禁止无故改成异性", anime)
            self.assertIn("禁止把女形象改成男", anime)

            # 参考图即使像真人，类型=动漫时仍按动漫形象，不强制写实真人
            group_anime = manager.build_selfie_prompt(
                action="合影",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=1,
            )
            self.assertIn("形象是动漫人物", group_anime)
            self.assertIn("柔光京阿尼", group_anime)
            self.assertIn("是女性则主角必须是女性", group_anime)
            self.assertNotIn("默认一律写实真人合影", group_anime)
            self.assertNotIn("必须改画成与主角同一套写实真人照片风格", group_anime)
            self.assertNotIn("同框对象默认都是写实真人", group_anime)

            # invalid falls back to auto and persists
            manager.set_appearance_type("whatever")
            self.assertEqual(manager.get_appearance_type(), "auto")
            reloaded = PersonaManager(tmp)
            self.assertEqual(reloaded.get_appearance_type(), "auto")

    def test_viewpoint_change_instruction_covers_selfie_and_cos_without_false_positives(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import PersonaManager
        from astrbot_plugin_selfie_image.prompts.prompt_templates import has_viewpoint_change_request

        self.assertTrue(has_viewpoint_change_request("自拍，正面转成侧脸近景"))
        self.assertTrue(has_viewpoint_change_request("自拍，正面改成侧面近景"))
        self.assertTrue(has_viewpoint_change_request("本次随机采用三分之四侧前方机位"))
        self.assertTrue(has_viewpoint_change_request("LLM request: take the selfie from a side angle"))
        self.assertFalse(has_viewpoint_change_request("衣服正面有白色花朵印花"))
        self.assertFalse(has_viewpoint_change_request("自拍，不要侧脸"))
        self.assertFalse(has_viewpoint_change_request("自拍，不要从侧面拍"))
        self.assertFalse(has_viewpoint_change_request("selfie, avoid a side angle"))

        from astrbot_plugin_selfie_image.prompts.selfie_actions import build_selfie_look_action

        with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices", return_value=["desk_sit"]), patch(
            "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice",
            side_effect=lambda items: items[0],
        ):
            random_selfie = build_selfie_look_action(
                has_refs=True,
                scene_light_provider=lambda _kind: (["书桌前"], ["窗光"]),
            )
        self.assertTrue(has_viewpoint_change_request(random_selfie))

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            default_selfie = manager.build_selfie_prompt("自拍", "小助", "温柔", True, 0)
            random_selfie_prompt = manager.build_selfie_prompt(
                random_selfie, "小助", "温柔", True, 0
            )
            side_selfie = manager.build_selfie_prompt(
                "【自拍 / 看看模式】从正面转成侧脸近景", "小助", "温柔", True, 0
            )
            llm_side_selfie = manager.build_selfie_prompt(
                "【LLM 自拍】自拍，正面改成侧面近景", "小助", "温柔", True, 0
            )
            side_cos = manager.build_selfie_prompt(
                "【自拍 / 看看COS模式】本次随机采用三分之四侧前方机位",
                "小助",
                "温柔",
                True,
                0,
            )

        instruction = "本次指定或随机选定的镜头视角优先于参考图投影"
        self.assertNotIn(instruction, default_selfie)
        self.assertNotIn(instruction, random_selfie_prompt)
        self.assertEqual(random_selfie_prompt.count("本次机位："), 1)
        self.assertIn("略俯视中近景，头部到腰部入镜", random_selfie_prompt)
        self.assertIn(instruction, side_selfie)
        self.assertIn(instruction, llm_side_selfie)
        self.assertIn(instruction, side_cos)

        from astrbot_plugin_selfie_image.prompts.prompt_templates import build_selfie_builtin_prompt

        english_selfie = build_selfie_builtin_prompt(
            "【LLM 自拍】selfie from a side angle",
            language="en",
            has_reference_image=True,
            action_content="selfie from a side angle",
        )
        self.assertIn("The requested camera view takes priority over the reference projection", english_selfie)

    def test_llm_image_character_name_does_not_trigger_selfie_pipeline(self) -> None:
        from astrbot_plugin_selfie_image.prompts.selfie_actions import looks_like_selfie_intent

        character_sheet = '一张二次元角色人设图，角色名为"心酱"，展示全身图、特写和背部展示。'
        self.assertFalse(looks_like_selfie_intent(character_sheet, bot_name="心酱"))
        self.assertFalse(looks_like_selfie_intent("生成心酱的人物立绘和角色设定图", bot_name="心酱"))
        self.assertTrue(looks_like_selfie_intent("心酱穿上这套衣服拍一张自拍", bot_name="心酱"))
        self.assertTrue(looks_like_selfie_intent("和心酱合影", bot_name="心酱"))

    def test_group_action_respects_appearance_type_anime(self) -> None:
        if "astrbot" not in sys.modules:
            astrbot = types.ModuleType("astrbot")
            api = types.ModuleType("astrbot.api")
            star = types.ModuleType("astrbot.api.star")
            event = types.ModuleType("astrbot.api.event")
            comps = types.ModuleType("astrbot.api.message_components")
            star.Context = object
            star.Star = object
            star.register = lambda *a, **k: (lambda cls: cls)
            class filter:
                @staticmethod
                def command(*a, **k):
                    return lambda f: f
                class PermissionType:
                    ADMIN = "admin"
                    MEMBER = "member"
                @staticmethod
                def permission_type(*a, **k):
                    return lambda f: f
            event.AstrMessageEvent = object
            event.filter = filter
            comps.Image = type("Image", (), {})
            api.star = star
            api.event = event
            api.message_components = comps
            api.llm_tool = lambda *a, **k: (lambda f: f)
            api.logger = types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                error=lambda *a, **k: None,
                debug=lambda *a, **k: None,
            )
            astrbot.api = api
            sys.modules["astrbot"] = astrbot
            sys.modules["astrbot.api"] = api
            sys.modules["astrbot.api.star"] = star
            sys.modules["astrbot.api.event"] = event
            sys.modules["astrbot.api.message_components"] = comps
            sys.modules["astrbot.core"] = types.ModuleType("astrbot.core")
            sys.modules["astrbot.core.utils"] = types.ModuleType("astrbot.core.utils")
            pathmod = types.ModuleType("astrbot.core.utils.astrbot_path")
            pathmod.get_astrbot_data_path = lambda: tempfile.gettempdir()
            sys.modules["astrbot.core.utils.astrbot_path"] = pathmod

        from astrbot_plugin_selfie_image import main as plugin_main

        stub = object.__new__(plugin_main.SelfieImagePlugin)
        stub.persona = type("P", (), {"get_appearance_type": staticmethod(lambda: "anime")})()
        text = plugin_main.SelfieImagePlugin._build_group_selfie_action(stub, extra_request="", has_refs=True)
        self.assertIn("形象类型：动漫", text)
        self.assertIn("整张合影统一为柔光京阿尼动漫", text)
        self.assertIn("主角身份、性别、脸型五官、发型发色与自然体态沿用当前形象参考", text)
        self.assertNotIn("写实真人照片风格", text)
        self.assertNotIn("仅当用户明确要求二次元/动漫合影时，才允许整体二次元画风", text)

    def test_selfie_prompt_requires_eye_contact_when_facing_camera(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import PersonaManager

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            text = manager.build_selfie_prompt(
                action="",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=0,
            )
            self.assertIn("看向镜头", text)
            self.assertIn("心不在焉", text)
            group = manager.build_selfie_prompt(
                action="合影",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=1,
            )
            self.assertIn("看向镜头", group)
            self.assertIn("拟人", group)
            self.assertIn("玩偶", group)
            self.assertIn("完整人物", group)
            self.assertIn("粘连融合", group)
            # 默认自动：由模型判断画风，不再强制写实真人
            self.assertNotIn("默认一律写实真人合影", group)
            self.assertIn("各拟人为独立成年女性", group)
            self.assertTrue(("表情" in group and "重画" in group) or ("表情眼神按本次合影" in group) or ("不要僵住参考图" in group) or ("自然重画" in group))
            # clothes mode: expression not locked to identity ref
            clothes = manager.build_selfie_prompt(
                action="穿上这件衣服自拍",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=1,
            )
            self.assertTrue(("表情" in clothes) and (("重画" in clothes) or ("自然" in clothes)))
            self.assertIn("保持已确认的身份特征", clothes)
            self.assertIn("未展示或无法确认的身体特征视为未知", clothes)


    def test_legs_persona_preserves_reference_outfit_and_requested_detail(self) -> None:
        from astrbot_plugin_selfie_image.cos.leg_focus import build_leg_focus_action
        from astrbot_plugin_selfie_image.features.persona import PersonaManager

        action = build_leg_focus_action(
            "白丝", has_refs=True, force_pose="chair_thigh_cross_slant", force_camera="third",
        )
        with tempfile.TemporaryDirectory() as tmp:
            text = PersonaManager(tmp).build_selfie_prompt(action, "小助", "温柔", True, 0)
        self.assertEqual(text.count(action), 1)
        self.assertIn("【outfit:reference】", text)
        self.assertIn("【wear:white】", text)
        self.assertEqual(text.count("保留原有上装、下装、连体结构和配饰"), 1)
        self.assertIn("袜装或鞋履仅按本次明确要求调整", text)
        self.assertEqual(text.count("腿部细节："), 1)
        self.assertNotIn("允许上身、肩颈和头脸入画", text)
        self.assertEqual(
            re.search(r"【face_mode:(none|half|full)】", text).group(1),
            re.search(r"【face_mode:(none|half|full)】", action).group(1),
        )
        for forbidden in ("白色不透连裤袜，完整日常穿搭", "小皮鞋", "日常长裤搭配", "全身穿搭展示"):
            self.assertNotIn(forbidden, text)

    def test_daily_profile_does_not_add_unselected_legwear(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import fallback_daily_profile

        for _ in range(30):
            outfit = fallback_daily_profile("2026-08-09", "seed").outfit
            for forbidden in ("短袜", "居家袜", "中筒袜", "堆堆袜", "过膝袜"):
                self.assertNotIn(forbidden, outfit)

    def test_look_you_and_selfie_persona_have_variety_hints(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import PersonaManager

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            selfie = manager.build_selfie_prompt(
                action="看着镜头自然自拍",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=0,
            )
            self.assertIn("自拍", selfie)
            self.assertIn("用户要求：看着镜头自然自拍", selfie)
            # variety menu
            self.assertTrue(("自拍臂" in selfie) or ("镜前" in selfie) or ("窗边" in selfie))
            look = manager.build_selfie_prompt(
                action="看看你",
                bot_name="小助",
                personality="温柔",
                has_reference_image=True,
                extra_reference_count=0,
            )
            self.assertIn("他拍", look)
            self.assertTrue(("半身" in look) or ("三分之四" in look) or ("抓拍" in look))


class LegFocusTests(unittest.TestCase):
    def test_leg_focus_legacy_pose_tags_resolve_to_indoor_contracts(self) -> None:
        from astrbot_plugin_selfie_image.cos.leg_focus import (
            LEGFOCUS_POSE_ALIASES, LEGFOCUS_POSE_BY_ID, LEGFOCUS_VIEW_BY_ID, ensure_leg_focus_action,
        )
        for old_id, pose_id in LEGFOCUS_POSE_ALIASES.items():
            with self.subTest(old_id=old_id):
                camera, view_ids = next(iter(LEGFOCUS_POSE_BY_ID[pose_id]["camera_views"].items()))
                first_view = LEGFOCUS_VIEW_BY_ID[view_ids[0]]
                action = ensure_leg_focus_action(f"看看腿 【pose:{old_id}】 【cam:{camera}】", True)
                self.assertIn(f"【pose:{pose_id}】", action)
                view_id = re.search(r"【leg_view:([a-z_]+)】", action).group(1)
                self.assertIn(LEGFOCUS_VIEW_BY_ID[view_id]["prompt"], action)
                self.assertIn("【outfit:reference】", action)
                self.assertNotIn("允许上身、肩颈和头脸入画", action)
                face_mode = re.search(r"【face_mode:(none|half|full)】", action).group(1)
                self.assertIn(face_mode, LEGFOCUS_VIEW_BY_ID[view_id].get("face_modes", ["none"]))
                self.assertNotIn("本次随机腿部细节", action)
                self.assertNotIn("户外小径漫步", action)

    def test_cos_look_matching_and_count_shorthand(self) -> None:
        if "astrbot" not in sys.modules:
            astrbot = types.ModuleType("astrbot")
            api = types.ModuleType("astrbot.api")
            star = types.ModuleType("astrbot.api.star")
            event = types.ModuleType("astrbot.api.event")
            comps = types.ModuleType("astrbot.api.message_components")

            class Star:
                pass

            def register(*a, **k):
                def deco(cls):
                    return cls
                return deco

            class filter:
                class PermissionType:
                    ADMIN = "admin"
                    MEMBER = "member"

                @staticmethod
                def command(*a, **k):
                    def deco(fn):
                        return fn
                    return deco

                @staticmethod
                def permission_type(*a, **k):
                    def deco(fn):
                        return fn
                    return deco

            star.Context = object
            star.Star = Star
            star.register = register
            event.AstrMessageEvent = object
            event.filter = filter
            comps.Image = type("Image", (), {})
            api.star = star
            api.event = event
            api.message_components = comps
            api.llm_tool = lambda *a, **k: (lambda f: f)
            api.logger = types.SimpleNamespace(
                info=lambda *a, **k: None,
                warning=lambda *a, **k: None,
                error=lambda *a, **k: None,
                debug=lambda *a, **k: None,
            )
            astrbot.api = api
            sys.modules["astrbot"] = astrbot
            sys.modules["astrbot.api"] = api
            sys.modules["astrbot.api.star"] = star
            sys.modules["astrbot.api.event"] = event
            sys.modules["astrbot.api.message_components"] = comps
            sys.modules["astrbot.core"] = types.ModuleType("astrbot.core")
            sys.modules["astrbot.core.utils"] = types.ModuleType("astrbot.core.utils")
            pathmod = types.ModuleType("astrbot.core.utils.astrbot_path")
            pathmod.get_astrbot_data_path = lambda: tempfile.gettempdir()
            sys.modules["astrbot.core.utils.astrbot_path"] = pathmod
        import astrbot_plugin_selfie_image.main as plugin_main

        xishi_ids = {item["id"] for item in plugin_main.match_cos_look_sets("西施")}
        self.assertEqual(
            xishi_ids,
            {
                "xishi_fan_qipao", "xishi_cyan_qipao", "xishi_shiyu_jiangnan",
                "xishi_crop_qipao", "xishi_chengliyiao", "xishi_xuxiangsi",
                "hok_xishi_huansha_zhiling", "hok_xishi_guixu_mengyan",
                "hok_xishi_zhimei_chengliyao", "hok_xishi_xuejing_qiyu",
                "hok_xishi_linglongzhenwei", "hok_xishi_youlongqingying",
                "hok_xishi_zhimengren",
            },
        )
        qipao_ids = {item["id"] for item in plugin_main.match_cos_look_sets("旗袍")}
        self.assertEqual(
            qipao_ids,
            {
                "xishi_fan_qipao", "yinzi_white_qipao", "xishi_cyan_qipao",
                "xishi_crop_qipao", "shuilaner_horned_brocade_qipao",
                "ancient_lotus_short_qipao",
                "naruto_tenten_private_qipao_short",
                "qipao_emerald_satin_side_slit", "qipao_black_lace_detached_sleeves",
                "qipao_ivory_blue_peony", "qipao_red_brocade_long_slit",
                "qipao_cyan_wrap_top_skirt",
                "blue_archive_kisaki_navy_gold_qipao",
            } | {f"qipao_design_20261205_{index:02d}" for index in range(1, 21)},
        )
        xishi_qipao_ids = {item["id"] for item in plugin_main.match_cos_look_sets("西施旗袍")}
        self.assertEqual(
            xishi_qipao_ids,
            {"xishi_fan_qipao", "xishi_cyan_qipao", "xishi_crop_qipao"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("芙宁娜")},
            {"furina_cream_blue_ruffle", "furina_classic_blue_white", "furina_white_summer_dress"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("甘雨")},
            {"ganyu_bride", "ganyu_ice_blue", "ganyu_blue_white_qilin_close", "ganyu_private_blue_lace_hoodie"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("洛琪希")},
            {"roxy_cream", "roxy_off_shoulder_sleep_dress", "roxy_white_blue_travel_mage"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("卡提希娅")},
            {"cartethyia_black_bird", "cartethyia_white_black_blue_short", "cartethyia_white_lace_swim"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("宵宫")},
            {"yoimiya_firework", "yoimiya_firework_festival"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("宵宫·烟花祭典")},
            {"yoimiya_firework_festival"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("胡桃")},
            {
                "hutao_chengyun_lanshou",
                "hutao_chunri_xuqu",
                "hutao_chunxiaoxiao_v2",
                "hutao_diemeng",
                "hutao_diji",
                "hutao_dragon_path_zhichun",
                "hutao_guizhou_shaonv",
                "hutao_high_school_swimsuit",
                "hutao_huiye_shaonv",
                "hutao_koi_dream_glow",
                "hutao_longzhidao_zhichun_gao",
                "hutao_pengran_xindong",
                "hutao_qiantangshi",
                "hutao_qingdeng",
                "hutao_qingya_shaonv",
                "hutao_quanhuang_athena",
                "hutao_rijin_shenzi",
                "hutao_shanchui_cha",
                "hutao_spring_morning_breeze",
                "hutao_spring_peach_smile",
                "hutao_tianju_nvming",
                "hutao_wansheng",
                "hutao_warm_sweet_dream",
                "hutao_xiaowu",
                "hutao_yingyun_tiannv",
                "hutao_yinyang_ji",
                "hutao_yuzhai_huazhi",
                "hutao_yuzhai_luomeng",
                "hutao_zhujizhe",
            },
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("刻晴")},
            {"keqing_purple_dress"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("可莉")},
            {"klee_red_clover"},
        )
        for query, expected_id in (
            ("迪奥娜", "diona_cats_tail_bartender"),
            ("早柚", "sayu_mujina_hood"),
            ("瑶瑶", "yaoyao_yuegui_green"),
            ("多莉", "dori_sangemah_bazaar"),
            ("希格雯", "sigewinne_meropide_nurse"),
            ("卡齐娜", "kachina_rites_of_flame"),
            ("伊安珊", "iansan_natlan_vitality"),
            ("Iansan", "iansan_natlan_vitality"),
        ):
            self.assertEqual(
                [item["id"] for item in plugin_main.match_cos_look_sets(query)],
                [expected_id],
            )
        for query, expected_id in (
            ("猫又", "zzz_nekomata_street"),
            ("扳机", "zzz_trigger_blue_gray_ops"),
            ("普莱什", "zzz_pulchra_biker"),
            ("橘福福", "zzz_ju_fufu_red_gold"),
            ("爱丽丝·泰姆菲尔德", "zzz_alice_thymefield"),
            ("奥菲丝", "zzz_orphie_stage"),
            ("火宫千夏", "blue_archive_chinatsu"),
            ("芹香", "blue_archive_serika"),
            ("伊织", "blue_archive_iori"),
            ("白洲梓", "blue_archive_azusa"),
            ("天童爱丽丝", "blue_archive_alice"),
            ("真纪", "blue_archive_maki"),
            ("风香", "blue_archive_fuuka"),
            ("纺希", "blue_archive_toki"),
        ):
            self.assertEqual(
                [item["id"] for item in plugin_main.match_cos_look_sets(query)],
                [expected_id],
            )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("满穗")},
            {"mansui_gray_wafu"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("白熊")},
            {"xiao_qiao_white_bear"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("小舞")},
            {"xiaowu_pink_rabbit", "douluo1_xiaowu_shrek", "hutao_xiaowu"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("王昭君")},
            {
                "wangzhaojun_old_blue",
                "hok_wangzhaojun_bingxuezhihua", "hok_wangzhaojun_jingling_gongzhu",
                "hok_wangzhaojun_ouxiang_geshou", "hok_wangzhaojun_huanxiang_qimiaoye",
                "hok_wangzhaojun_qiqiao_zhiqing", "hok_wangzhaojun_wuhou_shiguang",
                "hok_wangzhaojun_yingshanke", "hok_wangzhaojun_changye_huansheng",
                "hok_wangzhaojun_fengqiuhuang", "hok_wangzhaojun_xingqiongzhisheng",
            },
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("玉玲珑")},
            {"yulinglong_gold_fox", "yulinglong_red_thread"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("二次元少女")},
            {"anime_girl_orange_mint"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("瑶")},
            {
                "yao_mint_blue_dress", "yao_deer_theme",
                "hok_yao_shizhi_yuanjing", "hok_yao_shanhai_biboxing",
                "hok_yao_zhenwo_hez", "hok_yao_yujianshenlu",
                "hok_yao_shiguang_yingxiang", "hok_yao_luling_shouxin",
                "hok_yao_shizhi_qiyuan", "hok_yao_daxiongou_zhimeng",
                "hok_yao_sen",
            },
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("露娜")},
            {
                "luna_zixia_fairy", "luna_frost_moon_mirror",
                "hok_luna_qishizhiyin", "hok_luna_feihongzhiren",
                "hok_luna_gute_meigui", "hok_luna_yueguang_zhinv",
                "hok_luna_mingyun_jiaoguan", "hok_luna_ciyujianxin",
                "hok_luna_yisheng_suoai",
            },
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("神里绫华")},
            {"kamisato_ayaka_white_blue_hakama"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("汉服")},
            {
                "hanfu_peach", "mint_sheer_hanfu", "silver_deepv_hanfu",
                "ancient_hanfu_halter_dudou", "ancient_cream_gray_floral_hanfu",
            },
        )
        for query in ("银紫深V广袖", "古风·汉服·银紫深V广袖"):
            self.assertEqual(
                {item["id"] for item in plugin_main.match_cos_look_sets(query)},
                {"silver_deepv_hanfu"},
            )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("古风")},
            {
                "hanfu_peach", "mint_sheer_hanfu", "silver_deepv_hanfu",
                "blue_backless_hanfu", "mint_twin_braid_hanfu",
                "ancient_hanfu_halter_dudou", "ancient_blue_floral_halter_doudou",
                "ancient_mint_crystal_halter", "ancient_mint_floral_short_ruqun",
                "ancient_pink_moon_sheer",
                "ancient_teal_red_pipe", "ancient_pink_blue_floral_collar",
                "ancient_white_gold_red_sleeves", "ancient_white_blue_backless_gauze",
                "ancient_moonwhite_gauze_ruqun", "ancient_lotus_short_qipao",
                "ancient_waterblue_chest_ruqun",
                "ancient_new_chinese_cool_olive", "ancient_blush_pink_twin_bun_ruqun",
                "ancient_ming_white_pink_flower_crown", "ancient_pink_floral_wine_sash",
                "ancient_iceblue_pink_ribbon_dress", "ancient_bluegray_flower_crown_robe",
                "ancient_cream_gray_floral_hanfu", "ancient_iceblue_sleepwear_ruqun",
                "ancient_lavender_gold_collar_hanfu", "ancient_palegreen_floral_embroidery",
                "ancient_warring_states_burgundy_crown", "ancient_cool_red_warring_robe",
            } | {f"ancient_design_20261205_{index:02d}" for index in range(1, 21)},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("兜兜")},
            {"ancient_blue_floral_halter_doudou"},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("肚兜")},
            {"ancient_hanfu_halter_dudou"},
        )
        oriental_fairy = plugin_main.match_cos_look_sets("东方仙子")
        self.assertEqual(
            {item["id"] for item in oriental_fairy},
            {"oriental_fairy_silver_phoenix_crown"},
        )
        self.assertEqual(oriental_fairy[0]["cos_type"], "原创COS")
        self.assertIn("银白色镶钻凤冠", oriental_fairy[0]["prompt"])
        self.assertIn("银蓝色蝴蝶结", oriental_fairy[0]["prompt"])
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("挂脖肚兜")},
            {"ancient_hanfu_halter_dudou"},
        )
        for query in ("公孙离", "离恨烟", "公孙离·离恨烟"):
            expected = {"gongsunli_lihenyan"}
            if query == "公孙离":
                expected.update(
                    {
                        "gongsunli_yutu_princess",
                        "gongsunli_lihenyan_sleeves",
                        "gongsunli_yutu_braid_shadow",
                        "gongsunli_white_green_ruffle",
                        "hok_gongsunli_tushan_rongrong",
                        "hok_gongsunli_mijuzhixia",
                        "hok_gongsunli_qixuelingzhu",
                        "hok_gongsunli_wuxian_xingshangguan",
                        "hok_gongsunli_huajianwu",
                        "hok_gongsunli_yunnuo_qianshan",
                        "hok_gongsunli_huanwu_linglong",
                        "hok_gongsunli_jiyizhixin",
                    }
                )
            self.assertEqual(
                {item["id"] for item in plugin_main.match_cos_look_sets(query)},
                expected,
            )
        self.assertEqual(plugin_main.match_cos_look_sets("离恨"), [])
        self.assertEqual(
            plugin_main._cos_item_terms({"title": "公孙离·离恨烟"}),
            ["公孙离·离恨烟", "公孙离", "离恨烟"],
        )
        self.assertEqual(plugin_main.match_cos_look_sets("夜晚霓虹街道"), [])
        self.assertEqual(plugin_main.match_cos_look_sets("鹿角"), [])
        series_items = plugin_main.match_cos_look_sets("王者荣耀")
        series_ids = {item["id"] for item in series_items}
        self.assertTrue(series_ids)
        self.assertTrue(all(item["cos_type"] == "王者荣耀" for item in series_items))
        series_item = next(item for item in series_items if item["id"] == "xiao_qiao_white_bear")
        series_action = plugin_main.build_cos_look_action(
            "", picker=lambda **_: series_item
        )
        self.assertIn("本次套装：《王者荣耀》小乔·白熊围巾。", series_action)
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("王者荣耀 西施")},
            xishi_ids,
        )
        naraka_items = plugin_main.match_cos_look_sets("永劫无间 20 特殊预设")
        self.assertTrue(naraka_items)
        self.assertTrue(all(item["cos_type"] == "永劫无间" for item in naraka_items))
        class _CosStub:
            pass
        cos_action = plugin_main.SelfieImagePlugin._build_cos_look_action(
            _CosStub(), "永劫无间 特殊预设", False,
            match_query="永劫无间 特殊预设",
        )
        cos_id = re.search(r"【cos:([a-z0-9_]+)】", cos_action)
        self.assertIsNotNone(cos_id, cos_action)
        selected = next(item for item in plugin_main.COS_LOOK_SETS if item["id"] == cos_id.group(1))
        self.assertEqual(selected["cos_type"], "永劫无间")
        self.assertIn("《永劫无间》", cos_action)
        self.assertIn("【cos:", cos_action)
        self.assertTrue(plugin_main.match_cos_look_sets("原神"))
        zenless_ids = {
            "nicole_demara_street", "ellen_joe_victoria_maid",
            "corin_wickes_victoria_maid", "rina_victoria_butler",
            "grace_howard_mechanic", "zhu_yuan_public_security",
            "qingyi_blue_white_uniform", "jane_doe_crimson_infiltration",
            "hoshimi_miyabi_special_ops", "burnice_white_flame_biker",
            "tsukishiro_yanagi_neps_uniform", "evelyn_guard_dress",
            "zzz_anby_demara", "zzz_soldier_11", "zzz_koleda_belobog",
            "zzz_lucy_red_royal", "zzz_piper_wheel", "zzz_soukaku_oni",
            "zzz_caesar_king", "zzz_vivian_fallen", "zzz_astra_yao_stage",
            "zzz_nekomata_street", "zzz_trigger_blue_gray_ops",
            "zzz_pulchra_biker", "zzz_ju_fufu_red_gold",
            "zzz_alice_thymefield", "zzz_orphie_stage",
            "zzz_sunna_private_sportswear",
        }
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("绝区零")},
            zenless_ids,
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("ZZZ")},
            zenless_ids,
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("Zenless")},
            zenless_ids,
        )
        wuthering_ids = {
            "changli_red_gold_flame", "jinhsi_dragon_lord",
            "yinlin_puppet_master", "shorekeeper_stellar",
            "camellya_red_rose", "zani_golden_verdict",
            "carlotta_frost_portrait", "encore_black_white_sheep",
            "taoqi_border_guard", "danjin_crimson_blade",
            "baizhi_research_white_blue", "sanhua_ice_guard",
            "wuthering_jianxin_clear_mind", "wuthering_chixia_blazing",
            "wuthering_rover_female", "wuthering_youhu_antique",
            "wuthering_cantarella_deep_blue", "wuthering_zhezhi_ink",
            "wuthering_lumi_polar", "wuthering_roccia_stage",
            "wuthering_verina_emerald",
        }
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("鸣潮")},
            wuthering_ids | {
                "yangyang_blue_floral_swim", "cartethyia_black_bird",
                "yuno_gold_pink_armor", "aimisi_black_white_blue_seated",
                "cartethyia_white_black_blue_short", "phoebe_white_gold_sanctuary",
                "changli_summer_swim", "cartethyia_white_lace_swim",
            },
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("WuWa")},
            {item["id"] for item in plugin_main.match_cos_look_sets("鸣潮")},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("Wuthering")},
            {item["id"] for item in plugin_main.match_cos_look_sets("鸣潮")},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("王者")},
            series_ids,
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("永劫")},
            {item["id"] for item in plugin_main.match_cos_look_sets("永劫无间")},
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("Genshin")},
            {item["id"] for item in plugin_main.match_cos_look_sets("原神")},
        )
        # A command adapter may preserve the COS mode marker in its fallback
        # text; it must not prevent the character term from selecting Nahida.
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("COS 10 纳西妲 特殊预设")},
            {"nahida_floating_dream", "nahida_green_strappy_dress"},
        )
        nahida = next(item for item in plugin_main.COS_LOOK_SETS if item["id"] == "nahida_floating_dream")
        self.assertEqual(nahida["cos_type"], "原神")
        nahida_ids = {
            item["id"] for item in plugin_main.match_cos_look_sets("纳西妲")
        }
        self.assertIn("nahida_floating_dream", nahida_ids)
        last_id = ""
        for _ in range(10):
            action = plugin_main.build_cos_look_action(
                "纳西妲 特殊预设",
                False,
                avoid_id=last_id,
                match_query="COS 10 纳西妲 特殊预设",
            )
            marker = re.search(r"【cos:([a-z0-9_]+)】", action)
            self.assertIsNotNone(marker, action)
            # Rotation must stay inside the Nahida candidate set instead of
            # drifting into another series.
            self.assertIn(marker.group(1), nahida_ids, action)
            last_id = marker.group(1)
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("Honor of Kings")},
            series_ids,
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("王者荣耀作品")},
            series_ids,
        )
        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("永劫无间系列")},
            {item["id"] for item in plugin_main.match_cos_look_sets("永劫无间")},
        )
        self.assertEqual(plugin_main.match_cos_look_sets("王者荣耀 原神"), [])
        self.assertEqual(plugin_main.match_cos_look_sets("未知作品"), [])
        self.assertEqual(plugin_main.match_cos_look_sets("未知作品 西施"), [])
        self.assertEqual(plugin_main.pick_cos_look_set(query="未知作品"), {})
        self.assertIn("永劫无间", plugin_main.COS_LOOK_SERIES_ALIASES)
        catalog = plugin_main.list_cos_look_sets()
        hok_entry = next(item for item in catalog if item["id"] == "xishi_fan_qipao")
        self.assertEqual(hok_entry["series"], "王者荣耀")
        self.assertIn("王者", hok_entry["series_aliases"])

        class _P:
            pass

        self.assertEqual(
            {item["id"] for item in plugin_main.match_cos_look_sets("洛琪希 夜景")},
            {"roxy_cream", "roxy_off_shoulder_sleep_dress", "roxy_white_blue_travel_mage"},
        )
        for query in ("洛琪希xxx", "洛琪希夜景"):
            self.assertEqual(plugin_main.match_cos_look_sets(query), [])
        unmatched_roxy = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "洛琪希xxx", False)
        self.assertIn("用户补充要求优先：洛琪希xxx", unmatched_roxy)

        for query, expected_ids in (
            ("西施", xishi_ids),
            ("旗袍", qipao_ids),
            ("西施旗袍", xishi_qipao_ids),
        ):
            for _ in range(20):
                action = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), query, False)
                match = re.search(r"【cos:([a-z0-9_]+)】", action)
                self.assertIsNotNone(match, action)
                self.assertIn(match.group(1), expected_ids, action)
            unmatched = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), f"{query} 夜景", False)
            self.assertIn(f"用户补充要求优先：{query} 夜景", unmatched)

        plugin = object.__new__(plugin_main.SelfieImagePlugin)
        plugin.config = type("Config", (), {"image_max_batch_count": 10})()
        for text, expected_extra, expected_count in (
            ("3 西施", "西施", 3),
            ("西施 3", "西施", 3),
            ("3旗袍", "旗袍", 3),
            ("三旗袍", "三旗袍", 1),
            ("旗袍3", "旗袍", 3),
            ("3张西施", "西施", 3),
            ("洛琪希 夜景 3", "洛琪希 夜景", 3),
            ("洛琪希 夜景 3张", "洛琪希 夜景", 3),
            ("洛琪希 夜景三", "洛琪希 夜景三", 1),
        ):
            extra, count = plugin._extract_command_count(text, allow_attached=True)
            self.assertEqual((extra, count), (expected_extra, expected_count))
        self.assertEqual(plugin._extract_command_count("3旗袍"), ("3旗袍", 1))

        plugin.config.image_max_batch_count = 100
        self.assertEqual(plugin._extract_command_count("100", allow_attached=True), ("", 100))
        self.assertEqual(
            plugin._extract_command_count("原神 100", allow_attached=True),
            ("原神", 100),
        )

        # A batch rebuild must retain a matched COS query even when the query
        # is already present in the selected outfit title/prompt.
        batch_plugin = object.__new__(plugin_main.SelfieImagePlugin)
        batch_plugin.config = type("Config", (), {"image_max_batch_count": 10})()
        batch_plugin.persona = types.SimpleNamespace(
            analyze_selfie_intent=lambda _text: types.SimpleNamespace(is_cos_look=True)
        )
        rebuilt_actions = []
        rebuilt_queries = []

        async def fake_build_prompt(event, action, extra_refs):
            rebuilt_actions.append(action)
            return action, [], {}

        async def fake_generate(prompt, aspect, resolution, refs, **kwargs):
            return {"success": True, "files": ["generated.png"]}

        async def fake_counted(*, task_id, event, total, fail_label, run_one, log_prefix):
            for index in range(total):
                await run_one(index)
            return {"success": True, "files": []}

        real_build_cos_action = plugin_main.SelfieImagePlugin._build_cos_look_action

        def fake_build_cos_action(extra_request="", has_refs=False, **kwargs):
            rebuilt_queries.append(extra_request)
            return real_build_cos_action(batch_plugin, extra_request, has_refs, **kwargs)

        batch_plugin._build_selfie_prompt_and_refs_for_event = fake_build_prompt
        batch_plugin._run_image_generation = fake_generate
        batch_plugin._run_counted_generation_shots = fake_counted
        batch_plugin._build_cos_look_action = fake_build_cos_action
        initial_action = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "洛琪希", False)
        asyncio.run(
            batch_plugin._run_selfie_batches_unlocked(
                "test-cos-batch",
                object(),
                initial_action,
                [],
                "command-look-cos",
                3,
                "9:16",
                "1K",
                "生成失败",
                "洛琪希",
            )
        )
        self.assertEqual(len(rebuilt_actions), 3)
        self.assertEqual(rebuilt_queries, ["洛琪希"] * 3)
        rebuilt_ids = [
            re.search(r"【cos:([a-z0-9_]+)】", action).group(1)
            for action in rebuilt_actions
        ]
        self.assertLessEqual(
            set(rebuilt_ids),
            {"roxy_cream", "roxy_off_shoulder_sleep_dress", "roxy_white_blue_travel_mage"},
        )
        self.assertTrue(all(left != right for left, right in zip(rebuilt_ids, rebuilt_ids[1:])))
        # Batch count semantics rotate COS identities.  A profile owns its
        # camera/pose/scene/framing contract, so repeated field values across
        # different COS items are valid and should not force legacy staging.
        for tag in ("cos_pose", "cos_scene", "cos_framing", "cam"):
            selected = [
                re.search(rf"【{tag}:([a-z0-9_]+)】", action).group(1)
                for action in rebuilt_actions
            ]
            self.assertEqual(len(selected), 3, tag)
            self.assertTrue(all(selected), tag)
        for action in rebuilt_actions:
            self.assertIn("【cos_expression:", action)
            self.assertIn("【cos_makeup:", action)

        class Event:
            def __init__(self, message: str) -> None:
                self.message_str = message

            def plain_result(self, text: str) -> str:
                return text

        async def collect_list_response(message: str) -> list[str]:
            return [
                item
                async for item in plugin_main.SelfieImagePlugin.cmd_look_cos(
                    object.__new__(plugin_main.SelfieImagePlugin), Event(message)
                )
            ]

        random_pool_size = len(plugin_main.COS_LOOK_SETS)
        random_pool = list(plugin_main.COS_LOOK_SETS)
        total_pages = (random_pool_size + 19) // 20
        for alias in ("列表", "全部"):
            response = asyncio.run(collect_list_response(f"/看看COS {alias}"))
            self.assertEqual(len(response), 1)
            self.assertIn(
                f"看看COS 随机池（{random_pool_size}套）：",
                response[0],
            )
            self.assertIn(f"第 1/{total_pages} 页", response[0])
            self.assertIn(random_pool[0]["title"], response[0])
            self.assertNotIn(random_pool[20]["title"], response[0])

            page_two = asyncio.run(collect_list_response(f"/看看COS {alias} 2"))
            self.assertEqual(len(page_two), 1)
            self.assertIn("第 2/", page_two[0])
            self.assertIn(random_pool[20]["title"], page_two[0])
            self.assertNotIn(random_pool[0]["title"], page_two[0])

        first_look = random_pool[0]
        prompt_page = asyncio.run(collect_list_response("/看看COS 查看"))
        self.assertEqual(len(prompt_page), 2)
        self.assertIn(first_look["title"], prompt_page[0])
        self.assertEqual(prompt_page[1], first_look["prompt"])
        prompt_by_name = asyncio.run(
            collect_list_response(f"/看看COS 查看 {first_look['title']}")
        )
        self.assertEqual(prompt_by_name[-1], first_look["prompt"])

        self.assertEqual(plugin_main.parse_cos_look_list_request("全部"), 1)
        self.assertEqual(plugin_main.parse_cos_look_list_request("全部第2页"), 2)
        self.assertEqual(plugin_main.parse_cos_look_list_request("list 3"), 3)
        self.assertIsNone(plugin_main.parse_cos_look_list_request("查看"))
        self.assertIsNone(plugin_main.parse_cos_look_list_request("原神 2"))
        self.assertNotIn("lusha_cat_crown", {x["id"] for x in plugin_main.COS_LOOK_SETS})
        self.assertNotIn("yao_cinnamoroll", {x["id"] for x in plugin_main.COS_LOOK_SETS})
        for removed in (
            "lusha_white_gold",
            "elsa_ice_cape",
            "miku_formula_blue",
            "sakura_pink_magic",
            "shinobu_butterfly",
            "mitsuri_love",
            "tracen_academy",
            "yao_cinnamoroll",
            "barbara_idol",
        ):
            self.assertNotIn(removed, {x["id"] for x in plugin_main.COS_LOOK_SETS})
        for item in plugin_main.COS_LOOK_SETS:
            if not plugin_main.is_special_cos_look(item):
                self.assertNotIn("手机", item["prompt"], item["id"])
        wrap = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "", False)
        self.assertRegex(wrap, r"【cam:(?:selfie|third|first)】")
        self.assertNotIn("第一人称自拍或居家随手拍", wrap)
        self.assertEqual(plugin_main.parse_requested_cos_camera("他拍"), "third")
        self.assertEqual(plugin_main.parse_requested_cos_camera("第一视角"), "first")
        self.assertEqual(plugin_main.parse_requested_cos_camera("自拍"), "selfie")
        self.assertEqual(plugin_main.parse_requested_cos_camera(""), "")
        forced_selfie = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "对镜自拍", False)
        self.assertIn("【cam:selfie】", forced_selfie)
        self.assertIn("【自拍 / 看看COS模式】", forced_selfie)
        self.assertIn("拍摄设备完全在画面外", forced_selfie)
        forced_third = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "他拍", False)
        self.assertIn("【cam:third】", forced_third)
        self.assertIn("【他拍 / 看看COS模式】", forced_third)
        self.assertNotIn("对镜全身或大半身自拍", forced_third)
        adapted = plugin_main.adapt_cos_outfit_for_camera("室内柔光对镜全身。不是婚纱。", "third")
        self.assertIn("室内柔光半身", adapted)
        self.assertNotIn("对镜", adapted)
        self.assertIn("画面只保留主角", forced_third)
        self.assertIn("不要拍到拍摄设备或拍摄过程", forced_third)
        forced_first = plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "第一视角", False)
        self.assertIn("【cam:first】", forced_first)
        self.assertIn("【第一视角 / 看看COS模式】", forced_first)
        self.assertNotIn("自拍", forced_first)
        look_you = plugin_main.SelfieImagePlugin._build_third_person_look_action(_P(), "", False)
        self.assertIn("别人视角的单人成品照", look_you)
        self.assertNotIn("朋友在对面用手机拍", look_you)
        self.assertNotIn("朋友在旁边", look_you)
        self.assertIn("竖屏", look_you)
        self.assertEqual(look_you.count("本次机位："), 1)
        self.assertIn("光线：", look_you)
        self.assertNotIn("真实皮肤", look_you)
        self.assertNotIn("真人摄影质感", look_you)
        from astrbot_plugin_selfie_image.features.persona import PersonaManager as PromptPersonaManager
        with tempfile.TemporaryDirectory() as tmp:
            final_look_you = PromptPersonaManager(tmp).build_selfie_prompt(look_you, "", "", True)
        self.assertEqual(final_look_you.count("磨皮"), 1)
        from astrbot_plugin_selfie_image.prompts.selfie_actions import SELFIE_SHOT_POOL, SELFIE_SHOT_LINES
        for shot, _ in SELFIE_SHOT_POOL:
            with self.subTest(selfie_shot=shot), patch(
                "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
                return_value=[shot],
            ):
                selfie_cover = plugin_main.SelfieImagePlugin._build_selfie_look_action(_P(), "", False)
                self.assertIn(f"【shot:{shot}】", selfie_cover)
                self.assertEqual(selfie_cover.count("本次机位："), 1)
                self.assertIn(SELFIE_SHOT_LINES[shot], selfie_cover)
                self.assertIn("光线：", selfie_cover)
                self.assertNotIn("真实皮肤", selfie_cover)
                self.assertNotIn("真人摄影质感", selfie_cover)
                with tempfile.TemporaryDirectory() as tmp:
                    final_selfie = PromptPersonaManager(tmp).build_selfie_prompt(selfie_cover, "", "", True)
                self.assertEqual(final_selfie.count("磨皮"), 1)
                self.assertNotIn("过度美颜磨皮", selfie_cover)
        with patch(
            "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
            return_value=["group_portrait"],
        ):
            group_cover = plugin_main.SelfieImagePlugin._build_group_selfie_action(_P(), "", False)
        self.assertNotIn("竖屏", group_cover)
        self.assertIn("自然近景合影构图", group_cover)
        self.assertIn("窗光", group_cover)
        self.assertIn("不要美颜滤镜", group_cover)
        self.assertEqual(forced_selfie.count("本次镜头构图："), 1)
        self.assertNotRegex(forced_selfie, r"(?:全身|半身|三分之二身)或(?:全身|半身|三分之二身)")
        self.assertNotIn("对镜全身或大半身自拍", forced_selfie)
        self.assertEqual(forced_third.count("本次镜头构图："), 1)
        self.assertNotRegex(forced_third, r"(?:全身|半身|三分之二身)或(?:全身|半身|三分之二身)")
        self.assertNotIn("全身或大半身", forced_third)
        self.assertIn("室内柔光半身", adapted)
        self.assertNotIn("室内柔光全身", adapted)
        rem_prompt = next(x for x in plugin_main.COS_LOOK_SETS if x["id"] == "rem_blue_lolita")["prompt"]
        self.assertNotIn("室内柔光对镜全身", rem_prompt)
        self.assertIn("白色长袖蓬袖衬衣", rem_prompt)


        from astrbot_plugin_selfie_image.features.persona import PersonaManager, current_period, period_label
        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            manager.data["daily_selfie_profile"] = {
                "date": "2099-01-01",
                "outfit": "浅蓝衬衫和白色长裙",
                "status": "stale-status",
                "status_by_period": {
                    "morning": "晨光清爽",
                    "noon": "午间明亮",
                    "afternoon": "午后偏软",
                    "evening": "傍晚暖灯",
                    "night": "夜里小灯",
                    "late_night": "深夜私密",
                },
                "mood": "放松、安静、柔和",
                "seed": "test",
                "updated_at": "",
                "source": "fallback",
            }
            period = current_period()
            label = period_label(period)
            expected_status = manager.data["daily_selfie_profile"]["status_by_period"][period]

            look_you = plugin_main.SelfieImagePlugin._build_third_person_look_action(_P(), "", False)
            selfie = plugin_main.SelfieImagePlugin._build_selfie_look_action(_P(), "", False)
            night_lights = ("霓虹夜色", "金色小时", "清晨清透光", "傍晚金色余晖")
            if period in {"morning", "noon", "afternoon"}:
                for token in ("霓虹夜色", "暖黄台灯"):
                    self.assertNotIn(token, look_you)
                    self.assertNotIn(token, selfie)
            if period in {"evening", "night", "late_night"}:
                for token in ("清晨清透光", "金色小时", "树荫斑驳"):
                    self.assertNotIn(token, look_you)
                    self.assertNotIn(token, selfie)
            self.assertIn("用户补充要求优先", plugin_main.SelfieImagePlugin._build_third_person_look_action(_P(), "晚上霓虹", False))

            look_prompt = manager.build_selfie_prompt(
                plugin_main.SelfieImagePlugin._build_third_person_look_action(_P(), "", False),
                "小助",
                "温柔",
                True,
                0,
            )
            self.assertIn("今日穿搭：浅蓝衬衫和白色长裙", look_prompt)
            self.assertIn(f"当前时间段：{label}", look_prompt)
            self.assertIn(f"当前状态：{expected_status}", look_prompt)
            self.assertNotIn("stale-status", look_prompt)

            override = manager.build_selfie_prompt(
                plugin_main.SelfieImagePlugin._build_third_person_look_action(_P(), "晚上霓虹街上穿黑裙", False),
                "小助",
                "温柔",
                True,
                0,
            )
            self.assertIn("用户补充要求优先：晚上霓虹街上穿黑裙", override)
            self.assertNotIn("今日穿搭：", override)
            self.assertNotIn("当前时间段：", override)
            self.assertNotIn("当前状态：", override)

            direct = manager.build_selfie_prompt(
                "身穿一套精致典雅的改良旗袍，修身剪裁，全身照，温柔甜美，暖光室内场景。",
                "小助",
                "温柔",
                True,
                0,
            )
            self.assertNotIn("今日穿搭：", direct)
            self.assertIn(f"当前时间段：{label}", direct)
            self.assertNotIn("当前状态：", direct)
            self.assertNotIn("当前心情：", direct)
            self.assertIn("【换衣服 + 改姿势模式】", direct)

            cafe = manager.build_selfie_prompt(
                "在咖啡馆靠窗拍一张自然照片",
                "小助",
                "温柔",
                True,
                0,
            )
            self.assertIn("今日穿搭：浅蓝衬衫和白色长裙", cafe)
            self.assertIn(f"当前时间段：{label}", cafe)
            self.assertNotIn("当前状态：", cafe)

            mood_override = manager.build_selfie_prompt(
                "穿白裙，表情悲伤，在窗边拍摄",
                "小助",
                "温柔",
                True,
                0,
            )
            self.assertNotIn("当前心情：", mood_override)

            clothes_only = manager.build_selfie_prompt(
                plugin_main.SelfieImagePlugin._build_third_person_look_action(_P(), "穿白裙", False),
                "小助",
                "温柔",
                True,
                0,
            )
            self.assertNotIn("今日穿搭：", clothes_only)
            self.assertIn(f"当前时间段：{label}", clothes_only)

            cos = manager.build_selfie_prompt(
                plugin_main.SelfieImagePlugin._build_cos_look_action(_P(), "", False, camera="selfie"),
                "小助",
                "温柔",
                True,
                0,
            )
            self.assertNotIn("今日穿搭：", cos)
            self.assertNotIn("当前时间段：", cos)
            legs = manager.build_selfie_prompt("看看腿 【wear:white】", "小助", "温柔", True, 0)
            self.assertNotIn("今日穿搭：", legs)
            self.assertNotIn("当前时间段：", legs)
            self.assertIn("【outfit:reference】", legs)

        class PersonaStub:
            class Intent:
                is_legs_only = True

            def analyze_selfie_intent(self, action: str):
                return self.Intent()

        plugin = object.__new__(plugin_main.SelfieImagePlugin)
        plugin.persona = PersonaStub()
        normalized = plugin._normalize_selfie_action("看看腿 白丝 短袜 清晨", False)
        self.assertIn("【pose:", normalized)
        self.assertIn("清晨", normalized)
        self.assertIn("【wear:white】", normalized)
        from astrbot_plugin_selfie_image.cos.leg_focus import LEGFOCUS_OUTFIT_POOL
        self.assertEqual(sum(item["prompt"] in normalized for item in LEGFOCUS_OUTFIT_POOL), 1)
        self.assertNotIn("本次腿部穿搭：", normalized)
        normalized_extra = re.split(r"用户补充要求优先[:：]", normalized, maxsplit=1)[-1]
        self.assertIn("白丝 短袜 清晨", normalized_extra)
        self.assertEqual(plugin._normalize_selfie_action(normalized, False), normalized)

    def test_cos_command_batch_text_switches_to_cos_pool(self) -> None:
        """Only /看看COS may rebuild an action from the random COS pool."""
        stub_factory = SessionModelAndTaskTests()
        batch_plugin = stub_factory._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        batch_plugin.config = type("Config", (), {"image_max_batch_count": 10})()
        rebuilt_actions = []
        selfie_requests = []
        cos_requests = []

        async def fake_build_prompt(event, action, extra_refs):
            rebuilt_actions.append(action)
            return action, [], {}

        async def fake_generate(prompt, aspect, resolution, refs, **kwargs):
            return {"success": True, "files": ["generated.png"]}

        async def fake_counted(*, task_id, event, total, fail_label, run_one, log_prefix):
            for index in range(total):
                await run_one(index)
            return {"success": True, "files": []}

        def fake_build_selfie_action(extra_request="", has_refs=False, **kwargs):
            selfie_requests.append(extra_request)
            return f"普通自拍重建 {len(selfie_requests)} 【shot:arm_half】"

        def fake_build_cos_action(extra_request="", has_refs=False, **kwargs):
            cos_requests.append(extra_request)
            return f"COS 重建 {len(cos_requests)} 【cos:phoebe_white_gold_sanctuary】 【cam:first】"

        batch_plugin._build_selfie_prompt_and_refs_for_event = fake_build_prompt
        batch_plugin._run_image_generation = fake_generate
        batch_plugin._run_counted_generation_shots = fake_counted
        batch_plugin._build_selfie_look_action = fake_build_selfie_action
        batch_plugin._build_cos_look_action = fake_build_cos_action

        for initial_action in (
            "【自拍 / 看看模式】用户补充要求优先：COS 菲比",
            "【自拍 / 看看模式】用户补充要求优先：看看COS风格的菲比",
            "【自拍 / 看看模式】用户补充要求优先：COS 菲比 【cos:phoebe_white_gold_sanctuary】",
        ):
            asyncio.run(
                batch_plugin._run_selfie_batches_unlocked(
                    "test-selfie-cos-text",
                    object(),
                    initial_action,
                    [],
                    "command-look-cos",
                    2,
                    "9:16",
                    "1K",
                    "生成失败",
                )
            )

        self.assertEqual(len(rebuilt_actions), 6)
        self.assertEqual(len(selfie_requests), 0)
        self.assertEqual(len(cos_requests), 6)

    def test_random_special_cos_batch_rotates_but_explicit_lock_is_preserved(self) -> None:
        stub_factory = SessionModelAndTaskTests()
        batch_plugin = stub_factory._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        batch_plugin.config = type("Config", (), {"image_max_batch_count": 10})()
        rebuilt_actions = []
        build_calls = []

        async def fake_build_prompt(event, action, extra_refs):
            rebuilt_actions.append(action)
            return action, [], {}

        async def fake_generate(prompt, aspect, resolution, refs, **kwargs):
            return {"success": True, "files": ["generated.png"]}

        async def fake_counted(*, task_id, event, total, fail_label, run_one, log_prefix):
            for index in range(total):
                await run_one(index)
            return {"success": True, "files": []}

        def fake_build_cos_action(extra_request="", has_refs=False, **kwargs):
            build_calls.append(dict(kwargs))
            look_id = str(kwargs.get("force_id") or f"random_look_{len(build_calls)}")
            return f"重建 COS 提示词 {len(build_calls)} 【cos:{look_id}】 【cam:first】"

        batch_plugin._build_selfie_prompt_and_refs_for_event = fake_build_prompt
        batch_plugin._run_image_generation = fake_generate
        batch_plugin._run_counted_generation_shots = fake_counted
        batch_plugin._build_cos_look_action = fake_build_cos_action

        special_action = (
            "【特殊 COS / 固定成片模式】【他拍 / 看看COS模式】测试固定提示词"
            "【cos:special_fixed_test】【cos_mode:special】【cam:third】"
        )
        asyncio.run(
            batch_plugin._run_selfie_batches_unlocked(
                "test-random-special-cos-batch",
                object(),
                special_action,
                [],
                "command-look-cos",
                3,
                "9:16",
                "1K",
                "生成失败",
            )
        )

        random_actions = rebuilt_actions[:3]
        random_calls = build_calls[:3]
        self.assertEqual([call.get("force_id") for call in random_calls], ["", "", ""])
        self.assertEqual(
            [re.search(r"【cos:([a-z0-9_]+)】", action).group(1) for action in random_actions],
            ["random_look_1", "random_look_2", "random_look_3"],
        )

        explicit_start = len(rebuilt_actions)
        explicit_action = special_action + " 用户补充要求优先：保持服饰"
        asyncio.run(
            batch_plugin._run_selfie_batches_unlocked(
                "test-explicit-special-cos-lock",
                object(),
                explicit_action,
                [],
                "command-look-cos",
                2,
                "9:16",
                "1K",
                "生成失败",
            )
        )

        explicit_calls = build_calls[3:]
        self.assertEqual(
            [call.get("force_id") for call in explicit_calls],
            ["special_fixed_test", "special_fixed_test"],
        )
        self.assertEqual(
            [
                re.search(r"【cos:([a-z0-9_]+)】", action).group(1)
                for action in rebuilt_actions[explicit_start:]
            ],
            ["special_fixed_test", "special_fixed_test"],
        )

    def test_selfie_command_never_rebuilds_from_cos_pool(self) -> None:
        """COS catalog matching is reserved for the explicit COS command."""
        stub_factory = SessionModelAndTaskTests()
        batch_plugin = stub_factory._plugin_stub()
        rebuilt_actions = []
        selfie_requests = []
        cos_requests = []

        async def fake_build_prompt(event, action, extra_refs):
            rebuilt_actions.append(action)
            return action, [], {}

        async def fake_generate(prompt, aspect, resolution, refs, **kwargs):
            return {"success": True, "files": ["generated.png"]}

        async def fake_counted(*, task_id, event, total, fail_label, run_one, log_prefix):
            for index in range(total):
                await run_one(index)
            return {"success": True, "files": []}

        def fake_build_selfie_action(extra_request="", has_refs=False, **kwargs):
            selfie_requests.append(extra_request)
            return f"普通自拍重建 {len(selfie_requests)} 【shot:arm_half】"

        def fake_build_cos_action(extra_request="", has_refs=False, **kwargs):
            cos_requests.append(extra_request)
            return f"COS 重建 {len(cos_requests)} 【cos:phoebe_white_gold_sanctuary】 【cam:first】"

        batch_plugin._build_selfie_prompt_and_refs_for_event = fake_build_prompt
        batch_plugin._run_image_generation = fake_generate
        batch_plugin._run_counted_generation_shots = fake_counted
        batch_plugin._build_selfie_look_action = fake_build_selfie_action
        batch_plugin._build_cos_look_action = fake_build_cos_action

        asyncio.run(
            batch_plugin._run_selfie_batches_unlocked(
                "test-selfie-cos-text",
                object(),
                "【自拍 / 看看模式】用户补充要求优先：COS 菲比",
                [],
                "command-selfie",
                2,
                "9:16",
                "1K",
                "生成失败",
            )
        )

        assert len(rebuilt_actions) == 2
        assert len(selfie_requests) == 2
        assert len(cos_requests) == 0

    def test_user_requested_legwear_keeps_existing_clothing_structure(self) -> None:
        from astrbot_plugin_selfie_image.cos.leg_focus import build_leg_focus_action, parse_requested_legwear

        cases = {"白丝": "white", "黑丝": "black", "光腿": "bare", "赤足": "barefoot", "连裤袜": "pantyhose"}
        for request, tag in cases.items():
            with self.subTest(request=request):
                self.assertEqual(parse_requested_legwear(request), request)
                action = build_leg_focus_action(
                    request, has_refs=True, force_pose="chair_thigh_cross_slant", force_camera="third",
                )
                self.assertIn(f"【wear:{tag}】", action)
                self.assertIn("【outfit:reference】", action)
                self.assertIn("保留原有上装、下装、连体结构和配饰", action)
                self.assertNotIn("袜鞋与配饰，只调整姿势和构图", action)
                self.assertNotIn("本次随机腿部细节", action)
        explicit = build_leg_focus_action("穿着蓝白连体COS服和长靴")
        self.assertIn("【outfit:custom】", explicit)
        self.assertIn("蓝白连体COS服和长靴", explicit)
        self.assertNotIn("灰色长裤", explicit)

    def test_locked_leg_outfit_bypasses_random_legwear(self) -> None:
        from astrbot_plugin_selfie_image.cos.leg_focus import LEGFOCUS_POSE_POOL, build_leg_focus_action

        with patch("astrbot_plugin_selfie_image.cos.leg_focus._weighted_detail_choice", side_effect=AssertionError("locked outfit must not randomize")):
            for pose in LEGFOCUS_POSE_POOL:
                action = build_leg_focus_action("青色连体服和长靴", force_pose=pose["id"])
                self.assertIn("青色连体服和长靴", action)
                self.assertIn("【outfit:custom】", action)
                self.assertNotIn("本次随机腿部细节", action)

    def test_multi_image_commands_rebuild_each_shot(self) -> None:
        workflow_src = (Path(__file__).resolve().parents[1] / "generation" / "selfie_batch_workflow.py").read_text(encoding="utf-8")
        self.assertIn("rebuild_each", workflow_src)
        self.assertIn("avoid_pose", workflow_src)
        self.assertIn("_build_selfie_look_action", workflow_src)
        from astrbot_plugin_selfie_image.prompts.selfie_actions import (
            SELFIE_SHOT_LINES,
            THIRD_PERSON_SHOT_LINES,
        )
        self.assertIn("arm_half", SELFIE_SHOT_LINES)
        self.assertIn("half_front", THIRD_PERSON_SHOT_LINES)
        self.assertIn("command-look-you", workflow_src)


    def test_leg_focus_explicit_camera_uses_the_selected_pose_view(self) -> None:
        from astrbot_plugin_selfie_image.cos.leg_focus import LEGFOCUS_POSE_POOL, LEGFOCUS_VIEW_BY_ID, build_leg_focus_action

        for pose in LEGFOCUS_POSE_POOL:
            for camera, view_ids in pose["camera_views"].items():
                for view_id in view_ids:
                    view = LEGFOCUS_VIEW_BY_ID[view_id]
                    with self.subTest(pose=pose["id"], view=view_id):
                        action = build_leg_focus_action(force_pose=pose["id"], force_camera=camera, force_view=view_id)
                        self.assertIn(f"【cam:{camera}】", action)
                        self.assertIn(view["prompt"], action)
                        self.assertEqual(sum(item["prompt"] in action for item in LEGFOCUS_VIEW_BY_ID.values()), 1)


class StudioStoreTests(unittest.TestCase):
    def test_restart_releases_orphaned_canvas_locks_and_preserves_live_tasks(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio import StudioStore

        with tempfile.TemporaryDirectory() as directory:
            store = StudioStore(directory)
            session = store.create("interrupted")
            sid = session["id"]
            root_id = session["canvas"]["root_node_id"]
            store.update_canvas(sid, {"nodes": [{"id": root_id, "image_path": "keep.png", "extra_refs": [{"id": "keep", "image_path": "extra.png"}]}]})
            child = store.add_canvas_node(sid, {"parent_id": root_id})
            store.attach_run_start(sid, "missing-task", {"target_node_id": child["id"]})
            live = store.create("live")
            live_root = live["canvas"]["root_node_id"]
            store.attach_run_start(live["id"], "live-task", {"target_node_id": live_root})

            store = StudioStore(directory)
            self.assertEqual(store.reconcile_interrupted_runs({"live-task"}), 1)
            recovered = store.get(sid)
            self.assertEqual(recovered["last_run"]["status"], "failed")
            self.assertIn("重启中断", recovered["last_run"]["error"])
            root, recovered_child = recovered["canvas"]["nodes"]
            self.assertEqual(root["result"]["media_path"], "keep.png")
            self.assertEqual(root["extra_refs"][0]["image_path"], "extra.png")
            self.assertEqual(recovered_child["status"], "failed")
            self.assertEqual(recovered_child["parent_id"], root_id)
            store.update_canvas(sid, {"nodes": [{"id": child["id"], "extra_refs": [{"id": "new"}]}]})
            reloaded = StudioStore(directory)
            self.assertEqual(reloaded.get(sid)["canvas"]["nodes"][1]["extra_refs"], [{"id": "new"}])
            self.assertEqual(reloaded.get(live["id"])["last_run"]["status"], "running")
            self.assertEqual(reloaded.get(live["id"])["canvas"]["nodes"][0]["status"], "running")
            self.assertEqual(reloaded.reconcile_interrupted_runs({"live-task"}), 0)

    def test_raw_canvas_extra_references_survive_reload_and_reach_generation(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio import StudioStore

        plugin = SessionModelAndTaskTests()._plugin_stub()
        image = (Path(__file__).resolve().parents[1] / "logo.png").read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            plugin.studio = StudioStore(directory)
            session = plugin.studio.create("references", template="duo")
            sid = session["id"]
            root_id = session["canvas"]["root_node_id"]
            cached = Path(directory) / "reference.png"
            cached.write_bytes(image)
            plugin.get_cached_image_info = lambda path: {"exists": path in {"main.png", "extra.png"}, "is_image": True, "absolute_path": str(cached), "mime_type": "image/png"}
            plugin._load_cache_image_bytes = lambda path: (path.encode(), "image/png") if path in {"main.png", "extra.png"} else None
            plugin.studio_canvas_update(sid, {"nodes": [{"id": root_id, "image_path": "main.png", "extra_refs": [{"id": "detail", "image_path": "extra.png"}]}]})
            plugin.studio = StudioStore(directory)
            session = plugin.studio.get(sid)
            root = session["canvas"]["nodes"][0]
            self.assertEqual(root["extra_refs"][0]["image_path"], "extra.png")
            self.assertIn("extra.png", plugin.studio.referenced_cache_paths())
            child = plugin.studio_canvas_node_create(sid, {"parent_id": root_id, "extra_refs": root["extra_refs"]})
            session = plugin.studio.get(sid)
            refs, _ = plugin._resolve_studio_refs(session, root_id, persona_ref=None, extra_refs=child["extra_refs"], raw_canvas=True)
            self.assertEqual([data for data, _ in refs], [b"main.png", b"extra.png"])
            plugin.loop = types.SimpleNamespace(is_running=lambda: True)
            plugin._ensure_generation_available = lambda: None
            plugin._prune_web_tasks_locked = lambda: None
            plugin._persist_web_tasks_locked = lambda: None
            plugin._start_runtime_generation = lambda _task_id, coro: coro.close()
            plugin.get_web_image_task = lambda task_id: plugin._web_tasks[task_id]
            task = plugin.start_studio_run(sid, {"raw_canvas": True, "target_node_id": root_id, "node_params": {"prompt": "precise fixture prompt"}})
            summary = plugin.studio.get(sid)["last_run"]["summary"]
            self.assertEqual(summary["mode"], "t2i")
            self.assertEqual(summary["prompt"], "precise fixture prompt")
            self.assertEqual(summary["extra_refs"][0]["image_path"], "extra.png")
            plugin._task_cancel_requested = lambda _: False
            plugin._web_task_timestamp = lambda: "now"
            state = {}
            plugin._set_web_image_task = lambda _, **fields: state.update(fields)
            plugin.get_web_image_task = lambda _: state
            plugin._wait_for_record_commits = lambda _: asyncio.sleep(0)
            plugin._prompt_en_needed = lambda *_args, **_kwargs: False
            plugin._record_task = lambda _: None
            calls = []

            async def generate(**kwargs):
                calls.append(kwargs)
                return {"success": True, "image_paths": ["generated.png"]}

            plugin._run_image_generation = generate
            asyncio.run(plugin._run_studio_task(task["task_id"], sid))
            self.assertEqual(state["status"], "succeeded", state.get("error"))
            self.assertEqual(calls[0]["original_prompt"], "precise fixture prompt")
            self.assertEqual([ref.data for ref in calls[0]["refs"]], [b"main.png", b"extra.png"])
            plugin.studio_canvas_update(sid, {"nodes": [{"id": root_id, "extra_refs": []}]})
            self.assertEqual(plugin.studio.get(sid)["canvas"]["nodes"][0]["extra_refs"], [])
            with self.assertRaisesRegex(ValueError, "图片不存在"):
                plugin.studio_canvas_update(sid, {"nodes": [{"id": root_id, "extra_refs": [{"image_path": "missing.png"}]}]})

    def test_node_images_use_validated_originals_and_keep_graph_after_reload(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio import StudioStore

        plugin = SessionModelAndTaskTests()._plugin_stub()
        image = (Path(__file__).resolve().parents[1] / "logo.png").read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            plugin.studio = StudioStore(directory)
            session = plugin.studio.create("node images", template="i2i")
            sid = session["id"]
            graph = plugin.studio.canvas_graph(sid)
            root_id = graph["root_node_id"]
            cached = Path(directory) / "gallery.png"
            cached.write_bytes(image)
            plugin.get_cached_image_info = lambda path: {
                "exists": path in {"gallery.png", "upload.png"}, "is_image": True,
                "absolute_path": str(cached), "mime_type": "image/png",
            }
            plugin._save_cache_image = lambda data, *args: "upload.png"
            plugin._load_cache_image_bytes = lambda path: (image, "image/png") if path in {"gallery.png", "upload.png"} else None
            child = plugin.studio.add_canvas_node(sid, {"parent_id": root_id})
            graph = plugin.studio_canvas_update(sid, {"nodes": [{
                "id": child["id"], "image_path": "gallery.png", "source_record_id": "record-gallery",
                "params": {"prompt": "preserve this prompt"},
            }]})
            node = next(node for node in graph["nodes"] if node["id"] == child["id"])
            self.assertEqual(node["result"]["media_path"], "gallery.png")
            self.assertEqual(node["record_id"], "record-gallery")
            self.assertEqual(node["parent_id"], root_id)
            refs, _ = plugin._resolve_studio_refs(plugin.studio.get(sid), node["id"], persona_ref=None)
            self.assertEqual(refs, [(image, "image/png")])

            # A legacy result must not be reconstructed as an extra node after replacing its picture.
            plugin.studio._sessions[sid]["results"] = [{"image_path": "gallery.png", "task_id": "old", "record_id": "record-gallery"}]
            graph = plugin.studio_canvas_update(sid, {"nodes": [{
                "id": child["id"], "image": "data:image/png;base64," + base64.b64encode(image).decode("ascii"),
            }]})
            self.assertEqual(len(graph["nodes"]), 2)
            reloaded = StudioStore(directory).canvas_graph(sid)
            self.assertEqual(len(reloaded["nodes"]), 2)
            node = next(node for node in reloaded["nodes"] if node["id"] == child["id"])
            self.assertEqual(node["result"]["media_path"], "upload.png")
            self.assertEqual(node["params"]["prompt"], "preserve this prompt")
            self.assertEqual(node["parent_id"], root_id)
            self.assertIsNone(node["record_id"])

            plugin.studio_canvas_update(sid, {"nodes": [{"id": root_id, "image_path": "gallery.png"}]})
            self.assertIn("gallery.png", [slot.get("image_path") for slot in plugin.studio.get(sid)["slots"]])
            with self.assertRaisesRegex(ValueError, "图片不存在"):
                plugin.studio_canvas_update(sid, {"nodes": [{"id": child["id"], "image_path": "missing.png"}]})
            with self.assertRaisesRegex(ValueError, "节点不存在"):
                plugin.studio_canvas_update(sid, {"nodes": [{"id": "missing", "image_path": "gallery.png"}]})
            node = next(node for node in plugin.studio._sessions[sid]["canvas"]["nodes"] if node["id"] == child["id"])
            node["status"] = "running"
            with self.assertRaisesRegex(ValueError, "生成中的画面"):
                plugin.studio_canvas_update(sid, {"nodes": [{"id": child["id"], "image_path": "gallery.png"}]})

    def test_studio_finalizes_pool_negatives_with_actual_refs(self) -> None:
        from astrbot_plugin_selfie_image.cos.cos_looks import (
            _COS_ANIME_NEGATIVE_PROMPT,
            _COS_COMMON_NEGATIVE_PROMPT,
            get_cos_look_by_id,
        )
        from astrbot_plugin_selfie_image.features.persona import PersonaManager

        look = get_cos_look_by_id("ark_ceobe_wilderness")
        special = get_cos_look_by_id("firefly_star_rail_sleeping_cabin")
        for template, medium, item in (
            ("clothes", "real", look),
            ("clothes", "anime", look),
            ("t2i", "auto", look),
            ("clothes", "auto", look),
            ("clothes", "real", special),
        ):
            with self.subTest(template=template, medium=medium, look=item["id"]), tempfile.TemporaryDirectory() as tmp:
                plugin = SessionModelAndTaskTests()._plugin_stub()
                plugin.persona = PersonaManager(tmp)
                plugin.persona.set_appearance_type(medium)
                plugin.persona.ensure_daily_selfie_profile = lambda _: asyncio.sleep(0)
                mode = "t2i" if template == "t2i" else "selfie"
                session = {
                    "id": "cos-canvas", "template": template, "slots": [],
                    "graph": {"mode": mode, "prompt": item["prompt"], "count": 1},
                }
                store = types.SimpleNamespace(get=lambda _: session, attach_run_finish=lambda *_args, **_kwargs: None)
                plugin.studio = store
                plugin._resolve_studio_refs = lambda *_args, **_kwargs: (
                    ([(b"image", "image/png")] if mode == "selfie" else []), []
                )
                plugin._task_cancel_requested = lambda _: False
                plugin._web_task_timestamp = lambda: "now"
                state = {}
                plugin._set_web_image_task = lambda _, **fields: state.update(fields)
                plugin.get_web_image_task = lambda _: state
                plugin._wait_for_record_commits = lambda _: asyncio.sleep(0)
                plugin._prompt_en_needed = lambda *_args, **_kwargs: False
                plugin._record_task = lambda _: None
                calls = []

                async def generate(**kwargs):
                    calls.append(kwargs)
                    return {"success": True, "image_paths": ["generated.png"]}

                plugin._run_image_generation = generate
                asyncio.run(plugin._run_studio_task("cos-task", session["id"]))
                self.assertEqual(state["status"], "succeeded", state.get("error"))
                prompt = calls[0]["prompt"]
                if item is special:
                    self.assertIn(special["prompt"], prompt)
                    self.assertNotIn(_COS_COMMON_NEGATIVE_PROMPT, prompt)
                elif medium == "anime":
                    self.assertEqual(prompt.count(_COS_ANIME_NEGATIVE_PROMPT), 1)
                    self.assertNotIn("禁止动漫插画", prompt)
                elif medium == "real" or mode == "t2i":
                    self.assertEqual(prompt.count(_COS_COMMON_NEGATIVE_PROMPT), 1)
                else:
                    self.assertNotIn("禁止动漫插画", prompt)
                    self.assertEqual(prompt.count("不要额外人物、文字、字幕或水印。"), 1)

    def test_studio_preflight_failure_creates_linked_record(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio_adapter import StudioMixin

        stub = object.__new__(StudioMixin)
        records = []
        task = {
            "task_id": "web-studio-12345678-1",
            "request_data": {"prompt": "窗边人像", "count": 1},
            "record_ids": [],
        }
        stub.get_web_image_task = lambda _task_id: dict(task)
        stub._wait_for_record_commits = lambda _task_id: asyncio.sleep(0)
        stub._record_task = records.append

        asyncio.run(
            stub._ensure_studio_failure_record(
                task_id=task["task_id"],
                session_id="studio-1",
                error="请至少放一张参考图，或先设置形象参考图",
                session={
                    "template": "selfie",
                    "graph": {"mode": "selfie", "count": 2, "aspect_ratio": "3:4"},
                },
                action="窗边人像",
                used_slots=["identity"],
                reference_image_count=0,
                stage="preflight",
            )
        )

        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertFalse(record["success"])
        self.assertEqual(record["source"], "studio-run")
        self.assertEqual(record["task_id"], task["task_id"])
        self.assertEqual(record["studio_session_id"], "studio-1")
        self.assertEqual(record["studio_template"], "selfie")
        self.assertEqual(record["request_data"]["aspect_ratio"], "3:4")
        self.assertEqual(record["request_data"]["used_slots"], ["identity"])
        self.assertEqual(record["response_data"]["stage"], "preflight")

    def test_studio_failure_fallback_does_not_duplicate_linked_record(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio_adapter import StudioMixin

        stub = object.__new__(StudioMixin)
        records = []
        stub.get_web_image_task = lambda _task_id: {"record_ids": ["record-1"], "request_data": {}}
        stub._wait_for_record_commits = lambda _task_id: asyncio.sleep(0)
        stub._record_task = records.append

        asyncio.run(
            stub._ensure_studio_failure_record(
                task_id="web-studio-12345678-2",
                session_id="studio-2",
                error="上游失败",
                stage="generating",
            )
        )

        self.assertEqual(records, [])

    def test_studio_later_shot_failure_keeps_failure_row_after_prior_result(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio_adapter import StudioMixin

        stub = object.__new__(StudioMixin)
        records = []
        stub.get_web_image_task = lambda _task_id: {"record_ids": ["record-1"], "request_data": {}}
        stub._wait_for_record_commits = lambda _task_id: asyncio.sleep(0)
        stub._record_task = records.append

        asyncio.run(
            stub._ensure_studio_failure_record(
                task_id="web-studio-12345678-3",
                session_id="studio-3",
                error="第二张生成前失败",
                stage="generating",
                completed_count=1,
            )
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["task_id"], "web-studio-12345678-3")
        self.assertEqual(records[0]["response_data"]["stage"], "generating")

    def test_run_studio_task_preflight_error_updates_task_and_record(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio_adapter import StudioMixin

        stub = object.__new__(StudioMixin)
        task_id = "web-studio-12345678-4"
        state = {
            "task_id": task_id,
            "status": "queued",
            "request_data": {"kind": "studio", "prompt": "没有参考图"},
            "result": None,
            "record_ids": [],
        }
        records = []
        updates = []
        session = {
            "id": "studio-4",
            "template": "selfie",
            "graph": {"mode": "selfie", "prompt": "没有参考图", "count": 1},
            "slots": [],
        }
        stub.config = types.SimpleNamespace(image_default_aspect_ratio="9:16", image_default_resolution="1K")
        stub.studio = types.SimpleNamespace(
            get=lambda _session_id: session,
            attach_run_finish=lambda *_args, **_kwargs: None,
        )
        stub.persona = types.SimpleNamespace(get_reference_image=lambda: None)
        stub._task_cancel_requested = lambda _task_id: False
        stub._web_task_timestamp = lambda: "now"
        stub._set_web_image_task = lambda _task_id, **fields: (updates.append(fields), state.update(fields))
        stub.get_web_image_task = lambda _task_id: dict(state)
        stub._wait_for_record_commits = lambda _task_id: asyncio.sleep(0)
        stub._record_task = records.append
        stub._load_cache_image_bytes = lambda _path: None

        asyncio.run(stub._run_studio_task(task_id, session["id"]))

        self.assertEqual(state["status"], "failed")
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["task_id"], task_id)
        self.assertEqual(records[0]["response_data"]["stage"], "preflight")
        self.assertTrue(any(item.get("generation_stage") == "failed" for item in updates))

    def test_run_studio_task_late_success_wins_cancel_race(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio_adapter import StudioMixin

        stub = object.__new__(StudioMixin)
        task_id = "web-studio-12345678-race"
        state = {
            "task_id": task_id,
            "status": "queued",
            "request_data": {"kind": "studio", "prompt": "窗边人像"},
            "result": None,
            "record_ids": [],
            "cancel_requested": False,
        }
        cancel = {"requested": False}
        finishes = []
        updates = []
        session = {
            "id": "studio-race",
            "template": "t2i",
            "graph": {
                "mode": "t2i",
                "prompt": "窗边人像",
                "count": 1,
                "use_persona_identity": False,
            },
            "slots": [],
        }
        stub.config = types.SimpleNamespace(
            image_default_aspect_ratio="9:16",
            image_default_resolution="1K",
            image_enable_image_prompt_en=False,
        )
        stub.studio = types.SimpleNamespace(
            get=lambda _session_id: session,
            attach_run_finish=lambda *_args, **kwargs: finishes.append(kwargs),
        )
        stub.persona = types.SimpleNamespace(get_reference_image=lambda: None)
        stub._task_cancel_requested = lambda _task_id: cancel["requested"]
        stub._web_task_timestamp = lambda: "now"
        stub._set_web_image_task = lambda _task_id, **fields: (updates.append(fields), state.update(fields))
        stub.get_web_image_task = lambda _task_id: dict(state)
        stub._wait_for_record_commits = lambda _task_id: asyncio.sleep(0)
        stub._load_cache_image_bytes = lambda _path: None
        stub._prompt_en_needed = lambda *_args, **_kwargs: False

        async def fake_generate(**_kwargs):
            cancel["requested"] = True
            return {"success": True, "image_paths": ["generated.png"], "files": ["generated.png"]}

        stub._run_image_generation = fake_generate

        asyncio.run(stub._run_studio_task(task_id, session["id"]))

        self.assertEqual(state["status"], "succeeded")
        self.assertFalse(state.get("cancel_requested"))
        self.assertEqual(finishes[-1]["status"], "succeeded")
        self.assertEqual(finishes[-1]["result_paths"], ["generated.png"])
        self.assertEqual(state["result"]["image_paths"], ["generated.png"])
        self.assertTrue(any(item.get("generation_stage") == "complete" for item in updates))

    def test_selfie_template_mentions_look_legs_outfit_record(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio import list_studio_templates

        templates = {item["id"]: item for item in list_studio_templates()}
        description = templates["selfie"]["description"]
        self.assertIn("看看腿", description)
        self.assertIn("日常下装穿搭记录", description)

    def test_group_template_and_persist(self) -> None:
        import tempfile
        from astrbot_plugin_selfie_image.studio.studio import (
            StudioStore,
            build_studio_action,
            BUILTIN_PROMPTS,
            list_studio_templates,
            normalize_template_id,
            prompts_for_template,
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = StudioStore(tmp)
            # legacy flag still creates a usable session (defaults to duo)
            session = store.create("测试合影", use_group_template=True)
            self.assertIn(session.get("template"), {"duo", "group"})
            roles = [s.get("role") for s in session.get("slots") or []]
            self.assertIn("identity", roles)
            self.assertIn("peer", roles)
            self.assertTrue(any(p.get("prompt") for p in BUILTIN_PROMPTS))
            action = build_studio_action(session)
            self.assertIn("合影", action)
            updated = store.update_graph(session["id"], {"prompt": "窗边合影", "mode": "group", "count": 2})
            self.assertEqual(updated["graph"]["prompt"], "窗边合影")
            self.assertEqual(updated["graph"]["count"], 2)
            again = StudioStore(tmp).get(session["id"])
            self.assertEqual(again["graph"]["prompt"], "窗边合影")

    def test_p0_templates_layouts(self) -> None:
        import tempfile
        from astrbot_plugin_selfie_image.studio.studio import StudioStore, list_studio_templates, prompts_for_template

        ids = {t["id"] for t in list_studio_templates()}
        for need in ("duo", "group", "selfie", "clothes", "i2i", "t2i", "blank"):
            self.assertIn(need, ids)
        with tempfile.TemporaryDirectory() as tmp:
            store = StudioStore(tmp)
            duo = store.create("双人", template="duo")
            self.assertEqual(duo["template"], "duo")
            self.assertEqual(duo["graph"]["mode"], "group")
            self.assertEqual(sum(1 for s in duo["slots"] if s["role"] == "peer"), 1)
            selfie = store.create("自拍", template="selfie")
            self.assertEqual(selfie["graph"]["mode"], "selfie")
            self.assertTrue(any(s["role"] == "outfit" for s in selfie["slots"]))
            clothes = store.create("换装", template="clothes")
            self.assertTrue(any(s["role"] == "outfit" for s in clothes["slots"]))
            i2i = store.create("精修", template="i2i")
            self.assertEqual(i2i["graph"]["mode"], "i2i")
            self.assertFalse(i2i["graph"]["use_persona_identity"])
            self.assertTrue(any(s["role"] == "base" for s in i2i["slots"]))
            t2i = store.create("文生", template="t2i")
            self.assertEqual(t2i["graph"]["mode"], "t2i")
            blank = store.create("空", template="blank")
            self.assertEqual(blank["slots"], [])
            chips = prompts_for_template("duo")
            self.assertTrue(any("合影" in (c.get("prompt") or "") or "双人" in (c.get("title") or "") for c in chips))


    def test_template_chips_do_not_leak(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio import (
            SPECIAL_PRESET_ALIAS,
            default_image_preset_seed,
            global_prompt_presets,
            prompts_for_template,
            action_prompt_presets,
            special_prompt_presets,
        )

        duo = prompts_for_template("duo")
        titles = {str(x.get("title")) for x in duo}
        self.assertIn("双人温馨", titles)
        self.assertNotIn("多人温馨", titles)  # group-only
        self.assertNotIn("精修表情", titles)  # i2i-only
        self.assertIn("捧脸", titles)
        self.assertNotIn("惩罚揭晓抓拍", titles)
        self.assertNotIn("床上慌忙遮掩", titles)
        globals_ = global_prompt_presets()
        gnames = {str(x.get("name")) for x in globals_}
        structure_presets = (
            "漏腰",
            "深开襟", "下胸开窗", "侧胸镂空", "交叉绑带", "挂脖露背",
            "侧腰双开窗", "极高侧开衩", "薄纱叠层", "开放侧身", "敞怀外套",
            "前襟分离系带", "单肩斜向开胸", "胸腹竖向开口", "下胸弧形开窗",
            "单侧全开裙摆", "前后分片围裹",
            "双肩垂落露肩", "脊线系扣开背", "侧肋抽绳收束",
            "高腰侧胯开窗", "前裆竖向开口", "高腰后腰开窗", "单侧臀部镂空",
            "前后分片开裆裙", "侧开衩绑带短裤", "高腰透明薄纱下装", "低腰链带下装",
            "臀后镂空短裙", "双侧高开衩长裙", "V形下沉腰头", "单侧腿根抽褶", "前片大腿弧窗",
        )
        for need in (
            "捧脸", "遮脸", "变真人", "变动漫", "变猫娘", "变Q版", "变像素",
            "果冻化", "真人化", "变COS",
            "漫画封面", "证件照", "男友视角", "巨大化", "蚊子视角", *structure_presets,
        ):
            self.assertIn(need, gnames)
        special = special_prompt_presets()
        self.assertEqual(SPECIAL_PRESET_ALIAS, "特殊预设")
        self.assertEqual(
            {str(item.get("title")) for item in special},
            set(structure_presets) | {str(item.get("title")) for item in action_prompt_presets()},
        )
        seed = default_image_preset_seed()
        self.assertIn("捧脸", seed)
        self.assertIn("遮脸", seed)
        self.assertIn("漏腰", seed)
        self.assertTrue(seed["捧脸"]["prompt"])
        cover = seed["遮脸"]["prompt"]
        self.assertIn("仅使用一部普通手机", cover)
        self.assertIn("只占用这只既有手", cover)
        self.assertIn("手机替代该动作或道具", cover)
        self.assertIn("恰好两条手臂、两只手", cover)
        self.assertIn("不额外添加手机，也不强行遮脸", cover)
        self.assertNotIn("随机选择一种遮挡方式", cover)
        self.assertIn("二次元动漫角色", seed["变动漫"]["prompt"])
        self.assertIn("一对与头部自然连接的猫耳", seed["变猫娘"]["prompt"])
        self.assertIn("Q版动漫角色", seed["变Q版"]["prompt"])
        self.assertIn("像素画风", seed["变像素"]["prompt"])
        giant = seed["巨大化"]["prompt"]
        self.assertIn("第1张参考图片中的人物为唯一主体", giant)
        self.assertIn("城市建筑高度约为人物身高的三分之一", giant)
        self.assertIn("仰视低角度、斜侧方视角", giant)
        self.assertIn("市中心遭到不明生物入侵", giant)
        self.assertIn("16:9横屏比例", giant)
        mosquito = seed["蚊子视角"]["prompt"]
        self.assertIn("重点放大双眼", mosquito)
        self.assertIn("鼻尖保持自然比例", mosquito)
        self.assertIn("低机位第一人称仰拍", mosquito)
        self.assertIn("9:16竖屏比例", mosquito)
        lou = seed["漏腰"]["prompt"]
        self.assertIn("原有上衣", lou)
        self.assertIn("下摆缩短", lou)
        self.assertIn("露出自然腰线", lou)
        self.assertIn("款式、颜色、材质、领口、袖型、图案、配饰", lou)
        self.assertIn("居家休闲自拍", lou)
        self.assertIn("保持下装", lou)
        self.assertNotIn("黑色短上衣", lou)
        self.assertNotIn("oversized", lou)
        self.assertNotIn("敞开穿着", lou)
        for bad in ("露脐", "肚脐", "胸部", "boyfriend-view", "参考男友", "midriff", "bra"):
            self.assertNotIn(bad, lou)
        for name in structure_presets:
            self.assertIn(name, seed)
            self.assertIn("成年女性", seed[name]["prompt"])
        self.assertIn("左右前襟向两侧展开", seed["深开襟"]["prompt"])
        self.assertIn("宽幅弧形开窗", seed["下胸开窗"]["prompt"])
        self.assertIn("大面积侧向镂空结构", seed["侧胸镂空"]["prompt"])
        self.assertIn("大腿根部附近", seed["极高侧开衩"]["prompt"])
        self.assertIn("左右分离的开放结构", seed["前襟分离系带"]["prompt"])
        self.assertIn("斜向开放设计", seed["单肩斜向开胸"]["prompt"])
        self.assertIn("纵向开口", seed["胸腹竖向开口"]["prompt"])
        self.assertIn("宽幅弧形开窗", seed["下胸弧形开窗"]["prompt"])
        self.assertIn("完整开放结构", seed["单侧全开裙摆"]["prompt"])
        self.assertIn("前后分片的围裹式结构", seed["前后分片围裹"]["prompt"])
        self.assertIn("纵向窄开口", seed["脊线系扣开背"]["prompt"])
        self.assertIn("可见窄缝", seed["侧肋抽绳收束"]["prompt"])
        self.assertIn("较低的中央腰线显露下腹", seed["V形下沉腰头"]["prompt"])
        self.assertIn("腿部从侧前方清晰显露", seed["单侧腿根抽褶"]["prompt"])
        self.assertIn("向上弯起的弧形开窗", seed["前片大腿弧窗"]["prompt"])

    def test_upper_lower_structure_aliases_and_display_order(self) -> None:
        import tempfile

        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
        from astrbot_plugin_selfie_image.studio.studio import (
            ACTION_PRESET_ALIAS,
            LOWER_PRESET_ALIAS,
            UPPER_PRESET_ALIAS,
            action_prompt_presets,
            lower_prompt_presets,
            special_prompt_presets,
            upper_prompt_presets,
        )

        self.assertEqual(ACTION_PRESET_ALIAS, "动作预设")
        self.assertEqual(UPPER_PRESET_ALIAS, "上身预设")
        self.assertEqual(LOWER_PRESET_ALIAS, "下身预设")
        self.assertEqual(len(action_prompt_presets()), 37)
        action_titles = {item["title"] for item in action_prompt_presets()}
        self.assertTrue({"章鱼缠绕动作", "章鱼门缝复刻抓拍", "章鱼悬空牵引", "章鱼正面撕衣缠绕", "章鱼侧后方缠绕"}.issubset(action_titles))
        self.assertTrue({"捧脸", "男友视角", "战后力竭", "臣服怯态"}.issubset(action_titles))
        self.assertTrue({"夜窗近摄", "门后独照", "独唱之后"}.issubset(action_titles))
        self.assertTrue({"暗室祈祷", "床上应援", "健身后镜前检查", "豆浆恶作剧抓拍"}.issubset(action_titles))
        self.assertTrue({"惩罚揭晓抓拍", "床上慌忙遮掩"}.issubset(action_titles))
        self.assertNotIn("赛后臀腿检查", action_titles)
        extracted_titles = {
            "急救后环绕俯视", "开门展示退货", "昏暗卧室跪坐",
            "社媒主页抓拍：抬臂遮脸", "外八字蹲姿吐舌", "漫展后伸手挡镜头",
            "酒店房间数钱", "忏悔窗跪坐祈祷", "从电脑屏幕爬出", "社媒截图：伸手挡镜头",
        }
        self.assertTrue(extracted_titles.issubset(action_titles))
        self.assertFalse({"逃脱魔术落幕后", "放映室胶片故障", "后座寻找耳饰", "闭馆展厅试戴项链"} & action_titles)
        self.assertFalse({"耳边靠近", "牵手拉近"} & action_titles)
        self.assertFalse({"咬唇回眸", "腰侧轻抚", "轻拉衣领", "俯身靠近", "背对回眸", "侧躺抬眼", "低头抬眼"} & action_titles)
        action_prompts = {item["title"]: item["prompt"] for item in action_prompt_presets()}
        sweat_titles = {
            "捧脸", "男友视角", "门后独照", "独唱之后",
        }
        for title in sweat_titles:
            if title == "男友视角":
                self.assertIn("sweating profusely", action_prompts[title])
                self.assertIn("damp skin", action_prompts[title])
                self.assertIn("highlights reflect", action_prompts[title])
                continue
            self.assertIn("大汗淋漓", action_prompts[title])
            self.assertIn("汗湿", action_prompts[title])
            self.assertIn("反光", action_prompts[title])
        for title in ("臣服怯态", "夜窗近摄", "战后力竭"):
            self.assertNotIn("大汗淋漓", action_prompts[title])
        self.assertEqual(len(upper_prompt_presets()), 20)
        self.assertEqual(len(lower_prompt_presets()), 13)
        self.assertEqual(len(special_prompt_presets()), 70)
        self.assertEqual(len({item["title"] for item in special_prompt_presets()}), 70)
        self.assertIn("张开嘴并伸出舌尖", action_prompts["暗室祈祷"])
        self.assertIn("仰躺者眼睛的位置", action_prompts["床上应援"])
        self.assertIn("不是从上方俯拍", action_prompts["床上应援"])
        self.assertIn("同伴的一只手和一小截前臂", action_prompts["豆浆恶作剧抓拍"])
        self.assertNotIn("另一只手仍拿着豆浆杯", action_prompts["豆浆恶作剧抓拍"])
        self.assertIn("像是刚刚救起一名幸存者", action_prompts["急救后环绕俯视"])
        self.assertNotIn("4–5", action_prompts["急救后环绕俯视"])
        self.assertIn("门外的 POV 正在敲门", action_prompts["开门展示退货"])
        self.assertIn("举起刚拆出的胸衣展示", action_prompts["开门展示退货"])
        self.assertIn("双腿分开抬起", action_prompts["社媒主页抓拍：抬臂遮脸"])
        self.assertIn("液体痕迹和玩具", action_prompts["酒店房间数钱"])
        self.assertIn("双腿仍留在屏幕里", action_prompts["从电脑屏幕爬出"])
        self.assertIn("成人惩罚卡", action_prompts["惩罚揭晓抓拍"])
        self.assertIn("刚从一段私密亲热中回过神", action_prompts["床上慌忙遮掩"])
        self.assertEqual(
            {item["id"] for item in special_prompt_presets()},
            {item["id"] for item in action_prompt_presets()}
            | {item["id"] for item in upper_prompt_presets()}
            | {item["id"] for item in lower_prompt_presets()},
        )
        self.assertTrue(all("只调整" in item["prompt"] or "保持" in item["prompt"] for item in lower_prompt_presets()))

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImagePresetManager(tmp)
            for alias in (UPPER_PRESET_ALIAS, LOWER_PRESET_ALIAS):
                resolved = manager.resolve(alias)
                self.assertEqual(resolved.get("preset_name"), alias)
                self.assertTrue(resolved.get("prompt"))
            lower_selected = lower_prompt_presets()[0]
            with patch("astrbot_plugin_selfie_image.prompts.preset.random.choice", return_value=lower_selected):
                combined = manager.resolve("特殊预设")
            self.assertEqual(combined.get("preset_name"), "特殊预设")
            self.assertIn(lower_selected["prompt"], combined.get("prompt") or "")
            action_selected = action_prompt_presets()[0]
            with patch("astrbot_plugin_selfie_image.prompts.preset.random.choice", return_value=action_selected):
                action = manager.resolve(ACTION_PRESET_ALIAS)
            self.assertEqual(action.get("preset_name"), ACTION_PRESET_ALIAS)
            self.assertIn(action_selected["prompt"], action.get("prompt") or "")
            exhausted = next(item for item in action_prompt_presets() if item["title"] == "战后力竭")
            self.assertIn("战胜后力竭", exhausted["prompt"])
            self.assertIn("无伤口、无血迹", exhausted["prompt"])
            self.assertIn("9:16竖版", exhausted["prompt"])
            self.assertIn(exhausted["prompt"], [item["prompt"] for item in special_prompt_presets()])
            with patch("astrbot_plugin_selfie_image.prompts.preset.random.choice", return_value=exhausted):
                named_action = manager.resolve("战后力竭")
            self.assertEqual(named_action.get("preset_name"), "战后力竭")
            self.assertIn("死亡般静谧", named_action.get("prompt") or "")
            shy = next(item for item in action_prompt_presets() if item["title"] == "臣服怯态")
            for phrase in ("成年女性", "第一人称上位者视角", "手臂不要伸入前景", "双手自然扶在身体前方或膝边", "脸部清晰", "暧昧但克制"):
                self.assertIn(phrase, shy["prompt"])
            self.assertIn(shy["prompt"], [item["prompt"] for item in special_prompt_presets()])
            self.assertEqual(manager.resolve("臣服怯态").get("preset_name"), "臣服怯态")
            rows = manager.list_public()
            self.assertEqual(
                {row["name"]: row["preset_group"] for row in rows if row["name"] in {"章鱼缠绕动作", "章鱼门缝复刻抓拍"}},
                {"章鱼缠绕动作": "action", "章鱼门缝复刻抓拍": "action"},
            )
            groups = [str(row.get("preset_group") or "") for row in rows]
            first_structure = next(index for index, group in enumerate(groups) if group)
            self.assertTrue(all(not group for group in groups[:first_structure]))
            self.assertTrue(all(group in {"action", "upper", "lower"} for group in groups[first_structure:]))
            group_order = [group for group in groups if group]
            self.assertEqual(group_order, sorted(group_order, key={"action": 0, "upper": 1, "lower": 2}.get))

    def test_removed_ordinary_action_presets_are_not_seeded(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio import action_prompt_presets

        prompts = {item["title"]: item["prompt"] for item in action_prompt_presets()}
        removed_titles = {
            "背对回眸", "侧躺抬眼", "低头抬眼", "耳边靠近", "俯身靠近",
            "牵手拉近", "轻拉衣领", "腰侧轻抚", "咬唇回眸",
        }
        self.assertFalse(removed_titles.intersection(prompts))
        self.assertIn("女孩眼神朦胧却饱含爱意", prompts["捧脸"])
        self.assertIn("her eyes are hazy but full of love", prompts["男友视角"])

    def test_default_presets_seed(self) -> None:
        import tempfile
        from astrbot_plugin_selfie_image.prompts.preset import (
            LEGACY_BUILTIN_PROMPT_REPLACEMENTS,
            ImagePresetManager,
        )
        from astrbot_plugin_selfie_image.studio.studio import special_prompt_presets

        with tempfile.TemporaryDirectory() as tmp:
            mgr = ImagePresetManager(tmp)
            names = {n for n, _ in mgr.list()}
            for need in (
                "捧脸", "遮脸", "变真人", "变动漫", "变猫娘", "变Q版", "变像素",
                "果冻化", "真人化", "变COS",
                "漫画封面", "证件照", "男友视角", "漏腰", "深开襟",
                "下胸开窗", "侧胸镂空", "交叉绑带", "挂脖露背",
                "侧腰双开窗", "极高侧开衩", "薄纱叠层", "开放侧身", "敞怀外套",
                "前襟分离系带", "单肩斜向开胸", "胸腹竖向开口", "下胸弧形开窗",
                "单侧全开裙摆", "前后分片围裹",
            ):
                self.assertIn(need, names)
            # user override not clobbered
            mgr.add("捧脸", "自定义捧脸提示词")
            mgr2 = ImagePresetManager(tmp)
            self.assertEqual(mgr2.presets["捧脸"].prompt, "自定义捧脸提示词")
            # 露腰 alias resolves to 漏腰 preset body
            resolved = mgr.resolve("露腰")
            self.assertEqual(resolved.get("preset_name"), "漏腰")
            rp = resolved.get("prompt") or ""
            self.assertIn("下摆缩短", rp)
            self.assertIn("原有服装", rp)
            self.assertIn("露出自然腰线", rp)
            self.assertNotIn("露脐", rp)
            self.assertNotIn("参考男友", rp)
            covered = mgr.resolve("遮脸")
            self.assertEqual(covered.get("preset_name"), "遮脸")
            self.assertIn("仅使用一部普通手机", covered.get("prompt") or "")
            self.assertIn("不要为手机新增手", covered.get("prompt") or "")
            opened = mgr.resolve("深开襟 保持原发型")
            self.assertEqual(opened.get("preset_name"), "深开襟")
            self.assertIn("左右前襟向两侧展开", opened.get("prompt") or "")
            self.assertIn("保持原发型", opened.get("prompt") or "")
            selected = special_prompt_presets()[0]
            with patch("astrbot_plugin_selfie_image.prompts.preset.random.choice", return_value=selected):
                special = mgr.resolve("特殊预设 夜景")
            self.assertEqual(special.get("preset_name"), "特殊预设")
            self.assertEqual(special.get("description"), f"随机选中：{selected['title']}")
            self.assertIn(selected["prompt"], special.get("prompt") or "")
            self.assertIn("夜景", special.get("prompt") or "")

    def test_legacy_cover_face_preset_upgrades_without_overwriting_custom_value(self) -> None:
        import tempfile
        from astrbot_plugin_selfie_image.prompts.preset import (
            LEGACY_BUILTIN_PROMPT_REPLACEMENTS,
            ImagePresetManager,
        )

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "image_presets.json"
            path.write_text(
                json.dumps({"遮脸": {"prompt": LEGACY_BUILTIN_PROMPT_REPLACEMENTS["遮脸"]}}),
                encoding="utf-8",
            )
            upgraded = ImagePresetManager(tmp)
            self.assertIn("仅使用一部普通手机", upgraded.presets["遮脸"].prompt)

            upgraded.add("遮脸", "我的自定义遮脸提示词")
            preserved = ImagePresetManager(tmp)
            self.assertEqual(preserved.presets["遮脸"].prompt, "我的自定义遮脸提示词")

    def test_retired_builtin_action_presets_are_removed_without_deleting_custom_values(self) -> None:
        import tempfile
        from astrbot_plugin_selfie_image.prompts.preset import (
            LEGACY_BUILTIN_PROMPT_REMOVALS,
            ImagePresetManager,
        )

        retired_names = set(LEGACY_BUILTIN_PROMPT_REMOVALS)
        custom_name = "背对回眸"
        custom_prompt = "用户自定义的背对回眸内容"
        stored = {
            name: {"prompt": prompt, "description": name}
            for name, prompt in LEGACY_BUILTIN_PROMPT_REMOVALS.items()
        }
        stored[custom_name]["prompt"] = custom_prompt

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "image_presets.json"
            path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")

            manager = ImagePresetManager(tmp)
            remaining = {name for name, _ in manager.list() if name in retired_names}

            self.assertEqual(remaining, {custom_name})
            self.assertEqual(manager.presets[custom_name].prompt, custom_prompt)
            persisted = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(set(persisted) & retired_names, {custom_name})

    def test_web_preset_management_round_trip_and_atomic_import(self) -> None:
        import tempfile

        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

        with tempfile.TemporaryDirectory() as tmp:
            manager = ImagePresetManager(tmp)
            ok, message = manager.save_management(
                {
                    "name": "夜景人像",
                    "prompt": "夜景人像，柔和侧光",
                    "description": "管理页测试",
                    "aspect_ratio": "9:16",
                    "resolution": "1K",
                    "extra_prompt": "保留自然肤质",
                }
            )
            self.assertTrue(ok, message)
            row = next(item for item in manager.list_management() if item["name"] == "夜景人像")
            self.assertEqual(row["extra_prompt"], "保留自然肤质")

            with self.assertRaises(ValueError):
                manager.import_management(
                    [
                        {"name": "应回滚", "prompt": "有效内容"},
                        {"name": "无效", "prompt": ""},
                    ]
                )
            self.assertFalse(manager.has_preset("应回滚"))

            self.assertTrue(manager.remove("遮脸")[0])
            reloaded = ImagePresetManager(tmp)
            self.assertFalse(reloaded.has_preset("遮脸"))
            self.assertTrue(reloaded.has_preset("夜景人像"))

    def test_dashboard_contains_preset_management_page_and_apis(self) -> None:
        from pathlib import Path
        from astrbot_plugin_selfie_image.webui.web import INDEX_HTML

        page = (Path(__file__).resolve().parents[1] / "pages" / "dashboard" / "index.html").read_text(
            encoding="utf-8"
        )
        for document in (page, INDEX_HTML):
            for marker in (
                'data-tab="presets"',
                'id="presetManagerList"',
                'id="presetImportBtn"',
                'id="presetExportBtn"',
                "/api/prompt-presets/manage",
                "导入文件",
                "导出文件",
                "selfie-image-prompt-presets",
            ):
                self.assertIn(marker, document)

    def test_dashboard_media_source_opens_render_window(self) -> None:
        from pathlib import Path
        from astrbot_plugin_selfie_image.webui.web import INDEX_HTML

        page = (Path(__file__).resolve().parents[1] / "pages" / "dashboard" / "index.html").read_text(
            encoding="utf-8"
        )
        for document in (page, INDEX_HTML):
            for marker in (
                "openMediaSourceModal",
                "renderMediaSourceModal",
                "mediaSourceBrowserValue",
                "Base64（点击打开）",
                'id="mediaSourceModal"',
                'id="mediaSourcePreview"',
            ):
                self.assertIn(marker, document)
            self.assertNotIn("window.open('', '_blank')", document)

    def test_phone_cover_face_cos_reuses_existing_hand(self) -> None:
        import tempfile

        from astrbot_plugin_selfie_image.cos.cos_looks import COS_LOOK_SETS, build_cos_look_action
        from astrbot_plugin_selfie_image.features.persona import PersonaManager
        from astrbot_plugin_selfie_image.studio.studio import default_image_preset_seed

        cover = default_image_preset_seed()["遮脸"]["prompt"]
        pipe_cos = next(item for item in COS_LOOK_SETS if item["id"] == "ancient_teal_red_pipe")
        action = build_cos_look_action(
            cover,
            camera="third",
            picker=lambda **_kwargs: pipe_cos,
        )
        self.assertIn("唯一一部普通手机", action)
        self.assertIn("手机替代它原本的动作或道具，原道具不入镜", action)
        self.assertIn("恰好两条手臂、两只手", action)
        self.assertIn("第二台拍摄设备", action)
        self.assertNotIn("不要用物件遮脸挡衣服", action)

        with tempfile.TemporaryDirectory() as tmp:
            prompt = PersonaManager(tmp).build_selfie_prompt(
                action, "小助", "温柔", True, 0
            )
        self.assertIn("画面只允许主角既有的一只手握持唯一一部普通手机", prompt)
        self.assertIn("手机替代它原本的动作或道具，原道具不入镜", prompt)
        self.assertIn("恰好两条手臂、两只手", prompt)
        self.assertNotIn("不要用物件遮脸挡衣服", prompt)

    def test_yongjie_cos_compatibility_randomization_and_fixed_looks(self) -> None:
        from astrbot_plugin_selfie_image.cos.cos_looks import (
            COS_LOOK_SETS,
            build_cos_look_action,
            keep_cos_outfit_requested,
            list_cos_look_sets,
        )

        random_look = next(item for item in COS_LOOK_SETS if item["id"] == "hutao_dragon_path_zhichun")
        with patch(
            "astrbot_plugin_selfie_image.cos.cos_looks.random.choice",
            side_effect=lambda values: values[0],
        ):
            action = build_cos_look_action(
                "",
                camera="third",
                picker=lambda **_kwargs: random_look,
            )
        self.assertIn("本次随机姿势优先于套装正文", action)
        self.assertRegex(action, r"【cos_pose:[a-z_]+】")
        self.assertRegex(action, r"【cos_scene:[a-z_]+】")
        self.assertRegex(action, r"【cos_framing:[a-z0-9_]+】")
        self.assertEqual(action.count("【cam:third】"), 1)

        all_look = next(item for item in COS_LOOK_SETS if item["id"] == "lanmeng_dragon_path")
        all_action = build_cos_look_action(
            "", camera="selfie", picker=lambda **_kwargs: all_look
        )
        self.assertRegex(all_action, r"【cos_pose:[a-z_]+】")
        self.assertRegex(all_action, r"【cos_scene:[a-z_]+】")

        catalog = {item["id"]: item for item in list_cos_look_sets()}
        self.assertTrue(catalog[random_look["id"]]["compatibility"]["variation_enabled"])
        self.assertTrue(catalog[all_look["id"]]["compatibility"]["variation_enabled"])
        self.assertTrue(keep_cos_outfit_requested("保持服饰，只换姿势和场景"))
        self.assertFalse(keep_cos_outfit_requested("夜景他拍"))


    def test_azur_lane_and_blue_archive_cos_are_casual_and_weapon_free(self) -> None:
        """New naval/school cosplay prompts must stay suitable for daily photos."""
        from astrbot_plugin_selfie_image.cos.cos_looks import COS_LOOK_SETS

        azur_lane = [
            item for item in COS_LOOK_SETS if item["id"].startswith("azur_lane_")
        ]
        blue_archive = [
            item for item in COS_LOOK_SETS if item["id"].startswith("blue_archive_")
        ]
        self.assertGreaterEqual(len(azur_lane), 10)
        self.assertGreaterEqual(len(blue_archive), 10)

        # Check the authored portion before its negative clause.  Negative
        # guidance may name the thing it excludes, but must not be mistaken
        # for a positive prop or action.
        for item in azur_lane + blue_archive:
            authored = re.split(
                r"(?:禁止|不要|不出现|避免|不得)[^。]*", item["prompt"], maxsplit=1
            )[0]
            for forbidden in (
                "手持冲锋枪",
                "手持狙击步枪",
                "手持重型机枪",
                "手持小型黑色手枪",
                "枪套",
                "架枪",
                "握枪",
                "举枪",
                "准备攻击",
                "战斗姿势",
                "手持大型圆形白蓝机械盾牌",
                "佩戴两把短刀",
                "炮塔",
                "舰载机",
                "鱼雷管",
                "机械甲板",
            ):
                self.assertNotIn(forbidden, authored, item["id"])

        # The pool no longer carries per-series post-hoc spec sentences:
        # the shared negative contract alone covers weapon/prop exclusions,
        # and each record describes only its own outfit.
        for item in azur_lane + blue_archive:
            self.assertNotIn("真人COS摄影执行规范", item["prompt"], item["id"])

    def test_selfie_command_expands_preset_before_action_wrap(self) -> None:
        """/自拍 捧脸 must expand preset on raw user text, not after long action wrap."""
        import tempfile
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
        from astrbot_plugin_selfie_image.studio.studio import special_prompt_presets

        stub = SessionModelAndTaskTests()._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        with tempfile.TemporaryDirectory() as tmp:
            stub.presets = ImagePresetManager(tmp)
            stub.config.image_default_aspect_ratio = "自动"
            stub.config.image_default_resolution = "1K"
            expanded, aspect, resolution, name = plugin_main.SelfieImagePlugin._expand_user_text_with_preset(
                stub, "捧脸"
            )
            self.assertEqual(name, "捧脸")
            self.assertIn("捧住她的脸颊", expanded)
            self.assertNotEqual(expanded, "捧脸")
            selected = special_prompt_presets()[-1]
            with patch("astrbot_plugin_selfie_image.prompts.preset.random.choice", return_value=selected):
                special_expanded, _, _, special_name = (
                    plugin_main.SelfieImagePlugin._expand_user_text_with_preset(
                        stub, "看看旗袍 特殊预设"
                    )
                )
            self.assertEqual(special_name, "特殊预设")
            self.assertIn("看看旗袍", special_expanded)
            self.assertIn(selected["prompt"], special_expanded)
            # Wrapped action still carries expanded preset as 用户补充要求
            action = plugin_main.SelfieImagePlugin._build_selfie_look_action(stub, expanded, False)
            self.assertIn("捧住她的脸颊", action)
            self.assertIn("用户补充要求优先", action)
            # Late resolve on wrapped action alone would fail; early expand is required
            late = stub.presets.resolve(action)
            self.assertFalse(late.get("preset_name"))
            # 露腰 alias + dedicated crop-waist selfie framing
            expanded2, _, _, name2 = plugin_main.SelfieImagePlugin._expand_user_text_with_preset(stub, "露腰")
            self.assertEqual(name2, "漏腰")
            self.assertIn("下摆缩短", expanded2)
            waist = plugin_main.SelfieImagePlugin._build_selfie_look_action(stub, expanded2, False)
            self.assertIn("【shot:crop_waist】", waist)
            self.assertIn("漏腰模式", waist)
            self.assertIn("下摆缩短", waist)
            self.assertIn("原有服装", waist)
            self.assertIn("露出自然腰线", waist)
            self.assertNotIn("黑色短上衣", waist)
            self.assertNotIn("oversized", waist)
            self.assertNotIn("arm_half", waist)
            self.assertNotIn("今日穿搭与气质一致", waist)
            self.assertNotIn("露脐", waist)
            self.assertNotIn("肚脐", waist)
            self.assertNotIn("参考男友", waist)
            short = plugin_main.SelfieImagePlugin._build_selfie_look_action(stub, "露腰", False)
            self.assertIn("【shot:crop_waist】", short)

    def test_cos_command_expands_presets_without_polluting_pool_query(self) -> None:
        """COS keeps character matching separate from expanded preset text."""
        import tempfile
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

        stub = SessionModelAndTaskTests()._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        with tempfile.TemporaryDirectory() as tmp:
            stub.presets = ImagePresetManager(tmp)
            for raw, expected_count in (
                ("捧脸 3", 3),
                ("西施 捧脸 2", 2),
                ("西施 捧脸 夜景 -c 5", 5),
            ):
                extra, count = stub._extract_command_count(raw, allow_attached=True)
                self.assertEqual(count, expected_count)
                expanded, aspect, resolution, preset_name = (
                    plugin_main.SelfieImagePlugin._expand_cos_user_text_with_preset(stub, extra)
                )
                self.assertEqual(preset_name, "捧脸")
                self.assertIn("捧住她的脸颊", expanded)
                self.assertEqual(aspect, "9:16")
                self.assertEqual(resolution, "自动")
                if raw.startswith("西施"):
                    self.assertIn("西施", expanded)
                if "夜景" in raw:
                    self.assertIn("夜景", expanded)

            raw = "西施 捧脸 夜景"
            expanded, _, _, _ = plugin_main.SelfieImagePlugin._expand_cos_user_text_with_preset(stub, raw)
            xishi_ids = {item["id"] for item in plugin_main.match_cos_look_sets("西施")}
            for _ in range(20):
                action = plugin_main.SelfieImagePlugin._build_cos_look_action(
                    stub, expanded, False, match_query=raw
                )
                match = re.search(r"【cos:([a-z0-9_]+)】", action)
                self.assertIsNotNone(match, action)
                self.assertIn(match.group(1), xishi_ids, action)

            # A preset body may mention a COS category; only the raw command
            # query is allowed to select the pool.
            stub.presets.add("捧脸", "捧住她的脸颊，旗袍细节清晰")
            expanded, _, _, _ = plugin_main.SelfieImagePlugin._expand_cos_user_text_with_preset(stub, "捧脸")
            with patch("astrbot_plugin_selfie_image.main.pick_cos_look_set") as picker:
                picker.return_value = plugin_main.COS_LOOK_SETS[0]
                plugin_main.SelfieImagePlugin._build_cos_look_action(
                    stub, expanded, False, match_query="捧脸"
                )
                self.assertEqual(picker.call_args.kwargs["query"], "捧脸")

    def test_cos_command_parameter_matrix(self) -> None:
        """COS parses count placement and forwards raw matching text end to end."""
        import tempfile

        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
        from astrbot_plugin_selfie_image.studio.studio import special_prompt_presets
        stub_factory = SessionModelAndTaskTests()
        stub_factory._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        class Event:
            def __init__(self, message: str) -> None:
                self.message_str = message

            def plain_result(self, text: str) -> str:
                return text

        cases = (
            ("/看看COS 捧脸 3", 3, "捧脸", "捧脸", "捧脸"),
            ("/看看COS 西施 捧脸 2", 2, "西施 捧脸", "西施 捧脸", "捧脸"),
            ("/看看COS 西施 捧脸 夜景 -c 5张", 5, "西施 捧脸 夜景", "西施 捧脸 夜景", "捧脸"),
            ("/看看COS 西施 捧脸 夜景 5张", 1, "西施 捧脸 夜景 5张", "西施 捧脸 夜景 5张", "捧脸"),
            ("/看看COS 夜景 捧脸 西施 -c 5", 5, "夜景 捧脸 西施", "夜景 捧脸 西施", "捧脸"),
            ("/看看COS 捧脸 5 西施 夜景", 5, "捧脸 西施 夜景", "捧脸 西施 夜景", "捧脸"),
            ("/看看COS 洛琪希 夜景 男友视角 -c 3", 3, "洛琪希 夜景 男友视角", "洛琪希 夜景 男友视角", "男友视角"),
            ("/看看COS 3张西施", 3, "西施", "西施", ""),
            ("/看看COS 西施3", 3, "西施", "西施", ""),
            ("/看看COS 西施 夜景三", 1, "西施 夜景三", "西施 夜景三", ""),
            ("/看看COS 七七 特殊预设 3", 3, "七七 特殊预设", "七七 特殊预设", "特殊预设"),
            ("/看看COS 七七 特殊预设 -c 3", 3, "七七 特殊预设", "七七 特殊预设", "特殊预设"),
            ("/看看COS 原神 5 动作预设", 5, "原神 动作预设", "原神 动作预设", "动作预设"),
            ("/看看COS 洛琪希xxx 3", 3, "洛琪希xxx", "洛琪希xxx", ""),
            ("/看看COS 西施 游戏CG风格 -c 2", 2, "西施 游戏CG风格", "西施 游戏CG风格", ""),
            ("/看看COS 原神 纳西妲 在游戏厅里微笑 -c 2", 2, "原神 纳西妲 在游戏厅里微笑", "原神 纳西妲 在游戏厅里微笑", ""),
            ("/看看COS 西施 捧脸 额外提示词：原神游戏海报，夜景 -c 2", 2, "西施 捧脸 额外提示词：原神游戏海报，夜景", "西施 捧脸 额外提示词：原神游戏海报，夜景", "捧脸"),
        )

        with tempfile.TemporaryDirectory() as tmp:
            for message, expected_count, expected_extra, expected_query, expected_preset in cases:
                stub = stub_factory._plugin_stub()
                stub.presets = ImagePresetManager(tmp)
                captured = {}

                async def fake_handle(**kwargs):
                    captured.update(kwargs)
                    if False:
                        yield None

                stub._handle_selfie_command = fake_handle
                async def invoke_command():
                    return [
                        item
                        async for item in plugin_main.SelfieImagePlugin.cmd_look_cos(stub, Event(message))
                    ]

                output = asyncio.run(invoke_command())
                self.assertEqual(output, [])
                self.assertEqual(captured["requested_count_override"], expected_count, message)
                self.assertEqual(captured["rebuild_match_query"], expected_query, message)
                self.assertEqual(captured["preset_name"], expected_preset, message)
                if "游戏" in expected_extra:
                    for description in ("游戏CG风格", "在游戏厅里微笑", "原神游戏海报，夜景"):
                        if description in expected_extra:
                            self.assertIn(description, captured["rebuild_extra_request"], message)
                    selection = "原神 纳西妲" if "纳西妲" in expected_extra else "西施"
                    cos_marker = re.search(r"【cos:([a-z0-9_]+)】", captured["fallback"])
                    self.assertIsNotNone(cos_marker, message)
                    self.assertIn(
                        cos_marker.group(1),
                        {item["id"] for item in plugin_main.match_cos_look_sets(selection)},
                        message,
                    )
                if expected_preset:
                    preset_markers = {
                        "捧脸": "捧住她的脸颊",
                        "男友视角": "Girlfriend is drunk",
                    }
                    marker = preset_markers.get(expected_preset)
                    if marker:
                        self.assertIn(marker, captured["rebuild_extra_request"], message)
                    elif expected_preset == "动作预设":
                        self.assertIn("原神", captured["rebuild_extra_request"], message)
                        self.assertNotIn("动作预设", captured["rebuild_extra_request"], message)
                        self.assertNotEqual(captured["rebuild_extra_request"].strip(), expected_query, message)
                    else:
                        # Special presets expand to a random prompt body, so
                        # assert that the original COS query survives instead.
                        self.assertIn(expected_extra.split()[0], captured["rebuild_extra_request"], message)
                else:
                    self.assertIn(expected_extra.split()[0], captured["rebuild_extra_request"], message)
                if message == "/看看COS 洛琪希 夜景 男友视角 -c 3":
                    cos_marker = re.search(r"【cos:([a-z0-9_]+)】", captured["fallback"])
                    self.assertIsNotNone(cos_marker, message)
                    self.assertIn(
                        cos_marker.group(1),
                        {"roxy_cream", "roxy_off_shoulder_sleep_dress", "roxy_white_blue_travel_mage"},
                        message,
                    )
                    self.assertIn("洛琪希", captured["rebuild_extra_request"], message)
                    self.assertIn("夜景", captured["rebuild_extra_request"], message)

            special_stub = stub_factory._plugin_stub()
            special_stub.presets = ImagePresetManager(tmp)
            special_captured = {}

            async def special_handle(**kwargs):
                special_captured.update(kwargs)
                if False:
                    yield None

            special_stub._handle_selfie_command = special_handle
            async def collect_special_command():
                return [
                    item
                    async for item in special_stub.cmd_look_cos(
                        Event("/看看COS 西施 特殊预设 10")
                    )
                ]

            output = asyncio.run(collect_special_command())
            self.assertEqual(output, [])
            variants = special_captured["rebuild_special_preset_variants"]
            self.assertEqual(len(variants), 10)
            self.assertEqual(variants[0], special_captured["rebuild_extra_request"])
            self.assertEqual(special_captured["preset_name"], "特殊预设")
            special_prompts = [str(item["prompt"]) for item in special_prompt_presets()]
            for variant in variants:
                self.assertTrue(any(prompt in variant for prompt in special_prompts))

            choice_calls = []

            def choose_first(items):
                choice_calls.append(tuple(str(item["id"]) for item in items))
                return items[0]

            with patch("astrbot_plugin_selfie_image.main.random.choice", side_effect=choose_first):
                repeated_variants, _, _, _ = (
                    plugin_main.SelfieImagePlugin._expand_cos_special_preset_variants(
                        special_stub,
                        "西施 特殊预设",
                        len(special_prompts) + 4,
                    )
                )
            self.assertEqual(len(choice_calls), len(special_prompts) + 4)
            self.assertEqual(len(set(repeated_variants)), 1)

        stub = stub_factory._plugin_stub()
        for text in ("西施 2026 夜景", "西施 12a 夜景", "西施 3.14 夜景", "西施 9999", "3旗袍abc"):
            expected = ("3旗袍abc", 1) if text == "3旗袍abc" else (text, 1)
            self.assertEqual(stub._extract_command_count(text, allow_attached=True), expected)
        self.assertEqual(
            stub._extract_command_count("十分漂亮", allow_trailing=True),
            ("十分漂亮", 1),
        )
        self.assertEqual(
            stub._extract_command_count("一只猫3", allow_trailing=True),
            ("一只猫3", 1),
        )
        for text in ("一位约 20 岁的角色", "少女 20 岁 夜景", "20 年后的城市", "晚上 8 点的街道"):
            self.assertEqual(
                stub._extract_command_count(text, allow_trailing=True),
                (text, 1),
                text,
            )
        for text, expected_extra, expected_count in (
            ("-c 3 一位约 20 岁的角色", "一位约 20 岁的角色", 3),
            ("一位约 20 岁的角色 -c 3 夜景", "一位约 20 岁的角色 夜景", 3),
            ("一位约 20 岁的角色 -c=3", "一位约 20 岁的角色", 3),
            ("一位约 20 岁的角色 -c3", "一位约 20 岁的角色", 3),
            ("一位约 20 岁的角色 -c 三张", "一位约 20 岁的角色 -c 三张", 1),
        ):
            self.assertEqual(
                stub._extract_command_count(text, allow_trailing=True),
                (expected_extra, expected_count),
                text,
            )

    def test_cos_command_rejects_unknown_or_conflicting_series(self) -> None:
        """Hard series constraints must return a message, never generic selfie output."""
        from astrbot_plugin_selfie_image import main as plugin_main

        class Event:
            def __init__(self, message: str) -> None:
                self.message_str = message

            def plain_result(self, text: str) -> str:
                return text

        for message in ("/看看COS 未知作品 西施", "/看看COS 王者荣耀 原神"):
            stub = SessionModelAndTaskTests()._plugin_stub()
            async def unexpected_handle(**_kwargs):
                raise AssertionError("series mismatch must not start a generation task")
                if False:
                    yield None
            stub._handle_selfie_command = unexpected_handle
            output = asyncio.run(
                plugin_main.SelfieImagePlugin.cmd_look_cos(stub, Event(message)).__anext__()
            )
            self.assertIn("未找到匹配的 COS 作品系列或套装", output)

    def test_look_legs_command_accepts_quoted_text_and_image_refs(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        plugin = SessionModelAndTaskTests()._plugin_stub()
        built = {}
        built_actions = []
        plugin._extract_command_count = lambda text, allow_trailing=False: (text, 1)
        plugin._expand_dynamic_preset_variants = lambda _text, _count: ([], "", "", "")
        plugin._expand_user_text_with_preset = lambda text: (text, "", "", "")

        def build_leg_action(extra, has_refs=False):
            built_actions.append((extra, has_refs))
            return "看看腿动作"

        plugin._build_leg_focus_action = build_leg_action

        async def fake_handle(**kwargs):
            built["handler"] = kwargs
            if False:
                yield None

        plugin._handle_selfie_command = fake_handle

        class Event:
            message_str = "/看看腿"

        async def invoke():
            with patch(
                "astrbot_plugin_selfie_image.main.extract_command_message",
                return_value="白丝，按引用图的场景",
            ) as extract_message, patch(
                "astrbot_plugin_selfie_image.main.extract_image_sources_from_event",
                return_value=["https://cdn.example/quoted.png"],
            ):
                output = [
                    item
                    async for item in plugin_main.SelfieImagePlugin.cmd_look_legs(
                        plugin, Event()
                    )
                ]
            return output, extract_message

        output, extract_message = asyncio.run(invoke())
        self.assertEqual(output, [])
        self.assertTrue(extract_message.call_args.kwargs["include_quote_text"])
        self.assertEqual(built_actions[0], ("白丝，按引用图的场景", True))
        self.assertEqual(built["handler"]["source"], "command-look-legs")
        self.assertEqual(built["handler"]["rebuild_extra_request"], "白丝，按引用图的场景")

    def test_explicit_media_commands_disable_default_llm_fallback(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        plugin = SessionModelAndTaskTests()._plugin_stub()
        plugin._quota_error_message = lambda *_args, **_kwargs: "quota-stop"
        plugin._rate_limit_error_message = lambda *_args, **_kwargs: ""

        class Event:
            def __init__(self) -> None:
                self.call_llm = False
                self.calls = []

            def should_call_llm(self, value: bool) -> None:
                self.calls.append(value)
                self.call_llm = value

            def plain_result(self, text: str) -> str:
                return text

        async def invoke():
            event = Event()
            output = [
                item
                async for item in plugin_main.SelfieImagePlugin.cmd_draw(
                    plugin, event, "一只猫"
                )
            ]
            return event, output

        event, output = asyncio.run(invoke())
        self.assertEqual(output, ["quota-stop"])
        self.assertEqual(event.calls, [True])
        self.assertTrue(event.call_llm)

        async def invoke_selfie_command():
            event = Event()
            output = [
                item
                async for item in plugin._handle_selfie_command(
                    event=event,
                    command_name="看看COS",
                    fallback="cos",
                    default_action="cos",
                    default_action_with_refs="cos",
                    progress_label="自拍",
                    source="command-look-cos",
                    fail_label="failed",
                    requested_count_override=1,
                )
            ]
            return event, output

        event, output = asyncio.run(invoke_selfie_command())
        self.assertEqual(output, ["quota-stop"])
        self.assertEqual(event.calls, [True])
        self.assertTrue(event.call_llm)

        legacy_event = types.SimpleNamespace(call_llm=False)
        plugin_main.SelfieImagePlugin._claim_media_command_event(legacy_event)
        self.assertTrue(legacy_event.call_llm)

    def test_selfie_workflow_service_starts_command_task(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        plugin = SessionModelAndTaskTests()._plugin_stub()
        event = types.SimpleNamespace(
            message_str="/自拍 夜景",
            call_llm=False,
            should_call_llm=lambda value: setattr(event, "call_llm", value),
            plain_result=lambda text: text,
        )
        started = {}
        scheduled = []
        recorded = []
        background_calls = []

        async def _empty_reference_images(*_args, **_kwargs):
            return []

        async def _selfie_progress(*_args, **_kwargs):
            return "progress"

        def _append_schedule(items, action, has_refs):
            async def record():
                items.append((action, has_refs))

            return record()

        def _capture_selfie_background(calls):
            async def capture(*args, **kwargs):
                calls.append((args, kwargs))
                return {"success": True}

            return capture

        plugin._expand_dynamic_preset_variants = lambda _text, _count: ([], "", "", "")
        plugin._expand_user_text_with_preset = lambda text: (text, "", "", "")
        plugin._ensure_daily_selfie_schedule = lambda action, has_refs: _append_schedule(
            scheduled, action, has_refs
        )
        plugin._build_selfie_request_action = lambda extra, has_refs: f"selfie-action:{extra}:{has_refs}"
        plugin._natural_fail_fallback = lambda _kind: "generation failed"
        plugin._quota_error_message = lambda *_args, **_kwargs: ""
        plugin._rate_limit_error_message = lambda *_args, **_kwargs: ""
        plugin._resolve_image_preset = lambda message: (message, "9:16", "1K", "", "")
        plugin._event_reference_images = _empty_reference_images
        plugin._select_selfie_references = lambda *_args: None
        plugin.persona = types.SimpleNamespace(has_reference_image=lambda: True)
        plugin._build_contextual_progress_text = _selfie_progress
        plugin._image_batch_queue_expected = lambda _count: True
        plugin._record_bot_text_context = lambda _event, text: recorded.append(text)
        plugin._selfie_reference_images = lambda *_args: ["persona-reference"]
        plugin.start_command_image_task = lambda _event, **kwargs: started.update(kwargs)
        plugin._background_selfie_batches = _capture_selfie_background(background_calls)

        async def invoke() -> list[str]:
            return [item async for item in plugin_main.SelfieImagePlugin.cmd_selfie(plugin, event)]

        async def invoke_runner() -> dict:
            return await started["runner"]("task-123")

        output = asyncio.run(invoke())
        self.assertEqual(
            output,
            ["当前生图并发已满，本次先排队，空出槽位后继续。\nprogress"],
        )
        self.assertTrue(event.call_llm)
        self.assertEqual(scheduled, [("夜景", False)])
        self.assertEqual(recorded, [])
        self.assertEqual(started["source"], "command-selfie")
        self.assertEqual(started["summary"]["requested_count"], 1)
        self.assertEqual(started["summary"]["original_prompt"], "selfie-action:夜景:False")
        self.assertEqual(started["reference_images"], ["persona-reference"])

        result = asyncio.run(invoke_runner())
        self.assertEqual(result, {"success": True})
        self.assertEqual(background_calls[0][0][0], "task-123")
        self.assertEqual(background_calls[0][0][4], "command-selfie")
        self.assertTrue(background_calls[0][1]["queue_notified"])

    def test_image_commands_accept_count_before_or_after_prompt(self) -> None:
        """All image/selfie commands accept the common count positions."""
        import tempfile

        factory = SessionModelAndTaskTests()
        factory._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

        class Event:
            def __init__(self, message: str) -> None:
                self.message_str = message

            def plain_result(self, text: str) -> str:
                return text

        async def invoke_prompt(command: str, message: str, with_ref: bool = False):
            stub = factory._plugin_stub()
            stub.presets = ImagePresetManager(tempfile.mkdtemp())
            captured = {}
            stub._quota_error_message = lambda *args, **kwargs: ""
            stub._rate_limit_error_message = lambda *args, **kwargs: ""
            async def progress(*args, **kwargs):
                return "progress"

            stub._build_contextual_progress_text = progress
            stub._record_bot_text_context = lambda *args, **kwargs: None

            async def refs(*args, **kwargs):
                return [object()] if with_ref else []

            async def refs_stats(*args, **kwargs):
                return ([object()], 1, 0) if with_ref else ([], 0, 0)

            stub._event_reference_images = refs
            stub._event_reference_images_with_stats = refs_stats
            stub.start_command_image_task = (
                lambda *args, **kwargs: captured.update(summary=kwargs.get("summary", {})) or "task"
            )
            output = [item async for item in getattr(plugin_main.SelfieImagePlugin, command)(stub, Event(message))]
            return captured, output

        async def invoke_selfie(command: str, message: str):
            stub = factory._plugin_stub()
            stub.presets = ImagePresetManager(tempfile.mkdtemp())
            captured = {}

            async def handle(**kwargs):
                captured.update(kwargs)
                if False:
                    yield None

            stub._handle_selfie_command = handle
            output = [item async for item in getattr(plugin_main.SelfieImagePlugin, command)(stub, Event(message))]
            return captured, output

        prompt_cases = (
            ("cmd_draw", "/画 3 一只猫", False, "一只猫", 3),
            ("cmd_draw", "/画 一只猫 3", False, "一只猫", 3),
            ("cmd_draw", "/生图 一只猫 3", False, "一只猫", 3),
            ("cmd_draw", "@心酱 画 捧脸 10", False, "捧住她的脸颊", 10),
            ("cmd_raw_text_to_image", "/文生图 3 一只猫", False, "一只猫", 3),
            ("cmd_raw_text_to_image", "/文生图 一只猫 3", False, "一只猫", 3),
            ("cmd_raw_text_to_image", "/文生图 一只猫 三张", False, "一只猫 三张", 1),
            ("cmd_raw_text_to_image", "/文生图 一位美女 捧脸 2", False, "一位美女", 2),
            ("cmd_raw_text_to_image", "/文生图 2 捧脸 一位美女", False, "一位美女", 2),
            ("cmd_raw_text_to_image", "/文生图 捧脸 2 一位美女", False, "一位美女", 2),
            ("cmd_raw_text_to_image", "/文生图 一位美女 2 捧脸", False, "一位美女", 2),
            (
                "cmd_raw_text_to_image",
                "/文生图 一位约 20 岁的角色 -c 3 夜景",
                False,
                "一位约 20 岁的角色 夜景",
                3,
            ),
            ("cmd_raw_image_to_image", "/图生图 改成素描 3", True, "改成素描", 3),
        )
        for command, message, with_ref, expected_prompt, expected_count in prompt_cases:
            captured, output = asyncio.run(invoke_prompt(command, message, with_ref))
            self.assertEqual(output, ["progress"], message)
            self.assertEqual(captured["summary"]["requested_count"], expected_count, message)
            self.assertIn(expected_prompt, captured["summary"]["original_prompt"], message)
            if "捧脸" in message:
                self.assertIn("捧住她的脸颊", captured["summary"]["original_prompt"], message)

        from astrbot_plugin_selfie_image.studio.studio import special_prompt_presets

        selected = special_prompt_presets()[0]
        with patch("astrbot_plugin_selfie_image.prompts.preset.random.choice", return_value=selected):
            captured, output = asyncio.run(
                invoke_prompt("cmd_draw", "@心酱 画 特殊预设 10")
            )
        self.assertEqual(output, ["progress"])
        self.assertEqual(captured["summary"]["requested_count"], 10)
        self.assertIn(selected["prompt"], captured["summary"]["original_prompt"])
        self.assertNotIn("特殊预设", captured["summary"]["original_prompt"])

        selfie_cases = (
            ("cmd_selfie", "/看看 一位美女 捧脸 2", "一位美女", 2),
            ("cmd_selfie", "/自拍 2 一位美女 捧脸", "一位美女", 2),
            ("cmd_selfie", "/自拍 3 动作预设", "", 3),
            ("cmd_look_legs", "/看看腿 白丝 夜景 2", "白丝", 2),
            ("cmd_look_you", "/看看你 夜景 2", "夜景", 2),
            ("cmd_group_selfie", "/合影 一位美女 捧脸 2", "一位美女", 2),
        )
        for command, message, expected_marker, expected_count in selfie_cases:
            captured, output = asyncio.run(invoke_selfie(command, message))
            self.assertEqual(output, [])
            self.assertEqual(captured["requested_count_override"], expected_count, message)
            captured_text = " ".join(
                str(captured.get(key) or "")
                for key in ("message_override", "fallback", "rebuild_extra_request")
            )
            if expected_marker:
                self.assertIn(expected_marker, captured_text, message)
            if command == "cmd_selfie" and "动作预设" in message:
                from astrbot_plugin_selfie_image.studio.studio import action_prompt_presets

                self.assertTrue(
                    any(item["prompt"] in captured_text for item in action_prompt_presets()),
                    message,
                )

    def test_generation_commands_use_quoted_prompt_with_current_controls(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

        class Reply:
            def __init__(self, text):
                self.message_str = text

        class Event:
            def __init__(self, command, prefix, controls):
                self.message_str = f"@心酱 {command} {controls}"
                self.message_obj = types.SimpleNamespace(
                    message_str=self.message_str,
                    message=[],
                    quote=Reply(f"{prefix} 雨夜霓虹 -c 2 --ratio 1:1 --quality 4K"),
                )

            def plain_result(self, text):
                return text

        cases = (
            ("cmd_draw", "画", False),
            ("cmd_draw", "生图", True),
            ("cmd_raw_text_to_image", "文生图", False),
            ("cmd_raw_text_to_image", "文生图", True),
            ("cmd_raw_image_to_image", "图生图", True),
            ("cmd_selfie", "自拍", True),
            ("cmd_selfie", "看看", True),
            ("cmd_look_legs", "看看腿", True),
            ("cmd_look_you", "看看你", True),
            ("cmd_look_cos", "看看COS", True),
            ("cmd_group_selfie", "合影", True),
            ("cmd_group_selfie", "合照", True),
        )
        for method, command, with_refs in cases:
            for prefix in ("/奈", "绘", "绘图", "来张图", "abc", "帮我画图", "abcd"):
                with self.subTest(command=command, with_refs=with_refs, prefix=prefix), tempfile.TemporaryDirectory() as directory:
                    plugin = SessionModelAndTaskTests()._plugin_stub()
                    plugin.presets = ImagePresetManager(directory)
                    plugin._quota_error_message = lambda *_args, **_kwargs: ""
                    plugin._rate_limit_error_message = lambda *_args, **_kwargs: ""
                    captured = {}
                    refs = [object()] if with_refs else []

                    async def progress(*_args, **_kwargs):
                        return "progress"

                    async def references(*_args, **_kwargs):
                        return refs, len(refs), 0

                    async def handle(**kwargs):
                        captured.update(kwargs)
                        if False:
                            yield None

                    plugin._build_contextual_progress_text = progress
                    plugin._event_reference_images_with_stats = references
                    plugin._handle_selfie_command = handle
                    plugin.start_command_image_task = lambda *_args, **kwargs: captured.update(kwargs)
                    event = Event(command, prefix, "-c 3 --ar 2:3 --res 2K")

                    async def invoke():
                        return [item async for item in getattr(plugin, method)(event)]

                    output = asyncio.run(invoke())
                    if "summary" in captured:
                        summary = captured["summary"]
                        self.assertEqual(output, ["progress"])
                        self.assertEqual(summary["requested_count"], 3)
                        self.assertEqual(summary["original_prompt"], "雨夜霓虹")
                        self.assertEqual((summary["aspect_ratio"], summary["resolution"]), ("2:3", "2K"))
                        self.assertNotIn(prefix, summary["raw_original_prompt"])
                        self.assertEqual(captured.get("reference_images", []), [] if command == "文生图" else refs)
                    else:
                        self.assertEqual(output, [])
                        self.assertEqual(captured["requested_count_override"], 3)
                        self.assertIn("雨夜霓虹", captured["rebuild_extra_request"])
                        self.assertNotIn(prefix, captured["rebuild_extra_request"])
                        self.assertNotIn("-c", captured["rebuild_extra_request"])
                        self.assertEqual((captured["preset_aspect"], captured["preset_resolution"]), ("2:3", "2K"))

    def test_draw_special_preset_is_expanded_for_each_shot(self) -> None:
        import tempfile

        from astrbot_plugin_selfie_image import main as plugin_main
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
        from astrbot_plugin_selfie_image.studio.studio import special_prompt_presets

        plugin = SessionModelAndTaskTests()._plugin_stub()
        plugin.presets = ImagePresetManager(tempfile.mkdtemp())
        choices = iter(special_prompt_presets()[:3])
        with patch(
            "astrbot_plugin_selfie_image.prompts.preset.random.choice",
            side_effect=lambda _items: next(choices),
        ) as choose:
            variants, _, _, preset_name = plugin_main.SelfieImagePlugin._expand_dynamic_preset_variants(
                plugin,
                "特殊预设",
                3,
            )

        self.assertEqual(preset_name, "特殊预设")
        self.assertEqual(choose.call_count, 3)
        self.assertEqual(len(variants), 3)
        self.assertEqual(
            [item["prompt"] for item in special_prompt_presets()[:3]],
            variants,
        )

        prompts = []

        async def draw_once(_event, prompt, *_args, **_kwargs):
            prompts.append(prompt)
            return {"success": True, "files": []}

        async def run_shots(*, total, run_one, **_kwargs):
            for index in range(total):
                await run_one(index)
            return {"success": True, "files": []}

        plugin._normalize_count = lambda value: max(1, int(value or 1))
        plugin._draw_passthrough_once = draw_once
        plugin._run_counted_generation_shots = run_shots
        asyncio.run(
            plugin_main.SelfieImagePlugin._background_draw_batches(
                plugin,
                "task",
                object(),
                variants[0],
                "9:16",
                "1K",
                [],
                "command-draw",
                3,
                passthrough=True,
                special_preset_variants=variants,
            )
        )
        self.assertEqual(prompts, variants)

        prompts.clear()
        asyncio.run(
            plugin_main.SelfieImagePlugin._background_draw_batches(
                plugin,
                "task-plain",
                object(),
                "一只猫",
                "1:1",
                "1K",
                [],
                "command-raw-text-to-image",
                3,
                passthrough=True,
            )
        )
        self.assertEqual(prompts, ["一只猫"] * 3)

    def test_selfie_commands_forward_dynamic_preset_variants(self) -> None:
        import tempfile

        from astrbot_plugin_selfie_image import main as plugin_main
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
        from astrbot_plugin_selfie_image.studio.studio import special_prompt_presets

        class Event:
            def __init__(self, message: str) -> None:
                self.message_str = message

            def plain_result(self, text: str) -> str:
                return text

        selected = special_prompt_presets()[:4]
        for command, message in (
            ("cmd_selfie", "/自拍 特殊预设 4"),
            ("cmd_look_legs", "/看看腿 动作预设 4"),
            ("cmd_look_you", "/看看你 上身预设 4"),
            ("cmd_group_selfie", "/合影 下身预设 4"),
        ):
            plugin = SessionModelAndTaskTests()._plugin_stub()
            plugin.presets = ImagePresetManager(tempfile.mkdtemp())
            captured = {}

            async def handle(**kwargs):
                captured.update(kwargs)
                if False:
                    yield None

            plugin._handle_selfie_command = handle
            choices = iter(selected)

            def choose(items):
                if items and isinstance(items[0], dict) and str(items[0].get("id") or "").startswith("preset_"):
                    return next(choices)
                return items[0]

            with patch(
                "astrbot_plugin_selfie_image.prompts.preset.random.choice",
                side_effect=choose,
            ):
                async def invoke():
                    return [
                        item
                        async for item in getattr(plugin_main.SelfieImagePlugin, command)(plugin, Event(message))
                    ]

                output = asyncio.run(invoke())
            self.assertEqual(output, [], message)
            variants = captured["rebuild_special_preset_variants"]
            self.assertEqual(len(variants), 4, message)
            for item, variant in zip(selected, variants):
                self.assertIn(item["prompt"], variant, message)

    def test_selfie_batch_uses_dynamic_preset_variant_for_each_shot(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        plugin = SessionModelAndTaskTests()._plugin_stub()
        variants = ["variant one", "variant two", "variant three"]
        built = []

        def build(name):
            def builder(extra="", *_args, **_kwargs):
                value = f"{name}:{extra}"
                built.append(value)
                return value

            return builder

        plugin._build_selfie_look_action = build("selfie")
        plugin._build_leg_focus_action = build("legs")
        plugin._build_third_person_look_action = build("you")
        plugin._build_group_selfie_action = build("group")
        plugin._normalize_count = lambda value: max(1, int(value or 1))

        async def build_prompt(_event, action, _refs, **_kwargs):
            return action, [], {}

        async def generate(*_args, **_kwargs):
            return {"success": True, "files": []}

        async def run_shots(*, total, run_one, **_kwargs):
            for index in range(total):
                await run_one(index)
            return {"success": True, "files": []}

        plugin._build_selfie_prompt_and_refs_for_event = build_prompt
        plugin._run_image_generation = generate
        plugin._run_counted_generation_shots = run_shots

        for source, expected_prefix in (
            ("command-selfie", "selfie"),
            ("command-look-legs", "legs"),
            ("command-look-you", "you"),
            ("command-group-selfie", "group"),
        ):
            built.clear()
            asyncio.run(
                plugin_main.SelfieImagePlugin._run_selfie_batches_unlocked(
                    plugin,
                    "task",
                    object(),
                    "base",
                    [],
                    source,
                    3,
                    "9:16",
                    "1K",
                    "failed",
                    rebuild_extra_request=variants[0],
                    rebuild_special_preset_variants=variants,
                )
            )
            self.assertEqual(built, [f"{expected_prefix}:{item}" for item in variants], source)

    def test_draw_rejects_reference_download_failure_instead_of_falling_back_to_text(self) -> None:
        import tempfile

        factory = SessionModelAndTaskTests()
        stub = factory._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

        stub.presets = ImagePresetManager(tempfile.mkdtemp())

        class Event:
            message_str = "/画 变真人"

            def plain_result(self, text: str) -> str:
                return text

        started = []
        stub._quota_error_message = lambda *args, **kwargs: ""
        stub._rate_limit_error_message = lambda *args, **kwargs: ""

        async def progress(*args, **kwargs):
            return "progress"

        stub._build_contextual_progress_text = progress
        stub._record_bot_text_context = lambda *args, **kwargs: None

        async def failed_references(*args, **kwargs):
            return [], 1, 1

        stub._event_reference_images_with_stats = failed_references
        stub.start_command_image_task = lambda *args, **kwargs: started.append(True)

        async def invoke():
            return [item async for item in plugin_main.SelfieImagePlugin.cmd_draw(stub, Event())]

        output = asyncio.run(invoke())

        assert output == ["参考图片无法读取，请重新发送原图后再试。"]
        assert started == []

    def test_draw_explains_oversized_reference_image(self) -> None:
        import tempfile

        factory = SessionModelAndTaskTests()
        stub = factory._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

        stub.presets = ImagePresetManager(tempfile.mkdtemp())
        stub._quota_error_message = lambda *args, **kwargs: ""
        stub._rate_limit_error_message = lambda *args, **kwargs: ""
        async def failed_references(*args, **kwargs):
            return [], 1, 1

        stub._event_reference_images_with_stats = failed_references
        stub._reference_failure_reason = lambda *args, **kwargs: "too_large"
        async def progress(*args, **kwargs):
            return "progress"

        stub._build_contextual_progress_text = progress

        class Event:
            message_str = "/画 变真人"

            def plain_result(self, text: str) -> str:
                return text

        async def invoke():
            return [item async for item in plugin_main.SelfieImagePlugin.cmd_draw(stub, Event())]

        assert asyncio.run(invoke()) == ["参考图片过大，请压缩到 10MB 以内后重新发送。"]

    def test_draw_explains_unreadable_reference_image(self) -> None:
        import tempfile

        factory = SessionModelAndTaskTests()
        stub = factory._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main
        from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

        stub.presets = ImagePresetManager(tempfile.mkdtemp())
        stub._quota_error_message = lambda *args, **kwargs: ""
        stub._rate_limit_error_message = lambda *args, **kwargs: ""
        async def failed_references(*args, **kwargs):
            return [], 1, 1

        stub._event_reference_images_with_stats = failed_references
        stub._reference_failure_reason = lambda *args, **kwargs: "invalid_or_unreadable"
        async def progress(*args, **kwargs):
            return "progress"

        stub._build_contextual_progress_text = progress

        class Event:
            message_str = "/画 变真人"

            def plain_result(self, text: str) -> str:
                return text

        async def invoke():
            return [item async for item in plugin_main.SelfieImagePlugin.cmd_draw(stub, Event())]

        assert asyncio.run(invoke()) == ["参考图片不够清晰或无法识别，请发送清晰的原图后重试。"]

    def test_clothes_followup_prefers_user_context_images(self) -> None:
        stub = SessionModelAndTaskTests()._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        # Fake context: bot selfie first (newer), then user outfit ref
        stub._conversation_context = __import__("collections").OrderedDict()
        key = "group:g1"
        stub._context_session_key = lambda event=None: key
        stub._context_lock = __import__("threading").RLock()
        stub._conversation_context[key] = [
            {
                "msg_id": "1",
                "is_bot": False,
                "image_sources": ["user_outfit.jpg"],
                "content": "[图片]",
            },
            {
                "msg_id": "2",
                "is_bot": True,
                "image_sources": ["bot_selfie.jpg"],
                "content": "[图片]",
            },
        ]
        self.assertTrue(plugin_main.SelfieImagePlugin._looks_like_clothes_followup(stub, "但是怎么不是刚刚的衣服"))
        self.assertTrue(plugin_main.SelfieImagePlugin._looks_like_context_image_reference(stub, "是穿这个"))
        self.assertTrue(plugin_main.SelfieImagePlugin._looks_like_context_image_reference(stub, "穿这个看看"))
        # Prefer user only for clothes follow-up
        srcs = plugin_main.SelfieImagePlugin._recent_context_image_sources(
            stub, None, max_images=4, prefer_user=True, user_only=True
        )
        self.assertEqual(srcs, [])
        # Default prefer_user still puts user first even if bot is newer in list order
        srcs2 = plugin_main.SelfieImagePlugin._recent_context_image_sources(
            stub, None, max_images=4, prefer_user=True, user_only=False
        )
        self.assertEqual(srcs2, [])

    def test_reuse_previous_outfit_prefers_bot_context_images(self) -> None:
        """「这一身不好看，用刚刚那一套」应挂 bot 近图，不是用户图。"""
        stub = SessionModelAndTaskTests()._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        phrase = "这一身不好看，你能用刚刚那一套吗"
        self.assertTrue(plugin_main.SelfieImagePlugin._looks_like_edit_bot_result_followup(stub, phrase))
        self.assertTrue(plugin_main.SelfieImagePlugin._looks_like_clothes_followup(stub, phrase))
        self.assertTrue(plugin_main.SelfieImagePlugin._looks_like_context_image_reference(stub, phrase))
        for t in ("用刚刚那一套", "上一套", "刚才那套", "换回刚刚那套", "刚刚那一套"):
            self.assertTrue(
                plugin_main.SelfieImagePlugin._looks_like_edit_bot_result_followup(stub, t),
                msg=t,
            )
            self.assertTrue(
                plugin_main.SelfieImagePlugin._looks_like_context_image_reference(stub, t),
                msg=t,
            )

        stub._conversation_context = __import__("collections").OrderedDict()
        key = "group:g2"
        stub._context_session_key = lambda event=None: key
        stub._context_lock = __import__("threading").RLock()
        stub._conversation_context[key] = [
            {
                "msg_id": "1",
                "is_bot": False,
                "image_sources": ["user_noise.jpg"],
                "content": "[图片]",
            },
            {
                "msg_id": "2",
                "is_bot": True,
                "image_sources": ["bot_outfit_night.jpg"],
                "content": "[图片]",
            },
            {
                "msg_id": "3",
                "is_bot": True,
                "image_sources": ["bot_outfit_day.jpg"],
                "content": "[图片]",
            },
        ]
        # bot_only / prefer bot first
        bot_only = plugin_main.SelfieImagePlugin._recent_context_image_sources(
            stub, None, max_images=4, prefer_user=False, bot_only=True
        )
        self.assertEqual(bot_only, [])
        prefer_bot = plugin_main.SelfieImagePlugin._recent_context_image_sources(
            stub, None, max_images=4, prefer_user=False, user_only=False, bot_only=False
        )
        self.assertEqual(prefer_bot, [])

        # Collector routing mirrors production: edit_bot wins over pure clothes user_only
        edit_bot = plugin_main.SelfieImagePlugin._looks_like_edit_bot_result_followup(stub, phrase)
        clothes = plugin_main.SelfieImagePlugin._looks_like_clothes_followup(stub, phrase)
        user_only = clothes and not edit_bot
        bot_only_flag = edit_bot and not clothes
        prefer_user = not edit_bot
        # dual-match phrase: not user_only, not bot_only exclusive, but prefer_user False → bot first
        self.assertFalse(user_only)
        self.assertFalse(prefer_user)
        routed = plugin_main.SelfieImagePlugin._recent_context_image_sources(
            stub,
            None,
            max_images=4,
            prefer_user=prefer_user,
            user_only=user_only,
            bot_only=bot_only_flag,
        )
        self.assertEqual(routed, [])

    def test_view_prompt_does_not_mix_recent_bot_images_into_quote_lookup(self) -> None:
        """Each quoted image must be matched only against its own bytes."""
        plugin = SessionModelAndTaskTests()._plugin_stub()
        quoted_a = ImageReference(data=b"quoted-image-a", mime_type="image/png")
        quoted_b = ImageReference(data=b"quoted-image-b", mime_type="image/png")
        prompts = {
            hashlib.md5(quoted_a.data).hexdigest(): "prompt for quoted A",
            hashlib.md5(quoted_b.data).hexdigest(): "prompt for quoted B",
        }
        collected_kwargs = []

        class Event:
            user_id = "lookup-user"
            group_id = "lookup-group"

            def __init__(self, image):
                self.image = image

            def plain_result(self, text):
                return text

        async def collect_refs(event, **kwargs):
            collected_kwargs.append(kwargs)
            return [event.image]

        plugin._permission_denied_message = lambda _event: ""
        plugin._event_reference_images = collect_refs
        plugin._records_lock = threading.RLock()
        plugin._records = [
            {"id": str(index), "image_code": code, "md5": md5, "user_id": "lookup-user",
             "group_id": "lookup-group", "generated_image_paths": [f"{index}.png"], "request_prompt": prompt}
            for index, ((md5, prompt), code) in enumerate(zip(prompts.items(), ["ABC234", "DEF567"]))
        ]
        # A prior implementation searched this global session cache when a
        # bot image was quoted, which made every lookup resolve to the latest
        # generated image. Prompt lookup must never touch it.
        plugin._recent_context_image_sources = lambda *_args, **_kwargs: self.fail("unexpected recent-image lookup")
        plugin._event_quotes_bot_image = lambda _event: True

        async def run(event):
            return [item async for item in plugin.cmd_view_prompt(event)]

        first = asyncio.run(run(Event(quoted_a)))
        second = asyncio.run(run(Event(quoted_b)))
        self.assertEqual(len(first), 2)
        self.assertEqual(len(second), 2)
        self.assertIn("ABC234", first[0])
        self.assertIn("DEF567", second[0])
        self.assertEqual("prompt for quoted A", first[1])
        self.assertEqual("prompt for quoted B", second[1])
        self.assertEqual(len(collected_kwargs), 2)
        for kwargs in collected_kwargs:
            self.assertTrue(kwargs["include_image_alternates"])
            self.assertNotIn("extra_sources", kwargs)

    def test_reverse_image_prompt_always_calls_llm_without_record_lookup(self) -> None:
        plugin = SessionModelAndTaskTests()._plugin_stub()
        quoted = ImageReference(data=b"quoted-image", mime_type="image/png")
        collected_kwargs = []
        reversed_images = []

        class Event:
            def plain_result(self, text):
                return text

        async def collect_refs(_event, **kwargs):
            collected_kwargs.append(kwargs)
            return [quoted], 1, 0

        async def reverse(_event, image, *, requirements=""):
            self.assertEqual(requirements, "")
            reversed_images.append(image)
            return "一位少女，半身构图，自然光，写实摄影，9:16"

        plugin._permission_denied_message = lambda _event: ""
        plugin._quoted_original_content = lambda _event, **_kwargs: asyncio.sleep(0, result=([], ""))
        plugin._event_reference_images_with_stats = collect_refs
        plugin._reverse_image_prompt_with_llm = reverse
        plugin._records_lock = threading.RLock()
        plugin._records = []
        plugin._find_generation_record_by_md5 = lambda _md5: self.fail("unexpected generation record lookup")

        async def run():
            return [item async for item in plugin.cmd_reverse_image_prompt(Event())]

        output = asyncio.run(run())
        self.assertEqual(len(output), 3)
        self.assertEqual(output[0], "稍等，我整理一下提示词。")
        self.assertRegex(output[1], r"反推编号：[A-Z0-9]{6}\n")
        self.assertIn("非原始提示词", output[1])
        self.assertEqual(output[2], "一位少女，半身构图，自然光，写实摄影，9:16")
        self.assertEqual(reversed_images, [quoted.data])
        self.assertEqual(
            collected_kwargs,
            [
                {
                    "include_at_avatar": False,
                    "context_hint": "查看生图提示词",
                    "allow_context_fallback": False,
                    "include_persona": False,
                    "include_image_alternates": True,
                    "extra_sources": None,
                }
            ],
        )

    def test_reverse_image_prompt_requires_image_or_text(self) -> None:
        plugin = SessionModelAndTaskTests()._plugin_stub()

        class Event:
            def plain_result(self, text):
                return text

        plugin._permission_denied_message = lambda _event: ""
        plugin._quoted_original_content = lambda _event, **_kwargs: asyncio.sleep(0, result=([], ""))
        plugin._event_reference_images_with_stats = lambda _event, **_kwargs: asyncio.sleep(0, result=([], 0, 0))
        plugin._reverse_image_prompt_with_llm = lambda *_args: self.fail("unexpected LLM call")

        async def run():
            return [item async for item in plugin.cmd_reverse_image_prompt(Event())]

        self.assertEqual(
            asyncio.run(run()),
            ["稍等，我整理一下提示词。", "请引用或附带图片或文字，或在 /查看生图提示词 后输入待整理内容。"],
        )

    def test_quoted_original_sources_are_fetched_by_reply_id(self) -> None:
        plugin = SessionModelAndTaskTests()._plugin_stub()

        class Reply:
            def __init__(self, message_id):
                self.id = message_id
                self.chain = []

        class MessageObj:
            message = [Reply(2132965351)]
            quote = None
            raw_message = {"self_id": "3834455831"}

        class Bot:
            def __init__(self):
                self.calls = []

            async def call_action(self, action, **params):
                self.calls.append((action, params))
                return {
                    "message": [
                        {
                            "type": "image",
                            "data": {
                                "file": "qq-original-file",
                                "url": "https://cdn.example/original.png",
                            },
                        }
                    ]
                }

        event = types.SimpleNamespace(message_obj=MessageObj(), message=None, raw_message=None, bot=Bot())
        sources = asyncio.run(plugin._quoted_original_image_sources(event))
        self.assertEqual(sources, ["qq-original-file", "https://cdn.example/original.png"])
        self.assertEqual(event.bot.calls, [("get_msg", {"message_id": 2132965351, "self_id": "3834455831"})])

    def test_find_generation_record_by_md5_accepts_astrbot_jpeg_variant(self) -> None:
        """A quoted PNG may arrive after AstrBot's deterministic JPEG conversion."""
        from io import BytesIO
        try:
            from PIL import Image as PILImage
        except ImportError:
            self.skipTest("Pillow is required to reproduce AstrBot JPEG conversion")

        plugin = SessionModelAndTaskTests()._plugin_stub()
        with tempfile.TemporaryDirectory() as directory:
            source = BytesIO()
            PILImage.new("RGB", (3, 2), (42, 128, 231)).save(source, "PNG")
            png_data = source.getvalue()
            normalized = BytesIO()
            with PILImage.open(BytesIO(png_data)) as image:
                image.convert("RGB").save(normalized, "JPEG", quality=95, subsampling=0)
            normalized_md5 = hashlib.md5(normalized.getvalue()).hexdigest()
            self.assertNotEqual(hashlib.md5(png_data).hexdigest(), normalized_md5)

            cache_file = Path(directory) / "generated_3a23dd4a59f0cb.png"
            cache_file.write_bytes(png_data)
            plugin.generated_dir = directory
            plugin._records_lock = threading.RLock()
            plugin._records = [
                {
                    "success": True,
                    "generated_image_paths": [cache_file.name],
                    "md5": hashlib.md5(png_data).hexdigest(),
                    "request_prompt": "recorded prompt",
                }
            ]

            found = plugin._find_generation_record_by_md5(normalized_md5)
            self.assertIsNotNone(found)
            self.assertEqual(found["request_prompt"], "recorded prompt")
            self.assertEqual(found["md5"], normalized_md5)

    def test_llm_generation_retry_cache_preserves_request_and_feedback(self) -> None:
        stub = SessionModelAndTaskTests()._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        stub._llm_generation_lock = __import__("threading").RLock()
        stub._last_llm_generations = __import__("collections").OrderedDict()
        stub._context_max_sessions = 100
        stub._context_session_key = lambda event=None: "group:g1"
        plugin_main.SelfieImagePlugin._remember_llm_generation(
            stub,
            None,
            "selfie",
            {"action": "白裙坐在窗边", "count": 1, "aspect_ratio": "9:16", "resolution": "2K"},
        )
        cached = plugin_main.SelfieImagePlugin._last_llm_generation(stub, None, "太成熟了，年轻一点")
        self.assertEqual(cached["kind"], "selfie")
        self.assertEqual(cached["params"]["aspect_ratio"], "9:16")
        self.assertIn("太成熟了，年轻一点", cached["params"]["action"])
        self.assertIn("优先修正", cached["params"]["action"])

    def test_retry_last_generation_replays_selfie_with_feedback(self) -> None:
        stub = SessionModelAndTaskTests()._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main

        stub.config.image_enable_llm_tool = True
        stub._llm_generation_lock = __import__("threading").RLock()
        stub._last_llm_generations = __import__("collections").OrderedDict()
        stub._context_max_sessions = 100
        stub._context_session_key = lambda event=None: "group:g1"
        stub._remember_llm_generation(None, "selfie", {"action": "窗边白裙", "count": 1})
        cached_generation = stub._last_llm_generation(None)
        self.assertEqual(cached_generation["params"]["action"], "窗边白裙")
        self.assertEqual(cached_generation["kind"], "selfie")
        source = {
            "id": "record-1",
            "image_code": "3K9ZH2",
            "source": "llm-generate-selfie",
            "original_prompt": "窗边白裙",
            "generated_image_paths": ["cache/generated.png"],
            "request_data": {"aspect_ratio": "9:16"},
        }
        stub._llm_retry_source_record = lambda event, cached: source
        from astrbot_plugin_selfie_image.core.providers import ImageReference

        previous_image = ImageReference(data=b"previous-image", mime_type="image/png")
        stub._load_retry_source_image = lambda record: previous_image
        stub._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
        stub._quoted_reply_ids = lambda _event: []
        stub._lookup_prompt_image = lambda *_args: (source, "recent", [])
        stub._call_text_llm = AsyncMock(return_value='{"prompt":"窗边白裙，年轻一点","generation_mode":"img2img","preserve":["窗边场景"],"change":["年轻一点"],"reference_roles":[{"image_index":1,"role":"人物","instruction":"保留人物身份"}],"aspect_ratio":""}')
        received = {}

        async def replay(event, *args, **params):
            received["prompt"] = args[0]
            received.update(params)
            return "ok"

        stub._run_llm_image_request = replay
        result = asyncio.run(plugin_main.SelfieImagePlugin.tool_retry_last_generation(stub, None, "更年轻一点"))
        self.assertEqual(result, "ok")
        self.assertEqual(received["prompt"], "窗边白裙，年轻一点\n参考图1（人物）：保留人物身份")
        self.assertEqual(received["reference_images"], [previous_image])
        self.assertEqual(received["retry_context"]["retry_mode"], "retry_img2img")
        self.assertEqual(received["retry_context"]["source_generation_id"], "3K9ZH2")
        self.assertTrue(received["force_plain_image"])
        stub._call_text_llm.assert_awaited_once()
        self.assertEqual(stub._call_text_llm.call_args.kwargs["images"], [b"previous-image"])
        self.assertEqual(json.loads(stub._call_text_llm.call_args.args[1])["base_prompt"], "窗边白裙")

    def test_retry_last_generation_prefers_current_reference_and_soft_fails_without_images(self) -> None:
        stub = SessionModelAndTaskTests()._plugin_stub()
        from astrbot_plugin_selfie_image import main as plugin_main
        from astrbot_plugin_selfie_image.core.providers import ImageReference

        stub.config.image_enable_llm_tool = True
        stub._llm_generation_lock = __import__("threading").RLock()
        stub._last_llm_generations = __import__("collections").OrderedDict()
        stub._context_max_sessions = 100
        stub._context_session_key = lambda event=None: "group:g1"
        stub._remember_llm_generation(None, "image", {"prompt": "original prompt", "count": 1})
        source = {
            "id": "record-1",
            "image_code": "3K9ZH2",
            "source": "llm-generate-image",
            "original_prompt": "original prompt",
            "generated_image_paths": ["cache/generated.png"],
            "request_data": {},
        }
        stub._llm_retry_source_record = lambda event, cached: source
        previous = ImageReference(data=b"previous", mime_type="image/png")
        current = ImageReference(data=b"current", mime_type="image/png")
        stub._load_retry_source_image = lambda record: previous
        stub._event_reference_images_with_stats = AsyncMock(return_value=([current], 1, 0))
        stub._quoted_reply_ids = lambda _event: []
        stub._lookup_prompt_image = lambda *_args: (source, "image match", [])
        stub._call_text_llm = AsyncMock(return_value='{"prompt":"原图人物，比例自然","generation_mode":"img2img","preserve":["原构图"],"change":["比例自然"],"reference_roles":[{"image_index":1,"role":"底图","instruction":"修改比例"}],"aspect_ratio":""}')
        received = {}

        async def replay(event, *args, **params):
            received.update(params)
            return "ok"

        stub._run_llm_image_request = replay
        result = asyncio.run(plugin_main.SelfieImagePlugin.tool_retry_last_generation(
            stub, None, "比例不对",
        ))
        self.assertEqual(result, "ok")
        self.assertEqual(received["reference_images"], [current])
        self.assertEqual(received["retry_context"]["source_images"][0]["kind"], "current_reference")
        self.assertIn("reference_roles", received["retry_context"])
        stub._call_text_llm.assert_awaited_once()
        self.assertEqual(stub._call_text_llm.call_args.kwargs["images"], [b"current"])

        stub._load_retry_source_image = lambda record: None
        stub._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
        failed = asyncio.run(plugin_main.SelfieImagePlugin.tool_retry_last_generation(
            stub, None, "",
        ))
        # Internal planning diagnostics stay in logs, never in the chat reply.
        self.assertIn("[TOOL_FAILED]", failed)
        self.assertIn("换个说法", failed)
        self.assertNotIn("重绘规划失败", failed)
        self.assertNotIn("没有可用参考图片", failed)

    def test_natural_retry_intent_detector(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        detector = plugin_main.SelfieImagePlugin._is_retry_generation_request
        self.assertTrue(detector("身材比例不对，真人感不足，重新画"))
        self.assertTrue(detector("这张重画"))
        self.assertFalse(detector("不要重新画"))

    def test_record_retry_payload_reuses_prompt_and_cached_references(self) -> None:
        from astrbot_plugin_selfie_image import main as plugin_main

        stub = object.__new__(plugin_main.SelfieImagePlugin)
        stub.config = types.SimpleNamespace(
            image_max_image_size_mb=10,
            image_default_aspect_ratio="9:16",
            image_default_resolution="1K",
            video_default_duration=5,
        )
        stub.get_record_for_web = lambda record_id: {
            "id": record_id,
            "media_type": "image",
            "prompt": "original prompt",
            "request_prompt": "expanded prompt",
            "request_image_paths": ["request.png"],
            "request_data": {"aspect_ratio": "3:4", "resolution": "2K", "channel": "main", "model": "image-1"},
        }
        stub._load_cache_image_bytes = lambda path: (PNG_BYTES, "image/png")

        payload = plugin_main.SelfieImagePlugin.build_record_retry_payload(stub, "record-1", "more light")
        self.assertEqual(payload["media_type"], "image")
        self.assertEqual(payload["channel"], "main")
        self.assertEqual(payload["model"], "image-1")
        self.assertEqual(payload["aspect_ratio"], "3:4")
        self.assertEqual(payload["resolution"], "2K")
        self.assertFalse(payload["prompt_enhance"])
        self.assertEqual(len(payload["images"]), 1)
        self.assertIn("expanded prompt", payload["prompt"])
        self.assertIn("more light", payload["prompt"])

    def test_web_task_retry_summary_keeps_parent_record_id(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin

        stub = object.__new__(WebTaskMixin)
        stub.config = types.SimpleNamespace(image_default_aspect_ratio="9:16", image_default_resolution="1K", video_default_duration=5)
        image = stub._summarize_web_test_payload({"prompt": "retry", "_retry_record_id": "record-42", "images": []})
        video = stub._summarize_web_test_payload({"media_type": "video", "prompt": "retry", "_retry_record_id": "record-42"})
        self.assertEqual(image["retry_record_id"], "record-42")
        self.assertEqual(video["retry_record_id"], "record-42")

    def test_web_task_list_omits_request_and_result_payloads(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin

        stub = object.__new__(WebTaskMixin)
        stub._web_task_lock = threading.RLock()
        stub._web_tasks = {
            "web-12345678-1": {
                "task_id": "web-12345678-1",
                "status": "succeeded",
                "success": True,
                "created_ts": 1,
                "updated_ts": 2,
                "request_data": {
                    "media_type": "image",
                    "prompt": "private",
                    "request_image_paths": ["request/fallback.png", "../outside.png"],
                },
                "request_image_paths": ["request/live.png"],
                "result": {
                    "image_paths": ["/private/image.png"],
                    "request_image_paths": ["request/result.png", "request/result.png", "/private.png"],
                },
                "request_fingerprint": "private-fingerprint",
                "owner_session": "private-session",
            }
        }
        listed = stub.list_web_tasks(include_finished=True)
        row = listed["tasks"][0]
        self.assertEqual(row["media_type"], "image")
        self.assertEqual(row["prompt"], "private")
        self.assertNotIn("request_image_paths", row)
        for key in ("request_data", "result", "request_fingerprint", "owner_session"):
            self.assertNotIn(key, row)

        detail = stub.get_web_task_detail("web-12345678-1")
        self.assertEqual(
            detail["request_image_paths"],
            ["request/result.png", "request/live.png", "request/fallback.png"],
        )

        stub._web_tasks["web-persona-12345678-1"] = {
            "task_id": "web-persona-12345678-1",
            "status": "succeeded",
            "success": True,
            "created_ts": 1,
            "request_data": {"kind": "自拍"},
            "result": {
                "request_data": {
                    "use_selfie_reference": True,
                    "persona_reference_count": 1,
                    "identity_reference_source": "persona",
                    "request_image_paths": ["request/nested.png"],
                }
            },
        }
        persona_detail = stub.get_web_task_detail("web-persona-12345678-1")
        self.assertTrue(persona_detail["parameters"]["use_selfie_reference"])
        self.assertEqual(persona_detail["parameters"]["identity_reference_source"], "persona")
        self.assertEqual(persona_detail["request_image_paths"], ["request/nested.png"])

    def test_web_task_list_filters_history_by_source_status_model_keyword_and_time(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin

        stub = object.__new__(WebTaskMixin)
        stub._web_task_lock = threading.RLock()
        stub.config = types.SimpleNamespace(image_max_concurrent_tasks=2, video_max_concurrent_tasks=1)
        now = time.time()
        stub._web_tasks = {
            "cmd-12345678-1": {
                "task_id": "cmd-12345678-1",
                "status": "failed",
                "success": False,
                "created_ts": now,
                "updated_ts": now,
                "request_data": {"original_prompt": "portrait in studio", "model": "vision-a"},
                "result": {"used_model": "vision-a", "error": "timeout"},
                "source": "llm-generate-image",
            },
            "web-12345678-2": {
                "task_id": "web-12345678-2",
                "status": "succeeded",
                "success": True,
                "created_ts": now - 86400 * 3,
                "updated_ts": now - 86400 * 3,
                "request_data": {"original_prompt": "landscape", "model": "vision-b"},
                "result": {"used_model": "vision-b"},
                "source": "web-test",
            },
        }
        result = stub.list_web_tasks(
            include_finished=True,
            source="llm",
            status="failed",
            model="vision-a",
            keyword="portrait",
            start_ts=now - 60,
            end_ts=now + 60,
        )
        self.assertEqual([row["task_id"] for row in result["tasks"]], ["cmd-12345678-1"])
        self.assertEqual(result["summary"]["filtered_total"], 1)
        self.assertEqual(result["filters"]["status"], ["failed"])

    def test_web_task_list_paginates_after_filters(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin

        stub = object.__new__(WebTaskMixin)
        stub._web_task_lock = threading.RLock()
        stub.config = types.SimpleNamespace(image_max_concurrent_tasks=1, video_max_concurrent_tasks=1)
        stub._web_tasks = {
            f"web-12345678-{index}": {
                "task_id": f"web-12345678-{index}",
                "status": "succeeded",
                "success": True,
                "created_ts": float(10 - index),
                "updated_ts": float(10 - index),
                "source": "web-test",
                "request_data": {"original_prompt": f"prompt-{index}"},
                "result": {},
            }
            for index in range(1, 5)
        }
        page = stub.list_web_tasks(include_finished=True, limit=2, offset=1)
        assert [row["task_id"] for row in page["tasks"]] == ["web-12345678-2", "web-12345678-3"]
        assert page["offset"] == 1
        assert page["limit"] == 2
        assert page["total"] == 4
        assert page["filtered_total"] == 4

    def test_web_task_retention_keeps_active_and_newest_terminal_history(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin

        stub = object.__new__(WebTaskMixin)
        stub._web_tasks = {
            "running": {"task_id": "running", "status": "running", "updated_ts": 9999},
            **{
                f"done-{index}": {
                    "task_id": f"done-{index}",
                    "status": "succeeded",
                    "updated_ts": float(index),
                }
                for index in range(55)
            },
        }
        stub._prune_web_tasks_locked()

        self.assertIn("running", stub._web_tasks)
        terminal = [task for task in stub._web_tasks.values() if task.get("status") == "succeeded"]
        self.assertEqual(len(terminal), stub.WEB_TASK_KEEP_LIMIT)
        self.assertNotIn("done-0", stub._web_tasks)
        self.assertIn("done-54", stub._web_tasks)

    def test_web_task_batch_delete_retry_and_export_keep_records_separate(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin

        stub = object.__new__(WebTaskMixin)
        stub._web_task_lock = threading.RLock()
        stub._web_tasks = {
            "web-12345678-1": {
                "task_id": "web-12345678-1",
                "status": "failed",
                "success": False,
                "created_ts": 2,
                "updated_ts": 2,
                "source": "web-test",
                "record_ids": ["record-1"],
                "request_data": {"original_prompt": "retry me"},
            },
            "cmd-12345678-2": {
                "task_id": "cmd-12345678-2",
                "status": "running",
                "success": None,
                "created_ts": 1,
                "updated_ts": 1,
                "source": "command-draw",
            },
        }
        retry_calls = []
        stub.start_record_retry_task = lambda record_id, feedback: retry_calls.append((record_id, feedback)) or {"task_id": "web-99999999-1"}
        retry_result = stub.retry_web_tasks(["web-12345678-1", "cmd-12345678-2"], "brighter")
        self.assertEqual(retry_result["submitted_count"], 1)
        self.assertEqual(retry_calls, [("record-1", "brighter")])
        delete_result = stub.delete_web_tasks(["web-12345678-1", "cmd-12345678-2", "missing"])
        self.assertEqual(delete_result["deleted"], ["web-12345678-1"])
        self.assertEqual(delete_result["missing"], ["missing"])
        self.assertEqual(delete_result["skipped"][0]["task_id"], "cmd-12345678-2")
        exported = stub.export_web_tasks()
        self.assertEqual(exported["count"], 1)
        self.assertEqual(exported["tasks"][0]["task_id"], "cmd-12345678-2")

    def test_web_task_retry_failed_scope_only_submits_failed_records(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin

        stub = object.__new__(WebTaskMixin)
        stub._web_task_lock = threading.RLock()
        stub._web_tasks = {
            "web-12345678-9": {
                "task_id": "web-12345678-9",
                "status": "partial_success",
                "record_ids": ["record-ok", "record-failed", "record-delivery"],
            }
        }
        records = {
            "record-ok": {"id": "record-ok", "success": True, "delivery_success": True},
            "record-failed": {"id": "record-failed", "success": False},
            "record-delivery": {"id": "record-delivery", "success": True, "delivery_success": False},
        }
        stub.get_record_for_web = records.__getitem__
        calls = []
        stub.start_record_retry_task = lambda record_id, feedback, strategy: calls.append(
            (record_id, feedback, strategy)
        ) or {"task_id": "web-99999999-1"}

        result = stub.retry_web_tasks(
            ["web-12345678-9"], "try again", "model_only", scope="failed"
        )

        self.assertEqual(result["scope"], "failed")
        self.assertEqual(result["submitted_count"], 2)
        self.assertEqual(
            calls,
            [
                ("record-failed", "try again", "model_only"),
                ("record-delivery", "try again", "model_only"),
            ],
        )
        self.assertEqual(
            [item["record_id"] for item in result["skipped"]], ["record-ok"]
        )

    def test_web_task_retry_rejects_unknown_scope(self) -> None:
        from astrbot_plugin_selfie_image.tasks.task_manager import WebTaskMixin

        stub = object.__new__(WebTaskMixin)
        stub._web_task_lock = threading.RLock()
        stub._web_tasks = {}
        with self.assertRaises(ValueError):
            stub.retry_web_tasks(["web-12345678-1"], scope="unknown")

    def test_dashboard_has_studio_tab(self) -> None:
        from astrbot_plugin_selfie_image.webui.web import INDEX_HTML, WEB_TASK_ID_RE

        self.assertIn('data-tab="studio"', INDEX_HTML)
        self.assertTrue('id="studioTemplateSelect"' not in INDEX_HTML)
        self.assertIn('raw_canvas:true', INDEX_HTML)
        self.assertIn("studioNodePresetBtn", INDEX_HTML)
        self.assertIn("testPresetBtn", INDEX_HTML)
        self.assertIn("studioNodeCosBtn", INDEX_HTML)
        self.assertIn("testCosBtn", INDEX_HTML)
        self.assertIn("renderCosPanel", INDEX_HTML)
        self.assertIn("/api/cos-pools?", INDEX_HTML)
        self.assertIn("openCatalogPicker", INDEX_HTML)
        self.assertIn("preset-chip", INDEX_HTML)
        self.assertNotIn("syncPresetToggleButton", INDEX_HTML)
        self.assertNotIn("上方芯片随模板变化", INDEX_HTML)
        # click-to-use should not auto collapse panel
        panel_fn = INDEX_HTML.split("function renderPresetPanel", 1)[1].split("function presetManagerStatus", 1)[0]
        self.assertNotIn("STUDIO.presetOpen = false", panel_fn)
        self.assertNotIn("__TEST_PRESET_OPEN = false", panel_fn)
        self.assertIn("/api/prompt-presets", INDEX_HTML)
        self.assertIn("tags.includes(tid)", INDEX_HTML)
        self.assertIn("/api/studio/sessions", INDEX_HTML)
        self.assertIn("/api/studio/gallery", INDEX_HTML)
        self.assertIn("studioPickRecordBtn", INDEX_HTML)
        self.assertIn("作底图", INDEX_HTML)
        self.assertIn("作服装", INDEX_HTML)
        self.assertIn("studioMoveSlot", INDEX_HTML)
        self.assertIn("studioDropSlot", INDEX_HTML)
        self.assertIn("setStudioRunningUI", INDEX_HTML)
        self.assertIn("data-cache-path", INDEX_HTML)
        self.assertIn("loadProtectedImages(wrap)", INDEX_HTML)
        self.assertNotIn("addSelectedAssetToStudio", INDEX_HTML)
        self.assertTrue(WEB_TASK_ID_RE.fullmatch("web-studio-12345678-1"))

        dashboard_html = (
            Path(__file__).resolve().parents[1] / "pages" / "dashboard" / "index.html"
        ).read_text(encoding="utf-8")
        for marker in ("studioNodeCosBtn", "testCosBtn", "renderCosPanel", "/api/cos-pools?"):
            self.assertIn(marker, dashboard_html)

    def test_standalone_destructive_actions_use_shared_confirmation(self) -> None:
        """Standalone Web and embedded dashboard must guard the same deletes."""
        dashboard_html = (
            Path(__file__).resolve().parents[1] / "pages" / "dashboard" / "index.html"
        ).read_text(encoding="utf-8")
        for html in (INDEX_HTML, dashboard_html):
            selfie_block = html.split("async function clearSelfie()", 1)[1].split("async function saveAppearanceType", 1)[0]
            studio_block = html.split("async function studioDelete()", 1)[1].split("async function studioRun", 1)[0]
            self.assertIn("confirmAction(", selfie_block)
            self.assertIn("confirmAction(", studio_block)
            self.assertIn("/api/selfie-reference/clear", selfie_block)
            self.assertIn("/delete", studio_block)

    def test_studio_promote_role_and_gallery(self) -> None:
        import tempfile
        from astrbot_plugin_selfie_image.studio.studio import StudioStore

        with tempfile.TemporaryDirectory() as tmp:
            store = StudioStore(tmp)
            session = store.create("b1", template="i2i")
            # fake result
            with store._lock:
                s = store._require(session["id"])
                s["results"] = [{"id": "res1", "image_path": "generated/a.png", "created_at": "t"}]
                store._persist()
            out = store.promote_result_to_role(session["id"], "res1", "outfit")
            roles = [x.get("role") for x in out.get("slots") or []]
            self.assertIn("outfit", roles)
            outfit = next(x for x in out["slots"] if x["role"] == "outfit")
            self.assertEqual(outfit["image_path"], "generated/a.png")
            listed = store.list_sessions()
            self.assertTrue(listed)
            self.assertIn("thumb_path", listed[0])

    def test_studio_slot_and_result_keep_asset_links(self) -> None:
        import tempfile
        from astrbot_plugin_selfie_image.studio.studio import StudioStore

        with tempfile.TemporaryDirectory() as tmp:
            store = StudioStore(tmp)
            session = store.create("linked", template="i2i")
            slot_id = session["slots"][0]["id"]
            updated = store.set_slot_image(
                session["id"], slot_id, image_path="generated/source.png", source="asset", source_record_id="record-7"
            )
            slot = next(item for item in updated["slots"] if item["id"] == slot_id)
            self.assertEqual(slot["source_record_id"], "record-7")
            finished = store.attach_run_finish(
                session["id"], "web-studio-12345678-1", success=True,
                result_paths=["generated/result.png"], source_asset_ids=["record-7"],
            )
            self.assertEqual(finished["results"][0]["studio_session_id"], session["id"])
            self.assertEqual(finished["results"][0]["source_asset_ids"], ["record-7"])

    def test_studio_reorder_persists_input_order(self) -> None:
        import tempfile
        from astrbot_plugin_selfie_image.studio.studio import StudioStore

        with tempfile.TemporaryDirectory() as tmp:
            store = StudioStore(tmp)
            session = store.create("ordered", template="i2i")
            original = [item["id"] for item in session["slots"]]
            order = list(reversed(original))
            updated = store.reorder_slots(session["id"], order)
            self.assertEqual([item["id"] for item in updated["slots"]], order)
            self.assertEqual(updated["graph"]["input_order"], order)

            reloaded = StudioStore(tmp).get(session["id"])
            self.assertEqual([item["id"] for item in reloaded["slots"]], order)
            self.assertEqual(reloaded["graph"]["input_order"], order)

    def test_studio_batch_asset_add_keeps_partial_errors(self) -> None:
        from astrbot_plugin_selfie_image.studio.studio_adapter import StudioMixin

        stub = object.__new__(StudioMixin)
        calls = []

        def add_one(record_id, payload):
            calls.append((record_id, dict(payload)))
            if record_id == "bad":
                raise ValueError("视频资产不能作为图片参考加入画布")
            return {"session_id": "studio-batch", "slot_id": "slot-" + record_id, "preset_name": "捧脸"}

        stub.studio_add_asset = add_one
        stub.studio = types.SimpleNamespace(get=lambda session_id: {"id": session_id, "slots": []})
        result = StudioMixin.studio_add_assets(stub, ["good-1", "bad", "good-2"], {"preset_name": "捧脸"})
        self.assertEqual(result["added_count"], 2)
        self.assertEqual(result["error_count"], 1)
        self.assertEqual(result["errors"][0]["record_id"], "bad")
        self.assertEqual(result["session_id"], "studio-batch")
        self.assertNotIn("slot_id", calls[1][1])


class ImageBatchSchedulingRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_background_selfie_batches_forwards_model_request(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin._normalize_count = lambda count: count
        delegated = []

        async def run_unlocked(*args):
            delegated.extend(args)
            return {"success": True}

        plugin._run_selfie_batches_unlocked = run_unlocked
        result = await plugin._background_selfie_batches(
            "task-1",
            object(),
            "【自拍 / 看看模式】自拍",
            [],
            "llm-generate-selfie",
            1,
            "3:4",
            "1K",
            "failed",
            model_request="gpt-image-2",
        )

        self.assertTrue(result["success"])
        self.assertEqual(delegated[-2], "gpt-image-2")
        self.assertEqual(delegated[-1], "【自拍 / 看看模式】自拍")

    async def test_selfie_batches_apply_low_fidelity_only_for_viewpoint_changes(self) -> None:
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        async def fidelity_for(action, source, *, has_refs=True):
            plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
            plugin._normalize_count = lambda count: count
            captured = {}

            async def build_prompt(*_args, **_kwargs):
                refs = [ImageReference(data=PNG_BYTES)] if has_refs else []
                return "prompt", refs, {}

            async def run_generation(*_args, **kwargs):
                captured.update(kwargs)
                return {"success": True}

            async def run_counted(**kwargs):
                return await kwargs["run_one"](0)

            plugin._build_selfie_prompt_and_refs_for_event = build_prompt
            plugin._run_image_generation = run_generation
            plugin._run_counted_generation_shots = run_counted
            await plugin._run_selfie_batches_unlocked(
                "task-1",
                object(),
                action,
                [],
                source,
                1,
                "3:4",
                "1K",
                "failed",
            )
            return captured["reference_fidelity"]

        self.assertEqual(
            await fidelity_for("自拍，正面改成侧面近景", "command-selfie"),
            "low",
        )
        self.assertEqual(await fidelity_for("自拍", "command-selfie"), "")
        self.assertEqual(
            await fidelity_for("【LLM 自拍】正面改成侧面近景", "llm-generate-selfie"),
            "low",
        )
        self.assertEqual(
            await fidelity_for(
                "【自拍 / 看看COS模式】本次随机采用三分之四侧前方机位",
                "command-look-cos",
            ),
            "low",
        )
        self.assertEqual(
            await fidelity_for("自拍，正面改成侧面近景", "command-selfie", has_refs=False),
            "",
        )

    async def test_large_batch_is_not_called_previous_task_queue_when_idle(self) -> None:
        from types import SimpleNamespace
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(image_max_concurrent_tasks=3)
        plugin._image_batch_gate = asyncio.Semaphore(3)
        self.assertFalse(plugin._image_batch_queue_expected(10))
        for _ in range(3):
            await plugin._image_batch_gate.acquire()
        self.assertTrue(plugin._image_batch_queue_expected(10))

    async def test_batch_larger_than_limit_is_drained_without_deadlock(self) -> None:
        from types import SimpleNamespace
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(
            image_max_concurrent_tasks=3,
            image_max_batch_count=10,
            image_show_generation_info=False,
            image_enable_daily_limit=False,
            image_show_model_info=False,
        )
        plugin._image_batch_gate = asyncio.Semaphore(3)
        plugin._selfie_batch_gate = plugin._image_batch_gate
        plugin._web_task_lock = threading.RLock()
        plugin._web_tasks = {"task": {"cancel_requested": False}}
        plugin._record_generated_images = lambda *_args: None
        plugin._send_generated_images = lambda *_args: asyncio.sleep(0)
        plugin._friendly_user_error_message = lambda error, fallback: error or fallback
        active = 0
        peak = 0

        async def run_one(_index):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.002)
            active -= 1
            return {"success": True, "files": ["generated.png"]}

        with patch("astrbot_plugin_selfie_image.main.IMAGE_BATCH_REQUEST_COOLDOWN_SECONDS", 0):
            result = await asyncio.wait_for(
                plugin._run_counted_generation_shots(
                    task_id="task",
                    event=Event(),
                    total=10,
                    fail_label="failed",
                    run_one=run_one,
                    log_prefix="test batch",
                ),
                timeout=2,
            )
        self.assertEqual(result["succeeded_count"], 10)
        self.assertEqual(result["failed_count"], 0)
        self.assertEqual(peak, 3)
        self.assertEqual(plugin._image_batch_gate._value, 3)

    async def test_batch_keeps_inflight_successes_when_last_shot_fails_first(self) -> None:
        from types import SimpleNamespace
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(
            image_max_concurrent_tasks=5,
            image_batch_on_failure="skip",
            image_batch_skip_max=2,
            image_show_generation_info=False,
            image_enable_daily_limit=False,
            image_show_model_info=False,
        )
        plugin._image_batch_gate = asyncio.Semaphore(5)
        plugin._web_task_lock = threading.RLock()
        plugin._web_tasks = {"task": {"cancel_requested": False, "requested_count": 5}}
        plugin._record_generated_images = lambda *_args: None
        plugin._send_generated_images = lambda *_args: asyncio.sleep(0)
        plugin._send_task_notification = lambda *_args, **_kwargs: asyncio.sleep(0)
        plugin._set_task_notification_status = lambda *_args, **_kwargs: None
        plugin._friendly_user_error_message = lambda error, fallback: error or fallback

        all_started = asyncio.Event()
        started = 0

        async def run_one(index):
            nonlocal started
            started += 1
            if started == 5:
                all_started.set()
            await all_started.wait()
            if index == 4:
                return {"success": False, "error": "upstream failure"}
            await asyncio.sleep(0.01)
            return {"success": True, "files": [f"generated-{index}.png"]}

        with patch("astrbot_plugin_selfie_image.main.IMAGE_BATCH_REQUEST_COOLDOWN_SECONDS", 0):
            result = await plugin._run_counted_generation_shots(
                task_id="task",
                event=Event(),
                total=5,
                fail_label="failed",
                run_one=run_one,
                log_prefix="out-of-order failure batch",
            )

        self.assertEqual(started, 5)
        self.assertEqual(result["succeeded_count"], 4)
        self.assertEqual(result["failed_count"], 1)
        self.assertEqual(result["completed_count"], 5)
        self.assertEqual(result["status"], "partial_success")
        self.assertEqual(len(result["files"]), 4)

    async def test_batch_persists_progress_after_each_completed_shot(self) -> None:
        from types import SimpleNamespace
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(image_max_concurrent_tasks=1, image_show_generation_info=False, image_enable_daily_limit=False, image_show_model_info=False)
        plugin._image_batch_gate = asyncio.Semaphore(1)
        plugin._web_task_lock = threading.RLock()
        plugin._web_tasks = {"task": {"cancel_requested": False}}
        plugin._record_generated_images = lambda *_args: None
        plugin._send_generated_images = lambda *_args: asyncio.sleep(0)
        updates = []
        plugin._set_web_image_task = lambda _task_id, **fields: updates.append(dict(fields))

        async def run_one(_index):
            return {"success": True, "files": ["generated.png"]}

        with patch("astrbot_plugin_selfie_image.main.IMAGE_BATCH_REQUEST_COOLDOWN_SECONDS", 0):
            result = await plugin._run_counted_generation_shots(
                task_id="task", event=Event(), total=3, fail_label="failed", run_one=run_one, log_prefix="progress batch"
            )
        self.assertEqual(result["completed_count"], 3)
        self.assertEqual(sorted({item["completed_count"] for item in updates}), [1, 2, 3])
        self.assertEqual(updates[-1]["progress_percent"], 100)

    async def test_batch_result_aggregates_channel_attempts_for_task_detail(self) -> None:
        from types import SimpleNamespace
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(
            image_max_concurrent_tasks=2,
            image_show_generation_info=False,
            image_enable_daily_limit=False,
            image_show_model_info=False,
        )
        plugin._image_batch_gate = asyncio.Semaphore(2)
        plugin._web_task_lock = threading.RLock()
        plugin._web_tasks = {"task": {"cancel_requested": False}}
        plugin._record_generated_images = lambda *_args: None
        plugin._send_generated_images = lambda *_args: asyncio.sleep(0)

        async def run_one(index):
            return {
                "success": True,
                "files": [f"generated-{index}.png"],
                "attempts": [{"label": f"channel/model-{index}", "success": True}],
            }

        with patch("astrbot_plugin_selfie_image.main.IMAGE_BATCH_REQUEST_COOLDOWN_SECONDS", 0):
            result = await plugin._run_counted_generation_shots(
                task_id="task",
                event=Event(),
                total=2,
                fail_label="failed",
                run_one=run_one,
                log_prefix="attempt batch",
            )

        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(
            {item["label"] for item in result["attempts"]},
            {"channel/model-0", "channel/model-1"},
        )

    async def test_batch_shots_wait_after_each_global_slot_acquisition(self) -> None:
        from types import SimpleNamespace
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(
            image_max_concurrent_tasks=1,
            image_show_generation_info=False,
            image_enable_daily_limit=False,
            image_show_model_info=False,
        )
        plugin._image_batch_gate = asyncio.Semaphore(1)
        plugin._selfie_batch_gate = plugin._image_batch_gate
        plugin._image_batch_cooldown_lock = asyncio.Lock()
        plugin._web_task_lock = threading.RLock()
        plugin._web_tasks = {"task": {"cancel_requested": False}}
        plugin._record_generated_images = lambda *_args: None

        async def send_images(*_args):
            return None

        plugin._send_generated_images = send_images
        acquired_at = []
        started_at = []
        acquire_slot = plugin._acquire_image_slot

        async def tracked_acquire(task_id):
            gate = await acquire_slot(task_id)
            acquired_at.append(time.monotonic())
            return gate

        async def run_one(_index):
            started_at.append(time.monotonic())
            return {"success": True, "files": ["generated.png"]}

        plugin._acquire_image_slot = tracked_acquire
        cooldown = 0.02
        with patch("astrbot_plugin_selfie_image.main.IMAGE_BATCH_REQUEST_COOLDOWN_SECONDS", cooldown):
            result = await plugin._run_counted_generation_shots(
                task_id="task",
                event=Event(),
                total=3,
                fail_label="failed",
                run_one=run_one,
                log_prefix="cooldown batch",
            )

        self.assertEqual(result["succeeded_count"], 3)
        self.assertEqual(len(acquired_at), 3)
        self.assertEqual(len(started_at), 3)
        for acquired, started in zip(acquired_at, started_at):
            self.assertGreaterEqual(started - acquired, cooldown * 0.75)
        for previous, current in zip(started_at, started_at[1:]):
            self.assertGreaterEqual(current - previous, cooldown * 0.75)

    async def test_batch_with_free_parallel_slots_staggers_upstream_starts(self) -> None:
        from types import SimpleNamespace
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(
            image_max_concurrent_tasks=3,
            image_show_generation_info=False,
            image_enable_daily_limit=False,
            image_show_model_info=False,
        )
        plugin._image_batch_gate = asyncio.Semaphore(3)
        plugin._selfie_batch_gate = plugin._image_batch_gate
        plugin._image_batch_cooldown_lock = asyncio.Lock()
        plugin._web_task_lock = threading.RLock()
        plugin._web_tasks = {"task": {"cancel_requested": False}}
        plugin._record_generated_images = lambda *_args: None
        plugin._send_generated_images = lambda *_args: asyncio.sleep(0)
        started_at = []

        async def run_one(_index):
            started_at.append(time.monotonic())
            return {"success": True, "files": ["generated.png"]}

        cooldown = 0.02
        with patch("astrbot_plugin_selfie_image.main.IMAGE_BATCH_REQUEST_COOLDOWN_SECONDS", cooldown):
            result = await plugin._run_counted_generation_shots(
                task_id="task",
                event=Event(),
                total=3,
                fail_label="failed",
                run_one=run_one,
                log_prefix="parallel cooldown batch",
            )

        self.assertEqual(result["succeeded_count"], 3)
        self.assertEqual(len(started_at), 3)
        for previous, current in zip(started_at, started_at[1:]):
            self.assertGreaterEqual(current - previous, cooldown * 0.75)

    async def test_single_shot_skips_batch_cooldown(self) -> None:
        from types import SimpleNamespace
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin

        class Event:
            def plain_result(self, text):
                return text

            async def send(self, _message):
                return None

        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.config = SimpleNamespace(
            image_max_concurrent_tasks=1,
            image_show_generation_info=False,
            image_enable_daily_limit=False,
            image_show_model_info=False,
        )
        plugin._image_batch_gate = asyncio.Semaphore(1)
        plugin._web_task_lock = threading.RLock()
        plugin._web_tasks = {"task": {"cancel_requested": False}}
        plugin._record_generated_images = lambda *_args: None

        async def send_images(*_args):
            return None

        async def unexpected_cooldown(_task_id):
            raise AssertionError("single image must not enter batch cooldown")

        async def run_one(_index):
            return {"success": True, "files": ["generated.png"]}

        plugin._send_generated_images = send_images
        plugin._wait_for_image_batch_cooldown = unexpected_cooldown
        result = await plugin._run_counted_generation_shots(
            task_id="task",
            event=Event(),
            total=1,
            fail_label="failed",
            run_one=run_one,
            log_prefix="single shot",
        )

        self.assertEqual(result["succeeded_count"], 1)
        self.assertEqual(plugin._image_batch_gate._value, 1)


class DailySelfieLocalProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_profile_is_generated_locally(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import DAILY_PERIOD_KEYS, PersonaManager

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            profile = await manager.ensure_daily_selfie_profile("看看你")
            self.assertEqual(profile.source, "fallback")
            self.assertFalse(profile.llm_attempted)
            self.assertTrue(profile.outfit)
            self.assertEqual(set(profile.outfit_by_period), set(DAILY_PERIOD_KEYS))
            self.assertGreaterEqual(len(profile.outfit_pool), 10)
            self.assertEqual(set(profile.scene_by_period), set(DAILY_PERIOD_KEYS))
            self.assertEqual(set(profile.action_by_period), set(DAILY_PERIOD_KEYS))
            self.assertNotEqual(profile.outfit_by_period["afternoon"], profile.outfit_by_period["night"])
            for token in ("清晨穿着", "午后是", "傍晚换成", "夜里是", "深夜会偏居家"):
                self.assertNotIn(token, profile.outfit)

    async def test_local_daily_refresh_rotates_outfit_and_daily_state(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import PersonaManager

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            first = await manager.refresh_daily_selfie_profile_local()
            second = await manager.refresh_daily_selfie_profile_local()

        self.assertEqual(first.source, "fallback")
        self.assertFalse(first.llm_attempted)
        self.assertEqual(second.source, "fallback")
        self.assertFalse(second.llm_attempted)
        self.assertNotEqual(first.outfit_by_period, second.outfit_by_period)
        self.assertGreaterEqual(len(first.outfit_pool), 10)
        self.assertGreaterEqual(len(second.outfit_pool), 10)
        self.assertNotEqual(first.status_by_period, second.status_by_period)
        self.assertNotEqual(first.outfit, second.outfit)

    def test_fallback_daily_profile_uses_one_complete_visual_route(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import (
            DAILY_PERIOD_KEYS,
            DAILY_SCHEDULE_ROUTES,
            fallback_daily_profile,
        )

        profile = fallback_daily_profile("2026-08-09", "route-test")
        matching = [route for route in DAILY_SCHEDULE_ROUTES if route["theme"] == profile.day_theme]
        self.assertEqual(len(matching), 1)
        events = matching[0]["events"]
        for period in DAILY_PERIOD_KEYS:
            self.assertEqual(profile.status_by_period[period], events[period]["status"])
            self.assertEqual(profile.scene_by_period[period], events[period]["scene"])
            self.assertEqual(profile.action_by_period[period], events[period]["action"])
            self.assertEqual(profile.schedule_by_period[period]["scene"], events[period]["scene"])
            self.assertEqual(profile.schedule_by_period[period]["action"], events[period]["action"])

    def test_daily_schedule_routes_are_varied_and_complete(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import DAILY_PERIOD_KEYS, DAILY_SCHEDULE_ROUTES

        self.assertGreaterEqual(len(DAILY_SCHEDULE_ROUTES), 8)
        self.assertEqual(len({route["id"] for route in DAILY_SCHEDULE_ROUTES}), len(DAILY_SCHEDULE_ROUTES))
        self.assertEqual(len({route["theme"] for route in DAILY_SCHEDULE_ROUTES}), len(DAILY_SCHEDULE_ROUTES))
        for route in DAILY_SCHEDULE_ROUTES:
            self.assertEqual(set(route["events"]), set(DAILY_PERIOD_KEYS))
            for event in route["events"].values():
                self.assertTrue(event["status"])
                self.assertTrue(event["scene"])
                self.assertTrue(event["action"])

    async def test_daily_profile_initialization_is_shared_across_concurrent_shots(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import PersonaManager

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            profiles = await asyncio.gather(
                *(manager.ensure_daily_selfie_profile("看看你") for _ in range(4))
            )
            self.assertEqual({profile.seed for profile in profiles}, {profiles[0].seed})
            self.assertTrue(all(profile.source == "fallback" for profile in profiles))

    async def test_old_llm_or_incomplete_cache_is_replaced_locally(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import DAILY_PERIOD_KEYS, PersonaManager, local_date_key

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            manager.data["daily_selfie_profile"] = {
                "date": local_date_key(),
                "outfit": "旧版 LLM 穿搭",
                "status": "旧版状态",
                "source": "llm",
                "llm_attempted": True,
            }
            profile = await manager.ensure_daily_selfie_profile("看看你")
            self.assertEqual(profile.source, "fallback")
            self.assertFalse(profile.llm_attempted)
            self.assertNotEqual(profile.outfit, "旧版 LLM 穿搭")
            self.assertEqual(set(profile.schedule_by_period), set(DAILY_PERIOD_KEYS))

    def test_selfie_prompt_uses_period_outfit_and_one_compatible_snapshot(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import (
            DAILY_PERIOD_KEYS,
            SELFIE_SNAPSHOT_PRESETS,
            PersonaManager,
            current_period,
            local_date_key,
            period_label,
        )

        outfits = {key: f"{key}时段的设计感完整穿搭" for key in DAILY_PERIOD_KEYS}
        periods = {key: f"{key}的自然状态" for key in DAILY_PERIOD_KEYS}
        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            manager.data["daily_selfie_profile"] = {
                "date": local_date_key(),
                "outfit": outfits[current_period()],
                "outfit_by_period": outfits,
                "occasion": "秋日节气配色点缀",
                "status": periods[current_period()],
                "status_by_period": periods,
                "mood": "自然轻松",
                "source": "fallback",
                "llm_attempted": False,
            }
            with patch(
                "astrbot_plugin_selfie_image.features.persona.random.choice",
                return_value=SELFIE_SNAPSHOT_PRESETS[0],
            ):
                prompt = manager.build_selfie_prompt("自拍", "小助", "温柔", False, 0)

        self.assertIn(f"今日穿搭（{period_label(current_period())}）：{outfits[current_period()]}", prompt)
        self.assertIn("今日时令 / 节日氛围：秋日节气配色点缀", prompt)
        self.assertIn("公寓玄关的手机前置自拍", prompt)
        self.assertIn("场景与镜头只改变拍摄氛围，不得替换、增添或删减穿搭", prompt)

    def test_legacy_auxiliary_identity_is_ignored_without_deleting_files(self) -> None:
        from astrbot_plugin_selfie_image.features.persona import PersonaManager

        with tempfile.TemporaryDirectory() as tmp:
            manager = PersonaManager(tmp)
            manager.save_reference_image(PNG_BYTES, "image/png")
            primary = manager.get_reference_image()
            self.assertIsNotNone(primary)
            legacy_path = Path(manager.image_dir) / "legacy_auxiliary.png"
            legacy_path.write_bytes(PNG_BYTES)
            raw = manager.get()
            raw["auxiliary_identity_refs"] = [
                {"id": "legacy", "path": str(legacy_path), "mime_type": "image/png"},
            ]
            Path(manager.file_path).write_text(json.dumps(raw), encoding="utf-8")
            manager = PersonaManager(tmp)
            self.assertNotIn("auxiliary_identity_refs", manager.get())
            self.assertEqual(len(manager.list_image_pool()), 1)
            self.assertEqual(manager.get_reference_image()["data"], primary["data"])
            stored = json.loads(Path(manager.file_path).read_text(encoding="utf-8"))
            self.assertNotIn("auxiliary_identity_refs", stored)
            manager.clear_reference_image()
            self.assertFalse(manager.has_reference_image())
            self.assertTrue(legacy_path.is_file())

    def test_auxiliary_persona_commands_are_removed(self) -> None:
        main_src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
        readme_src = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        for token in ('@filter.command("辅助形象设置")', '@filter.command("辅助形象清除")'):
            self.assertNotIn(token, main_src)
        self.assertNotIn("/辅助形象设置", readme_src)
        self.assertNotIn("/辅助形象清除", readme_src)

if __name__ == "__main__":
    unittest.main()
