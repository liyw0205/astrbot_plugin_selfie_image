"""Image model target matching and priority helpers."""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, Optional

from ..core.models import ImageModelTarget


NAI_MODEL_UNAVAILABLE = "当前没启用 NAI 模型，请管理员在渠道里启用 NovelAI / nai-diffusion 模型"
NAI_LLM_REQUEST_DISALLOWED = "NAI 模型仅限白名单用户或管理员使用；普通用户不能指定 NAI 模型。"
_NAI_MODEL_ID = re.compile(r"(?<![a-z0-9])nai-diffusion(?:-[a-z0-9]+(?:\.[a-z0-9]+)*)*")


def _nai_request_alias(raw: str) -> str:
    text = str(raw or "").strip().lower()
    if re.search(r"(?<![a-z0-9])nai[\s_-]?5(?![a-z0-9])", text):
        return "nai5_alias"
    if re.search(r"(?<![a-z0-9])nai[\s_-]?4(?![a-z0-9])", text):
        return "nai4_alias"
    if re.search(r"(?<![a-z0-9])novel[\s_-]*ai(?![a-z0-9])", text):
        return "nai_alias"
    if re.search(r"(?<![a-z0-9])nai(?![a-z0-9]|[-_]diffusion)", text):
        return "nai_alias"
    return ""


def is_nai_model_request(raw: str) -> bool:
    text = str(raw or "").strip().lower()
    return bool(
        _NAI_MODEL_ID.search(text) or _nai_request_alias(text)
    )


def is_nai_target(target: ImageModelTarget) -> bool:
    provider = str(getattr(target, "provider_type", "") or "").strip().lower().replace("-", "_")
    model = str(getattr(target, "model", "") or "").strip().lower()
    return provider == "novelai" or model.startswith("nai-diffusion")


def _model_matches(
    raw: str,
    items: List[ImageModelTarget],
) -> tuple[List[ImageModelTarget], str]:
    """Keep ambiguous hits for diagnostics only. The pool is already permission-filtered."""
    text = str(raw or "").strip()
    if not text:
        return items, "default"

    lowered = text.strip("\"'“”").strip().lower()
    if not lowered:
        return [], "unmatched"
    labels = [
        target for target in items
        if lowered in {target.label.lower(), f"{target.channel_name}:{target.model}".lower()}
    ]
    if labels:
        return labels, "channel_exact" if len(labels) == 1 else "ambiguous"

    # Some providers use namespaced model ids. Only accept the full id or
    # full label here; never discard a misspelled/disabled channel prefix.
    exact = [target for target in items if lowered == target.model.lower()]
    if "/" in lowered or ":" in lowered:
        return exact, "exact" if exact else "unmatched"

    nai_model = _NAI_MODEL_ID.search(lowered)
    alias = "" if nai_model else _nai_request_alias(lowered)
    if alias:
        nai_targets = [target for target in items if is_nai_target(target)]
        if alias in {"nai4_alias", "nai5_alias"}:
            family = alias[3]
            nai_targets = [
                target
                for target in nai_targets
                if re.match(rf"^nai-diffusion-{family}(?![0-9])", target.model.lower())
            ]
        return nai_targets, alias

    if nai_model:
        model_id = nai_model.group()
        matches = [target for target in items if target.model.lower() == model_id]
        return matches, "exact" if matches else "unmatched"
    if exact:
        return exact, "exact"

    for attribute, mode in (("model", "model_substring"), ("channel_name", "channel_substring")):
        hits = [
            target
            for target in items
            if lowered in str(getattr(target, attribute) or "").lower()
        ]
        if hits:
            if len(hits) > 1 and (attribute == "channel_name" or len({t.model.lower() for t in hits}) > 1):
                return hits, "ambiguous"
            return hits, mode
    return [], "unmatched"


def route_model_request(
    raw: str,
    targets: Iterable[ImageModelTarget],
    *,
    allow_cross_model_fallback: bool = False,
) -> tuple[List[ImageModelTarget], str]:
    """Return only dispatchable targets, in supplied order within each model."""
    items = list(targets)
    matches, mode = _model_matches(raw, items)
    if mode == "ambiguous":
        return [], mode
    if (
        allow_cross_model_fallback is True
        and mode in {"exact", "model_substring"}
        and matches and not any(is_nai_target(t) for t in matches)
    ):
        preferred = {target.label for target in matches}
        matches.extend(target for target in items if target.label not in preferred)
    return matches, mode


def model_request_error(
    raw: str,
    targets: Iterable[ImageModelTarget],
    *,
    disabled_targets: Iterable[ImageModelTarget] = (),
) -> str:
    """Describe a failed selection using only targets visible to this user."""
    items = list(targets)
    matches, mode = _model_matches(raw, items)
    text = str(raw or "").strip()
    if mode == "default":
        return ""
    # A disabled exact name must not accidentally select an enabled variant
    # just because the latter contains the same string (e.g. A vs A-plus).
    if mode not in {"channel_exact", "exact"}:
        disabled, disabled_mode = _model_matches(raw, list(disabled_targets))
        if disabled and (not matches or disabled_mode in {"channel_exact", "exact"}):
            return f"生图模型「{text}」或所在渠道已禁用，请管理员启用后再试。"
    if mode == "ambiguous":
        labels = available_model_labels(matches)[:12]
        return f"生图模型「{text}」匹配到多个目标，请指定渠道/模型：{'、'.join(labels)}。"
    if matches:
        return ""
    if is_nai_model_request(text):
        items = [target for target in items if is_nai_target(target)]
    labels = available_model_labels(items)[:12]
    hint = "、".join(labels) if labels else "没有已启用的生图模型"
    return f"没有找到已启用的生图模型「{text}」，可用：{hint}。"


def match_model_request_with_mode(
    raw: str,
    targets: Iterable[ImageModelTarget],
) -> tuple[Optional[ImageModelTarget], str]:
    routed, mode = route_model_request(raw, targets)
    return (routed[0] if routed and mode not in {"default", "unmatched"} else None), mode


def find_model_target(
    targets: Iterable[ImageModelTarget],
    channel_name: str = "",
    model: str = "",
) -> Optional[ImageModelTarget]:
    items = list(targets)
    if not channel_name and not model:
        return items[0] if items else None
    for target in items:
        if channel_name and target.channel_name != channel_name:
            continue
        if model and target.model != model:
            continue
        return target
    if channel_name and not model:
        return next(
            (target for target in items if target.channel_name == channel_name),
            None,
        )
    return None


def available_model_labels(targets: Iterable[ImageModelTarget]) -> List[str]:
    labels: List[str] = []
    seen = set()
    for target in targets:
        if target.label in seen:
            continue
        seen.add(target.label)
        labels.append(target.label)
    return labels


def match_model_label(raw: str, labels: Iterable[str]) -> Optional[str]:
    text = str(raw or "").strip()
    items = list(labels)
    if not text or not items:
        return None
    if text.isdigit():
        index = int(text) - 1
        return items[index] if 0 <= index < len(items) else None
    for label in items:
        if text == label or text == label.replace("/", ":"):
            return label
    for label in items:
        channel, _, model = label.partition("/")
        if text == model or text == f"{channel}:{model}":
            return label
    hits = [label for label in items if text in label or label.endswith(f"/{text}")]
    return hits[0] if len(hits) == 1 else None


def prioritize_model_target(
    targets: Iterable[ImageModelTarget], override: str = ""
) -> List[ImageModelTarget]:
    items = list(targets)
    selected = str(override or "").strip()
    if not selected or not items:
        return items
    preferred = next((target for target in items if target.label == selected), None)
    if preferred is None and "/" in selected:
        channel, _, model = selected.partition("/")
        preferred = next(
            (
                target
                for target in items
                if target.channel_name == channel and target.model == model
            ),
            None,
        )
    if preferred is None:
        return items
    return [preferred] + [target for target in items if target.label != preferred.label]


def match_model_request(
    raw: str,
    targets: Iterable[ImageModelTarget],
) -> Optional[ImageModelTarget]:
    """Fuzzy-match an LLM model hint to an enabled target."""
    return match_model_request_with_mode(raw, targets)[0]


_NAMING_VERB_PATTERN = re.compile(
    r"(?:重新|再次|再)?(?:用|使用|采用|改用|选用|换用|换成|切换成|切换到|指定|就要)\s*(?:一下\s*)?"
)
_NAMING_NEGATION = re.compile(
    r"(?:不要|不用|不想|不能|不该|别|勿|莫|禁止|避免|取消|不|禁)"
    r"(?:\s*(?:再|重新|继续|尝试|给我|帮我|去)){0,3}\s*$"
)
_DRAW_VERB = r"(?:画|生成|生图|出图|试试|重绘|重画|绘制)"
_MODEL_SUFFIX = re.compile(
    rf"[\"'”’]?[ \t]*(?:模型[ \t]*)?(?:[来去][ \t]*(?={_DRAW_VERB}))?"
)
_MODEL_BOUNDARY = re.compile(
    rf"$|[\s\"'”’，。,;；！!？?、]|模型|(?:来|去)?{_DRAW_VERB}"
)
_MODEL_MARKER = re.compile(r"(?:模型|model)\s*[：:]?\s*[\"'“‘]?", re.I)
_OPEN_QUOTE = re.compile(r"[\"'“‘]?")
_EXPLICIT_ID = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.+:/-]*")


def _model_spellings(model_request: str) -> tuple[str, ...]:
    name = str(model_request or "").strip().strip("\"'“”").strip()
    separator = re.search(r"[:/]", name)
    if separator:
        alternate = ":" if separator.group() == "/" else "/"
        return name, name.replace(separator.group(), alternate, 1)
    return (name,)


def _model_mentions(
    text: str, names: Iterable[str], *, recover_unknown: bool = False,
) -> Iterable[tuple[int, int, str, bool]]:
    """Match a complete name after a verb, including ids with spaces or slashes."""
    choices = sorted(set(filter(None, names)), key=len, reverse=True)
    consumed = 0
    for verb in _NAMING_VERB_PATTERN.finditer(text):
        if verb.start() < consumed:
            continue
        negated = bool(_NAMING_NEGATION.search(text, max(0, verb.start() - 32), verb.start()))
        for prefix in (_OPEN_QUOTE, _MODEL_MARKER):
            marker = prefix.match(text, verb.end())
            if not marker:
                continue
            start = marker.end()
            name = next((
                choice for choice in choices
                if text[start:start + len(choice)].lower() == choice.lower()
                and _MODEL_BOUNDARY.match(text, start + len(choice))
            ), "")
            if not name and recover_unknown:
                # Unmistakable model syntax must reach validation even if the
                # gate omitted a typo. Do not interpret a style or 16:9 as an id.
                token = _EXPLICIT_ID.match(text, start)
                if token and _MODEL_BOUNDARY.match(text, token.end()) and (
                    prefix is _MODEL_MARKER
                    or re.match(r"[\"'”’]?\s*模型", text[token.end():])
                    or re.match(r"[a-zA-Z_][\w.-]*[:/].+", token.group())
                ):
                    name = token.group()
            if name:
                suffix = _MODEL_SUFFIX.match(text, start + len(name))
                consumed = suffix.end()
                yield verb.start(), consumed, name, negated
                break


def model_hint_negated(text: str, model_request: str) -> bool:
    """Detect a gate selecting a model the user explicitly rejected."""
    mentions = list(_model_mentions(str(text or ""), _model_spellings(model_request)))
    return bool(mentions and mentions[-1][3])



def permitted_by_message(text: str, targets: Iterable[ImageModelTarget]) -> List[ImageModelTarget]:
    """Apply the last explicit choice for each target to this message only."""
    items = list(targets)
    if not re.search('不|禁|别|勿|莫|避免|取消', text):
        return items
    names = {'nai', 'novelai', 'nai5', 'nai4', 'nai4.5'}
    for target in items:
        names.update((target.model.lower(), target.label.lower(), f'{target.channel_name}:{target.model}'.lower()))
    excluded = set()
    for _, _, name, negative in _model_mentions(text, names):
        matches, _ = _model_matches(name, items)
        for target in matches:
            if negative:
                excluded.add(target.label)
            else:
                excluded.discard(target.label)
    return [target for target in items if target.label not in excluded]

def strip_natural_model_hint(text: str, model_request: str) -> str:
    """Remove only positive routing instructions, never bare words in the scene."""
    raw = str(text or "")
    result = raw
    for start, end, _, negated in reversed(list(_model_mentions(raw, _model_spellings(model_request)))):
        if not negated:
            result = result[:start] + result[end:]
    return result.strip(" \t，,。；;") if result != raw else raw


def natural_model_hint(text: str, targets: Iterable[ImageModelTarget]) -> str:
    """Recover a model name that the chat model paraphrased into the prompt.

    The intent gate can leave its ``model`` field empty and fold the requested
    name into the prompt ("重新使用神秘模型生成…"), which silently degraded an
    explicit request to the default channel chain. Recover known names and
    explicitly marked ids for validation, respecting negation and corrections.
    """
    known: Dict[str, str] = {}
    for target in targets:
        known[target.model.lower()] = target.model
        known[target.label.lower()] = target.label
        known[f"{target.channel_name}:{target.model}".lower()] = target.label
    selected = ""
    for _, _, spelling, negated in _model_mentions(str(text or ""), known, recover_unknown=True):
        name = known.get(spelling, spelling)
        if not negated:
            selected = name
        elif selected.lower() in {alias.lower() for alias in _model_spellings(name)}:
            selected = ""
    return selected
