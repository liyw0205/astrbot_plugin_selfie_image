"""Configuration models and normalization."""

from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass, field, replace
from itertools import count
import threading
from typing import Any, Dict, Iterable, List, Optional
from urllib.parse import quote

from .constants import NAI_DEFAULT_SIZE, NAI_SIZES, PROVIDER_TYPES
from .proxy import LOCAL_IMAGE_WAIT_SECONDS
from .utils import unique as unique_values


MASKED_SECRET_VALUES = frozenset(
    {
        "",
        "******",
        "[REDACTED]",
        "<REDACTED>",
        "«redacted»",
        "redacted",
        "masked",
        "hidden",
        "已隐藏",
    }
)


def auxiliary_model_id(channel_id: str, model: str) -> str:
    """Keep independent channel selections distinct from framework provider IDs."""
    return f"auxiliary:{quote(channel_id, safe='')}/{quote(model, safe='')}"


def is_masked_secret(value: Any) -> bool:
    """Recognize dashboard redaction markers without rejecting real keys."""
    text = str(value or "").strip()
    if text.lower() in {item.lower() for item in MASKED_SECRET_VALUES}:
        return True
    compact = text.replace(" ", "")
    return bool(compact) and len(compact) >= 3 and all(char in "*•●·" for char in compact)


def usable_api_keys(value: Any) -> List[str]:
    """Split credentials and discard values emitted by secret masking."""
    return [item for item in split_api_keys(value) if not is_masked_secret(item)]


def normalize_nai_size(value: Any) -> str:
    size = str(value or "").strip().lower().replace("\u00d7", "x")
    return size if size in NAI_SIZES else NAI_DEFAULT_SIZE


DEFAULT_CONFIG: Dict[str, Any] = {
    "schema_version": 2,
    "schedule": {"inject_into_chat": True},
    "web": {
        "enable": True,
        "host": "127.0.0.1",
        "port": 14514,
        "token": "changeme",
    },
    "image": {
        "enable_llm_tool": True,
        "default_aspect_ratio": "9:16",
        "default_resolution": "自动",
        "nai_size": NAI_DEFAULT_SIZE,
        "max_concurrent_tasks": 5,
        "global_timeout": 280,
        # Upload/reference limits; generated outputs have separate budgets.
        "max_image_size_mb": 10,
        # Geometry limits protect Pillow and downstream image processors from
        # oversized-but-compressed or unexpectedly animated inputs.
        "max_image_dimension": 16_384,
        "max_image_pixels": 64 * 1024 * 1024,
        "max_animation_frames": 8,
        "max_generated_animation_frames": 256,
        # Cache headroom must cover the retained record window; otherwise the
        # cache evicts files that records still point at ("已被清理").
        "cache_limit_mb": 2048,
        "cache_limit_count": 1000,
        # Retained generation records; keep cache_limit_count >= this value.
        "record_keep_limit": 1000,
        "show_generation_info": False,
        # 生成失败时，使用当前框架人格对提示词做简短、微讽刺的复盘。
        "failure_review_enabled": False,
        "qq_official_markdown": True,
        "show_model_info": False,
        "enable_preview_hidden": False,
        "rate_limit_seconds": 60,
        "enable_daily_limit": False,
        "daily_limit_count": 10,
        # A batch may contain up to 100 shots; max_concurrent_tasks still limits
        # how many are sent to the upstream at the same time.
        "max_batch_count": 10,
        # 随机 NAI 提示词池：sfw=内置常规池；nsfw=下载的 NSFW 扩展包
        "random_nai_pool": "sfw",
        # stop: 一张全失败整批停（旧行为）；skip: 跳过失败张继续凑满；skip_max: 最多跳过 N 张
        "batch_on_failure": "skip",
        "batch_skip_max": 2,
        "blocked_words": [],
        "enable_prompt_audit": False,
        "enable_output_audit": False,
        "prompt_audit_threshold": 60,
        "output_audit_threshold": 60,
        "prompt_audit_model": "",
        "output_audit_model": "",
        "ocr_model": "",
        "reverse_prompt_model": "",
        "prompt_audit_template": "你是生图安全审核员。请评估以下提示词的违规风险。提示词：{prompt}。type 是主要风险类型，只能填写 sex、violence、drugs、illegal 或 other；percentage 是违规风险百分比（0=无风险，100=确定违规）；根据阈值 {threshold}% 填写 allow（percentage 大于等于阈值时为 false，否则为 true）。仅输出 JSON：{\"allow\":true/false,\"type\":\"sex\",\"percentage\":0-100,\"reason\":\"原因\"}",
        "output_audit_template": "你是图像安全审核员。请评估以下图片不适合普通用户的风险。type 是主要风险类型，只能填写 sex、violence、drugs、illegal 或 other；percentage 是违规风险百分比（0=无风险，100=确定违规）；根据阈值 {threshold}% 填写 allow（percentage 大于等于阈值时为 false，否则为 true）。仅输出 JSON：{\"allow\":true/false,\"type\":\"sex\",\"percentage\":0-100,\"reason\":\"原因\"}",
        # 无形象参考图时：true=回退 logo 图；false=仅用人设文案生成（不注图）
        "use_logo_when_no_persona": True,
        # Prompt EN for models weak on Chinese (uses framework chat providers).
        "enable_image_prompt_en": False,
        "prompt_en_mode": "if_cjk",  # if_cjk | always
        "prompt_en_model": "",
        "image_prompt_en_template": (
            "Translate the image-generation prompt into natural English.\n"
            "Goal: faithful language conversion only. Do not rewrite creative intent.\n"
            "\n"
            "Rules:\n"
            "1. Keep the same meaning, detail order, style tags, and constraints.\n"
            "2. Do not add, remove, or strengthen subjects, clothing, poses, scenes, or bans.\n"
            "3. Do not summarize, beautify, or restructure into a new prompt.\n"
            "4. Proper nouns, model tags, and bracket markers may stay as-is when needed.\n"
            "5. If already English, return it with only minimal grammar fixes.\n"
            "\n"
            "Return ONLY one JSON object (no markdown, no extra text):\n"
            '{"ok":true,"en":"<english prompt>"}\n'
            'On failure still return JSON: {"ok":false,"en":""}\n'
            "\n"
            "Source prompt:\n"
            "{prompt}"
        ),
    },
    "permission": {
        "usable_users": "",
        "usable_groups": "",
        "usable_users_enabled": False,
        "blocked_users": "",
        "blocked_user_reasons": {},
        "whitelist_users": "",
        "whitelist_user_reasons": {},
        "whitelist_groups": "",
    },
    "proxies": [],
    "image_channels": [],
    "audit_channels": [],
    "enabled_image_model_priority": [],
    "group_chat_configs": {},
    "monitoring": {
        "generation_alerts": {
            "enabled": True,
            "record_success_rate_below": 0.8,
            "record_success_min_records": 5,
            "consecutive_failure_count_at_least": 3,
            "channel_success_rate_below": 0.8,
            "channel_min_attempts": 3,
            "rate_limit_rate_at_least": 0.3,
            "rate_limit_min_attempts": 3,
            "rate_limit_min_failures": 2,
            "retry_rate_at_least": 0.5,
            "retry_min_records": 3,
            "generation_p95_seconds_at_least": 60,
            "generation_min_records": 3,
            "cache_orphan_growth_at_least": 10,
        },
    },
    # sequence: priority list only, or enabled order when empty; random: one from priority; fixed: priority 1 or enabled 1.
    "image_model_call_mode": "sequence",
    "allow_cross_model_fallback": False,
    "image_schedule_strategy": "manual",
}


CONFIG_SCHEMA_VERSION = 2


_CONFIG_REVISION_COUNTER = count(1)
_CONFIG_REVISION_LOCK = threading.Lock()


def _next_config_revision() -> int:
    """Return a process-local monotonic revision for normalized config objects."""
    with _CONFIG_REVISION_LOCK:
        return next(_CONFIG_REVISION_COUNTER)


def migrate_config(data: Any) -> Dict[str, Any]:
    """Normalize legacy config and record the independent config schema version."""
    raw = copy.deepcopy(data) if isinstance(data, dict) else {}
    try:
        version = int(raw.get("schema_version") or 1)
    except Exception:
        version = 1
    raw["schema_version"] = min(max(version, CONFIG_SCHEMA_VERSION), CONFIG_SCHEMA_VERSION)
    return raw


@dataclass
class ImageModelTarget:
    channel_name: str
    provider_type: str
    base_url: str
    api_key: str
    model: str
    timeout: int
    proxy: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)
    api_keys: List[str] = field(default_factory=list)
    channel_id: str = ""

    @property
    def label(self) -> str:
        return f"{self.channel_name}/{self.model}"

    def resolved_api_keys(self) -> List[str]:
        keys = usable_api_keys(self.api_keys)
        if keys:
            return unique_values(keys)
        return usable_api_keys(self.api_key)


def split_api_keys(value: Any) -> List[str]:
    """Accept str / list / multiline api_key(s) into ordered unique keys."""
    if value is None:
        return []
    items: List[str] = []
    if isinstance(value, list):
        for item in value:
            items.extend(split_api_keys(item))
        return unique_values([str(item).strip() for item in items if str(item).strip()])
    text = str(value or "").strip()
    if not text:
        return []
    # Support newline / comma / semicolon separated multi-keys in one field.
    for part in re.split(r"[\n\r,;]+", text):
        key = str(part or "").strip()
        if key:
            items.append(key)
    return unique_values(items)


@dataclass
class ImageChannelConfig:
    name: str
    provider_type: str
    base_url: str
    api_key: str
    model: str
    enabled: bool = True
    enabled_models: List[str] = field(default_factory=list)
    # Enabled image models that should first turn reference images into text.
    image_to_text_models: List[str] = field(default_factory=list)
    # Enabled image models that should translate CJK prompts independently of
    # the global image prompt translation switch.
    prompt_en_models: List[str] = field(default_factory=list)
    model_provider_types: Dict[str, str] = field(default_factory=dict)
    # Retained for legacy configuration compatibility; admission is channel-wide.
    model_concurrency_limits: Dict[str, int] = field(default_factory=dict)
    model_download_proxy_ids: Dict[str, str] = field(default_factory=dict)
    models_cache: List[str] = field(default_factory=list)
    proxy: str = ""  # runtime resolved URL only; prefer proxy_id
    proxy_id: str = ""
    protocol_lock: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)
    api_keys: List[str] = field(default_factory=list)
    channel_id: str = ""
    concurrency_limit: int = 10

    def resolved_api_keys(self) -> List[str]:
        keys = usable_api_keys(self.api_keys)
        if keys:
            return keys
        return usable_api_keys(self.api_key)

    def targets(self, global_timeout: int, request_timeout: Optional[int] = None) -> List[ImageModelTarget]:
        if not self.enabled:
            return []
        models = self.enabled_models or ([self.model] if self.model else [])
        # Default-lock OpenAI-compatible *image* channel types so model names cannot jump protocols.
        lock = bool(self.protocol_lock) or self.provider_type in {"openai", "openai_chat", "gemini_openai"}
        keys = self.resolved_api_keys()
        primary_key = keys[0] if keys else str(self.api_key or "").strip()
        result: List[ImageModelTarget] = []
        for model in models:
            if not model:
                continue
            ptype = resolve_model_provider_type(
                model,
                self.provider_type,
                self.model_provider_types.get(model, ""),
                protocol_lock=lock,
            )
            extra = copy.deepcopy(self.extra)
            extra["channel_concurrency_limit"] = normalize_channel_concurrency_limit(self.concurrency_limit)
            if ptype == "novelai" and self.provider_type in {"openai", "openai_chat", "gemini_openai"}:
                extra["novelai_transport"] = "relay"
            extra["image_to_text_enabled"] = model in self.image_to_text_models
            extra["prompt_en_enabled"] = model in self.prompt_en_models
            # Per-model download-only proxy (result URL fetch). Request still uses channel proxy.
            dl_id = str((self.model_download_proxy_ids or {}).get(model) or "").strip()
            if dl_id:
                extra["download_proxy_id"] = dl_id
            result.append(
                ImageModelTarget(
                    channel_name=self.name,
                    provider_type=ptype,
                    base_url=self.base_url,
                    api_key=primary_key,
                    model=model,
                    timeout=max(10, int(request_timeout if request_timeout is not None else LOCAL_IMAGE_WAIT_SECONDS)),
                    proxy=self.proxy,
                    extra=extra,
                    api_keys=list(keys),
                    channel_id=self.channel_id,
                )
            )
        return result


@dataclass
class AICatConfig:
    raw: Dict[str, Any]
    web_enable: bool
    web_host: str
    web_port: int
    web_token: str
    image_enable_llm_tool: bool
    image_default_aspect_ratio: str
    image_default_resolution: str
    image_max_concurrent_tasks: int
    image_global_timeout: int
    image_max_image_size_mb: int
    image_max_image_dimension: int
    image_max_image_pixels: int
    image_max_animation_frames: int
    image_max_generated_animation_frames: int
    image_cache_limit_mb: int
    image_cache_limit_count: int
    image_record_keep_limit: int
    image_show_generation_info: bool
    image_failure_review_enabled: bool
    image_show_model_info: bool
    image_enable_preview_hidden: bool
    image_rate_limit_seconds: int
    image_enable_daily_limit: bool
    image_daily_limit_count: int
    image_max_batch_count: int
    image_random_nai_pool: str
    image_batch_on_failure: str
    image_batch_skip_max: int
    image_blocked_words: List[str]
    image_enable_prompt_audit: bool
    image_enable_output_audit: bool
    image_prompt_audit_threshold: int
    image_output_audit_threshold: int
    image_prompt_audit_model: str
    image_output_audit_model: str
    image_ocr_model: str
    image_reverse_prompt_model: str
    image_prompt_audit_template: str
    image_output_audit_template: str
    image_use_logo_when_no_persona: bool
    image_enable_image_prompt_en: bool
    image_prompt_en_mode: str
    image_prompt_en_model: str
    image_image_prompt_en_template: str
    usable_users: List[str]
    usable_groups: List[str]
    usable_users_enabled: bool
    blocked_users: List[str]
    whitelist_users: List[str]
    whitelist_groups: List[str]
    group_chat_configs: Dict[str, Dict[str, Any]]
    proxies: List[Dict[str, Any]]
    image_channels: List[ImageChannelConfig]
    audit_channels: List[ImageChannelConfig]
    enabled_image_model_priority: List[str]
    image_model_call_mode: str
    schedule_inject_into_chat: bool = True
    image_nai_size: str = NAI_DEFAULT_SIZE
    # Every normalized config object gets a fresh revision.  Exclude it from
    # dataclass equality so callers comparing normalized config values retain
    # the historical value-based behavior.
    config_revision: int = field(default_factory=_next_config_revision, compare=False)
    _target_cache: Dict[str, List[ImageModelTarget]] = field(default_factory=dict, init=False, repr=False)

    @property
    def image_schedule_strategy(self) -> str:
        from ..generation.scheduling import normalize_schedule_strategy
        raw = self.raw.get('image_schedule_strategy') if isinstance(self.raw, dict) else None
        if raw in (None, '', 'default'):
            mode = str(self.image_model_call_mode or 'sequence')
            return {'random': 'random', 'fixed': 'fixed'}.get(mode, 'manual')
        return normalize_schedule_strategy(str(raw), default='manual')

    @property
    def allow_cross_model_fallback(self) -> bool:
        return to_bool(self.raw.get('allow_cross_model_fallback'), False)

    def disabled_image_targets(self) -> List[ImageModelTarget]:
        """For selection diagnostics only. Never enable a configured channel in place."""
        from dataclasses import replace
        result = []
        for channel in self.image_channels:
            active = channel.enabled_models or ([channel.model] if channel.model else [])
            names = list(dict.fromkeys([*channel.models_cache, *active]))
            disabled = [m for m in names if m and (not channel.enabled or m not in active)]
            if disabled:
                result.extend(replace(channel, enabled=True, enabled_models=disabled).targets(1))
        return result

    @property
    def image_qq_official_markdown(self) -> bool:
        image = self.raw.get("image") if isinstance(self.raw, dict) else {}
        return to_bool(image.get("qq_official_markdown") if isinstance(image, dict) else None, True)

    def _target_cache_key(
        self,
        kind: str,
        *,
        mode: str = "",
        fixed_model: str = "",
        respect_global_priority: Optional[bool] = None,
        priority: Optional[Iterable[str]] = None,
    ) -> str:
        """Build a stable key without serializing the complete config tree."""
        return json.dumps(
            {
                "kind": kind,
                "revision": self.config_revision,
                "mode": mode,
                "fixed_model": fixed_model,
                "respect_global_priority": respect_global_priority,
                "priority": [str(item) for item in (priority or [])],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def _cached_targets(self, key: str) -> Optional[List[ImageModelTarget]]:
        cached = self._target_cache.get(key)
        return copy.deepcopy(cached) if cached is not None else None

    def _store_targets(self, key: str, targets: List[ImageModelTarget]) -> List[ImageModelTarget]:
        self._target_cache[key] = copy.deepcopy(targets)
        return targets

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AICatConfig":
        migrated = migrate_config(data)
        # Normalize legacy root/camelCase keys before merging defaults.  If the
        # default tree adds an empty ``image_channels`` first, the legacy
        # ``imageChannels`` value would otherwise be ignored as a duplicate.
        migrated = normalize_legacy_keys(normalize_config_tree(migrated))
        permission_source = migrated.get("permission") if isinstance(migrated.get("permission"), dict) else {}
        raw = normalize_config_tree(deep_merge(DEFAULT_CONFIG, migrated))
        raw = normalize_legacy_keys(raw)
        raw = strip_channel_timeouts(raw)

        web = ensure_dict(raw, "web")
        schedule = ensure_dict(raw, "schedule")
        schedule["inject_into_chat"] = to_bool(schedule.get("inject_into_chat"), True)
        image = ensure_dict(raw, "image")
        image["nai_size"] = normalize_nai_size(image.get("nai_size"))
        image["qq_official_markdown"] = to_bool(image.get("qq_official_markdown"), True)
        # Retired media settings are ignored during legacy config migration and
        # are never copied into the normalized image-only config.
        raw.pop("video_channels", None)
        raw.pop("videoChannels", None)
        raw.pop("enabled_video_model_priority", None)
        raw.pop("enabledVideoModelPriority", None)
        raw.pop("video_only", None)
        raw.pop("videoOnly", None)
        raw.pop("video", None)
        image_raw = ensure_dict(raw, "image")
        image_raw.pop("persist_context", None)
        image_raw.pop("persistContext", None)
        image_raw.pop("enable_video_prompt_en", None)
        image_raw.pop("enableVideoPromptEn", None)
        image_raw.pop("video_prompt_en_template", None)
        image_raw.pop("videoPromptEnTemplate", None)
        permission = ensure_dict(raw, "permission")
        monitoring = ensure_dict(raw, "monitoring")
        monitoring["generation_alerts"] = normalize_generation_alert_settings(
            monitoring.get("generation_alerts")
        )
        group_chat_configs = normalize_group_chat_configs(raw.get("group_chat_configs"))
        raw["group_chat_configs"] = group_chat_configs

        proxies = normalize_proxies_list(raw.get("proxies") or raw.get("proxy_list") or [])
        # Migrate legacy per-channel proxy URL strings into shared proxies list once.
        def _migrate_channel_proxy(channel: ImageChannelConfig) -> None:
            if channel.proxy_id:
                channel.proxy = resolve_proxy_url_from_config(proxies, channel.proxy_id, "")
                return
            legacy = str(channel.proxy or "").strip()
            if not legacy:
                channel.proxy = ""
                return
            # Reuse existing matching proxy if same URL
            for row in proxies:
                if str(row.get("url") or "") == legacy:
                    channel.proxy_id = str(row.get("id") or "")
                    channel.proxy = legacy if row.get("enabled") is not False else ""
                    return
            row = normalize_proxy_entry({"url": legacy, "name": f"迁移·{channel.name}", "enabled": True})
            if row:
                proxies.append(row)
                channel.proxy_id = row["id"]
                channel.proxy = row["url"]
            else:
                # keep raw legacy if unparsable
                channel.proxy = legacy

        channels = [_build_image_channel(item) for item in template_list_items(raw.get("image_channels"))]
        channels = [channel for channel in channels if channel.name and channel.provider_type in PROVIDER_TYPES]
        audit_channels = [_build_image_channel(item) for item in template_list_items(raw.get("audit_channels"))]
        audit_channels = [channel for channel in audit_channels if channel.name and channel.provider_type in PROVIDER_TYPES]
        for channel in (*channels, *audit_channels):
            _migrate_channel_proxy(channel)
        raw["proxies"] = proxies
        # Persist proxy_id on raw channel dicts for Web round-trip; drop bare proxy string preference.
        for key, chs in (("image_channels", channels), ("audit_channels", audit_channels)):
            raw_list = template_list_items(raw.get(key))
            by_name = {c.name: c for c in chs}
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                # Drop the retired per-channel timeout so old values cannot
                # reappear in the persisted configuration/UI payload.
                item.pop("timeout", None)
                name = str(item.get("name") or item.get("id") or "").strip()
                ch = by_name.get(name)
                if not ch:
                    continue
                if key == "image_channels":
                    item["image_to_text_models"] = list(ch.image_to_text_models)
                    item["prompt_en_models"] = list(ch.prompt_en_models)
                    item["concurrency_limit"] = ch.concurrency_limit
                if ch.proxy_id:
                    item["proxy_id"] = ch.proxy_id
                # Keep resolved URL only for runtime compatibility; UI uses proxy_id.
                if ch.proxy:
                    item["proxy"] = ch.proxy
                elif "proxy" in item and ch.proxy_id:
                    item.pop("proxy", None)
            # template_list_items normalizes wrapper values into a new list;
            # assign it back so the cleaned list is what callers persist.
            raw[key] = raw_list

        prompt_en_mode = str(image.get("prompt_en_mode") or image.get("promptEnMode") or "if_cjk").strip().lower() or "if_cjk"
        if prompt_en_mode not in {"if_cjk", "always", "cjk", "chinese", "zh"}:
            prompt_en_mode = "if_cjk"
        if prompt_en_mode in {"cjk", "chinese", "zh"}:
            prompt_en_mode = "if_cjk"
        batch_on_failure = str(image.get("batch_on_failure") or image.get("batchOnFailure") or "skip").strip().lower() or "skip"
        if batch_on_failure in {"continue", "skip_continue", "skip-continue"}:
            batch_on_failure = "skip"
        if batch_on_failure not in {"stop", "skip", "skip_max"}:
            batch_on_failure = "skip"
        source_data = data if isinstance(data, dict) else {}
        image_model_call_mode = str(
            source_data.get("image_model_call_mode") or source_data.get("imageModelCallMode") or ""
        ).strip().lower()
        if not image_model_call_mode:
            image_model_call_mode = "random" if to_bool(
                source_data.get("random_image_model")
                or source_data.get("randomImageModel")
                or source_data.get("image_model_random")
                or source_data.get("imageModelRandom"),
                False,
            ) else "sequence"
        if image_model_call_mode not in {"sequence", "random", "fixed"}:
            image_model_call_mode = "sequence"
        raw["image_model_call_mode"] = image_model_call_mode
        raw.pop("random_image_model", None)
        usable_users_enabled = to_bool(
            permission_source.get("usable_users_enabled"),
            bool(split_values(permission_source.get("usable_users")) or split_values(permission_source.get("usable_groups"))),
        )
        permission["usable_users_enabled"] = usable_users_enabled
        return cls(
            raw=raw,
            schedule_inject_into_chat=schedule["inject_into_chat"],
            web_enable=to_bool(web.get("enable"), True),
            web_host=str(web.get("host") or "127.0.0.1").strip() or "127.0.0.1",
            web_port=to_int(web.get("port"), 14514, minimum=1, maximum=65535),
            web_token=str(web.get("token") or "").strip(),
            image_enable_llm_tool=to_bool(image.get("enable_llm_tool"), True),
            image_default_aspect_ratio=str(image.get("default_aspect_ratio") or "9:16").strip() or "9:16",
            image_default_resolution=str(image.get("default_resolution") or "自动").strip() or "自动",
            image_nai_size=image["nai_size"],
            image_max_concurrent_tasks=normalize_concurrent_count(image.get("max_concurrent_tasks")),
            image_global_timeout=to_int(image.get("global_timeout"), 180, minimum=10, maximum=900),
            image_max_image_size_mb=to_int(image.get("max_image_size_mb"), 10, minimum=1, maximum=100),
            image_max_image_dimension=to_int(image.get("max_image_dimension"), 16_384, minimum=256, maximum=65_536),
            image_max_image_pixels=to_int(image.get("max_image_pixels"), 64 * 1024 * 1024, minimum=1_048_576, maximum=512 * 1024 * 1024),
            image_max_animation_frames=to_int(image.get("max_animation_frames"), 8, minimum=1, maximum=64),
            image_max_generated_animation_frames=to_int(image.get("max_generated_animation_frames"), 256, minimum=1, maximum=512),
            image_cache_limit_mb=to_int(image.get("cache_limit_mb"), 2048, minimum=10, maximum=102400),
            image_cache_limit_count=to_int(image.get("cache_limit_count"), 1000, minimum=10, maximum=10000),
            image_record_keep_limit=to_int(image.get("record_keep_limit"), 1000, minimum=10, maximum=10000),
            image_show_generation_info=to_bool(image.get("show_generation_info"), False),
            image_failure_review_enabled=to_bool(image.get("failure_review_enabled"), False),
            image_show_model_info=to_bool(image.get("show_model_info"), False),
            image_enable_preview_hidden=to_bool(image.get("enable_preview_hidden"), False),
            image_rate_limit_seconds=to_int(image.get("rate_limit_seconds"), 60, minimum=0, maximum=3600),
            image_enable_daily_limit=to_bool(image.get("enable_daily_limit"), False),
            image_daily_limit_count=to_int(image.get("daily_limit_count"), 10, minimum=1, maximum=1000),
            image_max_batch_count=to_int(image.get("max_batch_count"), 10, minimum=1, maximum=100),
            image_random_nai_pool=(lambda value: value if value in ("sfw", "nsfw") else "sfw")(
                str(image.get("random_nai_pool") or "sfw").strip().lower()
            ),
            image_batch_on_failure=batch_on_failure,
            image_batch_skip_max=to_int(image.get("batch_skip_max") or image.get("batchSkipMax"), 2, minimum=0, maximum=8),
            image_blocked_words=split_values(image.get("blocked_words")),
            image_enable_prompt_audit=to_bool(image.get("enable_prompt_audit"), False),
            image_enable_output_audit=to_bool(image.get("enable_output_audit"), False),
            image_prompt_audit_threshold=to_int(image.get("prompt_audit_threshold"), 60, minimum=0, maximum=100),
            image_output_audit_threshold=to_int(image.get("output_audit_threshold"), 60, minimum=0, maximum=100),
            image_prompt_audit_model=str(image.get("prompt_audit_model") or "").strip(),
            image_output_audit_model=str(image.get("output_audit_model") or "").strip(),
            image_ocr_model=str(image.get("ocr_model") or "").strip(),
            image_reverse_prompt_model=str(image.get("reverse_prompt_model") or image.get("reversePromptModel") or "").strip(),
            image_prompt_audit_template=str(image.get("prompt_audit_template") or DEFAULT_CONFIG["image"]["prompt_audit_template"]),
            image_output_audit_template=str(image.get("output_audit_template") or DEFAULT_CONFIG["image"]["output_audit_template"]),
            image_use_logo_when_no_persona=to_bool(image.get("use_logo_when_no_persona"), True),
            image_enable_image_prompt_en=to_bool(image.get("enable_image_prompt_en") or image.get("enableImagePromptEn"), False),
            image_prompt_en_mode=prompt_en_mode,
            image_prompt_en_model=str(image.get("prompt_en_model") or image.get("promptEnModel") or "").strip(),
            image_image_prompt_en_template=str(image.get("image_prompt_en_template") or image.get("imagePromptEnTemplate") or "").strip() or DEFAULT_CONFIG["image"]["image_prompt_en_template"],
            usable_users=split_values(permission.get("usable_users")),
            usable_groups=split_values(permission.get("usable_groups")),
            usable_users_enabled=usable_users_enabled,
            blocked_users=split_values(permission.get("blocked_users")),
            whitelist_users=split_values(permission.get("whitelist_users")),
            whitelist_groups=split_values(permission.get("whitelist_groups")),
            group_chat_configs=group_chat_configs,
            proxies=proxies,
            image_channels=channels,
            audit_channels=audit_channels,
            enabled_image_model_priority=split_values(raw.get("enabled_image_model_priority")),
            image_model_call_mode=image_model_call_mode,
        )

    @staticmethod
    def _prioritize_targets(
        all_targets: List[ImageModelTarget],
        priority: List[str],
    ) -> List[ImageModelTarget]:
        if not priority:
            return all_targets
        by_key: Dict[str, ImageModelTarget] = {}
        for target in all_targets:
            by_key[target.label] = target
            by_key[f"{target.channel_name}:{target.model}"] = target
            by_key[target.model] = target
        ordered: List[ImageModelTarget] = []
        seen = set()
        for raw_key in priority:
            target = by_key.get(str(raw_key).strip())
            if target and target.label not in seen:
                ordered.append(target)
                seen.add(target.label)
        for target in all_targets:
            if target.label not in seen:
                ordered.append(target)
                seen.add(target.label)
        return ordered


    def _bind_download_proxies(self, targets: List[ImageModelTarget]) -> List[ImageModelTarget]:
        """Attach resolved download-only proxy URL onto target.extra for result fetching."""
        if not targets:
            return targets
        by_id = {str(row.get("id") or ""): row for row in (self.proxies or []) if isinstance(row, dict)}
        out: List[ImageModelTarget] = []
        for target in targets:
            extra = dict(target.extra or {})
            # Prefer explicit id on extra; also accept per-model map via channel already expanded
            dl_id = str(extra.get("download_proxy_id") or "").strip()
            if dl_id:
                row = by_id.get(dl_id)
                if row and row.get("enabled") is not False:
                    extra["download_proxy"] = str(row.get("url") or "").strip()
                else:
                    extra.pop("download_proxy", None)
            # If no per-model override, do not set download_proxy (fall back to request proxy).
            out.append(
                ImageModelTarget(
                    channel_name=target.channel_name,
                    provider_type=target.provider_type,
                    base_url=target.base_url,
                    api_key=target.api_key,
                    model=target.model,
                    timeout=target.timeout,
                    proxy=target.proxy,
                    extra=extra,
                    api_keys=list(target.api_keys or []),
                    channel_id=target.channel_id,
                )
            )
        return out

    def get_prioritized_targets(self) -> List[ImageModelTarget]:
        return self.get_image_targets_for_mode(self.image_model_call_mode)

    def get_group_image_targets(
        self,
        mode: str = "default",
        fixed_model: str = "",
    ) -> List[ImageModelTarget]:
        """Resolve a group's mode using global routing rules unless it is fixed."""
        mode = str(mode or "default").strip().lower()
        if mode == "default":
            return self.get_prioritized_targets()
        if mode not in {"sequence", "random", "fixed"}:
            return self.get_prioritized_targets()
        if mode == "fixed":
            requested = str(fixed_model or "").strip()
            return [
                target for target in self.get_enabled_image_targets()
                if target.label == requested
                or target.model == requested
                or f"{target.channel_name}:{target.model}" == requested
            ][:1]
        return self.get_image_targets_for_mode(mode)

    def get_image_targets_for_mode(
        self,
        mode: str = "sequence",
        fixed_model: str = "",
        *,
        respect_global_priority: bool = True,
    ) -> List[ImageModelTarget]:
        mode = str(mode or "sequence").strip().lower()
        if mode not in {"sequence", "random", "fixed"}:
            mode = "sequence"
        key = self._target_cache_key(
            "image",
            mode=mode,
            fixed_model=fixed_model,
            respect_global_priority=respect_global_priority,
            priority=self.enabled_image_model_priority if respect_global_priority else [],
        )
        cached = self._cached_targets(key) if mode != "random" else None
        if cached is not None:
            return cached
        all_targets: List[ImageModelTarget] = []
        for channel in self.image_channels:
            all_targets.extend(
                channel.targets(self.image_global_timeout, request_timeout=LOCAL_IMAGE_WAIT_SECONDS)
            )

        priority = self.enabled_image_model_priority if respect_global_priority else []
        selected = self._prioritize_targets(all_targets, priority)
        if priority:
            allowed = set(priority)
            selected = [
                target for target in selected
                if target.label in allowed or f"{target.channel_name}:{target.model}" in allowed or target.model in allowed
            ]
        if mode == "random":
            if not selected:
                return []
            import random

            selected = [random.choice(selected)]
        elif mode == "fixed":
            requested = str(fixed_model or "").strip()
            if requested:
                preferred = next(
                    (
                        target for target in selected
                        if target.label == requested
                        or target.model == requested
                        or f"{target.channel_name}:{target.model}" == requested
                    ),
                    None,
                )
                selected = [preferred] if preferred is not None else []
            else:
                selected = selected[:1]
        result = self._bind_download_proxies(selected)
        return self._store_targets(key, result) if mode != "random" else result

    def get_enabled_image_targets(self) -> List[ImageModelTarget]:
        """Return every enabled image model, before global priority/mode filtering."""
        key = self._target_cache_key("image-enabled")
        cached = self._cached_targets(key)
        if cached is not None:
            return cached
        targets: List[ImageModelTarget] = []
        for channel in self.image_channels:
            targets.extend(
                channel.targets(self.image_global_timeout, request_timeout=LOCAL_IMAGE_WAIT_SECONDS)
            )
        return self._store_targets(key, self._bind_download_proxies(targets))

    def get_audit_targets(self) -> List[ImageModelTarget]:
        key = self._target_cache_key("audit")
        cached = self._cached_targets(key)
        if cached is not None:
            return cached
        targets: List[ImageModelTarget] = []
        for channel in self.audit_channels:
            if channel.provider_type not in {"openai", "openai_chat", "gemini_openai", "gemini"}:
                continue
            # Auxiliary channels speak text/vision protocols, never image APIs
            # inferred from a model name such as grok or nai.
            protocol = "gemini" if channel.provider_type == "gemini" else "openai_chat"
            targets.extend(replace(target, provider_type=protocol) for target in channel.targets(
                self.image_global_timeout, request_timeout=60,
            ))
        result = self._bind_download_proxies(targets)
        return self._store_targets(key, result)

def normalize_legacy_keys(raw: Dict[str, Any]) -> Dict[str, Any]:
    raw = copy.deepcopy(raw)

    if "imageChannels" in raw and "image_channels" not in raw:
        raw["image_channels"] = raw["imageChannels"]
    if "auditChannels" in raw and "audit_channels" not in raw:
        raw["audit_channels"] = raw["auditChannels"]
    if "enabledImageModelPriority" in raw and "enabled_image_model_priority" not in raw:
        raw["enabled_image_model_priority"] = raw["enabledImageModelPriority"]
    raw.pop("enabledAuditModelPriority", None)
    raw.pop("enabled_audit_model_priority", None)
    for key in ("botName", "bot_name", "personality"):
        raw.pop(key, None)

    image = ensure_dict(raw, "image")
    image.pop("audit_whitelist", None)
    legacy_audit_templates = {
        "prompt_audit_template": "你是生图安全审核员。请判断以下提示词是否安全。提示词：{prompt}。仅输出 JSON：{\"allow\":true/false,\"reason\":\"原因\"}",
        "output_audit_template": "你是图像安全审核员。请判断以下图片是否适合普通用户。仅输出 JSON：{\"allow\":true/false,\"reason\":\"原因\"}",
    }
    for key, legacy_value in legacy_audit_templates.items():
        if image.get(key) == legacy_value:
            image[key] = DEFAULT_CONFIG["image"][key]
    legacy_image_keys = {
        "imageEnableLLMTool": "enable_llm_tool",
        "imageDefaultAspectRatio": "default_aspect_ratio",
        "imageDefaultResolution": "default_resolution",
        "imageMaxConcurrentTasks": "max_concurrent_tasks",
        "imageGlobalTimeoutMs": "global_timeout",
        "imageMaxImageSizeMB": "max_image_size_mb",
        "imageCacheLimitMB": "cache_limit_mb",
        "imageCacheLimitCount": "cache_limit_count",
        "imageRecordKeepLimit": "record_keep_limit",
        "imageShowGenerationInfo": "show_generation_info",
        "imageFailureReviewEnabled": "failure_review_enabled",
        "imageShowModelInfo": "show_model_info",
        "imageRateLimitSeconds": "rate_limit_seconds",
        "imageEnableDailyLimit": "enable_daily_limit",
        "imageDailyLimitCount": "daily_limit_count",
        "imagePromptBlockedWords": "blocked_words",
        "imageEnablePromptAudit": "enable_prompt_audit",
        "imageEnableOutputAudit": "enable_output_audit",
        "imagePromptAuditModel": "prompt_audit_model",
        "imageOutputAuditModel": "output_audit_model",
        "ocrModel": "ocr_model",
        "imagePromptAuditTemplate": "prompt_audit_template",
        "imageOutputAuditTemplate": "output_audit_template",
    }
    for legacy_key, new_key in legacy_image_keys.items():
        if legacy_key in raw and new_key not in image:
            value = raw[legacy_key]
            if legacy_key == "imageGlobalTimeoutMs":
                value = to_int(value, 180000, minimum=10000) // 1000
            image[new_key] = value

    web = ensure_dict(raw, "web")
    if "webEnable" in raw and "enable" not in web:
        web["enable"] = raw["webEnable"]
    if "webPort" in raw and "port" not in web:
        web["port"] = raw["webPort"]
    if "webToken" in raw and "token" not in web:
        web["token"] = raw["webToken"]

    permission = ensure_dict(raw, "permission")
    if "whitelistQQs" in raw and "whitelist_users" not in permission:
        permission["whitelist_users"] = raw["whitelistQQs"]
    if "ownerQQs" in raw and "whitelist_users" not in permission:
        permission["whitelist_users"] = raw["ownerQQs"]
    if "unlimited_users" in permission and "whitelist_users" not in permission:
        permission["whitelist_users"] = permission["unlimited_users"]
    if "unlimited_groups" in permission and "whitelist_groups" not in permission:
        permission["whitelist_groups"] = permission["unlimited_groups"]

    return raw


def _new_proxy_id() -> str:
    import secrets
    return "px_" + secrets.token_hex(4)


def normalize_proxy_entry(raw: Any) -> Optional[Dict[str, Any]]:
    """Normalize a proxy row into config dict."""
    from .proxy import build_proxy_url, parse_channel_proxy

    data = raw if isinstance(raw, dict) else {}
    protocol = str(data.get("protocol") or data.get("scheme") or "http").strip().lower()
    host = str(data.get("host") or data.get("ip") or "").strip()
    port = data.get("port")
    username = str(data.get("username") or data.get("user") or "").strip()
    password = str(data.get("password") or data.get("pass") or "").strip()
    name = str(data.get("name") or "").strip()
    enabled = to_bool(data.get("enabled"), True)
    # status active/inactive alias
    status = str(data.get("status") or "").strip().lower()
    if status == "inactive":
        enabled = False
    elif status == "active":
        enabled = True
    proxy_id = str(data.get("id") or data.get("proxy_id") or "").strip()
    # Legacy free-form URL field
    legacy_url = str(data.get("url") or data.get("proxy") or "").strip()
    if not host and legacy_url:
        try:
            parsed = parse_channel_proxy(legacy_url)
        except Exception:
            parsed = None
        if parsed:
            protocol = parsed.scheme
            host = parsed.host
            port = parsed.port
            username = parsed.username
            password = parsed.password
    if not host:
        return None
    try:
        url = build_proxy_url(protocol, host, int(port or 0), username, password)
        parsed = parse_channel_proxy(url)
    except Exception:
        return None
    assert parsed is not None
    if not proxy_id:
        proxy_id = _new_proxy_id()
    if not name:
        name = f"{parsed.scheme}://{parsed.host}:{parsed.port}"
    return {
        "id": proxy_id,
        "name": name,
        "protocol": parsed.scheme,
        "host": parsed.host,
        "port": parsed.port,
        "username": parsed.username,
        "password": parsed.password,
        "enabled": bool(enabled),
        "url": parsed.url,
    }


def normalize_proxies_list(raw: Any) -> List[Dict[str, Any]]:
    items = template_list_items(raw) if not isinstance(raw, list) else raw
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for item in items:
        row = normalize_proxy_entry(item)
        if not row:
            continue
        if row["id"] in seen:
            row["id"] = _new_proxy_id()
        seen.add(row["id"])
        out.append(row)
    return out


def resolve_proxy_url_from_config(proxies: List[Dict[str, Any]], proxy_id: str = "", legacy_proxy: str = "") -> str:
    """Resolve runtime proxy URL from proxy_id list, with legacy channel.proxy fallback."""
    pid = str(proxy_id or "").strip()
    if pid:
        for row in proxies or []:
            if str(row.get("id") or "") == pid and row.get("enabled") is not False:
                return str(row.get("url") or "").strip()
        # selected but missing/disabled → no proxy
        return ""
    # legacy free-form URL on channel
    return str(legacy_proxy or "").strip()


def public_proxy_row(row: Dict[str, Any], *, mask_password: bool = True) -> Dict[str, Any]:
    data = dict(row or {})
    if mask_password:
        for field in ("password", "pass"):
            if data.get(field):
                data[field] = "******"
        data.pop("url", None)
        data.pop("proxy", None)
    data["has_auth"] = bool(str(row.get("username") or "").strip())
    return data



def _build_image_channel(raw: Any) -> ImageChannelConfig:
    raw = normalize_config_tree(raw)
    if isinstance(raw, dict):
        for key in ("data", "config", "values"):
            if isinstance(raw.get(key), dict):
                raw = normalize_config_tree(raw[key])
                break
        if isinstance(raw.get("items"), dict):
            raw = normalize_config_tree(raw["items"])

    if not isinstance(raw, dict):
        raw = {}

    provider_type = normalize_provider_type(raw.get("provider_type") or raw.get("providerType") or raw.get("api_type") or "openai") or "openai"

    enabled_models: List[str] = []
    model_provider_types: Dict[str, str] = {}
    raw_model_provider_types = raw.get("model_provider_types") or raw.get("modelProviderTypes") or raw.get("provider_types") or raw.get("providerTypes")
    if isinstance(raw_model_provider_types, dict):
        for key, value in raw_model_provider_types.items():
            model_key = str(key or "").strip()
            resolved_type = normalize_provider_type(value)
            if model_key and resolved_type:
                model_provider_types[model_key] = resolved_type

    for item in as_list(raw.get("enabled_models") or raw.get("enabledModels")):
        if isinstance(item, dict):
            if to_bool(item.get("enabled"), True):
                value = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
                if value:
                    enabled_models.append(value)
                    item_provider_type = normalize_provider_type(item.get("provider_type") or item.get("providerType") or item.get("api_type") or item.get("apiType"))
                    if item_provider_type:
                        model_provider_types[value] = item_provider_type
        else:
            value = str(item or "").strip()
            if value:
                enabled_models.append(value)

    api_key_values = [raw.get(key) for key in ("api_key", "apiKey") if key in raw]
    api_keys_values = [raw.get(key) for key in ("api_keys", "apiKeys") if key in raw]
    # Prefer explicit real keys; stale masked arrays from pre-1.6.5 builds
    # must not win over the real api_key field.
    api_keys: List[str] = []
    for value in api_keys_values:
        api_keys.extend(usable_api_keys(value))
    if not api_keys:
        for value in api_key_values:
            api_keys.extend(usable_api_keys(value))
    api_keys = unique_values(api_keys)
    api_key_primary = api_keys[0] if api_keys else ""
    # Persist multi-line form in api_key for Web textarea round-trip compatibility.
    api_key_stored = "\n".join(api_keys) if len(api_keys) > 1 else api_key_primary

    model = str(raw.get("model") or "").strip()
    if provider_type == "agnes" and not model:
        model = "agnes-image-2.1-flash"
    if model and not enabled_models:
        enabled_models = [model]

    image_to_text_models: List[str] = []
    raw_image_to_text = (
        raw.get("image_to_text_models")
        or raw.get("imageToTextModels")
        or raw.get("ocr_models")
        or raw.get("ocrModels")
        or []
    )
    for item in as_list(raw_image_to_text):
        if isinstance(item, dict):
            name = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
            enabled = to_bool(item.get("enabled"), True)
        else:
            name = str(item or "").strip()
            enabled = True
        if name and enabled:
            image_to_text_models.append(name)
    # Also accept the per-model object form used by older/custom UIs.
    for item in as_list(raw.get("enabled_models") or raw.get("enabledModels")):
        if not isinstance(item, dict) or not to_bool(item.get("enabled"), True):
            continue
        name = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
        if name and to_bool(
            item.get("image_to_text")
            if "image_to_text" in item
            else item.get("imageToText")
            if "imageToText" in item
            else item.get("ocr"),
            False,
        ):
            image_to_text_models.append(name)
    enabled_set = set(enabled_models)
    image_to_text_models = unique_values([name for name in image_to_text_models if name in enabled_set])

    prompt_en_models: List[str] = []
    raw_prompt_en = (
        raw.get("prompt_en_models")
        or raw.get("promptEnModels")
        or raw.get("translate_prompt_models")
        or raw.get("translatePromptModels")
        or []
    )
    for item in as_list(raw_prompt_en):
        if isinstance(item, dict):
            name = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
            enabled = to_bool(item.get("enabled"), True)
        else:
            name = str(item or "").strip()
            enabled = True
        if name and enabled:
            prompt_en_models.append(name)
    for item in as_list(raw.get("enabled_models") or raw.get("enabledModels")):
        if not isinstance(item, dict) or not to_bool(item.get("enabled"), True):
            continue
        name = str(item.get("id") or item.get("model") or item.get("name") or "").strip()
        if name and to_bool(
            item.get("prompt_en")
            if "prompt_en" in item
            else item.get("promptEn")
            if "promptEn" in item
            else item.get("translate_prompt"),
            False,
        ):
            prompt_en_models.append(name)
    prompt_en_models = unique_values([name for name in prompt_en_models if name in enabled_set])

    download_proxy_ids: Dict[str, str] = {}
    raw_dl = raw.get("model_download_proxy_ids") or raw.get("modelDownloadProxyIds") or raw.get("download_proxy_ids") or {}
    if isinstance(raw_dl, dict):
        enabled_set = set(enabled_models)
        for model_name, proxy_ref in raw_dl.items():
            name = str(model_name or "").strip()
            pid = str(proxy_ref or "").strip()
            if name and pid and name in enabled_set:
                download_proxy_ids[name] = pid

    model_concurrency_limits: Dict[str, int] = {}
    raw_concurrency_limits = (
        raw.get("model_concurrency_limits")
        or raw.get("modelConcurrencyLimits")
        or {}
    )
    if isinstance(raw_concurrency_limits, dict):
        enabled_set = set(enabled_models)
        for model_name, configured_limit in raw_concurrency_limits.items():
            name = str(model_name or "").strip()
            if not name or name not in enabled_set or isinstance(configured_limit, bool):
                continue
            try:
                numeric_limit = float(configured_limit)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(numeric_limit) or not numeric_limit.is_integer():
                continue
            limit = int(numeric_limit)
            model_concurrency_limits[name] = max(1, min(100, limit))

    from .provider_parser import normalize_image_base_url

    base_url = str(raw.get("base_url") or raw.get("baseUrl") or "").strip()
    base_url = base_url.rstrip("/") if provider_type == "novelai" else normalize_image_base_url(base_url)
    return ImageChannelConfig(
        name=str(raw.get("name") or raw.get("id") or "default").strip(),
        provider_type=provider_type,
        base_url=base_url,
        api_key=api_key_stored,
        model=model or (enabled_models[0] if enabled_models else ""),
        enabled=to_bool(raw.get("enabled"), True),
        enabled_models=unique_values(enabled_models),
        image_to_text_models=image_to_text_models,
        prompt_en_models=prompt_en_models,
        model_provider_types={model: provider for model, provider in model_provider_types.items() if model in set(enabled_models)},
        model_concurrency_limits=model_concurrency_limits,
        model_download_proxy_ids=download_proxy_ids,
        models_cache=split_values(raw.get("models_cache") or raw.get("modelsCache") or raw.get("available_models")),
        proxy=str(raw.get("proxy") or "").strip(),  # legacy; resolved later via proxy_id
        proxy_id=str(raw.get("proxy_id") or raw.get("proxyId") or "").strip(),
        protocol_lock=to_bool(raw.get("protocol_lock") or raw.get("protocolLock") or raw.get("disable_model_infer"), False),
        extra=copy.deepcopy(raw.get("extra") if isinstance(raw.get("extra"), dict) else {}),
        api_keys=api_keys,
        channel_id=str(raw.get("id") or raw.get("channel_id") or raw.get("channelId") or "").strip(),
        concurrency_limit=normalize_channel_concurrency_limit(raw.get("concurrency_limit", raw.get("concurrencyLimit"))),
    )


def normalize_provider_type(value: Any) -> str:
    text = str(value or "").strip().lower().replace("-", "_")
    aliases = {
        "openai_image": "openai",
        "openai_images": "openai",
        "openai_chat": "openai_chat",
        "chat_completions": "openai_chat",
        "openai_compatible": "gemini_openai",
        "google": "gemini",
        "google_gemini": "gemini",
        "zimage": "z_image_gitee",
        "z_image": "z_image_gitee",
        "gitee": "z_image_gitee",
        "jimeng": "jimeng2api",
        "jimeng2": "jimeng2api",
        "xai": "grok",
        "x_ai": "grok",
        "hy_image": "hunyuan",
        "hunyuan_image": "hunyuan",
        "nai": "novelai",
        "novel_ai": "novelai",
        "novelai_image": "novelai",
        "nai2api": "novelai",
        "nai_image": "novelai",
        "bestnai": "novelai",
        "ppnai": "novelai",
    }
    text = aliases.get(text, text)
    return text if text in PROVIDER_TYPES else ""


def infer_provider_type_from_model(model: str) -> str:
    text = str(model or "").strip().lower()
    compact = re.sub(r"[\s_]+", "-", text)
    if not compact:
        return ""
    if compact.startswith(("hy-image", "hunyuan-image")):
        return "hunyuan"
    if "agnes" in compact:
        return "agnes"
    if "z-image" in compact or compact.startswith("zimage"):
        return "z_image_gitee"
    if "jimeng" in compact or "seedream" in compact or "doubao-seedream" in compact:
        return "jimeng2api"
    if "grok" in compact or "xai" in compact or "x-ai" in compact:
        return "grok"
    if "gpt-image" in compact or "dall-e" in compact or "dalle" in compact:
        return "openai"
    if "gemini" in compact or "nano-banana" in compact:
        return "gemini"
    if "nai-diffusion" in compact or compact.startswith("nai-") or "novelai" in compact or re.match(r"^nai[45](?:\b|[.-])", compact):
        return "novelai"
    return ""


# Native adapters that cannot ride the OpenAI images/edits codepath.
STRONG_NATIVE_PROVIDER_TYPES = frozenset(
    {"grok", "novelai", "agnes", "jimeng2api", "z_image_gitee", "hunyuan"}
)


def resolve_model_provider_type(
    model: str,
    default_provider_type: str,
    manual_provider_type: str = "",
    *,
    protocol_lock: bool = False,
) -> str:
    """Resolve per-model provider protocol.

    When protocol_lock is True (OpenAI-compatible relays / NewAPI), do not infer
    gemini from the model *name* onto a different chat/native path — keep the
    channel provider_type. Explicit model_provider_types still wins, except a
    no-op override that merely repeats the channel default while the model name
    clearly requires a strong native adapter (grok/novelai/agnes/…).

    Source: target 07 + shoubanhua dual-protocol caution; fixed 2026-08-13 for
    grok-on-openai-channel selfie refs.
    """
    manual = normalize_provider_type(manual_provider_type)
    default = normalize_provider_type(default_provider_type) or "openai"
    inferred = infer_provider_type_from_model(model)

    if manual:
        # "openai" stored for grok/nai/agnes is usually accidental (channel default
        # copied into model_provider_types). Prefer the native adapter.
        if (
            inferred in STRONG_NATIVE_PROVIDER_TYPES
            and manual == default
            and inferred != manual
        ):
            return inferred
        return manual

    if protocol_lock:
        if inferred in STRONG_NATIVE_PROVIDER_TYPES:
            return inferred
        return default

    if inferred:
        return inferred
    return default


def preflight_image_channel(raw: Any, *, kind: str = "image") -> Dict[str, Any]:
    """Local channel config preflight (target 03). No network.

    Returns {ok, errors:[{field, message}], channel_name, auto_disabled}.
    Enabled channel with zero models is auto-disabled instead of hard error.
    """
    errors: List[Dict[str, str]] = []
    channel = _build_image_channel(raw if isinstance(raw, dict) else {})
    label = channel.name or "未命名渠道"
    kind_label = "辅助渠道" if kind == "audit" else "生图渠道"
    auto_disabled = False

    if not str(channel.name or "").strip():
        errors.append({"field": "name", "message": f"{kind_label}缺少名称"})
    if channel.provider_type not in PROVIDER_TYPES:
        errors.append({"field": "provider_type", "message": f"{kind_label} {label} 的 provider_type 无效"})
    elif kind == "audit" and channel.provider_type not in {"openai", "openai_chat", "gemini_openai", "gemini"}:
        errors.append({"field": "provider_type", "message": f"{kind_label} {label} 仅支持 OpenAI 兼容聊天或 Gemini 原生协议"})
    if not str(channel.base_url or "").strip():
        errors.append({"field": "base_url", "message": f"{kind_label} {label} 缺少 base_url"})
    if not channel.resolved_api_keys():
        errors.append({"field": "api_key", "message": f"{kind_label} {label} 缺少 api_key"})
    models = channel.enabled_models or ([channel.model] if channel.model else [])
    if not models and channel.enabled:
        # Auto-disable channels with no models instead of blocking save.
        auto_disabled = True
        channel.enabled = False
        if isinstance(raw, dict):
            raw["enabled"] = False
    return {
        "ok": not errors,
        "errors": errors,
        "channel_name": label,
        "kind": kind,
        "enabled": bool(channel.enabled),
        "model_count": len(models),
        "auto_disabled": auto_disabled,
        "message": "；".join(item["message"] for item in errors),
    }


def sanitize_channels_for_save(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Mutate channel lists in-place: enabled + no models → disable (no hard fail)."""
    data = raw if isinstance(raw, dict) else {}
    for key, kind in (("image_channels", "image"), ("audit_channels", "audit")):
        items = template_list_items(data.get(key))
        cleaned: List[Any] = []
        for item in items:
            if not isinstance(item, dict):
                cleaned.append(item)
                continue
            row = copy.deepcopy(item)
            row.pop("timeout", None)
            preflight_image_channel(row, kind=kind)
            cleaned.append(row)
        if key in data or cleaned:
            data[key] = cleaned
    return data


def preflight_config_channels(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Preflight generation and independent auxiliary channels without network IO."""
    data = sanitize_channels_for_save(copy.deepcopy(raw if isinstance(raw, dict) else {}))
    image_results = [preflight_image_channel(item, kind="image") for item in template_list_items(data.get("image_channels"))]
    audit_results = [preflight_image_channel(item, kind="audit") for item in template_list_items(data.get("audit_channels"))]
    errors: List[Dict[str, str]] = []
    for result in (*image_results, *audit_results):
        errors.extend(result.get("errors") or [])
    return {
        "ok": not errors,
        "errors": errors,
        "image_channels": image_results,
        "audit_channels": audit_results,
        "message": "；".join(item["message"] for item in errors),
        "config": data,
    }


def deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def normalize_config_tree(value: Any) -> Any:
    """Unwrap common AstrBot config-page value containers.

    Some AstrBot versions pass native config values as plain JSON, while others
    may preserve UI wrappers such as {"value": ...} or template entries with
    {"data": {...}}. The runtime config should always work with plain values.
    """
    if isinstance(value, list):
        return [normalize_config_tree(item) for item in value]
    if isinstance(value, tuple):
        return [normalize_config_tree(item) for item in value]
    if not isinstance(value, dict):
        return value

    if "value" in value and (
        len(value) == 1
        or any(key in value for key in ("type", "description", "hint", "default", "options"))
    ):
        return normalize_config_tree(value.get("value"))

    return {str(key): normalize_config_tree(item) for key, item in value.items()}


def template_list_items(value: Any) -> List[Any]:
    value = normalize_config_tree(value)
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        for key in ("value", "items", "data", "list"):
            nested = value.get(key)
            if isinstance(nested, (list, tuple)):
                return list(nested)
        for nested in value.values():
            if isinstance(nested, (list, tuple)):
                return list(nested)
        if any(key in value for key in ("name", "id", "provider_type", "api_type", "base_url", "model")):
            return [value]
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        return [item for item in re.split(r"[\n,]+", text) if item.strip()]
    return [value]


def strip_channel_timeouts(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Return config data without the retired per-channel timeout field."""
    data = copy.deepcopy(raw if isinstance(raw, dict) else {})
    for key in ("image_channels", "audit_channels"):
        items = template_list_items(data.get(key))
        cleaned: List[Any] = []
        for item in items:
            if isinstance(item, dict):
                item = copy.deepcopy(item)
                item.pop("timeout", None)
            cleaned.append(item)
        if key in data or cleaned:
            data[key] = cleaned
    return data


def ensure_dict(data: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        value = {}
        data[key] = value
    return value


def as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        return [item for item in re.split(r"[\n,]+", text) if item.strip()]
    return [value]


def split_values(value: Any) -> List[str]:
    if isinstance(value, list):
        items: Iterable[Any] = value
    elif isinstance(value, tuple) or isinstance(value, set):
        items = value
    else:
        items = re.split(r"[\s,|]+", str(value or "").replace("\r", "\n"))
    return unique_values(str(item).strip() for item in items if str(item).strip())


def normalize_group_chat_configs(value: Any) -> Dict[str, Dict[str, Any]]:
    """Keep supported per-group access, reply, auditing and routing settings."""
    if not isinstance(value, dict):
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    for raw_group_id, raw_config in value.items():
        group_id = str(raw_group_id or "").strip()
        if not group_id.isdigit() or not isinstance(raw_config, dict):
            continue
        chat_type = str(raw_config.get("chat_type") or "none").strip().lower()
        if chat_type not in {"none", "black", "white"}:
            chat_type = "none"
        model_priority_mode = str(raw_config.get("model_priority_mode") or "default").strip().lower()
        if model_priority_mode not in {"default", "sequence", "random", "fixed"}:
            model_priority_mode = "default"
        schedule_strategy = str(raw_config.get("schedule_strategy") or "default").strip().lower()
        if schedule_strategy not in {"default", "manual", "sequence", "composite", "speed", "stability", "random", "fixed"}:
            schedule_strategy = "default"
        preview_hidden_mode = str(raw_config.get("preview_hidden_mode") or "default").strip().lower()
        if preview_hidden_mode not in {"default", "on", "off"}:
            preview_hidden_mode = "default"
        entry = {
            "chat_type": chat_type,
            "model_priority_mode": model_priority_mode,
            "fixed_model": str(raw_config.get("fixed_model") or "").strip()[:240],
            "preview_hidden_mode": preview_hidden_mode,
        }
        if schedule_strategy != "default":
            entry["schedule_strategy"] = schedule_strategy
        result[group_id] = entry
        for field in ("enable_prompt_audit", "enable_output_audit", "simple_mode"):
            if raw_config.get(field) is not None:
                result[group_id][field] = to_bool(raw_config[field])
    return result


def to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on", "enable", "enabled"}:
        return True
    if text in {"0", "false", "no", "n", "off", "disable", "disabled"}:
        return False
    return default


def to_int(value: Any, default: int, minimum: Optional[int] = None, maximum: Optional[int] = None) -> int:
    try:
        result = int(float(str(value).strip()))
    except Exception:
        result = default
    if minimum is not None:
        result = max(minimum, result)
    if maximum is not None:
        result = min(maximum, result)
    return result


def normalize_generation_alert_settings(value: Any) -> Dict[str, Any]:
    """Clamp persisted generation alert settings and ignore unknown fields."""
    source = value if isinstance(value, dict) else {}
    defaults = DEFAULT_CONFIG["monitoring"]["generation_alerts"]
    result: Dict[str, Any] = {"enabled": to_bool(source.get("enabled"), defaults["enabled"])}
    for key in (
        "record_success_rate_below",
        "channel_success_rate_below",
        "rate_limit_rate_at_least",
        "retry_rate_at_least",
    ):
        raw = source.get(key, defaults[key])
        try:
            parsed = float(raw) if not isinstance(raw, bool) else float("nan")
        except (TypeError, ValueError, OverflowError):
            parsed = float("nan")
        if not math.isfinite(parsed):
            parsed = float(defaults[key])
        result[key] = min(1.0, max(0.0, parsed))
    for key in (
        "channel_min_attempts",
        "rate_limit_min_attempts",
        "rate_limit_min_failures",
        "retry_min_records",
        "generation_min_records",
        "record_success_min_records",
        "consecutive_failure_count_at_least",
        "cache_orphan_growth_at_least",
    ):
        result[key] = to_int(source.get(key), int(defaults[key]), minimum=1, maximum=100_000)
    raw_p95 = source.get(
        "generation_p95_seconds_at_least", defaults["generation_p95_seconds_at_least"]
    )
    try:
        parsed_p95 = float(raw_p95) if not isinstance(raw_p95, bool) else float("nan")
    except (TypeError, ValueError, OverflowError):
        parsed_p95 = float("nan")
    if not math.isfinite(parsed_p95):
        parsed_p95 = float(defaults["generation_p95_seconds_at_least"])
    result["generation_p95_seconds_at_least"] = min(86_400.0, max(0.0, parsed_p95))
    return result


def normalize_channel_concurrency_limit(value: Any) -> int:
    """Normalize channel request capacity, defaulting to ten."""
    if isinstance(value, bool):
        return 10
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError):
        return 10
    if not math.isfinite(numeric) or not numeric.is_integer():
        return 10
    return max(1, min(100, int(numeric)))


def normalize_concurrent_count(value: Any) -> int:
    """Normalize concurrent image requests to the supported 1..10 range."""
    try:
        text = str(value).strip()
        if not re.fullmatch(r"(?:[1-9]|10)", text):
            return 5
        return int(text)
    except Exception:
        return 5
