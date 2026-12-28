"""Adapt authored capture wording to the selected visual medium."""

from __future__ import annotations

import re

ANIME_STYLE_LABELS = {
    "anime": "动漫-偏柔光京阿尼",
    "anime_cel": "动漫-赛璐璐",
    "anime_retro_cel": "动漫-复古赛璐璐",
    "anime_clean_line": "动漫-现代清线",
    "anime_watercolor": "动漫-水彩淡彩",
    "anime_dreamy": "动漫-少女梦幻",
    "anime_manga_ink": "动漫-漫画墨线",
    "anime_painterly": "动漫-厚涂电影感",
    "anime_cool_translucent": "动漫-清冷通透",
    "anime_refined_cel": "动漫-精致赛璐璐",
    "anime_shinkai": "动漫-新海诚",
}
ANIME_APPEARANCE_TYPES = frozenset(ANIME_STYLE_LABELS)
ANIME_STYLE_ALIASES = {
    alias.lower(): kind
    for kind, label in ANIME_STYLE_LABELS.items()
    for alias in (kind, label, label.removeprefix("动漫-"))
}
ANIME_STYLE_ALIASES.update({
    "赛璐璐": "anime_cel",
    "复古赛璐璐": "anime_retro_cel",
    "现代清线": "anime_clean_line",
    "水彩淡彩": "anime_watercolor",
    "少女梦幻": "anime_dreamy",
    "漫画墨线": "anime_manga_ink",
    "厚涂电影感": "anime_painterly",
    "通透浅色调": "anime_cool_translucent",
    "清冷浅色调": "anime_cool_translucent",
    "冷白通透": "anime_cool_translucent",
    "通透赛璐璐": "anime_refined_cel",
    "细线赛璐璐": "anime_refined_cel",
    "新海誠": "anime_shinkai",
    "shinkai": "anime_shinkai",
})
ANIME_GENERAL_TYPE_ALIASES = {
    "cartoon": "anime", "2d": "anime", "动漫": "anime", "动画": "anime", "二次元": "anime",
}
ANIME_TYPE_ALIASES = frozenset({
    *ANIME_STYLE_ALIASES, *ANIME_GENERAL_TYPE_ALIASES,
})

ANIME_STYLE_PROMPTS_ZH = {
    "anime": (
        "2D 柔光京阿尼风格动漫插画"
    ),
    "anime_cel": (
        "纯正日系 2D 赛璐璐动漫插画，清晰线稿、干净平涂与分层色块阴影；"
        "复古动漫截图质感，色彩通透，光线方向遵循当前场景；"
        "不混入厚涂、3D 感、塑料光泽或真人摄影质感。"
    ),
    "anime_retro_cel": (
        "80 至 90 年代日本电视动画赛璐璐画风，稳定手绘线条、略受限但鲜明的配色、"
        "硬边两三层阴影与克制的胶片颗粒，呈现复古动画原画与胶片截图质感；"
        "保留当前场景、服装和人物细节，不加入现代数码光效或 3D 质感。"
    ),
    "anime_clean_line": (
        "现代日系清线动漫插画，线条清晰流畅、轮廓准确、色彩明快，使用简洁克制的阴影层次；"
        "人物五官、发丝和服装结构清楚，不混入复古胶片颗粒、厚涂或摄影质感。"
    ),
    "anime_watercolor": (
        "日系水彩淡彩动漫插画，透明水彩层染、轻柔色彩晕染与细腻纸面纹理；"
        "人物轮廓、五官、发丝和服装边缘保持清楚可辨，不让水彩扩散吞没关键细节。"
    ),
    "anime_dreamy": (
        "少女梦幻系日漫插画，纤细精致线条、轻盈粉彩配色、通透柔和的明暗与细腻浪漫气息；"
        "装饰与微光保持克制，人物五官、服装和场景仍清楚自然，不堆叠文字、符号或夸张光效。"
    ),
    "anime_manga_ink": (
        "日系漫画墨线插画，富有变化的清晰墨线、利落轮廓、适度网点明暗和鲜明黑白层次；"
        "保留自然的色彩与完整人物细节，不添加速度线、对话框、文字或水印。"
    ),
    "anime_painterly": (
        "电影感动漫厚涂插画，丰富但有序的笔触色层、细腻色彩过渡与统一的戏剧性场景光线；"
        "面部、发型、服装结构和关键轮廓保持清楚，不混入 3D 渲染或真人摄影。"
    ),
    "anime_cool_translucent": (
        "清冷通透的浅色调精致二次元插画，低饱和冷白与淡青配色，干净细线稿搭配柔和赛璐璐与轻透渐变，"
        "肤色通透带柔和高光，画面轻盈空灵、留白充足；保留五官、发丝与服装细节，"
        "不混入真人摄影、厚涂或复古胶片颗粒。"
    ),
    "anime_refined_cel": (
        "精致通透的日系赛璐璐动漫插画，干净纤细线稿、平涂色块配柔和分层阴影与清透高光，"
        "色彩明亮通透、边缘利落；保留五官、发丝与服装细节，"
        "不混入复古胶片颗粒、厚涂或真人摄影质感。"
    ),
    "anime_shinkai": (
        "新海诚电影感动漫插画，超写实通透天空与层叠积雨云、强烈体积光与镜头光晕、"
        "饱和蓝天与黄昏暖光、细腻湿润的空气感与强烈明暗对比，背景刻画精致、人物清秀；"
        "保留当前场景、服装与人物身份，不混入真人摄影或厚涂。"
    ),
}
ANIME_STYLE_PROMPTS_EN = {
    "anime": (
        "2D soft Kyoto Animation-like anime illustration"
    ),
    "anime_cel": (
        "Pure Japanese 2D cel-shaded anime illustration with crisp line art, clean flat colors, and discrete layered shadow shapes. "
        "Retro anime screenshot texture, clear colors, and lighting consistent with the selected scene. Do not mix in painterly rendering, "
        "3D rendering, plastic gloss, or live-action photography."
    ),
    "anime_retro_cel": (
        "80s-90s Japanese TV-anime cel style with steady hand-drawn contours, a slightly limited but vivid palette, "
        "hard-edged two- or three-tone shadows, and subtle film grain. Preserve the selected scene, outfit, and identity; "
        "avoid modern digital glow effects and 3D rendering."
    ),
    "anime_clean_line": (
        "Modern Japanese clean-line anime illustration with crisp flowing contours, precise shapes, clear vivid colors, "
        "and restrained simple shading. Keep facial, hair, and outfit details legible; avoid retro film grain, painterly rendering, and photography."
    ),
    "anime_watercolor": (
        "Japanese anime illustration in light transparent watercolor, with gentle color washes and fine paper texture. "
        "Keep character contours, facial features, hair, and clothing edges clearly readable; do not let washes obscure key details."
    ),
    "anime_dreamy": (
        "Dreamy shoujo anime illustration with delicate refined linework, airy pastel colors, luminous soft shading, "
        "and a romantic atmosphere. Keep ornaments and glints restrained and preserve clear natural faces, outfits, and scenery."
    ),
    "anime_manga_ink": (
        "Japanese manga-ink illustration with expressive clean ink contours, decisive silhouettes, controlled screentone shading, "
        "and strong tonal contrast. Retain natural color and complete character details; add no speed lines, speech bubbles, text, or watermark."
    ),
    "anime_painterly": (
        "Cinematic painterly anime illustration with rich but organized brushwork, nuanced color transitions, "
        "and unified dramatic scene lighting. Keep faces, hair, outfit structure, and key contours readable; avoid 3D rendering and photography."
    ),
    "anime_cool_translucent": (
        "Cool translucent light-toned refined anime illustration with a low-saturation palette of cold white and pale cyan, "
        "clean thin line art blended with soft cel shading and light airy gradients, luminous fair skin with gentle highlights, "
        "and an airy, spacious composition with ample negative space. Keep facial features, hair, and clothing legible; "
        "avoid live-action photography, painterly rendering, and retro film grain."
    ),
    "anime_refined_cel": (
        "Refined translucent Japanese cel-shaded anime illustration with clean thin line art, flat color blocks, "
        "soft layered shadows, and clear luminous highlights, bright translucent colors, and crisp edges. "
        "Keep facial, hair, and clothing details legible; avoid retro film grain, painterly rendering, and live-action photography."
    ),
    "anime_shinkai": (
        "Makoto Shinkai-style cinematic anime illustration with hyper-detailed luminous skies and towering cumulus clouds, "
        "strong volumetric light and lens flare, saturated blue skies and warm golden-hour glow, a delicate moist atmosphere, "
        "and high-contrast lighting. Keep the selected scene, outfit, and identity; avoid live-action photography and painterly rendering."
    ),
}
ANIME_STYLE_OPENING_EN = {
    "anime": "soft Kyoto Animation-like anime",
    "anime_cel": "Japanese 2D cel-shaded anime",
    "anime_retro_cel": "retro 80s-90s Japanese cel-anime",
    "anime_clean_line": "modern clean-line Japanese anime",
    "anime_watercolor": "light watercolor Japanese anime",
    "anime_dreamy": "dreamy shoujo anime",
    "anime_manga_ink": "Japanese manga-ink anime",
    "anime_painterly": "cinematic painterly anime",
    "anime_cool_translucent": "cool translucent light-toned anime",
    "anime_refined_cel": "refined translucent cel-shaded anime",
    "anime_shinkai": "Makoto Shinkai-style cinematic anime",
}
ANIME_STYLE_REQUEST_PATTERNS = {
    "anime_cel": (r"(?<!精致)(?<!通透)(?<!细线)赛璐璐(?:动漫|动画|风格|画风|插画)?", r"\bcel[- ]shad(?:ed|ing)(?:\s+anime)?\b"),
    "anime_retro_cel": (r"复古赛璐璐|复古(?:日漫|动画)(?:风格|画风)?", r"\bretro\s+(?:cel[- ]anime|anime)\b"),
    "anime_clean_line": (r"现代清线|清线(?:动漫|日漫|插画)?", r"\bclean[- ]line\s+(?:japanese\s+)?anime\b"),
    "anime_watercolor": (r"水彩淡彩|水彩(?:动漫|日漫|插画)?", r"\bwatercolou?r\s+(?:japanese\s+)?anime\b"),
    "anime_dreamy": (r"少女梦幻|梦幻系日漫", r"\b(?:dreamy\s+shoujo|shoujo\s+anime)\b"),
    "anime_manga_ink": (r"漫画墨线|墨线(?:漫画|动漫|插画)?", r"\b(?:manga[- ]ink|inked\s+manga)\b"),
    "anime_painterly": (r"厚涂电影感|动漫厚涂|电影感厚涂", r"\b(?:painterly\s+anime|cinematic\s+painterly)\b"),
    "anime_cool_translucent": (r"清冷通透|通透浅色调|清冷浅色调|冷白通透", r"\b(?:cool|translucent|airy)\s+(?:light[- ]toned\s+)?anime\b"),
    "anime_refined_cel": (r"精致赛璐璐|通透赛璐璐|细线赛璐璐", r"\brefined\s+(?:translucent\s+)?cel[- ]shad(?:ed|ing)(?:\s+anime)?\b"),
    "anime_shinkai": (r"新海诚|新海誠", r"\bmakoto\s+shinkai\b|\bshinkai\s+(?:style|anime)\b"),
}
ANIME_CEL_STYLE_ZH = ANIME_STYLE_PROMPTS_ZH["anime_cel"]
ANIME_CEL_STYLE_EN = ANIME_STYLE_PROMPTS_EN["anime_cel"]


def anime_style_prompt(appearance_type: str, language: str = "zh") -> str:
    prompts = ANIME_STYLE_PROMPTS_EN if language == "en" else ANIME_STYLE_PROMPTS_ZH
    kind = str(appearance_type or "").strip().lower()
    kind = ANIME_STYLE_ALIASES.get(kind, ANIME_GENERAL_TYPE_ALIASES.get(kind, kind))
    return prompts.get(kind, "")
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

_ANIME_STYLE_ADAPTATIONS = {
    "anime_cel": ("赛璐璐动漫插画", "分层色块明暗", "cel-shaded anime illustration", "cel-shaded skin tones"),
    "anime_retro_cel": ("复古赛璐璐动漫插画", "硬边色块明暗", "retro cel-anime illustration", "cel-shaded skin tones"),
    "anime_clean_line": ("现代清线动漫插画", "清晰简洁明暗", "modern clean-line anime illustration", "cleanly shaded skin tones"),
    "anime_watercolor": ("水彩淡彩动漫插画", "透明水彩层染", "light watercolor anime illustration", "watercolor-shaded skin tones"),
    "anime_dreamy": ("少女梦幻动漫插画", "柔和粉彩明暗", "dreamy shoujo anime illustration", "soft pastel skin tones"),
    "anime_manga_ink": ("漫画墨线动漫插画", "墨线网点明暗", "manga-ink anime illustration", "ink-and-screentone skin tones"),
    "anime_painterly": ("厚涂电影感动漫插画", "厚涂色彩明暗", "cinematic painterly anime illustration", "painterly skin tones"),
    "anime_cool_translucent": ("清冷通透动漫插画", "通透冷白明暗", "cool translucent anime illustration", "luminous cool skin tones"),
    "anime_refined_cel": ("精致赛璐璐动漫插画", "通透分层明暗", "refined cel-shaded anime illustration", "cel-shaded skin tones"),
    "anime_shinkai": ("新海诚电影感动漫插画", "通透体积光明暗", "Makoto Shinkai-style cinematic anime illustration", "cinematic luminous skin tones"),
}


def _style_replacements(appearance_type: str) -> tuple[tuple[str, str], ...]:
    if appearance_type == "anime":
        return _ANIME_REPLACEMENTS
    adaptation = _ANIME_STYLE_ADAPTATIONS.get(appearance_type)
    if not adaptation:
        return _ANIME_REPLACEMENTS
    zh, zh_shading, en, en_shading = adaptation
    return tuple(
        (
            pattern,
            replacement.replace("柔光动漫插画", zh)
            .replace("柔和明暗", zh_shading)
            .replace("soft anime illustration", en)
            .replace("softly shaded skin tones", en_shading),
        )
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
    kind = ANIME_STYLE_ALIASES.get(kind, ANIME_GENERAL_TYPE_ALIASES.get(kind, kind))
    if kind in ANIME_APPEARANCE_TYPES:
        replacements = _style_replacements(kind)
    elif kind in {"auto", "automatic", "自动", ""} and has_reference_image:
        replacements = _REFERENCE_REPLACEMENTS
    else:
        return raw

    result = raw
    for pattern, replacement in replacements:
        result = _replace_without_flipping_negatives(result, pattern, replacement)
    return result
