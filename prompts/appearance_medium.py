"""Adapt authored capture wording to the selected visual medium."""

from __future__ import annotations

import re

ANIME_APPEARANCE_TYPES = frozenset({"anime", "anime_cel"})
ANIME_TYPE_ALIASES = frozenset({
    *ANIME_APPEARANCE_TYPES, "cartoon", "2d", "动漫", "动画", "二次元",
    "动漫-偏柔光京阿尼", "动漫-赛璐璐", "赛璐璐",
})
ANIME_CEL_STYLE_ZH = (
    "纯正日系 2D 赛璐璐动漫插画，清晰线稿、干净平涂与分层色块阴影；"
    "复古动漫截图质感，色彩通透，光线方向遵循当前场景；"
    "不混入厚涂、3D 感、塑料光泽或真人摄影质感。"
)
ANIME_CEL_STYLE_EN = (
    "Pure Japanese 2D cel-shaded anime illustration with crisp line art, clean flat colors, "
    "and discrete layered shadow shapes. Retro anime screenshot texture, clear colors, "
    "and lighting consistent with the selected scene. Do not mix in painterly rendering, "
    "3D rendering, plastic gloss, or live-action photography."
)


_NEGATIVE_STYLE_CONTEXT = re.compile(
    r"(?:不要|不想要|避免|禁止|不得|不(?:生成|出现|添加|绘制|使用|是|想|需要)?|"
    r"别(?:用|画成|做成)?|do not|don't|(?<![A-Za-z])(?:not|avoid|never|no|without)\b)\s*",
    re.IGNORECASE,
)


def _replace_without_flipping_negatives(text: str, pattern: str, replacement: str) -> str:
    def replace(match: re.Match[str]) -> str:
        prefix = text[:match.start()]
        clause_start = max(prefix.rfind(mark) for mark in "。.!?；;\n") + 1
        if _NEGATIVE_STYLE_CONTEXT.search(prefix[clause_start:]):
            return match.group(0)
        return replacement

    return re.sub(pattern, replace, text, flags=re.IGNORECASE)


_ANIME_REPLACEMENTS = (
    (r"真人摄影效果而非动漫风格", "统一柔光动漫插画风格"),
    (r"手机直拍写实照片", "手机直拍构图与自然光影的动漫插画"),
    (r"写实手机直拍质感", "手机直拍构图与自然光感"),
    (r"照片级写实", "细腻柔光动漫插画"),
    (r"超写实", "细腻柔和"),
    (r"写实真人摄影(?:质感|画风|风格|效果)?", "柔光动漫插画"),
    (r"真人摄影(?:质感|画风|风格|效果)", "动漫插画的自然光影表现"),
    (r"写实摄影(?:质感|画风|风格|效果)?", "动漫插画的自然光影表现"),
    (r"真实摄影(?:质感|画风|风格|效果)", "动漫插画的自然光影表现"),
    (r"写实照片(?:质感|风格|效果)?", "细腻的动漫插画"),
    (r"照片级", "细腻柔和的"),
    (r"照片质感", "快照的光线、色彩与轻微颗粒效果"),
    (r"生活照片", "生活快照画面"),
    (r"自然手机照片", "自然手机快照画面"),
    (r"写真成像", "数码快照的光线与色彩效果"),
    (r"写真质感", "柔和光影质感"),
    (r"写实氛围感", "自然光影氛围"),
    (r"写实室内光感", "自然柔和的室内光感"),
    (
        r"真人皮肤纹理|真实皮肤纹理|真人皮肤质感|真实皮肤质感|自然皮肤纹理",
        "以柔和明暗表现自然肤色",
    ),
    (r"自然肤质", "自然的肤色明暗层次"),
    (r"皮肤质感自然", "以柔和明暗表现自然肤色"),
    (r"real skin texture|photorealistic skin texture", "softly shaded skin tones"),
    (r"photographic realism|photographic quality", "coherent illustrated lighting and color"),
    (r"live-action photograph|live-action photography", "soft anime illustration"),
    (r"realistic photography|realistic photograph|realistic photo", "anime illustration with natural lighting"),
    (r"photorealistic|photo-realistic", "soft anime illustration style"),
)

_REFERENCE_REPLACEMENTS = (
    (r"真人摄影效果而非动漫风格", "影像媒介遵循主形象参考图"),
    (r"手机直拍写实照片", "手机直拍构图与自然光影，影像媒介遵循主形象参考图"),
    (r"写实手机直拍质感", "手机直拍构图与自然光感"),
    (r"照片级写实|超写实", "自然细腻的画面质感"),
    (r"写实真人摄影|真人摄影(?:质感|画风|风格|效果)", "主形象参考图的视觉媒介"),
    (r"写实摄影(?:质感|画风|风格|效果)?|真实摄影(?:质感|画风|风格|效果)", "自然光影与色彩效果"),
    (r"写实照片(?:质感|风格|效果)?|照片级", "自然细腻的画面"),
    (r"照片质感", "快照的光线、色彩与轻微颗粒效果"),
    (r"生活照片", "生活快照画面"),
    (r"自然手机照片", "自然手机快照画面"),
    (r"写真成像", "数码快照的光线与色彩效果"),
    (r"写真质感", "柔和光影质感"),
    (r"写实氛围感|写实室内光感", "自然光影氛围"),
    (
        r"真人皮肤纹理|真实皮肤纹理|真人皮肤质感|真实皮肤质感|自然皮肤纹理",
        "皮肤纹理遵循主形象参考图的视觉媒介",
    ),
    (r"自然肤质|皮肤质感自然", "自然的肤色与纹理表现遵循主形象参考图"),
    (r"real skin texture|photorealistic skin texture", "skin texture consistent with the reference medium"),
    (r"photographic realism|photographic quality", "capture lighting and color cues"),
    (r"live-action photograph|live-action photography", "the visual medium of the primary reference"),
    (
        r"photorealistic|photo-realistic|realistic photography|realistic photograph|realistic photo",
        "natural lighting and color cues rendered in the reference medium",
    ),
)

_CEL_REPLACEMENTS = tuple(
    (pattern, replacement.replace("柔光动漫插画", "赛璐璐动漫插画")
     .replace("柔和明暗", "分层色块明暗")
     .replace("soft anime illustration", "cel-shaded anime illustration")
     .replace("softly shaded skin tones", "cel-shaded skin tones"))
    for pattern, replacement in _ANIME_REPLACEMENTS
)


def adapt_authored_prompt_for_medium(
    text: str,
    appearance_type: str = "auto",
    *,
    has_reference_image: bool = False,
) -> str:
    """Keep camera and lighting cues while removing authored medium conflicts."""
    raw = str(text or "")
    kind = str(appearance_type or "auto").strip().lower()
    if kind in {"anime_cel", "动漫-赛璐璐", "赛璐璐"}:
        replacements = _CEL_REPLACEMENTS
    elif kind in ANIME_TYPE_ALIASES:
        replacements = _ANIME_REPLACEMENTS
    elif kind in {"auto", "automatic", "自动", ""} and has_reference_image:
        replacements = _REFERENCE_REPLACEMENTS
    else:
        return raw

    result = raw
    for pattern, replacement in replacements:
        result = _replace_without_flipping_negatives(result, pattern, replacement)
    return result
