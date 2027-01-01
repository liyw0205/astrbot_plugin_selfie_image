"""Command parsing and task orchestration for selfie generation workflows."""

from __future__ import annotations

import re
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Tuple

from ..cos.cos_looks import (
    COS_MULTI_PERSON_GUIDANCE,
    cos_script_requests_multi_person,
    find_cos_look_prompts,
    cos_query_has_series_constraint,
    format_cos_look_list,
    format_cos_look_prompt_page,
    match_cos_look_sets,
    parse_cos_look_list_request,
    parse_cos_look_prompt_request,
)
from ..cos.leg_focus import LegFocusDataError
from ..core.providers import ImageReference
from .task_service import start_command_task_async
from ..core.utils import extract_command_message, extract_image_sources_from_event
from ..features.access_policy import simple_mode_enabled_for_event
from ..features.qq_markdown import reply_result
from ..features.reference_collector import (
    CosReferenceSelection,
    select_cos_references,
    select_group_references,
    select_wardrobe_selfie_references,
)
from ..studio.studio import prompt_preset_group
from ..prompts.group_prompt_pool import (
    group_composition_aspect_ratio, has_group_composition_contract,
)
from .image_prompt_service import CosPresetConflict, ImagePromptService
from ..prompts.command_parser import ParsedImageCommand


class SelfieWorkflowService:
    """Own shared selfie command orchestration while plugin hooks stay stable."""

    def __init__(
        self,
        plugin: Any,
        command_message_parser: Optional[Callable[..., str]] = None,
        image_source_extractor: Optional[Callable[..., List[str]]] = None,
    ) -> None:
        self.plugin = plugin
        self.extract_command_message = command_message_parser or extract_command_message
        self.extract_image_sources = image_source_extractor or extract_image_sources_from_event

    def is_cos_action(self, action: str) -> bool:
        return self.plugin.persona.analyze_selfie_intent(str(action or "")).is_cos_look

    def select_group_references(
        self, message_refs: List[ImageReference]
    ) -> CosReferenceSelection:
        plugin = self.plugin
        return select_group_references(
            plugin._persona_identity_reference(allow_logo=False),
            message_refs,
        )

    def select_cos_references(
        self, action: str, message_refs: List[ImageReference]
    ) -> CosReferenceSelection:
        plugin = self.plugin
        persona_ref = plugin._persona_identity_reference(allow_logo=False)
        return select_cos_references(
            persona_ref,
            message_refs,
            action=action,
        )

    def select_selfie_references(
        self, action: str, message_refs: List[ImageReference]
    ) -> Optional[CosReferenceSelection]:
        plugin = self.plugin
        intent = plugin.persona.analyze_selfie_intent(str(action or ""))
        compact = "".join(str(action or "").split()).lower()
        look_cos = bool(intent.is_cos_look and "看看cos" in compact)
        if not look_cos and not intent.is_legs_only and not intent.is_group_photo:
            if intent.is_cos_look:
                return plugin._select_cos_references(action, message_refs)
            if message_refs or intent.change_clothes:
                return None
            wardrobe_item = plugin.persona.current_wardrobe_item()
            wardrobe_ref = plugin.persona.current_wardrobe_reference()
            if wardrobe_item and wardrobe_ref:
                return select_wardrobe_selfie_references(
                    plugin._persona_identity_reference(allow_logo=True),
                    wardrobe_ref,
                    wardrobe_item_id=wardrobe_item.id,
                    wardrobe_item_name=wardrobe_item.name,
                )
            return None

        is_cos = bool(intent.is_cos_look)
        return select_cos_references(
            plugin._persona_identity_reference(allow_logo=not is_cos),
            message_refs,
            action=action,
            prefer_message_identity=True,
        )

    def selfie_reference_images(
        self,
        action: str,
        message_refs: List[ImageReference],
        selection: Optional[CosReferenceSelection] = None,
    ) -> List[ImageReference]:
        plugin = self.plugin
        if selection is not None:
            return list(selection.refs)
        identity = plugin._persona_identity_reference(allow_logo=not plugin._is_cos_action(action))
        refs = ([identity] if identity else []) + list(message_refs)
        persona = getattr(plugin, "persona", None)
        intent = persona.analyze_selfie_intent(action) if persona is not None else None
        if (
            not message_refs and persona is not None and intent is not None
            and not intent.is_cos_look and not intent.is_legs_only and not intent.is_group_photo
            and not intent.change_clothes
        ):
            wardrobe_ref = persona.current_wardrobe_reference()
            if wardrobe_ref is not None:
                refs.append(wardrobe_ref)
        return refs

    def _safe_count(self, value: Any) -> int:
        try:
            return self.plugin._normalize_count(value)
        except Exception:
            try:
                return max(1, min(100, int(value)))
            except Exception:
                return 1

    def _prepare_selfie_raw_message(
        self,
        event: Any,
        command_names: Any,
        fallback_args: str,
        auto_request: Any,
        parsed_command: Optional[ParsedImageCommand],
        *,
        allow_attached: bool = False,
    ) -> Tuple[str, int, Optional[ParsedImageCommand]]:
        """Return (raw_extra, requested_count, parsed_command) for selfie entries.

        Count/model controls come from current-turn input only (either inline
        via ``parsed_command`` or a plain ``auto_request`` string).  Quoted or
        forwarded ``material_prompt`` is used as the prompt body when the user
        supplied only controls, never parsed for counts.
        """
        plugin = self.plugin
        from ..prompts.command_parser import extract_model_option, build_parsed_image_command
        from dataclasses import replace as _dc_replace

        if isinstance(auto_request, ParsedImageCommand):
            if parsed_command is None:
                parsed_command = auto_request
            auto_request = None
        if auto_request is None and parsed_command is None:
            parsed_command = ImagePromptService(plugin).cached_image_command(
                event, command_names, fallback_args, allow_attached=allow_attached,
            )
        if parsed_command is not None and auto_request is None:
            material = parsed_command.material_prompt
            body = parsed_command.inline_prompt
            from ..prompts.command_parser import inline_typed_prose, apply_inline_options_to_material
            inline_prompt_str = lambda pc: pc.inline_prompt if pc else ''
            prompt_text = (
                apply_inline_options_to_material(
                    body,
                    re.sub(r"(?<!\S)-c(?:\s*[=:]\s*|\s+)[0-9０-９]{1,3}(?:张|次|幅)?(?=\s|$)", " ", material),
                )
                if material and not inline_typed_prose(body)
                else parsed_command.prompt
            )
            if not material and self.extract_command_message is not extract_command_message:
                # Keep patched ``extract_command_message`` hooks working when
                # no structured quote text was available on ``event``.
                fallback_text = self.extract_command_message(
                    event, command_names, fallback_args, include_quote_text=True,
                )
                from ..prompts.command_parser import parse_inline_image_controls
                fb_body, _, _, _ = parse_inline_image_controls(fallback_text, 100)
                if fb_body and not inline_typed_prose(body):
                    prompt_text = fb_body
                elif fb_body and prompt_text and fb_body not in prompt_text:
                    prompt_text = f"{prompt_text} {fb_body}".strip()
            elif not prompt_text.strip() and material:
                prompt_text = material
            # COS list/page commands (``全部 2``) use their trailing digit as
            # a page selector, which ``look_cos`` handles before generation.
            return prompt_text, self._safe_count(parsed_command.requested_count), _dc_replace(
                parsed_command, prompt=prompt_text,
            )
        raw_message = str(auto_request or self.extract_command_message(
            event, command_names, fallback_args, include_quote_text=True
        ) or "").strip()
        flags = {"allow_attached": True} if allow_attached else {"allow_trailing": True}
        raw_extra, requested_count = plugin._extract_command_count(raw_message, **flags)
        raw_extra, model_req = extract_model_option(raw_extra)
        synthetic = _dc_replace(
            parsed_command or ParsedImageCommand(),
            inline_prompt=raw_extra,
            prompt=raw_extra,
            requested_count=requested_count,
            model_request=model_req or (parsed_command.model_request if parsed_command else ""),
            count_source="explicit_option" if "-c" in raw_message.lower() else (parsed_command.count_source if parsed_command else "legacy_count"),
            prompt_source=parsed_command.prompt_source if parsed_command else "inline",
        )
        return raw_extra, requested_count, synthetic

    def _resolve_action_options(
        self,
        event: Any,
        command_name: Any,
        fallback: str,
        message: str,
        source: str,
        preset_aspect: str,
        preset_resolution: str,
        preset_name: str,
        rebuild_extra_request: str,
    ) -> Tuple[str, str, str]:
        plugin = self.plugin
        if source == "command-look-cos":
            action, _, resolution = plugin._parse_prompt_options(message, preset_aspect, preset_resolution)
            _, aspect, resolution = plugin._parse_prompt_options(
                rebuild_extra_request, preset_aspect, resolution,
            )
            raw_request = self.extract_command_message(event, command_name, include_quote_text=True)
            _, aspect, resolution = plugin._parse_prompt_options(raw_request, aspect, resolution)
        elif any(str(value or "").strip() for value in (preset_name, preset_aspect, preset_resolution)):
            default_aspect = str(plugin.config.image_default_aspect_ratio or "9:16").strip() or "9:16"
            default_resolution = str(plugin.config.image_default_resolution or "自动").strip() or "自动"
            action, aspect, resolution = plugin._parse_prompt_options(
                message,
                str(preset_aspect or "").strip() or default_aspect,
                str(preset_resolution or "").strip() or default_resolution,
            )
            if preset_aspect and preset_aspect != default_aspect:
                aspect = preset_aspect
            raw_request = self.extract_command_message(event, command_name, fallback, include_quote_text=True)
            _, aspect, resolution = plugin._parse_prompt_options(raw_request, aspect, resolution)
        else:
            action, aspect, resolution, _, _ = plugin._resolve_image_preset(message)
        if source == "command-group-selfie" and has_group_composition_contract(action):
            # Empty means each shot follows its selected composition. Do not
            # mistake the global selfie default for an explicit user choice.
            raw_request = self.extract_command_message(event, command_name, fallback, include_quote_text=True)
            aspect = ImagePromptService(plugin).group_aspect_ratio(
                raw_request, message, preset_name=preset_name,
            )
        return action, aspect, resolution

    async def handle_command(
        self,
        event: Any,
        command_name: Any,
        fallback: str,
        default_action: str,
        default_action_with_refs: str,
        progress_label: str,
        source: str,
        fail_label: str,
        message_override: str = "",
        include_at_avatar: bool = True,
        allow_context_fallback: bool = True,
        requested_count_override: int = 0,
        preset_aspect: str = "",
        preset_resolution: str = "",
        preset_name: str = "",
        rebuild_extra_request: str = "",
        rebuild_match_query: str = "",
        rebuild_special_preset_variants: Optional[List[str]] = None,
        suppress_cos_pose: bool = False,
        filter_at_avatars: bool = True,
        raw_original_prompt: Optional[str] = None,
        message_refs_override: Optional[List[ImageReference]] = None,
        parsed_command: Optional[ParsedImageCommand] = None,
    ) -> AsyncGenerator[Any, None]:
        plugin = self.plugin
        plugin._claim_media_command_event(event)
        if parsed_command is None and not message_override and self.extract_command_message is extract_command_message:
            parsed_command = ImagePromptService(plugin).cached_image_command(
                event, command_name, fallback,
                allow_attached=any(str(n).lower() == "看看cos" for n in ((command_name,) if isinstance(command_name, str) else command_name)),
            )
        if message_override:
            message = message_override.strip()
        elif parsed_command is not None:
            message = parsed_command.prompt
        else:
            message = self.extract_command_message(event, command_name, fallback, include_quote_text=True)
        if requested_count_override > 0:
            requested_count = plugin._normalize_count(requested_count_override)
        elif parsed_command is not None:
            requested_count = self._safe_count(parsed_command.requested_count)
        else:
            message, requested_count = plugin._extract_command_count(message)
        model_request = str(parsed_command.model_request or "").strip() if parsed_command is not None else ""

        model_error = plugin._command_model_error(event, model_request) if model_request else ""
        error = model_error or plugin._quota_error_message(event, requested_count) or plugin._rate_limit_error_message(event)
        if error:
            yield reply_result(plugin, event, error)
            return

        action, aspect, resolution = self._resolve_action_options(
            event,
            command_name,
            fallback,
            message,
            source,
            preset_aspect,
            preset_resolution,
            preset_name,
            rebuild_extra_request,
        )
        reference_options = {
            "include_at_avatar": include_at_avatar,
            "filter_at_avatars": filter_at_avatars,
            "context_hint": action,
            "allow_context_fallback": allow_context_fallback,
        }
        if message_refs_override is not None:
            extra_refs = list(message_refs_override)
        elif progress_label == "合影":
            extra_refs, source_count, _ = await plugin._event_reference_images_with_stats(
                event, **reference_options,
            )
            if source_count and not extra_refs:
                yield reply_result(plugin, event, plugin._reference_failure_message(event))
                return
        else:
            extra_refs = await plugin._event_reference_images(event, **reference_options)
        if not action:
            action = default_action_with_refs if extra_refs else default_action
        cos_selection = plugin._select_selfie_references(action, extra_refs)
        group_selection = (
            plugin._select_group_references(extra_refs)
            if progress_label == "合影" and not plugin._is_cos_action(action)
            else None
        )
        selection = group_selection or cos_selection
        hints: List[str] = []
        mode_getter = getattr(plugin.persona, "get_identity_mode", None)
        persona_mode = callable(mode_getter) and mode_getter() == "persona"
        if not plugin.persona.has_reference_image() and not persona_mode:
            if bool(getattr(plugin.config, "image_use_logo_when_no_persona", True)):
                hints.append("当前还没有设置 AI 形象参考图，将用插件 logo 作为形象回退；关闭「无形象图用 logo」后改为仅按人设生成。")
            else:
                hints.append("当前还没有设置 AI 形象参考图，会按人设与今日设定生成主角。")
        if progress_label == "合影" and not extra_refs:
            hints.append("没有读取到合影对象参考图，会按文字要求生成同框对象。")
        progress = await plugin._build_contextual_progress_text(event, "selfie", action, requested_count)
        simple_mode = simple_mode_enabled_for_event(getattr(plugin, "config", None), event)
        if hints and not simple_mode:
            progress += "\n" + "\n".join(hints)
        queue_notified = plugin._image_batch_queue_expected(requested_count)
        if queue_notified and not simple_mode:
            progress = "当前生图并发已满，本次先排队，空出槽位后继续。\n" + progress

        async def runner(task_id: str) -> Dict[str, Any]:
            return await plugin._background_selfie_batches(
                task_id,
                event,
                action,
                extra_refs,
                source,
                requested_count,
                aspect,
                resolution,
                fail_label,
                queue_notified=queue_notified,
                rebuild_extra_request=rebuild_extra_request,
                rebuild_match_query=rebuild_match_query,
                rebuild_special_preset_variants=rebuild_special_preset_variants,
                suppress_cos_pose=suppress_cos_pose,
                cos_selection=selection,
                reference_selection=selection.summary() if selection else None,
                model_request=model_request,
            )

        await start_command_task_async(plugin,
            event,
            source=source,
            summary={
                "original_prompt": action,
                "user_prompt": raw_original_prompt if raw_original_prompt is not None else self.extract_command_message(
                    event, command_name, include_quote_text=True,
                ),
                "aspect_ratio": aspect or (
                    group_composition_aspect_ratio(action)
                    if has_group_composition_contract(action) else ""
                ),
                "resolution": resolution,
                "requested_count": requested_count,
                "kind": progress_label,
                "reference_image_count": len(extra_refs),
                "use_selfie_reference": True,
                "special_preset_variants": rebuild_special_preset_variants,
                "preset_name": str(preset_name or "").strip(),
                "count_source": parsed_command.count_source if parsed_command is not None else "",
                "prompt_source": parsed_command.prompt_source if parsed_command is not None else "",
            },
            runner=runner,
            reference_images=plugin._selfie_reference_images(action, extra_refs, selection),
        )
        if progress:
            yield reply_result(plugin, event, progress)

    async def selfie(self, event: Any, *fallback_parts: str, auto_request: Any = None, parsed_command: Optional[ParsedImageCommand] = None) -> AsyncGenerator[Any, None]:
        """Prepare and dispatch the /自拍 command without changing its plugin hook."""
        plugin = self.plugin
        fallback_args = " ".join(item for item in fallback_parts if item).strip()
        raw_extra, requested_count, parsed_command = self._prepare_selfie_raw_message(
            event, ("自拍", "看看"), fallback_args, auto_request, parsed_command,
        )
        special_variants, preset_aspect, preset_resolution, preset_name = (
            plugin._expand_dynamic_preset_variants(raw_extra, requested_count)
        )
        if special_variants:
            expanded_extra = special_variants[0]
        else:
            expanded_extra, preset_aspect, preset_resolution, preset_name = plugin._expand_user_text_with_preset(raw_extra)
        has_refs = bool(self.extract_image_sources(event, include_at_avatar=True))
        await plugin._ensure_daily_selfie_schedule(expanded_extra or "自拍", has_refs)
        base_action = plugin._build_selfie_request_action(expanded_extra, has_refs)
        async for item in plugin._handle_selfie_command(
            event=event,
            command_name=("画", "生图") if auto_request is not None else ("自拍", "看看"),
            fallback=base_action,
            default_action=plugin._build_selfie_request_action("", False),
            default_action_with_refs=plugin._build_selfie_request_action("", True),
            progress_label="自拍",
            source="command-selfie",
            fail_label=plugin._natural_fail_fallback("selfie"),
            message_override=base_action,
            requested_count_override=requested_count,
            preset_aspect=preset_aspect,
            preset_resolution=preset_resolution,
            preset_name=preset_name,
            rebuild_extra_request=expanded_extra,
            rebuild_special_preset_variants=special_variants,
            raw_original_prompt=raw_extra,
            **({"parsed_command": parsed_command} if parsed_command is not None else {}),
        ):
            yield item

    async def look_legs(self, event: Any, *fallback_parts: str, auto_request: Any = None, parsed_command: Optional[ParsedImageCommand] = None) -> AsyncGenerator[Any, None]:
        """Parse the leg-focus command before using the shared selfie handler."""
        plugin = self.plugin
        fallback_args = " ".join(item for item in fallback_parts if item).strip()
        raw_extra, requested_count, parsed_command = self._prepare_selfie_raw_message(
            event, "看看腿", fallback_args, auto_request, parsed_command,
        )
        special_variants, preset_aspect, preset_resolution, preset_name = (
            plugin._expand_dynamic_preset_variants(raw_extra, requested_count)
        )
        if special_variants:
            expanded_extra = special_variants[0]
        else:
            expanded_extra, preset_aspect, preset_resolution, preset_name = plugin._expand_user_text_with_preset(raw_extra)
        has_refs = bool(self.extract_image_sources(event, include_at_avatar=True))
        try:
            fallback = plugin._build_leg_focus_action(expanded_extra, has_refs)
        except LegFocusDataError as exc:
            yield reply_result(plugin, event, str(exc))
            return
        async for item in plugin._handle_selfie_command(
            event=event,
            command_name=("画", "生图") if auto_request is not None else "看看腿",
            fallback=fallback,
            default_action=plugin._build_leg_focus_action("", False),
            default_action_with_refs=plugin._build_leg_focus_action("", True),
            progress_label="自拍",
            source="command-look-legs",
            fail_label=plugin._natural_fail_fallback("legs"),
            message_override=fallback,
            requested_count_override=requested_count,
            preset_aspect=preset_aspect,
            preset_resolution=preset_resolution,
            preset_name=preset_name,
            rebuild_extra_request=expanded_extra,
            rebuild_special_preset_variants=special_variants,
            raw_original_prompt=raw_extra,
            **({"parsed_command": parsed_command} if parsed_command is not None else {}),
        ):
            yield item

    async def look_cos(self, event: Any, *fallback_parts: str, auto_request: Any = None, parsed_command: Optional[ParsedImageCommand] = None) -> AsyncGenerator[Any, None]:
        """Resolve COS set constraints and dynamic presets before dispatch."""
        plugin = self.plugin
        from ..core import prompt_pack
        try:
            prompt_pack.require_or_start(getattr(plugin, "data_dir", ""), "cos")
            from ..cos.cos_looks_loader import ensure_catalog
            ensure_catalog(getattr(plugin, "data_dir", ""))
        except (prompt_pack.PromptPackError, OSError) as exc:
            yield reply_result(plugin, event, str(exc))
            return
        fallback_args = " ".join(item for item in fallback_parts if item).strip()
        if isinstance(auto_request, ParsedImageCommand):
            raw_message = auto_request.inline_prompt or auto_request.prompt
        elif auto_request is not None:
            raw_message = str(auto_request or "").strip()
        else:
            raw_message = self.extract_command_message(
                event, ("看看COS", "看看cos"), fallback_args, include_quote_text=True,
            )
        list_page = parse_cos_look_list_request(raw_message)
        if list_page is not None:
            yield reply_result(plugin, event, format_cos_look_list(page=list_page))
            return
        prompt_request = parse_cos_look_prompt_request(raw_message)
        if prompt_request is not None:
            page, query = prompt_request
            if query:
                matches = find_cos_look_prompts(query)
                if len(matches) != 1:
                    yield reply_result(
                        plugin,
                        event,
                        "未找到唯一匹配的 COS 套装，请先用 /看看COS 全部 浏览并点击准确名称。",
                    )
                    return
                item = matches[0]
                header = f"COS 提示词：{item.get('title') or item.get('id') or query}"
            else:
                header, item = format_cos_look_prompt_page(page or 1)
                if item:
                    header += f"\n套装：{item.get('title') or '未命名套装'}"
            yield reply_result(plugin, event, header)
            if item.get("prompt"):
                yield reply_result(plugin, event, str(item["prompt"]), code_block=True)
            return
        raw_extra, requested_count, parsed_command = self._prepare_selfie_raw_message(
            event, ("看看COS", "看看cos"), fallback_args, auto_request, parsed_command,
            allow_attached=True,
        )
        if cos_query_has_series_constraint(raw_extra) and not match_cos_look_sets(raw_extra):
            yield reply_result(plugin, event, "未找到匹配的 COS 作品系列或套装，请检查作品名称后重试。")
            return
        if cos_script_requests_multi_person(raw_extra):
            yield reply_result(plugin, event, COS_MULTI_PERSON_GUIDANCE)
            return
        try:
            special_preset_variants, preset_aspect, preset_resolution, preset_name = (
                plugin._expand_cos_special_preset_variants(raw_extra, requested_count)
            )
            if special_preset_variants:
                expanded_extra = special_preset_variants[0]
            else:
                expanded_extra, preset_aspect, preset_resolution, preset_name = (
                    plugin._expand_cos_user_text_with_preset(raw_extra)
                )
        except CosPresetConflict:
            yield reply_result(plugin, event, COS_MULTI_PERSON_GUIDANCE)
            return
        if any(cos_script_requests_multi_person(text) for text in special_preset_variants or [expanded_extra]):
            yield reply_result(plugin, event, COS_MULTI_PERSON_GUIDANCE)
            return
        has_refs = bool(self.extract_image_sources(event, include_at_avatar=True))
        suppress_cos_pose = (
            preset_name == "动作预设" or prompt_preset_group(preset_name) == "action"
        )
        fallback = plugin._build_cos_look_action(
            expanded_extra, has_refs, match_query=raw_extra,
            suppress_cos_pose=suppress_cos_pose,
        )
        async for item in plugin._handle_selfie_command(
            event=event,
            command_name=("画", "生图") if auto_request is not None else "看看COS",
            fallback=fallback,
            default_action=plugin._build_cos_look_action("", False),
            default_action_with_refs=plugin._build_cos_look_action("", True),
            progress_label="自拍",
            source="command-look-cos",
            fail_label=plugin._natural_fail_fallback("selfie"),
            message_override=fallback,
            allow_context_fallback=False,
            requested_count_override=requested_count,
            preset_aspect=preset_aspect,
            preset_resolution=preset_resolution,
            preset_name=preset_name,
            rebuild_extra_request=expanded_extra,
            rebuild_match_query=raw_extra,
            rebuild_special_preset_variants=special_preset_variants,
            suppress_cos_pose=suppress_cos_pose,
            raw_original_prompt=raw_extra,
            **({"parsed_command": parsed_command} if parsed_command is not None else {}),
        ):
            yield item

    async def look_you(self, event: Any, *fallback_parts: str, auto_request: Any = None, parsed_command: Optional[ParsedImageCommand] = None) -> AsyncGenerator[Any, None]:
        """Prepare the third-person selfie command before shared dispatch."""
        plugin = self.plugin
        fallback_args = " ".join(item for item in fallback_parts if item).strip()
        raw_extra, requested_count, parsed_command = self._prepare_selfie_raw_message(
            event, "看看你", fallback_args, auto_request, parsed_command,
        )
        special_variants, preset_aspect, preset_resolution, preset_name = (
            plugin._expand_dynamic_preset_variants(raw_extra, requested_count)
        )
        if special_variants:
            expanded_extra = special_variants[0]
        else:
            expanded_extra, preset_aspect, preset_resolution, preset_name = plugin._expand_user_text_with_preset(raw_extra)
        has_refs = bool(self.extract_image_sources(event, include_at_avatar=True))
        await plugin._ensure_daily_selfie_schedule(expanded_extra or "看看你", has_refs)
        fallback = plugin._build_third_person_look_action(expanded_extra, has_refs)
        async for item in plugin._handle_selfie_command(
            event=event,
            command_name=("画", "生图") if auto_request is not None else "看看你",
            fallback=fallback,
            default_action=plugin._build_third_person_look_action("", False),
            default_action_with_refs=plugin._build_third_person_look_action("", True),
            progress_label="自拍",
            source="command-look-you",
            fail_label=plugin._natural_fail_fallback("selfie"),
            message_override=fallback,
            requested_count_override=requested_count,
            preset_aspect=preset_aspect,
            preset_resolution=preset_resolution,
            preset_name=preset_name,
            rebuild_extra_request=expanded_extra,
            rebuild_special_preset_variants=special_variants,
            raw_original_prompt=raw_extra,
            **({"parsed_command": parsed_command} if parsed_command is not None else {}),
        ):
            yield item

    async def group_selfie(
        self, event: Any, *fallback_parts: str, auto_request: Any = None,
        auto_reference_images: Optional[List[ImageReference]] = None,
        parsed_command: Optional[ParsedImageCommand] = None,
    ) -> AsyncGenerator[Any, None]:
        """Prepare group-photo references and dispatch the shared selfie handler."""
        plugin = self.plugin
        fallback = " ".join(item for item in fallback_parts if item).strip()
        raw_message, requested_count, parsed_command = self._prepare_selfie_raw_message(
            event, ("合影", "合照"), fallback, auto_request, parsed_command,
        )
        special_variants, preset_aspect, preset_resolution, preset_name = (
            plugin._expand_dynamic_preset_variants(raw_message, requested_count)
        )
        if special_variants:
            expanded_message = special_variants[0]
        else:
            expanded_message, preset_aspect, preset_resolution, preset_name = plugin._expand_user_text_with_preset(raw_message)
        action = plugin._build_group_selfie_action(
            expanded_message,
            bool(auto_reference_images) or bool(self.extract_image_sources(event, include_at_avatar=True)),
        )
        async for item in plugin._handle_selfie_command(
            event=event,
            command_name=("画", "生图") if auto_request is not None else ("合影", "合照"),
            fallback=fallback,
            default_action=plugin._build_group_selfie_action("", False),
            default_action_with_refs=plugin._build_group_selfie_action("", True),
            progress_label="合影",
            source="command-group-selfie",
            fail_label=plugin._natural_fail_fallback("group"),
            message_override=action,
            include_at_avatar=True,
            filter_at_avatars=False,
            requested_count_override=requested_count,
            preset_aspect=preset_aspect,
            preset_resolution=preset_resolution,
            preset_name=preset_name,
            rebuild_extra_request=expanded_message,
            rebuild_special_preset_variants=special_variants,
            raw_original_prompt=raw_message,
            message_refs_override=auto_reference_images,
            **({"parsed_command": parsed_command} if parsed_command is not None else {}),
        ):
            yield item
