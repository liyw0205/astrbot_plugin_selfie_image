"""Anima-style prompt validation adapted from Vincent54122/anima-tagger (MIT).

Only the deterministic text-format pieces are vendored here so the plugin can
clean, fold and validate hybrid Danbooru-tag + English natural-language prompts
without downloading a tagger model or a tokenizer.
"""

from __future__ import annotations

import re

SEPARATOR = ", "
FORBIDDEN_TAGS = {
    "masterpiece", "best quality", "worst quality", "low quality",
    "ultra detailed", "break", "negative", "negative prompt",
}
RATING_TAGS = {"general", "sensitive", "questionable", "explicit"}
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_ACTION_WORDS = {
    "holding", "wearing", "carrying", "using", "grabbing", "touching", "eating",
    "drinking", "reading", "riding", "hugging", "kissing", "licking", "sucking",
    "pulling", "pushing", "lifting", "throwing", "catching", "drawing", "aiming",
    "playing", "opening", "covering", "reaching", "pointing", "resting", "pouring",
    "adjusting", "twirling", "soaking", "sitting", "standing", "lying",
}
_WORD_RE = re.compile(r"[a-z0-9()'\-]+")
_ANIMA_OPTION = re.compile(r"(?:(?<=\s)|^)(?:--anima|anima)(?=\s|$)", re.I)
_BLOCK_SPLIT = re.compile(r"\n\s*\n")


def extract_anima_option(text: str) -> tuple[bool, str]:
    """Read --anima / anima from requirements and return the remaining text."""
    value = str(text or "").strip()
    match = _ANIMA_OPTION.search(value)
    if not match:
        return False, value
    remaining = (value[: match.start()] + " " + value[match.end():]).strip()
    return True, " ".join(remaining.split())


def normalize_tag(tag: str) -> str:
    value = str(tag or "").replace("_", " ")
    return re.sub(r"\s+", " ", value).strip().lower()


def _words(tag: str) -> set[str]:
    return set(_WORD_RE.findall(tag))


def _can_fold(victim: str, keeper: str) -> bool:
    victim_words, keeper_words = _words(victim), _words(keeper)
    if not victim_words or not victim_words <= keeper_words:
        return False
    victim_parts, keeper_parts = victim.split(), keeper.split()
    if not victim_parts or not keeper_parts:
        return False
    if victim_parts[-1] != keeper_parts[-1]:
        return False
    if keeper_parts[0] in _ACTION_WORDS:
        return False
    return True


def fold_redundant(tags: list[str]) -> list[str]:
    """Fold a shorter tag into a covering longer tag when the head word matches."""
    ordered = sorted(range(len(tags)), key=lambda index: (-len(tags[index]), index))
    kept: list[int] = []
    for index in ordered:
        victim = tags[index]
        if any(
            victim != tags[other]
            and victim in tags[other]
            and _words(victim) <= _words(tags[other])
            and _can_fold(victim, tags[other])
            for other in kept
        ):
            continue
        kept.append(index)
    kept.sort()
    return [tags[index] for index in kept]


def _strip_weight(tag: str) -> str:
    value = tag.strip()
    for _ in range(4):
        match = re.match(r"^(?:[0-9.]+)?::(.+)::$", value)
        if match:
            value = match.group(1).strip()
            continue
        match = re.match(r"^\((.+):\s*[0-9.]+\)$", value)
        if match:
            value = match.group(1).strip()
            continue
        match = re.match(r"^\((\(.+\))\)$", value)
        if match:
            value = match.group(1).strip()
            continue
        match = re.match(r"^\[(.+)\]$", value)
        if match:
            value = match.group(1).strip()
            continue
        match = re.match(r"^\{(.+)\}$", value)
        if match:
            value = match.group(1).strip()
            continue
        break
    return value


def clean_tags(raw_tags: list[str]) -> list[str]:
    """Normalize, strip weights, drop ratings/forbidden tags, keep first order."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in raw_tags:
        tag = normalize_tag(_strip_weight(raw))
        if not tag or tag in RATING_TAGS or tag in FORBIDDEN_TAGS:
            continue
        if tag.startswith(("artist:", "by ")):
            continue
        if _CJK_RE.search(tag):
            raise ValueError("Anima 标签必须是英文。")
        if tag not in seen:
            seen.add(tag)
            result.append(tag)
    return result


def sanitize_anima_blocks(prompt_text: str) -> list[list[str]]:
    """Split multi-person blocks and clean each block's tags independently."""
    text = str(prompt_text or "").strip()
    raw_blocks = [block for block in _BLOCK_SPLIT.split(text) if block.strip()]
    if len(raw_blocks) == 1:
        raw_blocks = [text]
    blocks: list[list[str]] = []
    for block in raw_blocks:
        tokens = [token.strip() for token in re.split(r"[,\n]", block) if token.strip()]
        cleaned = fold_redundant(clean_tags(tokens))
        if cleaned:
            blocks.append(cleaned)
    return blocks


def sanitize_anima_nl(nl_text: str) -> str:
    value = str(nl_text or "").strip()
    if not value:
        raise ValueError("模型没有返回 Anima 自然语言描述，请重试。")
    if len(value) >= 2 and value[0] in {'"', '“'} and value[-1] in {'"', '”'}:
        value = value[1:-1].strip()
    if _CJK_RE.search(value):
        raise ValueError("Anima 自然语言段必须是英文。")
    if re.search(r"(?im)^\s*negative(?: prompt)?\s*:", value):
        raise ValueError("Anima 自然语言段不能包含 Negative Prompt 区块。")
    if re.search(r"\bBREAK\b", value):
        raise ValueError("Anima 自然语言段不能包含 BREAK。")
    if not value.endswith("."):
        value += "."
    return value


def compose_anima_prompt(blocks: list[list[str]], nl: str) -> str:
    """Assemble the copyable block: tag line(s), blank line, English NL."""
    tag_blocks = [SEPARATOR.join(block) for block in blocks if block]
    body = str(nl or "").strip()
    if tag_blocks and body:
        return f"{',\n\n'.join(tag_blocks)},\n\n{body}"
    if tag_blocks:
        return ",\n\n".join(tag_blocks)
    return body


def format_issues(tags: list[str], nl: str = "") -> list[str]:
    """Return deterministic format warnings for an Anima hybrid prompt."""
    issues: list[str] = []
    for tag in tags:
        if tag in FORBIDDEN_TAGS or re.fullmatch(r"score[ _]\d+(?:[ _]up)?", tag):
            issues.append(f"禁用标签：{tag}")
        if re.search(r"\([^()]+:[0-9.]+\)", tag) or "((" in tag:
            issues.append(f"不使用权重语法：{tag}")
    text = str(nl or "").strip()
    if text:
        if not text.endswith("."):
            issues.append("自然语言段必须以英文句号结尾")
        if text.startswith(('"', '“')) and text.endswith(('"', '”')):
            issues.append("不要用引号包住整段自然语言")
    return issues
