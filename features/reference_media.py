"""Reference image collection and generated media delivery helpers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import threading
from contextlib import asynccontextmanager
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import aiohttp
from PIL import Image as PILImage

try:
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.message_components import Image
    from astrbot.api import logger
except ImportError:  # Compatibility with older AstrBot layouts
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.event.components import Image
    from astrbot.api.utils import logger

from ..core.providers import ImageReference
from ..generation.forward_materials import cached_forward_materials, forward_image_sources
from ..generation.preview_hidden import build_hidden_preview
from ..generation.resend_service import ImageResendService
from .access_policy import simple_mode_enabled_for_event
from .reference_collector import ReferenceCollector
from ..core.utils import (
    detect_mime_by_bytes,
    extract_event_text,
    event_user_id,
    event_group_id,
    image_validation_limits,
    redact_sensitive_text,
)


IMAGE_DELIVERY_PERSIST_BATCH_SIZE = 4
_OUTPUT_LONG_EDGE_TIERS = ((7680, "8k"), (3840, "4k"), (1920, "2k"), (1024, "1k"))


def _generated_image_info_text(file_path: str, record: Optional[dict]) -> str:
    """Read both the displayed resolution tier and dimensions from the returned image."""
    lines = []
    if record and record.get("image_code"):
        lines.append("生图编号：" + record["image_code"])
    try:
        with PILImage.open(file_path) as image:
            width, height = image.size
        long_edge = max(width, height)
        tier = next((label for minimum, label in _OUTPUT_LONG_EDGE_TIERS if long_edge >= minimum), "低于1k")
        lines.append(f"画质：{tier}")
        lines.append(f"size：{width}x{height}")
    except (OSError, ValueError, PILImage.DecompressionBombError):
        pass
    return "\n".join(lines)


class ImageDeliveryOutcome(int):
    """Count successful sends while retaining ambiguous transport outcomes."""

    def __new__(
        cls,
        sent: int = 0,
        *,
        failed: int = 0,
        unknown: int = 0,
    ):
        value = int.__new__(cls, max(0, int(sent or 0)))
        value.failed_count = max(0, int(failed or 0))
        value.unknown_count = max(0, int(unknown or 0))
        return value


def _image_delivery_is_ambiguous(error: BaseException) -> bool:
    """A send timeout can happen after the adapter accepted the message."""
    if isinstance(error, TimeoutError):
        return True
    text = str(error or "").lower()
    if re.search(r"retcode\s*[:=]\s*1200", text):
        return True
    return any(
        marker in text
        for marker in (
            "timeout",
            "timed out",
            "retcode=1200",
            "onmsginfolistupdate",
        )
    )


class ReferenceMediaMixin:
    @asynccontextmanager
    async def _reference_client_session(self):
        """Reuse reference connections on the plugin loop, never user cookies."""
        if getattr(self, "_terminating", False):
            raise asyncio.CancelledError()
        loop = asyncio.get_running_loop()
        if getattr(self, "loop", None) is not loop:
            async with aiohttp.ClientSession(trust_env=False) as session:
                yield session
            return
        session = getattr(self, "_reference_http_session", None)
        if session is None or session.closed:
            session = aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar())
            self._reference_http_session = session
        yield session

    async def _close_reference_client_session(self) -> None:
        session = getattr(self, "_reference_http_session", None)
        if session is not None:
            await session.close()
            self._reference_http_session = None

    def _remember_reference_failure_reason(self, event: Any, reasons: Iterable[str]) -> None:
        key = str(self._context_session_key(event) if callable(getattr(self, "_context_session_key", None)) else id(event))
        allowed = {"too_large", "invalid_or_unreadable", "unavailable"}
        values = [str(reason) for reason in reasons if str(reason) in allowed]
        lock = getattr(self, "_reference_selection_lock", threading.RLock())
        with lock:
            queue = getattr(self, "_reference_failure_reasons", None)
            if not isinstance(queue, dict):
                queue = {}
                self._reference_failure_reasons = queue
            queue[key] = values

    def _reference_failure_reason(self, event: Any) -> str:
        key = str(self._context_session_key(event) if callable(getattr(self, "_context_session_key", None)) else id(event))
        lock = getattr(self, "_reference_selection_lock", threading.RLock())
        with lock:
            queue = getattr(self, "_reference_failure_reasons", {})
            values = queue.pop(key, []) if isinstance(queue, dict) else []
        if "too_large" in values:
            return "too_large"
        if "invalid_or_unreadable" in values:
            return "invalid_or_unreadable"
        if "unavailable" in values:
            return "unavailable"
        return ""

    def _reference_selection_queue(self) -> dict[str, list[dict[str, Any]]]:
        queue = getattr(self, "_reference_selection_cache", None)
        if not isinstance(queue, dict):
            queue = {}
            self._reference_selection_cache = queue
            self._reference_selection_lock = threading.RLock()
        return queue

    def _remember_reference_selection(self, event: Any, summary: dict[str, Any]) -> None:
        key = str(self._context_session_key(event) if callable(getattr(self, "_context_session_key", None)) else id(event))
        lock = getattr(self, "_reference_selection_lock", threading.RLock())
        with lock:
            queue = self._reference_selection_queue()
            queue.setdefault(key, []).append(dict(summary))
            queue[key] = queue[key][-8:]

    def _consume_reference_selection(self, event: Any) -> dict[str, Any]:
        key = str(self._context_session_key(event) if callable(getattr(self, "_context_session_key", None)) else id(event))
        lock = getattr(self, "_reference_selection_lock", threading.RLock())
        with lock:
            queue = self._reference_selection_queue()
            rows = queue.get(key) or []
            if not rows:
                return {}
            value = rows.pop(0)
            if not rows:
                queue.pop(key, None)
            return dict(value)

    def _bot_account_ids(self, event: Optional[AstrMessageEvent] = None) -> List[str]:
        ids = set()
        # A global context user_id can describe the current user, not the bot.
        context_keys = ("bot_id", "self_id", "account_id", "qq", "uin")
        event_keys = ("bot_id", "self_id", "account_id", "qq", "uin")
        robot_keys = ("bot_id", "self_id", "account_id", "qq", "uin", "user_id", "id")

        sources: List[Tuple[Any, Tuple[str, ...]]] = [(getattr(self, "context", None), context_keys)]
        if event is not None:
            sources.append((event, event_keys))
            message_obj = getattr(event, "message_obj", None)
            if message_obj is not None:
                sources.append((message_obj, event_keys))
            robot = getattr(event, "robot", None)
            if robot is not None:
                sources.append((robot, robot_keys))

        for source, keys in sources:
            for key in keys:
                value = getattr(source, key, None)
                if value:
                    ids.add(str(value).strip())

        for owner, _ in sources:
            for getter_name in ("get_bot_id", "get_self_id", "get_account_id", "get_uin"):
                getter = getattr(owner, getter_name, None)
                if not callable(getter):
                    continue
                try:
                    value = getter()
                    if asyncio.iscoroutine(value):
                        continue
                    if value:
                        ids.add(str(value).strip())
                except Exception:
                    continue
        return [item for item in ids if item]

    def _reference_source_is_bot_avatar(self, source: str, bot_ids: Iterable[str]) -> bool:
        text = str(source or "").strip()
        ids = {str(bot_id).strip() for bot_id in bot_ids if str(bot_id).strip()}
        if not text or not ids:
            return False
        try:
            parsed = urlparse(text)
        except Exception:
            return False
        if "qlogo.cn" not in parsed.netloc.lower():
            return False
        params = parse_qs(parsed.query)
        for key in ("dst_uin", "uin", "nk", "qq", "user_id"):
            for value in params.get(key, []):
                if str(value).strip() in ids:
                    return True
        target = f"{parsed.path}?{parsed.query}"
        return any(
            re.search(rf"(?<!\d){re.escape(bot_id)}(?!\d)", target)
            for bot_id in ids
        )

    def _filter_reference_images(
        self, event: Optional[AstrMessageEvent], sources: List[str]
    ) -> List[str]:
        if not sources:
            return sources
        bot_ids = set(self._bot_account_ids(event))
        if not bot_ids:
            return sources
        return [
            source
            for source in sources
            if not self._reference_source_is_bot_avatar(source, bot_ids)
        ]

    async def _reference_collector(
        self,
        event: AstrMessageEvent,
        *,
        include_at_avatar: bool,
        filter_at_avatars: bool,
        context_hint: str,
        allow_context_fallback: bool,
        include_persona: bool,
        extra_sources: Optional[List[str]],
        include_image_alternates: bool,
        allow_sender_avatar: bool = False,
    ) -> ReferenceCollector:
        max_bytes = self.config.image_max_image_size_mb * 1024 * 1024
        max_dimension, max_pixels, max_frames = image_validation_limits(self.config)
        persona_path = ""
        if include_persona and getattr(self.persona, "get_identity_mode", lambda: "image")() != "persona":
            if self.persona.has_reference_image():
                persona_path = str(self.persona.get_reference_path() or "")
            elif bool(getattr(self.config, "image_use_logo_when_no_persona", True)):
                logo = str(getattr(self, "_bundled_logo_path", "") or "")
                if logo and os.path.isfile(logo):
                    persona_path = logo

        hint = str(context_hint or extract_event_text(event) or "")
        edit_bot = self._looks_like_edit_bot_result_followup(hint)
        clothes = self._looks_like_clothes_followup(hint)
        user_only = clothes and not edit_bot
        bot_only = edit_bot and not clothes
        bot_ids = self._bot_account_ids(event)
        sender_id = event_user_id(event)
        return ReferenceCollector(
            max_bytes=max_bytes,
            bot_ids=bot_ids,
            at_avatar_filter_ids=[sender_id] if sender_id and not allow_sender_avatar else [],
            filter_at_avatars=filter_at_avatars,
            allow_sender_avatar=allow_sender_avatar,
            persona_path=persona_path,
            context_sources=await self._recent_context_image_sources_async(
                event,
                prefer_user=not edit_bot,
                user_only=user_only,
                bot_only=bot_only,
            ),
            extra_sources=extra_sources or [],
            forward_sources=forward_image_sources(cached_forward_materials(event)),
            include_at_avatar=include_at_avatar,
            include_persona=include_persona,
            allow_context_fallback=allow_context_fallback,
            context_hint=hint,
            looks_like_context_ref=self._looks_like_context_image_reference,
            include_image_alternates=include_image_alternates,
            max_dimension=max_dimension,
            max_pixels=max_pixels,
            max_frames=max_frames,
        )

    async def _event_reference_images_with_stats(
        self,
        event: AstrMessageEvent,
        include_at_avatar: bool = False,
        context_hint: str = "",
        allow_context_fallback: bool = False,
        include_persona: bool = False,
        extra_sources: Optional[List[str]] = None,
        include_image_alternates: bool = False,
        filter_at_avatars: bool = True,
        allow_sender_avatar: bool = False,
    ) -> Tuple[List[ImageReference], int, int]:
        """Collect event references and preserve historical result semantics."""
        collector = await self._reference_collector(
            event,
            include_at_avatar=include_at_avatar,
            filter_at_avatars=filter_at_avatars,
            context_hint=context_hint,
            allow_context_fallback=allow_context_fallback,
            include_persona=include_persona,
            extra_sources=extra_sources,
            include_image_alternates=include_image_alternates,
            allow_sender_avatar=allow_sender_avatar,
        )
        async with self._reference_client_session() as session:
            collected = await collector.collect(event, session)
        refs = collected.for_draw(include_persona=include_persona)
        self._remember_reference_failure_reason(event, getattr(collected, "failure_reasons", []))
        if collected.failed_count and not refs:
            logger.warning(
                f"[SelfieImage] 参考图读取失败或超时: "
                f"{collected.failed_count}/{collected.source_count}"
            )
        self._remember_reference_selection(event, collected.selection_summary(include_persona=include_persona))
        return refs, collected.source_count, collected.failed_count

    async def _collect_event_references(
        self,
        event: AstrMessageEvent,
        *,
        include_at_avatar: bool = False,
        context_hint: str = "",
        allow_context_fallback: bool = False,
        include_persona: bool = False,
        extra_sources: Optional[List[str]] = None,
        include_image_alternates: bool = False,
        filter_at_avatars: bool = True,
        allow_sender_avatar: bool = False,
    ):
        collector = await self._reference_collector(
            event,
            include_at_avatar=include_at_avatar,
            filter_at_avatars=filter_at_avatars,
            context_hint=context_hint,
            allow_context_fallback=allow_context_fallback,
            include_persona=include_persona,
            extra_sources=extra_sources,
            include_image_alternates=include_image_alternates,
            allow_sender_avatar=allow_sender_avatar,
        )
        async with self._reference_client_session() as session:
            collected = await collector.collect(event, session)
        self._remember_reference_failure_reason(event, getattr(collected, "failure_reasons", []))
        self._remember_reference_selection(event, collected.selection_summary(include_persona=include_persona))
        return collected

    async def _event_reference_images(
        self,
        event: AstrMessageEvent,
        include_at_avatar: bool = False,
        context_hint: str = "",
        allow_context_fallback: bool = False,
        include_persona: bool = False,
        extra_sources: Optional[List[str]] = None,
        include_image_alternates: bool = False,
        filter_at_avatars: bool = True,
        allow_sender_avatar: bool = False,
    ) -> List[ImageReference]:
        refs, _, _ = await self._event_reference_images_with_stats(
            event,
            include_at_avatar=include_at_avatar,
            filter_at_avatars=filter_at_avatars,
            context_hint=context_hint,
            allow_context_fallback=allow_context_fallback,
            include_persona=include_persona,
            extra_sources=extra_sources,
            include_image_alternates=include_image_alternates,
            allow_sender_avatar=allow_sender_avatar,
        )
        return refs

    def _create_image_component(self, file_path: str) -> Any:
        path = os.path.abspath(file_path)
        if hasattr(Image, "fromFileSystem"):
            return Image.fromFileSystem(path)
        if hasattr(Image, "from_file_system"):
            return Image.from_file_system(path)
        return Image(file=path)

    def _preview_hidden_enabled_for_event(self, event: Any = None) -> bool:
        config = getattr(self, "config", None)
        enabled = bool(getattr(config, "image_enable_preview_hidden", False))
        group_id = event_group_id(event) if event is not None else ""
        group_config = getattr(config, "group_chat_configs", {}).get(group_id, {}) if group_id else {}
        mode = str(group_config.get("preview_hidden_mode") or "default").strip().lower()
        if mode == "on":
            return True
        if mode == "off":
            return False
        return enabled

    async def _generated_image_component(
        self, file_path: str, record: Optional[dict], event: Any = None,
    ) -> Any:
        if not self._preview_hidden_enabled_for_event(event):
            return self._create_image_component(file_path)
        dimension, pixels, frames = image_validation_limits(self.config, generated=True)
        data = await asyncio.to_thread(
            build_hidden_preview, file_path,
            font_loader=getattr(self, "_status_report_font", None),
            max_dimension=dimension, max_pixels=pixels, max_frames=frames,
        )
        if record is not None:
            record["image_alias_md5s"] = list(dict.fromkeys([
                *(record.get("image_alias_md5s") or []), hashlib.md5(data).hexdigest(),
            ]))[-24:]
        if hasattr(Image, "fromBytes"):
            return Image.fromBytes(data)
        encoded = base64.b64encode(data).decode("ascii")
        if hasattr(Image, "fromBase64"):
            return Image.fromBase64(encoded)
        return Image(file="base64://" + encoded)



    async def _send_generated_image_onebot_with_id(
        self, event: Any, component: Any, file_path: str, record: Optional[dict],
    ) -> Any:
        """Send an image over OneBot API directly to capture ``message_id``.

        ``AstrMessageEvent.send`` returns None on aiocqhttp, so calling the
        OneBot action directly is the only way to know which outgoing message
        carries a given generated picture (needed for 2-minute recall).
        Non-OneBot events or missing bot APIs return None to use ``event.send``.

        Once ``call_action`` is dispatched, any timeout / missing-receipt or
        non-zero retcode raises out of this method (never falls back to
        ``event.send``), because falling back after an ambiguous OneBot result
        causes duplicate image delivery when the first attempt actually landed.
        Only preparation failures (before ``call_action``) return None to use
        the normal sender safely.
        """
        bot = getattr(event, "bot", None)
        call_action = getattr(bot, "call_action", None)
        if not callable(call_action):
            return None
        platform_name = ""
        getter = getattr(event, "get_platform_name", None)
        if callable(getter):
            try:
                platform_name = str(getter() or "").strip().lower()
            except Exception:
                platform_name = ""
        if platform_name and platform_name not in {"aiocqhttp", "onebot11", "onebot"}:
            return None
        try:
            group_id = str(event.get_group_id() or "").strip()
        except Exception:
            group_id = ""
        try:
            user_id = str(event.get_sender_id() or "").strip()
        except Exception:
            user_id = ""
        session = group_id or user_id
        if not session.isdigit():
            return None
        action = "send_group_msg" if group_id else "send_private_msg"
        target_key = "group_id" if group_id else "user_id"
        target_id = int(session)
        segments: List[dict] = []
        try:
            file_value = str(getattr(component, "file", "") or "").strip()
            url_value = str(getattr(component, "url", "") or "").strip()
            path_value = str(getattr(component, "path", "") or "").strip()
            source = url_value or file_value or path_value
            if not source and hasattr(component, "convert_to_base64"):
                source = "base64://" + str(await component.convert_to_base64())
            if not source:
                return None
            segments.append({"type": "image", "data": {"file": source}})
            if (
                getattr(getattr(self, "config", None), "image_show_generation_info", False)
                and not simple_mode_enabled_for_event(getattr(self, "config", None), event)
            ):
                info = await asyncio.to_thread(_generated_image_info_text, file_path, record)
                if info:
                    segments.append({"type": "text", "data": {"text": "\n" + info}})
            params: Dict[str, Any] = {target_key: target_id, "message": segments}
            self_id = str(getattr(getattr(event, "message_obj", None), "self_id", "") or getattr(event, "self_id", "") or "").strip()
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            if isinstance(raw, dict) and raw.get("self_id"):
                params["self_id"] = raw["self_id"]
            elif self_id:
                params["self_id"] = self_id
        except Exception as exc:
            # Only preparation failures are safe to retry through event.send.
            logger.debug("[SelfieImage] OneBot send with receipt id fallback: %s", redact_sensitive_text(str(exc)))
            return None
        payload = await asyncio.wait_for(call_action(action, **params), timeout=30)
        mid = ""
        if isinstance(payload, dict):
            if payload.get("status") == "failed" or payload.get("retcode") not in (None, 0, "0"):
                raise RuntimeError(f"OneBot send failed retcode={payload.get('retcode')}")
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            mid = data.get("message_id") or data.get("msg_id") or ""
        elif payload is not None and not isinstance(payload, bool):
            mid = getattr(payload, "message_id", "") or ""
        if not str(mid or "").strip():
            raise TimeoutError("OneBot send returned no message receipt")
        return {"message_id": str(mid)}

    def _persona_identity_reference(self, *, allow_logo: bool = True) -> Optional[ImageReference]:
        """Return the configured persona image, optionally with logo fallback."""
        # A text persona pool deliberately has no image identity.  In that
        # mode the logo must not silently re-enter the reference list.
        if str(getattr(self.persona, "get_identity_mode", lambda: "image")()) == "persona":
            return None
        persona_ref = self.persona.get_reference_image()
        if persona_ref:
            source_path = str(self.persona.get_reference_path() or "")
            return ImageReference(
                data=persona_ref["data"],
                mime_type=persona_ref["mime_type"],
                source_url=source_path,
            )
        if not allow_logo or not bool(getattr(self.config, "image_use_logo_when_no_persona", True)):
            return None
        logo = str(getattr(self, "_bundled_logo_path", "") or "")
        if not logo or not os.path.isfile(logo):
            return None
        try:
            with open(logo, "rb") as handle:
                data = handle.read()
        except OSError:
            return None
        if not data:
            return None
        return ImageReference(
            data=data,
            mime_type=detect_mime_by_bytes(data) or "image/png",
            source_url=logo,
        )

    def _prior_delivery_state(self, record: Optional[dict], file_path: str) -> str:
        if not isinstance(record, dict):
            return ""
        states = record.get("image_delivery")
        if isinstance(states, dict):
            try:
                key = self._cache_reference_key(file_path)
            except Exception:
                key = str(file_path)
            for raw, value in states.items():
                try:
                    same = self._cache_reference_key(raw) == key
                except Exception:
                    same = str(raw) == str(file_path)
                if same and value in ("sent", "unknown", "failed"):
                    return str(value)
        if record.get("delivery_unknown") is True:
            return "unknown"
        if record.get("delivery_success") is True:
            return "sent"
        if record.get("delivery_failed") or record.get("delivery_success") is False:
            return "failed"
        return ""

    def _image_resend_service(self) -> ImageResendService:
        service = getattr(self, "_resend_service", None)
        if service is None:
            service = self.__dict__.setdefault("_resend_service", ImageResendService(self))
        return service

    async def _send_generated_images(
        self, event: AstrMessageEvent, files: Iterable[str], *,
        remember_failures: bool = True,
        on_outcome: Optional[Callable[[str, str], None]] = None,
        resend_record: Optional[dict] = None,
    ) -> ImageDeliveryOutcome:
        sent = 0
        failed = 0
        unknown = 0
        pending: List[Tuple[dict, str, Any, Optional[bool], str]] = []

        async def flush_pending() -> None:
            if not pending:
                return
            batch = list(pending)
            pending.clear()
            await self._persist_image_deliveries(
                event, batch, reconcile_task=not remember_failures,
            )

        try:
            for index, file_path in enumerate(files):
                if index:
                    await asyncio.sleep(0.4)
                record = resend_record
                try:
                    if record is None:
                        wait_record = getattr(self, "_wait_for_image_record", None)
                        if callable(wait_record):
                            await wait_record(file_path)
                        if remember_failures:
                            record = await asyncio.to_thread(self._prompt_record_for_file, file_path)
                        else:
                            record = await asyncio.to_thread(self._redelivery_record_for_file, event, file_path)
                except Exception as exc:
                    logger.warning("[SelfieImage] image code lookup failed: %s", redact_sensitive_text(str(exc)))
                if record and remember_failures:
                    self._image_resend_service().remember_event(event, record)
                dispatching = False
                try:
                    component = await self._generated_image_component(file_path, record, event=event)
                    dispatching = True
                    receipt = await self._send_generated_image_onebot_with_id(
                        event, component, file_path, record,
                    )
                    if receipt is None:
                        result = event.chain_result([component])
                        if (
                            getattr(getattr(self, "config", None), "image_show_generation_info", False)
                            and not simple_mode_enabled_for_event(getattr(self, "config", None), event)
                        ):
                            info = await asyncio.to_thread(_generated_image_info_text, file_path, record)
                            if info:
                                result.message("\n" + info)
                        receipt = await event.send(result)
                        if receipt is False:
                            raise RuntimeError("Image rejected by adapter")
                except asyncio.CancelledError:
                    keep_prior_sent = bool(
                        record and resend_record is not None
                        and self._prior_delivery_state(record, file_path) == "sent"
                    )
                    if dispatching and not keep_prior_sent:
                        if on_outcome is not None:
                            on_outcome(file_path, "unknown")
                        if record:
                            pending.append((record, file_path, None, None, "发送中断，回执未知"))
                    raise
                except Exception as exc:
                    logger.warning(
                        "[SelfieImage] image send failed: %s",
                        redact_sensitive_text(str(exc)),
                    )
                    ambiguous = _image_delivery_is_ambiguous(exc)
                    if ambiguous:
                        unknown += 1
                    else:
                        failed += 1
                    if on_outcome is not None:
                        on_outcome(file_path, "unknown" if ambiguous else "failed")
                    if not ambiguous and remember_failures:
                        owner = self._image_resend_service().queue_owner(event, record)
                        with self._send_failures_lock:
                            self._send_failures.setdefault(owner, []).append(
                                self._cache_relative_path(file_path)
                            )
                    # A manual re-delivery of an already-sent/unknown image that
                    # fails is not a fresh primary delivery failure; do not
                    # downgrade the original durable record to delivery_failed.
                    prior_state = ""
                    if record and resend_record is not None and not remember_failures:
                        prior_state = self._prior_delivery_state(record, file_path)
                    preserve_prior = resend_record is not None and prior_state in ("sent", "unknown") and (
                        not ambiguous or prior_state == "sent"
                    )
                    if record and not preserve_prior:
                        pending.append((record, file_path, None, None if ambiguous else False, str(exc)))
                        if len(pending) >= IMAGE_DELIVERY_PERSIST_BATCH_SIZE:
                            await flush_pending()
                    continue
                sent += 1
                if on_outcome is not None:
                    on_outcome(file_path, "sent")
                if record:
                    pending.append((record, file_path, receipt, True, ""))
                    if len(pending) >= IMAGE_DELIVERY_PERSIST_BATCH_SIZE:
                        await flush_pending()
        finally:
            await flush_pending()
        return ImageDeliveryOutcome(sent, failed=failed, unknown=unknown)

    async def _persist_image_deliveries(
        self,
        event: Any,
        deliveries: List[Tuple[dict, str, Any, Optional[bool], str]],
        *,
        reconcile_task: bool = False,
    ) -> None:
        rows = [row for row in deliveries if row and row[0]]
        if not rows:
            return

        def persist() -> None:
            delivered = [(record, receipt) for record, _path, receipt, state, _error in rows if state is True]
            remember_many = getattr(self, "_remember_prompt_deliveries", None)
            if delivered and callable(remember_many):
                try:
                    remember_many(event, delivered)
                except Exception as exc:
                    logger.warning("[SelfieImage] image message link failed: %s", redact_sensitive_text(str(exc)))
            elif delivered:
                remember_one = getattr(self, "_remember_prompt_delivery", None)
                if callable(remember_one):
                    for record, receipt in delivered:
                        try:
                            remember_one(event, record, receipt)
                        except Exception as exc:
                            logger.warning("[SelfieImage] image message link failed: %s", redact_sensitive_text(str(exc)))

            outcomes_by_record: Dict[Tuple[str, str], Dict[str, Tuple[Optional[bool], str]]] = {}
            task_ids = set()
            for record, path, _receipt, state, error in rows:
                task_id = str(record.get("task_id") or "").strip()
                record_id = str(record.get("id") or "").strip()
                key = (task_id, record_id)
                outcomes_by_record.setdefault(key, {})[path] = (state, error)
                if task_id:
                    task_ids.add(task_id)
            update = getattr(self, "_update_generation_records_delivery", None)
            if callable(update):
                for (task_id, record_id), image_outcomes in outcomes_by_record.items():
                    update(
                        task_id,
                        record_id=record_id,
                        delivered=None,
                        paths=image_outcomes,
                        image_outcomes=image_outcomes,
                    )
            if reconcile_task:
                reconcile = getattr(self, "_reconcile_task_image_delivery", None)
                if callable(reconcile):
                    for task_id in task_ids:
                        reconcile(task_id)

        write = asyncio.create_task(asyncio.to_thread(persist))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # Confirmed receipts must reach durable storage before cancellation exits.
            await asyncio.gather(write, return_exceptions=True)
            raise
        except Exception as exc:
            logger.warning("[SelfieImage] image delivery persistence failed: %s", redact_sensitive_text(str(exc)))

    async def _persist_image_delivery(
        self, event: Any, record: dict, file_path: str, receipt: Any, *,
        delivered: Optional[bool], error: str = "", reconcile_task: bool = False,
    ) -> None:
        await self._persist_image_deliveries(
            event,
            [(record, file_path, receipt, delivered, error)],
            reconcile_task=reconcile_task,
        )

    async def retry_failed_images(self, event: AstrMessageEvent) -> dict:
        return await self._image_resend_service().retry_failed(event)

    async def resend_cached_image(
        self, event: AstrMessageEvent, identifier: str = "", *, latest: bool = False, confirm: bool = False,
    ) -> dict:
        return await self._image_resend_service().resend(event, identifier, latest=latest, confirm=confirm)

    async def resend_cached_image_for_web(self, record_id: str, *, confirm: bool = False) -> dict:
        return await self._image_resend_service().resend_for_web(record_id, confirm=confirm)
