"""Shared parsing for image command counts, options, and prompt presets."""

from __future__ import annotations

import math
import re
from typing import Any, List, Tuple


FULLWIDTH_DIGIT_TRANS = str.maketrans("０１２３４５６７８９", "0123456789")
# Counts intentionally use Arabic numerals only.  Chinese number words are
# common in character names and prompt text (for example, 七七) and must not
# be mistaken for a batch count.
COUNT_PATTERN = r"[0-9]{1,3}"
COUNT_SUFFIX_PATTERN = r"(?:张|次|幅)?"
PROMPT_SEPARATOR_PATTERN = r"[\s·/／、，,：:（）()\[\]【】;；。.!！？?]+"
NON_COUNT_FOLLOWING_UNITS = {
    "岁", "年", "月", "日", "号", "点", "时", "分", "秒",
    "厘米", "米", "公里", "mm", "cm", "m", "km", "kg", "斤", "%",
}

# Creative template options are intentionally limited to known variable names.
# Unknown ``--foo`` tokens remain in the prompt so existing provider-specific
# options and natural language are not silently discarded.
TEMPLATE_OPTION_ALIASES = {
    "角色": "role",
    "人物": "role",
    "主体": "role",
    "role": "role",
    "character": "role",
    "服饰": "outfit",
    "服装": "outfit",
    "穿搭": "outfit",
    "outfit": "outfit",
    "clothes": "outfit",
    "场景": "scene",
    "环境": "scene",
    "地点": "scene",
    "scene": "scene",
    "environment": "scene",
    "姿势": "pose",
    "动作": "pose",
    "pose": "pose",
    "action": "pose",
    "镜头": "shot",
    "机位": "shot",
    "shot": "shot",
    "camera": "shot",
    "视角": "view",
    "view": "view",
    "构图": "composition",
    "composition": "composition",
    "光线": "lighting",
    "lighting": "lighting",
}

# Natural-language prompts often carry their own framing hint.  This is
# deliberately separate from ``--ar`` parsing so templates such as COS looks
# can provide a ratio without requiring a command option.
_NUMERIC_ASPECT_RATIO_RE = re.compile(
    r"(?<![\dA-Za-z])(?P<width>\d{1,2})\s*[:：/]\s*(?P<height>\d{1,2})(?![\dA-Za-z])"
)
_DIMENSION_ASPECT_RATIO_RE = re.compile(
    r"(?<![\dA-Za-z])(?P<width>\d{2,5})\s*[x×✕Ｘ]\s*(?P<height>\d{2,5})(?![\dA-Za-z])",
    re.IGNORECASE,
)
_ORIENTATION_ASPECT_RE = re.compile(
    r"(?P<orientation>竖屏|竖图|纵向|人像构图|横屏|横图|横向|方图|正方形|方形|"
    r"(?<![A-Za-z0-9_])(?:portrait|vertical|landscape|horizontal|square)(?![A-Za-z0-9_]))",
    re.IGNORECASE,
)
_CANVAS_ORIENTATION_PREFIX_RE = re.compile(
    r"(?:画面|画幅|画布|图像|图片|照片|构图|宽高比|比例|尺寸|\b(?:canvas|image|photo|format|orientation))"
    r"\s*(?:的\s*)?(?:(?:比例|方向|格式)\s*)?"
    r"(?:(?:为|是|采用|使用|改为|改成|设为|设置为|[:：=]|in|is)\s*)?$",
    re.IGNORECASE,
)
_CANVAS_ORIENTATION_SUFFIX_RE = re.compile(
    r"^\s*(?:的\s*)?(?:构图|画面|画幅|画布|图片|图像|照片|比例|尺寸|"
    r"(?:canvas|format|orientation|composition|image|photo)\b)",
    re.IGNORECASE,
)
_ASPECT_OVERRIDE_MARKER_RE = re.compile(
    r"(?:用户补充要求优先|额外要求|用户要求|用户提示|用户输入)\s*[:：]",
    re.IGNORECASE,
)
_NEGATED_ASPECT_PREFIX_RE = re.compile(r"(?:不要|禁止|避免|不使用|不是|非)[^。；;，,。!?！？]{0,10}$")


def normalize_aspect_ratio_value(value: str) -> str:
    """Normalize a ratio or pixel dimension into a canonical ``width:height``."""
    raw = str(value or "").strip().replace("：", ":").replace("／", "/")
    match = re.fullmatch(r"(\d{1,5})\s*[:/]\s*(\d{1,5})", raw)
    if not match:
        match = re.fullmatch(r"(\d{2,5})\s*[x×✕Ｘ]\s*(\d{2,5})", raw, flags=re.IGNORECASE)
    if not match:
        return ""
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        return ""
    divisor = math.gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def _orientation_aspect_ratio(value: str) -> str:
    lowered = str(value or "").strip().lower()
    if lowered in {"竖屏", "竖图", "纵向", "人像构图", "portrait", "vertical"}:
        return "9:16"
    if lowered in {"横屏", "横图", "横向", "landscape", "horizontal"}:
        return "16:9"
    if lowered in {"方图", "方形", "正方形", "square"}:
        return "1:1"
    return ""


def _aspect_search_scope(text: str) -> str:
    """Prefer the user-supplement section appended by action builders."""
    raw = str(text or "")
    markers = list(_ASPECT_OVERRIDE_MARKER_RE.finditer(raw))
    if not markers:
        return raw
    return raw[markers[-1].end() :]


def _is_negated_aspect(text: str, start: int) -> bool:
    prefix = str(text or "")[max(0, int(start) - 14) : int(start)]
    return bool(_NEGATED_ASPECT_PREFIX_RE.search(prefix))


def _is_canvas_orientation(text: str, match: re.Match[str]) -> bool:
    orientation = match.group("orientation").lower()
    if orientation in {"竖屏", "竖图", "人像构图", "横屏", "横图", "方图"}:
        return True
    # Ambiguous words also describe clothes, props, or their layout. Accept
    # them only as a standalone request or next to a canvas/framing term.
    if text.strip(" \t\r\n。；;，,.!?！？").lower() == orientation:
        return True
    return bool(
        _CANVAS_ORIENTATION_PREFIX_RE.search(text[: match.start()])
        or _CANVAS_ORIENTATION_SUFFIX_RE.search(text[match.end() :])
    )


def extract_prompt_aspect_ratio(text: str) -> str:
    """Extract a prompt-provided aspect ratio, preferring explicit supplements.

    Numeric forms (``9:16``, ``9/16``, ``1024x1536``) win over orientation
    words.  A negated hint such as ``不要横屏`` is ignored.  When an action
    contains a ``用户补充要求优先：`` section, only that section is considered
    first so the user's extra request can override a template's framing.
    """
    # Pool IDs are metadata; e.g. sleep_square_neck_slip is not a square canvas.
    raw = re.sub(r"【[a-z][a-z0-9_]*:[^】\n]*】", "", str(text or ""), flags=re.IGNORECASE)
    if not raw.strip():
        return ""

    def find_in(scope: str) -> str:
        numeric_matches = [
            match
            for pattern in (_DIMENSION_ASPECT_RATIO_RE, _NUMERIC_ASPECT_RATIO_RE)
            for match in pattern.finditer(scope)
            if not _is_negated_aspect(scope, match.start())
        ]
        if numeric_matches:
            match = max(numeric_matches, key=lambda item: item.start())
            ratio = normalize_aspect_ratio_value(match.group(0))
            if ratio:
                return ratio
        orientation_matches = [
            match
            for match in _ORIENTATION_ASPECT_RE.finditer(scope)
            if not _is_negated_aspect(scope, match.start()) and _is_canvas_orientation(scope, match)
        ]
        if orientation_matches:
            return _orientation_aspect_ratio(max(orientation_matches, key=lambda item: item.start()).group("orientation"))
        return ""

    scoped = _aspect_search_scope(raw)
    return find_in(scoped) or (find_in(raw) if scoped != raw else "")


def extract_template_options(text: str) -> Tuple[str, dict[str, str], bool]:
    """Extract known creative variable options from arbitrary prompt positions.

    Examples::

        ``{角色}在{场景} --角色 宁红夜 --场景=庭院``
        ``--template-random`` / ``--随机变量`` enables random defaults.

    Values are one shell-like token, with a quoted value allowed for spaces.
    Unknown options are preserved for the existing option/preset parsers.
    """
    raw = str(text or "")
    values: dict[str, str] = {}
    randomize = False
    pattern = re.compile(
        r"(?<!\S)--(?P<name>[A-Za-z][A-Za-z0-9_-]*|[^\s=]+)"
        r"(?:\s*=\s*|\s+)"
        r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s]+)"
    )

    def replace(match: re.Match[str]) -> str:
        nonlocal randomize
        raw_name = str(match.group("name") or "").strip()
        lowered = raw_name.lower()
        if lowered in {"template-random", "randomize", "random-template"} or raw_name in {"随机变量", "随机缺省"}:
            # A value-looking token belongs to the prompt unless it is a
            # recognized boolean switch; this branch is handled below too.
            return match.group(0)
        key = TEMPLATE_OPTION_ALIASES.get(raw_name, TEMPLATE_OPTION_ALIASES.get(lowered, ""))
        if not key:
            return match.group(0)
        value = str(match.group("value") or "").strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1].strip()
        if value:
            values[key] = value
        return " "

    cleaned = pattern.sub(replace, raw)
    # Boolean switches do not need a value and therefore are handled after the
    # value-bearing expression.  They are removed only when standalone.
    switch = re.compile(r"(?<!\S)(?:--template-random|--randomize|--random-template|--随机变量|--随机缺省)(?=\s|$)", re.IGNORECASE)
    if switch.search(cleaned):
        randomize = True
        cleaned = switch.sub(" ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip(), values, randomize


def normalize_count(count: Any, max_count: int) -> int:
    try:
        value = int(float(str(count).strip()))
    except Exception:
        value = 1
    return max(1, min(max(1, int(max_count or 1)), value))


def parse_count_token(token: str) -> int:
    text = str(token or "").strip().translate(FULLWIDTH_DIGIT_TRANS)
    if not text:
        return 0
    match = re.fullmatch(r"([0-9]{1,3})(?:张|次|幅)?", text)
    if match:
        value = int(match.group(1))
        return value if value > 0 else 0


def split_attached_count_token(token: str) -> Tuple[str, int]:
    """Split shorthand such as ``3旗袍``, ``3张西施``, or ``西施3``."""
    text = str(token or "").strip().translate(FULLWIDTH_DIGIT_TRANS)
    if not text:
        return "", 0
    count = parse_count_token(text)
    if count:
        return "", count
    match = re.fullmatch(rf"({COUNT_PATTERN}){COUNT_SUFFIX_PATTERN}(.+)", text)
    if match:
        count = parse_count_token(match.group(1))
        remainder = match.group(2).strip()
        classifiers = "只位个名件套条张幅次本辆杯碗颗粒朵座间栋台部份种组对双"
        is_measure_phrase = bool(re.match(rf"[{classifiers}]", remainder))
        if count and remainder and not re.search(r"[\dA-Za-z]", remainder) and not is_measure_phrase:
            return remainder, count
    match = re.fullmatch(rf"(.+?)({COUNT_PATTERN}){COUNT_SUFFIX_PATTERN}", text)
    if match:
        count = parse_count_token(match.group(2))
        remainder = match.group(1).strip()
        if count and remainder and not re.search(r"[\dA-Za-z]", remainder):
            return remainder, count
    return text, 0


def command_tokens_for_count(text: str) -> List[str]:
    raw_tokens = re.sub(r"\s+", " ", str(text or "").strip()).split()
    tokens: List[str] = []
    for index, token in enumerate(raw_tokens):
        if index < 2:
            parts = [part.strip() for part in re.split(r"[/／]+", token) if part.strip()]
            count_like_parts = sum(1 for part in parts if parse_count_token(part))
            if 1 < len(parts) <= 2 and count_like_parts == 1:
                tokens.extend(parts)
                continue
        tokens.append(token)
    return tokens


def extract_explicit_count_option(tokens: List[str]) -> Tuple[List[str], int]:
    """Extract ``-c`` count options from any position in a command prompt."""
    for index, raw_token in enumerate(tokens):
        token = str(raw_token or "").strip().translate(FULLWIDTH_DIGIT_TRANS)
        lowered = token.lower()
        if lowered == "-c":
            if index + 1 >= len(tokens):
                continue
            count = parse_count_token(tokens[index + 1])
            if count:
                remaining = [
                    item for pos, item in enumerate(tokens) if pos not in {index, index + 1}
                ]
                return remaining, count
            continue

        if not lowered.startswith("-c"):
            continue
        value = token[2:]
        if value.startswith("="):
            value = value[1:]
        count = parse_count_token(value)
        if count:
            remaining = [item for pos, item in enumerate(tokens) if pos != index]
            return remaining, count
    return tokens, 0


def is_prompt_quantity(tokens: List[str], index: int) -> bool:
    """Keep natural prompt numbers such as ``约 20 岁`` out of legacy counts."""
    if not 0 <= index < len(tokens):
        return False
    token = str(tokens[index] or "").strip().translate(FULLWIDTH_DIGIT_TRANS)
    if not re.fullmatch(COUNT_PATTERN, token):
        return False
    if index + 1 >= len(tokens):
        return False
    following = str(tokens[index + 1] or "").strip().lower()
    return any(following == unit or following.startswith(unit) for unit in NON_COUNT_FOLLOWING_UNITS)


def extract_command_count(
    text: str,
    max_count: int,
    *,
    allow_attached: bool = False,
    allow_trailing: bool = False,
) -> Tuple[str, int]:
    """Extract a batch count from flexible command parameter positions."""
    tokens = command_tokens_for_count(text)
    if not tokens:
        return "", 1

    # ``-c`` is explicit, can be placed anywhere, and must win over a number
    # that happens to be part of the prompt, such as "20 岁".
    remaining, count = extract_explicit_count_option(tokens)
    if count:
        return " ".join(remaining).strip(), normalize_count(count, max_count)

    indices = [0, 1]
    if allow_trailing or allow_attached:
        indices.extend(range(2, len(tokens)))
    for index in dict.fromkeys(indices):
        if index >= len(tokens):
            continue
        count = parse_count_token(tokens[index])
        if count and not is_prompt_quantity(tokens, index):
            remaining = [token for pos, token in enumerate(tokens) if pos != index]
            return " ".join(remaining).strip(), normalize_count(count, max_count)
        if allow_attached:
            remainder, count = split_attached_count_token(tokens[index])
            if count:
                remaining = [token for pos, token in enumerate(tokens) if pos != index]
                if remainder:
                    remaining.insert(index, remainder)
                return " ".join(remaining).strip(), normalize_count(count, max_count)
    return " ".join(tokens).strip(), 1


_PROMPT_OPTION_RE = re.compile(r"--([a-zA-Z0-9_\-]+)(?:[=\s]+([^\s]+))?")
_COMMAND_RESOLUTION_RE = re.compile(r"(?<![\w-])(?:--res|-res)(?:\s+|=)([^\s]+)", re.IGNORECASE)
_PROMPT_RESOLUTION_FIELD_RE = re.compile(
    r"(?<![\w-])(分辨率|清晰度|resolution|quality|size)\s*[:：=]\s*([^\s，,；;。]+)",
    re.IGNORECASE,
)
_PROMPT_RESOLUTION_TIER_RE = re.compile(r"(?<![a-z0-9_-])([124]k)(?![a-z0-9_])", re.IGNORECASE)
_ASPECT_OPTIONS = {"ar", "aspect", "aspect_ratio", "ratio"}
_RESOLUTION_OPTIONS = {"resolution", "res", "quality", "size"}


def _resolution_option_value(value: str, *, size: bool = False) -> str:
    text = str(value or "").strip().rstrip("。；;，,.")
    upper = text.upper()
    if upper in {"1K", "2K", "4K"}:
        return upper
    if size:
        if "4096" in upper:
            return "4K"
        if "2048" in upper:
            return "2K"
        if "1024" in upper:
            return "1K"
    return text


def _prompt_resolution_value(text: str) -> str:
    command_matches = list(_COMMAND_RESOLUTION_RE.finditer(text))
    if command_matches:
        return _resolution_option_value(command_matches[-1].group(1))
    candidates = [
        (match.start(), _resolution_option_value(match.group(2), size=match.group(1).lower() == "size"))
        for match in _PROMPT_RESOLUTION_FIELD_RE.finditer(text)
    ]
    candidates.extend(
        (match.start(), _resolution_option_value(match.group(1)))
        for match in _PROMPT_RESOLUTION_TIER_RE.finditer(text)
    )
    for match in _PROMPT_OPTION_RE.finditer(text):
        key = match.group(1).lower().replace("-", "_")
        if key in {"resolution", "quality", "size"} and match.group(2):
            candidates.append((match.start(), _resolution_option_value(match.group(2), size=key == "size")))
    return max(candidates, key=lambda item: item[0])[1] if candidates else ""


def merge_quoted_prompt(inline: str, quoted: str, *, allow_attached_count: bool = False) -> str:
    """Fill a controls-only request from its quote; current controls win."""
    inline = str(inline or "").strip()
    quoted = str(quoted or "").strip()
    if not inline:
        return quoted
    if not quoted:
        return inline
    without_count, _ = extract_command_count(inline, 100, allow_attached=allow_attached_count, allow_trailing=True)
    has_count = without_count != " ".join(command_tokens_for_count(inline))
    without_options, _, _ = parse_prompt_options(without_count)
    body, _, _ = extract_template_options(without_options)
    if body:
        return inline

    if has_count:
        quoted, _ = extract_command_count(quoted, 100, allow_attached=allow_attached_count, allow_trailing=True)
    overridden = set()
    for match in _PROMPT_OPTION_RE.finditer(inline):
        key = match.group(1).lower().replace("-", "_")
        if match.group(2):
            if key in _ASPECT_OPTIONS:
                overridden.update(_ASPECT_OPTIONS)
            elif key in _RESOLUTION_OPTIONS:
                overridden.update(_RESOLUTION_OPTIONS)
    if _prompt_resolution_value(inline):
        overridden.update(_RESOLUTION_OPTIONS)

    def keep_unless_overridden(match: re.Match[str]) -> str:
        key = match.group(1).lower().replace("-", "_")
        return " " if key in overridden and match.group(2) else match.group(0)

    quoted = _PROMPT_OPTION_RE.sub(keep_unless_overridden, quoted)
    if overridden.intersection(_RESOLUTION_OPTIONS):
        quoted = _COMMAND_RESOLUTION_RE.sub(" ", quoted)
        quoted = _PROMPT_RESOLUTION_FIELD_RE.sub(" ", quoted)
        quoted = _PROMPT_RESOLUTION_TIER_RE.sub(" ", quoted)
    return " ".join(f"{quoted} {inline}".split())


def parse_prompt_options(
    text: str,
    aspect_ratio: str = "",
    resolution: str = "",
    *,
    default_aspect_ratio: str = "9:16",
    default_resolution: str = "自动",
    preserve_whitespace: bool = False,
) -> Tuple[str, str, str]:
    prompt = str(text or "").strip()
    aspect = str(aspect_ratio or default_aspect_ratio or "9:16").strip() or "9:16"
    resol = str(resolution or default_resolution or "自动").strip() or "自动"
    option_aspect = ""

    resol = _prompt_resolution_value(prompt) or resol
    prompt = _COMMAND_RESOLUTION_RE.sub(" ", prompt)
    prompt = _PROMPT_RESOLUTION_FIELD_RE.sub(" ", prompt)

    matches = list(_PROMPT_OPTION_RE.finditer(prompt))
    for match in reversed(matches):
        key = match.group(1).lower().replace("-", "_")
        value = str(match.group(2) or "").strip()
        if key in _ASPECT_OPTIONS and value:
            value = value.rstrip("。；;，,.")
            option_aspect = normalize_aspect_ratio_value(value) or value
            aspect = option_aspect
            prompt = prompt[: match.start()] + prompt[match.end() :]
        elif key in {"resolution", "quality", "size"} and value:
            prompt = prompt[: match.start()] + prompt[match.end() :]
        elif key == "res" and value:
            prompt = prompt[: match.start()] + prompt[match.end() :]
    prompt = _PROMPT_RESOLUTION_TIER_RE.sub(" ", prompt)
    # Template and natural-language framing is more specific than the global
    # setting (or a preset fallback). An explicit ``--ar`` remains strongest.
    if not option_aspect:
        detected_aspect = extract_prompt_aspect_ratio(prompt)
        if detected_aspect:
            aspect = detected_aspect
    cleaned_prompt = prompt.strip() if preserve_whitespace else re.sub(r"\s+", " ", prompt).strip()
    return cleaned_prompt, aspect, resol


def resolve_image_preset(
    prompt: str,
    aspect_ratio: str,
    resolution: str,
    *,
    presets: Any,
    default_aspect_ratio: str,
    default_resolution: str,
) -> Tuple[str, str, str, str, str]:
    input_resolution = _prompt_resolution_value(str(prompt or ""))
    cleaned_prompt, aspect, resol = parse_prompt_options(
        prompt,
        aspect_ratio,
        resolution,
        default_aspect_ratio=default_aspect_ratio,
        default_resolution=default_resolution,
    )
    resolved = presets.resolve(cleaned_prompt)
    preset_name = str(resolved.get("preset_name") or "").strip()
    if preset_name:
        cleaned_prompt = str(resolved.get("prompt") or cleaned_prompt).strip()
        preset_aspect = str(resolved.get("aspect_ratio") or "").strip()
        preset_resolution = str(resolved.get("resolution") or "").strip()
        if preset_resolution and resol == default_resolution and not input_resolution:
            resol = preset_resolution
        cleaned_prompt, _, resol = parse_prompt_options(
            cleaned_prompt, aspect, resol,
            default_aspect_ratio=default_aspect_ratio,
            default_resolution=default_resolution,
            preserve_whitespace=True,
        )
        resol = input_resolution or resol
        detected_aspect = extract_prompt_aspect_ratio(cleaned_prompt)
        if detected_aspect:
            aspect = detected_aspect
        elif preset_aspect and aspect == default_aspect_ratio:
            aspect = preset_aspect
    return (
        cleaned_prompt,
        aspect,
        resol,
        preset_name,
        str(resolved.get("description") or "").strip(),
    )


def expand_user_text_with_preset(
    raw_text: str,
    *,
    presets: Any,
    default_aspect_ratio: str,
    default_resolution: str,
) -> Tuple[str, str, str, str]:
    """Resolve preset parameters in any position while retaining other text."""
    text = str(raw_text or "").strip()
    if not text:
        return "", "", "", ""
    try:
        presets.load()
    except Exception:
        pass
    expanded, aspect, resolution, preset_name, _ = resolve_image_preset(
        text,
        "",
        "",
        presets=presets,
        default_aspect_ratio=default_aspect_ratio,
        default_resolution=default_resolution,
    )
    if preset_name:
        return str(expanded or text).strip(), aspect, resolution, preset_name

    cleaned, aspect, resolution = parse_prompt_options(
        text,
        default_aspect_ratio=default_aspect_ratio,
        default_resolution=default_resolution,
    )
    pieces = re.split(rf"({PROMPT_SEPARATOR_PATTERN})", cleaned)
    output: List[str] = []
    found_name = ""
    for piece in pieces:
        if not piece or re.fullmatch(PROMPT_SEPARATOR_PATTERN, piece):
            output.append(piece)
            continue
        resolved = presets.resolve(piece)
        part_name = str(resolved.get("preset_name") or "").strip()
        if not part_name:
            output.append(piece)
            continue
        output.append(str(resolved.get("prompt") or piece).strip())
        if not found_name:
            found_name = part_name
            part_aspect = str(resolved.get("aspect_ratio") or "").strip()
            part_resolution = str(resolved.get("resolution") or "").strip()
            detected_part_aspect = extract_prompt_aspect_ratio(output[-1])
            if detected_part_aspect:
                aspect = detected_part_aspect
            elif part_aspect and aspect == default_aspect_ratio:
                aspect = part_aspect
            if part_resolution and resolution == default_resolution:
                resolution = part_resolution
    expanded = "".join(output).strip() or cleaned
    expanded, _, resolution = parse_prompt_options(
        expanded, aspect, resolution,
        default_aspect_ratio=default_aspect_ratio,
        default_resolution=default_resolution,
        preserve_whitespace=True,
    )
    resolution = _prompt_resolution_value(text) or resolution
    return expanded, aspect, resolution, found_name


def expand_cos_user_text_with_preset(
    raw_text: str,
    *,
    presets: Any,
    default_aspect_ratio: str,
    default_resolution: str,
) -> Tuple[str, str, str, str]:
    """Expand one COS preset token without changing the pool matching query."""
    text = str(raw_text or "").strip()
    if not text:
        return "", "", "", ""
    expanded, aspect, resolution, preset_name = expand_user_text_with_preset(
        text,
        presets=presets,
        default_aspect_ratio=default_aspect_ratio,
        default_resolution=default_resolution,
    )
    if preset_name:
        return expanded, aspect, resolution, preset_name

    pieces = re.split(rf"({PROMPT_SEPARATOR_PATTERN})", expanded)
    output: List[str] = []
    found_name = ""
    for piece in pieces:
        if not piece or re.fullmatch(PROMPT_SEPARATOR_PATTERN, piece):
            output.append(piece)
            continue
        part_expanded, part_aspect, part_resolution, part_name = expand_user_text_with_preset(
            piece,
            presets=presets,
            default_aspect_ratio=default_aspect_ratio,
            default_resolution=default_resolution,
        )
        if not part_name:
            output.append(piece)
            continue
        output.append(part_expanded)
        if not found_name:
            found_name = part_name
            if aspect == default_aspect_ratio and part_aspect:
                aspect = part_aspect
            if resolution == default_resolution and part_resolution:
                resolution = part_resolution
    return "".join(output).strip(), aspect, resolution, found_name


def normalize_preset_input(text: str) -> str:
    return str(text or "").strip().replace("\r", " ").replace("\n", " ")


def split_preset_command(text: str) -> Tuple[str, str]:
    value = normalize_preset_input(text)
    if not value:
        return "", ""
    if " " in value:
        head, tail = value.split(" ", 1)
        return head.strip(), tail.strip()
    return value, ""
