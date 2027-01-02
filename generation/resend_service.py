"""Redeliver retained images through the original chat transport and policies.

Only cached images owned by the same user + same group/private chat + same
conversation scope can be resent. Resending never calls an image model and
never consumes generation quota. Ambiguous receipts require an explicit,
target-bound confirmation before another send is attempted.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import os
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any

from ..core.utils import event_group_id, event_user_id, looks_like_image_bytes
from .generation_records import _record_timestamp
from .request_identity import generation_scope

CONFIRMATION_TTL_SECONDS = 120
EVENT_BINDING_TTL_SECONDS = 900
_RECORD_CLAIM_PREFIX = "record:"


def _result(status: str, message: str, *, confirm: bool = False, state: str = "") -> dict:
    return {
        "success": status == "sent",
        "status": status,
        "state": state or status,
        "message": message,
        "sent": int(status == "sent"),
        "unknown": int(status == "unknown" and not confirm),
        "missing": int(status == "missing"),
        "remaining": int(status in ("failed", "unsent")),
        "busy": status == "busy",
        "requires_confirmation": bool(confirm),
    }


def _generated(record: Mapping) -> bool:
    response = record.get("response_data")
    response = response if isinstance(response, Mapping) else {}
    if record.get("media_type", "image") != "image":
        return False
    for row in (record, response):
        if (row.get("stage") in ("output_audit", "prompt_audit") or row.get("blocked_images_retained")
                or row.get("generation_success") is False):
            return False
    return any(row.get("generation_success") or row.get("success") or row.get("delivery_failed")
               or row.get("status") == "delivery_failed" for row in (record, response))


class _SessionIdentityEvent:
    """Minimal read-only event view for evaluating target chat access policy."""

    def __init__(self, *, user_id: str, group_id: str, lookup_scope: str = "", self_id: str = ""):
        self._user_id = str(user_id or "")
        self.group_id = str(group_id or "")
        self.unified_msg_origin = str(lookup_scope or "")
        self.self_id = str(self_id or "")
        self.message_obj = type("_MessageObj", (), {
            "group_id": self.group_id,
            "user_id": self._user_id,
            "self_id": self.self_id,
            "raw_message": {"self_id": self.self_id} if self.self_id else {},
        })()

    def get_sender_id(self) -> str:
        return self._user_id

    def get_group_id(self) -> str:
        return self.group_id


class _OriginalSessionEvent(_SessionIdentityEvent):
    """Routing-only event for panel-triggered resend to the original session.

    Preferred dispatch uses the matching platform client's ``call_action``
    bound to ``group_id``/``user_id`` of the original record (never a guessed
    conversation). ``send`` is only a guarded fallback via ``context.send_message``
    on the exact original ``unified_msg_origin`` when configured.
    """

    def __init__(self, plugin: Any, *, group_id: str, user_id: str, lookup_scope: str, self_id: str = ""):
        super().__init__(user_id=user_id, group_id=group_id, lookup_scope=lookup_scope, self_id=self_id)
        self._plugin = plugin
        self.bot = self._resolve_bot()

    def _resolve_bot(self):
        context = getattr(self._plugin, "context", None)
        manager = getattr(context, "platform_manager", None)
        instances = getattr(manager, "platform_insts", None)
        if instances is None and callable(getattr(manager, "get_insts", None)):
            try:
                instances = manager.get_insts()
            except Exception:
                instances = []
        for platform in instances or []:
            meta = getattr(platform, "meta", lambda: None)()
            pid = str(getattr(meta, "id", "") or getattr(platform, "id", "") or "")
            pname = str(getattr(meta, "name", "") or getattr(platform, "name", "") or "").lower()
            if pid and pid == self.unified_msg_origin.split(":", 1)[0]:
                client = platform.get_client() if callable(getattr(platform, "get_client", None)) else getattr(platform, "bot", None)
                if client is not None:
                    return client
            if pname and ("onebot" in pname or "qq" in pname or "aiocqhttp" in pname):
                client = platform.get_client() if callable(getattr(platform, "get_client", None)) else getattr(platform, "bot", None)
                if client is not None and not self.self_id:
                    return client
        return None

    def get_platform_name(self) -> str:
        origin = self.unified_msg_origin
        # aiocqhttp origins start with the platform instance id (often "aiocqhttp"),
        # while the adapter name is still aiocqhttp.
        first = origin.split(":", 1)[0].lower() if ":" in origin else ""
        if first in ("aiocqhttp", "onebot11", "onebot"):
            return first
        return "aiocqhttp"

    def chain_result(self, components):
        return list(components)

    async def send(self, message):
        origin = self.unified_msg_origin
        context = getattr(self._plugin, "context", None)
        sender = getattr(context, "send_message", None)
        if not origin or ":" not in origin or not callable(sender):
            raise RuntimeError("原会话实时发送通道不可用，未改投其他会话")
        chain_cls = None
        for module_name in ("astrbot.api.event", "astrbot.core.message.message_event_result"):
            try:
                module = __import__(module_name, fromlist=["MessageChain"])
            except ImportError:
                continue
            chain_cls = getattr(module, "MessageChain", None)
            if chain_cls is not None:
                break
        if chain_cls is None:
            raise RuntimeError("当前环境不支持主动消息链构造，未改投其他会话")
        parts = message if isinstance(message, list) else [message]
        chain = chain_cls(chain=list(parts))
        # context.send_message dispatches strictly to the matching platform
        # instance by session.platform_name and returns False when unmatched.
        found = await sender(origin, chain)
        if not found:
            raise RuntimeError("原会话适配器不可用，未改投其他会话")
        # Proactive send returns only a bool, not a message_id; report success
        # without fabricating a receipt id.
        return {"message_id": ""}


class ImageResendService:
    """One instance per plugin. Chat, dashboard and legacy retries share a claim."""

    def __init__(self, plugin: Any):
        self.plugin = plugin
        self.events: OrderedDict = OrderedDict()
        self.confirmations: OrderedDict = OrderedDict()
        self.outcomes: OrderedDict = OrderedDict()

    @staticmethod
    def _remember(cache, key, value, *, ttl=900, limit=128):
        cache.pop(key, None)
        cache[key] = (time.monotonic() + ttl, value)
        while len(cache) > limit:
            cache.popitem(last=False)

    @staticmethod
    def _get(cache, key):
        deadline, value = cache.get(key, (0, None))
        if deadline > time.monotonic():
            return value
        cache.pop(key, None)
        return None

    def _lock(self):
        lock = getattr(self.plugin, "_send_failures_lock", None)
        return lock if lock is not None else nullcontext()

    def queue_owner(self, event, record=None) -> str:
        # Old adapters without a sender only have a transient session queue.
        if event is not None and event_user_id(event) and (record is None or record.get("user_id")):
            return generation_scope(self.plugin, event)
        session_key = getattr(self.plugin, "_session_key", None)
        if callable(session_key):
            return session_key(event)
        return str(getattr(event, "unified_msg_origin", "") or "")

    def _owns(self, event, record) -> bool:
        """Strict same-user + same-group/private + same-conversation binding."""
        if event is None or not isinstance(record, Mapping):
            return False
        user = event_user_id(event)
        group = event_group_id(event)
        scope_getter = getattr(self.plugin, "_context_session_key", None)
        scope = str(scope_getter(event) if callable(scope_getter) else getattr(event, "unified_msg_origin", "") or "")
        record_user = str(record.get("user_id") or "")
        record_group = str(record.get("group_id") or "")
        record_scope = str(record.get("lookup_scope") or "")
        if not user or not record_user or record_user != user:
            return False
        # Group chat id must match; for private chats both group ids are "".
        if record_group != group:
            return False
        # Known lookup_scope is a hard boundary; legacy rows without it may
        # match exact user + group/private only.
        if record_scope and record_scope != scope:
            return False
        gen_scope = record.get("generation_scope")
        if gen_scope and gen_scope != generation_scope(self.plugin, event):
            return False
        return bool(record.get("id"))

    def remember_event(self, event, record):
        if event is None or not isinstance(record, Mapping):
            return
        rid = str(record.get("id") or "")
        if not rid or not record.get("user_id") or not self._owns(event, record):
            return
        with self._lock():
            self._remember(self.events, rid, event, ttl=EVENT_BINDING_TTL_SECONDS, limit=64)
        try:
            loop = asyncio.get_running_loop()
            loop.call_later(EVENT_BINDING_TTL_SECONDS, self._expire_event, rid)
        except RuntimeError:
            pass

    def _expire_event(self, rid):
        with self._lock():
            self._get(self.events, rid)

    def _prompt_allowed(self, event, record) -> bool:
        checker = getattr(self.plugin, "_prompt_record_allowed", None)
        return bool(checker(event, record)) if callable(checker) else True

    def _full_record(self, record_id):
        p = self.plugin
        getter = getattr(p, "_generation_record", None)
        if callable(getter):
            return getter(str(record_id))
        iter_getter = getattr(p, "_iter_generation_records", None)
        if callable(iter_getter):
            return next((r for r in iter_getter() if str(r.get("id")) == str(record_id)), None)
        return None

    def _lookup(self, event, identifier, latest):
        p = self.plugin
        lock = getattr(p, "_records_lock", None) or nullcontext()
        with lock:
            selected = None
            ident = str(identifier or "").strip()
            for row in p._iter_generation_records(summary=True):
                if not isinstance(row, Mapping) or not row.get("id"):
                    continue
                if latest:
                    if not row.get("generated_image_paths") or row.get("media_type", "image") != "image":
                        continue
                elif (str(row.get("id")) != ident and
                      str(row.get("image_code") or "").upper() != ident.upper()):
                    continue
                if not self._owns(event, row):
                    continue
                if selected is not None:
                    if not latest:
                        return None  # Never guess between duplicate codes.
                    ts_new = (_record_timestamp(row), int(row.get("seq") or 0))
                    ts_old = (_record_timestamp(selected), int(selected.get("seq") or 0))
                    if ts_new <= ts_old:
                        continue
                selected = row
            record = self._full_record(selected["id"]) if selected else None
            if record and self._owns(event, record):
                return copy.deepcopy(record)
        return None

    def _state(self, record: dict, path: str) -> str:
        """Classify per-image delivery as sent, unknown, or unsent."""
        key = self.plugin._cache_reference_key(path)
        with self._lock():
            recent = self._get(self.outcomes, (record["id"], key))
        if recent in ("sent", "unknown"):
            return recent
        states = record.get("image_delivery")
        if isinstance(states, Mapping):
            for raw, state in states.items():
                if self.plugin._cache_reference_key(raw) == key and state in ("sent", "unknown", "failed"):
                    return "unsent" if state == "failed" else state
        if record.get("delivery_unknown") is True:
            return "unknown"
        if record.get("delivery_success") is True:
            return "sent"
        for item in record.get("delivery_messages") or []:
            if isinstance(item, Mapping) and item.get("message_id"):
                return "sent"
        if (record.get("delivery_failed") or record.get("delivery_success") is False
                or record.get("status") == "delivery_failed"):
            return "unsent"
        # Records without delivery tracking are treated as unknown so a
        # possibly delivered picture is never blindly sent a second time.
        return "unknown"

    def _cache_image(self, record, path):
        try:
            absolute = self.plugin._cache_absolute_path(path)
            if not absolute or not os.path.isfile(absolute):
                return None
            with open(absolute, "rb") as handle:
                header = handle.read(512)
                if not looks_like_image_bytes(header):
                    return None
                digest = hashlib.md5(header)
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            checksum = digest.hexdigest()
            md5s = [str(v or "").strip().lower() for v in (record.get("md5s") or []) if v]
            expected = str(record.get("md5") or "").strip().lower()
            paths = record.get("generated_image_paths") or []
            if len(paths) == 1 and not expected and md5s:
                expected = md5s[0]
            if expected and checksum != expected:
                return None
            return absolute, checksum
        except (OSError, ValueError, TypeError):
            return None

    def _permission_error(self, event, record=None, *, web=False) -> str:
        p = self.plugin
        checker = getattr(p, "_permission_denied_message", None)
        if not callable(checker):
            return ""
        if web and record is not None:
            user = str(record.get("user_id") or "")
            group = str(record.get("group_id") or "")
            scope = str(record.get("lookup_scope") or "")
            proxy = _SessionIdentityEvent(user_id=user, group_id=group, lookup_scope=scope)
        else:
            if event is None:
                return "当前会话无权重发图片。"
            if not event_user_id(event) and not event_group_id(event):
                return "当前会话无权重发图片。"
            proxy = event
        try:
            return str(checker(proxy) or "")
        except AttributeError:
            # Minimal test/adapter stubs may not carry full access-policy config.
            return ""
        except Exception:
            return "当前会话权限校验失败，未重发图片。"

    async def _authorized(self, event, record, image, target_state: str) -> bool:
        p = self.plugin
        user = str(record.get("user_id") or (event_user_id(event) if event is not None else ""))
        prompt = str(record.get("request_prompt") or record.get("prompt") or record.get("original_prompt") or "")
        ok, _ = await p._audit_prompt(prompt, user, event=event)
        if ok:
            ok, _ = await p._audit_output_images([image[0]], user, prompt, event=event)
        if not ok or self._permission_error(event, record):
            return False
        # Audits can yield for a long time. Recheck the retained row and the
        # actual file before passing it to the existing preview/transport code.
        current = await asyncio.to_thread(self._full_record, record["id"])
        return bool(
            isinstance(current, Mapping) and _generated(current)
            and list(current.get("generated_image_paths") or []) == list(record.get("generated_image_paths") or [])
            and self._state(current, image[0]) == target_state
            and await asyncio.to_thread(self._cache_image, current, image[0]) == image
        )

    def _web_original_event(self, record: Mapping):
        with self._lock():
            bound_event = self._get(self.events, str(record["id"]))
        scope = str(record.get("lookup_scope") or "")
        if bound_event is not None and str(getattr(bound_event, "unified_msg_origin", "") or "") == scope:
            if (not event_user_id(bound_event)
                    or event_user_id(bound_event) == str(record.get("user_id") or "")):
                if event_group_id(bound_event) == str(record.get("group_id") or ""):
                    return bound_event
        self_id = ""
        for candidate in (bound_event, getattr(bound_event, "message_obj", None)):
            sid = getattr(candidate, "self_id", None)
            if sid:
                self_id = str(sid)
                break
        return _OriginalSessionEvent(
            self.plugin,
            group_id=str(record.get("group_id") or ""),
            user_id=str(record.get("user_id") or ""),
            lookup_scope=scope,
            self_id=self_id,
        )

    async def resend_for_web(self, record_id: str, *, confirm: bool = False) -> dict:
        rid = str(record_id or "").strip()
        if not rid or len(rid) > 256:
            return _result("not_found", "记录编号无效。")
        return await self.resend(None, rid, confirm=confirm, web=True)

    async def resend(self, event, identifier="", *, latest=False, confirm=False, web=False):
        p = self.plugin
        identifier = str(identifier or "").strip()
        if not web:
            if event is None or not event_user_id(event) or self._permission_error(event):
                return _result("denied", "当前会话无权重发图片。")
            if not latest and (not identifier or len(identifier) > 128):
                return _result("not_found", "请使用 /重发图片 编号（或 /重发上一张）。")

        active = p.__dict__.setdefault("_active_image_retries", {})
        # Per-caller initial guard so an in-flight same-owner retry is rejected
        # immediately before doing record I/O.
        initial_key = ("web-init", identifier) if web else ("caller", self.queue_owner(event))
        claim_key = None
        initial_claimed = False
        with self._lock():
            if initial_key in active:
                return _result("busy", "正在重发图片，请稍后再试。")
            active[initial_key] = [identifier]
            initial_claimed = True
        try:
            if web:
                with self._lock():
                    rid_direct = identifier
                record = await asyncio.to_thread(self._lookup_by_id, rid_direct)
            else:
                record = await asyncio.to_thread(self._lookup, event, identifier, latest)
            if not record:
                return _result("not_found", "未找到该编号对应的本人本会话图片，或没有权限。")

            rid = str(record["id"])
            record_key = (_RECORD_CLAIM_PREFIX, rid)
            with self._lock():
                if record_key in active:
                    return _result("busy", "该图片正在重发中，请稍后再试。")
                active[record_key] = [rid]
                # Only the request that inserted the claim may release it.
                # A losing concurrent request must not pop the winner's claim.
                claim_key = record_key

            if web:
                event = self._web_original_event(record)
            if self._permission_error(event, record, web=False):
                return _result("denied", "原会话当前无使用权限，未重发图片。")
            if not _generated(record):
                return _result("blocked", "该记录没有可重发的已通过审核图片。")
            task = (getattr(p, "_web_tasks", {}) or {}).get(record.get("task_id")) or {}
            if task.get("status") in ("queued", "running"):
                return _result("busy", "原任务尚未完成，请稍后再试。")
            paths = record.get("generated_image_paths") or []
            if not isinstance(paths, list) or not paths:
                return _result("missing", "记录没有关联缓存图片，未重新生成。", state="missing")
            if len(paths) > 1:
                return _result("blocked", "该记录包含多张图片，请使用单张图片的编号重发。")
            image = await asyncio.to_thread(self._cache_image, record, paths[0])
            if not image:
                return _result("missing", "图片缓存已清理或校验不一致，未重新生成。", state="missing")
            state = self._state(record, paths[0])
            path_key = p._cache_reference_key(image[0])
            if state in ("sent", "unknown") and confirm is not True:
                code = str(record.get("image_code") or "").strip()
                if web:
                    action = "如确认仍需重发，请在确认提示后再次提交（confirm=true）。"
                elif latest:
                    extra = f"（或 /重发图片 {code} 确认）" if code else ""
                    action = f"如确认仍需重发，请发送 /重发上一张 确认{extra}。"
                else:
                    action = f"如确认仍需重发，请发送 /重发图片 {code or identifier} 确认。"
                if state == "sent":
                    return _result("already_sent", "该图片已确认发送过，本次未重复投递。" + action, confirm=True, state="sent")
                return _result(
                    "unknown",
                    "上次投递回执未知，图片可能已经送达，请先查看聊天记录，本次未重复投递。" + action,
                    confirm=True, state="unknown",
                )

            if not await self._authorized(event, record, image, state):
                return _result("blocked", "当前图片未通过审核、权限或状态校验，未重发。", state=state)
            rel_path = p._cache_relative_path(image[0])
            queue_owner = self.queue_owner(event, record)

            def accepted(_path, outcome):
                with self._lock():
                    send_failures = p.__dict__.setdefault("_send_failures", {})
                    queue = send_failures.get(queue_owner, [])
                    if outcome == "failed":
                        if state not in ("sent", "unknown") and rel_path not in queue:
                            send_failures.setdefault(queue_owner, []).append(rel_path)
                        return
                    self._remember(self.outcomes, (record["id"], path_key), outcome, ttl=300)
                    for pending in list(send_failures.values()):
                        if rel_path in pending:
                            pending.remove(rel_path)
                    for k in list(send_failures):
                        if not send_failures[k]:
                            send_failures.pop(k, None)
                    self.confirmations.pop((record["id"], path_key), None)

            delivery = await p._send_generated_images(
                event, [image[0]], remember_failures=False, on_outcome=accepted, resend_record=record,
            )
            if int(delivery):
                return _result("sent", "已重发缓存图片，未重新生成或扣除额度。", state=state)
            if getattr(delivery, "unknown_count", 0):
                code = str(record.get("image_code") or "").strip()
                hint = f"/重发图片 {code} 确认" if code else "/重发上一张 确认"
                return _result(
                    "unknown",
                    f"本次投递结果未知，请先检查原会话是否已收到，未自动重复发送。如确认未收到，可发送 {hint} 后按提示确认。",
                    state="unknown",
                )
            return _result("failed", "图片重发失败，缓存仍保留，可稍后重试。", state="unsent")
        finally:
            with self._lock():
                if initial_claimed:
                    active.pop(initial_key, None)
                if claim_key is not None:
                    active.pop(claim_key, None)

    def _lookup_by_id(self, record_id: str):
        p = self.plugin
        lock = getattr(p, "_records_lock", None) or nullcontext()
        with lock:
            record = self._full_record(record_id)
            return copy.deepcopy(record) if isinstance(record, Mapping) else None

    def _owns_legacy_retry(self, event, record) -> bool:
        """Queue-based retry scoping: never cross user, group, or known scope."""
        if event is None or not isinstance(record, Mapping) or not record.get("id"):
            return False
        user = event_user_id(event)
        group = event_group_id(event)
        scope_getter = getattr(self.plugin, "_context_session_key", None)
        scope = str(scope_getter(event) if callable(scope_getter) else getattr(event, "unified_msg_origin", "") or "")
        record_user = str(record.get("user_id") or "")
        record_group = str(record.get("group_id") or "")
        record_scope = str(record.get("lookup_scope") or "")
        if user and record_user and record_user != user:
            return False
        if not user and record_user:
            return False
        if group and record_group and record_group != group:
            return False
        if not group and record_group and group != record_group and record_scope != scope:
            return False
        if record_scope and scope and record_scope != scope:
            # Delivery scope match is already validated by _redelivery_record_for_file.
            scopes = [str(item.get("scope") or "") for item in (record.get("delivery_messages") or []) if isinstance(item, Mapping)]
            if scope not in scopes:
                return False
        return True

    async def retry_failed(self, event):
        """Legacy /生图重发 queue: only known-unsent (never unknown/sent) items."""
        p = self.plugin
        user = event_user_id(event)
        checker = getattr(p, "_permission_denied_message", None)
        try:
            denied = str(checker(event) or "") if callable(checker) else ""
        except AttributeError:
            denied = ""
        if denied or (not user and event_group_id(event)):
            return _result("denied", denied or "当前会话无权重发图片。")
        owner = self.queue_owner(event)
        with self._lock():
            active = p.__dict__.setdefault("_active_image_retries", {})
            if owner in active or ("caller", owner) in active:
                held = active.get(owner) or active.get(("caller", owner)) or []
                return {"success": False, "sent": 0, "remaining": len(held), "busy": True}
            pending = list(dict.fromkeys(p.__dict__.setdefault("_send_failures", {}).pop(owner, []) or []))
            active[owner] = pending
        sent = unknown = missing = 0
        remaining: list[str] = []
        try:
            for rel_path in list(pending):
                try:
                    absolute = p._cache_absolute_path(rel_path)
                except (TypeError, ValueError, OSError):
                    absolute = ""
                if not absolute or not os.path.isfile(absolute):
                    pending.remove(rel_path)
                    missing += 1
                    continue
                record = await asyncio.to_thread(p._redelivery_record_for_file, event, absolute)
                if user:
                    # Legacy /生图重发 also refuses cross-user/cross-conversation
                    # rows and never re-sends sent or unknown-receipt images.
                    if (not record or not self._owns_legacy_retry(event, record) or not _generated(record)
                            or self._state(record, rel_path) in ("sent", "unknown")):
                        pending.remove(rel_path)
                        continue
                    image = await asyncio.to_thread(self._cache_image, record, rel_path)
                    if not image:
                        pending.remove(rel_path)
                        missing += 1
                        continue
                    if not await self._authorized(event, record, image, "unsent"):
                        if rel_path not in remaining:
                            remaining.append(rel_path)
                        continue
                elif record and (record.get("user_id") or record.get("group_id") or not _generated(record)):
                    pending.remove(rel_path)
                    continue

                def accepted(_path, state, _rel=rel_path):
                    nonlocal sent, unknown
                    if state != "failed" and _rel in pending:
                        pending.remove(_rel)
                        sent += state == "sent"
                        unknown += state == "unknown"

                outcome = await p._send_generated_images(
                    event, [absolute], remember_failures=False, on_outcome=accepted, resend_record=record,
                )
                if int(outcome) > 0:
                    accepted(absolute, "sent")
                elif getattr(outcome, "unknown_count", 0):
                    accepted(absolute, "unknown")
        finally:
            with self._lock():
                remaining_all = list(dict.fromkeys([
                    *pending, *remaining,
                    *p.__dict__.get("_send_failures", {}).get(owner, []),
                ]))
                if remaining_all:
                    p.__dict__.setdefault("_send_failures", {})[owner] = remaining_all
                else:
                    p.__dict__.get("_send_failures", {}).pop(owner, None)
                active.pop(owner, None)
        return {"success": sent > 0, "sent": sent, "remaining": len(remaining_all), "unknown": unknown, "missing": missing}
