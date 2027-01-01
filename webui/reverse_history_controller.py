"""Admin-authenticated Web controller for reverse prompt history (P3-B)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

from ..core.utils import redact_sensitive_data
from ..generation.reverse_history import (
    get_reverse_history_for_web,
    plan_reverse_rederive,
    record_reverse_history,
)
from .services import WebContractError, query_value


class ReverseHistoryController:
    """Own list and rederive operations shared by Flask and embedded Dashboard adapters."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    def list_items(self, query: Any) -> dict[str, Any]:
        return get_reverse_history_for_web(self.plugin, query)

    async def rederive(self, history_id: str) -> dict[str, Any]:
        plugin = self.plugin
        try:
            plan = await asyncio.to_thread(plan_reverse_rederive, plugin, history_id, is_admin=True)
        except ValueError as exc:
            raise WebContractError(str(exc), 400) from exc

        started = time.monotonic()
        requirements = str(plan.get("requirements") or "")
        raw_source = str(plan.get("source_text") or "")
        details: Any = None
        model_label = str(getattr(plugin.config, "image_reverse_prompt_model", "") or "")
        meta_used = False

        try:
            if plan.get("text_only"):
                if not model_label:
                    raise WebContractError("尚未配置识图/辅助模型，请先在辅助功能中选择模型后再重新整理文字", 400)
                from ..generation.reverse_prompt import (
                    anima_text_prompt_instruction,
                    parse_anima_prompt_response,
                    parse_reverse_prompt_response,
                    text_prompt_instruction,
                )
                instruct = (
                    anima_text_prompt_instruction(raw_source, requirements=requirements)
                    if plan.get("anima") else text_prompt_instruction(raw_source, nai=bool(plan.get("nai")), requirements=requirements)
                )
                raw = await plugin._call_auxiliary_model(
                    model_label, instruct, event=None, timeout=90, allow_provider_fallback=False,
                )
                details = parse_anima_prompt_response(raw) if plan.get("anima") else parse_reverse_prompt_response(raw, nai=bool(plan.get("nai")))
            else:
                image_bytes = plan.get("image") or b""
                if not image_bytes:
                    raise WebContractError("原缓存图片已失效，请重新发送图片", 400)
                if plan.get("anima"):
                    if not model_label:
                        raise WebContractError("尚未配置识图模型，请先在辅助功能中选择后再重反推", 400)
                    from ..core.utils import prepare_vision_image_data
                    from ..generation.reverse_prompt import anima_reverse_prompt_instruction, parse_anima_prompt_response
                    instruct = anima_reverse_prompt_instruction(requirements=requirements)
                    raw = await plugin._call_auxiliary_model(
                        model_label, instruct, event=None, images=[prepare_vision_image_data(image_bytes)],
                        timeout=90, allow_provider_fallback=False,
                    )
                    details = parse_anima_prompt_response(raw)
                elif plan.get("nai"):
                    from ..core.providers import ImageReference
                    from ..generation.reverse_prompt import read_nai_prompt_from_references
                    image_out, metadata = await asyncio.to_thread(
                        read_nai_prompt_from_references, [ImageReference(data=image_bytes, mime_type="image/png")],
                    )
                    if metadata and not requirements:
                        details = metadata
                        meta_used = True
                    else:
                        if metadata:
                            image_bytes = image_out or image_bytes
                        if not model_label:
                            raise WebContractError("尚未配置识图模型，请先在辅助功能中选择后再重反推", 400)
                        from ..core.utils import prepare_vision_image_data
                        from ..generation.reverse_prompt import parse_reverse_prompt_response, reverse_prompt_instruction
                        instruct = reverse_prompt_instruction(nai=True, requirements=requirements)
                        raw = await plugin._call_auxiliary_model(
                            model_label, instruct, event=None, images=[prepare_vision_image_data(image_bytes)],
                            timeout=90, allow_provider_fallback=False,
                        )
                        details = parse_reverse_prompt_response(raw, nai=True)
                else:
                    if not model_label:
                        raise WebContractError("尚未配置识图模型，请先在辅助功能中选择后再重反推", 400)
                    from ..core.utils import prepare_vision_image_data
                    from ..generation.reverse_prompt import parse_reverse_prompt_response, reverse_prompt_instruction
                    instruct = reverse_prompt_instruction(requirements=requirements)
                    raw = await plugin._call_auxiliary_model(
                        model_label, instruct, event=None, images=[prepare_vision_image_data(image_bytes)],
                        timeout=90, allow_provider_fallback=False,
                    )
                    details = parse_reverse_prompt_response(raw)
        except WebContractError:
            raise
        except Exception as exc:
            raise WebContractError(f"重新反推失败：{redact_sensitive_data(str(exc))[:200]}", 400) from exc

        if isinstance(details, str):
            prompt_text = details
            details_map: Mapping[str, Any] = {"prompt": prompt_text}
        elif isinstance(details, Mapping):
            details_map = details
            prompt_text = str(details.get("prompt") or "")
        else:
            raise WebContractError("模型没有返回可识别的反推提示词", 400)
        if not prompt_text:
            raise WebContractError("模型没有返回可识别的反推提示词", 400)

        previous = plan.get("previous_record") if isinstance(plan.get("previous_record"), Mapping) else {}
        item = await asyncio.to_thread(
            record_reverse_history,
            plugin,
            None,
            parsed_result=details_map,
            model=model_label,
            elapsed_seconds=time.monotonic() - started,
            source_type=str(plan.get("source_type") or previous.get("source_type") or ""),
            image_paths=list(plan.get("image_paths") or previous.get("image_paths") or []),
            image_code=str(previous.get("image_code") or ""),
            raw_request_text=str(plan.get("raw_request_text") or ""),
            meta={
                "source_text": raw_source,
                "format": plan.get("format") or previous.get("format") or "plain",
                "prompt_source": "metadata" if meta_used else str(details_map.get("prompt_source") or ""),
                "metadata_source": details_map.get("metadata_source") or "",
            },
        )
        return {"record": item, "item": item, "history_id": item.get("id"), "message": "重新反推完成"}

    @staticmethod
    def query_from_args(args: Any) -> dict[str, str]:
        return {name: query_value(args, name, "") for name in ("page", "page_size", "keyword", "source_type", "format")}
