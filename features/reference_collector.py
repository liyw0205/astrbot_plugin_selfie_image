"""Unified reference image collection for command / LLM / selfie paths.

Sources of design:
- piexian / Railgun image_generation reference collectors
- Selfie existing extract_image_sources_from_event + persona rules
Target 11: one collector for message, quote/reply, forward nodes, @avatar,
persona selfie image, and group-photo object images without mixing roles.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import parse_qs, urlparse

from ..core.async_compat import gather_cancel_on_error
from ..core.constants import IMAGE_DOWNLOAD_CONCURRENCY
from ..core.providers import ImageReference
from ..core.utils import (
    detect_mime_by_bytes,
    extract_command_mention_ids,
    extract_image_sources_from_event,
    extract_image_urls,
    fetch_image_source,
    DEFAULT_MAX_ANIMATION_FRAMES,
    DEFAULT_MAX_IMAGE_DIMENSION,
    DEFAULT_MAX_IMAGE_PIXELS,
    normalize_image_mime,
    reference_animation_frame_index,
    IMAGE_SOURCE_METADATA_FIELDS,
    unique,
)


FORWARD_TYPE_NAMES = {
    "Forward",
    "ForwardMessage",
    "Nodes",
    "Node",
    "MergedForward",
    "Reply",
    "Quote",
}


@dataclass
class CollectedReferences:
    """Role-separated reference images after download."""

    message: List[ImageReference] = field(default_factory=list)
    quote: List[ImageReference] = field(default_factory=list)
    forward: List[ImageReference] = field(default_factory=list)
    at_avatar: List[ImageReference] = field(default_factory=list)
    context: List[ImageReference] = field(default_factory=list)
    persona: List[ImageReference] = field(default_factory=list)
    extra: List[ImageReference] = field(default_factory=list)
    source_count: int = 0
    failed_count: int = 0
    roles: Dict[str, int] = field(default_factory=dict)
    failure_reasons: List[str] = field(default_factory=list)
    download_elapsed_seconds: Optional[float] = None

    def selection_summary(self, *, include_persona: bool = False) -> Dict[str, Any]:
        """Return a credential-free explanation of the selected references."""
        roles = {}
        for key, value in self.roles.items():
            try:
                count = int(value or 0)
            except (TypeError, ValueError):
                count = 0
            roles[str(key)] = max(0, count)
        selected_roles = {key: value for key, value in roles.items() if value}
        raw_refs = [
            ref
            for ref in (
                *self.message,
                *self.quote,
                *self.forward,
                *self.at_avatar,
                *self.context,
                *self.extra,
                *(self.persona if include_persona else []),
            )
            if ref and getattr(ref, "data", None)
        ]
        if raw_refs:
            raw_selected_count = len(raw_refs)
            selected_count = len(dedupe_image_references(raw_refs))
        else:
            # Keep summaries produced by older callers meaningful when only
            # role counters were available and no image objects were retained.
            raw_selected_count = sum(selected_roles.values())
            selected_count = raw_selected_count
        summary = {
            "roles": selected_roles,
            "source_count": max(0, int(self.source_count or 0)),
            "raw_selected_count": raw_selected_count,
            "selected_count": selected_count,
            "duplicate_count": max(0, raw_selected_count - selected_count),
            "failed_count": max(0, int(self.failed_count or 0)),
            "failure_reasons": list(self.failure_reasons),
            "used_persona": bool(include_persona and roles.get("persona")),
            "used_context_fallback": bool(roles.get("context")),
        }
        if self.source_count and self.download_elapsed_seconds is not None:
            summary["download_elapsed_seconds"] = max(0.0, float(self.download_elapsed_seconds or 0))
        return summary

    def all_object_refs(self) -> List[ImageReference]:
        """Non-persona references suitable as draw / group-photo objects."""
        return dedupe_image_references(
            [*self.message, *self.quote, *self.forward, *self.at_avatar, *self.context, *self.extra]
        )

    def for_draw(self, *, include_persona: bool = False) -> List[ImageReference]:
        refs = self.all_object_refs()
        if include_persona:
            refs = dedupe_image_references([*self.persona, *refs])
        return refs

    def for_group_selfie(self) -> List[ImageReference]:
        """Group selfie objects only — persona stays on selfie builder side."""
        return self.all_object_refs()

    def for_img2img(self) -> List[ImageReference]:
        return self.all_object_refs()


@dataclass
class CosReferenceSelection:
    """Deterministic COS reference roles and the final request order."""

    identity_ref: Optional[ImageReference] = None
    extra_refs: List[ImageReference] = field(default_factory=list)
    identity_source: str = "none"
    raw_total_count: int = 0
    deduplicated_total_count: int = 0
    duplicate_count: int = 0
    roles: Dict[str, int] = field(default_factory=dict)
    failed_count: int = 0
    wardrobe_ref: Optional[ImageReference] = None
    wardrobe_item_id: str = ""
    wardrobe_item_name: str = ""

    @property
    def refs(self) -> List[ImageReference]:
        refs = [self.identity_ref] if self.identity_ref else []
        # Ordinary wardrobe selfies have a strict two-image contract:
        # identity first, clothing second. Auxiliary references follow.
        if self.wardrobe_ref is not None and all(self.wardrobe_ref is not item for item in refs):
            refs.append(self.wardrobe_ref)
        refs.extend(item for item in self.extra_refs if all(item is not ref for ref in refs))
        return refs

    @property
    def identity_reference_count(self) -> int:
        return 1 if self.identity_ref else 0

    @property
    def extra_reference_image_count(self) -> int:
        return len(self.extra_refs) + (1 if self.wardrobe_ref is not None else 0)

    def summary(self) -> Dict[str, Any]:
        """Return the non-sensitive fields persisted with a generation."""
        result = {
            "identity_reference_source": self.identity_source,
            "identity_reference_count": self.identity_reference_count,
            "extra_reference_image_count": self.extra_reference_image_count,
            "raw_reference_image_count_total": self.raw_total_count,
            "deduplicated_reference_image_count_total": self.deduplicated_total_count,
            "duplicate_reference_image_count_total": self.duplicate_count,
            "raw_selected_count": self.raw_total_count,
            "selected_count": self.deduplicated_total_count,
            "duplicate_count": self.duplicate_count,
            "roles": dict(self.roles),
            "failed_count": max(0, int(self.failed_count or 0)),
            "used_persona": self.identity_source == "persona",
            "used_context_fallback": False,
        }
        if self.wardrobe_ref is not None:
            result["wardrobe_item_id"] = str(self.wardrobe_item_id or "")
            result["wardrobe_item_name"] = str(self.wardrobe_item_name or "")
            result["wardrobe_reference_count"] = 1
        else:
            result["wardrobe_reference_count"] = 0
        return result


def select_wardrobe_selfie_references(
    persona_ref: Optional[ImageReference],
    wardrobe_ref: Optional[ImageReference],
    *,
    wardrobe_item_id: str = "",
    wardrobe_item_name: str = "",
) -> Optional[CosReferenceSelection]:
    """Build the stable identity + wardrobe order for ordinary selfies."""
    if wardrobe_ref is None:
        return None
    identity = persona_ref if persona_ref and getattr(persona_ref, "data", None) else None
    raw_refs = ([identity] if identity else []) + [wardrobe_ref]
    ordered = dedupe_image_references(raw_refs)
    if identity is not None:
        ordered = [identity] + [
            ref for ref in ordered if content_digest(ref.data) != content_digest(identity.data)
        ]
    selected_identity = ordered[0] if identity is not None and ordered else None
    rest = ordered[1:] if selected_identity is not None else ordered
    wardrobe_digest = content_digest(wardrobe_ref.data)
    wardrobe_selected = next((ref for ref in rest if content_digest(ref.data) == wardrobe_digest), None)
    if wardrobe_selected is None and selected_identity is None and ordered:
        wardrobe_selected = next((ref for ref in ordered if content_digest(ref.data) == wardrobe_digest), None)
    extras_without_wardrobe = [
        ref for ref in rest if wardrobe_selected is None or content_digest(ref.data) != content_digest(wardrobe_selected.data)
    ]
    roles: Dict[str, int] = {}
    if selected_identity is not None:
        roles["persona"] = 1
    if wardrobe_selected is not None:
        roles["wardrobe"] = 1
    return CosReferenceSelection(
        identity_ref=selected_identity,
        extra_refs=extras_without_wardrobe,
        identity_source="persona" if selected_identity is not None else "none",
        raw_total_count=len(raw_refs),
        deduplicated_total_count=len(ordered),
        duplicate_count=max(0, len(raw_refs) - len(ordered)),
        roles=roles,
        wardrobe_ref=wardrobe_selected,
        wardrobe_item_id=str(wardrobe_item_id or "").strip(),
        wardrobe_item_name=str(wardrobe_item_name or "").strip(),
    )


def content_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def dedupe_image_references(refs: Sequence[ImageReference]) -> List[ImageReference]:
    result: List[ImageReference] = []
    seen: Set[str] = set()
    for ref in refs:
        if not ref or not getattr(ref, "data", None):
            continue
        digest = content_digest(ref.data)
        if digest in seen:
            continue
        seen.add(digest)
        result.append(ref)
    return result


def _cos_identity_intent(action: str) -> Tuple[bool, bool]:
    compact = re.sub(r"\s+", "", str(action or "")).lower()
    message_intent = any(
        phrase in compact
        for phrase in (
            "以附图人物脸为准",
            "按这张图本人生成",
            "附图作为本人参考",
        )
    )
    persona_intent = any(
        phrase in compact
        for phrase in (
            "保持当前形象脸",
            "按形象设置的人脸",
        )
    )
    return message_intent, persona_intent


def select_cos_references(
    persona_ref: Optional[ImageReference],
    message_refs: Sequence[ImageReference],
    *,
    action: str = "",
    failed_count: int = 0,
    prefer_message_identity: bool = False,
) -> CosReferenceSelection:
    """Choose the COS identity image and preserve a stable request order.

    This function only assigns roles and removes byte-identical duplicates. It
    deliberately does not infer identity from filenames, URLs, or image data.
    """
    message = [ref for ref in message_refs if ref and getattr(ref, "data", None)]
    use_message_identity, keep_persona_identity = _cos_identity_intent(action)
    identity: Optional[ImageReference]
    source: str
    if prefer_message_identity and message:
        identity, source = message[0], "message"
        raw_extras = message[1:]
    elif persona_ref and message and use_message_identity and not keep_persona_identity:
        identity, source = message[0], "message"
        raw_extras = message[1:]
    elif persona_ref:
        identity, source = persona_ref, "persona"
        raw_extras = message
    elif message:
        identity, source = message[0], "message"
        raw_extras = message[1:]
    else:
        identity, source = None, "none"
        raw_extras = []

    raw_refs = ([identity] if identity else []) + raw_extras
    ordered = dedupe_image_references(raw_refs)
    if identity is not None:
        # The identity object is always retained as the first item, even when
        # an equivalent image appeared in the user's references.
        ordered = [identity] + [ref for ref in ordered if content_digest(ref.data) != content_digest(identity.data)]
    selected_identity = ordered[0] if identity is not None and ordered else None
    extras = ordered[1:] if selected_identity is not None else ordered
    role_counts: Dict[str, int] = {}
    if source != "none":
        role_counts[source] = 1
    if message:
        role_counts["message"] = len(message)
    return CosReferenceSelection(
        identity_ref=selected_identity,
        extra_refs=extras,
        identity_source=source,
        raw_total_count=len(raw_refs),
        deduplicated_total_count=len(ordered),
        duplicate_count=max(0, len(raw_refs) - len(ordered)),
        roles=role_counts,
        failed_count=max(0, int(failed_count or 0)),
    )


def select_group_references(
    persona_ref: Optional[ImageReference],
    message_refs: Sequence[ImageReference],
    *,
    failed_count: int = 0,
) -> CosReferenceSelection:
    """Keep the configured persona as AI identity for group selfies.

    Unlike COS, an attached/quoted image in a group selfie is always a
    companion object. It must never become the AI identity merely because no
    persona image is configured.
    """
    message = [ref for ref in message_refs if ref and getattr(ref, "data", None)]
    identity = persona_ref if persona_ref and getattr(persona_ref, "data", None) else None
    raw_refs = ([identity] if identity else []) + message
    ordered = dedupe_image_references(raw_refs)
    if identity is not None:
        identity_digest = content_digest(identity.data)
        ordered = [identity] + [ref for ref in ordered if content_digest(ref.data) != identity_digest]
        extras = ordered[1:]
        source = "persona"
    else:
        extras = ordered
        source = "none"
    roles: Dict[str, int] = {}
    if identity is not None:
        roles["persona"] = 1
    if message:
        roles["message"] = len(message)
    return CosReferenceSelection(
        identity_ref=identity,
        extra_refs=extras,
        identity_source=source,
        raw_total_count=len(raw_refs),
        deduplicated_total_count=len(ordered),
        duplicate_count=max(0, len(raw_refs) - len(ordered)),
        roles=roles,
        failed_count=max(0, int(failed_count or 0)),
    )


def normalize_source_items(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        urls = extract_image_urls(text)
        return urls or [text]
    if isinstance(raw, dict):
        for key in ("url", "path", "file", "file_path", "image", "src", "name"):
            items = normalize_source_items(raw.get(key))
            if items:
                return items
        return []
    if isinstance(raw, (bytes, bytearray)):
        return []
    if isinstance(raw, Iterable):
        items: List[str] = []
        for value in raw:
            items.extend(normalize_source_items(value))
        return items
    text = str(raw).strip()
    return [text] if text else []


def _component_type_name(obj: Any) -> str:
    return str(type(obj).__name__ or "")


def _looks_like_forward_or_quote(obj: Any) -> bool:
    name = _component_type_name(obj)
    if name in FORWARD_TYPE_NAMES:
        return True
    lowered = name.lower()
    return any(token in lowered for token in ("forward", "node", "quote", "reply", "merge"))


def _message_field(obj: Any, key: str) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _mention_ids(obj: Any) -> List[str]:
    return unique([
        str(value).strip()
        for key in ("qq", "id", "user_id", "member_openid", "user_openid")
        if (value := _message_field(obj, key)) is not None and str(value).strip()
    ])


def sender_avatar_source(event: Any) -> str:
    """Use current-author avatar metadata; QQ openids are not numeric UINs."""
    message_obj = _message_field(event, "message_obj")
    roots = (event, message_obj, _message_field(event, "raw_message"),
             _message_field(message_obj, "raw_message"))
    for root in roots:
        for owner in (root, _message_field(root, "raw_data")):
            for key in ("author", "sender"):
                author = _message_field(owner, key)
                source = _message_field(author, "avatar") or _message_field(author, "avatar_url")
                if source:
                    return str(source).strip()
    from ..core.utils import event_user_id

    identity = event_user_id(event)
    if identity.isdigit():
        return f"https://q4.qlogo.cn/headimg_dl?dst_uin={identity}&spec=640"
    return ""


def extract_structured_image_sources(
    event: Any,
    *,
    include_at_avatar: bool = False,
    include_image_alternates: bool = False,
    at_avatar_filter_ids: Optional[Sequence[str]] = None,
    allow_sender_avatar: bool = False,
) -> Dict[str, List[str]]:
    """Walk event tree and bucket image sources by role.

    Most callers only need one source per image.  Prompt lookup can opt into
    both ``path`` and ``url`` because adapters sometimes expose a transcoded
    local copy alongside the original remote image.
    """

    buckets: Dict[str, List[str]] = {
        "message": [],
        "quote": [],
        "forward": [],
        "at_avatar": [],
    }
    visited: Set[int] = set()
    avatar_sources: Dict[str, str] = {}
    command_mentions = extract_command_mention_ids(event) if include_at_avatar else None
    filter_avatars = at_avatar_filter_ids is not None
    blocked_avatar_ids = {str(value).strip() for value in (at_avatar_filter_ids or [])}
    if filter_avatars:
        blocked_avatar_ids.update({"qq_official", "unknown_selfid"})
    message_obj = getattr(event, "message_obj", None)
    roots = (event, message_obj, getattr(event, "raw_message", None), _message_field(message_obj, "raw_message"))
    if filter_avatars and not allow_sender_avatar:
        # QQ exposes the sender's account id and openid under different fields.
        # Only current-message authors are aliases; quoted authors are not.
        for root in roots:
            for owner in (root, _message_field(root, "raw_data")):
                for key in ("author", "sender"):
                    blocked_avatar_ids.update(_mention_ids(_message_field(owner, key)))

    def add_at_avatar(mention: Any) -> None:
        if not include_at_avatar:
            return
        ids = _mention_ids(mention)
        if not ids or "all" in ids:
            return
        if filter_avatars and (command_mentions is None or allow_sender_avatar) and (
            _message_field(mention, "is_you") is True
            or any(value in blocked_avatar_ids for value in ids)
        ):
            blocked_avatar_ids.update(ids)
        avatar = str(_message_field(mention, "avatar") or _message_field(mention, "avatar_url") or "").strip()
        source = avatar or f"https://q4.qlogo.cn/headimg_dl?dst_uin={ids[0]}&spec=640"
        for value in ids:
            if avatar or value not in avatar_sources:
                avatar_sources[value] = source

    def search_field(key: Any, value: Any, role: str, depth: int) -> None:
        key_l = str(key).lower()
        if key_l == "mentions":
            if role == "message" or command_mentions is None:
                for mention in value if isinstance(value, (list, tuple)) else []:
                    add_at_avatar(mention)
            return
        if key_l in IMAGE_SOURCE_METADATA_FIELDS:
            return
        child_role = "quote" if key_l in {"quote", "reply", "source"} else role
        search(value, child_role, depth)

    def add(role: str, value: Any) -> None:
        text = str(value or "").strip()
        if text:
            buckets.setdefault(role, []).append(text)

    def search(obj: Any, role: str, depth: int = 0) -> None:
        if obj is None or depth > 12 or id(obj) in visited:
            return
        visited.add(id(obj))
        obj_type = _component_type_name(obj)

        # ``raw_message`` is the OneBot event dict.  AstrBot normally turns
        # it into components, but older/failing reply conversions can leave
        # only these protocol dictionaries available.
        if isinstance(obj, Mapping):
            if str(obj.get("type") or "").lower() in {"at", "atsomeone"}:
                if role == "message" or command_mentions is None:
                    add_at_avatar(obj.get("data") if isinstance(obj.get("data"), Mapping) else obj)
                return
            if str(obj.get("type") or "").lower() == "image":
                data = obj.get("data") if isinstance(obj.get("data"), Mapping) else obj
                raw_candidates = [data.get(key) for key in ("path", "file", "file_path", "url")]
                candidates = []
                for value in raw_candidates:
                    text = str(value or "").strip()
                    if text and text not in candidates:
                        candidates.append(text)
                local = [value for value in candidates if not value.lower().startswith(("http://", "https://"))]
                remote = [value for value in candidates if value.lower().startswith(("http://", "https://"))]
                for value in ([*local, *remote] if include_image_alternates else [*local, *remote][:1]):
                    add(role, value)
                return
            for key, value in obj.items():
                search_field(key, value, role, depth + 1)
            return

        if obj_type == "Image":
            # AstrBot's Image model declares ``path`` with an empty default,
            # while QQ adapters often put the usable local file in ``file``.
            # Gather every representation and prefer local/inline data over a
            # remote URL, otherwise prompt lookup can hash a transcoded URL.
            raw_candidates: List[Any] = []
            for attr in ("path", "file", "file_path", "url"):
                try:
                    value = getattr(obj, attr, None)
                except Exception:
                    value = None
                if value:
                    raw_candidates.append(value)
            candidates: List[Any] = []
            for value in raw_candidates:
                text = str(value).strip()
                if text and text not in candidates:
                    candidates.append(text)
            local = [
                value
                for value in candidates
                if not value.lower().startswith(("http://", "https://"))
            ]
            remote = [
                value
                for value in candidates
                if value.lower().startswith(("http://", "https://"))
            ]
            candidates = [*local, *remote]
            for value in (candidates if include_image_alternates else candidates[:1]):
                add(role, value)
            return

        if obj_type == "Plain":
            text = str(getattr(obj, "text", "") or "")
            for url in extract_image_urls(text):
                add(role, url)
            return

        if obj_type in {"At", "AtSomeone"}:
            if role == "message" or command_mentions is None:
                add_at_avatar(obj)
            return

        if isinstance(obj, str):
            for url in extract_image_urls(obj):
                add(role, url)
            return

        if isinstance(obj, (list, tuple, set)):
            for item in obj:
                next_role = "forward" if role == "forward" or _looks_like_forward_or_quote(item) else role
                search(item, next_role, depth + 1)
            return

        next_role = "forward" if _looks_like_forward_or_quote(obj) else role
        if obj_type in {"Reply", "Quote"} or "quote" in obj_type.lower() or "reply" in obj_type.lower():
            next_role = "quote" if role == "message" else role

        attrs: List[str] = []
        if hasattr(obj, "__dict__"):
            attrs.extend(vars(obj).keys())
        if hasattr(obj, "__slots__"):
            attrs.extend(list(getattr(obj, "__slots__", []) or []))
        blocked = {"context", "star", "bot", "provider", "session", "config", "plugin_config", "logger"}
        for key in set(attrs) - blocked:
            try:
                child = getattr(obj, key)
            except Exception:
                continue
            search_field(key, child, next_role, depth + 1)

    search(message_obj, "message")
    quote_obj = getattr(message_obj, "quote", None) if message_obj is not None else None
    if quote_obj:
        search(quote_obj, "quote")
    search(getattr(event, "message", None), "message")
    search(getattr(event, "raw_message", None), "message")
    if command_mentions is not None:
        buckets["at_avatar"] = unique([
            avatar_sources.get(identity) or f"https://q4.qlogo.cn/headimg_dl?dst_uin={identity}&spec=640"
            for identity in command_mentions
            if identity not in {"all", "qq_official", "unknown_selfid"}
        ])
    else:
        buckets["at_avatar"] = unique([
            source for identity, source in avatar_sources.items()
            if not filter_avatars or identity not in blocked_avatar_ids
        ])
        if filter_avatars:
            buckets["at_avatar"] = filter_bot_avatar_sources(buckets["at_avatar"], list(blocked_avatar_ids))

    # Legacy results have no mention provenance and must not reintroduce a
    # filtered or replaced avatar as an ordinary message image.
    legacy = extract_image_sources_from_event(event, include_at_avatar=False)
    known = {item for values in buckets.values() for item in values}
    for item in legacy:
        if item not in known:
            buckets["message"].append(item)

    return {key: unique(values) for key, values in buckets.items()}


def filter_bot_avatar_sources(sources: Sequence[str], bot_ids: Sequence[str]) -> List[str]:
    ids = {str(item).strip() for item in bot_ids if str(item).strip()}
    if not ids:
        return list(sources)
    filtered: List[str] = []
    for source in sources:
        text = str(source or "").strip()
        if not text:
            continue
        try:
            parsed = urlparse(text)
        except Exception:
            filtered.append(text)
            continue
        if "qlogo.cn" not in parsed.netloc.lower():
            filtered.append(text)
            continue
        params = parse_qs(parsed.query)
        hit = False
        for key in ("dst_uin", "uin", "nk", "qq", "user_id"):
            for value in params.get(key, []):
                if str(value).strip() in ids:
                    hit = True
                    break
            if hit:
                break
        if hit:
            continue
        filtered.append(text)
    return filtered


async def resolve_onebot_image_source(event: Any, source: str) -> List[str]:
    """Resolve a OneBot image identifier through AstrBot's bound bot API.

    AstrBot's aiocqhttp adapter keeps ``Image.file`` as the protocol file id
    and exposes the downloadable URL separately.  ``get_image`` is the only
    adapter-level way to recover a local/original file when that id is not a
    filesystem path.  This is deliberately best-effort and returns all useful
    fields so callers can try local bytes before a remote URL.
    """
    value = str(source or "").strip()
    lower = value.lower()
    if (
        not value
        or lower.startswith(("http://", "https://", "file://", "data:", "base64://"))
        or os.path.exists(value)
    ):
        return []

    bot = getattr(event, "bot", None)
    api = getattr(bot, "api", None)
    call_action = getattr(api, "call_action", None)
    if not callable(call_action):
        call_action = getattr(bot, "call_action", None)
    if not callable(call_action):
        return []

    resolved: List[str] = []
    for params in (
        {"file": value},
        {"file_id": value},
        {"id": value},
        {"image": value},
    ):
        try:
            result = await call_action("get_image", **params)
        except Exception:
            continue
        payload = result.get("data") if isinstance(result, dict) and isinstance(result.get("data"), dict) else result
        if not isinstance(payload, dict):
            continue
        for key in ("file", "path", "file_path", "url"):
            candidate = payload.get(key)
            if isinstance(candidate, str) and candidate.strip() and candidate.strip() not in resolved:
                resolved.append(candidate.strip())
        if resolved:
            break
    return resolved


async def download_sources_as_references(
    sources: Sequence[str],
    session: Any,
    *,
    max_bytes: int,
    failure_reasons: Optional[List[str]] = None,
    max_dimension: int = DEFAULT_MAX_IMAGE_DIMENSION,
    max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
    max_frames: int = DEFAULT_MAX_ANIMATION_FRAMES,
    extract_animation_frame: bool = True,
) -> Tuple[List[ImageReference], int]:
    refs: List[ImageReference] = []
    failed = 0
    seen: Set[str] = set()

    async def fetch_one(source: str) -> tuple[Optional[Tuple[bytes, str]], List[str]]:
        local_failure_reasons: List[str] = []
        fetched = await fetch_image_source(
            source,
            session,
            max_bytes=max_bytes,
            failure_reasons=local_failure_reasons,
            max_dimension=max_dimension,
            max_pixels=max_pixels,
            max_frames=max_frames,
            allow_animation_reference_frame=extract_animation_frame,
        )
        return fetched, local_failure_reasons

    def prepare_reference(data: bytes, mime: str, source: str):
        source_url = str(source or "").strip()
        frame_index = reference_animation_frame_index(data, mime) if extract_animation_frame else None
        if frame_index is not None:
            try:
                from PIL import Image

                with Image.open(BytesIO(data)) as image:
                    image.seek(frame_index)
                    with image.convert("RGBA") as frame:
                        output = BytesIO()
                        frame.save(output, format="PNG")
                        data = output.getvalue()
            except Exception:
                return None, "invalid_or_unreadable"
            if len(data) > max_bytes:
                return None, "too_large"
            mime, source_url = "image/png", ""
        return (ImageReference(
            data=data,
            mime_type=normalize_image_mime(mime or detect_mime_by_bytes(data)),
            source_url=source_url,
        ), content_digest(data)), ""

    for offset in range(0, len(sources), IMAGE_DOWNLOAD_CONCURRENCY):
        batch = sources[offset:offset + IMAGE_DOWNLOAD_CONCURRENCY]
        results = await gather_cancel_on_error(fetch_one(source) for source in batch)
        for source, (fetched, source_failures) in zip(batch, results):
            if failure_reasons is not None:
                for reason in source_failures:
                    if reason not in failure_reasons:
                        failure_reasons.append(reason)
            if not fetched:
                failed += 1
                continue
            data, mime = fetched
            if not data:
                failed += 1
                continue
            prepared, reason = await asyncio.to_thread(prepare_reference, data, mime, source)
            if prepared is None:
                failed += 1
                if failure_reasons is not None and reason not in failure_reasons:
                    failure_reasons.append(reason)
                continue
            reference, digest = prepared
            if digest in seen:
                continue
            seen.add(digest)
            refs.append(reference)
    return refs, failed


class ReferenceCollector:
    """Collect and role-tag reference images for Selfie Image commands/tools."""

    def __init__(
        self,
        *,
        max_bytes: int,
        bot_ids: Optional[Sequence[str]] = None,
        at_avatar_filter_ids: Optional[Sequence[str]] = None,
        filter_at_avatars: bool = True,
        allow_sender_avatar: bool = False,
        persona_path: str = "",
        context_sources: Optional[Sequence[str]] = None,
        extra_sources: Optional[Sequence[str]] = None,
        forward_sources: Optional[Sequence[str]] = None,
        include_at_avatar: bool = False,
        include_persona: bool = False,
        allow_context_fallback: bool = False,
        context_hint: str = "",
        looks_like_context_ref=None,
        include_image_alternates: bool = False,
        max_dimension: int = DEFAULT_MAX_IMAGE_DIMENSION,
        max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
        max_frames: int = DEFAULT_MAX_ANIMATION_FRAMES,
    ) -> None:
        self.max_bytes = max(1024, int(max_bytes or 10 * 1024 * 1024))
        self.bot_ids = list(bot_ids or [])
        self.at_avatar_filter_ids = list(at_avatar_filter_ids or [])
        self.filter_at_avatars = bool(filter_at_avatars)
        self.allow_sender_avatar = bool(allow_sender_avatar)
        self.persona_path = str(persona_path or "").strip()
        self.context_sources = list(context_sources or [])
        self.extra_sources = list(extra_sources or [])
        self.forward_sources = [
            str(source).strip() for source in (forward_sources or [])
            if str(source).strip()
        ]
        self.include_at_avatar = bool(include_at_avatar)
        self.include_persona = bool(include_persona)
        self.allow_context_fallback = bool(allow_context_fallback)
        self.context_hint = str(context_hint or "")
        self.looks_like_context_ref = looks_like_context_ref
        self.include_image_alternates = bool(include_image_alternates)
        self.max_dimension = max(256, int(max_dimension or DEFAULT_MAX_IMAGE_DIMENSION))
        self.max_pixels = max(1_048_576, int(max_pixels or DEFAULT_MAX_IMAGE_PIXELS))
        self.max_frames = max(1, int(max_frames or DEFAULT_MAX_ANIMATION_FRAMES))

    def collect_source_buckets(self, event: Any) -> Dict[str, List[str]]:
        buckets = extract_structured_image_sources(
            event,
            include_at_avatar=self.include_at_avatar,
            include_image_alternates=self.include_image_alternates,
            at_avatar_filter_ids=[*self.bot_ids, *self.at_avatar_filter_ids] if self.filter_at_avatars else None,
            allow_sender_avatar=self.allow_sender_avatar,
        )
        total = sum(len(values) for values in buckets.values())
        if (
            total == 0
            and self.allow_context_fallback
            and callable(self.looks_like_context_ref)
            and self.looks_like_context_ref(self.context_hint)
        ):
            buckets["context"] = list(self.context_sources)
        else:
            buckets.setdefault("context", [])

        if self.forward_sources:
            buckets["forward"] = unique([
                *(buckets.get("forward") or []),
                *self.forward_sources,
            ])
        buckets["extra"] = normalize_source_items(self.extra_sources)
        if self.include_persona and self.persona_path:
            buckets["persona"] = [self.persona_path]
        else:
            buckets["persona"] = []
        return buckets

    async def collect(self, event: Any, session: Any) -> CollectedReferences:
        buckets = self.collect_source_buckets(event)
        collected = CollectedReferences()
        failure_reasons: List[str] = []
        download_elapsed = 0.0
        role_order = ("message", "quote", "forward", "at_avatar", "context", "extra", "persona")
        for role in role_order:
            sources = list(buckets.get(role) or [])
            if not sources:
                continue
            download_started = time.monotonic()
            if self.include_image_alternates:
                expanded: List[str] = []
                for source in sources:
                    expanded.append(source)
                    expanded.extend(await resolve_onebot_image_source(event, source))
                sources = unique(expanded)
            collected.source_count += len(sources)
            try:
                refs, failed = await download_sources_as_references(
                    sources,
                    session,
                    max_bytes=self.max_bytes,
                    failure_reasons=failure_reasons,
                    max_dimension=self.max_dimension,
                    max_pixels=self.max_pixels,
                    max_frames=self.max_frames,
                    # Prompt lookup needs original bytes to match image digests.
                    extract_animation_frame=not self.include_image_alternates,
                )
            finally:
                download_elapsed += max(0.0, time.monotonic() - download_started)
            collected.failed_count += failed
            setattr(collected, role if hasattr(collected, role) else "extra", refs)
            collected.roles[role] = len(refs)
        # ensure attributes always lists
        collected.message = list(collected.message)
        collected.quote = list(collected.quote)
        collected.forward = list(collected.forward)
        collected.at_avatar = list(collected.at_avatar)
        collected.context = list(collected.context)
        collected.extra = list(collected.extra)
        collected.persona = list(collected.persona)
        collected.failure_reasons = failure_reasons
        collected.download_elapsed_seconds = round(download_elapsed, 3)
        return collected
