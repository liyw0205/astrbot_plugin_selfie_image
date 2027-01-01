"""COS outfit pool, matching, camera selection, and prompt construction."""

from __future__ import annotations

import random
import re
import math
from collections.abc import Callable, Iterable, Mapping
from itertools import product
from typing import Any, Dict, List, Optional, Tuple

from ..prompts.appearance_medium import ANIME_TYPE_ALIASES, adapt_authored_prompt_for_medium
from .cos_looks_loader import (
    COS_JSON_COMBINATIONS,
    COS_JSON_COMPOSITIONS,
    COS_JSON_COMPOSITION_REQUEST_TERMS,
    COS_JSON_CAMERA_REQUEST_TERMS,
    COS_JSON_CONTACT_SHADOW_PROMPTS,
    COS_JSON_FACE_RISK_PROMPTS,
    COS_JSON_EXPRESSIONS,
    COS_JSON_FRAMINGS,
    COS_JSON_FRAMING_OPTION_TERMS,
    COS_JSON_FRAMING_OPTION_SUFFIX_TERMS,
    COS_JSON_FRAMING_REQUEST_TERMS,
    COS_JSON_REAR_HAIR_REQUEST_TERMS,
    COS_JSON_LOOK_SETS,
    COS_JSON_LOOK_THEME_CONFLICTS,
    COS_JSON_LOOK_THEME_MARKERS,
    COS_JSON_LIGHTINGS,
    COS_JSON_LIGHTING_RULES,
    COS_JSON_LIGHTING_REQUEST_TERMS,
    COS_JSON_MAKEUPS,
    COS_JSON_POSES,
    COS_JSON_POSE_CUSTOM_REQUEST_TERMS,
    COS_JSON_POSE_REQUEST_ALIASES,
    COS_JSON_POSE_CLASSIFICATION_TERMS,
    COS_JSON_POSE_REQUEST_SYNTAX_TERMS,
    COS_JSON_SCENES,
    COS_JSON_SCENE_REQUEST_TERMS,
    COS_JSON_SCENE_REQUEST_SYNTAX_TERMS,
    COS_JSON_STYLES,
    COS_JSON_STYLE_REQUEST_TERMS,
)


# Titles use ``·`` for the main split. Matching accepts a full title or a
# complete title segment and never guesses from an arbitrary substring.
COS_LOOK_SETS: List[Dict[str, Any]] = []

_COS_COMMON_NEGATIVE_PROMPT = (
    "不要额外人物、文字、字幕或水印；禁止动漫插画、赛璐璐、游戏立绘、"
    "3D渲染、塑料皮肤和超现实发光。"
)
_COS_ANIME_NEGATIVE_PROMPT = (
    "不要额外人物、文字、字幕或水印；禁止真人照片质感、写实摄影、真人皮肤纹理、"
    "3D渲染、塑料皮肤和超现实发光。"
)
_COS_AUTO_REFERENCE_NEGATIVE_PROMPT = "不要额外人物、文字、字幕或水印。"
_COS_COMMON_NEGATIVE_VARIANTS = (
    "第二个人", "第二人物", "品牌水印", "视频字幕", "字幕", "可读文字",
    "额外人物", "文字", "字幕", "水印", "动漫插画", "赛璐璐",
    "游戏立绘", "真人照片质感", "写实摄影", "真人皮肤纹理",
    "3D渲染", "塑料皮肤", "超现实发光",
)
_COS_NEGATIVE_MARKERS = (
    "不要", "禁止", "不出现", "不携带", "不添加", "不生成", "不自动出现", "不应出现",
)


def _remove_common_negative_terms(clause: str) -> str:
    """Remove shared exclusions from one negative sentence."""
    original = clause
    markers = "|".join(re.escape(marker) for marker in sorted(_COS_NEGATIVE_MARKERS, key=len, reverse=True))
    marker_match = re.search(rf"(?:{markers})", original)
    if marker_match is None:
        return original
    prefix = original[:marker_match.start()]
    if prefix.strip(" 、，,"):
        return original

    def is_common_exclusion(value: str) -> bool:
        residue = value
        for marker in _COS_NEGATIVE_MARKERS:
            residue = residue.replace(marker, "")
        for phrase in sorted(_COS_COMMON_NEGATIVE_VARIANTS, key=len, reverse=True):
            residue = residue.replace(phrase, "")
        residue = re.sub(r"[、，,和或\s以及]", "", residue)
        return not residue

    items = re.split(r"[、，,]", original[marker_match.end():])
    retained = [item.strip() for item in items if item.strip() and not is_common_exclusion(item)]
    if len(retained) == len([item for item in items if item.strip()]):
        return original
    if not retained:
        return prefix
    return prefix + marker_match.group(0) + "、".join(retained)


def normalize_cos_prompt_negatives(
    prompt: str,
    appearance_type: str = "auto",
    *,
    preserve_reference_medium: bool = False,
) -> str:
    """Normalize shared COS exclusions for the selected visual medium."""
    kind = str(appearance_type or "").strip().lower()
    anime_medium = kind in ANIME_TYPE_ALIASES
    reference_medium = kind in {"auto", "automatic", "自动", ""} and preserve_reference_medium
    text = str(prompt or "").strip()
    supplement = re.search(r"\s*(?:用户补充要求优先|用户补充要求|用户指定内容)[:：]", text)
    if supplement:
        body = normalize_cos_prompt_negatives(
            text[:supplement.start()],
            appearance_type,
            preserve_reference_medium=preserve_reference_medium,
        )
        suffix = text[supplement.start():]
        for previous in (
            _COS_COMMON_NEGATIVE_PROMPT,
            _COS_ANIME_NEGATIVE_PROMPT,
            _COS_AUTO_REFERENCE_NEGATIVE_PROMPT,
        ):
            suffix = suffix.replace(previous, "")
        return body + suffix
    if not text:
        if anime_medium:
            return _COS_ANIME_NEGATIVE_PROMPT
        if reference_medium:
            return _COS_AUTO_REFERENCE_NEGATIVE_PROMPT
        return _COS_COMMON_NEGATIVE_PROMPT
    shared_negative = (
        _COS_ANIME_NEGATIVE_PROMPT
        if anime_medium
        else _COS_AUTO_REFERENCE_NEGATIVE_PROMPT
        if reference_medium
        else _COS_COMMON_NEGATIVE_PROMPT
    )
    if shared_negative in text:
        return text
    for previous in (
        _COS_COMMON_NEGATIVE_PROMPT,
        _COS_ANIME_NEGATIVE_PROMPT,
        _COS_AUTO_REFERENCE_NEGATIVE_PROMPT,
    ):
        if previous != shared_negative:
            text = text.replace(previous, "")
    if shared_negative != _COS_AUTO_REFERENCE_NEGATIVE_PROMPT:
        text = text.replace(_COS_AUTO_REFERENCE_NEGATIVE_PROMPT, "")
    chunks = re.split(r"([。；])", text)
    normalized: List[str] = []
    for chunk in chunks:
        marker_match = re.search(
            "|".join(re.escape(marker) for marker in sorted(_COS_NEGATIVE_MARKERS, key=len, reverse=True)),
            chunk,
        )
        if marker_match and not chunk[:marker_match.start()].strip(" 、，,"):
            chunk = _remove_common_negative_terms(chunk)
        normalized.append(chunk)
    text = "".join(normalized)
    text = re.sub(r"[、，,]\s*([。；])", r"\1", text)
    text = re.sub(r"[。；]\s*[；，,]\s*[。；]", "。", text)
    text = re.sub(r"[；，,]\s*[。；]", "。", text)
    text = re.sub(r"[。；](?:\s*[。；])+", "。", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" 。；，,\t\r\n")
    if shared_negative not in text:
        text = text.rstrip("。； ") + "。" + shared_negative
    return text


def adapt_cos_prompt_for_appearance(
    prompt: str,
    appearance_type: str = "auto",
    *,
    has_reference_image: bool = False,
) -> str:
    """Treat pool cosplayer wording as role semantics, not a forced medium."""
    text = str(prompt or "")
    if str(appearance_type or "").strip().lower() in ANIME_TYPE_ALIASES:
        text = re.sub(r"真人\s*COSER", "动漫风格 COS 人物", text, flags=re.I)
    return adapt_authored_prompt_for_medium(
        text,
        appearance_type,
        has_reference_image=has_reference_image,
    )


def is_special_cos_look(item_or_id: Any) -> bool:
    """Return whether a COS record owns a complete fixed staging contract."""
    if isinstance(item_or_id, Mapping):
        item_id = str(item_or_id.get("id") or "").strip()
        mode = str(
            item_or_id.get("mode")
            or item_or_id.get("cos_mode")
            or item_or_id.get("staging_mode")
            or ""
        ).strip().lower()
        if item_or_id.get("special") is True or mode in {"special", "fixed", "standalone"}:
            return True
    else:
        item_id = str(item_or_id or "").strip()
    return item_id in COS_SPECIAL_LOOK_CONFIG


from .cos_looks_special import (
    COS_SPECIAL_LOOK_CONFIG,
    COS_SPECIAL_LOOK_SETS,
)

# Shared medium exclusions are added when building a request, after resolving
# the selected appearance type and whether to preserve the reference medium.
COS_LOOK_SETS[:] = [
    {
        key: item[key]
        for key in ("id", "title", "cos_type", "prompt")
        if key in item
    }
    for item in COS_JSON_LOOK_SETS
]


# Identity-layer locks are audited separately from costume details. Hair, eye
# color, makeup, masks, and head ornaments intentionally remain allowed.
COS_IDENTITY_RISK_PATTERNS = (
    ("face_shape", re.compile(r"(?:固定|指定|保持|改成|设为)[^。；，,]{0,20}(?:脸型|脸宽)|(?:圆脸|方脸|瓜子脸|鹅蛋脸)")),
    ("facial_proportions", re.compile(r"(?:固定|指定|保持|改成|设为)[^。；，,]{0,20}(?:五官比例|五官结构|眼裂比例|嘴唇轮廓)")),
    ("skin_tone", re.compile(r"(?:固定|指定|保持|改成|设为)[^。；，,]{0,20}(?:肤色|皮肤颜色)|(?:深棕色皮肤|浅棕色皮肤|黑色皮肤|白色皮肤)")),
    ("character_face", re.compile(r"(?:严格按|按照|使用)[^。；，,]{0,20}(?:角色原画的脸|角色的脸|角色脸|另一张脸)")),
)


def audit_cos_look_catalog(items: Optional[List[Mapping[str, Any]]] = None) -> List[Dict[str, str]]:
    """Report identity-layer hard-coding in built-in COS descriptions."""
    findings: List[Dict[str, str]] = []
    for item in items if items is not None else COS_LOOK_SETS:
        if not isinstance(item, Mapping):
            continue
        look_id = str(item.get("id") or "").strip()
        prompt = str(item.get("prompt") or "")
        for risk, pattern in COS_IDENTITY_RISK_PATTERNS:
            match = pattern.search(prompt)
            if not match:
                continue
            findings.append(
                {
                    "id": look_id,
                    "risk": risk,
                    "match": match.group(0),
                    "strategy": "move_to_identity_contract_or_make_user-explicit",
                }
            )
    return findings


# Shared pose prompts and metadata are authored in the JSON catalog.
COS_RANDOM_POSE_CLASSES: Dict[str, Dict[str, Any]] = {
    pose_id: dict(pose) for pose_id, pose in COS_JSON_POSES.items()
}
COS_EXPLICIT_ONLY_POSE_IDS = {
    pose_id for pose_id, pose in COS_RANDOM_POSE_CLASSES.items() if pose.get("explicit_only")
}

COS_EXPLICIT_ONLY_FRAMING_IDS = {
    framing_id
    for framing_id, framing in COS_JSON_FRAMINGS.items()
    if framing.get("explicit_only")
}

# Scene prompts, style families, tags, and pose compatibility live in JSON.
COS_RANDOM_SCENE_CLASSES: Dict[str, Dict[str, Any]] = {
    scene_id: dict(scene) for scene_id, scene in COS_JSON_SCENES.items()
}
COS_SCENE_THEME_TAGS: Dict[str, frozenset[str]] = {
    scene_id: frozenset(scene.get("tags") or ())
    for scene_id, scene in COS_RANDOM_SCENE_CLASSES.items()
}

COS_LOOK_THEME_MARKERS: Dict[str, tuple[str, ...]] = {
    theme_id: tuple(terms) for theme_id, terms in COS_JSON_LOOK_THEME_MARKERS.items()
}
COS_LOOK_SCENE_THEME_CONFLICTS = {
    theme_id: frozenset(tags) for theme_id, tags in COS_JSON_LOOK_THEME_CONFLICTS.items()
}

COS_SUBJECT_CLARITY_PROMPT = (
    "人物面部、身体轮廓、发型边缘和服装关键结构是画面最高优先级，曝光自然、五官轮廓可辨；"
    "背景、远处陈设和服装细小纹理允许随真实景深自然柔化；"
    "对焦落在人物和服装主体。"
)

COS_SUBJECT_CLARITY_COVERED_EYES_PROMPT = (
    "人物面部是画面最高优先级，鼻梁、嘴唇、下颌、眼罩边缘、发丝轮廓与服装纹理清晰对焦，曝光自然；"
    "景深柔化只作用于背景，不得抹平或模糊人物主体。"
)

COS_EYE_MODE_BY_LOOK_ID: Dict[str, str] = {
    # All Ning Hongye looks share a thick, fully opaque red lace blindfold.
    # Keep eye coverage separate from generic face clarity.
    "ninghongye_plain_white_snake": "full_cover",
    "ninghongye_dragon_path_baizhi": "full_cover",
    "ninghongye_original_maiden": "full_cover",
    "ninghongye_maple_snowfall": "full_cover",
    "ninghongye_underworld_goddess": "full_cover",
    "ninghongye_cloud_fairy": "full_cover",
    "ninghongye_clear_eye": "full_cover",
    "ninghongye_crepuscular": "full_cover",
    "ninghongye_red_hao_new_joy": "full_cover",
    "ninghongye_spider_demon": "full_cover",
    "ninghongye_gasviper": "full_cover",
    "ninghongye_dark_feline": "full_cover",
    "fate_medusa_black_violet": "full_cover",
}

COS_FULL_EYE_COVER_PROMPT = (
    "佩戴厚实不透眼的红色蕾丝眼罩，蕾丝层厚密叠织，覆盖双眼的整片区域完全不透明；"
    "表面保留清晰的立体花卉蕾丝纹样与细密织纹，花纹之间也不透视。"
    "眼罩横向贴合双眼区域与上鼻梁，两端延伸至太阳穴并在脑后固定，边缘与面部自然贴合；"
    "正常光照和逆光下均不显露眼睛、瞳孔、虹膜或眼睑轮廓，"
    "不使用薄透蕾丝、透明网纱或能透出双眼的镂空网孔；不是光滑的绸缎眼带。"
)

_COS_LEGACY_LACE_EYE_COVER_PROMPT = (
    "佩戴红色蕾丝眼罩，细密花卉蕾丝覆盖双眼，红色内衬遮住眼睛，"
    "眼罩横向贴合双眼区域与上鼻梁，两端延伸至太阳穴并在脑后固定；保留蕾丝花纹、细密网底与自然起伏。"
)

COS_VISIBLE_EYE_PROMPT = (
    "眼部造型不佩戴横跨双眼的眼罩或眼带；眼睛自然入画时保留清晰轮廓，"
    "可随已选视角自然遮挡，不为展示双眼转头。"
)


def cos_eye_mode(cos_id: str) -> str:
    """Return the explicit eye treatment for a COS look when catalogued."""
    return str(COS_EYE_MODE_BY_LOOK_ID.get(str(cos_id or ""), "unspecified"))


def _cos_subject_clarity_prompt(cos_id: str = "") -> str:
    if cos_eye_mode(cos_id) == "full_cover":
        return COS_SUBJECT_CLARITY_COVERED_EYES_PROMPT
    return COS_SUBJECT_CLARITY_PROMPT


def normalize_cos_eye_contract(prompt: str, cos_id: str = "") -> str:
    """Normalize eye-cover wording without weakening other costume details."""
    text = str(prompt or "").strip()
    mode = cos_eye_mode(cos_id)
    if mode == "visible" and COS_VISIBLE_EYE_PROMPT not in text:
        return f"{text}{COS_VISIBLE_EYE_PROMPT}"
    if mode != "full_cover":
        return text
    if not str(cos_id or "").startswith("ninghongye_"):
        return text.replace(COS_VISIBLE_EYE_PROMPT, "")
    old_contract = re.compile(
        r"宁红夜的双眼必须被横向红色绸缎仪式眼罩完整覆盖；.*?"
        r"眼带不是发饰、头巾、透明纱、蕾丝、金属面罩或悬浮装饰。"
        r"|眼部造型锁定为独立的正红色不透明绸缎眼带：.*?"
        r"眼带下方不绘制可见眼睛，只保留鼻子、嘴唇和下半脸轮廓。"
    )
    text = old_contract.sub("", text).replace(COS_VISIBLE_EYE_PROMPT, "")
    text = text.replace(_COS_LEGACY_LACE_EYE_COVER_PROMPT, "")
    if COS_FULL_EYE_COVER_PROMPT not in text:
        text = f"{COS_FULL_EYE_COVER_PROMPT}{text}"
    return text

COS_SCENE_FACE_RISK_TAGS: Dict[str, frozenset[str]] = {
    scene_id: frozenset(scene.get("face_risk_tags") or ())
    for scene_id, scene in COS_JSON_SCENES.items()
    if scene.get("face_risk_tags")
}

COS_LOOK_FACE_RISK_TAGS: Dict[str, frozenset[str]] = {
    # These are stable catalogue facts, not changes to the costume wording.
    "hi3_fu_hua_red_sash": frozenset({"hair_shadow"}),
    "luna_frost_moon_mirror": frozenset({"reflective_costume"}),
}

COS_FACE_RISK_PROMPTS: Dict[str, str] = dict(COS_JSON_FACE_RISK_PROMPTS)

COS_EXPLICIT_SOFT_FOCUS_TERMS = (
    "面部柔焦", "脸部柔焦", "面部虚化", "脸部虚化", "主体虚化", "人物失焦",
    "故意失焦", "人物运动模糊", "面部运动模糊",
)

COS_POSE_REQUEST_ALIASES = {
    pose_id: tuple(aliases) for pose_id, aliases in COS_JSON_POSE_REQUEST_ALIASES.items()
}
COS_SCENE_REQUEST_TERMS = COS_JSON_SCENE_REQUEST_TERMS
COS_SOFT_SURFACE_RECLINE_POSE_IDS = frozenset({
    "soft_surface_recline_support",
    "soft_surface_recline_hem_hold",
})
COS_SOFT_SURFACE_RECLINE_BASE_POSE_ID = "soft_surface_recline_support"


def _as_id_set(values: Any) -> set[str]:
    if isinstance(values, str):
        return {values} if values else set()
    if not isinstance(values, Iterable):
        return set()
    return {str(value).strip() for value in values if str(value).strip()}


def _has_positive_request(text: str, term: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or "")).lower()
    needle = re.sub(r"\s+", "", str(term or "")).lower()
    start = 0
    while needle:
        index = compact.find(needle, start)
        if index < 0:
            return False
        if not _is_negated_request(compact, index):
            return True
        start = index + len(needle)
    return False


def _requests_omit_cos_scene_details(text: str) -> bool:
    raw = re.sub(r"\s+", "", str(text or ""))
    explicit_backgrounds = (
        "纯色背景", "纯色的背景", "纯白背景", "纯白色背景", "纯背景", "空背景",
        "空白背景", "背景空白", "背景留白", "背景空无一物", "背景清空",
        "背景保持纯色", "背景要纯色", "背景为纯色", "背景保持空白", "背景保持留白",
        "背景极简", "背景保持极简", "极简背景", "极简布景", "纯色布景",
    )
    negative_prefix = re.compile(
        r"(?:不要|别|不需要|不必|不想(?:要)?|不喜欢|不希望|不要用|不想用|"
        r"避免|禁止|不能|不准|去掉)(?:给我|再|在|做成|做|弄成|弄|设置为|添加|放置|使用|用)?$"
    )
    for term in explicit_backgrounds:
        for match in re.finditer(re.escape(term), raw):
            prefix = raw[max(0, match.start() - 10):match.start()]
            if not _is_negated_request(raw, match.start()) and not negative_prefix.search(prefix):
                return True

    clauses = re.split(r"[，,。；;！？!?\n]+", raw)
    scopes = r"背景|桌面|桌上|桌角|窗台|台面|边柜|床头柜|柜面|墙边|地面|画面边缘|周围"
    items = r"咖啡|饮料|杯子?|书本?|花盆?|植物|绿植|家具|道具|杂物|摆件|装饰物|桌椅|衣架|玩偶|手机|相机|摄影设备|设备|人台|茶具|毛巾|运动包|遥控器|电线|线缆|物件|陈设|灯具|屏幕"
    negation = r"不要|别|不需要|不必|不想|不希望|不加|不放|不摆|不留|不出现|不添加|不能有|不能出现|避免|禁止|没有|无"
    optional = r"(?:出现|添加|放置|摆放|摆|放|有|留|任何|额外|其他|新增|一切|背景|在|上|里的|边的)*"
    generic_items = r"杂物|道具|摆件|陈设|装饰物|家具|物件|背景陈设|背景道具"
    blanket_exclusion = re.compile(rf"(?:{negation}){optional}(?:{generic_items})")
    scoped_exclusion = re.compile(
        rf"(?:{scopes}).{{0,14}}(?:{negation}).{{0,10}}(?:{items})|"
        rf"(?:{negation}).{{0,14}}(?:{scopes}).{{0,10}}(?:{items})|"
        rf"(?:{scopes}).{{0,10}}(?:{items}).{{0,8}}(?:{negation})|"
        rf"(?:{negation}).{{0,10}}(?:{items}).{{0,10}}(?:{scopes})"
    )
    for clause in clauses:
        if blanket_exclusion.search(clause) or scoped_exclusion.search(clause):
            return True
    return False


def _cos_orientation_term_pattern(term: str) -> str:
    lighting_terms = "|".join(re.escape(value) for value in COS_JSON_LIGHTING_REQUEST_TERMS)
    # Direction words in lighting requests, such as 正面闪光灯, are not poses.
    return rf"{re.escape(term)}(?![^，,。；;\s]{{0,6}}(?:{lighting_terms}))"


def _requested_cos_pose(text: str) -> str:
    raw = re.sub(r"\s+", "", str(text or ""))
    terms = COS_JSON_POSE_CLASSIFICATION_TERMS
    has_edge = any(_has_positive_request(raw, term) for term in terms["edge"])
    has_bend = any(_has_positive_request(raw, term) for term in terms["bend"])
    has_back = any(_has_positive_request(raw, term) for term in terms["back"])
    has_side = any(_has_positive_request(raw, term) for term in terms["side"])
    if has_edge and has_back and has_bend:
        return "rear_edge_curve"
    if has_edge and has_back:
        return "rear_hip_shift"
    if has_edge and has_bend:
        return "side_edge_bend"
    if has_edge and has_side:
        return "side_edge_hip_shift"
    matches = [
        (len(alias), -index, pose_id)
        for index, (pose_id, aliases) in enumerate(COS_POSE_REQUEST_ALIASES.items())
        for alias in aliases
        if _has_positive_request(raw, alias)
    ]
    if matches:
        return max(matches)[2]
    if any(
        not _is_negated_request(raw, match.start())
        for term in COS_JSON_POSE_CUSTOM_REQUEST_TERMS
        for match in re.finditer(re.escape(term), raw)
    ):
        return "user"
    pose_syntax = COS_JSON_POSE_REQUEST_SYNTAX_TERMS
    pose_labels = "|".join(re.escape(term) for term in pose_syntax["labels"])
    pose_assignments = "|".join(re.escape(term) for term in pose_syntax["assignments"])
    if re.search(rf"(?:{pose_labels})(?:{pose_assignments})", raw):
        return "user"
    return ""


def _is_negated_request(text: str, index: int) -> bool:
    prefix = str(text or "")[max(0, index - 6) : index]
    return bool(
        re.search(
            r"(?:不要|不需要|不必|不想|不允许|不能|不会|不可|别|不|避免|禁止|拒绝)(?:再|去|在|用|使用|选择|采用|进行)*$",
            prefix,
        )
    )


def _requested_cos_orientation(text: str) -> str:
    terms = COS_JSON_POSE_CLASSIFICATION_TERMS
    for orientation in ("back", "side", "front"):
        if any(
            not _is_negated_request(text, match.start())
            for term in terms[f"orientation_{orientation}"]
            for match in re.finditer(_cos_orientation_term_pattern(term), str(text or ""))
        ):
            return orientation
    return ""


def _requested_cos_scene(text: str) -> str:
    raw = str(text or "")
    matches = [
        (len(alias), scene_id, alias)
        for scene_id, scene in COS_RANDOM_SCENE_CLASSES.items()
        for alias in scene["aliases"]
        if _has_positive_request(raw, alias)
    ]
    if matches:
        # A mirror-selfie phrase selects the capture mode and may imply a
        # mirror scene, but it should not override an explicitly named room.
        mirror_capture_terms = set(COS_JSON_CAMERA_REQUEST_TERMS["mirror_selfie"])
        scene_matches = [match for match in matches if match[2] not in mirror_capture_terms]
        return max(scene_matches or matches)[1]
    if any(_has_positive_request(raw, term) for term in COS_SCENE_REQUEST_TERMS):
        return "user"
    syntax = COS_JSON_SCENE_REQUEST_SYNTAX_TERMS
    labels = "|".join(re.escape(term) for term in syntax["labels"])
    assignments = "|".join(re.escape(term) for term in syntax["assignments"])
    leads = "|".join(re.escape(term) for term in syntax["freeform_leads"])
    locations = "|".join(
        re.escape(term)
        for term in sorted(syntax["freeform_locations"], key=len, reverse=True)
    )
    if re.search(rf"(?:{labels})(?:{assignments})(?!随机)", raw):
        return "user"
    if re.search(rf"(?:{leads})(?!随机)[^，,。；;]{{0,12}}(?:{locations})", raw):
        return "user"
    return ""


def _requests_recline_handheld_selfie(text: str) -> bool:
    return any(
        _has_positive_request(text, term)
        for term in COS_JSON_CAMERA_REQUEST_TERMS["mirror_selfie"]
    ) or any(
        _has_positive_request(text, term)
        for term in ("手持自拍", "手持手机自拍", "手机自拍", "拿手机自拍", "举手机自拍")
    ) or requests_phone_face_cover(text)


def _recline_scene_supports_pose(scene_id: str, pose_id: str) -> bool:
    pose = COS_RANDOM_POSE_CLASSES.get(pose_id, {})
    if scene_id == "user":
        return not pose.get("scene_ids")
    scene = COS_RANDOM_SCENE_CLASSES.get(scene_id)
    return bool(
        scene
        and pose_id in _scene_pose_ids(scene)
        and (not pose.get("scene_ids") or scene_id in pose["scene_ids"])
    )


def _strip_parsed_cos_request_terms(
    text: str,
    *,
    requested_camera: str = "",
    requested_pose: str = "",
    requested_scene: str = "",
    requested_orientation: str = "",
) -> str:
    """Remove only request words already represented by COS contract tags."""
    cleaned = str(text or "")
    if requested_pose and requested_pose != "user":
        for alias in sorted(COS_POSE_REQUEST_ALIASES.get(requested_pose, ()), key=len, reverse=True):
            if _has_positive_request(text, alias):
                cleaned = re.sub(re.escape(alias), " ", cleaned)
    if requested_scene and requested_scene != "user":
        scene = COS_RANDOM_SCENE_CLASSES.get(requested_scene, {})
        for alias in sorted(scene.get("aliases") or (), key=len, reverse=True):
            if _has_positive_request(text, alias):
                cleaned = re.sub(re.escape(alias), " ", cleaned)
    if requested_orientation:
        orientation_terms = COS_JSON_POSE_CLASSIFICATION_TERMS["orientation_strip"]
        for term in sorted(orientation_terms, key=len, reverse=True):
            if _has_positive_request(text, term):
                cleaned = re.sub(_cos_orientation_term_pattern(term), " ", cleaned)
    if requested_camera:
        camera_terms = tuple(
            term
            for terms in COS_JSON_CAMERA_REQUEST_TERMS.values()
            for term in terms
        )
        for term in sorted(camera_terms, key=len, reverse=True):
            if _has_positive_request(text, term):
                cleaned = re.sub(re.escape(term), " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = re.sub(r"\s*([，,、；;])\s*", r"\1", cleaned)
    cleaned = re.sub(r"^[，,、；;\s]+|[，,、；;\s]+$", "", cleaned)
    cleaned = re.sub(r"(?:，|,|、|；|;)\s*(?:。|$)", "。", cleaned)
    return cleaned.strip(" 。，,、；;")

# Framing prompts and compatibility metadata come from the shared catalog.
COS_FRAMING_CLASSES: Dict[str, Dict[str, Any]] = {
    framing_id: dict(framing)
    for framing_id, framing in COS_JSON_FRAMINGS.items()
}
COS_POSE_FRAMING_COMPATIBILITY: Dict[str, tuple[str, ...]] = {
    pose_id: tuple(pose.get("framing_ids") or ())
    for pose_id, pose in COS_RANDOM_POSE_CLASSES.items()
}

# Scene-dependent composition treatments are separate from the camera crop:
# they add depth and visual direction without fighting the selected pose.
COS_RANDOM_COMPOSITION_CLASSES: Dict[str, Dict[str, Any]] = {
    composition_id: dict(composition)
    for composition_id, composition in COS_JSON_COMPOSITIONS.items()
}

COS_FRAMING_SCENE_COMPATIBILITY: Dict[str, tuple[str, ...]] = {
    framing_id: tuple(framing["scene_ids"])
    for framing_id, framing in COS_JSON_FRAMINGS.items()
    if framing.get("scene_ids")
}
COS_FRAMING_CAMERA_COMPATIBILITY: Dict[str, tuple[str, ...]] = {
    framing_id: tuple(framing["camera_ids"])
    for framing_id, framing in COS_JSON_FRAMINGS.items()
    if framing.get("camera_ids")
}
COS_POSE_CAMERA_COMPATIBILITY: Dict[str, tuple[str, ...]] = {
    pose_id: tuple(pose["camera_ids"])
    for pose_id, pose in COS_JSON_POSES.items()
    if pose.get("camera_ids")
}

COS_BODY_CURVE_POSE_IDS = frozenset(
    pose_id
    for pose_id, pose in COS_JSON_POSES.items()
    if "body_curve" in (pose.get("traits") or ())
)
COS_BODY_CURVE_SUBJECT_PROMPT = (
    "人物身份和 COS 服装仍以形象图或用户引用图为准；本次构图优先保证支撑关系、"
    "侧身或背身轮廓、腰胯曲线和服装侧后方剪裁，面部只在自然进入画面时保持清晰，"
    "不为了露正脸改变头部、肩胯或支撑姿势。背景细节适度柔化，不堆叠复杂道具。"
)


def _cos_subject_clarity_prompt_for_pose(cos_id: str, pose_id: str) -> str:
    pose = COS_RANDOM_POSE_CLASSES.get(pose_id) or {}
    if pose.get("face_visibility") == "optional":
        return str(COS_JSON_LIGHTING_RULES["subject_clarity"])
    if pose_id in COS_BODY_CURVE_POSE_IDS:
        return COS_BODY_CURVE_SUBJECT_PROMPT
    if _cos_pose_allows_face_shadow(pose_id):
        return str(COS_JSON_LIGHTING_RULES["subject_clarity"])
    return _cos_subject_clarity_prompt(cos_id)

COS_SCENE_POSE_FRAMING_EXCLUSIONS: Dict[tuple[str, str], frozenset[str]] = {}

# Selfie is a valid explicit request for every pose, but some poses are poor
# random defaults because the phone viewpoint cannot document the action
# cleanly.  Keep the restriction in the random picker only.
COS_RANDOM_CAMERA_POSE_IDS: Dict[str, frozenset[str]] = {
    camera: frozenset(
        pose_id for pose_id, pose in COS_JSON_POSES.items()
        if camera in (pose.get("random_camera_ids") or ())
    )
    for camera in ("third", "first", "selfie")
}
COS_RANDOM_SELFIE_POSE_IDS = COS_RANDOM_CAMERA_POSE_IDS["selfie"]
COS_RANDOM_HANDHELD_SELFIE_POSE_IDS = frozenset(
    pose_id for pose_id, pose in COS_JSON_POSES.items()
    if pose.get("handheld_selfie")
)
COS_DEFAULT_RANDOM_POSE_IDS = frozenset(
    pose_id for pose_id, pose in COS_JSON_POSES.items()
    if not pose.get("explicit_only")
)
COS_RANDOM_CAMERA_FRAMING_IDS: Dict[str, frozenset[str]] = {
    camera: frozenset(
        framing_id for framing_id, framing in COS_JSON_FRAMINGS.items()
        if camera in (framing.get("random_camera_ids") or ())
    )
    for camera in ("third", "first", "selfie")
}

COS_COMBINATION_PRESETS: Dict[str, Dict[str, Any]] = {
    combination_id: dict(combination)
    for combination_id, combination in COS_JSON_COMBINATIONS.items()
}

COS_FRAMING_TERMS = tuple(dict.fromkeys(
    (*COS_JSON_FRAMING_REQUEST_TERMS, *COS_JSON_COMPOSITION_REQUEST_TERMS)
))


def requests_rear_hair_close(text: str) -> bool:
    return any(_has_positive_request(text, term) for term in COS_JSON_REAR_HAIR_REQUEST_TERMS)


COS_FRAMING_TOKEN = "|".join(
    re.escape(term) for term in sorted(COS_JSON_FRAMING_OPTION_TERMS, key=len, reverse=True)
)
COS_FRAMING_OPTION_RE = re.compile(
    rf"(?P<first>{COS_FRAMING_TOKEN})"
    rf"\s*(?P<join>或|/|至|到)\s*"
    rf"(?P<rest>{COS_FRAMING_TOKEN}(?:\s*(?:或|/|至|到)\s*{COS_FRAMING_TOKEN})*)"
    rf"(?P<suffix>{'|'.join(re.escape(term) for term in sorted(COS_JSON_FRAMING_OPTION_SUFFIX_TERMS, key=len, reverse=True))})?"
)


def resolve_cos_framing_options(text: str) -> tuple[str, List[str]]:
    """Resolve each ambiguous framing chain into one concrete candidate."""
    resolved, selected, _ = _resolve_cos_framing_options(text)
    return resolved, selected


def _resolve_cos_framing_options(
    text: str,
    *,
    avoid_framings: Iterable[str] = (),
) -> tuple[str, List[str], str]:
    resolved = str(text or "")
    matches = list(COS_FRAMING_OPTION_RE.finditer(resolved))[:4]
    if not matches:
        return resolved, [], ""

    chains: List[tuple[List[str], str]] = []
    for match in matches:
        candidates = [match.group("first"), *re.findall(COS_FRAMING_TOKEN, match.group("rest"))]
        chains.append((candidates, match.group("suffix") or ""))

    option_indexes = [range(len(candidates)) for candidates, _ in chains]
    avoided = _as_id_set(avoid_framings)
    indexes = tuple(random.choice(options) for options in option_indexes)
    if _framing_option_id(indexes) in avoided:
        for _ in range(8):
            candidate = tuple(random.choice(options) for options in option_indexes)
            if _framing_option_id(candidate) not in avoided:
                indexes = candidate
                break
        else:
            indexes = next(
                (
                    candidate
                    for candidate in product(*option_indexes)
                    if _framing_option_id(candidate) not in avoided
                ),
                indexes,
            )
    selected = [
        f"{chains[index][0][choice]}{chains[index][1]}"
        for index, choice in enumerate(indexes)
    ]
    option_id = _framing_option_id(indexes)

    parts: List[str] = []
    cursor = 0
    for match, (_, suffix) in zip(matches, chains):
        parts.append(resolved[cursor : match.start()])
        parts.append(suffix)
        cursor = match.end()
    parts.append(resolved[cursor:])
    return "".join(parts), selected, option_id


def _framing_option_id(indexes: Iterable[int]) -> str:
    return "option_" + "_".join(str(index) for index in indexes)


def cos_prompt_has_framing(text: str) -> bool:
    """Return whether text already fixes a crop, camera angle, or framing."""
    compact = re.sub(r"\s+", "", str(text or ""))
    return any(term in compact for term in COS_FRAMING_TERMS)


def _pick_cos_composition(
    *,
    pose_id: str,
    scene_id: str,
    camera: str,
    avoid: Iterable[str] = (),
) -> Dict[str, str]:
    if pose_id == "user" or pose_id in COS_EXPLICIT_ONLY_POSE_IDS or camera != "third":
        return {}

    candidates = _compatible_cos_composition_ids(
        pose_id=pose_id,
        scene_id=scene_id,
        camera=camera,
    )
    available = [item for item in candidates if item not in _as_id_set(avoid)]
    if not available:
        available = candidates
    if not available:
        return {}
    composition_id = random.choice(available)
    selected = COS_RANDOM_COMPOSITION_CLASSES[composition_id]
    return {
        "composition_id": composition_id,
        "title": str(selected.get("title") or ""),
        "prompt": str(selected.get("prompt") or ""),
    }


def _compatible_cos_composition_ids(*, pose_id: str, scene_id: str, camera: str) -> List[str]:
    if (
        pose_id == "user"
        or pose_id in COS_EXPLICIT_ONLY_POSE_IDS
        or camera != "third"
        or COS_RANDOM_POSE_CLASSES.get(pose_id, {}).get("compound")
    ):
        return []
    candidates = []
    for composition_id, item in COS_RANDOM_COMPOSITION_CLASSES.items():
        if item.get("poses") and pose_id not in item["poses"]:
            continue
        if item.get("scenes") and scene_id not in item["scenes"]:
            continue
        if item.get("cameras") and camera not in item["cameras"]:
            continue
        candidates.append(composition_id)
    return candidates


def pick_cos_framing(
    *,
    cos_id: str = "",
    outfit: str = "",
    extra_request: str = "",
    avoid_framings: Iterable[str] = (),
    avoid_compositions: Iterable[str] = (),
    pose_id: str = "",
    scene_id: str = "",
    camera: str = "third",
    allowed_framings: Iterable[str] = (),
    eligible_pose_ids: Iterable[str] = (),
    framing_weights: Optional[Mapping[str, int]] = None,
    forced_framing_id: str = "",
) -> Dict[str, Any]:
    """Pick a concrete framing unless the user's extra request already fixes it."""
    camera = str(camera or "third")
    # Outfit alternatives must not survive alongside the chosen camera crop.
    # Only remove recognized staging alternatives, leaving costume text intact.
    resolved_outfit = re.sub(
        rf"(?:人物)?(?:采用|使用|适合)?{COS_FRAMING_OPTION_RE.pattern}[，。；]?",
        "",
        str(outfit or ""),
    )
    resolved_extra, extra_options, option_id = _resolve_cos_framing_options(
        extra_request,
        avoid_framings=avoid_framings,
    )
    options = extra_options
    if pose_id in COS_BODY_CURVE_POSE_IDS or pose_id == "back_to_camera":
        # Body-line poses stay close and directional even when the caller
        # provides an ambiguous framing option; never reintroduce flat,
        # top-down, or distant views for this family.
        unsafe_terms = ("平视", "平拍", "俯拍", "高机位", "高位", "远景", "全景")
        if options:
            options = [
                option for option in options
                if not any(term in option for term in unsafe_terms)
            ]
    if options:
        prompt = "；".join(dict.fromkeys(options))
        return {
            "view_id": option_id,
            "title": prompt,
            "prompt": prompt,
            "outfit_text": resolved_outfit,
            "extra_request_text": resolved_extra,
            "randomized_from_options": True,
        }
    orientation = str(COS_RANDOM_POSE_CLASSES.get(pose_id, {}).get("orientation") or "")
    # Pose and orientation words describe the subject, not a fixed crop. Keep
    # actual framing requests such as "低机位" while removing parsed scene
    # and pose aliases, including lighting words in "车内后排逆光".
    framing_detection_text = _strip_parsed_cos_request_terms(
        extra_request,
        requested_scene=scene_id,
        requested_pose=pose_id,
        requested_orientation=orientation if pose_id != "user" else "",
    )
    rear_hair_requested = (
        pose_id == "over_shoulder"
        and camera == "third"
        and requests_rear_hair_close(extra_request)
    )
    explicit_framing = cos_prompt_has_framing(framing_detection_text) and not rear_hair_requested
    if pose_id in COS_BODY_CURVE_POSE_IDS or pose_id == "back_to_camera":
        unsafe_terms = ("平视", "平拍", "俯拍", "高机位", "高位", "远景", "全景")
        safe_terms = ("仰拍", "低机位", "低角度", "轻仰")
        if explicit_framing and any(term in extra_request for term in unsafe_terms) and not any(
            term in extra_request for term in safe_terms
        ):
            explicit_framing = False
    if explicit_framing:
        return {
            "view_id": "user",
            "title": "",
            "prompt": "",
            "outfit_text": resolved_outfit,
            "extra_request_text": resolved_extra,
            "randomized_from_options": False,
            "explicit": True,
        }
    forced = "rear_hair_close" if rear_hair_requested else str(forced_framing_id or "").strip()
    if forced in COS_FRAMING_CLASSES and pose_id != "user":
        forced_allowed = forced not in COS_EXPLICIT_ONLY_FRAMING_IDS or rear_hair_requested
        forced_allowed = forced_allowed and forced in COS_RANDOM_CAMERA_FRAMING_IDS.get(camera, frozenset())
        forced_allowed = forced_allowed and (
            not allowed_framings or forced in _as_id_set(allowed_framings)
        )
        pose_framings = COS_POSE_FRAMING_COMPATIBILITY.get(pose_id)
        forced_allowed = forced_allowed and (not pose_framings or forced in pose_framings)
        forced_allowed = forced_allowed and (
            forced not in COS_FRAMING_SCENE_COMPATIBILITY
            or scene_id in COS_FRAMING_SCENE_COMPATIBILITY[forced]
        )
        forced_allowed = forced_allowed and (
            forced not in COS_FRAMING_CAMERA_COMPATIBILITY
            or camera in COS_FRAMING_CAMERA_COMPATIBILITY[forced]
        )
        forced_allowed = forced_allowed and forced not in COS_SCENE_POSE_FRAMING_EXCLUSIONS.get(
            (scene_id, pose_id), frozenset()
        )
        forced_allowed = forced_allowed and (
            rear_hair_requested or forced not in _as_id_set(avoid_framings)
        )
        forced_allowed = forced_allowed and forced not in _cos_unsafe_framings(scene_id, pose_id, camera)
        if forced_allowed:
            selected = dict(COS_FRAMING_CLASSES[forced])
            selected["view_id"] = forced
            selected["outfit_text"] = resolved_outfit
            selected["extra_request_text"] = resolved_extra
            selected["randomized_from_options"] = False
            selected["explicit"] = False
            selected["combination_locked"] = True
            selected["composition"] = (
                {}
                if rear_hair_requested
                else _pick_cos_composition(
                    pose_id=pose_id,
                    scene_id=scene_id,
                    camera=camera,
                    avoid=avoid_compositions,
                )
            )
            return selected
    if pose_id == "user":
        return {
            "view_id": "unspecified",
            "title": "",
            "prompt": "",
            "outfit_text": resolved_outfit,
            "extra_request_text": resolved_extra,
            "randomized_from_options": False,
            "explicit": False,
            "composition": {},
        }
    avoided = _as_id_set(avoid_framings)
    look_framings = _as_id_set(allowed_framings)
    random_camera_framings = COS_RANDOM_CAMERA_FRAMING_IDS.get(camera)
    pose_framings = COS_POSE_FRAMING_COMPATIBILITY.get(pose_id)
    orientation = str(COS_RANDOM_POSE_CLASSES.get(pose_id, {}).get("orientation") or "")
    compatible = set(pose_framings) if pose_framings else {
        "back": {"rear_three_quarter", "rear_low_medium", "rear_low_hero", "environmental", "eye_level_full"},
        "side": {"side_profile", "environmental", "eye_level_full", "low_angle_full"},
    }.get(orientation)
    candidates = [
        item for item in COS_FRAMING_CLASSES
        if (
            item not in COS_EXPLICIT_ONLY_FRAMING_IDS
        )
        and (compatible is None or item in compatible)
        and (not look_framings or item in look_framings)
        and (
            random_camera_framings is None
            or item in random_camera_framings
        )
    ]
    if scene_id:
        excluded_framings = COS_SCENE_POSE_FRAMING_EXCLUSIONS.get(
            (scene_id, pose_id), frozenset()
        )
        candidates = [
            item for item in candidates
            if (
                item not in COS_FRAMING_SCENE_COMPATIBILITY
                or scene_id in COS_FRAMING_SCENE_COMPATIBILITY[item]
            )
            and item not in excluded_framings
        ]
    else:
        excluded_framings = frozenset()
        candidates = [item for item in candidates if item not in COS_FRAMING_SCENE_COMPATIBILITY]
    if camera:
        candidates = [
            item for item in candidates
            if item not in COS_FRAMING_CAMERA_COMPATIBILITY
            or camera in COS_FRAMING_CAMERA_COMPATIBILITY[item]
        ]
    unsafe_framings = _cos_unsafe_framings(scene_id, pose_id, camera)
    if not candidates:
        candidates = [
            item for item in COS_FRAMING_CLASSES
            if item not in COS_EXPLICIT_ONLY_FRAMING_IDS
            and (compatible is None or item in compatible)
            and (not look_framings or item in look_framings)
            and (
                random_camera_framings is None
                or item in random_camera_framings
            )
            and (
                item not in COS_FRAMING_CAMERA_COMPATIBILITY
                or not camera
                or camera in COS_FRAMING_CAMERA_COMPATIBILITY[item]
            )
            and (
                item not in COS_FRAMING_SCENE_COMPATIBILITY
                or (scene_id and scene_id in COS_FRAMING_SCENE_COMPATIBILITY[item])
            )
            and item not in excluded_framings
        ]
    if not candidates:
        return {
            "view_id": "unspecified",
            "title": "",
            "prompt": "",
            "outfit_text": resolved_outfit,
            "extra_request_text": resolved_extra,
            "randomized_from_options": False,
            "explicit": False,
            "composition": {},
        }
    available = [item for item in candidates if item not in avoided]
    if not available:
        # Avoid lists may exhaust the pool, but must not bypass pose/framing safety.
        available = candidates
    weights = framing_weights or {}
    look_pose_ids = _as_id_set(eligible_pose_ids)
    if scene_id in COS_RANDOM_SCENE_CLASSES:
        support_pose_ids = set(_scene_pose_ids(COS_RANDOM_SCENE_CLASSES[scene_id]))
    else:
        support_pose_ids = set(look_pose_ids or COS_RANDOM_POSE_CLASSES)
    if look_pose_ids:
        support_pose_ids.intersection_update(look_pose_ids)
    support_pose_ids.discard("user")
    support_pose_ids.difference_update(COS_EXPLICIT_ONLY_POSE_IDS)
    support_pose_ids = set(_poses_for_camera(support_pose_ids, camera))
    support_pose_ids.add(pose_id)
    support_counts = {
        item: max(1, sum(
            1 for candidate_pose_id in support_pose_ids
            if item in COS_POSE_FRAMING_COMPATIBILITY.get(candidate_pose_id, ())
            and (
                not cos_id
                or candidate_pose_id == pose_id
                or not _cos_unsafe_random_pair(cos_id, scene_id, candidate_pose_id, camera)
            )
            and (
                item not in COS_FRAMING_SCENE_COMPATIBILITY
                or scene_id in COS_FRAMING_SCENE_COMPATIBILITY[item]
            )
            and (
                item not in COS_FRAMING_CAMERA_COMPATIBILITY
                or camera in COS_FRAMING_CAMERA_COMPATIBILITY[item]
            )
            and (
                candidate_pose_id == pose_id
                or not COS_SCENE_POSE_FRAMING_EXCLUSIONS.get((scene_id, candidate_pose_id), frozenset())
                or item not in COS_SCENE_POSE_FRAMING_EXCLUSIONS[(scene_id, candidate_pose_id)]
            )
        ))
        for item in available
    }
    selection_weights = [
        max(1, int(weights.get(item, 1)))
        * (1 / math.sqrt(support_counts[item]))
        * (0.3 if item in unsafe_framings else 1.0)
        for item in available
    ]
    view_id = random.choices(available, weights=selection_weights, k=1)[0]
    selected = dict(COS_FRAMING_CLASSES[view_id])
    selected["view_id"] = view_id
    selected["outfit_text"] = resolved_outfit
    selected["extra_request_text"] = resolved_extra
    selected["randomized_from_options"] = False
    selected["explicit"] = False
    selected["composition"] = _pick_cos_composition(
        pose_id=pose_id,
        scene_id=scene_id,
        camera=camera,
        avoid=avoid_compositions,
    )
    return selected


def cos_look_compatibility(cos_id: str) -> Dict[str, Any]:
    """Return a look-specific staging profile, falling back to the shared pool."""
    look_id = str(cos_id or "").strip()
    all_poses = list(COS_RANDOM_POSE_CLASSES)
    all_scenes = list(COS_RANDOM_SCENE_CLASSES)
    special = COS_SPECIAL_LOOK_CONFIG.get(look_id)
    if special:
        fixed_camera = str(special.get("camera") or "third").strip()
        fixed_view_ids = [fixed_camera] if fixed_camera in {"selfie", "first", "third"} else []
        return {
            "variation_enabled": False,
            "mode": "special",
            "pose_ids": [],
            "scene_ids": [],
            "view_ids": fixed_view_ids,
            "recommended_pose_ids": [],
            "recommended_scene_ids": [],
            "recommended_view_ids": fixed_view_ids,
            "recommended_framing_ids": [],
            "recommended_framing_weights": {},
            "incompatible_pose_ids": all_poses,
            "incompatible_scene_ids": all_scenes,
            "scene_pose_compatibility": {},
            "pose_framing_compatibility": {
                pose_id: list(framings)
                for pose_id, framings in COS_POSE_FRAMING_COMPATIBILITY.items()
            },
            "framing_scene_compatibility": {
                framing_id: list(scene_ids)
                for framing_id, scene_ids in COS_FRAMING_SCENE_COMPATIBILITY.items()
            },
            "framing_camera_compatibility": {
                framing_id: list(cameras)
                for framing_id, cameras in COS_FRAMING_CAMERA_COMPATIBILITY.items()
            },
            "composition_constraints": {
                composition_id: {
                    **{
                        key: list(item[key])
                        for key in ("poses", "scenes")
                        if item.get(key)
                    },
                    "cameras": list(item.get("cameras") or ("third",)),
                }
                for composition_id, item in COS_RANDOM_COMPOSITION_CLASSES.items()
            },
            "pose_camera_compatibility": {
                pose_id: list(cameras)
                for pose_id, cameras in COS_POSE_CAMERA_COMPATIBILITY.items()
            },
            "random_camera_pose_compatibility": {
                camera: sorted(pose_ids)
                for camera, pose_ids in COS_RANDOM_CAMERA_POSE_IDS.items()
            },
            "random_camera_framing_compatibility": {
                camera: sorted(framing_ids)
                for camera, framing_ids in COS_RANDOM_CAMERA_FRAMING_IDS.items()
            },
            "fixed_reason": str(
                special.get("fixed_reason")
                or "特殊 COS 可参与随机抽取，但保持完整固定成片规则"
            ),
        }
    # Every outfit shares the same reviewed image staging pool.  Costume
    # metadata describes clothing only; it must not silently force a bespoke
    # scene/pose/camera contract or re-introduce old per-look templates.
    override: Dict[str, Any] = {}
    poses = list(all_poses)
    scene_ids = all_scenes
    scenes = [
        item for item in scene_ids
        if item in COS_RANDOM_SCENE_CLASSES
        and any(pose_id in poses for pose_id in _scene_pose_ids(COS_RANDOM_SCENE_CLASSES[item]))
    ]
    views = ["selfie", "first", "third"]
    framings = list(override.get("framing_ids") or ())
    scene_pose_compatibility = {
        scene_id: [pose_id for pose_id in _scene_pose_ids(COS_RANDOM_SCENE_CLASSES[scene_id]) if pose_id in poses]
        for scene_id in scenes
    }
    recommended_poses = [
        pose_id for pose_id in poses
        if pose_id not in COS_EXPLICIT_ONLY_POSE_IDS
        and pose_id in COS_DEFAULT_RANDOM_POSE_IDS
        and any(pose_id in scene_poses for scene_poses in scene_pose_compatibility.values())
    ]
    scenes = [
        scene_id for scene_id in scenes
        if any(pose_id in recommended_poses for pose_id in scene_pose_compatibility[scene_id])
    ]
    return {
        "variation_enabled": True,
        "pose_ids": poses,
        "scene_ids": scenes,
        "view_ids": views,
        "recommended_pose_ids": recommended_poses,
        "recommended_scene_ids": list(scenes),
        "recommended_view_ids": list(views),
        "recommended_framing_ids": framings,
        "recommended_framing_weights": dict(override.get("framing_weights") or {}),
        "incompatible_pose_ids": [item for item in all_poses if item not in poses],
        "incompatible_scene_ids": [item for item in all_scenes if item not in scenes],
        "scene_pose_compatibility": scene_pose_compatibility,
        "pose_framing_compatibility": {
            pose_id: list(framings)
            for pose_id, framings in COS_POSE_FRAMING_COMPATIBILITY.items()
        },
        "framing_scene_compatibility": {
            framing_id: list(scene_ids)
            for framing_id, scene_ids in COS_FRAMING_SCENE_COMPATIBILITY.items()
        },
        "framing_camera_compatibility": {
            framing_id: list(cameras)
            for framing_id, cameras in COS_FRAMING_CAMERA_COMPATIBILITY.items()
        },
        "composition_constraints": {
            composition_id: {
                **{
                    key: list(item[key])
                    for key in ("poses", "scenes")
                    if item.get(key)
                },
                "cameras": list(item.get("cameras") or ("third",)),
            }
            for composition_id, item in COS_RANDOM_COMPOSITION_CLASSES.items()
        },
        "pose_camera_compatibility": {
            pose_id: list(cameras)
            for pose_id, cameras in COS_POSE_CAMERA_COMPATIBILITY.items()
        },
        "random_camera_pose_compatibility": {
            camera: sorted(pose_ids)
            for camera, pose_ids in COS_RANDOM_CAMERA_POSE_IDS.items()
        },
        "random_camera_framing_compatibility": {
            camera: sorted(framing_ids)
            for camera, framing_ids in COS_RANDOM_CAMERA_FRAMING_IDS.items()
        },
        "fixed_reason": "",
    }


def _sync_loader_state() -> None:
    from . import cos_looks_loader as loader
    previous_ids = tuple(str(item.get("id") or "") for item in COS_LOOK_SETS)
    for name in (
        "COS_JSON_LOOK_SETS", "COS_JSON_LOOKS_BY_ID", "COS_JSON_STYLES",
        "COS_JSON_EXPRESSIONS", "COS_JSON_POSES", "COS_JSON_SCENES",
        "COS_JSON_FRAMINGS", "COS_JSON_REAR_HAIR_REQUEST_TERMS", "COS_JSON_MAKEUPS",
        "COS_JSON_LIGHTINGS", "COS_JSON_LIGHTING_RULES", "COS_JSON_CONTACT_SHADOW_PROMPTS",
        "COS_JSON_LIGHTING_REQUEST_TERMS", "COS_JSON_COMPOSITIONS", "COS_JSON_COMBINATIONS",
        "COS_JSON_POSE_REQUEST_ALIASES", "COS_JSON_POSE_CLASSIFICATION_TERMS",
        "COS_JSON_POSE_REQUEST_SYNTAX_TERMS", "COS_JSON_POSE_CUSTOM_REQUEST_TERMS",
        "COS_JSON_SCENE_REQUEST_TERMS", "COS_JSON_SCENE_REQUEST_SYNTAX_TERMS",
        "COS_JSON_LOOK_THEME_MARKERS", "COS_JSON_LOOK_THEME_CONFLICTS",
        "COS_JSON_FACE_RISK_PROMPTS", "COS_JSON_STYLE_REQUEST_TERMS",
        "COS_JSON_FRAMING_REQUEST_TERMS", "COS_JSON_FRAMING_OPTION_TERMS",
        "COS_JSON_FRAMING_OPTION_SUFFIX_TERMS", "COS_JSON_CAMERA_REQUEST_TERMS",
        "COS_JSON_COMPOSITION_REQUEST_TERMS", "COS_JSON_LEGACY_GROUPS",
    ):
        globals()[name] = getattr(loader, name)
    current_ids = tuple(str(item.get("id") or "") for item in COS_JSON_LOOK_SETS)
    if current_ids != previous_ids:
        if COS_JSON_LOOK_SETS:
            COS_LOOK_SETS[:] = [
                {key: item[key] for key in ("id", "title", "cos_type", "prompt") if key in item}
                for item in COS_JSON_LOOK_SETS
            ]
            _populate_cos_type_fields()
            _sort_cos_look_sets()
        else:
            COS_LOOK_SETS.clear()


def get_cos_look_by_id(cos_id: str) -> Dict[str, Any]:
    look_id = str(cos_id or "").strip()
    return next((dict(item) for item in COS_LOOK_SETS if str(item.get("id") or "") == look_id), {})


def _scene_pose_ids(scene: Mapping[str, Any]) -> List[str]:
    return list(dict.fromkeys(scene.get("pose_ids") or []))


def _positive_cos_look_description(cos_id: str) -> str:
    """Return costume wording without negative clauses used for exclusions."""
    look = get_cos_look_by_id(cos_id)
    if not look:
        return ""
    clauses = re.split(r"[。；;\n]", str(look.get("prompt") or ""))
    return " ".join(
        clause for clause in clauses
        if not re.search(r"不要|禁止|避免|不出现|不添加|不带", clause)
    )


def _cos_scene_face_risk_tags(scene_id: str) -> set[str]:
    scene = COS_RANDOM_SCENE_CLASSES.get(str(scene_id or ""), {})
    risk = set(COS_SCENE_FACE_RISK_TAGS.get(str(scene_id or ""), ()))
    scene_tags = set(COS_SCENE_THEME_TAGS.get(str(scene_id or ""), ()))
    if "night" in scene_tags:
        risk.add("low_light")
    if "rain" in scene_tags:
        risk.add("reflective_background")
    if "sunset" in scene_tags and "backlight" not in risk:
        risk.add("backlight")
    return risk


def _cos_look_face_risk_tags(cos_id: str) -> set[str]:
    description = _positive_cos_look_description(cos_id)
    risk = set(COS_LOOK_FACE_RISK_TAGS.get(str(cos_id or ""), ()))
    if re.search(r"宽檐帽|帽檐|大号.*帽|兜帽", description):
        risk.add("hat_shadow")
    if re.search(r"齐刘海|厚刘海|长刘海|碎刘海|刘海", description):
        risk.add("hair_shadow")
    if re.search(r"透明|薄纱|金属|亮缎|反光|镜面|亮片|水晶", description):
        risk.add("reflective_costume")
    return risk


def _cos_face_risk_tags(
    cos_id: str,
    scene_id: str,
    pose_id: str = "",
    camera: str = "",
) -> set[str]:
    risk = _cos_scene_face_risk_tags(scene_id) | _cos_look_face_risk_tags(cos_id)
    if pose_id == "seated_composed" and camera == "selfie" and (
        {"low_light", "glass_reflection", "backlight"} & risk
    ):
        risk.add("selfie_seated_light")
    return risk


def _cos_face_safety_prompt(
    cos_id: str,
    scene_id: str,
    pose_id: str = "",
    camera: str = "",
    *,
    include_base: bool = False,
) -> str:
    risk = _cos_face_risk_tags(cos_id, scene_id, pose_id, camera)
    if _cos_pose_allows_face_shadow(pose_id) or cos_eye_mode(cos_id) == "full_cover":
        risk.difference_update({"hat_shadow", "hair_shadow"})
    prompts = [COS_FACE_RISK_PROMPTS[tag] for tag in sorted(risk) if tag in COS_FACE_RISK_PROMPTS]
    if "selfie_seated_light" in risk:
        prompts.append("自拍坐姿优先使用三分之二身或三分之四侧前方构图，手机和手部不遮挡眼睛与眉眼。")
    if not prompts:
        return (
            _cos_subject_clarity_prompt_for_pose(cos_id, pose_id)
            if include_base else ""
        )
    prefix = (
        _cos_subject_clarity_prompt_for_pose(cos_id, pose_id)
        if include_base else ""
    )
    return prefix + "".join(prompts)


def _cos_unsafe_random_pair(cos_id: str, scene_id: str, pose_id: str, camera: str) -> bool:
    """Reject only known random combinations that spend sharpness on effects."""
    risk = _cos_face_risk_tags(cos_id, scene_id, pose_id, camera)
    if camera == "selfie" and pose_id == "seated_composed" and (
        {"low_light", "glass_reflection", "backlight"} & risk
    ):
        return True
    return False


def _cos_unsafe_framings(scene_id: str, pose_id: str, camera: str) -> set[str]:
    risk = _cos_scene_face_risk_tags(scene_id)
    unsafe: set[str] = set()
    if camera == "selfie" and pose_id == "seated_composed":
        if "low_light" in risk:
            unsafe.update({"front_half", "high_angle_three_quarter"})
        if "glass_reflection" in risk or "backlight" in risk:
            unsafe.add("high_angle_three_quarter")
    return unsafe


def _pick_cos_combination(
    cos_id: str,
    *,
    allowed_poses: Iterable[str],
    allowed_scenes: Iterable[str],
    camera: str,
    avoid_poses: Iterable[str] = (),
    avoid_scenes: Iterable[str] = (),
) -> Optional[Dict[str, Any]]:
    """Pick one curated scene/pose bundle without fixing its camera crop."""
    # Anonymous picker fixtures and user-supplied one-off prompts do not have
    # enough costume metadata for a curated bundle; keep them on the atomic
    # scene/pose randomizer.
    if camera != "third" or not get_cos_look_by_id(cos_id):
        return None
    pose_set = set(allowed_poses)
    scene_set = set(allowed_scenes)
    avoided_poses = _as_id_set(avoid_poses)
    avoided_scenes = _as_id_set(avoid_scenes)
    candidates: List[tuple[str, Mapping[str, Any]]] = []
    for combination_id, combination in COS_COMBINATION_PRESETS.items():
        scene_id = str(combination.get("scene_id") or "")
        pose_id = str(combination.get("pose_id") or "")
        if not scene_id or not pose_id:
            continue
        if scene_id not in scene_set or pose_id not in pose_set:
            continue
        if scene_id in avoided_scenes or pose_id in avoided_poses:
            continue
        scene = COS_RANDOM_SCENE_CLASSES.get(scene_id)
        if not scene or scene.get("cos_look_only") or pose_id not in _scene_pose_ids(scene):
            continue
        if pose_id in COS_EXPLICIT_ONLY_POSE_IDS:
            continue
        if _cos_unsafe_random_pair(cos_id, scene_id, pose_id, "third"):
            continue
        candidates.append((combination_id, combination))
    if not candidates:
        return None

    # Select the scene before its bundle so multiple variants do not increase
    # that scene's global share. Apply the same exclusions as the bundle pool;
    # a scene without a surviving bundle then falls back to ordinary sampling.
    available_scenes = [
        scene_id
        for scene_id, scene in COS_RANDOM_SCENE_CLASSES.items()
        if scene_id in scene_set
        and scene_id not in avoided_scenes
        and any(
            pose_id in pose_set
            and pose_id not in avoided_poses
            and pose_id not in COS_EXPLICIT_ONLY_POSE_IDS
            and pose_id in _poses_for_camera((pose_id,), camera)
            and not _cos_unsafe_random_pair(cos_id, scene_id, pose_id, camera)
            for pose_id in _scene_pose_ids(scene)
        )
    ]
    weighted_scenes = _weighted_compatible_scene_ids(available_scenes, cos_id)
    scene_id = random.choice(weighted_scenes or available_scenes)
    candidates = [
        item for item in candidates
        if str(item[1].get("scene_id") or "") == scene_id
    ]
    if not candidates:
        return None

    weights = [
        max(1, int(combination.get("weight") or 1))
        * (0.1 if combination.get("risk") == "high" or COS_RANDOM_POSE_CLASSES.get(
            str(combination.get("pose_id") or ""), {}
        ).get("risk") == "high" else 1.0)
        for _, combination in candidates
    ]
    chosen_id = random.choices([item[0] for item in candidates], weights=weights, k=1)[0]
    chosen = dict(COS_COMBINATION_PRESETS[chosen_id])
    chosen["combination_id"] = chosen_id
    return chosen


COS_STYLE_REQUEST_TERMS = COS_JSON_STYLE_REQUEST_TERMS


def _requested_cos_style(text: str, *, requested_scene: str = "") -> bool:
    # Scene aliases such as "窗边CCD" contain style words themselves. They
    # select a complete scene contract and must not suppress that contract's
    # own style prompt; only style text left outside the alias is explicit.
    residual = _strip_parsed_cos_request_terms(
        text,
        requested_scene=requested_scene,
    )
    compact = re.sub(r"\s+", "", residual).lower()
    return any(term in compact for term in COS_STYLE_REQUEST_TERMS)


def _requested_cos_style_id(text: str, *, requested_scene: str = "") -> str:
    residual = _strip_parsed_cos_request_terms(
        text,
        requested_scene=requested_scene,
    )
    return _requested_vocab_id(residual, COS_JSON_STYLES)


def _requested_vocab_id(
    text: str,
    vocab: Mapping[str, Mapping[str, Any]],
) -> str:
    raw = str(text or "")
    matches = [
        (len(alias), item_id)
        for item_id, item in vocab.items()
        for alias in item.get("aliases") or ()
        if _has_positive_request(raw, alias)
    ]
    for item_id, item in vocab.items():
        for value in (item_id, item.get("title"), item.get("label")):
            if value and _has_positive_request(raw, str(value)):
                matches.append((len(str(value)), item_id))
    return max(matches)[1] if matches else ""


def _pick_weighted_cos_id(ids: Iterable[str], *, weights: Optional[Mapping[str, Any]] = None) -> str:
    values = [str(value) for value in ids if str(value)]
    if not values:
        return ""
    selection_weights = []
    for value in values:
        try:
            weight = max(0.01, float((weights or {}).get(value, 1)))
        except (TypeError, ValueError):
            weight = 1
        selection_weights.append(weight)
    return random.choices(values, weights=selection_weights, k=1)[0]


def _cos_pose_selection_weight(pose_id: str) -> float:
    pose = COS_RANDOM_POSE_CLASSES.get(pose_id, {})
    try:
        weight = max(0.01, float(pose.get("random_weight", 1)))
    except (TypeError, ValueError):
        weight = 1.0
    return weight * (0.1 if pose.get("risk") == "high" else 1.0)


def _pick_cos_pose(pose_ids: Iterable[str]) -> str:
    """Choose among compatible poses using their catalog weights."""
    values = [str(value) for value in pose_ids if str(value)]
    weights = {pose_id: _cos_pose_selection_weight(pose_id) for pose_id in values}
    return _pick_weighted_cos_id(values, weights=weights)


def _pick_scene_style(scene_id: str, extra_request: str = "") -> tuple[str, str]:
    """Choose one compatible medium variation without changing the scene."""
    scene = COS_RANDOM_SCENE_CLASSES.get(str(scene_id or ""), {})
    if not scene:
        return "", ""
    style_ids = tuple(
        style_id for style_id in (scene.get("style_ids") or ())
        if style_id in COS_JSON_STYLES
    )
    requested_style_id = _requested_cos_style_id(
        extra_request,
        requested_scene=_requested_cos_scene(extra_request),
    )
    if requested_style_id:
        if requested_style_id not in style_ids:
            return "", str(scene.get("style_prompt") or "")
        style_ids = (requested_style_id,)
    elif _requested_cos_style(extra_request, requested_scene=_requested_cos_scene(extra_request)):
        return "", ""
    if not style_ids:
        return "", str(scene.get("style_prompt") or "")
    style_id = _pick_weighted_cos_id(style_ids, weights=scene.get("style_weights"))
    style = COS_JSON_STYLES.get(style_id) or {}
    base = str(scene.get("style_prompt") or "").strip()
    variant = str(style.get("prompt") or "").strip()
    label = str(style.get("title") or style.get("label") or style_id).strip()
    context_line = (
        "场景中已指定的结构、材质与现场细节在原有取景范围内自然可辨，远处允许适度景深柔化；"
        "人物和衣装仍是主体，不为展示环境拉远镜头、补出画外空间或额外增添未指定陈设。"
    )
    prompt = base
    if variant:
        prompt = (
            f"{base}；{context_line}本次在该场景风格族内采用{label}的轻微媒介变化：{variant}"
            if base else f"本次采用{label}的轻微媒介变化：{variant}"
        )
    return style_id, prompt


def _cos_pose_allows_face_shadow(pose_id: str) -> bool:
    pose = COS_RANDOM_POSE_CLASSES.get(pose_id) or {}
    return (
        pose.get("face_visibility") == "optional"
        or pose.get("orientation") in {"side", "back"}
        or pose.get("pose_family") == "sleep"
    )


def _cos_contact_shadow_prompt(pose_id: str) -> str:
    pose = COS_RANDOM_POSE_CLASSES.get(pose_id) or {}
    shadow_id = pose.get("contact_shadow_id", "default")
    return str(COS_JSON_CONTACT_SHADOW_PROMPTS[shadow_id])


def _pick_scene_lighting(
    scene_id: str,
    pose_id: str,
    extra_request: str = "",
) -> tuple[str, str]:
    """Keep one scene light source while adapting visible faces and contacts."""
    scene = COS_RANDOM_SCENE_CLASSES.get(scene_id) or {}
    allowed_ids = scene.get("lighting_ids") or ()
    pose_lighting_ids = COS_RANDOM_POSE_CLASSES.get(pose_id, {}).get("lighting_ids")
    if pose_lighting_ids:
        allowed_ids = [item for item in allowed_ids if item in pose_lighting_ids]
    residual = _strip_parsed_cos_request_terms(
        extra_request, requested_scene=scene_id, requested_pose=pose_id,
    )
    requested_id = _requested_vocab_id(extra_request, COS_JSON_LIGHTINGS)
    explicit = any(term in residual for term in COS_JSON_LIGHTING_REQUEST_TERMS)
    negated_lighting = any(
        not _has_positive_request(residual, term)
        for term in COS_JSON_LIGHTING_REQUEST_TERMS if term in residual
    )
    if requested_id and requested_id in allowed_ids and not negated_lighting:
        lighting_id = requested_id
    elif requested_id or explicit:
        lighting_id = "user"
    else:
        lighting_id = _pick_weighted_cos_id(allowed_ids)
    face_optional = _cos_pose_allows_face_shadow(pose_id)
    parts = [
        COS_JSON_LIGHTING_RULES["user_lighting"]
        if lighting_id == "user"
        else str(COS_JSON_LIGHTINGS.get(lighting_id, {}).get("prompt") or ""),
        COS_JSON_LIGHTING_RULES["source_consistency"],
        COS_JSON_LIGHTING_RULES["user_face"] if lighting_id == "user"
        else COS_JSON_LIGHTING_RULES["face_optional" if face_optional else "face_visible"],
        COS_JSON_LIGHTING_RULES["contact"],
        _cos_contact_shadow_prompt(pose_id),
    ]
    return lighting_id, "".join(part for part in parts if part)


def _pick_scene_expression(pose_id: str, extra_request: str = "", *, covered_eyes: bool = False) -> tuple[str, str]:
    # Makeup names can contain expression aliases (温柔妆 / 俏皮妆).
    # Mask complete names only for expression lookup, keeping clause boundaries.
    makeup_terms = {
        re.sub(r"\s+", "", str(value)).lower()
        for item_id, item in COS_JSON_MAKEUPS.items()
        for value in (item_id, item.get("title"), *(item.get("aliases") or ()))
        if value
    }
    expression_request = re.sub(r"\s+", "", str(extra_request or "")).lower()
    expression_request = re.sub(
        "|".join(re.escape(term) for term in sorted(makeup_terms, key=len, reverse=True)),
        ",", expression_request,
    )
    requested = _requested_vocab_id(expression_request, COS_JSON_EXPRESSIONS)
    pose = COS_RANDOM_POSE_CLASSES.get(pose_id, {})
    allowed = tuple(pose.get("expression_ids") or COS_JSON_EXPRESSIONS)
    incompatible = set(pose.get("incompatible_expression_ids") or ())
    if requested and requested not in incompatible:
        expression_id = requested
    else:
        expression_id = _pick_weighted_cos_id(
            (item for item in allowed if item in COS_JSON_EXPRESSIONS and item not in incompatible)
        )
    expression = COS_JSON_EXPRESSIONS.get(expression_id) or {}
    if pose.get("orientation") == "back" or pose.get("face_out_of_frame"):
        return expression_id, ""
    prompt_key = (
        "covered_eyes_prompt" if covered_eyes
        else "closed_eyes_prompt" if pose.get("eyes_closed") or pose_id in {"quiet_low_gaze", "sleeping_on_bed"}
        else "prompt"
    )
    return expression_id, str(expression.get(prompt_key) or "").strip()


def _pick_scene_makeup(
    scene_id: str, extra_request: str = "", *, pose_id: str = "", covered_eyes: bool = False,
) -> tuple[str, str]:
    requested = _requested_vocab_id(extra_request, COS_JSON_MAKEUPS)
    scene = COS_RANDOM_SCENE_CLASSES.get(str(scene_id or ""), {})
    allowed = tuple(
        item for item in (scene.get("makeup_ids") or COS_JSON_MAKEUPS)
        if item in COS_JSON_MAKEUPS
    )
    makeup_id = requested if requested in COS_JSON_MAKEUPS else _pick_weighted_cos_id(allowed)
    makeup = COS_JSON_MAKEUPS.get(makeup_id) or {}
    pose = COS_RANDOM_POSE_CLASSES.get(pose_id, {})
    if pose.get("orientation") == "back" or pose.get("face_out_of_frame"):
        return makeup_id, ""
    return makeup_id, str(makeup.get("covered_eyes_prompt" if covered_eyes else "prompt") or "").strip()


def _poses_for_orientation(pose_ids: Iterable[str], orientation: str) -> List[str]:
    if not orientation:
        return list(pose_ids)
    return [
        pose_id for pose_id in pose_ids
        if not COS_RANDOM_POSE_CLASSES.get(pose_id, {}).get("orientation")
        or COS_RANDOM_POSE_CLASSES[pose_id]["orientation"] == orientation
    ]


def _poses_for_camera(pose_ids: Iterable[str], camera: str) -> List[str]:
    if not camera:
        return list(pose_ids)
    random_allowed = COS_RANDOM_CAMERA_POSE_IDS.get(camera)
    compatible = []
    for pose_id in pose_ids:
        if random_allowed is not None and pose_id not in random_allowed:
            continue
        allowed_cameras = COS_POSE_CAMERA_COMPATIBILITY.get(pose_id)
        if allowed_cameras and camera not in allowed_cameras:
            continue
        compatible.append(pose_id)
    return compatible


def _cos_pose_prompt_for_camera(pose_id: str, camera: str) -> str:
    """Keep first-person action wording in the observer's coordinate system."""
    return str(COS_RANDOM_POSE_CLASSES.get(pose_id, {}).get("prompt") or "")


def _cos_look_theme_tags(cos_id: str) -> set[str]:
    look = get_cos_look_by_id(cos_id)
    if not look:
        return set()
    clauses = re.split(r"[。；;\n]", str(look.get("prompt") or ""))
    positive_prompt = " ".join(
        clause for clause in clauses
        if not re.search(r"不要|禁止|避免|不出现|不添加", clause)
    )
    description = f"{look.get('title') or ''} {positive_prompt}"
    return {
        theme
        for theme, markers in COS_LOOK_THEME_MARKERS.items()
        if any(marker in description for marker in markers)
    }


def _weighted_compatible_scene_ids(scene_ids: Iterable[str], cos_id: str) -> List[str]:
    available = list(dict.fromkeys(scene_ids))
    look_themes = _cos_look_theme_tags(cos_id)
    if not available:
        return []
    if not look_themes:
        return _apply_scene_random_weights(available)

    compatible = [
        scene_id for scene_id in available
        if all(
            not (COS_LOOK_SCENE_THEME_CONFLICTS.get(look_theme, frozenset()) & COS_SCENE_THEME_TAGS.get(scene_id, frozenset()))
            for look_theme in look_themes
        )
    ]
    if not compatible:
        compatible = available

    preferred = [
        scene_id for scene_id in compatible
        if look_themes & COS_SCENE_THEME_TAGS.get(scene_id, frozenset())
    ]
    other = [scene_id for scene_id in compatible if scene_id not in preferred]
    if not preferred or not other:
        return _apply_scene_random_weights(compatible)

    # Keep compatible alternatives in rotation, while making coherent matches
    # the normal outcome rather than an occasional accident.
    repetitions = max(1, (2 * len(other) + len(preferred) - 1) // len(preferred))
    themed = [*([scene_id for scene_id in preferred for _ in range(repetitions)]), *other]
    return _apply_scene_random_weights(themed)


def _apply_scene_random_weights(scene_ids: Iterable[str]) -> List[str]:
    values = list(scene_ids)
    if not any("random_weight" in COS_RANDOM_SCENE_CLASSES.get(scene_id, {}) for scene_id in values):
        return values

    # Existing scenes default to 4; dedicated setups can opt into a lower share.
    weighted: List[str] = []
    for scene_id in values:
        scene = COS_RANDOM_SCENE_CLASSES.get(scene_id, {})
        try:
            weight = max(1, int(scene.get("random_weight", 4)))
        except (TypeError, ValueError):
            weight = 4
        weighted.extend([scene_id] * weight)
    return weighted


def _requests_explicit_soft_focus(text: str) -> bool:
    return any(_has_positive_request(text, term) for term in COS_EXPLICIT_SOFT_FOCUS_TERMS)


def pick_cos_variation(
    cos_id: str,
    *,
    avoid_pose: str = "",
    avoid_scene: str = "",
    avoid_framings: Iterable[str] = (),
    avoid_poses: Iterable[str] = (),
    avoid_scenes: Iterable[str] = (),
    extra_request: str = "",
    camera: str = "",
    use_combinations: bool = False,
    suppress_pose: bool = False,
    staging_owned: bool = False,
) -> Dict[str, Any]:
    """Pick a compatible scene and pose, honoring explicit user constraints."""
    profile = cos_look_compatibility(cos_id)
    if not profile["variation_enabled"]:
        return {"pose_id": "", "scene_id": "", "prompt": ""}

    allowed_poses = set(profile["recommended_pose_ids"])
    allowed_scenes = set(profile["recommended_scene_ids"])
    avoided_poses = _as_id_set(avoid_poses) | _as_id_set(avoid_pose)
    avoided_scenes = _as_id_set(avoid_scenes) | _as_id_set(avoid_scene)
    requested_pose = "user" if suppress_pose else _requested_cos_pose(extra_request)
    requested_scene = _requested_cos_scene(extra_request)
    if staging_owned:
        # A full staging script replaces the random scene/pose draw; injecting
        # both would contradict the user's own camera and composition.
        requested_pose = "user"
        if not requested_scene:
            requested_scene = "user"
    selection_notice = ""
    rejected_pose_ids: set[str] = set()
    handheld_requested = (
        (camera or parse_requested_cos_camera(extra_request)) == "selfie"
        and _requests_recline_handheld_selfie(extra_request)
    ) or requests_phone_face_cover(extra_request)
    if handheld_requested:
        allowed_poses.difference_update(COS_SOFT_SURFACE_RECLINE_POSE_IDS)
    if requested_pose in COS_SOFT_SURFACE_RECLINE_POSE_IDS:
        scene_conflict = bool(
            requested_scene
            and not _recline_scene_supports_pose(requested_scene, requested_pose)
        )
        if scene_conflict or handheld_requested:
            rejected_pose_ids.update(COS_SOFT_SURFACE_RECLINE_POSE_IDS)
            requested_pose = ""
            selection_notice = (
                "已保留指定场景，半躺后撑与该承托面不兼容，改用场景可用姿势。"
                if scene_conflict
                else "已保留持机要求，半躺动作的双手已被占用，改用可留出持机手的姿势。"
            )
    requested_orientation = _requested_cos_orientation(extra_request)
    requested_style_id = _requested_cos_style_id(
        extra_request,
        requested_scene=requested_scene,
    )
    if requested_style_id and not requested_scene:
        allowed_scenes = {
            scene_id for scene_id in allowed_scenes
            if requested_style_id in (COS_RANDOM_SCENE_CLASSES.get(scene_id, {}).get("style_ids") or ())
        }
        if (
            requested_pose in COS_SOFT_SURFACE_RECLINE_POSE_IDS
            and not any(_recline_scene_supports_pose(scene_id, requested_pose) for scene_id in allowed_scenes)
        ):
            rejected_pose_ids.update(COS_SOFT_SURFACE_RECLINE_POSE_IDS)
            requested_pose = ""
            selection_notice = "已保留影像风格对应的场景，改用该场景的兼容姿势。"
    if rejected_pose_ids and requests_phone_face_cover(extra_request):
        allowed_poses.intersection_update(COS_RANDOM_SELFIE_POSE_IDS)
    selected_combination: Optional[Dict[str, Any]] = None

    if (
        use_combinations
        and camera == "third"
        and not requested_scene
        and not requested_pose
        and not rejected_pose_ids
        and not requested_orientation
        and random.random() < 0.6
    ):
        selected_combination = _pick_cos_combination(
            cos_id,
            allowed_poses=allowed_poses,
            allowed_scenes=allowed_scenes,
            camera=camera,
            avoid_poses=avoided_poses,
            avoid_scenes=avoided_scenes,
        )

    if selected_combination:
        scene_id = str(selected_combination["scene_id"])
        pose_id = str(selected_combination["pose_id"])
    elif requested_scene and requested_pose:
        scene_id, pose_id = requested_scene, requested_pose
    elif requested_scene:
        scene_id = requested_scene
        scene = COS_RANDOM_SCENE_CLASSES.get(scene_id)
        compatible_poses = _scene_pose_ids(scene) if scene else [
            item for item in profile["recommended_pose_ids"]
            if not COS_RANDOM_POSE_CLASSES.get(item, {}).get("scene_ids")
        ]
        if scene_id in allowed_scenes:
            compatible_poses = [item for item in compatible_poses if item in allowed_poses]
        else:
            compatible_poses = [item for item in compatible_poses if item not in COS_EXPLICIT_ONLY_POSE_IDS]
        if not requested_pose:
            compatible_poses = _poses_for_orientation(compatible_poses, requested_orientation)
            compatible_poses = _poses_for_camera(compatible_poses, camera)
        compatible_poses = [item for item in compatible_poses if item not in COS_EXPLICIT_ONLY_POSE_IDS]
        compatible_poses = [item for item in compatible_poses if item not in rejected_pose_ids]
        if not requested_pose:
            safe_poses = [
                item for item in compatible_poses
                if not _cos_unsafe_random_pair(cos_id, scene_id, item, camera)
            ]
            if safe_poses:
                compatible_poses = safe_poses
        available_poses = [item for item in compatible_poses if item not in avoided_poses]
        if available_poses:
            pose_id = _pick_cos_pose(available_poses)
        elif COS_SOFT_SURFACE_RECLINE_BASE_POSE_ID in compatible_poses:
            pose_id = COS_SOFT_SURFACE_RECLINE_BASE_POSE_ID
        else:
            pose_id = _pick_cos_pose(compatible_poses) if compatible_poses else "user"
    elif requested_pose:
        pose_id = requested_pose
        compatible_scenes = [
            scene_id
            for scene_id, scene in COS_RANDOM_SCENE_CLASSES.items()
            if scene_id in allowed_scenes
            if requested_pose == "user" or requested_pose in _scene_pose_ids(scene)
        ]
        if compatible_scenes:
            if not requested_scene:
                safe_scenes = [
                    item for item in compatible_scenes
                    if not _cos_unsafe_random_pair(cos_id, item, pose_id, camera)
                ]
                if safe_scenes:
                    compatible_scenes = safe_scenes
            available_scenes = [item for item in compatible_scenes if item not in avoided_scenes]
            weighted_scenes = _weighted_compatible_scene_ids(
                available_scenes or compatible_scenes,
                cos_id,
            )
            scene_id = random.choice(weighted_scenes or compatible_scenes)
        else:
            scene_id = "user"
    else:
        pairs = [
            (scene_id, pose_id)
            for scene_id, scene in COS_RANDOM_SCENE_CLASSES.items()
            if scene_id in allowed_scenes
            for pose_id in _scene_pose_ids(scene)
            if pose_id in allowed_poses
            and pose_id not in rejected_pose_ids
            and pose_id not in COS_EXPLICIT_ONLY_POSE_IDS
            and pose_id in _poses_for_camera((pose_id,), camera)
            and not _cos_unsafe_random_pair(cos_id, scene_id, pose_id, camera)
        ]
        compatible_scene_ids = set(
            _weighted_compatible_scene_ids((scene_id for scene_id, _ in pairs), cos_id)
        )
        pairs = [pair for pair in pairs if pair[0] in compatible_scene_ids]
        if requested_orientation:
            pairs = [
                pair for pair in pairs
                if pair[1] not in COS_RANDOM_POSE_CLASSES
                or not COS_RANDOM_POSE_CLASSES[pair[1]].get("orientation")
                or COS_RANDOM_POSE_CLASSES[pair[1]]["orientation"] == requested_orientation
            ]
        available_pairs = [
            pair for pair in pairs
            if pair[0] not in avoided_scenes and pair[1] not in avoided_poses
        ]
        if not available_pairs:
            available_pairs = [pair for pair in pairs if pair[0] not in avoided_scenes]
        if not available_pairs:
            available_pairs = [pair for pair in pairs if pair[1] not in avoided_poses]
        if not available_pairs:
            available_pairs = pairs
        if available_pairs:
            candidate_scenes = list(dict.fromkeys(pair[0] for pair in available_pairs))
            weighted_scenes = _weighted_compatible_scene_ids(candidate_scenes, cos_id)
            scene_id = random.choice(weighted_scenes or candidate_scenes)
            candidate_poses = [pair[1] for pair in available_pairs if pair[0] == scene_id]
            pose_id = _pick_cos_pose(candidate_poses)
        else:
            candidate_scenes = [scene_id for scene_id in allowed_scenes if scene_id not in avoided_scenes]
            weighted_scenes = _weighted_compatible_scene_ids(candidate_scenes or list(allowed_scenes), cos_id)
            scene_id = random.choice(weighted_scenes or candidate_scenes or list(allowed_scenes))
            scene = COS_RANDOM_SCENE_CLASSES[scene_id]
            candidate_poses = [
                pose_id for pose_id in _scene_pose_ids(scene)
                if pose_id in allowed_poses
                and pose_id not in rejected_pose_ids
                and pose_id in _poses_for_camera((pose_id,), camera)
            ]
            safe_candidate_poses = [
                pose_id for pose_id in candidate_poses
                if not _cos_unsafe_random_pair(cos_id, scene_id, pose_id, camera)
            ]
            if safe_candidate_poses:
                candidate_poses = safe_candidate_poses
            if candidate_poses:
                pose_id = _pick_cos_pose(candidate_poses)
            elif rejected_pose_ids or handheld_requested:
                pose_id = "user"
            else:
                pose_id = _pick_cos_pose(list(allowed_poses))

    scene = COS_RANDOM_SCENE_CLASSES.get(scene_id)
    style_id, scene_style_prompt = _pick_scene_style(scene_id, extra_request)
    lighting_id, lighting_prompt = _pick_scene_lighting(scene_id, pose_id, extra_request)
    covered_eyes = cos_eye_mode(cos_id) == "full_cover"
    expression_id, expression_prompt = _pick_scene_expression(pose_id, extra_request, covered_eyes=covered_eyes)
    makeup_id, makeup_prompt = _pick_scene_makeup(
        scene_id, extra_request, pose_id=pose_id, covered_eyes=covered_eyes,
    )

    prompt_parts = []
    if scene and requested_scene != "user":
        prompt_parts.append(
            (
                "本次随机场景优先于套装正文中残留的背景或环境描述："
                if not requested_scene
                else "按用户指定场景补充环境细节："
            )
            + scene["prompt"]
        )
        detail_prompt = str(scene.get("detail_prompt") or "").strip()
        if detail_prompt and not _requests_omit_cos_scene_details(extra_request):
            prompt_parts.append("场景可选现场细节：" + detail_prompt)
    if scene_style_prompt:
        prompt_parts.append("本次场景影像风格族保持与环境一致：" + scene_style_prompt)
    prompt_parts.append("本次场景光照：" + lighting_prompt)
    if scene and not _requests_explicit_soft_focus(extra_request):
        prompt_parts.append(
            str(COS_JSON_LIGHTING_RULES["subject_clarity"])
            if pose_id == "over_shoulder" and camera == "third" and requests_rear_hair_close(extra_request)
            else _cos_subject_clarity_prompt_for_pose(cos_id, pose_id)
        )
        safety_prompt = _cos_face_safety_prompt(
            cos_id,
            scene_id,
            pose_id,
            camera,
        )
        if safety_prompt:
            prompt_parts.append(safety_prompt)
    if pose_id in COS_RANDOM_POSE_CLASSES:
        pose_prefix = (
            "本次指定姿势按以下细节执行："
            if requested_pose
            else "本次随机姿势优先于套装正文中残留的人物姿势描述："
        )
        pose_prompt = _cos_pose_prompt_for_camera(pose_id, camera)
        if pose_id == "over_shoulder" and camera == "third" and requests_rear_hair_close(extra_request):
            pose_prompt = (
                "肩颈放松、站姿稳定，双手自然留在头肩取景范围之外，不抬手遮挡发型。"
            )
        prompt_parts.append(
            pose_prefix + pose_prompt
        )
    if expression_prompt:
        prompt_parts.append("本次兼容神态：" + expression_prompt)
    if makeup_prompt:
        prompt_parts.append("本次兼容妆造：" + makeup_prompt)
    result = {
        "pose_id": pose_id,
        "scene_id": scene_id,
        "prompt": "".join(prompt_parts),
        "style_id": style_id,
        "lighting_id": lighting_id,
        "expression_id": expression_id,
        "makeup_id": makeup_id,
        "style_family": str((scene or {}).get("style_family") or ""),
        "selection_notice": selection_notice,
    }
    if selected_combination:
        result.update(
            {
                "combination_id": selected_combination["combination_id"],
                "combination_title": selected_combination.get("title", ""),
            }
        )
    return result


def keep_cos_outfit_requested(text: str) -> bool:
    compact = re.sub(r"\s+", "", str(text or "")).lower()
    return any(
        marker in compact
        for marker in ("保持服饰", "服装不变", "不换衣服", "保持套装", "保持cos", "只换姿势", "只换场景", "只换镜头")
    )


_COS_STAGING_TERMS_RE = re.compile(
    r"(?:镜头|机位|取景|景别|构图|仰拍|俯拍|贴地|广角|长焦|慢门|失重|倒悬|倒挂|吸附|悬浮|重力|"
    r"残像|剪影|镜像|镜面|倒影|画框|阵列|光轨|替身)",
    re.IGNORECASE,
)
_COS_MULTI_PERSON_NUM = "两二三四五六七八九十几"
_COS_MULTI_PERSON_CLASS = f"[{_COS_MULTI_PERSON_NUM}2-9几]"
_COS_MULTI_PERSON_RE = re.compile(
    rf"(?:{_COS_MULTI_PERSON_CLASS}\s*(?:个|名|位)\s*"
    rf"(?:人|角色|少女|少年|女生|男生|女性|男主|女主|主角|女神)"
    rf"|{_COS_MULTI_PERSON_CLASS}\s*(?:个|名|位)(?=\s*(?:角色|少女|少年|女生|男生|女性|男主|女主|主角|女神))"
    rf"|{_COS_MULTI_PERSON_CLASS}人(?!称)|多人|双人|群像|全员|众人|姐妹们?|她们|他们|我们"
    r"|(?<![手脚腿臂])各自(?!膝盖|髋部)"
    r"|合影|合照|同框)"
)
_COS_DUPLICATE_FORMS_RE = re.compile(
    r"残像|剪影|镜像|镜面|倒影|替身|分身|多重曝光|光轨"
)

COS_MULTI_PERSON_GUIDANCE = (
    "看看COS 固定生成单人 COS 换装成片；这条要求多人同框，按原模板出不来画面。"
    "多人剧情请用「画 3 完整画面描述」直接按原文出图，想和同伴一起入镜用「合影」。"
)


def cos_script_owns_staging(text: str) -> bool:
    """Whether free-form text describes its own camera/scene script.

    A single loose word (``俯拍``) is still handled by the normal pose and
    framing terms. Two or more staging markers mean the request is a full
    staging script, so the random scene/pose clauses must not fight it.
    """
    compact = re.sub(r"\s+", "", str(text or ""))
    if not compact:
        return False
    return len(_COS_STAGING_TERMS_RE.findall(compact)) >= 2


def cos_script_requests_multi_person(text: str) -> bool:
    """Whether free-form text explicitly asks for several visible subjects."""
    compact = re.sub(r"\s+", "", str(text or ""))
    if not compact:
        return False
    # A group of characters can share a first-person camera or help one person.
    if re.search(r"(?:角色|少女|少年|女生|男生|女孩|男孩)们", compact):
        return True
    # 第一人称 describes the camera, not a single-subject constraint.
    return bool(_COS_MULTI_PERSON_RE.search(compact)) and not re.search(
        r"(?:单|一)(?:人(?!称)|对|个|名|位)", compact
    )


def cos_script_uses_duplicate_forms(text: str) -> bool:
    """Whether the script asks for after-images or reflections of one subject."""
    return bool(_COS_DUPLICATE_FORMS_RE.search(re.sub(r"\s+", "", str(text or ""))))


COS_LOOK_CATEGORY_TERMS = (
    "旗袍", "汉服", "女仆", "睡衣", "长裙", "短裙", "短装", "运动服", "体操服", "礼服", "泳装", "古装", "古风", "巫女", "肚兜", "挂脖",
    "洛丽塔", "花嫁", "围裙", "白熊", "和风", "荷叶裙", "兜兜", "袴裙", "修女", "运动装",
)

# Common short names keep command matching practical without adding fields to
# the stable four-key catalog schema.
_COS_LOOK_NAME_ALIASES = {
    "original_blue_stage_opera": ("蓝色戏曲舞台服", "蓝色戏曲", "国风戏曲舞台服"),
    "blue_archive_hoshino": ("星野",),
    "blue_archive_hoshino_private_gym": ("星野", "星野体操服", "星野运动服"),
    "blue_archive_hoshino_private_beach": ("星野海边", "星野泳装", "星野夏日", "星野荷叶边"),
    "blue_archive_chinatsu": ("千夏",),
    "blue_archive_serika": ("芹香",),
    "blue_archive_iori": ("伊织",),
    "blue_archive_maki": ("真纪",),
    "blue_archive_fuuka": ("风香",),
    "blue_archive_toki": ("纺希",),
    "blue_archive_kisaki_navy_gold_qipao": ("妃咲", "龙华妃咲", "竜華キサキ", "Kisaki"),
    "zzz_sunna_private_sportswear": ("千夏", "Sunna", "妄想天使千夏", "绝区零千夏"),
    "bocchi_hitori_pink_jacket_skirt": ("波奇", "波奇酱", "一里"),
    "bocchi_nijika_school_uniform": ("虹夏",),
    "bocchi_ryo_school_uniform": ("山田涼", "凉", "涼"),
    "bocchi_kita_school_uniform": ("喜多", "郁代"),
    "naruto_sakura_private_sage_bandeau": ("小樱", "Sakura", "春野櫻"),
    "naruto_sakura_private_red_zip_set": ("小樱", "Sakura", "春野櫻"),
    "naruto_hinata_private_lilac_halter": ("雏田", "雛田", "日向雛田", "Hinata"),
    "naruto_ino_private_purple_cross_strap": ("井野", "Ino"),
    "naruto_tsunade_private_green_haori": ("Tsunade",),
    "naruto_temari_private_fan_obi": ("Temari",),
    "naruto_tenten_private_qipao_short": ("Tenten",),
    "naruto_mei_private_blue_slit_gown": ("Mei", "Terumi"),
    "naruto_konan_private_paper_blue_dress": ("Konan",),
    "naruto_kurenai_private_wrap_dress": ("Kurenai",),
    "naruto_anko_private_mesh_bodysuit": ("红豆", "Anko"),
    "naruto_samui_private_gray_vest_set": ("萨姆伊", "Samui"),
    "senren_yoshino_miko": ("芳乃", "朝武芳乃", "Yoshino Tomotake"),
    "senren_mako_ninja": ("茉子", "常陸茉子", "Mako Hitachi"),
    "senren_murasame_violet_wafuku": ("叢雨", "ムラサメ", "Murasame"),
    "senren_lena_blue_casual": ("レナ・リヒテナウアー", "Lena Liechtenauer"),
    "sanoba_nene_witch": ("宁宁", "綾地寧々", "Nene Ayachi"),
    "sanoba_meguru_pink_vest": ("因幡めぐる", "Meguru Inaba"),
    "sanoba_tsumugi_dark_suit": ("椎葉紬", "Tsumugi Shiiba"),
    "sanoba_touko_white_school_knit": ("戸隠憧子", "Touko Togakushi"),
    "stella_kanna_reaper": ("栞那", "Kanna Akizuki"),
    "stella_natsume_long_maid": ("夏目", "四季ナツメ", "Natsume Shiki"),
    "stella_nozomi_yellow_cafe": ("Nozomi Sumizome",),
    "stella_mei_sailor_school": ("火打谷愛衣", "Mei Hiuchidani"),
    "riddle_ayase_red_cape": ("三司あやせ", "Ayase Mitsukasa"),
    "riddle_nanami_agent_dress": ("Nanami Arihara",),
    "riddle_mayu_labcoat": ("式部茉優", "Mayu Shikibe"),
    "riddle_hazuki_school_uniform": ("Hazuki Nijouin",),
    "aokana_asuka_summer_uniform": ("倉科明日香", "Asuka Kurashina"),
    "aokana_misaki_summer_uniform": ("鳶沢みさき", "Misaki Tobisawa"),
    "aokana_mashiro_dark_sailor": ("Mashiro Arisaka",),
    "aokana_rika_takafuji_uniform": ("市ノ瀬莉佳", "Rika Ichinose"),
    "atri_atri_white_sailor_coat": ("アトリ",),
    "atri_minamo_school_uniform": ("水菜萌", "Minamo Kamishiro"),
    "summer_shiroha_sailor_uniform": ("鳴瀬しろは", "Shiroha Naruse"),
    "summer_ao_sailor_uniform": ("空門蒼", "Ao Sorakado"),
    "summer_kamome_navy_cape_dress": ("久島鴎", "Kamome Kushima"),
    "summer_tsumugi_yellow_vest_uniform": ("紬ヴェンダース", "Tsumugi Wenders"),
    "wa2_setsuna_school_uniform": ("小木曽雪菜", "Setsuna Ogiso"),
    "wa2_kazusa_school_uniform": ("冬馬かずさ", "Kazusa Touma"),
    "sports_tennis_polo_pleated": ("运动服", "网球运动服"),
    "sports_track_cropped_zip": ("运动服", "田径运动服"),
    "sports_volleyball_jersey_shorts": ("运动服", "排球运动服"),
    "sports_racerback_cycling_shorts": ("运动服", "骑行运动服"),
    "sports_dance_leotard_jacket": ("运动服", "舞蹈运动服"),
    # Preserve the historical shorthand used by the command and dashboard.
    "anime_girl_orange_mint": ("二次元少女",),
}

# Every outfit is stored in one catalog. ``cos_type`` identifies the source
# game/series or a fallback outfit/style category while title segments identify
# the character and look. Keep the old series name as an API alias for
# dashboard and plugin compatibility.
COS_LOOK_TYPE_ALIASES: Dict[str, tuple[str, ...]] = {
    "碧蓝航线": ("碧蓝航线", "Azur Lane", "azurlane", "舰娘"),
    "蔚蓝档案": ("蔚蓝档案", "Blue Archive", "bluearchive", "BA"),
    "公主连结": ("公主连结", "Princess Connect", "princessconnect", "公主连接"),
    "无职转生": ("无职转生", "Mushoku Tensei", "mushokutensei", "无职转生到了异世界就拿出真本事"),
    "从零开始的异世界生活": ("从零开始的异世界生活", "Re:Zero", "Re:ゼロ", "rezero"),
    "世界计划 缤纷舞台": ("世界计划 缤纷舞台", "Project SEKAI", "Project Sekai", "プロジェクトセカイ", "プロセカ"),
    "明日方舟": ("明日方舟", "Arknights", "Ark Nights"),
    "崩坏3": ("崩坏3", "崩坏 3", "Honkai Impact 3rd", "Honkai Impact 3"),
    "埃罗芒阿老师": ("埃罗芒阿老师", "Eromanga Sensei", "eromangasensei"),
    "斗罗大陆": ("斗罗大陆", "Soul Land", "Douluo Dalu", "douluodalu"),
    "斗破苍穹": ("斗破苍穹", "BTTH", "Fights Break Sphere"),
    "王者荣耀": ("王者荣耀", "王者", "Honor of Kings", "honorofkings", "hok"),
    "永劫无间": ("永劫无间", "永劫", "naraka", "narakabladepoint"),
    "原神": ("原神", "genshin", "genshinimpact"),
    "Fate": (
        "Fate", "Fate/stay night", "fate stay night", "Fate/Grand Order", "FGO",
        "Fate/EXTRA", "Fate/Apocrypha",
    ),
    "叛逆的鲁鲁修": ("叛逆的鲁鲁修", "Code Geass", "codegeass"),
    "三国杀": ("三国杀", "Sanguosha", "sanguosha"),
    "崩坏：星穹铁道": ("崩坏：星穹铁道", "崩坏星穹铁道", "Honkai Star Rail", "honkaistarrail", "hsr"),
    "缘之空": ("缘之空", "Yosuga no Sora", "yosuganosora"),
    "Hololive": ("Hololive", "hololive"),
    "永雏塔菲": ("永雏塔菲", "塔菲"),
    "绝区零": ("绝区零", "zenless", "zenlesszonezero", "zzz"),
    "鸣潮": ("鸣潮", "wuthering", "wutheringwaves", "wuwa"),
    "孤独摇滚": ("孤独摇滚", "Bocchi the Rock", "bocchi", "ぼっち・ざ・ろっく！"),
    "火影忍者": ("火影忍者", "火影", "火影忍者疾风传", "Naruto", "Naruto Shippuden"),
    "千恋万花": ("千恋万花", "千恋＊万花", "千恋*万花", "Senren Banka"),
    "魔女的夜宴": ("魔女的夜宴", "サノバウィッチ", "Sabbat of the Witch", "Sanoba Witch"),
    "星光咖啡馆与死神之蝶": (
        "星光咖啡馆与死神之蝶", "喫茶ステラと死神の蝶", "Cafe Stella",
        "Cafe Stella and the Reaper's Butterflies", "Café Stella and the Reaper's Butterflies",
    ),
    "RIDDLE JOKER": ("RIDDLE JOKER", "リドルジョーカー", "RiddleJoker", "RJ"),
    "苍之彼方的四重奏": ("苍之彼方的四重奏", "蒼の彼方のフォーリズム", "Aokana", "あおかな"),
    "ATRI": ("ATRI", "ATRI -My Dear Moments-", "ATRI My Dear Moments"),
    "Summer Pockets": (
        "Summer Pockets", "サマーポケッツ", "夏日口袋", "Summer Pockets REFLECTION BLUE",
    ),
    "WHITE ALBUM2": ("WHITE ALBUM2", "WHITE ALBUM 2", "白色相簿2", "白色相簿 2", "WA2"),
}
COS_LOOK_SERIES_ALIASES = COS_LOOK_TYPE_ALIASES
COS_LOOK_SERIES_MARKERS = ("系列", "作品", "游戏")
# ``COS`` can remain in adapter fallback arguments when the command prefix is
# parsed separately. It is a mode marker, not an outfit/character term.
COS_LOOK_IGNORED_QUERY_TERMS = frozenset(
    {
        "cos",
        "特殊预设",
        "动作预设",
        "上身预设",
        "下身预设",
        "列表",
        "全部",
        "查看",
        "list",
        "all",
        "view",
    }
)


def _compact_cos_match(value: str, separators: str) -> str:
    normalized = re.sub(r"(?<=[a-z])\.(?=[a-z])", "", str(value or "").lower())
    return re.sub(separators, "", normalized)


def _cos_item_series(item: Mapping[str, Any], *, alias_index: Optional[Mapping[str, str]] = None) -> str:
    explicit = str(item.get("cos_type") or item.get("series") or "").strip()
    if explicit:
        separators = r"[\s·/／、，,：:（）()\[\]【】;；。.!！？?]+"
        compact_explicit = _compact_cos_match(explicit, separators)
        if alias_index is not None:
            return alias_index.get(compact_explicit, explicit)
        for series, aliases in COS_LOOK_SERIES_ALIASES.items():
            known = {
                _compact_cos_match(alias, separators)
                for alias in (series, *aliases)
                if _compact_cos_match(alias, separators)
            }
            if compact_explicit in known:
                return series
        # Keep explicit fallback categories such as ``古风`` and ``围裙``
        # visible to the catalog instead of turning them back into blanks.
        return explicit
    prompt = str(item.get("prompt") or "")
    title = str(item.get("title") or "")
    for series in COS_LOOK_SERIES_ALIASES:
        if f"《{series}》" in prompt or series in title:
            return series
    return ""


def _populate_cos_type_fields() -> None:
    """Materialize the type field for legacy entries in the single catalog."""
    for item in COS_LOOK_SETS:
        if str(item.get("cos_type") or "").strip():
            continue
        cos_type = _cos_item_series(item)
        if cos_type:
            item["cos_type"] = cos_type


COS_LOOK_CATEGORY_ORDER = (
    "sleepwear",
    "swimwear",
    "qipao",
    "maid",
    "hanfu",
    "formal",
    "uniform",
    "armor",
    "short",
    "other",
)
_COS_LOOK_CATEGORY_MARKERS = (
    ("sleepwear", ("睡衣", "家居")),
    ("swimwear", ("泳装", "水着")),
    ("qipao", ("旗袍",)),
    ("maid", ("女仆", "管家")),
    ("hanfu", ("汉服", "古风", "古装", "巫女", "和风", "肚兜", "挂脖", "袴裙", "战国袍", "青花瓷")),
    ("formal", ("礼服", "花嫁", "长裙", "荷叶裙", "大摆")),
    ("uniform", ("工装", "制服", "研究服", "街头装")),
    ("armor", ("轻甲", "护卫", "特勤", "潜行", "机能", "骑士", "猎人", "战士", "护甲")),
    ("short", ("短装", "迷你裙", "短裙", "短款")),
)
_COS_LOOK_CATEGORY_RANK = {
    category: rank for rank, category in enumerate(COS_LOOK_CATEGORY_ORDER)
}
_COS_LOOK_SERIES_ORDER = (
    "",
    "碧蓝航线", "蔚蓝档案", "公主连结", "无职转生", "从零开始的异世界生活",
    "世界计划 缤纷舞台", "明日方舟", "崩坏3",
    "原神", "绝区零", "鸣潮", "王者荣耀", "永劫无间",
    "斗罗大陆", "斗破苍穹", "缘之空", "叛逆的鲁鲁修", "崩坏：星穹铁道", "埃罗芒阿老师",
    "Fate", "三国杀", "Hololive", "永雏塔菲", "孤独摇滚",
    "千恋万花", "魔女的夜宴", "星光咖啡馆与死神之蝶", "RIDDLE JOKER",
    "苍之彼方的四重奏", "ATRI", "Summer Pockets", "WHITE ALBUM2",
    "古风", "和风", "巫女", "围裙", "礼服", "修女", "旗袍", "运动装", "通用COS", "原创COS",
)
_COS_LOOK_SERIES_RANK = {
    series: rank for rank, series in enumerate(_COS_LOOK_SERIES_ORDER)
}
_COS_LOOK_FALLBACK_TYPES = frozenset(
    {"古风", "和风", "巫女", "围裙", "礼服", "修女", "旗袍", "运动装", "通用COS", "原创COS"}
)


def _cos_item_category(item: Mapping[str, Any]) -> str:
    title = str(item.get("title") or "")
    if "睡裙" in title:
        return "sleepwear"
    if "围裙" in title:
        return "maid"
    if "运动服" in title or "运动装" in title or "体操服" in title:
        return "uniform"
    # Keep positive clauses while dropping negative examples such as
    # ``不要普通旗袍`` or ``不是普通旗袍`` from the category signal.
    prompt_clauses = re.split(r"[。；]", str(item.get("prompt") or ""))
    prompt = " ".join(
        clause for clause in prompt_clauses
        if not re.search(r"不要|禁止|不是", clause)
    )
    description = f"{title} {prompt}"
    for category, markers in _COS_LOOK_CATEGORY_MARKERS:
        if any(marker in description for marker in markers):
            return category
    return "other"


def _cos_item_category_rank(item: Mapping[str, Any]) -> int:
    return _COS_LOOK_CATEGORY_RANK[_cos_item_category(item)]


def _cos_item_series_rank(item: Mapping[str, Any]) -> int:
    series = _cos_item_series(item)
    # These are useful catalog categories rather than source works. Keep them
    # in the legacy no-series position so adding metadata does not reshuffle
    # existing category search results.
    if series in _COS_LOOK_FALLBACK_TYPES:
        return 0
    return _COS_LOOK_SERIES_RANK.get(series, len(_COS_LOOK_SERIES_ORDER))


def _sort_cos_look_sets() -> None:
    original_items = list(enumerate(COS_LOOK_SETS))
    original_items.sort(
        key=lambda pair: (
            _cos_item_category_rank(pair[1]),
            _cos_item_series_rank(pair[1]),
            pair[0],
        )
    )
    COS_LOOK_SETS[:] = [item for _, item in original_items]


_populate_cos_type_fields()
_sort_cos_look_sets()


def _cos_item_series_aliases(item: Mapping[str, Any], separators: str) -> set[str]:
    series = _cos_item_series(item)
    if not series:
        return set()
    return {
        _compact_cos_match(alias, separators)
        for alias in COS_LOOK_SERIES_ALIASES.get(series, (series,))
        if _compact_cos_match(alias, separators)
    }


def _cos_series_alias_in_query(alias: str, raw_query: str, compact_query: str) -> bool:
    if re.fullmatch(r"[a-z0-9]{2,4}", alias):
        # Short Latin aliases are tokens, not substrings of Banka or WA2000.
        return re.search(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])", raw_query) is not None
    return bool(alias and alias in compact_query)


def _cos_selection_query(text: str) -> str:
    # Explicit supplementary text still reaches the prompt builder, but must
    # not select another character, outfit, or series from the catalog.
    return re.split(
        r"(?:^|[\s，,;；。])(?:额外|附加|补充)(?:提示词|要求)\s*[:：=]\s*",
        str(text or ""),
        maxsplit=1,
    )[0].strip()


def _cos_series_marker_tokens(raw_query: str) -> List[str]:
    # A marker qualifies a series name (未知作品 / 原神游戏), not arbitrary
    # prose such as 游戏厅背景 or 画面像摄影作品一样.
    return [
        token for token in re.split(_COS_MATCH_SEPARATORS, raw_query)
        if token.endswith(COS_LOOK_SERIES_MARKERS)
        and not re.search(r"(?:摄影|写真|绘画|插画|艺术|美术)作品$", token)
        and not any(
            token.endswith(marker) and _is_negated_request(token, len(token) - len(marker))
            for marker in COS_LOOK_SERIES_MARKERS
        )
    ]


def cos_query_has_series_constraint(text: str) -> bool:
    """Return whether a query explicitly narrows the COS pool by series."""
    raw_query = re.sub(r"\s+", " ", _cos_selection_query(text)).strip().lower()
    if not raw_query:
        return False
    separators = r"[\s·/／、，,：:（）()\[\]【】;；。.!！？?]+"
    compact = _compact_cos_match(raw_query, separators)
    aliases = {
        _compact_cos_match(alias, separators)
        for values in COS_LOOK_SERIES_ALIASES.values()
        for alias in values
        if _compact_cos_match(alias, separators)
    }
    return any(_cos_series_alias_in_query(alias, raw_query, compact) for alias in aliases) or bool(
        _cos_series_marker_tokens(raw_query)
    )


def _cos_item_terms(item: Mapping[str, Any]) -> List[str]:
    title = str(item.get("title") or "")
    compact_title = re.sub(r"\s+", "", title).lower()
    terms: List[str] = [compact_title]
    for part in re.split(r"[·/\s、，,：:（）()]+", title):
        part = part.strip().lower()
        if len(part) >= 2 or (len(part) == 1 and "\u4e00" <= part <= "\u9fff"):
            terms.append(part)
    # Explicit metadata is part of the same catalog matcher.  This also
    # supports future types that are not in the built-in alias table.
    cos_type = str(item.get("cos_type") or item.get("series") or "").strip().lower()
    if cos_type:
        terms.append(cos_type)
    for term in COS_LOOK_CATEGORY_TERMS:
        if term in title:
            terms.append(term.lower())
    terms.extend(_COS_LOOK_NAME_ALIASES.get(str(item.get("id") or ""), ()))
    return list(
        dict.fromkeys(
            term
            for term in terms
            if len(term) >= 2
            or (len(term) == 1 and "\u4e00" <= term <= "\u9fff")
        )
    )


_COS_MATCH_SEPARATORS = r"[\s·/／、，,：:（）()\[\]【】;；。.!！？?]+"
_COS_LOOK_MATCH_INDEX: Optional[Dict[str, Any]] = None
_COS_LOOK_MATCH_SIGNATURE: tuple[tuple[str, str, str, str], ...] = ()


def _cos_look_match_index() -> Dict[str, Any]:
    """Build the immutable catalog index once and refresh it if the list changes."""
    global _COS_LOOK_MATCH_INDEX, _COS_LOOK_MATCH_SIGNATURE
    signature = tuple(
        (
            str(item.get("id") or ""),
            str(item.get("title") or ""),
            str(item.get("cos_type") or item.get("series") or ""),
            str(item.get("prompt") or ""),
        )
        for item in COS_LOOK_SETS
    )
    if _COS_LOOK_MATCH_INDEX is not None and signature == _COS_LOOK_MATCH_SIGNATURE:
        return _COS_LOOK_MATCH_INDEX

    all_items = tuple(dict(item) for item in COS_LOOK_SETS)
    separators = _COS_MATCH_SEPARATORS

    def compact(value: str) -> str:
        return _compact_cos_match(value, separators)

    item_terms: Dict[str, set[str]] = {}
    item_series: Dict[str, str] = {}
    term_items: Dict[str, set[str]] = {}
    series_alias_to_key = {
        compact(alias): series
        for series, aliases in COS_LOOK_SERIES_ALIASES.items()
        for alias in aliases
        if compact(alias)
    }
    category_term_set = {compact(term) for term in COS_LOOK_CATEGORY_TERMS}
    for item in all_items:
        item_id = str(item.get("id") or "")
        terms = {compact(term) for term in _cos_item_terms(item)}
        terms.discard("")
        item_terms[item_id] = terms
        item_series[item_id] = _cos_item_series(item)
        for term in terms:
            term_items.setdefault(term, set()).add(item_id)
        for alias in _cos_item_series_aliases(item, separators):
            term_items.setdefault(alias, set()).add(item_id)

    _COS_LOOK_MATCH_SIGNATURE = signature
    _COS_LOOK_MATCH_INDEX = {
        "all_items": all_items,
        "item_terms": item_terms,
        "item_series": item_series,
        "series_alias_to_key": series_alias_to_key,
        "category_term_set": category_term_set,
        "known_terms": tuple(sorted(term_items, key=lambda term: (-len(term), term))),
        "name_phrase_aliases": tuple(sorted(
            {
                (re.sub(r"\s+", " ", alias.strip().lower()), compact(alias))
                for aliases in _COS_LOOK_NAME_ALIASES.values()
                for alias in aliases
                if re.search(separators, alias)
            },
            key=lambda pair: (-len(pair[0]), pair[0]),
        )),
    }
    return _COS_LOOK_MATCH_INDEX


def match_cos_look_sets(text: str) -> List[Dict[str, str]]:
    """Match by full title, character, or outfit category."""
    raw_query = re.sub(r"\s+", " ", _cos_selection_query(text)).strip().lower()
    if not raw_query:
        return []
    index = _cos_look_match_index()
    all_items = index["all_items"]
    separators = _COS_MATCH_SEPARATORS

    def normalize_dotted_initials(value: str) -> str:
        # Keep abbreviations such as C.C. together while retaining other punctuation as separators.
        return re.sub(r"(?<=[a-z])\.(?=[a-z])", "", value)

    def compact(value: str) -> str:
        normalized = normalize_dotted_initials(str(value or "").lower())
        return re.sub(separators, "", normalized)

    item_terms = index["item_terms"]
    item_series = index["item_series"]
    series_alias_to_key = index["series_alias_to_key"]
    category_term_set = index["category_term_set"]
    known_terms = index["known_terms"]

    def segment_token(token: str) -> List[str]:
        value = compact(token)
        if not value:
            return []
        best: List[Optional[List[str]]] = [None] * (len(value) + 1)
        best[0] = []
        for start in range(len(value)):
            if best[start] is None:
                continue
            for term in known_terms:
                if value.startswith(term, start):
                    end = start + len(term)
                    candidate = [*best[start], term]
                    previous = best[end]
                    if previous is None or len(candidate) < len(previous):
                        best[end] = candidate
        return best[-1] or []

    raw_query = normalize_dotted_initials(raw_query)
    compact_query = compact(raw_query)
    exact = [
        dict(item)
        for item in all_items
        if compact(str(item.get("title") or "")) == compact_query
    ]
    if exact:
        return exact

    exact_series = series_alias_to_key.get(compact_query)
    if exact_series:
        return [dict(item) for item in all_items if item_series[str(item["id"])] == exact_series]

    # A query that contains a character and a specific outfit fragment (for
    # example ``宵宫·烟花祭典``) should resolve to that title instead of
    # degrading to the character-only pool when the catalog title adds a
    # suffix such as ``装``.
    exact_title_segment_matches = [
        dict(item)
        for item in all_items
        if any(
            compact(segment) == compact_query
            for segment in re.split(separators, str(item.get("title") or ""))
            if compact(segment)
        )
    ]
    if (
        exact_title_segment_matches
        and len(compact_query) >= 3
        and compact_query not in category_term_set
    ):
        return exact_title_segment_matches

    title_fragment_matches = [
        dict(item)
        for item in all_items
        if compact_query
        and compact_query in compact(str(item.get("title") or ""))
    ]
    if (
        title_fragment_matches
        and len(compact_query) >= 3
        and compact_query not in category_term_set
    ):
        return title_fragment_matches

    selected_name_terms: List[str] = []
    selected_category_terms: List[str] = []
    selected_series_terms: List[str] = []
    known_series_in_query = any(
        _cos_series_alias_in_query(alias, raw_query, compact_query)
        for alias in series_alias_to_key
    )
    # An explicit but unknown series marker must not degrade into a character
    # or category-only match (for example ``未知作品 西施``).
    for token in _cos_series_marker_tokens(raw_query):
        # Accept natural forms such as ``王者荣耀作品`` while still
        # rejecting unknown series before falling back to a character.
        marker_stripped = token
        for marker in COS_LOOK_SERIES_MARKERS:
            marker_stripped = marker_stripped.replace(marker, "")
        marker_compact = compact(marker_stripped)
        if not marker_compact and known_series_in_query:
            continue
        if not any(alias and alias in marker_compact for alias in series_alias_to_key):
            return []
    # Detect aliases across whitespace (for example ``Honor of Kings``) and
    # when a series token is adjacent to a count or preset label.
    for alias, series in sorted(series_alias_to_key.items(), key=lambda pair: -len(pair[0])):
        if _cos_series_alias_in_query(alias, raw_query, compact_query):
            selected_series_terms.append(series)
    # Consume multiword series aliases before matching words such as "Rock"
    # against names of unrelated outfits.
    token_query = raw_query
    for series in dict.fromkeys(selected_series_terms):
        for alias in COS_LOOK_SERIES_ALIASES.get(series, ()):
            normalized_alias = re.sub(r"\s+", " ", alias.strip().lower())
            if " " in normalized_alias:
                token_query = token_query.replace(normalized_alias, " ")
    # Consume complete multiword names before unrelated short terms can match.
    for alias, term in index["name_phrase_aliases"]:
        if alias in token_query:
            selected_name_terms.append(term)
            token_query = token_query.replace(alias, " ")
    for token in re.split(separators, token_query):
        segments = segment_token(token)
        if not segments:
            continue
        for term in segments:
            if term in series_alias_to_key:
                selected_series_terms.append(series_alias_to_key[term])
            elif term in {compact(value) for value in COS_LOOK_IGNORED_QUERY_TERMS}:
                continue
            elif term in category_term_set:
                selected_category_terms.append(term)
            else:
                selected_name_terms.append(term)
    selected_name_terms = list(dict.fromkeys(selected_name_terms))
    selected_category_terms = list(dict.fromkeys(selected_category_terms))
    selected_series_terms = list(dict.fromkeys(selected_series_terms))
    if selected_name_terms or selected_category_terms or selected_series_terms:
        pool = []
        for item in all_items:
            item_id = str(item.get("id") or "")
            terms = item_terms.get(item_id, set())
            if all(term in terms for term in selected_name_terms) and all(
                category in terms for category in selected_category_terms
            ) and all(item_series.get(item_id) == series for series in selected_series_terms):
                pool.append(dict(item))
        return pool
    return []


def pick_cos_look_set(
    *,
    avoid_id: str = "",
    query: str = "",
    exclude_special: bool = False,
) -> Dict[str, str]:
    normalized_query = re.sub(r"\s+", " ", str(query or "")).strip()
    if normalized_query:
        exact_prompt = next(
            (
                item
                for item in COS_LOOK_SETS
                if re.sub(r"\s+", " ", str(item.get("prompt") or "")).strip()
                == normalized_query
            ),
            None,
        )
        if exact_prompt:
            return dict(exact_prompt)
    matched = match_cos_look_sets(query)
    # An explicit series constraint with no candidates must not silently
    # broaden to the entire catalog.  Ordinary unmatched extra text retains
    # the historical random fallback behavior.
    if not matched and cos_query_has_series_constraint(query):
        return {}
    # An unmatched descriptive request is still allowed to use the ordinary
    # random pool, but a fixed special preset must not swallow the user's
    # free-form text. Exact or matched special requests are handled above.
    pool = matched or (
        [item for item in COS_LOOK_SETS if not is_special_cos_look(item)]
        if normalized_query
        else list(COS_LOOK_SETS)
    )
    if exclude_special:
        compatible_pool = [item for item in pool if not is_special_cos_look(item)]
        if compatible_pool:
            pool = compatible_pool
        elif matched:
            return {}
    pool = [item for item in pool if str(item.get("id") or "") != str(avoid_id or "")]
    if not pool:
        pool = matched or list(COS_LOOK_SETS)
    return dict(random.choice(pool))


def parse_cos_look_list_request(text: str) -> Optional[int]:
    """Return a title-list page, or ``None`` for other COS requests."""
    compact = re.sub(r"[\s，。！？、；：,.!?;:]+", "", str(text or "")).lower()
    match = re.fullmatch(
        r"(?:列表|全部|list|all)(?:第?(\d{1,4})页?)?",
        compact,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    return max(1, int(match.group(1) or 1))


def parse_cos_look_prompt_request(text: str) -> Optional[Tuple[Optional[int], str]]:
    """Parse ``查看 [page|COS name]`` without confusing it with the title list."""
    raw = re.sub(r"\s+", " ", str(text or "").strip())
    match = re.fullmatch(r"(?:查看|view)(?:\s+(.+))?", raw, flags=re.IGNORECASE)
    if not match:
        return None
    argument = str(match.group(1) or "").strip()
    page_match = re.fullmatch(r"(?:第\s*)?(\d{1,4})(?:\s*页)?", argument)
    if page_match:
        return max(1, int(page_match.group(1))), ""
    return (1, "") if not argument else (None, argument)


def find_cos_look_prompts(query: str) -> List[Dict[str, Any]]:
    """Find COS prompt entries by exact id/title first, then catalog aliases."""
    wanted = re.sub(r"[\s·.，,_\-:：]+", "", str(query or "")).casefold()
    if not wanted:
        return []
    exact = [
        dict(item)
        for item in COS_LOOK_SETS
        if wanted in {
            re.sub(r"[\s·.，,_\-:：]+", "", str(item.get(key) or "")).casefold()
            for key in ("title", "id")
        }
    ]
    return exact or match_cos_look_sets(query)


def format_cos_look_prompt_page(page: int = 1) -> Tuple[str, Dict[str, Any]]:
    """Return one long COS prompt per page so it fits a chat message."""
    total = len(COS_LOOK_SETS)
    total_pages = max(1, total)
    current_page = min(total_pages, max(1, int(page or 1)))
    item = dict(COS_LOOK_SETS[current_page - 1]) if total else {}
    lines = [f"看看COS 提示词 第 {current_page}/{total_pages} 页（共 {total} 套）。"]
    if current_page < total_pages:
        lines.append(f"下一页：/看看COS 查看 {current_page + 1}")
    if current_page > 1:
        lines.append(f"上一页：/看看COS 查看 {current_page - 1}")
    return "\n".join(lines), item


def format_cos_look_list(page: int = 1, page_size: int = 20) -> str:
    """Format a bounded COS catalog page suitable for QQ text delivery."""
    safe_page_size = max(1, int(page_size or 20))
    random_pool = list(COS_LOOK_SETS)
    total = len(random_pool)
    total_pages = max(1, (total + safe_page_size - 1) // safe_page_size)
    current_page = min(total_pages, max(1, int(page or 1)))
    start = (current_page - 1) * safe_page_size
    items = random_pool[start : start + safe_page_size]
    lines = [
        f"看看COS 随机池（{total}套）：",
        f"第 {current_page}/{total_pages} 页，每页 {safe_page_size} 套。",
        "翻页：/看看COS 全部 页码",
        "",
    ]
    if total_pages > 1:
        if current_page < total_pages:
            lines.append(f"下一页：/看看COS 全部 {current_page + 1}")
        if current_page > 1:
            lines.append(f"上一页：/看看COS 全部 {current_page - 1}")
        lines.append("")
    lines.extend(
        f"{start + offset + 1}. {item.get('title') or '未命名套装'}"
        for offset, item in enumerate(items)
    )
    return "\n".join(lines)


def list_cos_look_sets(*, include_compatibility: bool = True) -> List[Dict[str, Any]]:
    _sync_loader_state()
    """Return validated copies for dashboard and quick-test pickers."""
    # Normalize series aliases once per snapshot, not twice per outfit.
    alias_index: Dict[str, str] = {}
    for series, aliases in COS_LOOK_SERIES_ALIASES.items():
        for alias in (series, *aliases):
            normalized = _compact_cos_match(alias, _COS_MATCH_SEPARATORS)
            if normalized:
                alias_index.setdefault(normalized, series)
    rows = []
    for item in COS_LOOK_SETS:
        look_id = str(item.get("id") or "").strip()
        title = str(item.get("title") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if not look_id or not title or not prompt:
            continue
        series = _cos_item_series(item, alias_index=alias_index)
        special = is_special_cos_look(item)
        mode = "special" if special else "random"
        rows.append({
            "id": look_id,
            "title": title,
            "prompt": prompt,
            "cos_type": str(item.get("cos_type") or series).strip(),
            "series": series,
            "series_aliases": list(COS_LOOK_SERIES_ALIASES.get(series, ())),
            "mode": mode,
            "compatibility": cos_look_compatibility(look_id) if include_compatibility else {
                "variation_enabled": not special, "mode": mode,
            },
        })
    return rows


COS_SELFIE_REQUEST_TERMS = tuple(COS_JSON_CAMERA_REQUEST_TERMS["selfie"])


def parse_requested_cos_camera(text: str) -> str:
    compact = re.sub(r"\s+", "", str(text or "")).lower()
    matches = []
    for kind in ("third", "first", "selfie"):
        for value in COS_JSON_CAMERA_REQUEST_TERMS[kind]:
            term = re.sub(r"\s+", "", value).lower()
            matches.extend(
                (match.start(), match.end(), kind, term)
                for match in re.finditer(re.escape(term), compact)
            )
    positive = [
        (kind, term) for start, end, kind, term in matches
        if not _is_negated_request(compact, start)
        and not any(a <= start and end <= b and b - a > end - start for a, b, _, _ in matches)
    ]
    # A named viewpoint is more precise than a generic "not a selfie" fallback.
    negative_aliases = {
        "不是自拍", "非自拍", "不要自拍", "notselfie", "不要对镜",
        "不拿手机", "不要拿手机", "不要手持手机",
    }
    explicit = [(kind, term) for kind, term in positive if term not in negative_aliases]
    candidates = explicit or positive
    return next((kind for kind in ("third", "first", "selfie") if any(k == kind for k, _ in candidates)), "")


def requests_phone_face_cover(text: str) -> bool:
    """Return whether an explicit request asks for a phone to cover the face."""
    compact = re.sub(r"\s+", "", str(text or "")).lower()
    phone_words = ("手机", "iphone", "phone")
    face_cover_words = (
        "遮脸", "遮住脸", "挡脸", "挡住脸", "遮面", "挡面",
        "遮住半张脸", "半张脸", "遮挡脸部", "遮住部分脸",
    )
    return any(_has_positive_request(compact, word) for word in phone_words) and any(
        _has_positive_request(compact, word) for word in face_cover_words
    )


def pick_cos_camera(
    *,
    extra_request: str = "",
    avoid: Iterable[str] = (),
    camera: str = "",
    pose_id: str = "",
    allowed_cameras: Iterable[str] = (),
) -> str:
    forced = str(camera or "").strip() or parse_requested_cos_camera(extra_request)
    if forced in {"selfie", "first", "third"}:
        return forced
    choices = ("third", "first", "selfie")
    allowed = _as_id_set(allowed_cameras)
    if allowed:
        choices = tuple(kind for kind in choices if kind in allowed)
    compatible = COS_POSE_CAMERA_COMPATIBILITY.get(pose_id)
    if compatible:
        choices = tuple(kind for kind in choices if kind in compatible)
    elif pose_id and pose_id not in COS_RANDOM_SELFIE_POSE_IDS:
        choices = tuple(kind for kind in choices if kind != "selfie")
    avoided = _as_id_set(avoid)
    available = tuple(kind for kind in choices if kind not in avoided)
    return random.choice(available or choices or ("third",))


def adapt_cos_outfit_for_camera(
    outfit: str,
    camera: str,
    *,
    preserve_mirror: bool = False,
) -> str:
    text = str(outfit or "")
    if camera not in {"first", "third"}:
        return text
    capture_phrase = "由摄影师拍摄" if camera == "third" else "由主观镜头记录"
    if not preserve_mirror:
        replacements = (
            ("对镜坐在木地板地毯上", "坐在木地板地毯上"),
            ("室内柔光对镜全身", "室内柔光半身"),
            ("室内素墙对镜全身", "室内素墙半身"),
            ("室内黑底柔光，单人侧身对镜", "室内黑底柔光，单人侧身半身"),
            ("对镜全身", "对镜半身"),
        )
        for old, new in replacements:
            text = text.replace(old, new)
    # Built-in looks predate the camera marker and some still contain
    # "自拍/镜前" wording.  Strip those capture semantics before the action
    # reaches the camera prompt builder; otherwise the two prompt families
    # compete and models may invent a phone or an extra arm.
    text = re.sub(
        r"在([^。；，,]{0,24})(?:全身)?镜(?:中|前)?自拍",
        f"在\\1环境中{capture_phrase}",
        text,
    )
    text = text.replace("不出现镜子中的倒影或额外人物", "背景保持干净，不出现额外人物")
    text = text.replace("近距离自拍", "近距离摄影")
    text = text.replace("自拍成片", "摄影成片")
    text = text.replace("自拍照片", "摄影照片")
    text = text.replace("自拍", "摄影")
    if not preserve_mirror:
        text = text.replace("镜子前", "室内环境")
        text = text.replace("全身镜前", "室内环境")
        text = text.replace("全身镜", "室内背景")
        text = text.replace("镜子", "室内背景")
        text = text.replace("镜前", "室内环境")
    # Preserve facing directions: matching inside 面对 or 背对 corrupts the
    # subject's orientation instead of removing mirror-capture wording.
    text = re.sub(r"(?<![面背])对镜头", "面向镜头", text)
    text = re.sub(r"(?<![面背])对镜(?!头)", "面向镜头", text)
    return text


def looks_like_cos_prompt(text: str) -> bool:
    """Detect a COS-pool/outfit prompt before generic selfie composition runs."""
    raw = str(text or "")
    supplement = re.search(r"\s*(?:用户补充要求优先|用户补充要求|用户指定内容)[:：]", raw)
    if supplement:
        raw = raw[:supplement.start()]
    upper = raw.upper()
    return bool(
        "【COS:" in upper
        or re.search(r"(?<![A-Z0-9])COS(?:PLAY)?(?![A-Z0-9])", upper)
        or any(marker in raw for marker in ("换装", "角色扮演"))
    )


def finalize_cos_prompt_for_request(
    text: str,
    *,
    appearance_type: str = "auto",
    has_refs: bool = False,
) -> str:
    """Apply shared exclusions once actual request references are known."""
    raw = str(text or "")
    if not looks_like_cos_prompt(raw):
        return raw
    special = "【cos_mode:special】" in raw.lower() or any(
        str(item.get("prompt") or "").strip() == raw.strip()
        for item in COS_SPECIAL_LOOK_SETS
    )
    kind = str(appearance_type or "auto").strip().lower()
    medium_specific = kind in ANIME_TYPE_ALIASES
    medium_specific = medium_specific or (kind in {"", "auto", "automatic", "自动"} and has_refs)
    if special and not medium_specific:
        return raw
    adapted = adapt_cos_prompt_for_appearance(
        raw,
        appearance_type,
        has_reference_image=has_refs,
    )
    return normalize_cos_prompt_negatives(
        adapted,
        appearance_type,
        preserve_reference_medium=has_refs,
    )


def _cos_preset_owns_staging(text: str) -> bool:
    # Studio imports the COS builder, so resolve its preset catalog at call time.
    from ..studio.studio import prompt_owns_staging

    return prompt_owns_staging(text)


def _build_cos_preset_staging_prompt(text: str) -> str:
    text = re.sub(r"【cam:(?:selfie|first|third)】", "", text, flags=re.I).strip()
    return (
        "【他拍 / 看看COS模式】"
        "场景、姿势、视角、景别和构图按本次明确选择的预设执行，"
        "优先于套装正文中残留的拍摄与动作描述；人物身份、发型、服装结构与配饰仍按参考图和当前套装执行。"
        + text
        + " 【cam:third】 【cos_staging:preset】"
    )


def build_cos_third_person_prompt(text: str) -> str:
    """Wrap a raw COS-pool prompt in the shared third-person camera contract."""
    raw = str(text or "").strip()
    if not looks_like_cos_prompt(raw):
        return raw
    if "【cos_staging:preset】" in raw:
        return raw
    if _cos_preset_owns_staging(raw):
        return _build_cos_preset_staging_prompt(adapt_cos_outfit_for_camera(raw, "third"))
    raw = raw.replace(_COS_LEGACY_LACE_EYE_COVER_PROMPT, COS_FULL_EYE_COVER_PROMPT)
    if "【cos_mode:special】" in raw.lower():
        if "【特殊 COS / 固定成片模式】" in raw:
            return raw
        tagged_id = re.search(r"【cos:([a-z0-9_]+)】", raw, flags=re.I)
        tagged_item = get_cos_look_by_id(tagged_id.group(1)) if tagged_id else {}
        if tagged_item and is_special_cos_look(tagged_item):
            return build_special_cos_look_action(tagged_item, has_refs=False)
        return raw
    exact_special = next(
        (
            item for item in COS_SPECIAL_LOOK_SETS
            if re.sub(r"\s+", " ", str(item.get("prompt") or "")).strip() == raw
        ),
        None,
    )
    if exact_special:
        return build_special_cos_look_action(exact_special, has_refs=False)
    if (
        "【他拍 / 看看COS模式】" in raw
        and "【cam:third】" in raw
        and re.search(r"【cos_lighting:[a-z0-9_]+】", raw)
        and re.search(r"【cos_framing:[a-z0-9_]+】", raw)
    ):
        return raw
    adapted = adapt_cos_outfit_for_camera(raw, "third")
    adapted = re.sub(r"【cam:(?:selfie|first|third)】", "", adapted, flags=re.I)
    variation = {}
    for tag_name, key in (
        ("cos_scene", "scene_id"),
        ("cos_pose", "pose_id"),
        ("cos_style", "style_id"),
        ("cos_lighting", "lighting_id"),
        ("cos_expression", "expression_id"),
        ("cos_makeup", "makeup_id"),
    ):
        match = re.search(rf"【{tag_name}:([a-z0-9_]+)】", raw, flags=re.I)
        if match:
            variation[key] = match.group(1)
    look_match = re.search(r"【cos:([a-z0-9_]+)】", raw, flags=re.I)
    has_shared_variation = bool(
        re.search(r"【cos_(?:pose|scene|style|lighting|expression|makeup|framing|view|composition):", raw, flags=re.I)
    )
    if not has_shared_variation:
        variation = pick_cos_variation(
            look_match.group(1) if look_match else "",
            extra_request=raw,
            camera="third",
        )
    eye_mode = cos_eye_mode(look_match.group(1)) if look_match else "unspecified"
    if look_match:
        adapted = normalize_cos_eye_contract(adapted, look_match.group(1))
    if eye_mode == "unspecified" and COS_FULL_EYE_COVER_PROMPT in adapted:
        eye_mode = "full_cover"
    if eye_mode != "unspecified":
        adapted = re.sub(r"【cos_eye:(?:full_cover|visible)】", "", adapted, flags=re.I).strip()
    safety_line = ""
    if look_match and has_shared_variation and variation.get("scene_id") and not _requests_explicit_soft_focus(adapted):
        safety_line = _cos_face_safety_prompt(
            look_match.group(1),
            str(variation.get("scene_id") or ""),
            str(variation.get("pose_id") or ""),
            "third",
            include_base="人物面部是画面最高优先级" not in adapted,
        )
        if safety_line in adapted:
            safety_line = ""
    lighting_line = ""
    if has_shared_variation and not variation.get("lighting_id"):
        lighting_id, lighting_prompt = _pick_scene_lighting(
            str(variation.get("scene_id") or ""),
            str(variation.get("pose_id") or ""),
            raw,
        )
        variation["lighting_id"] = lighting_id
        lighting_line = "本次场景光照：" + lighting_prompt
    framing = pick_cos_framing(
        cos_id=look_match.group(1) if look_match else "",
        extra_request=adapted,
        scene_id=str(variation.get("scene_id") or ""),
        pose_id=str(variation.get("pose_id") or ""),
        camera="third",
        eligible_pose_ids=(
            cos_look_compatibility(look_match.group(1))["recommended_pose_ids"]
            if look_match else COS_RANDOM_POSE_CLASSES
        ),
        framing_weights=(
            cos_look_compatibility(look_match.group(1))["recommended_framing_weights"]
            if look_match
            else cos_look_compatibility("")["recommended_framing_weights"]
        ),
    )
    adapted = framing.get("extra_request_text", adapted)
    framing_line = f"本次镜头构图：{framing['prompt']}；" if framing.get("prompt") else ""
    composition = framing.get("composition") or {}
    if composition.get("prompt"):
        framing_line += f"附加构图强化：{composition['prompt']}；"
    pose_id = str(variation.get("pose_id") or "")
    pose_definition = COS_RANDOM_POSE_CLASSES.get(pose_id) or {}
    if pose_id in COS_BODY_CURVE_POSE_IDS or pose_id == "back_to_camera":
        face_rule = "面部按已选姿势自然呈现，可只见侧脸或不露脸；不得为了露脸回头、扭颈或改变肩胯方向。"
    elif pose_definition.get("face_visibility") == "optional":
        face_rule = "面部可被手臂或发丝自然局部遮挡；不为露脸改变已选动作或头部方向。"
    else:
        face_rule = "保持自然进入画面的面部、发型、服装与配饰清晰；不强行转头露正脸。"
    shared_prompt = str(variation.get("prompt") or "").strip()
    shared_line = f"通用 COS 词库组合：{shared_prompt}" if shared_prompt else ""
    scene_id = str(variation.get("scene_id") or "")
    style_id = str(variation.get("style_id") or "")
    lighting_id = str(variation.get("lighting_id") or "")
    expression_id = str(variation.get("expression_id") or "")
    makeup_id = str(variation.get("makeup_id") or "")
    framing_id = str(framing.get("view_id") or "")
    composition_id = str((framing.get("composition") or {}).get("composition_id") or "")
    return (
        "【cos:web】 【cam:third】 【他拍 / 看看COS模式】"
        "COS 换装他拍：摄影师在画面外；"
        + framing_line
        + "画面只展示主角自身的两条手臂和两只手，手臂从肩部到手腕连接自然；"
        + "完整展示套装层次和腰线；"
        + face_rule
        + "发型、服装、姿势和表情按本次 COS 套装或用户要求执行；明确要求的歪头、仰头、低头、闭眼或夸张表情应保留，未指定时保持头部、视线和表情连贯。"
        + safety_line
        + lighting_line
        + shared_line
        + f" 用户补充要求：{adapted}。"
        + (f" 【cos_eye:{eye_mode}】" if eye_mode != "unspecified" else "")
        + (f" 【cos_pose:{pose_id}】" if pose_id in COS_RANDOM_POSE_CLASSES else "")
        + (f" 【cos_scene:{scene_id}】" if scene_id in COS_RANDOM_SCENE_CLASSES else "")
        + (f" 【cos_style:{style_id}】" if style_id in COS_JSON_STYLES else "")
        + (f" 【cos_lighting:{lighting_id}】" if lighting_id else "")
        + (f" 【cos_expression:{expression_id}】" if expression_id in COS_JSON_EXPRESSIONS else "")
        + (f" 【cos_makeup:{makeup_id}】" if makeup_id in COS_JSON_MAKEUPS else "")
        + (f" 【cos_framing:{framing_id}】" if framing_id in COS_FRAMING_CLASSES else "")
        + (
            f" 【cos_composition:{composition_id}】"
            if composition_id in COS_RANDOM_COMPOSITION_CLASSES else ""
        )
    )


def build_special_cos_look_action(
    chosen: Mapping[str, Any],
    *,
    has_refs: bool = False,
    appearance_type: str = "auto",
    extra_request: str = "",
) -> str:
    """Build a fixed COS action without injecting shared random staging."""
    item = dict(chosen or {})
    look_id = str(item.get("id") or "cos").strip()
    title = str(item.get("title") or "特殊 COS").strip()
    cos_type = str(item.get("cos_type") or "").strip()
    config = dict(COS_SPECIAL_LOOK_CONFIG.get(look_id) or {})
    if str(item.get("mode") or item.get("cos_mode") or "").strip().lower() in {
        "special", "fixed", "standalone"
    }:
        config = {**config, "mode": "special"}
    camera = str(
        item.get("special_camera")
        or item.get("fixed_camera")
        or config.get("camera")
        or "third"
    ).strip()
    if camera not in {"selfie", "first", "third"}:
        camera = "third"
    prompt = str(item.get("special_prompt") or item.get("prompt") or "").strip()
    if not prompt:
        return ""
    prompt = adapt_cos_prompt_for_appearance(
        prompt,
        appearance_type,
        has_reference_image=has_refs,
    )
    # Keep the adapted special prompt intact and append user changes separately.
    medium = {
        "third": "【他拍 / 看看COS模式】",
        "selfie": "【自拍 / 看看COS模式】",
        "first": "【第一视角 / 看看COS模式】",
    }[camera]
    source_prefix = f"《{cos_type}》" if cos_type else ""
    coherence_line = ""
    if "未明确的部分保持连贯，不额外改写。" not in prompt:
        coherence_line = "未明确的部分保持连贯，不额外改写。"
    extra = re.sub(r"\s+", " ", str(extra_request or "")).strip(" 。")
    supplement = f" 用户补充要求优先：{extra}。" if extra and extra not in prompt and extra not in title else ""
    action = (
        "【特殊 COS / 固定成片模式】"
        + medium
        + "本次特殊 COS 自带完整的服装、场景、影像风格、姿势和镜头构图规则；"
        "以下提示词必须作为一个整体执行，不从普通 COS 随机池追加或覆盖场景、风格、姿势、视角、景别和构图；"
        + coherence_line
        + f"本次套装：{source_prefix}{title}。"
        + prompt
        + "不要把本条改写成普通随机 COS。"
        + f" 【cos:{look_id}】 【cos_mode:special】 【cam:{camera}】"
        + supplement
    )
    return finalize_cos_prompt_for_request(
        action,
        appearance_type=appearance_type,
        has_refs=has_refs,
    )



def build_cos_look_action(
    extra_request: str = "",
    has_refs: bool = False,
    *,
    avoid_id: str = "",
    avoid_camera: Iterable[str] = (),
    avoid_pose: str = "",
    avoid_scene: str = "",
    avoid_framings: Iterable[str] = (),
    avoid_compositions: Iterable[str] = (),
    avoid_poses: Iterable[str] = (),
    avoid_scenes: Iterable[str] = (),
    avoid_cameras: Iterable[str] = (),

    camera: str = "",
    appearance_type: str = "auto",
    match_query: str = "",
    force_id: str = "",
    suppress_cos_pose: bool = False,
    picker: Optional[Callable[..., Mapping[str, Any]]] = None,
) -> str:
    """Build one matched or random COS action with a compatible camera."""
    choose = picker or pick_cos_look_set
    query = str(match_query).strip() if str(match_query).strip() else extra_request
    requested_camera = str(camera or "").strip() or parse_requested_cos_camera(extra_request)
    preset_staging = _cos_preset_owns_staging(extra_request)
    if preset_staging:
        requested_camera = "third"
    chosen = get_cos_look_by_id(force_id) if force_id else None
    if not chosen and requested_camera and choose is pick_cos_look_set:
        chosen = choose(avoid_id=avoid_id, query=query, exclude_special=True)
    elif not chosen:
        chosen = choose(avoid_id=avoid_id, query=query)
    if not chosen:
        # Keep the action contract intact when an explicit series has no
        # matching outfit; callers can surface the empty selection instead of
        # accidentally generating from the full catalog.
        return ""
    if is_special_cos_look(chosen):
        return build_special_cos_look_action(
            chosen,
            has_refs=has_refs,
            appearance_type=appearance_type,
            extra_request=extra_request,
        )
    title = str(chosen.get("title") or "随机COS")
    cos_type = str(chosen.get("cos_type") or "").strip()
    cos_id = str(chosen.get("id") or "cos")
    if preset_staging:
        outfit = adapt_cos_outfit_for_camera(str(chosen.get("prompt") or "").strip(), "third")
        outfit = normalize_cos_eye_contract(outfit, cos_id)
        outfit = adapt_cos_prompt_for_appearance(
            outfit,
            appearance_type,
            has_reference_image=has_refs,
        )
        outfit = normalize_cos_prompt_negatives(
            outfit, appearance_type=appearance_type, preserve_reference_medium=has_refs,
        )
        base = f"本次套装：《{cos_type}》{title}。{outfit} 用户补充要求优先：{extra_request}。"
        if has_refs:
            base = "用户提供的引用图片作为本次主角身份来源；" + base
        eye_mode = cos_eye_mode(cos_id)
        base += f" 【cos:{cos_id}】"
        if eye_mode != "unspecified":
            base += f" 【cos_eye:{eye_mode}】"
        return _build_cos_preset_staging_prompt(base)
    phone_face_cover = requests_phone_face_cover(extra_request)
    look_profile = cos_look_compatibility(cos_id)
    requested_pose = "user" if suppress_cos_pose else _requested_cos_pose(extra_request)
    requested_scene = _requested_cos_scene(extra_request)
    requested_orientation = _requested_cos_orientation(extra_request)
    script_staging = (
        (not preset_staging)
        and not requested_pose
        and not requested_scene
        and cos_script_owns_staging(extra_request)
    )
    if script_staging:
        requested_pose = "user"
        requested_scene = "user"
    framing_detection_text = _strip_parsed_cos_request_terms(
        extra_request,
        requested_pose=requested_pose,
        requested_scene=requested_scene,
        requested_orientation=requested_orientation,
    )
    has_explicit_framing = cos_prompt_has_framing(framing_detection_text)
    pose_avoidance = _as_id_set(avoid_poses)
    if phone_face_cover and not requested_pose:
        pose_avoidance.update(set(COS_RANDOM_POSE_CLASSES) - COS_RANDOM_SELFIE_POSE_IDS)
    mirror_selfie_requested = any(
        _has_positive_request(extra_request, term)
        for term in COS_JSON_CAMERA_REQUEST_TERMS["mirror_selfie"]
    )
    if requested_camera == "selfie" and mirror_selfie_requested:
        pose_avoidance.add("back_to_camera")
    camera_kind = pick_cos_camera(
        extra_request=extra_request,
        avoid=_as_id_set(avoid_cameras) | _as_id_set(avoid_camera),
        camera=requested_camera,
        pose_id=requested_pose,
        allowed_cameras=look_profile["recommended_view_ids"],
    )
    variation = pick_cos_variation(
        cos_id,
        avoid_pose=avoid_pose,
        avoid_scene=avoid_scene,
        avoid_framings=avoid_framings,
        avoid_poses=pose_avoidance,
        avoid_scenes=avoid_scenes,
        extra_request=extra_request,
        camera=requested_camera or camera_kind,
        use_combinations=True,
        suppress_pose=suppress_cos_pose,
        staging_owned=script_staging,
    )
    recline_handheld_fallback = bool(
        camera_kind == "selfie"
        and _requests_recline_handheld_selfie(extra_request)
        and variation.get("pose_id") not in COS_SOFT_SURFACE_RECLINE_POSE_IDS
        and (
            requested_pose in COS_SOFT_SURFACE_RECLINE_POSE_IDS
            or (
                variation.get("pose_id") == "user"
                and COS_SOFT_SURFACE_RECLINE_POSE_IDS.intersection(
                    COS_RANDOM_SCENE_CLASSES.get(variation.get("scene_id"), {}).get("pose_ids") or ()
                )
            )
        )
    )
    outfit = adapt_cos_outfit_for_camera(
        str(chosen.get("prompt") or "").strip(), camera_kind
    )
    outfit = normalize_cos_eye_contract(outfit, cos_id)
    outfit = adapt_cos_prompt_for_appearance(
        outfit,
        appearance_type,
        has_reference_image=has_refs,
    )
    outfit = normalize_cos_prompt_negatives(
        outfit,
        appearance_type=appearance_type,
        preserve_reference_medium=has_refs,
    )
    framing_choice = pick_cos_framing(
        outfit=outfit,
        extra_request=extra_request,
        avoid_framings=avoid_framings,
        avoid_compositions=avoid_compositions,
        pose_id=variation["pose_id"],
        scene_id=variation["scene_id"],
        camera=camera_kind,
        allowed_framings=look_profile["recommended_framing_ids"],
        framing_weights=look_profile["recommended_framing_weights"],
        cos_id=cos_id,
        eligible_pose_ids=look_profile["recommended_pose_ids"],
    )
    # A camera/pose pair can legitimately have only one compatible crop (for
    # example a selfie half-turn). When a caller is rotating a batch, retry
    # the random pose/scene before accepting a previously used framing. This
    # preserves the safety matrix without making rotation flaky.
    avoided_framing_ids = _as_id_set(avoid_framings)
    if (
        avoided_framing_ids
        and framing_choice.get("view_id") in avoided_framing_ids
        and not requested_pose
        and not requested_scene
        and not has_explicit_framing
    ):
        for _ in range(8):
            retry_variation = pick_cos_variation(
                cos_id,
                avoid_pose=avoid_pose,
                avoid_scene=avoid_scene,
                avoid_framings=avoid_framings,
                avoid_poses=pose_avoidance | {variation.get("pose_id", "")},
                avoid_scenes=_as_id_set(avoid_scenes) | {variation.get("scene_id", "")},
                extra_request=extra_request,
                camera=requested_camera or camera_kind,
                use_combinations=True,
                suppress_pose=suppress_cos_pose,
            )
            retry_framing = pick_cos_framing(
                outfit=outfit,
                extra_request=extra_request,
                avoid_framings=avoid_framings,
                avoid_compositions=avoid_compositions,
                pose_id=retry_variation.get("pose_id", ""),
                scene_id=retry_variation.get("scene_id", ""),
                camera=camera_kind,
                allowed_framings=look_profile["recommended_framing_ids"],
                framing_weights=look_profile["recommended_framing_weights"],
                cos_id=cos_id,
                eligible_pose_ids=look_profile["recommended_pose_ids"],
            )
            if retry_framing.get("view_id") not in avoided_framing_ids:
                variation = retry_variation
                framing_choice = retry_framing
                break
    outfit = framing_choice.get("outfit_text", outfit)
    extra_request = framing_choice.get("extra_request_text", extra_request)
    series_prefix = (
        f"《{cos_type}》"
        if cos_type in COS_LOOK_TYPE_ALIASES
        and f"《{cos_type}》" not in title
        and f"《{cos_type}》" not in outfit
        else ""
    )
    framing_line = f"本次镜头构图：{framing_choice['prompt']}；" if framing_choice.get("prompt") else ""
    composition = framing_choice.get("composition") or {}
    if composition.get("prompt"):
        framing_line += f"附加构图强化：{composition['prompt']}；"
    pose_id = variation["pose_id"]
    pose_allows_face_occlusion = _cos_pose_allows_face_shadow(pose_id)
    handheld_allowed = pose_id == "user" or pose_id in COS_RANDOM_SELFIE_POSE_IDS
    phone_face_cover = phone_face_cover and handheld_allowed
    if camera_kind == "third":
        hand_rule = (
            "不要对镜、不要镜子；画面只允许主角既有的一只手握持唯一一部普通手机，从脸侧或下方自然遮住半张脸；"
            "若该手原本做动作或持道具，手机替代它原本的动作或道具，原道具不入镜；"
            "另一只手保持原有动作或道具。人物恰好两条手臂、两只手和正常数量手指，禁止新增手、手臂、镜像手、第二部手机或第二台拍摄设备；"
            if phone_face_cover
            else (
                "主角双手严格保持已选动作，优先呈现姿势轮廓和服装结构；面部可被手臂或发丝自然局部遮挡，不为露脸改变手臂或头部方向；"
                "画面只展示主角自身的两条手臂和两只手，连接自然。"
                if pose_allows_face_occlusion
                and COS_RANDOM_POSE_CLASSES.get(pose_id, {}).get("orientation") != "back"
                else "双手按已选姿势自然摆放，人物恰好两条手臂和两只手，连接自然。"
            )
        )
        framing = (
            "【他拍 / 看看COS模式】"
            "展示 AI 现在的样子，但本次强制换装为指定 COS 套装。"
            + "别人视角的单人成品照："
            + framing_line
            + "画面只保留主角，拍摄者完全在画面外；不要拍到"
            + ("拍摄过程或其它拍摄设备；" if phone_face_cover else "拍摄设备或拍摄过程；")
            + hand_rule
        )
    elif camera_kind == "selfie":
        if phone_face_cover:
            hand_rule = (
                "可对镜取景；画面只允许主角既有的一只手握持唯一一部普通手机，从脸侧或下方自然遮住半张脸；"
                "若该手原本做动作或持道具，手机替代它原本的动作或道具，原道具不入镜；"
                "另一只手保持原有动作或道具。人物恰好两条手臂、两只手和正常数量手指，禁止新增手、手臂、镜像手、第二部手机或其它拍摄设备；"
            )
        elif pose_id in COS_RANDOM_HANDHELD_SELFIE_POSE_IDS:
            hand_rule = (
                "按本姿势进行对镜手持自拍：主角原有的一只手自然握持唯一一部手机，手机只遮住部分面部并保留眼睛或脸侧轮廓；"
                "另一只手保持已选姿势，手机和手指连接清楚；镜中只出现同一人物的一处倒影，不出现镜外身体、第二人物、额外肢体或第二部手机。"
            )
        elif recline_handheld_fallback:
            hand_rule = (
                "按明确要求的自拍方式，由主角原有的一只手自然持唯一一部普通手机，空闲手保持当前姿势；"
                "持机手替代原有同侧手部动作或道具，不额外增加持机手；"
                "手机和手指连接清楚，不遮挡服装主体；若为对镜自拍，镜面中只出现同一人物与手机，不重复出现镜外身体或第二人物；"
                "人物保持两条手臂和两只手，不添加额外肢体或第二部手机。"
            )
        elif not handheld_allowed:
            hand_rule = (
                "采用固定或定时自拍，拍摄设备完全在画面外；双手严格保持已选姿势和道具，不添加手持手机，也不强行遮脸。"
            )
        else:
            hand_rule = (
                ("按明确要求对镜取景，但" if mirror_selfie_requested else "采用固定或定时自拍，")
                + "拍摄设备完全在画面外；主角双手保持已选动作，未明确要求遮脸时不要用物件遮脸挡衣服。"
            )
        framing = (
            "【自拍 / 看看COS模式】"
            "展示 AI 现在的样子，但本次强制换装为指定 COS 套装。"
            "单人自拍成片："
            + framing_line
            + hand_rule
        )
    else:
        hand_rule = (
            "镜头位于观察者自然视线的位置；"
            "画面只出现主角一个人，主角自身两条手臂和两只手自然连接；"
            "不自动出现手持设备、镜面反射、拍摄者、记录设备、观察者身体、观察者手臂或第二人物；"
        )
        framing = (
            "【第一视角 / 看看COS模式】"
            "展示 AI 现在的样子，但本次强制换装为指定 COS 套装。"
            "第一视角主观单人成片："
            + framing_line
            + hand_rule
        )
    base = (
        framing
        + f"本次套装：{series_prefix}{title}。"
        + outfit
        + "还原套装写明的颜色、层次、配饰、鞋履和材质，未列出的部件不自行添加。"
    )
    if variation["prompt"]:
        base += adapt_cos_outfit_for_camera(
            variation["prompt"],
            camera_kind,
            preserve_mirror="mirror" in COS_RANDOM_SCENE_CLASSES.get(
                variation.get("scene_id"), {},
            ).get("tags", ()),
        )
    if has_refs:
        base = "用户提供的引用图片作为本次主角身份来源，服装、场景和构图按本次已锁定的 COS 规则执行；" + base
    base = adapt_cos_prompt_for_appearance(
        base,
        appearance_type,
        has_reference_image=has_refs,
    )
    base = normalize_cos_prompt_negatives(
        base,
        appearance_type=appearance_type,
        preserve_reference_medium=has_refs,
    )
    extra = _strip_parsed_cos_request_terms(
        re.sub(r"\s+", " ", str(extra_request or "")).strip(" 。"),
        requested_camera=requested_camera,
        requested_pose=requested_pose,
        requested_scene=str(variation.get("scene_id") or ""),
        requested_orientation=requested_orientation if requested_pose != "user" else "",
    )
    consumed_terms = {title}
    for catalog, selection_key in (
        (COS_JSON_EXPRESSIONS, "expression_id"),
        (COS_JSON_MAKEUPS, "makeup_id"),
    ):
        entry = catalog.get(variation.get(selection_key), {})
        consumed_terms.update(entry.get("aliases") or ())
        consumed_terms.add(str(entry.get("label") or entry.get("title") or ""))
    if framing_choice.get("randomized_from_options"):
        consumed_terms.update(str(framing_choice.get("prompt") or "").split("；"))
    # Drop whole parsed tokens only; preserve free-form refinements and negations.
    extra = re.sub(
        r"[^\s，,、；;]+",
        lambda match: "" if match.group() in consumed_terms else match.group(),
        extra,
    ).strip(" ，,、；;")
    if extra and extra not in base:
        base += f" 用户补充要求优先：{extra}。"
    if script_staging and cos_script_uses_duplicate_forms(extra_request):
        base += (
            " 用户补充要求里的残像、剪影、镜像、倒影、替身与阵列均按同一主角的多重形态、"
            "反射或投影处理，不算新增独立人物，主角身份保持不变。"
        )
    framing_id = str(framing_choice.get("view_id") or "")
    return (
        base
        + f" 【cos:{cos_id}】 【cam:{camera_kind}】"
        + (f" 【cos_eye:{cos_eye_mode(cos_id)}】" if cos_eye_mode(cos_id) != "unspecified" else "")
        + (f" 【cos_pose:{variation['pose_id']}】" if variation["pose_id"] and not suppress_cos_pose else "")
        + (f" 【cos_scene:{variation['scene_id']}】" if variation["scene_id"] else "")
        + (f" 【cos_style:{variation['style_id']}】" if variation.get("style_id") else "")
        + (f" 【cos_lighting:{variation['lighting_id']}】" if variation.get("lighting_id") else "")
        + (f" 【cos_expression:{variation['expression_id']}】" if variation.get("expression_id") else "")
        + (f" 【cos_makeup:{variation['makeup_id']}】" if variation.get("makeup_id") else "")
        + (f" 【cos_framing:{framing_id}】" if framing_id else "")
        + (f" 【cos_combo:{variation['combination_id']}】" if variation.get("combination_id") else "")
        + (f" 【cos_composition:{composition['composition_id']}】" if composition.get("composition_id") else "")
    )
