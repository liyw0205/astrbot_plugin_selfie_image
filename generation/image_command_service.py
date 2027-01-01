"""Command entry workflows for regular text-to-image and image-to-image requests."""

from __future__ import annotations

import re
from typing import Any, AsyncGenerator, Dict, List, Optional

from ..core.prompt_data import PromptDataError
from ..core.prompt_pack import PromptPackError
from ..core.utils import extract_command_message
from .forward_materials import fill_command_prompt_from_forward
from ..features.qq_markdown import reply_result
from ..prompts.command_parser import REFERENCE_ASPECT
from ..prompts.random_image_pool import (
    parse_random_request, random_prompt_metadata, sample_random_image_prompts,
)
from .auto_image_router import AutoImageRouter
from .task_service import start_command_task_async


class ImageCommandService:
    """Run image commands while leaving AstrBot registration on the plugin."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    async def random_image(self, event: Any, *fallback_parts: str) -> AsyncGenerator[Any, None]:
        """Draw distinct bundled prompts as text-to-image, regardless of their content."""
        plugin = self.plugin
        plugin._claim_media_command_event(event)
        fallback = " ".join(item for item in fallback_parts if item).strip()
        message = extract_command_message(event, "随机生图", fallback)
        try:
            from ..prompts import random_image_pool
            if not random_image_pool.data_path().is_dir():
                random_image_pool.ensure_available(getattr(plugin, "data_dir", ""))
            category_text, aspect, resolution = plugin._parse_prompt_options(message)
            category, count = parse_random_request(category_text, plugin.config.image_max_batch_count)
            error = plugin._quota_error_message(event, count) or plugin._rate_limit_error_message(event)
            if error:
                yield reply_result(plugin, event, error)
                return
            items = sample_random_image_prompts(category, count, getattr(plugin, "data_dir", ""))
        except (ValueError, PromptDataError, PromptPackError) as exc:
            yield reply_result(plugin, event, str(exc))
            return

        progress = await plugin._build_contextual_progress_text(event, "image", items[0].title, count)

        async def runner(task_id: str) -> Dict[str, Any]:
            async def run_one(index: int) -> Dict[str, Any]:
                item = items[index]
                # Do not parse or render a sampled prompt: its numbers, JSON,
                # placeholders and links belong to the original image prompt.
                return await plugin._draw_passthrough_once(
                    event, item.prompt, aspect, resolution, [], "command-random-image",
                    task_id=task_id, requested_count=count, original_prompt=item.prompt,
                )

            return await plugin._run_counted_generation_shots(
                task_id=task_id, event=event, total=count,
                fail_label=plugin._natural_fail_fallback("image"),
                run_one=run_one, log_prefix="random image batch",
            )

        await start_command_task_async(plugin,
            event,
            source="command-random-image",
            summary={
                "original_prompt": items[0].prompt,
                "raw_original_prompt": message,
                "aspect_ratio": aspect,
                "resolution": resolution,
                "requested_count": count,
                "generation_mode": "text2img",
                "reference_image_count": 0,
                "random_category": category,
                "random_prompt_items": [
                    {"id": item.id, "title": item.title, "category": item.category}
                    for item in items
                ],
            },
            runner=runner,
        )
        if progress:
            yield reply_result(plugin, event, progress)

    async def random_prompts(self, event: Any, *fallback_parts: str) -> AsyncGenerator[Any, None]:
        """Return titles, authors and full prompts without exposing internal IDs."""
        plugin = self.plugin
        plugin._claim_media_command_event(event)
        denied = plugin._permission_denied_message(event)
        if denied:
            yield reply_result(plugin, event, denied)
            return
        fallback = " ".join(item for item in fallback_parts if item).strip()
        message = extract_command_message(event, "随机提示词", fallback)
        try:
            from ..prompts import random_image_pool
            if not random_image_pool.data_path().is_dir():
                random_image_pool.ensure_available(getattr(plugin, "data_dir", ""))
            category, count = parse_random_request(message, 5)
            items = sample_random_image_prompts(category, count, getattr(plugin, "data_dir", ""))
        except (ValueError, PromptDataError, PromptPackError) as exc:
            yield reply_result(plugin, event, str(exc))
            return
        for index, item in enumerate(items, 1):
            yield reply_result(plugin, event, random_prompt_metadata(item, index, count), raw=True)
            yield reply_result(plugin, event, item.prompt, code_block=True)

    async def draw(self, event: Any, *fallback_parts: str) -> AsyncGenerator[Any, None]:
        """Run the flexible /画 command, including attached reference images."""
        plugin = self.plugin
        plugin._claim_media_command_event(event)
        fallback = " ".join(item for item in fallback_parts if item).strip()
        message = extract_command_message(event, ("画", "生图"), fallback, include_quote_text=True)
        message, forward_error = await fill_command_prompt_from_forward(event, message)
        if forward_error and not message:
            yield reply_result(plugin, event, f"暂时无法读取合并转发内容：{forward_error}")
            return
        full_request = message
        typed_inline = extract_command_message(event, ("画", "生图"), fallback, include_quote_text=False)
        # Quoted, merged or forwarded text is prompt data, not command syntax:
        # a leading ``4 adult anime women`` must never become the image count.
        message, requested_count = plugin._extract_command_count(
            message, allow_trailing=True,
            allow_legacy=bool(plugin._typed_prompt_body(typed_inline)),
        )
        message, model_request = plugin._extract_model_option(message)
        model_error = plugin._command_model_error(event, model_request)
        if model_error:
            yield reply_result(plugin, event, model_error)
            return
        original_prompt = message
        error = plugin._quota_error_message(event, requested_count) or plugin._rate_limit_error_message(event)
        if error:
            yield reply_result(plugin, event, error)
            return
        router = AutoImageRouter(plugin)
        route = await router.resolve(event, message)
        if route.is_selfie:
            workflow = plugin._get_selfie_workflow_service()
            method = getattr(workflow, {
                "selfie": "selfie", "group": "group_selfie", "cos": "look_cos",
                "legs": "look_legs", "look": "look_you",
            }[route.mode])
            request = re.sub(r"^(?:看看COS|看看腿|看看你|自拍|合影|合照)\s*", "", full_request, flags=re.I)
            workflow_options = {"auto_request": request}
            if route.use_sender_avatar:
                refs, ref_error = await router.references(event, original_prompt, route)
                if ref_error:
                    yield reply_result(plugin, event, ref_error)
                    return
                workflow_options["auto_reference_images"] = refs
            async for item in method(event, **workflow_options):
                yield item
            return
        message, template_values, template_randomize, _ = plugin._render_command_template(message)

        special_variants, preset_aspect, preset_resolution, preset_name = (
            plugin._expand_dynamic_preset_variants(message, requested_count)
        )
        if special_variants:
            prompt = special_variants[0]
            aspect = preset_aspect
            resolution = preset_resolution
        else:
            prompt, aspect, resolution, preset_name = plugin._expand_user_text_with_preset(message)
        render_payload = {"template_values": template_values, "template_randomize": template_randomize}
        rendered = plugin.render_creative_prompt(prompt, render_payload)
        prompt = str(rendered.get("prompt") or prompt).strip()
        rendered_special_variants: Optional[List[str]] = None
        if special_variants:
            rendered_special_variants = [prompt]
            for variant in special_variants[1:]:
                variant_rendered = plugin.render_creative_prompt(variant, render_payload)
                rendered_special_variants.append(
                    str(variant_rendered.get("prompt") or variant).strip()
                )

        refs, ref_error = await router.references(event, original_prompt, route)
        if ref_error:
            yield reply_result(plugin, event, ref_error)
            return
        if not prompt and refs:
            prompt = "根据参考图生成一张自然、清晰、符合原图语义的图片。"
        if not prompt:
            yield reply_result(plugin, event, "请输入提示词或附带参考图。")
            return
        prompt = router.reference_prompt(prompt, route, refs)
        if rendered_special_variants:
            rendered_special_variants = [router.reference_prompt(item, route, refs) for item in rendered_special_variants]

        progress = await plugin._build_contextual_progress_text(event, "image", prompt, requested_count)

        async def runner(task_id: str) -> Dict[str, Any]:
            return await plugin._background_draw_batches(
                task_id,
                event,
                prompt,
                aspect,
                resolution,
                refs,
                "command-draw",
                requested_count,
                passthrough=True,
                special_preset_variants=rendered_special_variants,
                original_prompt=original_prompt,
                model_request=model_request,
            )

        await start_command_task_async(plugin,
            event,
            source="command-draw",
            summary={
                "original_prompt": prompt,
                "raw_original_prompt": original_prompt,
                "aspect_ratio": aspect,
                "resolution": resolution,
                "requested_count": requested_count,
                "reference_image_count": len(refs),
                "special_preset_variants": rendered_special_variants,
                "template_values": template_values,
                "template_randomize": template_randomize,
                "template_unresolved": rendered.get("unresolved") or [],
                "preset_name": preset_name,
                "generation_mode": "img2img" if refs else "text2img",
                "routing_source": route.source,
                "use_sender_avatar": route.use_sender_avatar,
            },
            runner=runner,
            reference_images=refs,
        )
        if progress:
            yield reply_result(plugin, event, progress)

    async def raw_text_to_image(self, event: Any, *fallback_parts: str) -> AsyncGenerator[Any, None]:
        """Run /文生图 without adding persona or reference images."""
        plugin = self.plugin
        plugin._claim_media_command_event(event)
        fallback = " ".join(item for item in fallback_parts if item).strip()
        message = extract_command_message(event, "文生图", fallback, include_quote_text=True)
        message, forward_error = await fill_command_prompt_from_forward(event, message)
        if forward_error and not message:
            yield reply_result(plugin, event, f"暂时无法读取合并转发内容：{forward_error}")
            return
        typed_inline = extract_command_message(event, "文生图", fallback, include_quote_text=False)
        message, requested_count = plugin._extract_command_count(
            message, allow_trailing=True,
            allow_legacy=bool(plugin._typed_prompt_body(typed_inline)),
        )
        message, model_request = plugin._extract_model_option(message)
        model_error = plugin._command_model_error(event, model_request)
        if model_error:
            yield reply_result(plugin, event, model_error)
            return
        original_prompt = message
        message, template_values, template_randomize, _ = plugin._render_command_template(message)
        error = plugin._quota_error_message(event, requested_count) or plugin._rate_limit_error_message(event)
        if error:
            yield reply_result(plugin, event, error)
            return

        special_variants, preset_aspect, preset_resolution, preset_name = (
            plugin._expand_dynamic_preset_variants(message, requested_count)
        )
        if special_variants:
            prompt = special_variants[0]
            aspect = preset_aspect
            resolution = preset_resolution
        else:
            prompt, aspect, resolution, preset_name = plugin._expand_user_text_with_preset(message)
        render_payload = {"template_values": template_values, "template_randomize": template_randomize}
        rendered = plugin.render_creative_prompt(prompt, render_payload)
        prompt = str(rendered.get("prompt") or prompt).strip()
        rendered_special_variants: Optional[List[str]] = None
        if special_variants:
            rendered_special_variants = [prompt]
            for variant in special_variants[1:]:
                variant_rendered = plugin.render_creative_prompt(variant, render_payload)
                rendered_special_variants.append(
                    str(variant_rendered.get("prompt") or variant).strip()
                )
        if not prompt:
            yield reply_result(plugin, event, "请输入文生图提示词。")
            return

        progress = await plugin._build_contextual_progress_text(event, "image", prompt, requested_count)

        async def runner(task_id: str) -> Dict[str, Any]:
            return await plugin._background_draw_batches(
                task_id,
                event,
                prompt,
                aspect,
                resolution,
                [],
                "command-raw-text-to-image",
                requested_count,
                passthrough=True,
                special_preset_variants=rendered_special_variants,
                original_prompt=original_prompt,
                model_request=model_request,
            )

        await start_command_task_async(plugin,
            event,
            source="command-raw-text-to-image",
            summary={
                "original_prompt": prompt,
                "raw_original_prompt": original_prompt,
                "aspect_ratio": aspect,
                "resolution": resolution,
                "requested_count": requested_count,
                "template_values": template_values,
                "template_randomize": template_randomize,
                "template_unresolved": rendered.get("unresolved") or [],
                "preset_name": preset_name,
                "special_preset_variants": rendered_special_variants,
            },
            runner=runner,
        )
        if progress:
            yield reply_result(plugin, event, progress)

    async def raw_image_to_image(self, event: Any, *fallback_parts: str) -> AsyncGenerator[Any, None]:
        """Run /图生图 using required event or quoted reference images."""
        plugin = self.plugin
        plugin._claim_media_command_event(event)
        fallback = " ".join(item for item in fallback_parts if item).strip()
        message = extract_command_message(event, "图生图", fallback, include_quote_text=True)
        message, forward_error = await fill_command_prompt_from_forward(event, message)
        if forward_error and not message:
            yield reply_result(plugin, event, f"暂时无法读取合并转发内容：{forward_error}")
            return
        typed_inline = extract_command_message(event, "图生图", fallback, include_quote_text=False)
        message, requested_count = plugin._extract_command_count(
            message, allow_trailing=True,
            allow_legacy=bool(plugin._typed_prompt_body(typed_inline)),
        )
        message, model_request = plugin._extract_model_option(message)
        model_error = plugin._command_model_error(event, model_request)
        if model_error:
            yield reply_result(plugin, event, model_error)
            return
        original_prompt = message
        error = plugin._quota_error_message(event, requested_count) or plugin._rate_limit_error_message(event)
        if error:
            yield reply_result(plugin, event, error)
            return

        special_variants, preset_aspect, preset_resolution, preset_name = (
            plugin._expand_dynamic_preset_variants(message, requested_count)
        )
        if special_variants:
            prompt = special_variants[0]
            aspect = preset_aspect
            resolution = preset_resolution
        else:
            prompt, aspect, resolution, preset_name = plugin._expand_user_text_with_preset(message)
        refs, source_count, failed_count = await plugin._event_reference_images_with_stats(
            event,
            include_at_avatar=True,
            context_hint=prompt,
            allow_context_fallback=True,
        )
        if not refs:
            if source_count and failed_count:
                yield reply_result(plugin, event, plugin._reference_failure_message(event))
                return
            yield reply_result(plugin, event, "请附带、引用图片，或艾特要作为参考的对象。")
            return
        if not prompt and aspect == REFERENCE_ASPECT:
            prompt = "根据参考图生成图片。"
        if not prompt:
            yield reply_result(plugin, event, "请输入图生图提示词。")
            return

        progress = await plugin._build_contextual_progress_text(event, "image", prompt, requested_count)

        async def runner(task_id: str) -> Dict[str, Any]:
            return await plugin._background_draw_batches(
                task_id,
                event,
                prompt,
                aspect,
                resolution,
                refs,
                "command-raw-image-to-image",
                requested_count,
                passthrough=True,
                special_preset_variants=special_variants,
                original_prompt=original_prompt,
                model_request=model_request,
            )

        await start_command_task_async(plugin,
            event,
            source="command-raw-image-to-image",
            summary={
                "original_prompt": prompt,
                "raw_original_prompt": original_prompt,
                "aspect_ratio": aspect,
                "resolution": resolution,
                "requested_count": requested_count,
                "reference_image_count": len(refs),
                "special_preset_variants": special_variants,
                "preset_name": preset_name,
            },
            runner=runner,
            reference_images=refs,
        )
        if progress:
            yield reply_result(plugin, event, progress)
