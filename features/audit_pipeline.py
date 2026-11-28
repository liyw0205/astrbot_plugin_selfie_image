"""Prompt auditing, image lookup, and prompt translation mixin."""

from __future__ import annotations

import asyncio
import hashlib
from io import BytesIO
import re
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

import aiohttp

try:
    from astrbot.api.event import AstrMessageEvent
except ImportError:
    from astrbot.api.event import AstrMessageEvent

from ..core.models import DEFAULT_CONFIG, ImageModelTarget
from ..core.error_classify import classify_generation_error
from ..prompts.prompt_translation import parse_prompt_en_response
from ..core.providers import normalize_image_base_url
from ..core.utils import (
    bytes_to_data_url,
    detect_mime_by_bytes,
    parse_audit_response_text,
    redact_sensitive_text,
)


class AuditMixin:
    async def _call_audit_target_with_health(
        self,
        target: ImageModelTarget,
        text: str,
        *,
        images: Optional[List[bytes]] = None,
        media_type: str = "auxiliary",
    ) -> str:
        """Call an auxiliary target and feed a sanitized event to health history."""
        started = time.monotonic()
        try:
            result = await self._audit_chat_via_target(target, text, images=images)
            elapsed = time.monotonic() - started
            attempt = {
                "channel": str(getattr(target, "channel_name", "") or getattr(target, "label", "")),
                "success": bool(str(result or "").strip()),
                "elapsed_seconds": elapsed,
                "error_category": "empty_response" if not str(result or "").strip() else "",
                "error": "辅助模型没有返回有效内容" if not str(result or "").strip() else "",
            }
            await self._record_auxiliary_health(attempt, media_type=media_type)
            return str(result or "")
        except Exception as exc:
            elapsed = time.monotonic() - started
            info = classify_generation_error(str(exc))
            await self._record_auxiliary_health(
                {
                    "channel": str(getattr(target, "channel_name", "") or getattr(target, "label", "")),
                    "success": False,
                    "elapsed_seconds": elapsed,
                    "error_category": str(info.get("category") or "unknown"),
                    "error": str(exc),
                },
                media_type=media_type,
            )
            raise

    async def _record_auxiliary_health(self, attempt: Mapping[str, Any], *, media_type: str) -> None:
        recorder = getattr(self, "_record_channel_health", None)
        if not callable(recorder):
            return

        def record() -> None:
            try:
                recorder([attempt], media_type=media_type)
            except TypeError:
                recorder([attempt])

        try:
            await asyncio.to_thread(record)
        except Exception:
            # Health telemetry must never change an audit or translation result.
            return

    def _parse_audit_response(self, text: str, rejection_threshold: int = 60) -> Tuple[bool, str]:
        return parse_audit_response_text(text, rejection_threshold)

    def _find_audit_target(self, label: str) -> Optional[ImageModelTarget]:
        value = str(label or "").strip()
        if not value:
            return None
        targets = self.config.get_audit_targets()
        if "/" in value:
            channel_name, model = value.split("/", 1)
            channel_name = channel_name.strip()
            model = model.strip()
            for target in targets:
                if target.channel_name == channel_name and target.model == model:
                    return target
            return None
        for target in targets:
            if target.model == value:
                return target
        return None

    def _record_image_md5(self, record: Mapping[str, Any]) -> str:
        """Return the MD5 of cached image bytes, with legacy metadata fallback."""
        value = str(record.get("md5") or "").strip().lower()
        paths = record.get("generated_image_paths")
        if isinstance(paths, list):
            for path in paths:
                try:
                    loaded = self._load_cache_image_bytes(str(path or ""))
                    if loaded:
                        # The file bytes are authoritative; stale metadata cannot create a match.
                        return hashlib.md5(loaded[0]).hexdigest()
                except Exception:
                    continue
        return value if re.fullmatch(r"[0-9a-f]{32}", value) else ""

    def _image_md5_variants(self, data: bytes) -> List[str]:
        """Return direct and AstrBot JPEG-normalized MD5s for image bytes.

        AstrBot converts quoted non-JPEG images to RGB JPEG (quality 95,
        subsampling 0) before plugin handlers run.  Keep the original cache
        digest authoritative, but also recognize that deterministic transport
        representation when QQ does not expose the original image source.
        """
        if not data:
            return []
        direct = hashlib.md5(data).hexdigest()
        variants = [direct]
        try:
            from PIL import Image as PILImage

            with PILImage.open(BytesIO(data)) as opened:
                image_format = str(opened.format or "").upper()
                image_has_alpha = opened.mode in {"RGBA", "LA"} or (
                    opened.mode == "P" and "transparency" in opened.info
                )
                image_is_animated = bool(
                    getattr(opened, "is_animated", False)
                    or getattr(opened, "n_frames", 1) > 1
                )
                if image_format == "JPEG" or image_has_alpha or image_is_animated:
                    return variants
                converted = opened.convert("RGB")
                try:
                    output = BytesIO()
                    converted.save(output, "JPEG", quality=95, subsampling=0)
                    normalized = hashlib.md5(output.getvalue()).hexdigest()
                finally:
                    converted.close()
            if normalized not in variants:
                variants.append(normalized)
        except Exception:
            # Pillow is supplied by AstrBot, but direct MD5 lookup remains
            # available in minimal/older installations without it.
            pass
        return variants

    def _find_generation_record_by_md5(self, md5: str) -> Optional[Dict[str, Any]]:
        wanted = str(md5 or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", wanted):
            return None
        with self._records_lock:
            records = [dict(item) for item in self._records if isinstance(item, dict)]
        for record in records:
            if not record.get("generated_image_paths"):
                continue
            if wanted in (record.get("image_alias_md5s") or []):
                return record
            if self._record_image_md5(record) == wanted:
                record["md5"] = wanted
                return record
            # Legacy batch rows may contain several cached paths but no per-image MD5.
            for path in record.get("generated_image_paths") or []:
                try:
                    loaded = self._load_cache_image_bytes(str(path or ""))
                    if loaded and wanted in self._image_md5_variants(loaded[0]):
                        record["md5"] = wanted
                        return record
                except Exception:
                    continue
        return None

    async def _reverse_image_prompt_with_llm(
        self,
        event: Optional[AstrMessageEvent],
        image: bytes,
    ) -> str:
        """Use the configured auxiliary vision model or current chat LLM."""
        if event is None:
            raise RuntimeError("当前会话不可用，无法调用 LLM 反推提示词。")
        instruct = (
            "请根据这张图片反推出一个适合图像生成模型使用的中文提示词。"
            "只输出提示词正文，不要解释、不要 Markdown、不要猜测图片来源。"
            "尽量描述主体、构图、视角、姿势、服装、场景、光线、风格和画面比例；"
            "看不清或无法确定的内容不要编造。"
        )
        configured = str(getattr(self.config, "image_reverse_prompt_model", "") or "").strip()
        target = self._find_audit_target(configured) if configured else None
        if target is not None:
            result = await self._call_audit_target_with_health(
                target, instruct, images=[image], media_type="auxiliary"
            )
        else:
            result = await self._call_text_llm(event, instruct, timeout=30, images=[image])
        cleaned = str(result or "").strip()
        fenced = re.match(r"^```(?:\w+)?\s*([\s\S]*?)\s*```$", cleaned)
        if fenced:
            cleaned = fenced.group(1).strip()
        return cleaned[:6000]

    async def _describe_reference_images_for_generation(
        self,
        event: Optional[AstrMessageEvent],
        images: List[bytes],
        *,
        prompt_contract: str = "",
    ) -> Tuple[str, Dict[str, Any]]:
        """Describe reference images for a text-only generation request.

        A configured auxiliary target is preferred.  When it is left empty,
        use the current AstrBot LLM, which is the same fallback used by the
        other text features.  Requests without an event still use AstrBot's
        currently selected provider when the runtime context exposes one.
        """
        if not images:
            return "", {"enabled": True, "applied": False, "reason": "no_images"}
        is_group_contract = any(marker in prompt_contract for marker in ("合影对象转换：", "Companion conversion:"))
        body_observation = (
            "按图号逐人记录可确认的身份外观与自然体态，不混用人物特征；"
            "未展示或被遮挡的部分保持未知，不从脸型、名字、衣装或透视推定身材、尺寸，非人原型只记录可迁移线索。"
            if is_group_contract else
            "按图片编号及图中人物分别记录可靠可见的体型、肩胸腰胯关系、四肢粗细和躯干四肢比例，不把不同人物的特征混在一起。"
            "只有头像、局部入镜、宽松衣物或遮挡时，明确未展示或无法确认的身体特征未知；"
            "不从脸型、角色名、衣服版型或拍摄透视推测身材，不估算具体身高、体重或围度。"
            "非人物参考不虚构人体身材。"
        )
        instruct = (
            "请分析参考图片，并输出一段可直接用于图像生成的中文画面描述。"
            "描述主体、外观、服装、姿势、构图、场景、光线和艺术风格；"
            "只输出描述正文，不要解释、不要 Markdown、不要猜测图片来源，"
            "看不清或无法确定的内容不要编造。"
            + body_observation
        )
        if prompt_contract:
            instruct = (
                "请仅提取参考图中可确认的人物身份外观特征，供已有生成合同辅助识别同一人物。"
                + body_observation
                + "依据下方合同区分主角身份、同伴及服装参考；各图特征标明归属，不把服装模特或同伴的身材写成主角身材。"
                "合同说明主角没有身份参考时，不将首张同伴图当作主角。"
                "不要描述原图的姿势、视线、表情、机位、构图、背景、场景或光线，不建议新的动作或场景。"
                "若合同内的用户要求明确指定沿用某张参考的上述某项，则只补充该项的可见事实，未指定项仍不提取。"
                "仅当下方合同明确要求沿用原图服饰时，补充其中未被本次要求替换的衣物细节；"
                "合同已指定的服装、假发、妆容或袜鞋不要按原图重述。"
                "只输出可见事实的中文正文，不要解释、不要 Markdown，看不清的内容不要编造。\n"
                f"本次生成合同（仅用于判断哪些特征已经锁定）：\n{prompt_contract}"
            )
            if is_group_contract:
                instruct += (
                    "\n待拟人对象须逐一标明，保留配色、纹样、发型、饰品与气质线索，不因非人而略过；"
                    "原型事实不覆盖合同中的成年女性默认、自然人类造型及用户指定性别。"
                    "服饰以合同中的本次选择为准；原型衣装的配色、纹样线索只在兼容该选择时提取，"
                    "不还原已被替换或排除的旧衣装。"
                )
        configured = str(getattr(self.config, "image_ocr_model", "") or "").strip()
        target = self._find_audit_target(configured) if configured else None
        model = ""
        text = ""
        if target is not None:
            text = await self._call_audit_target_with_health(
                target, instruct, images=images, media_type="auxiliary"
            )
            model = target.label
        elif event is not None or getattr(self, "context", None) is not None:
            text = await self._call_text_llm(event, instruct, timeout=30, images=images)
            model = "astrbot"
        else:
            raise RuntimeError("已启用图转文，但未配置图转文模型；当前请求没有可用的 LLM 会话。")
        cleaned = str(text or "").strip()
        fenced = re.match(r"^```(?:\w+)?\s*([\s\S]*?)\s*```$", cleaned)
        if fenced:
            cleaned = fenced.group(1).strip()
        cleaned = cleaned[:6000]
        if not cleaned:
            raise RuntimeError("图转文模型没有返回有效描述。")
        return cleaned, {
            "enabled": True,
            "applied": True,
            "model": model,
            "image_count": len(images),
            "description": cleaned,
            "scope": "contract_identity" if prompt_contract else "full_image",
        }

    async def _audit_chat_via_target(self, target: ImageModelTarget, text: str, images: Optional[List[bytes]] = None) -> str:
        images = images or []
        provider_type = str(target.provider_type or "").lower()
        timeout = aiohttp.ClientTimeout(total=max(10, int(target.timeout or self.config.image_global_timeout or 180)))
        proxy = str(target.proxy or "").strip() or None
        async with aiohttp.ClientSession(trust_env=False) as session:
            if provider_type == "gemini":
                base = normalize_image_base_url(target.base_url) or "https://generativelanguage.googleapis.com"
                base = re.sub(r"/v1beta(?:/.*)?$", "", base.rstrip("/"), flags=re.I)
                model_path = target.model if target.model.startswith("models/") else f"models/{target.model}"
                url = f"{base}/v1beta/{model_path}:generateContent"
                parts: List[Dict[str, Any]] = [{"text": text}]
                for image in images:
                    parts.append({"inline_data": {"mime_type": detect_mime_by_bytes(image), "data": bytes_to_data_url(image, detect_mime_by_bytes(image)).split(",", 1)[-1]}})
                headers = {"Content-Type": "application/json", "Accept": "application/json"}
                if target.api_key:
                    headers["x-goog-api-key"] = target.api_key
                async with session.post(url, json={"contents": [{"parts": parts}]}, headers=headers, timeout=timeout, proxy=proxy) as response:
                    if response.status >= 400:
                        raise RuntimeError(f"审核接口失败: HTTP {response.status} {redact_sensitive_text(await response.text())[:200]}")
                    data = await response.json(content_type=None)
                texts: List[str] = []
                for candidate in data.get("candidates", []) if isinstance(data, dict) else []:
                    content = candidate.get("content") if isinstance(candidate, dict) else {}
                    for part in content.get("parts", []) if isinstance(content, dict) else []:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            texts.append(part["text"])
                return "\n".join(texts).strip()

            base = normalize_image_base_url(target.base_url) or "https://api.openai.com"
            url = f"{base}/v1/chat/completions"
            headers = {"Content-Type": "application/json", "Accept": "application/json"}
            if target.api_key:
                headers["Authorization"] = f"Bearer {target.api_key}"
            content: Any = [{"type": "text", "text": text}] if images else text
            if images:
                for image in images:
                    content.append({"type": "image_url", "image_url": {"url": bytes_to_data_url(image, detect_mime_by_bytes(image))}})
            payload = {"model": target.model, "messages": [{"role": "user", "content": content}], "stream": False}
            async with session.post(url, json=payload, headers=headers, timeout=timeout, proxy=proxy) as response:
                if response.status >= 400:
                    raise RuntimeError(f"审核接口失败: HTTP {response.status} {redact_sensitive_text(await response.text())[:200]}")
                data = await response.json(content_type=None)
            if isinstance(data, dict):
                choices = data.get("choices")
                if isinstance(choices, list) and choices:
                    message = choices[0].get("message") if isinstance(choices[0], dict) else {}
                    if isinstance(message, dict):
                        content = message.get("content")
                        if isinstance(content, str):
                            return content.strip()
                        if isinstance(content, list):
                            parts = [str(item.get("text") or "") for item in content if isinstance(item, dict)]
                            return "\n".join(part for part in parts if part).strip()
            return ""

    async def _audit_prompt_via_astrbot(
        self,
        event: Optional[AstrMessageEvent],
        text: str,
        images: Optional[List[bytes]] = None,
    ) -> str:
        """Call the currently selected AstrBot LLM for auxiliary work."""
        caller = getattr(self, "_call_text_llm", None)
        if callable(caller):
            return str(
                await caller(event, text, timeout=30, images=images)
            ).strip()
        return ""

    async def _audit_prompt(self, prompt: str, user_id: str = "", event: Optional[AstrMessageEvent] = None) -> Tuple[bool, str]:
        error = self._validate_prompt(prompt, user_id, event)
        if error:
            return False, error
        if self._is_audit_exempt(event, user_id):
            return True, ""
        if not self.config.image_enable_prompt_audit:
            return True, ""

        audit_prompt = self.config.image_prompt_audit_template.replace("{prompt}", str(prompt or ""))
        audit_prompt = audit_prompt.replace("{threshold}", str(self.config.image_prompt_audit_threshold))
        try:
            target = self._find_audit_target(self.config.image_prompt_audit_model)
            if target:
                text = await self._call_audit_target_with_health(target, audit_prompt, media_type="audit")
            else:
                if event is None and not callable(getattr(self, "_call_text_llm", None)):
                    return False, "审核已开启，但未配置可用审核模型"
                text = await self._audit_prompt_via_astrbot(event, audit_prompt)
        except Exception as exc:
            return False, f"审核调用失败：{redact_sensitive_text(str(exc))[:240]}"
        return self._parse_audit_response(text, self.config.image_prompt_audit_threshold)

    async def _audit_output_images(self, files: List[str], user_id: str = "", prompt: str = "", event: Optional[AstrMessageEvent] = None) -> Tuple[bool, str]:
        if self._is_audit_exempt(event, user_id):
            return True, ""
        if not self.config.image_enable_output_audit:
            return True, ""
        if not files:
            return False, "没有待审核图片"

        target = self._find_audit_target(self.config.image_output_audit_model)
        images: List[bytes] = []
        for file_path in files:
            try:
                with open(file_path, "rb") as handle:
                    data = handle.read()
            except OSError:
                return False, "待审核图片读取失败"
            if not data:
                return False, "待审核图片为空"
            images.append(data)
        audit_prompt = self.config.image_output_audit_template.replace("{prompt}", str(prompt or ""))
        audit_prompt = audit_prompt.replace("{threshold}", str(self.config.image_output_audit_threshold))
        try:
            if target is not None:
                text = await self._call_audit_target_with_health(
                    target, audit_prompt, images=images, media_type="audit"
                )
            else:
                if event is None and not callable(getattr(self, "_call_text_llm", None)):
                    return False, "审核已开启，但未配置可用审核模型"
                text = await self._audit_prompt_via_astrbot(event, audit_prompt, images=images)
        except Exception as exc:
            return False, f"审核调用失败：{redact_sensitive_text(str(exc))[:240]}"
        return self._parse_audit_response(text, self.config.image_output_audit_threshold)


    def _prompt_en_needed(
        self,
        text: str,
        *,
        media: str = "image",
        target: Optional[ImageModelTarget] = None,
    ) -> bool:
        """Whether prompt EN translation is enabled and applicable for this text."""
        global_enabled = bool(getattr(self.config, "image_enable_image_prompt_en", False))
        model_enabled = bool(
            target
            and (getattr(target, "extra", {}) or {}).get("prompt_en_enabled")
        )
        # The global switch is authoritative. When it is off, the model
        # checkbox is the independent opt-in for NAI-like models.
        if not global_enabled and not model_enabled:
            return False
        mode = str(getattr(self.config, "image_prompt_en_mode", "if_cjk") or "if_cjk").strip().lower()
        if mode == "always":
            return True
        # if_cjk (default): only when CJK present
        return bool(re.search(r"[\u3400-\u9fff\uf900-\ufaff]", str(text or "")))

    async def _translate_prompt_to_english(
        self,
        prompt: str,
        *,
        media: str = "image",
        event: Optional[AstrMessageEvent] = None,
        target: Optional[ImageModelTarget] = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """Translate generation prompt to English via audit-channel chat model.

        Returns (translated_or_original, meta). Fail-open: on error keep original.
        """
        raw = str(prompt or "").strip()
        meta: Dict[str, Any] = {"enabled": True, "applied": False, "media": media}
        if not raw:
            return raw, meta
        if not self._prompt_en_needed(raw, media=media, target=target):
            meta["skipped"] = "not_needed"
            return raw, meta
        template = getattr(self.config, "image_image_prompt_en_template", "")
        template = str(template or "").strip()
        if not template or "{prompt}" not in template:
            from ..core.models import DEFAULT_CONFIG
            template = str(
                DEFAULT_CONFIG["image"]["image_prompt_en_template"]
            )
        instruct = template.replace("{prompt}", raw)
        model_label = str(getattr(self.config, "image_prompt_en_model", "") or "").strip()
        # Prefer dedicated EN model, else prompt-audit model, else first audit target.
        try:
            target = self._find_audit_target(model_label) if model_label else None
            if target is None and self.config.image_prompt_audit_model:
                target = self._find_audit_target(self.config.image_prompt_audit_model)
            if target is None:
                targets = self.config.get_audit_targets()
                target = targets[0] if targets else None
            text = ""
            if target:
                text = await self._call_audit_target_with_health(target, instruct, media_type="auxiliary")
                meta["model"] = target.label
            else:
                if event is None and not callable(getattr(self, "_call_text_llm", None)):
                    meta["skipped"] = "no_model"
                    meta["error"] = "no_auxiliary_model"
                    return raw, meta
                text = await self._audit_prompt_via_astrbot(event, instruct)
                meta["model"] = "astrbot"
            cleaned = parse_prompt_en_response(text)
            if not cleaned:
                meta["error"] = "translate_parse_failed"
                meta["raw_preview"] = redact_sensitive_text(str(text or ""))[:180]
                return raw, meta  # fail-open: keep original prompt
            meta["applied"] = True
            meta["original_len"] = len(raw)
            meta["translated_len"] = len(cleaned)
            meta["format"] = "json"
            return cleaned, meta
        except Exception as exc:
            meta["error"] = redact_sensitive_text(str(exc))[:200]
            return raw, meta  # fail-open
