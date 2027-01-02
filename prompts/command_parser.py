"""Shared parsing for image command counts, options, and prompt presets."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, List, Tuple

from ..core.utils import normalize_aspect_ratio_value, normalize_image_aspect_value, normalize_image_resolution_value, parse_image_dimensions
from ..core.gif_animation import GIF_FRAME_HINT_RE, clamp_gif_frame_hints, gif_frames_from_prompt

FULLWIDTH_DIGIT_TRANS = str.maketrans("０１２３４５６７８９", "0123456789")
# Counts intentionally use Arabic numerals only.  Chinese number words are
# common in character names and prompt text (for example, 七七) and must not
# be mistaken for a batch count.
COUNT_PATTERN = r"[0-9]{1,3}"
COUNT_SUFFIX_PATTERN = r"(?:张|次|幅)?"
PROMPT_SEPARATOR_PATTERN = r"[\s·/／、，,：:（）()\[\]【】;；。.!！？?]+"
NON_COUNT_FOLLOWING_UNITS = {
    "岁", "年", "月", "日", "号", "点", "时", "分", "秒", "帧",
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
    r"(?<![\dA-Za-z])(?P<width>\d{1,5})\s*[:：/／]\s*(?P<height>\d{1,5})(?![\dA-Za-z])"
)
_DIMENSION_ASPECT_RATIO_RE = re.compile(
    r"(?<![\dA-Za-z])(?P<width>\d{2,5})\s*[x×✕Ｘ]\s*(?P<height>\d{2,5})(?![\dA-Za-z])",
    re.IGNORECASE,
)
_ORIENTATION_ASPECT_RE = re.compile(
    r"(?P<orientation>竖屏|竖图|窄图|纵向|人像构图|横屏|横图|宽图|横向|小方图|方图|防图|正方形|方形|"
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
REFERENCE_ASPECT = "原比例"
_REFERENCE_ASPECT_FIELD_RE = re.compile(
    r"(?<!\w)(?:(?:(?:画面|画幅|画布|图片)?比例|宽高比)[ \t]*[:：=][ \t]*)?原比例(?!\w)"
)
_AUTOMATIC_ASPECT_FIELD_RE = re.compile(
    r"(?<!\w)(?:自动比例|(?:(?:画面|画幅|画布|图片)?比例|宽高比)[ \t]*[:：=][ \t]*(?:自动|auto|automatic))(?!\w)", re.I,
)
_PROMPT_ASPECT_FIELD_RE = re.compile(
    r"(?<![\w-])(?:(?:画面|画幅|画布|图片)?比例|宽高比)\s*[:：=]\s*"
    r"(?P<value>\d{1,5}\s*[:：/／]\s*\d{1,5}|\d{2,5}\s*[x×✕Ｘ]\s*\d{2,5}|"
    r"小方图|横图|竖图|方图|防图|宽图|窄图|横屏|竖屏|原比例|自动比例|自动|auto|automatic)(?!\w)", re.I,
)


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
    if orientation in {"竖屏", "竖图", "窄图", "人像构图", "横屏", "横图", "宽图", "方图", "防图", "小方图"}:
        return True
    # Ambiguous words also describe clothes, props, or their layout. Accept
    # them only as a standalone request or next to a canvas/framing term.
    if text.strip(" \t\r\n。；;，,.!?！？").lower() == orientation:
        return True
    return bool(
        _CANVAS_ORIENTATION_PREFIX_RE.search(text[: match.start()])
        or _CANVAS_ORIENTATION_SUFFIX_RE.search(text[match.end() :])
    )


def _extract_prompt_aspect_value(text: str) -> str:
    """Extract a prompt-provided aspect ratio, preferring explicit supplements.

    Explicit width:height wins over orientation words, which win over pixel
    sizes. A negated hint such as ``不要横屏`` is ignored. When an action
    contains a ``用户补充要求优先：`` section, only that section is considered
    first so the user's extra request can override a template's framing.
    """
    # Pool IDs are metadata; e.g. sleep_square_neck_slip is not a square canvas.
    raw = re.sub(r"【[a-z][a-z0-9_]*:[^】\n]*】", "", str(text or ""), flags=re.IGNORECASE)
    if not raw.strip():
        return ""

    def find_in(scope: str) -> str:
        fields = [match for match in _PROMPT_ASPECT_FIELD_RE.finditer(scope)
            if not _is_negated_aspect(scope, match.start())]
        if fields:
            return fields[-1].group("value")
        modes = [
            (match.start(), value)
            for pattern, value in ((_REFERENCE_ASPECT_FIELD_RE, REFERENCE_ASPECT), (_AUTOMATIC_ASPECT_FIELD_RE, "自动"))
            for match in pattern.finditer(scope)
            if not _is_negated_aspect(scope, match.start())
        ]
        if modes:
            return max(modes)[1]
        numeric_matches = [
            match
            for pattern in (_DIMENSION_ASPECT_RATIO_RE, _NUMERIC_ASPECT_RATIO_RE)
            for match in pattern.finditer(scope)
            if not _is_negated_aspect(scope, match.start())
        ]
        # Explicit width:height is stronger than a fallback pixel size.
        ratios = [match for match in numeric_matches if _NUMERIC_ASPECT_RATIO_RE.fullmatch(match.group(0))]
        if ratios:
            match = max(ratios, key=lambda item: item.start())
            if normalize_aspect_ratio_value(match.group(0)):
                return match.group(0)
        orientation_matches = [
            match
            for match in _ORIENTATION_ASPECT_RE.finditer(scope)
            if not _is_negated_aspect(scope, match.start()) and _is_canvas_orientation(scope, match)
        ]
        if orientation_matches:
            return max(orientation_matches, key=lambda item: item.start()).group("orientation")
        if numeric_matches:
            match = max(numeric_matches, key=lambda item: item.start())
            if normalize_aspect_ratio_value(match.group(0)):
                return match.group(0)
        return ""

    scoped = _aspect_search_scope(raw)
    return find_in(scoped) or (find_in(raw) if scoped != raw else "")


def extract_prompt_aspect_ratio(text: str) -> str:
    return normalize_image_aspect_value(_extract_prompt_aspect_value(text))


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


MODEL_OPTION_PATTERN = re.compile(
    r"(?<!\S)-{1,2}(?:model|模型)(?:\s*=\s*|\s+)"
    r"(?P<value>\"[^\"]*\"|'[^']*'|[^\s]+)"
)


def extract_model_option(text: str) -> Tuple[str, str]:
    """Pull a model selection option out of a generation command.

    Examples::

        ``/画 -model 神秘模型 雪夜少女``      -> ("雪夜少女", "神秘模型")
        ``/文生图 --model=lyzm/gpt-image-2.6 猫`` -> ("猫", "lyzm/gpt-image-2.6")

    A bare model name is matched by the caller against every enabled channel,
    so no channel is required; ``channel/model`` pins one channel.  Only the
    first option is honoured and the remaining text keeps its other options.
    """
    raw = str(text or "")
    model = ""

    def replace(match: re.Match[str]) -> str:
        nonlocal model
        if model:
            return match.group(0)
        value = str(match.group("value") or "").strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1].strip()
        if value:
            model = value
        return " "

    cleaned = MODEL_OPTION_PATTERN.sub(replace, raw)
    return re.sub(r"\s+", " ", cleaned).strip(), model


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
        classifiers = "只位个名件套条张幅次本辆杯碗颗粒朵座间栋台部份种组对双帧"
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
    allow_legacy: bool = True,
) -> Tuple[str, int]:
    """Extract explicit counts anywhere, or legacy counts in the prefix.

    ``allow_legacy=False`` keeps only unambiguous ``-c`` controls.  Prompt text
    that arrives from a quoted or merged message is data, not command syntax, so
    a leading ``4 adult anime women`` must stay in the prompt.
    """
    tokens = command_tokens_for_count(text)
    if not tokens:
        return "", 1

    # ``-c`` is explicit, can be placed anywhere, and must win over a number
    # that happens to be part of the prompt, such as "20 岁".
    remaining, count = extract_explicit_count_option(tokens)
    if count:
        return " ".join(remaining).strip(), normalize_count(count, max_count)
    if not allow_legacy:
        return " ".join(tokens).strip(), 1

    prefix_length = 3 if allow_trailing or allow_attached else 2
    for index in range(min(prefix_length, len(tokens))):
        # Comma-separated tags and weight groups mark prompt content, not
        # command parameters (e.g. "1.2::playstation 2 graphics::").
        if re.search(r"[,，]|::", tokens[index]):
            break
        if index and tokens[index - 1].startswith("-"):
            continue
        if is_prompt_quantity(tokens, index):
            continue
        count = parse_count_token(tokens[index])
        if count:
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


_OPTION_VALUE = r"(?:\d{2,5}\s*[x×✕Ｘ]\s*\d{2,5}|\d{1,5}\s*[:：/／]\s*\d{1,5}|[^\s]+)"
_PROMPT_OPTION_RE = re.compile(rf"--([a-zA-Z0-9_\-]+)(?:[=\s]+({_OPTION_VALUE}))?", re.I)
_COMMAND_RESOLUTION_RE = re.compile(rf"(?<![\w-])(?:--res|-res)(?:\s+|=)({_OPTION_VALUE})", re.I)
_PROMPT_RESOLUTION_FIELD_RE = re.compile(
    r"(?<![\w-])(分辨率|清晰度|画质|尺寸|resolution|quality|size)\s*[:：=]\s*"
    r"(\d{2,5}\s*[x×✕Ｘ]\s*\d{2,5}|[^\s，,；;。]+)",
    re.IGNORECASE,
)
_PROMPT_RESOLUTION_TIER_RE = re.compile(r"(?<![a-z0-9_-])([1248]k)(?![a-z0-9_])", re.IGNORECASE)
_AUTOMATIC_RESOLUTION_RE = re.compile(r"(?<!\w)自动(?:画质|清晰度|分辨率)(?!\w)")
_ASPECT_OPTIONS = {"ar", "aspect", "aspect_ratio", "ratio"}
_RESOLUTION_OPTIONS = {"resolution", "res", "quality", "size"}
# Preserve prose delimiters, but do not accept an invalid value such as gif.png.
_OUTPUT_FORMAT_RE = re.compile(
    r"(?<!\S)--(?:format|output[-_]format)(?:[=\s]+([^\s，,、；;。!?！？]+?)?)?"
    r"(?=\s|$|[，,、；;。!?！？]|\.+(?:\s|$))", re.IGNORECASE,
)
_GIF_FRAME_HINT_RE = GIF_FRAME_HINT_RE
_GIF_REQUEST_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:生成|制作|输出|导出|做|改成|转换成)\s*(?:一[个张份]\s*)?gif(?![A-Za-z0-9_./-])"
    r"|(?<![A-Za-z0-9_./-])gif\s*(?:动图|动画)", re.I,
)


def extract_gif_frame_hint(text: str) -> str:
    matches = list(_GIF_FRAME_HINT_RE.finditer(str(text or "")))
    return matches[-1].group(0) if matches else ""


def extract_gif_options(text: str, *, original_text: str = "") -> Tuple[str, int]:
    original_hint = extract_gif_frame_hint(original_text)
    frames = gif_frames_from_prompt(original_hint or text)
    return clamp_gif_frame_hints(text, frames), frames


def extract_output_format(text: str, *, original_text: str = "") -> Tuple[str, str]:
    """Consume format options, or infer GIF from a frame hint kept in the prompt.

    Explicit options win over frame hints; the original user's option wins
    over options introduced by preset expansion or prompt rewriting.
    """
    output_format = ""

    def consume(match: re.Match[str]) -> str:
        nonlocal output_format
        value = str(match.group(1) or "").strip("\"'").lower()
        if value == "jpg":
            value = "jpeg"
        if value not in {"png", "jpeg", "webp", "gif"}:
            raise ValueError("输出格式仅支持 png、jpeg、webp、gif，例如 --format gif")
        output_format = value
        return ""

    cleaned = _OUTPUT_FORMAT_RE.sub(consume, str(text or "")).strip()
    original_cleaned = _OUTPUT_FORMAT_RE.sub(consume, str(original_text or "")).strip()
    if not output_format and (
        extract_gif_frame_hint(cleaned) or extract_gif_frame_hint(original_cleaned)
        or _GIF_REQUEST_RE.search(cleaned) or _GIF_REQUEST_RE.search(original_cleaned)
    ):
        output_format = "gif"
    return cleaned, output_format


def _has_aspect_option(text: str) -> bool:
    return any(
        match.group(1).lower().replace("-", "_") in _ASPECT_OPTIONS and match.group(2)
        for match in _PROMPT_OPTION_RE.finditer(text)
    )


def extract_requested_aspect_value(text: str) -> str:
    options = [match for match in _PROMPT_OPTION_RE.finditer(str(text or ""))
        if match.group(1).lower().replace("-", "_") in _ASPECT_OPTIONS and match.group(2)]
    if options:
        return options[-1].group(2).rstrip("。；;，,.")
    return _extract_prompt_aspect_value(text)


def extract_requested_aspect_ratio(text: str) -> str:
    return normalize_image_aspect_value(extract_requested_aspect_value(text))


def _strip_aspect_modes(text: str) -> str:
    for pattern in (_PROMPT_ASPECT_FIELD_RE, _REFERENCE_ASPECT_FIELD_RE, _AUTOMATIC_ASPECT_FIELD_RE):
        original = text
        text = pattern.sub(lambda match: match.group(0) if _is_negated_aspect(original, match.start()) else " ", text)
    return text


def _prompt_resolution_value(text: str) -> str:
    candidates = []

    def add(start: int, value: str, command: bool = False) -> None:
        raw = value.rstrip("。；;，,.")
        # A quality tier (including automatic) beats a fallback pixel size;
        # --res/-res retain precedence among quality controls.
        priority = 0 if parse_image_dimensions(raw) else 2 if command else 1
        candidates.append((priority, start, normalize_image_resolution_value(raw)))

    for match in _COMMAND_RESOLUTION_RE.finditer(text):
        add(match.start(), match.group(1), command=True)
    for match in _PROMPT_RESOLUTION_FIELD_RE.finditer(text):
        add(match.start(), match.group(2))
    for pattern in (_PROMPT_RESOLUTION_TIER_RE, _AUTOMATIC_RESOLUTION_RE):
        for match in pattern.finditer(text):
            if not _is_negated_aspect(text, match.start()):
                add(match.start(), match.group(0))
    for match in _PROMPT_OPTION_RE.finditer(text):
        key = match.group(1).lower().replace("-", "_")
        if key in {"resolution", "quality", "size"} and match.group(2):
            add(match.start(), match.group(2))
    return max(candidates)[2] if candidates else ""


def typed_prompt_body(text: str) -> str:
    """Return whatever prompt content the user actually typed themselves.

    Counts, ``-model``, aspect/resolution/format options, template variables and
    preset names are controls rather than content, so an empty result means the
    prompt comes from a quoted, merged or forwarded message and its numbers must
    not be read as command parameters.
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    body = re.sub(r"^[/!！.][^\s]*\s*", " ", raw, count=1)
    body, _count = extract_command_count(body, 100, allow_attached=True, allow_trailing=True)
    body, _values, _random = extract_template_options(body)
    body, _model = extract_model_option(body)
    try:
        body, _format = extract_output_format(body)
    except ValueError:
        pass
    body, _aspect, _resolution = parse_prompt_options(body)
    body, _preset = split_preset_command(body)
    body = re.sub(r"(?:张|次|幅|组)\s*$", "", body.strip())
    return re.sub(r"\s+", " ", body).strip()


def merge_quoted_prompt(inline: str, quoted: str, *, allow_attached_count: bool = False) -> str:
    """Fill a controls-only request from its quote; current controls win."""
    inline = str(inline or "").strip()
    quoted = str(quoted or "").strip()
    if not inline:
        return quoted
    if not quoted:
        return inline
    without_count, inline_count = extract_command_count(inline, 100, allow_attached=allow_attached_count, allow_trailing=True)
    has_count = without_count != " ".join(command_tokens_for_count(inline))
    without_options, _, _ = parse_prompt_options(without_count)
    # ``-model`` is a control, not prompt content; leaving it in ``body`` would
    # make a controls-only command look self-sufficient and drop its quoted prompt.
    without_options = extract_model_option(without_options)[0]
    try:
        without_options, _ = extract_output_format(without_options)
    except ValueError:
        return inline
    body, _, _ = extract_template_options(without_options)
    requested_aspect = extract_requested_aspect_ratio(inline)
    if requested_aspect:
        body = _strip_aspect_modes(body)
        for pattern in (_ORIENTATION_ASPECT_RE, _NUMERIC_ASPECT_RATIO_RE, _DIMENSION_ASPECT_RATIO_RE):
            body = pattern.sub(" ", body)
        body = re.sub(r"(?:画面|画幅|画布|图片)?比例\s*[:：=]", " ", body).strip(" \t\r\n。；;，,.!?！？")
    if body:
        return inline

    if has_count:
        quoted, _ = extract_command_count(quoted, 100, allow_attached=allow_attached_count, allow_trailing=True)
        # The current count moves past the quoted body; make it explicit so
        # downstream parsing never needs to scan that body for a bare number.
        inline = f"{without_count} -c {inline_count}".strip()
    if requested_aspect and not _has_aspect_option(inline):
        # Preserve quality/count/format controls and the original NAI alias.
        value = extract_requested_aspect_value(without_count)
        inline = _ORIENTATION_ASPECT_RE.sub(" ", _strip_aspect_modes(inline))
        inline = f"{inline.strip(' 。；;，,.!?！？')} --ar {value}".strip()
    overridden = set()
    for match in _PROMPT_OPTION_RE.finditer(inline):
        key = match.group(1).lower().replace("-", "_")
        if match.group(2):
            if key in _ASPECT_OPTIONS:
                overridden.update(_ASPECT_OPTIONS)
            elif key in _RESOLUTION_OPTIONS:
                overridden.update(_RESOLUTION_OPTIONS)
            elif key in {"format", "output_format"}:
                overridden.update({"format", "output_format"})
    if _prompt_resolution_value(inline):
        overridden.update(_RESOLUTION_OPTIONS)
    if _REFERENCE_ASPECT_FIELD_RE.search(inline):
        overridden.update(_ASPECT_OPTIONS)

    def keep_unless_overridden(match: re.Match[str]) -> str:
        key = match.group(1).lower().replace("-", "_")
        return " " if key in overridden and match.group(2) else match.group(0)

    if overridden.intersection({"format", "output_format"}):
        quoted = _OUTPUT_FORMAT_RE.sub(" ", quoted)
    quoted = _PROMPT_OPTION_RE.sub(keep_unless_overridden, quoted)
    if overridden.intersection(_ASPECT_OPTIONS):
        quoted = _REFERENCE_ASPECT_FIELD_RE.sub(" ", quoted)
    if overridden.intersection(_RESOLUTION_OPTIONS):
        quoted = _COMMAND_RESOLUTION_RE.sub(" ", quoted)
        quoted = _PROMPT_RESOLUTION_FIELD_RE.sub(" ", quoted)
        quoted = _PROMPT_RESOLUTION_TIER_RE.sub(" ", quoted)
    return " ".join(f"{quoted} {inline}".split())


@dataclass(frozen=True)
class ParsedImageCommand:
    """Current-turn image command controls separated from quoted material.

    ``inline_prompt`` holds the user's own prompt text after removing current
    count/model controls.  ``material_prompt`` is quoted or forwarded text kept
    verbatim as prompt data (never re-scanned for ``-c`` or legacy counts).
    ``prompt`` is the prompt body downstream preset/template expansion should
    use; ``count_source`` and ``prompt_source`` describe provenance for records.
    """

    inline_prompt: str = ""
    material_prompt: str = ""
    prompt: str = ""
    requested_count: int = 1
    model_request: str = ""
    count_source: str = "default"
    prompt_source: str = "inline"


def _extract_inline_count_with_source(
    text: str,
    max_count: int,
    *,
    allow_attached: bool = False,
    allow_trailing: bool = True,
) -> Tuple[str, int, str]:
    """Mirror :func:`extract_command_count` on current-turn text with provenance."""
    tokens = command_tokens_for_count(text)
    if not tokens:
        return "", 1, "default"
    remaining, count = extract_explicit_count_option(tokens)
    if count:
        return " ".join(remaining).strip(), normalize_count(count, max_count), "explicit_option"
    prefix_length = 3 if allow_trailing or allow_attached else 2
    for index in range(min(prefix_length, len(tokens))):
        if re.search(r"[,，]|::", tokens[index]):
            break
        if index and tokens[index - 1].startswith("-"):
            continue
        if is_prompt_quantity(tokens, index):
            continue
        count = parse_count_token(tokens[index])
        if not count and allow_attached:
            remainder, count = split_attached_count_token(tokens[index])
            if count:
                rest = [token for pos, token in enumerate(tokens) if pos != index]
                if remainder:
                    rest.insert(index, remainder)
                return " ".join(rest).strip(), normalize_count(count, max_count), "legacy_attached"
            continue
        if count:
            rest = [token for pos, token in enumerate(tokens) if pos != index]
            return " ".join(rest).strip(), normalize_count(count, max_count), "legacy_count"
    return " ".join(tokens).strip(), 1, "default"


def parse_inline_image_controls(
    inline_text: str,
    max_count: int,
    *,
    allow_attached: bool = False,
    allow_trailing: bool = True,
) -> Tuple[str, int, str, str]:
    """Parse count and ``-model`` controls from current-turn text only.

    Returns ``(body, requested_count, model_request, count_source)``.  Material
    from quotes or forwards must never be passed to this function.
    """
    raw = str(inline_text or "").strip()
    # Remove the whole model option before scanning legacy count tokens. A
    # quoted model name may contain standalone digits (for example, ``Flux 2
    # Pro``), which are part of the model name rather than a batch count.
    raw, model_request = extract_model_option(raw)
    body, count, count_source = _extract_inline_count_with_source(
        raw,
        max_count,
        allow_attached=allow_attached,
        allow_trailing=allow_trailing,
    )
    return body, count, model_request, count_source


def inline_typed_prose(text: str) -> str:
    """Return current-turn text with controls (count/model/aspect/format/template) removed."""
    body = re.sub(r"(?:张|次|幅|组)\s*$", "", str(text or "").strip()).strip()
    try:
        body, _ = extract_output_format(body)
    except ValueError:
        pass
    body, _, _ = parse_prompt_options(body)
    body, _values, _random = extract_template_options(body)
    return re.sub(r"(?:张|次|幅|组)\s*$", "", body.strip()).strip()


def clean_material_controls(material: str) -> str:
    """Remove quoted routing/count instructions without consuming prose or line breaks."""
    material = re.sub(r'(?<!\S)--?c(?:[ \t]*[=:][ \t]*|[ \t]+)[0-9０-９]{1,3}(?:张|次|幅)?(?=\s|$)', ' ', material, flags=re.I)
    material = re.sub(r"(?<!\S)--?model(?:[ \t]*[=:][ \t]*|[ \t]+)(?:\"[^\"\n]*\"|'[^'\n]*'|\S+)", ' ', material, flags=re.I)
    return re.sub(r'[ \t]+$', '', material, flags=re.M).strip()


def build_parsed_image_command(
    inline_text: str,
    material_prompt: str,
    max_count: int,
    *,
    allow_attached: bool = False,
    allow_trailing: bool = True,
    has_forward_material: bool = False,
) -> ParsedImageCommand:
    """Assemble a :class:`ParsedImageCommand` before merging materials.

    Count and ``-model`` come exclusively from ``inline_text``.  Prompt text
    uses ``inline_prompt`` when the user wrote prose this turn; otherwise the
    quoted/forward ``material_prompt`` supplies the prose without being parsed
    for controls (so a leading ``4`` in material stays in the prompt).
    """
    material = re.sub(r"[ \t]+", " ", str(material_prompt or "").strip())
    body, count, model_request, count_source = parse_inline_image_controls(
        inline_text,
        max_count,
        allow_attached=allow_attached,
        allow_trailing=allow_trailing,
    )
    prose = inline_typed_prose(body)
    material_kind = "forward" if has_forward_material else "quote"
    cleaned_material_body = clean_material_controls(material)

    if prose and material:
        # User supplied their own prose this turn: current text leads, material
        # is separate (only forward supplements join by default; quoted text is
        # available separately via ``material_prompt`` like before).
        if has_forward_material:
            prompt = f"{body}\n{cleaned_material_body}".strip()
        else:
            prompt = body
        prompt_source = "inline+forward" if has_forward_material and cleaned_material_body else "inline"
    elif prose:
        prompt = body
        prompt_source = "inline"
    elif material:
        prompt = apply_inline_options_to_material(body, cleaned_material_body)
        prompt_source = material_kind
    else:
        prompt = body
        prompt_source = material_kind if material else ("inline_controls" if str(inline_text or "").strip() else "empty")

    return ParsedImageCommand(
        inline_prompt=body,
        material_prompt=material,
        prompt=prompt,
        requested_count=count,
        model_request=model_request,
        count_source=count_source,
        prompt_source=prompt_source,
    )


def _inline_option_suffix(inline_text: str) -> str:
    """Extract only current-turn ``--option`` controls to override material."""
    text = str(inline_text or "")
    options: List[str] = []
    for match in _PROMPT_OPTION_RE.finditer(text):
        if match.group(2):
            options.append(f"--{match.group(1)} {match.group(2)}")
    if _COMMAND_RESOLUTION_RE.search(text):
        for match in _COMMAND_RESOLUTION_RE.finditer(text):
            options.append(f"--res {match.group(1)}")
    return " ".join(options)


def apply_inline_options_to_material(body_without_count: str, material: str) -> str:
    """Override material geometry/format options with current-turn options.

    Only option tokens are read from ``material`` for override purposes; bare
    numbers and ``-c`` inside material are never extracted as counts.  Current
    count controls never touch material digits.
    """
    overrides: List[str] = []
    inline_text = str(body_without_count or "")
    for match in _PROMPT_OPTION_RE.finditer(inline_text):
        key = match.group(1).lower().replace("-", "_")
        if key in _ASPECT_OPTIONS | _RESOLUTION_OPTIONS | {"format", "output_format"} and match.group(2):
            overrides.append(f"--{match.group(1)} {match.group(2)}")
    for match in _COMMAND_RESOLUTION_RE.finditer(inline_text):
        overrides.append(f"--res {match.group(1)}")
    try:
        inline_fmt_clean, inline_fmt = extract_output_format(inline_text)
    except ValueError:
        inline_fmt_clean, inline_fmt = inline_text, ""
    if inline_fmt and "--format" not in " ".join(overrides).lower():
        overrides.append(f"--format {inline_fmt}")

    # Strip conflicting option tokens from material while preserving its prose
    # and leading digits (including ``4 adult anime women``).
    cleaned_material = material
    override_keys = set()
    for opt in overrides:
        key = opt.split()[0].lstrip("-").lower().replace("-", "_")
        if key in _ASPECT_OPTIONS:
            override_keys |= _ASPECT_OPTIONS
        elif key in _RESOLUTION_OPTIONS:
            override_keys |= _RESOLUTION_OPTIONS
        elif key in {"format", "output_format"}:
            override_keys |= {"format", "output_format"}

    if override_keys:
        cleaned_material = _COMMAND_RESOLUTION_RE.sub(" ", cleaned_material) if override_keys & _RESOLUTION_OPTIONS else cleaned_material

        def _keep(match: re.Match[str]) -> str:
            key = match.group(1).lower().replace("-", "_")
            if key in override_keys and match.group(2):
                return " "
            return match.group(0)

        cleaned_material = _PROMPT_OPTION_RE.sub(_keep, cleaned_material)
        if override_keys & {"format", "output_format"}:
            cleaned_material = _OUTPUT_FORMAT_RE.sub(" ", cleaned_material)
        # Preserve template options and whitespace collapse
        cleaned_material = re.sub(r"\s+", " ", cleaned_material).strip()

    result = cleaned_material
    if overrides:
        result = f"{cleaned_material} {' '.join(overrides)}".strip()
    # Template variable overrides from inline (e.g. ``--场景 海边``) are already
    # in body_without_count only if no geometry options; append any non-geometry
    # template options so inline still wins.
    inline_templates, _ = _non_geometry_template_options(inline_text)
    if inline_templates:
        result = f"{result} {inline_templates}".strip()
    return result


def _non_geometry_template_options(text: str) -> Tuple[str, bool]:
    found: List[str] = []
    pattern = re.compile(
        r"(?<!\S)--(?P<name>[^\s=]+)(?:\s*=\s*|\s+)(?P<value>\"[^\"]*\"|'[^']*'|[^\s]+)"
    )
    for match in pattern.finditer(str(text or "")):
        raw_name = match.group("name")
        key = TEMPLATE_OPTION_ALIASES.get(raw_name, TEMPLATE_OPTION_ALIASES.get(raw_name.lower(), ""))
        if key:
            found.append(match.group(0))
    return " ".join(found), bool(found)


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
    aspect = normalize_image_aspect_value(aspect_ratio or default_aspect_ratio or "9:16")
    resol = normalize_image_resolution_value(resolution or default_resolution or "自动")
    detected_aspect = extract_requested_aspect_ratio(prompt)

    resol = _prompt_resolution_value(prompt) or resol
    prompt = _COMMAND_RESOLUTION_RE.sub(" ", prompt)
    prompt = _PROMPT_RESOLUTION_FIELD_RE.sub(" ", prompt)

    matches = list(_PROMPT_OPTION_RE.finditer(prompt))
    for match in reversed(matches):
        key = match.group(1).lower().replace("-", "_")
        value = str(match.group(2) or "").strip()
        if key in _ASPECT_OPTIONS and value:
            prompt = prompt[: match.start()] + prompt[match.end() :]
        elif key in {"resolution", "quality", "size"} and value:
            prompt = prompt[: match.start()] + prompt[match.end() :]
        elif key == "res" and value:
            prompt = prompt[: match.start()] + prompt[match.end() :]
    prompt = _PROMPT_RESOLUTION_TIER_RE.sub(" ", prompt)
    prompt = _AUTOMATIC_RESOLUTION_RE.sub(" ", prompt)
    # Template and natural-language framing is more specific than the global
    # setting (or a preset fallback). An explicit ``--ar`` remains strongest.
    if detected_aspect:
        aspect = detected_aspect
    prompt = _strip_aspect_modes(prompt)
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
    input_aspect = aspect if (
        str(aspect_ratio or "").strip() or aspect == REFERENCE_ASPECT
        or extract_requested_aspect_ratio(prompt)
    ) else ""
    resolved = presets.resolve(cleaned_prompt)
    preset_name = str(resolved.get("preset_name") or "").strip()
    if preset_name:
        cleaned_prompt = str(resolved.get("prompt") or cleaned_prompt).strip()
        preset_aspect = str(resolved.get("aspect_ratio") or "").strip()
        preset_resolution = str(resolved.get("resolution") or "").strip()
        if preset_resolution and resol == default_resolution and not input_resolution:
            resol = preset_resolution
        cleaned_prompt, aspect, resol = parse_prompt_options(
            cleaned_prompt, preset_aspect or aspect, resol,
            default_aspect_ratio=default_aspect_ratio,
            default_resolution=default_resolution,
            preserve_whitespace=True,
        )
        resol = input_resolution or resol
        aspect = input_aspect or aspect
    return (
        cleaned_prompt,
        aspect,
        resol,
        preset_name,
        str(resolved.get("description") or "").strip(),
    )


def preset_reference_pattern(names: Iterable[str]) -> re.Pattern[str]:
    """Match complete preset names, preferring a longer name at each position."""
    names = sorted({str(name).strip() for name in names if str(name).strip()}, key=len, reverse=True)
    alternatives = "|".join(re.escape(name) for name in names) or r"(?!)"
    return re.compile(rf"(?<!\w)(?:{alternatives})(?={PROMPT_SEPARATOR_PATTERN}|$)", re.IGNORECASE)


def expand_user_text_with_preset(
    raw_text: str,
    *,
    presets: Any,
    default_aspect_ratio: str,
    default_resolution: str,
) -> Tuple[str, str, str, str]:
    """Expand references in the original input once, retaining authored bodies."""
    text = str(raw_text or "").strip()
    if not text:
        return "", "", "", ""
    try:
        presets.load()
    except Exception:
        pass
    cleaned, aspect, resolution = parse_prompt_options(
        text,
        default_aspect_ratio=default_aspect_ratio,
        default_resolution=default_resolution,
        preserve_whitespace=True,
    )
    from .preset import PRESET_ALIASES
    from ..studio.studio import dynamic_prompt_preset_groups, prompt_preset_group

    names = {name for name, _ in presets.list()}
    names.update(alias for alias, target in PRESET_ALIASES.items() if target in names)
    names.update(alias for alias, _ in dynamic_prompt_preset_groups())
    resolved_presets = []

    def expand_reference(match: re.Match[str]) -> str:
        resolved = presets.resolve(match.group())
        if not resolved.get("preset_name"):
            return match.group()
        resolved_presets.append(resolved)
        return str(resolved.get("prompt") or match.group()).strip()

    # Substitution scans only the original text; preset bodies are never
    # interpreted again as command tokens or further preset references.
    expanded = preset_reference_pattern(names).sub(expand_reference, cleaned)
    if not resolved_presets:
        return cleaned, aspect, resolution, ""
    preset_aspect = next((item["aspect_ratio"] for item in resolved_presets if item.get("aspect_ratio")), "")
    preset_resolution = next((item["resolution"] for item in resolved_presets if item.get("resolution")), "")
    has_input_aspect = extract_requested_aspect_ratio(text)
    input_aspect = aspect if has_input_aspect else ""
    expanded, aspect, resolution = parse_prompt_options(
        expanded, preset_aspect or aspect, preset_resolution or resolution,
        default_aspect_ratio=default_aspect_ratio,
        default_resolution=default_resolution,
        preserve_whitespace=True,
    )
    aspect = input_aspect or aspect
    resolution = _prompt_resolution_value(text) or resolution
    found_names = [str(item["preset_name"]) for item in resolved_presets]
    # The legacy single-name result also controls COS pose suppression.
    found_name = next((
        name for name in found_names
        if name == "动作预设" or prompt_preset_group(name) == "action"
    ), found_names[0])
    return expanded, aspect, resolution, found_name


def expand_cos_user_text_with_preset(
    raw_text: str,
    *,
    presets: Any,
    default_aspect_ratio: str,
    default_resolution: str,
) -> Tuple[str, str, str, str]:
    """Share expansion while callers retain the original COS matching query."""
    return expand_user_text_with_preset(
        raw_text,
        presets=presets,
        default_aspect_ratio=default_aspect_ratio,
        default_resolution=default_resolution,
    )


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
