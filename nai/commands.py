"""NAI command handling with explicit model routing and shared task delivery."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import replace

from astrbot.api import logger

from ..core.prompt_data import PromptDataError
from ..core import prompt_pack
from ..core.prompt_pack import PromptPackError
from ..core.nai_seed import normalize_nai_seed
from ..core.providers import nai_size_dimensions, novelai_model_family
from ..core.utils import (
    event_user_id,
    extract_command_message,
    extract_event_text,
    load_json_file,
    reference_image_aspect_ratio,
    save_json_file,
)
from ..features.access_policy import simple_mode_enabled_for_event
from ..features.qq_markdown import reply_result
from ..prompts.prompt_translation import parse_prompt_en_response
from ..generation.task_service import start_command_task_async
from .prompts import compose_nai_prompt, extract_artist_request, select_nai_targets, select_random_nai_targets
from .random_prompts import (
    MODEL_LABELS, POOL_LABELS, format_random_nai_prompt, normalize_pool, parse_random_nai_count, sample_random_nai_prompts,
)
from .reference import resolve_reference_prompt
from .size import resolve_nai_prompt_size, strip_nai_size_hint


_NAI_SEED_VALUE_RE = re.compile(
    r"(?<![\w-])--seed(?:\s*=\s*|\s+)(?P<option>[^\s,，;；。]+)"
    r"|(?<![\w])种子\s*[:：=]\s*(?P<label>[^\s,，;；。]+)",
    re.IGNORECASE,
)
_NAI_SEED_MARKER_RE = re.compile(
    r"(?<![\w-])--seed(?![\w-])|(?<![\w])种子\s*[:：=]",
    re.IGNORECASE,
)


def extract_nai_seed(text: str) -> tuple[str, int | None]:
    """Remove an explicit NAI seed option and return the last value."""
    values: list[int] = []

    def replace_option(match: re.Match[str]) -> str:
        raw_value = match.group("option") or match.group("label") or ""
        seed = normalize_nai_seed(raw_value.strip(" \t\r\n。；;，,."))
        if seed is None:
            raise ValueError("种子参数缺少整数值。")
        values.append(seed)
        return " "

    cleaned = _NAI_SEED_VALUE_RE.sub(replace_option, str(text or ""))
    if _NAI_SEED_MARKER_RE.search(cleaned):
        raise ValueError("种子参数缺少整数值。")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned, values[-1] if values else None


class NaiCommandMixin:
    async def _handle_random_nai_command(self, event, fallback: str, *, v5_only: bool = False, generate: bool = False):
        model = "nai5" if v5_only else "nai4.5"
        command = "随机nai" + ("5" if v5_only else "") + ("生图" if generate else "提示词")
        label = MODEL_LABELS[model]
        pool = normalize_pool(getattr(self.config, "image_random_nai_pool", "sfw"))
        if generate and not self._is_whitelisted(event):
            # Non-whitelisted users get no plugin rejection notice; let AstrBot
            # handle this message as ordinary chat with the main LLM.
            return
        self._claim_media_command_event(event)
        denied = self._permission_denied_message(event)
        if denied:
            yield reply_result(self, event, denied)
            return
        message = extract_command_message(event, (command, command.replace("nai", "NAI")), fallback)
        seed = None
        try:
            if generate:
                message, seed = extract_nai_seed(message)
            controls, _, _ = self._parse_prompt_options(message) if generate else (message, "", "")
            if generate:
                controls = strip_nai_size_hint(controls)
            count = parse_random_nai_count(controls, self.config.image_max_batch_count if generate else 5, command)
            if generate:
                error = self._quota_error_message(event, count) or self._rate_limit_error_message(event)
                if error:
                    yield reply_result(self, event, error)
                    return
            items = sample_random_nai_prompts(model, count, pool, getattr(self, "data_dir", ""))
        except (ValueError, PromptDataError, PromptPackError) as exc:
            yield reply_result(self, event, str(exc))
            return
        pool_label = POOL_LABELS.get(pool, "")
        if not generate:
            for index, item in enumerate(items, 1):
                header = f"随机 {label} 提示词 {index}/{count}：{item.title}"
                if pool == "nsfw":
                    header = f"随机 {label} NSFW 提示词 {index}/{count}：{item.title}"
                if item.author:
                    header += f"\n作者：{item.author}"
                yield reply_result(self, event, header, raw=True)
                yield reply_result(self, event, format_random_nai_prompt(item), code_block=True)
            return
        # Pool versions never fall through to a different NAI family or a
        # global image model. Translation and reference inference are bypassed.
        targets = [replace(target, extra={**target.extra, "prompt_en_enabled": False, "image_to_text_enabled": False})
            for target in select_random_nai_targets(self.config.get_enabled_image_targets(), model)]
        if not targets:
            yield reply_result(self, event, f"没有已启用的 {label} 模型，请在渠道中启用对应模型。")
            return
        size = resolve_nai_prompt_size(message, self.config.image_nai_size)
        width, height = nai_size_dimensions(size)
        aspect = f"{width}:{height}"
        source = "command-random-nai5" if v5_only else "command-random-nai"

        def prompt_source(item):
            return {"nai_prompt_pool": pool, "nai_prompt_id": item.id, "nai_prompt_version": item.model}

        async def runner(task_id):
            async def run_one(index):
                item = items[index]
                record_context = {"task_id": task_id, "requested_count": count, "nai_size": size,
                    "negative_prompt": item.negative, "nai_character_prompts": item.character_data(),
                    "random_nai_prompt_id": item.id, "random_nai_model": model, **prompt_source(item)}
                if seed is not None:
                    record_context["seed"] = seed
                return await self._run_image_generation(
                    item.positive, aspect, size, [], targets=targets, source=source, event=event,
                    audit_user_id=event_user_id(event), original_prompt=item.positive,
                    prompt_en_meta={"enabled": False, "applied": False, "scope": "random_nai"},
                    record_context=record_context,
                )

            return await self._run_counted_generation_shots(task_id=task_id, event=event, total=count,
                fail_label=f"随机 {label} 生图失败", run_one=run_one, log_prefix="random nai batch")

        progress = (f"正在准备 {count} 张图片。" if simple_mode_enabled_for_event(self.config, event)
            else f"随机 {label} {pool_label} 正在生成 {count} 张图片，模型：{targets[0].model}。")
        if seed is not None:
            progress += f"种子：{seed}。"
        await start_command_task_async(self, event, source=source, summary={
            "original_prompt": items[0].positive, "raw_original_prompt": message,
            "aspect_ratio": aspect, "resolution": size, "nai_size": size,
            "requested_count": count, "generation_mode": "text2img", "reference_image_count": 0,
            "random_nai_model": model, "random_nai_pool": pool, **prompt_source(items[0]),
            **({"seed": seed} if seed is not None else {}),
            "models": [target.label for target in targets],
            "random_prompt_items": [{"id": item.id, "title": item.title, "model": model, **prompt_source(item)} for item in items],
        }, runner=runner)
        if progress:
            yield reply_result(self, event, progress)

    def _nai_session_artist(self, event, value=None):
        path = os.path.join(self.data_dir, "nai_artists_by_session.json")
        key = self._session_key(event)
        with self._session_model_lock:
            selections = load_json_file(path)
            if not isinstance(selections, dict):
                selections = {}
            if value is None:
                return str(selections.get(key) or "")
            if value:
                selections[key] = str(value)
            else:
                selections.pop(key, None)
            save_json_file(path, selections)
        return str(value or "")

    async def _handle_nai_command(self, event, fallback: str, *, v5_only: bool = False):
        if not self._is_whitelisted(event):
            return
        self._claim_media_command_event(event)
        command = "nai5" if v5_only else "nai"
        from ..core.utils import extract_quote_text, clean_quoted_material_prompt
        from ..generation.forward_materials import forward_command_material_text
        from ..prompts.command_parser import clean_material_controls, inline_typed_prose, apply_inline_options_to_material

        inline = extract_command_message(event, (command, command.upper()), fallback, include_quote_text=False)
        if not inline:
            raw = extract_event_text(event).strip()
            if not re.search(rf'(?:^|\s)[/!！.]?{command}(?:\s|$)', raw, re.I):
                inline = raw
        try:
            inline, seed = extract_nai_seed(inline)
        except ValueError as exc:
            yield reply_result(self, event, str(exc))
            return
        message, requested_count = self._extract_command_count(inline, allow_trailing=True)
        forwarded, is_forward, forward_error = await forward_command_material_text(event, inline)
        if forward_error and not message:
            yield reply_result(self, event, f"暂时无法读取合并转发内容：{forward_error}")
            return
        material = forwarded if is_forward else clean_quoted_material_prompt(extract_quote_text(event))
        material = clean_material_controls(_NAI_SEED_VALUE_RE.sub(' ', material))
        if material and not inline_typed_prose(message):
            message = apply_inline_options_to_material(message, material)
        elif material and is_forward:
            message = f'{message}\n\n{material}'
        error = self._quota_error_message(event, requested_count) or self._rate_limit_error_message(event)
        if error:
            yield reply_result(self, event, error)
            return
        try:
            prompt_pack.require_or_start(getattr(self, "data_dir", ""), "random_nai_sfw")
        except PromptPackError as exc:
            yield reply_result(self, event, str(exc))
            return
        manager = self.nai_artist_presets
        manager.load()
        if message in {"画师", "画师列表"}:
            names = "、".join(name for name, _ in manager.list()) or "暂无"
            enabled_names, _ = manager.enabled_artists()
            enabled = "、".join(enabled_names) or "无"
            yield reply_result(self, event, f"NAI 画师串：{names}\n已启用：{enabled}\n用法：/{command} 画师串 提示词 使用已启用项；/{command} 画师名 提示词 使用指定串。未显式调用时不添加画师串。")
            return
        if message in {"默认", "恢复默认", "重置画师预设"}:
            self._nai_session_artist(event, "")
            yield reply_result(self, event, "已清除本会话旧 NAI 画师选择。")
            return
        enabled_selector = re.match(r"^画师串(?:\s+|$)", message)
        artist_request = message[enabled_selector.end():] if enabled_selector else message
        try:
            prompt, artist_name = extract_artist_request(artist_request, manager)
        except ValueError as exc:
            yield reply_result(self, event, str(exc))
            return
        size_request = prompt
        prompt, _, _ = self._parse_prompt_options(prompt)
        prompt = strip_nai_size_hint(prompt)
        # Text-only quoted prompts (e.g. someone else's prompt text containing
        # "这张" or "别删") must not pull historical context images or avatars
        # from chat history into NAI image-to-text.  Only use images when the
        # user actually attached/quoted an image, asked for a reference image,
        # or supplied no prompt at all.
        allow_context_images = _nai_allows_reference_images(event, prompt)
        refs, source_count, failed_count = await self._event_reference_images_with_stats(
            event,
            include_at_avatar=allow_context_images,
            context_hint=prompt if allow_context_images else "",
            allow_context_fallback=allow_context_images,
            include_persona=False,
        )
        if not refs and source_count and failed_count:
            yield reply_result(self, event, self._reference_failure_message(event))
            return
        reference_aspect = await asyncio.to_thread(reference_image_aspect_ratio, refs[0].data) if refs else ""
        size = resolve_nai_prompt_size(size_request, self.config.image_nai_size, reference_aspect=reference_aspect)
        width, height = nai_size_dimensions(size)
        aspect, resolution = f"{width}:{height}", size
        selected_artist, artist = "", ""
        if artist_name:
            selected_artist, artist = manager.find_artist(artist_name)
        elif enabled_selector:
            selected_artists, artist = manager.enabled_artists()
            selected_artist = "、".join(selected_artists)
            if not selected_artist:
                yield reply_result(self, event, "尚未启用 NAI 画师串，请先在预设管理中启用，或在指令中直接指定画师串名称。")
                return
        if (artist_name or enabled_selector) and not prompt and not refs:
            yield reply_result(self, event, f"NAI 画师串：{selected_artist}\n{artist}")
            return
        targets = select_nai_targets(self.config.get_enabled_image_targets(), v5_only=v5_only)
        if not targets:
            model_label = "NAI5" if v5_only else "NAI4 / NAI5"
            yield reply_result(self, event, f"没有已启用的 {model_label} 模型，请在渠道中启用对应模型，无需加入模型优先级。")
            return
        if not prompt and not refs:
            yield reply_result(self, event, f"请输入提示词或附带参考图，例如：/{command} 1girl, cherry blossoms；使用已启用画师串：/{command} 画师串 提示词。")
            return
        quality = str(manager.settings.get("quality_prompt") or "")
        preview_prompt = compose_nai_prompt(prompt, artist, quality)
        # Content is resolved once here; shared translation/image-to-text must
        # not rewrite artist weights or process the same references again.
        targets = [replace(target, extra={
            **target.extra, "prompt_en_enabled": False, "image_to_text_enabled": False,
        }) for target in targets]
        source = "command-nai5" if v5_only else "command-nai"

        async def runner(task_id):
            user_prompt = prompt
            translation = {"enabled": False, "applied": False, "scope": "nai_user_tags"}
            record_context = {"task_id": task_id, "requested_count": requested_count, "nai_size": size}
            if seed is not None:
                record_context["seed"] = seed
            if refs:
                self._set_generation_stage(record_context, "image_to_text", "反推 NAI 参考图并合并修改")
                user_prompt, reference_meta = await resolve_reference_prompt(
                    self._call_text_llm, event, refs, prompt,
                )
                record_context.update({
                    "raw_reference_image_count": len(refs), "nai_reference": reference_meta,
                })
            elif novelai_model_family(targets[0].model) != "nai5" and re.search(r"[\u3400-\u9fff]", prompt):
                template = str(manager.settings.get("translation_template") or "")
                if template:
                    try:
                        translated = await self._call_text_llm(
                            event, template.replace("{prompt}", prompt), timeout=45, use_persona=False,
                        )
                        translated = parse_prompt_en_response(translated)
                    except Exception:
                        logger.warning("[SelfieImage/NAI] tag translation failed; using original description")
                        translated = ""
                    translation.update({"enabled": True, "applied": bool(translated)})
                    if translated:
                        user_prompt = translated
            final_prompt = compose_nai_prompt(user_prompt, artist, quality)
            if refs:
                setter = getattr(self, "_set_web_image_task", None)
                if callable(setter):
                    setter(task_id, final_prompt=final_prompt, nai_reference=reference_meta)

            async def run_one(_index):
                return await self._run_image_generation(
                    final_prompt, aspect, resolution, [],
                    targets=targets, source=source,
                    audit_user_id=event_user_id(event), event=event,
                    original_prompt=message, prompt_en_meta=translation,
                    record_context=record_context,
                )

            return await self._run_counted_generation_shots(
                task_id=task_id, event=event, total=requested_count,
                fail_label="NAI 生图失败", run_one=run_one, log_prefix="nai batch",
            )

        if simple_mode_enabled_for_event(getattr(self, "config", None), event):
            progress = await self._build_contextual_progress_text(event, "image", prompt, requested_count)
        else:
            progress = f"NAI 正在生成 {requested_count} 张图片，模型：{targets[0].model}"
            if refs:
                progress = f"NAI 正在反推参考图并准备生成 {requested_count} 张图片，模型：{targets[0].model}"
            if selected_artist:
                progress += f"，画师串：{selected_artist}"
            if seed is not None:
                progress += f"，种子：{seed}"
            progress += "。"

        self.start_command_image_task(
            event, source=source,
            summary={
                "original_prompt": message, "final_prompt": preview_prompt,
                "user_prompt": prompt,
                "aspect_ratio": aspect, "resolution": resolution, "nai_size": size,
                "requested_count": requested_count, "reference_image_count": len(refs),
                "nai_artist": selected_artist, "models": [target.label for target in targets],
                **({"seed": seed} if seed is not None else {}),
            },
            runner=runner,
        )
        if progress:
            yield reply_result(self, event, progress)


def _nai_allows_reference_images(event, prompt: str) -> bool:
    """Decide whether NAI should collect reference images for this request."""
    from ..features.reference_collector import extract_structured_image_sources

    # If user supplied a non-empty text prompt, only use reference images when
    # there are actual attached/quoted images or explicit visual-reference words.
    text = str(prompt or "").strip()
    if not text:
        return True
    try:
        buckets = extract_structured_image_sources(event, include_at_avatar=False)
    except Exception:
        buckets = {}
    if buckets.get("message") or buckets.get("quote"):
        return True
    if text and re.search(
        r"(?:参考(?:图|上一|刚才|这张)|上一张|刚才那张|这张图|这张图里|原图|底图|头像|立绘参考|画风参考|参考画风)",
        text, re.I,
    ):
        return True
    # Explicit non-bot @ mention in the current message (not inside quote body)
    # can still supply an avatar reference when requested.
    try:
        from ..core.utils import extract_command_mention_ids, event_user_id
        ids = extract_command_mention_ids(event) or set()
        sender = str(event_user_id(event) or "")
        ids = {str(i) for i in ids if str(i) and str(i) != "all" and str(i) != sender}
        if ids:
            return True
    except Exception:
        pass
    return False
