"""Retry orchestration with a zero-LLM fast path for purely structural tweaks.

Fast path (``fast=True``) applies only when all of these hold:
* the source record belongs to the same authorized user/conversation;
* the target is unique (``multiple_targets`` is False);
* ``source_record`` carries a complete, non-empty effective/original prompt;
* feedback asks only for aspect ratio, resolution, explicit model or a plain
  regeneration ("再来一张"), without touching identity, outfit, pose, scene or
  reference selection.

Anything more complex is delegated to :func:`plan_retry`.  Semantic planning
failures raise ``RetryPlanError`` and are never replaced by an old-prompt draw.
"""

from __future__ import annotations

import copy
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..core.providers import ImageReference
from ..core.utils import (
    event_user_id,
    normalize_aspect_ratio_value,
    normalize_image_aspect_value,
    normalize_image_resolution_value,
)
from ..prompts.command_parser import (
    _AUTOMATIC_RESOLUTION_RE,
    _COMMAND_RESOLUTION_RE,
    _PROMPT_OPTION_RE,
    _PROMPT_RESOLUTION_FIELD_RE,
    _PROMPT_RESOLUTION_TIER_RE,
    extract_model_option,
    extract_requested_aspect_value,
)
from .request_identity import generation_scope
from .retry_plan import RetryPlanError, plan_retry, retry_failure


_ASPECT_OPTION_KEYS = {"ar", "aspect", "aspect_ratio", "ratio"}
_RESOLUTION_OPTION_KEYS = {"resolution", "res", "quality", "size"}
_ASPECT_ALIASES = {
    "横版": "16:9", "横版比例": "16:9", "竖版": "9:16", "竖版比例": "9:16",
    "宽屏": "16:9",
}
_ASPECT_SPAN_RE = re.compile(
    r"(?:画面|画幅|画布|图片)?(?:比例|宽高比)?\s*"
    r"(?:改成|改为|调成|调为|设为|设置为|是|为)?\s*[:：=]?\s*"
    r"(?:\d{1,5}\s*[:：/／]\s*\d{1,5}|\d{1,2}\s*比\s*\d{1,2}|"
    r"横屏|竖屏|横图|竖图|横版|竖版|宽屏|方图|小方图|正方形|方形图|方形|原比例|自动比例)",
    re.IGNORECASE,
)
_ASPECT_TOKEN_RE = re.compile(
    r"\d{1,5}\s*[:：/／]\s*\d{1,5}|\d{1,2}\s*比\s*\d{1,2}|"
    r"横屏|竖屏|横图|竖图|横版|竖版|宽屏|方图|小方图|正方形|方形图|方形|原比例|自动比例",
    re.IGNORECASE,
)
_MODEL_NL_RE = re.compile(
    r"(?:改用|切换到|切换成|换成|切换|使用|用)\s*[「\"'“”]?"
    r"(?P<model>[^\s，,。！!？?「」\"'“”]{1,60}?)\s*(?:这个|这款)?模型"
)
_MODEL_NAME_STOPWORDS = {
    "大", "小", "新", "旧", "原", "老", "好", "快", "便宜", "贵", "其他", "别的",
    "另一个", "这个", "那个", "哪个", "什么", "默认", "原来", "之前", "上次", "当前", "现在",
}
_MODEL_OPTION_STRIP_RE = re.compile(
    r"(?<!\S)-{1,2}(?:model|模型)(?:\s*=\s*|\s+)(?:\"[^\"]*\"|'[^']*'|[^\s]+)",
    re.IGNORECASE,
)
_RETRY_ACTION_RE = re.compile(
    r"再来一张|再生成一张|再画一张|再出一张|重新生成|重新画|重新出图|重画|重绘|重来(?:一张)?"
)
_RETRY_ONLY_RE = re.compile(
    r"^(?:请|麻烦|帮我|帮忙)?\s*(?:把)?(?:这张|上一张|这张图)?\s*"
    r"(?:再来一张|再生成一张|重新生成|重新画|重画|重来(?:一张)?)\s*[。！!,.，、?？吧~～]*$"
)
_CONNECTOR_CHARS_RE = re.compile(r"[\s。！!,.，、:：?？;；吧呢啊呀嘛~～…—\-]*")

@dataclass
class RetryRequestResult:
    """Result consumed by ``main.py`` ``_prepare_llm_retry``."""

    plan: dict[str, Any]
    refs: list[Any]
    model: str
    resolution: str
    fast: bool
    identity_context: dict[str, Any]
    aspect_ratio: str = ""
    prompt: str = ""
    feedback: str = ""
    source_record: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.prompt:
            self.prompt = str(self.plan.get("prompt") or "")
        if not self.aspect_ratio:
            self.aspect_ratio = str(self.plan.get("aspect_ratio") or "")


def _field_value(record: Mapping[str, Any], key: str) -> Any:
    value = record.get(key)
    if value not in (None, ""):
        return value
    request = record.get("request_data")
    if isinstance(request, Mapping) and request.get(key) not in (None, ""):
        return request.get(key)
    return None


def _extract_model(text: str) -> tuple[str, str]:
    """Return ``(model, remaining_text)`` from ``-model`` or natural "用X模型"."""
    raw = str(text or "")
    _cleaned, option_model = extract_model_option(raw)
    if option_model:
        model = option_model.strip("\"'“”").rstrip("。！!，,；;")
        remaining = _MODEL_OPTION_STRIP_RE.sub(" ", raw)
        remaining = _MODEL_NL_RE.sub(" ", remaining)
        return model, re.sub(r"\s+", " ", remaining).strip()

    match = _MODEL_NL_RE.search(raw)
    if match:
        candidate = match.group("model").strip()
        # Avoid matching bare filler like "用大模型" or "用模型".
        head = candidate[:1]
        if candidate in _MODEL_NAME_STOPWORDS or (head in _MODEL_NAME_STOPWORDS and len(candidate) <= 2):
            return "", raw
        remaining = raw[: match.start()] + " " + raw[match.end() :]
        return candidate, re.sub(r"\s+", " ", remaining).strip()
    return "", re.sub(r"\s+", " ", raw).strip()


def _clean_aspect_value(raw_value: str) -> str:
    value = str(raw_value or "").strip().translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    value = re.sub(r"(\d{1,2})\s*比\s*(\d{1,2})", r"\1:\2", value)
    value = value.replace("：", ":").replace("／", "/")
    if value in _ASPECT_ALIASES:
        return _ASPECT_ALIASES[value]
    return normalize_image_aspect_value(value)


def _extract_aspect(text: str) -> tuple[str, str]:
    """Return ``(aspect_ratio, remaining_text)`` for a requested ratio."""
    raw = str(text or "")
    value = extract_requested_aspect_value(raw)
    remaining = raw
    if value:
        remaining = remaining.replace(value, " ")
        remaining = _PROMPT_OPTION_RE.sub(
            lambda m: " " if m.group(1).lower().replace("-", "_") in _ASPECT_OPTION_KEYS else m.group(0),
            remaining,
        )
    else:
        span_match = _ASPECT_SPAN_RE.search(raw)
        if span_match and not re.search(r"(?:不要|别|不是|不)\s*$", raw[: span_match.start()]):
            token_match = _ASPECT_TOKEN_RE.search(span_match.group(0))
            if token_match:
                value = token_match.group(0)
                remaining = raw[: span_match.start()] + " " + raw[span_match.end() :]
    aspect = _clean_aspect_value(value) if value else ""
    if aspect and aspect not in {"原比例", "自动"} and not normalize_aspect_ratio_value(aspect):
        return "", raw
    return aspect, re.sub(r"\s+", " ", remaining).strip()


def _extract_resolution(text: str) -> tuple[str, str]:
    """Return ``(resolution, remaining_text)`` for explicit resolution hints."""
    raw = str(text or "")
    remaining = raw
    resolution = ""

    option_matches = [
        m for m in _PROMPT_OPTION_RE.finditer(raw)
        if m.group(1).lower().replace("-", "_") in _RESOLUTION_OPTION_KEYS and m.group(2)
    ]
    for match in reversed(option_matches):
        resolution = normalize_image_resolution_value(match.group(2)) or resolution
        remaining = remaining[: match.start()] + " " + remaining[match.end() :]

    if not resolution:
        command_matches = list(_COMMAND_RESOLUTION_RE.finditer(remaining))
        if command_matches:
            resolution = normalize_image_resolution_value(command_matches[-1].group(1))
            remaining = _COMMAND_RESOLUTION_RE.sub(" ", remaining)

    if not resolution:
        field_matches = list(_PROMPT_RESOLUTION_FIELD_RE.finditer(remaining))
        if field_matches:
            resolution = normalize_image_resolution_value(field_matches[-1].group(2))
            remaining = _PROMPT_RESOLUTION_FIELD_RE.sub(" ", remaining)

    if not resolution:
        tiers = list(_PROMPT_RESOLUTION_TIER_RE.finditer(remaining))
        if tiers:
            resolution = normalize_image_resolution_value(tiers[-1].group(1))
            remaining = _PROMPT_RESOLUTION_TIER_RE.sub(" ", remaining)

    if not resolution:
        auto_matches = list(_AUTOMATIC_RESOLUTION_RE.finditer(remaining))
        if auto_matches:
            resolution = "自动"
            remaining = _AUTOMATIC_RESOLUTION_RE.sub(" ", remaining)

    # Natural "分辨率改成 1024x1024" / "尺寸：2048×2048".
    if not resolution or "x" in resolution.lower() or "×" in resolution:
        dim_match = re.search(
            r"(?:分辨率|清晰度|画质|尺寸)\s*(?:改成|改为|调成|设为|设置为|为|是)?\s*[:：=]?\s*"
            r"(\d{2,5}\s*[x×✕Ｘ]\s*\d{2,5})",
            remaining, re.IGNORECASE,
        )
        if dim_match:
            tier = normalize_image_resolution_value(dim_match.group(1))
            if tier != dim_match.group(1):
                resolution = tier
            else:
                resolution = dim_match.group(1).strip()
            remaining = remaining[: dim_match.start()] + " " + remaining[dim_match.end() :]

    # Clean leftover labels like "分辨率改成" adjacent to a matched value.
    remaining = re.sub(r"(?:分辨率|清晰度|画质|尺寸)\s*(?:改成|改为|调成|设为|设置为)?\s*$", " ", remaining)
    return resolution, re.sub(r"\s+", " ", remaining).strip()


def _pure_structural_feedback(
    feedback: str,
    *,
    aspect: str,
    resolution: str,
    model: str,
) -> bool:
    """Whether feedback contains nothing beyond structural/regeneration changes."""
    text = str(feedback or "").strip()
    if not text:
        return False
    if _RETRY_ONLY_RE.fullmatch(text):
        return True
    if not (aspect or resolution or model):
        return False

    rest = text
    # Remove model specification phrases.
    rest = _MODEL_OPTION_STRIP_RE.sub(" ", rest)
    rest = _MODEL_NL_RE.sub(" ", rest)
    # Remove aspect ratio specifications (only non-negated occurrences).
    def _strip_aspect(m: re.Match[str]) -> str:
        if re.search(r"(?:不要|别|不是|不)\s*$", text[: m.start()]):
            return m.group(0)
        return " "

    rest = _ASPECT_SPAN_RE.sub(_strip_aspect, rest)
    # Remove resolution specifications.
    rest = _COMMAND_RESOLUTION_RE.sub(" ", rest)
    rest = _PROMPT_RESOLUTION_FIELD_RE.sub(" ", rest)
    rest = _PROMPT_RESOLUTION_TIER_RE.sub(" ", rest)
    rest = _AUTOMATIC_RESOLUTION_RE.sub(" ", rest)
    rest = _PROMPT_OPTION_RE.sub(
        lambda m: " " if m.group(1).lower().replace("-", "_") in (_ASPECT_OPTION_KEYS | _RESOLUTION_OPTION_KEYS) else m.group(0),
        rest,
    )
    rest = re.sub(r"(?:分辨率|清晰度|画质|尺寸)\s*(?:改成|改为|调成|设为|设置为)\s*\d{2,5}\s*[x×✕Ｘ]\s*\d{2,5}", " ", rest)
    # Remove retry verbs and polite wrappers; whatever survives must be pure filler.
    rest = _RETRY_ACTION_RE.sub(" ", rest)
    rest = _CONNECTOR_CHARS_RE.sub("", rest)
    if not rest:
        return True
    tokens = (
        "把", "请", "麻烦", "帮我", "帮忙", "这张", "上一张", "这张图", "这张图片", "图片", "图",
        "的", "比例", "宽高比", "画幅", "尺寸", "分辨率", "清晰度", "画质", "方向", "格式",
        "改成", "改为", "调成", "调为", "变成", "换成", "用", "使用", "设为", "设置为",
        "要", "想要", "我想", "我要", "一下", "也", "再",
    )
    changed = True
    while changed and rest:
        changed = False
        for token in tokens:
            if rest.startswith(token):
                rest = rest[len(token):]
                changed = True
                break
    return not rest.strip()


def _owns_record(plugin: Any, event: Any, record: Mapping[str, Any]) -> bool:
    """Strict ownership check: never inherit admin cross-user permission."""
    if not isinstance(record, Mapping) or not record or event is None:
        return True
    user = event_user_id(event)
    record_user = str(record.get("user_id") or "").strip()
    if user and record_user and user != record_user:
        return False

    context_key = getattr(plugin, "_context_session_key", None)
    session_key = ""
    if callable(context_key):
        try:
            session_key = str(context_key(event) or "").strip()
        except Exception:
            session_key = ""
    if not session_key:
        session_key = str(getattr(event, "unified_msg_origin", "") or "").strip()
    record_scope = str(record.get("lookup_scope") or "").strip()
    if session_key and record_scope and session_key != record_scope:
        return False

    expected_generation = ""
    try:
        expected_generation = generation_scope(plugin, event)
    except Exception:
        expected_generation = ""
    if expected_generation and record.get("generation_scope"):
        if expected_generation != record["generation_scope"]:
            return False

    record_group = str(record.get("group_id") or "").strip()
    if record_group and user and record_user == user and not record_scope:
        event_group = str(getattr(event, "group_id") or "").strip()
        if not event_group and callable(getattr(event, "get_session_id", None)):
            try:
                event_group = str(event.get_session_id() or "").strip()
            except Exception:
                event_group = ""
        if event_group and record_group not in event_group:
            return False
    return True


def _complete_prompt_candidates(source_record: Mapping[str, Any]) -> list[str]:
    """Collect valid prompt fields in priority order, rejecting stale empties."""
    candidates: list[str] = []
    request = source_record.get("request_data")
    request = request if isinstance(request, Mapping) else {}

    for value in (request.get("effective_prompt"), source_record.get("effective_prompt")):
        text = str(value or "").strip()
        if text and text not in candidates:
            candidates.append(text)

    for plan in (source_record.get("retry_plan"), request.get("retry_plan")):
        if isinstance(plan, Mapping):
            text = str(plan.get("prompt") or "").strip()
            if text and text not in candidates:
                candidates.append(text)

    for key in ("original_prompt", "request_prompt", "prompt"):
        value = source_record.get(key) or request.get(key)
        text = str(value or "").strip()
        if text and text not in candidates:
            candidates.append(text)
    return candidates


def _valid_complete_prompt(source_record: Mapping[str, Any], base_prompt: str) -> str:
    """Return a complete usable prompt for fast path, or ``""``."""
    candidates = _complete_prompt_candidates(source_record)
    if not candidates:
        return ""
    chosen = candidates[0]
    # Also ensure base_prompt is not an inconsistent non-empty replacement:
    # main.py computes base_prompt using a similar preference order.  Prefer
    # our explicit record-derived complete prompt so stale original_prompt is
    # not used after a prior retry.
    return chosen


def _previous_aspect(source_record: Mapping[str, Any]) -> str:
    request = source_record.get("request_data")
    request = request if isinstance(request, Mapping) else {}
    plan = source_record.get("retry_plan")
    if not isinstance(plan, Mapping):
        plan = request.get("retry_plan")
    return str(
        (plan.get("aspect_ratio") if isinstance(plan, Mapping) else "")
        or source_record.get("aspect_ratio")
        or request.get("aspect_ratio")
        or ""
    ).strip()


def _previous_resolution(source_record: Mapping[str, Any]) -> str:
    value = _field_value(source_record, "resolution")
    return str(value or "").strip()


def _previous_model(source_record: Mapping[str, Any]) -> str:
    value = _field_value(source_record, "requested_model")
    return str(value or "").strip()


def _previous_identity_context(source_record: Mapping[str, Any]) -> dict[str, Any]:
    request = source_record.get("request_data")
    request = request if isinstance(request, Mapping) else {}
    for container in (request, source_record):
        value = container.get("identity_context")
        if isinstance(value, Mapping):
            return copy.deepcopy(dict(value))
    return {"identity_targets": [], "reference_roles": []}


def _previous_reference_roles(source_record: Mapping[str, Any]) -> list[dict[str, Any]]:
    request = source_record.get("request_data")
    request = request if isinstance(request, Mapping) else {}
    for container in (request, source_record):
        roles = container.get("reference_roles")
        if isinstance(roles, list):
            return [copy.deepcopy(dict(r)) for r in roles if isinstance(r, Mapping)]
        plan = container.get("retry_plan")
        if isinstance(plan, Mapping) and isinstance(plan.get("reference_roles"), list):
            return [copy.deepcopy(dict(r)) for r in plan["reference_roles"] if isinstance(r, Mapping)]
    return []


def _compose_fast_prompt(base_prompt: str, roles: list[dict[str, Any]], refs: list[Any]) -> str:
    """Append stored reference-role notes when they do not already appear."""
    prompt = base_prompt
    # If effective_prompt already embeds role lines, avoid duplicating them.
    has_inline_roles = bool(re.search(r"参考图\d+[（(]", prompt))
    for role in roles:
        try:
            index = int(role.get("image_index") or 0)
        except (TypeError, ValueError):
            continue
        if index < 1 or index > len(refs):
            continue
        rname = str(role.get("role") or "参考").strip()
        instruction = str(role.get("instruction") or "").strip()
        if not instruction:
            continue
        line = f"\n参考图{index}（{rname}）：{instruction}"
        if line.strip() not in prompt:
            if not has_inline_roles:
                prompt += line
    return prompt


def _load_cached_ref(plugin: Any, path: str) -> ImageReference | None:
    path = str(path or "").strip()
    if not path:
        return None
    loader = getattr(plugin, "_load_cache_image_bytes", None)
    if callable(loader):
        try:
            loaded = loader(path)
        except Exception:
            loaded = None
        if loaded and loaded[0]:
            return ImageReference(data=loaded[0], mime_type=loaded[1], source_url=path)
        return None
    # Fallback when fake/minimal plugins expose filesystem cache paths.
    absolute = path
    resolver = getattr(plugin, "_cache_absolute_path", None)
    if callable(resolver):
        try:
            absolute = str(resolver(path) or path)
        except Exception:
            absolute = path
    try:
        if not os.path.isfile(absolute):
            return None
        with open(absolute, "rb") as handle:
            data = handle.read()
        if not data:
            return None
        mime = "image/png" if data[:8].startswith(b"\x89PNG") else "image/jpeg"
        return ImageReference(data=data, mime_type=mime, source_url=path)
    except OSError:
        return None


def _reuse_cached_refs(plugin: Any, source_record: Mapping[str, Any]) -> list[ImageReference]:
    """Use original request images (identity references) for img2img fast path."""
    request = source_record.get("request_data")
    request = request if isinstance(request, Mapping) else {}
    paths = source_record.get("request_image_paths") or request.get("request_image_paths") or []
    if isinstance(paths, str):
        paths = [paths]
    refs: list[ImageReference] = []
    seen: set[str] = set()
    for path in paths or []:
        ref = _load_cached_ref(plugin, path)
        if ref and ref.data not in seen:
            seen.add(ref.data)
            refs.append(ref)
    return refs


def _valid_role_index(role: Mapping[str, Any], count: int) -> bool:
    try:
        index = int(role.get("image_index") or 0)
    except (TypeError, ValueError):
        return False
    return 1 <= index <= count


def _cached_generated_refs(plugin: Any, source_record: Mapping[str, Any]) -> list[ImageReference]:
    """Load cached original generated image(s) when caller supplied no refs."""
    paths = source_record.get("generated_image_paths") or []
    if isinstance(paths, str):
        paths = [paths]
    for path in paths:
        ref = _load_cached_ref(plugin, path)
        if ref is not None:
            return [ref]
    return []


async def prepare_retry_request(
    plugin: Any,
    event: Any,
    *,
    base_prompt: str,
    feedback: str,
    request_text: str,
    refs: Any,
    source_record: Any,
    multiple_targets: bool = False,
) -> RetryRequestResult:
    """Prepare a validated retry plan, taking a zero-LLM path when safe.

    Raises ``RetryPlanError`` on unauthorized cross-user records and on
    semantic planning failures (never falls back to old prompt generation).
    """
    feedback_text = str(feedback or "").strip() or str(request_text or "").strip()
    model, model_rest = _extract_model(feedback_text)
    aspect, _ = _extract_aspect(model_rest)
    resolution, _ = _extract_resolution(model_rest)
    prior_model = _previous_model(source_record) if isinstance(source_record, Mapping) else ""
    effective_model = model or prior_model

    source = source_record if isinstance(source_record, Mapping) else {}
    request_data = source.get("request_data") if isinstance(source.get("request_data"), Mapping) else {}
    previous_plan = source.get("retry_plan")
    if not isinstance(previous_plan, Mapping):
        previous_plan = request_data.get("retry_plan")

    # Cross-user / cross-session records are rejected explicitly so callers
    # never fall through to old-prompt generation using foreign material.
    if source:
        owner_fields_present = bool(
            source.get("user_id") or source.get("lookup_scope") or source.get("generation_scope")
        )
        if owner_fields_present and not _owns_record(plugin, event, source):
            raise retry_failure(plugin, event, "reference_invalid")

    complete_prompt = _valid_complete_prompt(source, base_prompt)
    pure_structural = _pure_structural_feedback(
        feedback_text, aspect=aspect, resolution=resolution, model=model,
    ) or (bool(_RETRY_ONLY_RE.fullmatch(str(feedback_text).strip())) and bool(source))

    fast_eligible = (
        bool(complete_prompt)
        and not multiple_targets
        and pure_structural
        and not re.search(r"(?:不要|不用|换掉|换张|换一张|去掉)\s*(?:参考图|原图)", str(feedback_text))
    )

    current_refs = list(refs) if refs is not None else []
    for ref in current_refs:
        if not isinstance(getattr(ref, "data", None), (bytes, bytearray)) or not ref.data:
            current_refs = []
            break

    if fast_eligible:
        previous_aspect = _previous_aspect(source)
        previous_resolution = _previous_resolution(source)
        out_aspect = aspect or previous_aspect
        out_resolution = resolution or previous_resolution
        identity_context = _previous_identity_context(source)
        reference_roles = _previous_reference_roles(source)

        previous_mode = str(
            (previous_plan.get("generation_mode") if isinstance(previous_plan, Mapping) else "")
            or ""
        ).strip()
        retry_mode_prev = str(request_data.get("retry_mode") or source.get("retry_mode") or "").strip()
        if not previous_mode:
            if retry_mode_prev == "retry_text_only":
                previous_mode = "text2img"
            elif retry_mode_prev == "retry_img2img":
                previous_mode = "img2img"

        # Reuse original request-image cache paths (identity/material inputs)
        # first so reference_roles indices keep their meaning; otherwise use
        # the refs supplied by the caller (e.g. the previous generated image).
        if previous_mode == "text2img":
            candidate_refs: list[Any] = []
        else:
            candidate_refs = _reuse_cached_refs(plugin, source) or current_refs
            if not candidate_refs and previous_mode == "img2img":
                candidate_refs = _cached_generated_refs(plugin, source)

        if candidate_refs:
            mode = "img2img"
            out_refs = candidate_refs
            reference_roles = [
                r for r in reference_roles
                if _valid_role_index(r, len(out_refs))
            ]
            prompt = _compose_fast_prompt(complete_prompt, reference_roles, out_refs)
            plan_reference_roles = reference_roles
            identity_context = identity_context or {
                "identity_targets": [], "reference_roles": plan_reference_roles,
            }
        else:
            mode = "text2img"
            out_refs = []
            plan_reference_roles = []
            prompt = complete_prompt
            identity_context = {"identity_targets": [], "reference_roles": []}

        plan: dict[str, Any] = {
            "prompt": prompt,
            "generation_mode": mode,
            "preserve": list(previous_plan.get("preserve") or []) if isinstance(previous_plan, Mapping) and isinstance(previous_plan.get("preserve"), list) else ["沿用上一张完整有效提示词"],
            "change": [item for item in (
                f"比例调整为 {out_aspect}" if aspect else "",
                f"分辨率调整为 {out_resolution}" if resolution else "",
                f"使用模型 {model}" if model else "",
                "重新生成" if not (aspect or resolution or model) else "",
            ) if item] or ["按原有效提示词重新生成"],
            "reference_roles": plan_reference_roles,
            "aspect_ratio": out_aspect,
            "resolution": out_resolution,
        }
        return RetryRequestResult(
            plan=plan,
            refs=out_refs,
            model=effective_model,
            resolution=out_resolution,
            fast=True,
            identity_context=identity_context,
            aspect_ratio=out_aspect,
            prompt=prompt,
            feedback=feedback_text,
            source_record=dict(source),
        )

    # Semantic path: compound edits or identity/outfit/scene changes.
    planner_refs = current_refs
    if not planner_refs and source:
        # Never substitute history images silently; pass what caller provided.
        planner_refs = []
    try:
        with _provider_tracking_scope():
            planned = await plan_retry(
                plugin,
                event,
                base_prompt=base_prompt or complete_prompt,
                feedback=feedback_text,
                refs=planner_refs,
                source_record=source,
            )
    except RetryPlanError as exc:
        # plan_retry already attaches diagnostic facts; make sure diagnostic
        # metadata is populated even when mocked plan_retry raises directly.
        if "request_id" not in exc.diagnostic:
            retry_failure(plugin, event, exc.code, cause=exc)
        raise
    except Exception as exc:
        raise retry_failure(plugin, event, "model_call_failed", cause=exc) from exc

    if not isinstance(planned, Mapping) or not str(planned.get("prompt") or "").strip():
        raise retry_failure(plugin, event, "invalid_output")

    plan = dict(planned)
    aspect_value = str(plan.get("aspect_ratio") or "")
    out_aspect = aspect or aspect_value or _previous_aspect(source)
    out_resolution = resolution or _previous_resolution(source)
    plan["aspect_ratio"] = aspect_value or out_aspect
    plan["resolution"] = out_resolution
    text_only = plan.get("generation_mode") == "text2img"
    return RetryRequestResult(
        plan=plan,
        refs=[] if text_only else planner_refs,
        model=effective_model,
        resolution=out_resolution,
        fast=False,
        identity_context={},
        aspect_ratio=str(plan["aspect_ratio"] or ""),
        prompt=str(plan["prompt"]),
        feedback=feedback_text,
        source_record=dict(source),
    )


def _provider_tracking_scope():
    from .retry_plan import retry_provider_scope
    return retry_provider_scope()
