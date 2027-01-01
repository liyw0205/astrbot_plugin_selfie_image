"""Bounded, ordered quote/forward material extraction; no downloads or LLM calls.

``resolve_forward_materials(event)`` expands OneBot reply IDs with ``get_msg``
and forward resource IDs with ``get_forward_msg``. ``parse_forward_materials``
is the pure, already-expanded counterpart. Both return the same model and fail
explicitly rather than returning a truncated or partially resolved transcript.
Message indices are 1-based depth-first *message* order, not image order. A
container with no own material is not a message; an empty leaf node still is.
"""

from __future__ import annotations

import asyncio
import html
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Generator


class ForwardMaterialError(ValueError):
    """User-displayable failure, with a stable machine-readable ``code``."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class MessageMaterial:
    index: int
    path: tuple[int, ...]
    text: str = ""
    image_sources: list[str] = field(default_factory=list)
    image_groups: list[list[str]] = field(default_factory=list)

    @property
    def sources(self) -> list[str]:
        return list(self.image_sources)


@dataclass
class ForwardMaterials:
    messages: list[MessageMaterial] = field(default_factory=list)
    is_forward: bool = False
    quote_requested: bool = False

    @property
    def text(self) -> str:
        return "\n\n".join(
            f"[消息 {message.index}]\n{message.text}" for message in self.messages if message.text
        )

    @property
    def image_sources(self) -> list[str]:
        return list(dict.fromkeys(source for message in self.messages for source in message.image_sources))

    @property
    def has_material(self) -> bool:
        return any(message.text or message.image_sources for message in self.messages)

    def select(self, index: int | None = None) -> ForwardMaterials:
        """Select a message without renumbering it or losing its provenance."""
        if index is None:
            return self
        if isinstance(index, bool) or not isinstance(index, int) or not 1 <= index <= len(self.messages):
            raise ForwardMaterialError("index_out_of_range", f"消息序号越界：共有 {len(self.messages)} 条消息，请选择 1 至 {len(self.messages)}。")
        message = self.messages[index - 1]
        if not message.text and not message.image_sources:
            raise ForwardMaterialError("no_material", f"第 {index} 条消息没有可读取的文字或图片。")
        return ForwardMaterials([message], self.is_forward, self.quote_requested)


def parse_reverse_arguments(argument: str) -> tuple[int | None, str]:
    """Recognize only a standalone leading decimal selector; preserve the rest.

    ``3 保留头饰`` -> ``(3, '保留头饰')``; ``3girls`` and six-character
    image codes remain ordinary text. Zero/negative integer selectors fail.
    """
    text = str(argument or "").strip()
    match = re.match(r"^([+-]?[0-9]+)(?:\s+|$)", text)
    if not match:
        return None, text
    token = match.group(1)
    if len(token.lstrip("+-")) > 9:
        raise ForwardMaterialError("invalid_index", "消息序号过大，请输入有效的正整数。")
    index = int(token)
    if index < 1:
        raise ForwardMaterialError("invalid_index", "消息序号必须从 1 开始。")
    return index, text[match.end():].strip()


def _get(value: Any, key: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


def _kind(value: Any) -> str:
    name = str(_get(value, "type") or type(value).__name__).lower().split(".")[-1]
    if name in {"reply", "quote"} or name.endswith(("reply", "quote")):
        return "reply"
    if name in {"node", "nodes", "forward", "forwardmessage", "mergedforward"}:
        return "nodes" if name == "nodes" else "node" if name == "node" else "forward"
    if name in {"json", "jsonmessage"}:
        return "json"
    return name


def _data(value: Any) -> Any:
    data = _get(value, "data")
    return data if isinstance(data, Mapping) else value


def _body(value: Any) -> Any:
    """Read message fields in protocol order, never author/avatar metadata."""
    for owner in (value, _data(value)):
        for key in ("nodes", "content", "message", "chain", "messages"):
            body = _get(owner, key)
            if body is not None and body != "" and body != []:
                return body
    return None


def _resource_id(value: Any, *, reply: bool = False) -> str:
    keys = ("id", "message_id", "msg_id") if reply else ("id", "res_id", "forward_id")
    for owner in (_data(value), value):
        for key in keys:
            raw = _get(owner, key)
            if raw is not None and not isinstance(raw, (Mapping, list, tuple, bool)) and str(raw).strip():
                return str(raw).strip()
    if not reply:
        resid = _json_forward_resid(value)
        if resid:
            return resid
    return ""


def _json_payload(value: Any) -> dict | None:
    """Parse a OneBot/Ark ``json`` message segment's card payload."""
    for owner in (_data(value), value):
        raw = _get(owner, "data")
        if isinstance(raw, Mapping):
            if raw.get("app") or _get(_get(raw, "meta"), "detail"):
                return dict(raw)
            continue
        if isinstance(raw, str) and raw.strip().startswith("{"):
            text = html.unescape(raw.strip())
            try:
                parsed = json.loads(text)
            except Exception:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def _json_forward_resid(value: Any) -> str:
    """Extract ``meta.detail.resid`` from a QQ multimsg JSON card."""
    payload = _json_payload(value)
    if not payload:
        return ""
    app = str(payload.get("app") or "").lower()
    meta = payload.get("meta") if isinstance(payload.get("meta"), Mapping) else {}
    detail = meta.get("detail") if isinstance(meta.get("detail"), Mapping) else {}
    resid = str(detail.get("resid") or "").strip()
    if resid and ("multimsg" in app or detail.get("source") or detail.get("summary")):
        return resid
    return ""


def _unpack(payload: Any, action: str) -> Any:
    """Accept direct and repeatedly data-wrapped OneBot API responses."""
    for _ in range(8):
        if not isinstance(payload, Mapping):
            break
        status = payload.get("status")
        retcode = payload.get("retcode")
        if status == "failed" or (retcode is not None and str(retcode) != "0"):
            raise ForwardMaterialError("unavailable", "引用或转发聊天记录已失效，平台无法读取。")
        keys = ("messages", "message", "nodes", "content") if action == "get_forward_msg" else ("message", "content")
        for key in keys:
            if key in payload and payload[key] is not None:
                return payload[key]
        nested = payload.get("data")
        if nested is payload or nested is None:
            break
        payload = nested
    if isinstance(payload, (list, tuple, str)):
        return payload
    raise ForwardMaterialError("invalid_payload", "平台返回的引用或转发聊天记录格式无法识别。")


@dataclass(frozen=True)
class _Request:
    action: str
    resource_id: str


class _Parser:
    def __init__(self, event: Any, *, max_depth: int = 12, max_messages: int = 100,
                 max_chars: int = 24000, max_sources: int = 64, max_segments: int = 4096,
                 max_api_calls: int = 32, timeout: float = 5):
        self.event = event
        self.max_depth = max_depth
        self.max_messages = max_messages
        self.max_chars = max_chars
        self.max_sources = max_sources
        self.max_segments = max_segments
        self.max_api_calls = max_api_calls
        self.timeout = timeout
        if any(isinstance(n, bool) or not isinstance(n, int) or n < 1 for n in
               (max_depth, max_messages, max_chars, max_sources, max_segments, max_api_calls)) or timeout <= 0:
            raise ValueError("Material limits and timeout must be positive")
        self.result = ForwardMaterials()
        self.characters = self.sources = self.segments = 0
        self.active_objects: set[int] = set()
        self.active_requests: set[tuple[str, str]] = set()

    def guard(self, depth: int) -> None:
        if depth > self.max_depth:
            raise ForwardMaterialError("depth_limit", f"转发记录嵌套超过 {self.max_depth} 层，请选择更小的记录。")
        self.segments += 1
        if self.segments > self.max_segments:
            raise ForwardMaterialError("segment_limit", f"转发记录内容超过 {self.max_segments} 个片段，请分批提供。")

    def add(self, text: str, sources: list[str], path: tuple[int, ...]) -> None:
        text = text.strip()
        sources = list(dict.fromkeys(sources))
        if len(self.result.messages) >= self.max_messages:
            raise ForwardMaterialError("message_limit", f"转发记录超过 {self.max_messages} 条消息，请分批提供。")
        self.characters += len(text)
        self.sources += len(sources)
        if self.characters > self.max_chars:
            raise ForwardMaterialError("text_limit", f"转发记录文字超过 {self.max_chars} 字符，请分批提供，未截断材料。")
        if self.sources > self.max_sources:
            raise ForwardMaterialError("image_limit", f"转发记录图片来源超过 {self.max_sources} 个，请分批提供，未忽略图片。")
        self.result.messages.append(MessageMaterial(
            len(self.result.messages) + 1, path, text, sources,
            [[source] for source in sources],
        ))

    def candidates(self, value: Any, depth: int = 0, active: set[int] | None = None) -> list[Any]:
        self.guard(depth)
        if value is None or isinstance(value, (str, bytes, int, float, bool)):
            return []
        active = set() if active is None else active
        if id(value) in active:
            raise ForwardMaterialError("cycle", "引用或转发记录存在循环，无法安全展开。")
        active.add(id(value))
        try:
            if _kind(value) in {"reply", "forward", "nodes", "node", "json"}:
                return [value]
            children = list(value) if isinstance(value, (list, tuple)) else [
                _get(value, key) for key in ("message", "content", "quote", "reply", "raw_data", "data")
            ]
            return [found for child in children if child is not None
                    for found in self.candidates(child, depth + 1, active)]
        finally:
            active.remove(id(value))

    def forward_hint(self, value: Any, depth: int = 0) -> bool:
        if depth > self.max_depth or value is None:
            return False
        if _kind(value) in {"forward", "nodes", "node"}:
            return True
        if _kind(value) == "json":
            return bool(_json_forward_resid(value))
        if _kind(value) == "reply":
            return self.forward_hint(_body(value), depth + 1)
        if isinstance(value, (list, tuple)):
            return any(self.forward_hint(child, depth + 1) for child in value)
        return False

    def run(self) -> Generator[_Request, Any, ForwardMaterials]:
        message_obj = _get(self.event, "message_obj")
        roots = [_get(message_obj, key) for key in ("message", "quote", "reply")]
        roots.extend((_get(self.event, "message"), _get(message_obj, "raw_message"), _get(self.event, "raw_message")))
        # Use one canonical representation. Raw protocol and converted
        # components often describe the *same* message, not two messages.
        groups = [self.candidates(root) for root in roots if root is not None]
        groups = [group for group in groups if group]
        if not groups:
            return self.result
        selected = next((group for group in groups if any(self.forward_hint(item) for item in group)), None)
        if selected is None:
            selected = next((group for group in groups if any(_body(item) is not None or _get(item, "message_str") for item in group)), groups[0])
        for index, candidate in enumerate(selected, 1):
            self.result.quote_requested |= _kind(candidate) == "reply"
            yield from self.walk(candidate, (index,), 0)
        if not self.result.has_material:
            raise ForwardMaterialError("no_material", "引用或转发聊天记录没有可读取的文字或图片。")
        return self.result

    def remote(self, action: str, resource_id: str, path: tuple[int, ...], depth: int) -> Generator:
        if not resource_id:
            raise ForwardMaterialError("missing_id", "引用或转发记录未提供有效的平台 ID，无法展开。")
        key = (action, resource_id)
        if key in self.active_requests:
            raise ForwardMaterialError("cycle", "引用或转发记录的平台 ID 存在循环，无法安全展开。")
        self.active_requests.add(key)
        try:
            response = yield _Request(action, resource_id)
            body = _unpack(response, action)
            if action == "get_forward_msg":
                if not isinstance(body, (list, tuple)):
                    raise ForwardMaterialError("invalid_payload", "平台未返回完整的转发消息列表。")
                yield from self.forward(body, path, depth + 1)
            else:
                yield from self.message(body, path, depth + 1)
        finally:
            self.active_requests.remove(key)

    def walk(self, value: Any, path: tuple[int, ...], depth: int) -> Generator:
        self.guard(depth)
        kind = _kind(value)
        body = _body(value)
        if kind == "reply":
            self.result.quote_requested = True
            if body is None:
                fallback = str(_get(value, "message_str") or "").strip()
                if fallback:
                    self.add(fallback, [], path)
                else:
                    yield from self.remote("get_msg", _resource_id(value, reply=True), path, depth)
            else:
                yield from self.message(body, path, depth + 1, fallback=str(_get(value, "message_str") or ""))
        elif kind == "json":
            resid = _json_forward_resid(value)
            if resid:
                self.result.is_forward = True
                yield from self.remote("get_forward_msg", resid, path, depth)
            else:
                yield from self.message(body or [], path, depth + 1)
        elif kind in {"forward", "nodes"}:
            self.result.is_forward = True
            if body is None:
                yield from self.remote("get_forward_msg", _resource_id(value), path, depth)
            else:
                yield from self.forward(body, path, depth + 1)
        elif kind == "node":
            self.result.is_forward = True
            if body is None and _resource_id(value, reply=True):
                yield from self.remote("get_msg", _resource_id(value, reply=True), path, depth)
            else:
                yield from self.message(body or [], path, depth + 1)
        else:
            yield from self.message(value, path, depth + 1)

    def forward(self, body: Any, path: tuple[int, ...], depth: int) -> Generator:
        self.guard(depth)
        if not isinstance(body, (list, tuple)):
            body = _body(body)
        if not isinstance(body, (list, tuple)):
            raise ForwardMaterialError("invalid_payload", "转发聊天记录没有可识别的消息节点列表。")
        for index, node in enumerate(body, 1):
            if _kind(node) in {"reply", "forward", "nodes", "node"}:
                yield from self.walk(node, (*path, index), depth + 1)
            else:
                # OneBot get_forward_msg uses {sender, time, content}, without
                # a `type: node` discriminator on some implementations.
                yield from self.message(_body(node) if _body(node) is not None else node, (*path, index), depth + 1)

    def message(self, body: Any, path: tuple[int, ...], depth: int, fallback: str = "") -> Generator:
        texts: list[str] = []
        image_groups: list[list[str]] = []
        nested: list[Any] = []

        def collect(value: Any, level: int) -> None:
            self.guard(level)
            if value is None:
                return
            if isinstance(value, str):
                if value.strip():
                    # Raw CQ forward references must not become fake text.
                    parts = re.split(r"(\[CQ:(?:forward|image),[^\]]*\])", value)
                    for part in parts:
                        if part.startswith("[CQ:forward,"):
                            match = re.search(r"(?:,)(?:id|res_id)=([^,\]]+)", part)
                            nested.append({"type": "forward", "data": {"id": match.group(1) if match else ""}})
                        elif part.startswith("[CQ:image,"):
                            fields = dict(re.findall(r",([^,=]+)=([^,\]]*)", part))
                            group = list(dict.fromkeys(fields[key] for key in ("file", "url") if fields.get(key)))
                            if group:
                                image_groups.append(group)
                        else:
                            cleaned = re.sub(r"\[CQ:[^\]]*\]", "", part)
                            if cleaned.strip() not in {"图片", "[图片]", "图片消息", "语音", "文件", "表情"}:
                                texts.append(cleaned)
                return
            if isinstance(value, (bytes, int, float, bool)):
                return
            if id(value) in self.active_objects:
                raise ForwardMaterialError("cycle", "引用或转发记录存在循环，无法安全展开。")
            kind = _kind(value)
            if kind in {"forward", "node", "nodes"} or (kind == "json" and _json_forward_resid(value)):
                nested.append(value)
                return
            if kind == "reply":
                # A reply header inside a message is transport metadata, not
                # part of that message's material. Expanding it pulls older
                # quoted images into a pure-text quote and can fail the whole
                # command when that unrelated image has expired.
                return
            self.active_objects.add(id(value))
            try:
                if kind in {"plain", "text"} or kind.endswith("plain"):
                    collect(_get(_data(value), "text") or _get(value, "text") or "", level + 1)
                elif kind == "image" or kind.endswith("image"):
                    group: list[str] = []
                    for owner in (_data(value), value):
                        for key in ("path", "file", "file_path", "url"):
                            source = _get(owner, key)
                            if isinstance(source, str) and source.strip() and source.strip() not in group:
                                group.append(source.strip())
                    if group:
                        image_groups.append(group)
                elif isinstance(value, (list, tuple)):
                    for child in value:
                        collect(child, level + 1)
                elif _body(value) is not None:
                    collect(_body(value), level + 1)
            finally:
                self.active_objects.remove(id(value))

        collect(body, depth)
        text = "".join(texts).strip() or fallback.strip()
        sources = list(dict.fromkeys(source for group in image_groups for source in group))
        if text or image_groups or not nested:
            message_index = len(self.result.messages) + 1
            self.add(text, sources, path)
            self.result.messages[-1].image_groups = image_groups
        for index, child in enumerate(nested, 1):
            yield from self.walk(child, (*path, index), depth + 1)


def parse_forward_materials(event: Any, **limits: Any) -> ForwardMaterials:
    """Pure parsing; unresolved IDs raise ``unresolved_reference`` (no I/O)."""
    parser = _Parser(event, **limits)
    generator = parser.run()
    try:
        request = next(generator)
    except StopIteration as done:
        return done.value
    finally:
        generator.close()
    raise ForwardMaterialError("unresolved_reference", f"引用或转发记录尚未展开，需要平台 {request.action} 接口读取。")


async def resolve_forward_materials(event: Any, **limits: Any) -> ForwardMaterials:
    """Parse and fully expand IDs using the event's bot and self_id only.

    APIs are cached within this one resolution, bounded and never retried.
    A failure aborts the whole result; requirements cannot stand in for missing
    quote material. Empty ordinary events return an empty bundle for callers
    to handle normal attached-image/direct-text commands separately.
    """
    parser = _Parser(event, **limits)
    bot = _get(event, "bot")
    call_action = _get(bot, "call_action")
    if not callable(call_action):
        call_action = _get(_get(bot, "api"), "call_action")
    message_obj = _get(event, "message_obj")
    routing: dict[str, Any] = {}
    for owner in (_get(message_obj, "raw_message"), _get(event, "raw_message"), message_obj, event):
        identity = _get(owner, "self_id")
        if identity is not None and str(identity).strip():
            routing["self_id"] = identity
            break
    cache: dict[tuple[str, str], Any] = {}
    generator = parser.run()
    payload: Any = None
    try:
        while True:
            try:
                request = generator.send(payload)
            except StopIteration as done:
                return done.value
            if not callable(call_action):
                raise ForwardMaterialError("api_unavailable", "当前平台不支持读取未展开的引用或转发聊天记录。")
            key = (request.action, request.resource_id)
            if key not in cache:
                if len(cache) >= parser.max_api_calls:
                    raise ForwardMaterialError("api_limit", f"转发记录需要超过 {parser.max_api_calls} 次平台读取，请分批提供。")
                params: dict[str, Any] = {"id": request.resource_id}
                if request.action == "get_msg":
                    try:
                        params = {"message_id": int(request.resource_id)}
                    except ValueError:
                        raise ForwardMaterialError("invalid_id", "平台引用消息 ID 无效，无法读取原消息。") from None
                try:
                    cache[key] = await asyncio.wait_for(call_action(request.action, **params, **routing), parser.timeout)
                except asyncio.TimeoutError:
                    raise ForwardMaterialError("timeout", "读取引用或转发聊天记录超时，请稍后再试。") from None
                except Exception:
                    # Provider exceptions can contain credentials or response
                    # bodies; never expose them as user-facing material.
                    raise ForwardMaterialError("unavailable", "引用或转发聊天记录已失效，或平台无法读取。") from None
            payload = cache[key]
    finally:
        generator.close()


LLM_FORWARD_MATERIAL_ATTR = "_selfie_llm_forward_materials"


def forward_image_groups(material: ForwardMaterials | None) -> list[list[str]]:
    """Image source groups from already-expanded forward material."""
    groups: list[list[str]] = []
    for message in material.messages if material is not None else []:
        if message.image_groups:
            groups.extend([list(group) for group in message.image_groups if group])
        else:
            groups.extend([[source] for source in message.image_sources if source])
    return groups


def forward_image_sources(material: ForwardMaterials | None) -> list[str]:
    """One preferred source per forwarded image for reference collection.

    Forward parser groups contain alternates of the *same* image (file + url).
    Feeding every alternate into a non-alternate reference collector would
    download and pass the same picture twice.
    """
    chosen: list[str] = []
    for group in forward_image_groups(material):
        locals_first = [s for s in group if not str(s).lower().startswith(("http://", "https://"))]
        pick = locals_first[0] if locals_first else group[0]
        if pick not in chosen:
            chosen.append(pick)
    return chosen


def cached_forward_materials(event: Any) -> ForwardMaterials | None:
    """Return material already resolved for this event, without I/O."""
    try:
        value = getattr(event, LLM_FORWARD_MATERIAL_ATTR, None)
    except Exception:
        return None
    return value if isinstance(value, ForwardMaterials) else None


def _forward_material_hint(event: Any) -> bool:
    """Cheap structural check before asking the platform for forward content."""
    try:
        parser = _Parser(event)
        message_obj = _get(event, "message_obj")
        roots = [_get(message_obj, key) for key in ("message", "quote", "reply")]
        roots.extend((
            _get(event, "message"), _get(message_obj, "raw_message"),
            _get(event, "raw_message"),
        ))
        for root in roots:
            if root is None:
                continue
            for candidate in parser.candidates(root):
                if parser.forward_hint(candidate):
                    return True
    except Exception:
        return False
    return False


async def forward_materials_for_llm(event: Any) -> ForwardMaterials | None:
    """Resolve and cache forward material once for the LLM image path.

    Ordinary quoted/replied messages without a forward segment perform no I/O
    and cache an empty result.  Failures return None so the caller can keep
    the normal image/chat flow; the actual command path still reports errors.
    """
    try:
        if hasattr(event, LLM_FORWARD_MATERIAL_ATTR):
            value = getattr(event, LLM_FORWARD_MATERIAL_ATTR)
            return value if isinstance(value, ForwardMaterials) else None
    except Exception:
        pass
    material: ForwardMaterials | None = None
    if _forward_material_hint(event):
        try:
            candidate = await resolve_forward_materials(event)
        except Exception:
            candidate = None
        if (
            candidate is not None and candidate.is_forward
            and candidate.messages
        ):
            material = candidate
    try:
        setattr(event, LLM_FORWARD_MATERIAL_ATTR, material)
    except Exception:
        pass
    return material


async def forward_command_material_text(
    event: Any, inline_text: str = "", *, allow_index: bool = False,
) -> tuple[str, bool, str]:
    """Resolve merged-forward text as *material* only (never parse its controls).

    Returns ``(forward_text, is_forward_material, error_message)``.  ``inline_text``
    is used only for an optional message-index selector (``2 新场景``); the
    forward body is never merged in front of current-turn controls.
    """
    text = str(inline_text or "").strip()
    material = cached_forward_materials(event)
    if material is None:
        if not _forward_material_hint(event):
            return "", False, ""
        try:
            material = await resolve_forward_materials(event)
        except ForwardMaterialError as exc:
            return "", False, str(exc) or "无法读取合并转发内容。"
        except Exception:
            return "", False, "平台暂时无法读取合并转发内容，请稍后重新发送记录。"
        try:
            setattr(event, LLM_FORWARD_MATERIAL_ATTR, material)
        except Exception:
            pass
    if not material.messages and not getattr(material, "is_forward", False):
        # Ordinary quoted image/reply without forward text: do not treat plain
        # quote text as forward material here (handled separately by quote text).
        if not getattr(material, "quote_requested", False):
            return "", False, ""
    selected_messages = material.messages
    rest = text
    if allow_index and text:
        try:
            index, remainder = parse_reverse_arguments(text)
        except ForwardMaterialError:
            index, remainder = None, text
        if index is not None:
            try:
                selected = material.select(index)
            except ForwardMaterialError as exc:
                return "", True, str(exc)
            selected_messages = selected.messages
            rest = remainder
    forward_text = "\n\n".join(item.text for item in selected_messages if item.text).strip()
    has_forward = bool(getattr(material, "is_forward", False) or _forward_material_hint(event))
    return forward_text, has_forward, ""


async def fill_command_prompt_from_forward(
    event: Any, message: str, *, allow_index: bool = False,
) -> tuple[str, str]:
    """Fill an inline command prompt from a referenced merged forward.

    Returns ``(message, error_message)``.  Current-turn ``message`` is placed
    *before* forward text (separated by a blank line) so the user's own words
    lead and forward numbers are not mistaken for a leading batch count by
    callers that still inspect the combined string.
    """
    text = str(message or "").strip()
    material = cached_forward_materials(event)
    if material is None:
        if not _forward_material_hint(event):
            return text, ""
        try:
            material = await resolve_forward_materials(event)
        except ForwardMaterialError as exc:
            return text, str(exc) or "无法读取合并转发内容。"
        except Exception:
            return text, "平台暂时无法读取合并转发内容，请稍后重新发送记录。"
        try:
            setattr(event, LLM_FORWARD_MATERIAL_ATTR, material)
        except Exception:
            pass
    forward_text = "\n\n".join(
        item.text for item in material.messages if item.text
    ).strip()
    if not forward_text:
        return text, ""
    if allow_index:
        try:
            index, rest = parse_reverse_arguments(text)
        except ForwardMaterialError:
            index, rest = None, text
        if index is not None:
            try:
                selected = material.select(index)
            except ForwardMaterialError as exc:
                return text, str(exc)
            selected_text = "\n\n".join(
                item.text for item in selected.messages if item.text
            ).strip()
            forward_text = selected_text or forward_text
            text = rest
    if not text:
        return forward_text, ""
    return f"{text}\n\n{forward_text}", ""
