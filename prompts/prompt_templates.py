"""Central prompt templates shared by image-generation paths."""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..cos.leg_focus import (
    LEGFOCUS_POOL_REFERENCE_PROMPTS,
    LEGFOCUS_REFERENCE_RULES,
    ensure_leg_focus_action,
    get_leg_focus_outfit,
    has_leg_face_context,
    has_leg_focus_contract,
    is_leg_calf_crop_action,
    leg_focus_appearance_prompt,
)
from ..cos.cos_looks import finalize_cos_prompt_for_request
from .appearance_medium import (
    ANIME_APPEARANCE_TYPES, ANIME_GENERAL_TYPE_ALIASES, ANIME_STYLE_ALIASES,
    ANIME_STYLE_OPENING_EN, ANIME_STYLE_PROMPTS_ZH,
    ANIME_STYLE_REQUEST_PATTERNS, anime_style_prompt, adapt_authored_prompt_for_medium,
)
from .group_prompt_pool import (
    group_outfit_prompt, group_scene_prompt, has_group_composition_contract, strip_group_outfit_contract,
)
from .group_identity import (
    build_group_companion_identity_prompt,
    build_group_reference_mapping,
    build_real_identity_reference_prompt,
)
from .body_identity import build_body_identity_prompt


COS_IDENTITY_CONTRACT_ZH = (
    "以身份参考图为本人身份来源：保留本人脸型轮廓、五官比例、眼睛与嘴唇轮廓、性别、年龄感和肤色。\n"
    "COS 只改变服装、配饰、角色假发/发型和妆容，不把角色原画的脸当作新身份。\n"
    "除非用户明确要求，不固定角色瞳色、脸型或五官比例。"
)

COS_COVERED_EYES_IDENTITY_CONTRACT_ZH = (
    "以身份参考图为本人身份来源：保留本人脸型轮廓、鼻唇轮廓、性别、年龄感和肤色；"
    "眼睛服从本次套装的眼罩遮挡规则，不要求复现参考图中可见的双眼。\n"
    "COS 只改变服装、配饰、角色假发/发型和妆容，不把角色原画的脸当作新身份。\n"
    "除非用户明确要求，不固定角色瞳色、脸型或五官比例。"
)

COS_HAIR_OVERRIDE_CONTRACT_ZH = (
    "COS 发型和配色以套装写明的细节为准，覆盖身份参考图原发；佩戴假发时原发完整收在假发内，不混入原色刘海或鬓发。"
    "挑染、拼色和渐变仅用于套装注明的发束或区域；套装未指定的发型、底色沿用身份参考图。"
)

COS_IDENTITY_CONTRACT_EN = (
    "Use the identity reference image as the same person's identity anchor: preserve the person's face outline, "
    "facial feature proportions, eye and lip contours, gender, apparent age, and skin tone.\n"
    "COS changes only clothing, accessories, the character wig or hairstyle, and makeup; do not replace the person "
    "with the face of the original character.\n"
    "Unless the user explicitly requests it, do not lock the character's eye color, face shape, or facial feature proportions."
)

COS_COVERED_EYES_IDENTITY_CONTRACT_EN = (
    "Use the identity reference image as the same person's identity anchor: preserve the person's face outline, "
    "nose and lip contours, gender, apparent age, and skin tone; the eyes follow the costume's blindfold rule "
    "and do not need to remain visibly reproduced from the reference.\n"
    "COS changes only clothing, accessories, the character wig or hairstyle, and makeup; do not replace the person "
    "with the face of the original character.\n"
    "Unless the user explicitly requests it, do not lock the character's eye color, face shape, or facial feature proportions."
)

COS_HAIR_OVERRIDE_CONTRACT_EN = (
    "Use the hairstyle and color details written in the costume instead of the identity reference's hair. "
    "Tuck reference hair completely inside a specified wig without mixing in its original bangs or side locks. "
    "Apply highlights, color blocking, and gradients only to the listed strands or regions; "
    "retain the identity reference's hairstyle or base color where the costume does not specify one."
)


APPEARANCE_OUTPUT_PROMPTS_ZH = {
    "real": "最终画面统一为写实真人照片；如提示词提到动漫或游戏角色，只保留其服装、配色和造型，不生成插画或混合画风。",
    "anime": "最终画面统一为 2D 柔光京阿尼风格动漫插画；自拍、手机、照片、摄影和 COS 仅控制构图与内容，不生成真人摄影或混合画风。",
    "anime_cel": "最终画面统一为" + ANIME_STYLE_PROMPTS_ZH["anime_cel"] + "自拍、手机、照片、摄影和 COS 仅控制构图与内容。",
    **{
        kind: f"最终画面统一为{prompt} 自拍、手机、照片、摄影和 COS 仅控制构图与内容，不混合真人摄影或其他画风。"
        for kind, prompt in ANIME_STYLE_PROMPTS_ZH.items()
        if kind not in {"anime", "anime_cel"}
    },
}


FACE_COVER_PROMPTS = {
    "real_emoji": {
        "zh": (
            "编辑这张照片，保持人物的发型、服装、身体、姿势、背景、光线和构图不变。"
            "用🥵表情，在人物面部叠加一枚不透明的平面表情贴纸，大小刚好完整遮住脸部。"
            "每张照片只使用一枚贴纸，呈现照片后期添加的效果，人物与场景保持真人摄影质感。"
        ),
        "en": (
            "Edit this photo, keeping the person's hairstyle, clothing, body, pose, background, lighting, and composition unchanged. "
            "Overlay one opaque, flat 🥵 emoji sticker on the person's face, sized to fully cover the face. "
            "Use only one sticker per photo, with the appearance of a post-capture photo overlay; "
            "the person and scene retain live-action photographic realism."
        ),
    },
    "real_white_circle": {
        "zh": (
            "编辑这张照片，在人物面部叠加一个纯白色、不透明的实心圆块，大小刚好完整遮住整张脸。"
            "圆块呈现照片后期添加的平面遮挡效果，边缘干净，没有文字、图案或立体阴影。"
            "保持人物原有的发型、服装、身体、姿势，以及背景、光线和构图不变，"
            "其余区域保留原有清晰度和真人摄影质感。"
        ),
        "en": (
            "Edit this photo by overlaying one pure white, opaque, solid circle on the person's face, sized to fully cover the entire face. "
            "The circle is a flat post-capture photo overlay with clean edges, no text, patterns, or three-dimensional shadows. "
            "Keep the person's original hairstyle, clothing, body, and pose, as well as the background, lighting, and composition unchanged. "
            "The remaining areas retain their original clarity and live-action photographic realism."
        ),
    },
}


@dataclass(frozen=True)
class BilingualPrompt:
    builtin_zh: str
    builtin_en: str
    user_text: str = ""

    def render_zh(self) -> str:
        return _join(self.builtin_zh, f"用户要求：{self.user_text}" if self.user_text else "")

    def render_en(self, translated_user_text: str = "") -> str:
        user = str(translated_user_text or "").strip()
        return _join(self.builtin_en, f"User request: {user}" if user else "")


def _join(*parts: str) -> str:
    return "\n".join(str(part).strip() for part in parts if str(part).strip())


_VIEWPOINT_CHANGE_RE = re.compile(
    r"正面(?:机位|拍摄|构图|视角|半身|人像|镜头|图)|正对镜头|正脸(?:视角|镜头|近景|半身|朝向|照片|转)|"
    r"(?:正面|正脸)(?:转|改|变)(?:为|成)?侧(?:面|脸)|侧(?:面|脸)(?:转|改|变)(?:为|成)?正(?:面|脸)|"
    r"三分之四侧(?:前方|身|面)?|侧脸(?:视角|特写|近景|人像|朝向)?|侧身(?:回看|拍摄|机位|构图|人像)|"
    r"侧前方(?:机位|拍摄|人像|构图)?|侧后方(?:机位|拍摄|视角|构图)?|从侧面拍(?:摄)?|"
    r"侧面(?:机位|拍摄|视角|镜头|近景|人像|构图|照片|图|转|改|变)|侧拍|背影|背面(?:视角|机位|拍摄|构图)|"
    r"从后方|后方(?:机位|视角)|俯拍|俯视|仰拍|仰视|高机位|低机位|顶视|鸟瞰|过肩|上方机位|"
    r"低角度|高角度|换(?:个|一个)?角度|改变视角|变换视角|切换视角|"
    r"face[- ]?on|front[- ]view|profile|side[- ](?:view|angle)|three[- ]quarter(?:[- ](?:view|angle))?|"
    r"rear[- ]view|from[- ]behind|from (?:the )?(?:side|rear|above|below)|top[- ]down|overhead|bird['’]?s[- ]eye|high[- ]angle|low[- ]angle|"
    r"change (?:the )?(?:camera )?angle|different angle|change viewpoint",
    re.I,
)
_VIEWPOINT_NEGATION_RE = re.compile(
    r"(?:不要|别|避免|禁止|不得|不需要|不想|"
    r"do not|don't|avoid|never|no)\s*(?:过度|刻意|强行|use|render|make|show)?"
    r"\s*(?:从|向|用|采用|使用|生成|拍成|画成|use|render|make|show|镜头|机位|视角|角度)?"
    r"\s*(?:a|the)?"
    r"\s*(?:过度|刻意|强行)?\s*$",
    re.I,
)


def has_viewpoint_change_request(text: str) -> bool:
    """Detect a concrete requested or selected camera view, not clothing details."""
    value = str(text or "")
    for match in _VIEWPOINT_CHANGE_RE.finditer(value):
        clause_start = max(value.rfind(mark, 0, match.start()) for mark in "，,。；;\n") + 1
        prefix = value[clause_start : match.start()]
        if not _VIEWPOINT_NEGATION_RE.search(prefix):
            return True
    return False


def resolve_appearance_type(appearance_type: str, user_text: str = "") -> str:
    """Let an explicit per-request medium override the saved appearance setting."""
    configured = str(appearance_type or "auto").strip().lower()
    configured = ANIME_STYLE_ALIASES.get(
        configured, ANIME_GENERAL_TYPE_ALIASES.get(configured, configured),
    )
    configured = {
        "realistic": "real",
        "photo": "real",
        "photographic": "real",
        "真人": "real",
        "写实": "real",
        "真人-emoji": "real_emoji",
        "真人emoji": "real_emoji",
        "emoji遮脸": "real_emoji",
        "真人-白色圆块": "real_white_circle",
        "真人白色圆块": "real_white_circle",
        "白色圆块": "real_white_circle",
        # Preserve face covering when loading the retired mosaic setting.
        "real_mosaic": "real_white_circle",
        "真人-马赛克遮脸": "real_white_circle",
        "真人马赛克遮脸": "real_white_circle",
        "马赛克遮脸": "real_white_circle",
    }.get(configured, configured)
    if configured not in {"auto", "real", "real_emoji", "real_white_circle", *ANIME_APPEARANCE_TYPES}:
        configured = "auto"

    text = str(user_text or "")
    explicit_patterns = {
        "real": (
            r"真人(?:风格|照片|摄影|版|形象)|写实(?:风格|照片|摄影)|真实照片|照片写实|实拍",
            r"(?:像|如同)(?:真实的?)?真人(?:一样|一般|似的)?|"
            r"(?:跟|和)(?:真实的?)?真人(?:一样|一般|似的)|"
            r"(?:拍成|生成|改成|采用|使用)(?:真人|写实)(?=$|[，,。；;\s])|"
            r"(?:^|[，,。；;])\s*(?:真人|写实)\s*(?=$|[，,。；;])",
            r"\b(?:photorealistic|realistic\s+(?:photo|photography|image)|real[- ]life\s+photo)\b",
            r"\b(?:look\s+like\s+(?:a\s+)?real\s+person|real\s+person\s+photo)\b",
        ),
        "anime": (
            r"动漫(?:风格|插画|画风|版|形象)|二次元(?:风格|插画|画风|版|形象)|"
            r"动画(?:风格|插画|画风)|漫画风格|插画风格",
            r"\b(?:anime\s+(?:style|illustration|art|look)|2d\s+anime|cartoon\s+illustration)\b",
        ),
    }
    negation = re.compile(
        r"(?:不要|不想(?:要)?|避免|禁止|拒绝|不(?:使用|需要|生成|绘制|画成|做成|采用|是)?|别(?:用|画成|做成)?)"
        r"(?:生成|绘制|画成|做成|采用|使用)?\s*$|"
        r"\b(?:do\s+not|don't|not|no|avoid|never)\s*(?:use|render|make)?\s*$",
        re.I,
    )
    matches = []
    style_mentions: list[tuple[int, int, str]] = []
    for style_kind, patterns in ANIME_STYLE_REQUEST_PATTERNS.items():
        for pattern in patterns:
            style_mentions.extend(
                (match.start(), match.end(), style_kind)
                for match in re.finditer(pattern, text, re.I)
            )
    style_mentions = [
        mention for mention in style_mentions
        if not any(
            other[0] <= mention[0] and mention[1] <= other[1]
            and other[2] != mention[2]
            for other in style_mentions
        )
    ]
    opposite = {"real": "anime", "anime": "real"}
    opposite.update({kind: "anime" for kind in ANIME_APPEARANCE_TYPES if kind != "anime"})
    for start, end, kind in style_mentions:
        prefix = text[max(0, start - 32):start]
        resolved_kind = opposite[kind] if negation.search(prefix) else kind
        matches.append((start, resolved_kind))
    for kind, patterns in explicit_patterns.items():
        for pattern in patterns:
            for match in re.finditer(pattern, text, re.I):
                prefix = text[max(0, match.start() - 32) : match.start()]
                if kind == "anime" and any(
                    start <= match.start() and match.start() - end <= 40
                    and not re.search(r"[，,。；;.!?\n]", text[end:match.start()])
                    for start, end, _style_kind in style_mentions
                ):
                    continue
                if kind == "anime" and re.search(
                    r"(?:赛璐璐(?:动漫|动画)?(?:风格|画风|插画)?|cel[- ]shad(?:ed|ing)(?:\s+anime)?)\s*(?:的)?$",
                    prefix,
                    re.I,
                ):
                    continue
                resolved_kind = (
                    opposite[kind]
                    if negation.search(prefix)
                    else configured if kind == "anime" and configured == "anime_cel"
                    else kind
                )
                matches.append((match.start(), resolved_kind))
    for match in re.finditer(r"(?:偏)?柔光京阿尼|Kyoto\s+Animation", text, re.I):
        prefix = text[max(0, match.start() - 32):match.start()]
        if not negation.search(prefix):
            matches.append((match.start(), "anime"))
    cover_matches = []
    cover_negation = re.compile(
        r"(?:取消|去掉|移除|不用|不加|不需要)\s*$|\b(?:without|remove)\s+(?:the\s+)?$", re.I,
    )
    for kind, pattern in (
        ("real_emoji", r"真人[-\s]*emoji|emoji\s*遮脸|\breal_emoji\b|\bemoji\s+face\s+(?:cover|sticker)\b"),
        ("real_white_circle", r"(?:真人[-\s]*)?白色圆块|\breal_white_circle\b|\bwhite\s+circle\s+face\s+cover\b"),
    ):
        for match in re.finditer(pattern, text, re.I):
            prefix = text[max(0, match.start() - 32) : match.start()]
            removal = cover_negation.search(prefix)
            if removal and negation.search(prefix[:removal.start()]):
                continue
            enabled = not (negation.search(prefix) or removal)
            cover_matches.append((match.start(), kind if enabled else "real"))
            if enabled:
                matches.append((match.start(), "real"))
    for match in re.finditer(
        r"(?:取消|去掉|移除|不用|不加|不要|不需要)\s*(?:遮脸|面部遮挡|emoji(?:遮脸|贴纸)?|白色圆块)|"
        r"\b(?:without|remove|no)\s+(?:the\s+)?(?:face\s+cover|emoji(?:\s+sticker)?|white\s+circle)\b",
        text, re.I,
    ):
        if not negation.search(text[max(0, match.start() - 32) : match.start()]):
            cover_matches.append((match.start(), "real"))
    if matches:
        resolved = max(matches)[1]
    else:
        resolved = configured
    # A named medium takes priority over a request for more convincing detail.
    realism_requests = re.compile(
        r"(?:更|更加|再)(?:真实|写实)(?:一点|一些|点|些)?|"
        r"(?:真实|写实)(?:一点|一些|点|些)|"
        r"(?:增强|提高|提升|增加)(?:照片的?)?真实感|"
        r"\bmore\s+(?:realistic|lifelike|photo[- ]?realistic)\b",
        re.I,
    )
    if not matches:
        for match in realism_requests.finditer(text):
            if not negation.search(text[max(0, match.start() - 32) : match.start()]):
                resolved = "real"
                break
    if resolved == "real" or resolved in FACE_COVER_PROMPTS:
        if cover_matches:
            return max(cover_matches)[1]
        return configured if configured in FACE_COVER_PROMPTS else "real"
    return resolved


def face_cover_prompt(
    appearance_type: str, *, language: str = "zh", existing_text: str = "",
) -> str:
    """Keep the optional face finish separate from medium and capture contracts."""
    kind = resolve_appearance_type(appearance_type)
    if kind not in FACE_COVER_PROMPTS:
        return ""
    language = "en" if language == "en" else "zh"
    effect = FACE_COVER_PROMPTS[kind][language]
    if language == "en":
        prompt = (
            "Face covering after composing the photo according to this request: " + effect
            + " Apply only to the AI main subject, not companions. If the face is out of frame or already fully hidden, add no overlay. "
            "Keep the selected pose and crop; face-detail requirements do not reveal features behind the overlay."
        )
    else:
        prompt = (
            "按本次要求完成人物造型与构图后，再应用面部遮挡：" + effect
            + "仅处理 AI 主角，不处理同伴；脸未入画或已完全被遮挡时不添加遮挡物。"
            "保持选定的姿势和裁切，五官细节要求不覆盖面部遮挡效果。"
        )
    existing = re.sub(r"\s+", " ", str(existing_text or ""))
    return "" if re.sub(r"\s+", " ", prompt) in existing else prompt


def photographic_realism_prompt(
    appearance_type: str,
    *,
    language: str = "zh",
    has_reference_image: bool = False,
    existing_text: str = "",
) -> str:
    """Apply one shared photographic finish without changing shot or medium."""
    kind = resolve_appearance_type(appearance_type)
    if kind in ANIME_APPEARANCE_TYPES:
        return ""
    existing = re.sub(r"\s+", " ", str(existing_text or ""))
    if language == "en":
        scope = (
            "Apply the following photographic realism rules only when the primary identity reference or character settings use live-action photography. "
            "Anime and illustration retain their medium without photorealistic skin texture."
            if kind == "auto" else "Photographic realism: render a natural live-action photograph."
        )
        reference = (
            "Use the identity reference for the same person's identity and natural proportions. Do not automatically copy its room, background objects, lighting, beauty filter, or retouching; "
            "follow an explicit request to reuse its scene, lighting, or composition."
            if has_reference_image else ""
        )
        capture = (
            "Use the everyday capture quality of an ordinary phone or camera, following the selected camera, pose, framing, scene, and light; an explicitly requested photographic style takes priority. "
        )
        face = ""
        detail = (
            "Retain subtle skin texture and local skin-tone variation visible at this distance, with natural folds, slight deformation, and contact shadows where joints bend or weight is supported. "
        )
        material = "Fabric detail follows its thickness, tension, and distance."
        exposure = "Exposure, white balance, reflections, and depth of field belong to one capture."
        artifacts = "Avoid waxy highlights, excessive blur, or over-sharpened fabric by default; do not manufacture pores or noise."
        skin_default = "Avoid uniform skin smoothing by default."
        if kind == "real" or kind in FACE_COVER_PROMPTS:
            capture += (
                "Follow explicit retouching requests. Render only parts naturally within the selected framing; do not widen the crop to show a face, texture, or environment."
            )
            face = (
                "The face follows the selected pose, expression, and occlusion: only naturally visible eye areas, nose wings, and lips have local contours and light variation; "
                "do not invent occluded or out-of-frame features. Preserve the person's facial feature proportions without enlarging eyes, sharpening the chin, or applying a standardized retouched face by default. "
                "Keep the selected makeup, wig, and accessories, with makeup sitting on skin; reference beautification is not an identity feature that must be copied."
            )
            detail = (
                "Retain subtle skin texture, local skin-tone variation, and light variation visible at this distance instead of giving every body part the same evenly bright surface. "
                "Use natural folds, slight deformation, and contact shadows where joints bend, weight is supported, or clothing touches skin."
            )
            material = (
                "Treat only existing hair strands and materials naturally in frame: strands follow the selected hairstyle with mutual occlusion and position-dependent gloss. "
                "Fabric patterns follow thickness, tension, curved surfaces, folds, and distance; existing leather and metal retain their distinct thickness and highlights. "
                "Do not sharpen every surface into the same crisp texture layer or invent materials or wear."
            )
            exposure = (
                "The subject and background share one capture's exposure, white balance, reflections, and depth of field. "
                "Blend the subject's shadowed areas with the existing environment, keeping plausible occlusion and limited dark areas instead of uniformly bright beauty lighting by default."
            )
            artifacts = (
                "Avoid waxy highlights, excessive blur, or over-sharpened fabric by default; do not manufacture pores, wrinkles, blemishes, sweat, or noise."
            )
    else:
        scope = (
            "自动媒介下，以下真人摄影质感规则仅在主形象参考图或角色设定为真人摄影时生效；动漫和插画保持原媒介，不套用真人皮肤纹理。"
            if kind == "auto" else "真人摄影质感：生成自然的真人照片。"
        )
        reference = (
            "身份参考图用于保持同一人的身份特征与自然体态，不自动沿用其中的房间、背景物件、布光、美颜滤镜或精修处理；用户明确要求沿用参考图的场景、光线或构图时按要求执行。"
            if has_reference_image else ""
        )
        capture = (
            "像普通手机或相机在现场拍摄的生活照片，遵循本次选定的机位、姿势、景别、场景和光源，用户明确指定的摄影风格优先。"
        )
        face = ""
        detail = (
            "皮肤保留当前取景尺度可见的轻微纹理和局部肤色差异；屈伸、承重与接触处有自然褶皱、轻微形变和接触阴影，织物细节随厚度、受力与距离变化。"
        )
        material = ""
        exposure = "曝光、白平衡、反光与景深像同一次拍摄。"
        artifacts = "默认避免蜡质高光、过度虚化或过锐的衣料纹理，不刻意添加毛孔和噪点。"
        skin_default = "默认避免全身均匀磨皮。"
        if kind == "real" or kind in FACE_COVER_PROMPTS:
            capture += "修饰处理按用户明确要求执行；仅处理自然入画的部位，不拉远镜头补脸、展示纹理或环境。"
            face = (
                "面部服从本次姿势、表情与遮挡：仅自然可见的眼周、鼻翼和唇部保留局部起伏与明暗，不补出被遮挡或出画的五官；"
                "保留本人五官比例，默认不额外放大眼睛、收尖下巴或套用统一精修脸。已有妆容、假发和饰品按本次造型保留，"
                "妆面贴合皮肤，不将参考图的美颜处理当作必须复制的身份特征。"
            )
            detail = (
                "皮肤保留当前取景尺度可见的轻微纹理、局部肤色差异与受光变化，不将不同部位处理成相同的均匀亮面；"
                "屈伸、承重与衣料接触处有自然褶皱、轻微形变和接触阴影。"
            )
            material = (
                "仅处理自然入画的已有发束与材质：发束沿原造型分组并相互遮挡，光泽随位置和光线变化；织物纹样随厚度、受力、曲面、褶皱与距离变化，"
                "已有皮革与金属各保留原材质的厚度和高光，不把所有表面都锐化成同一层清晰贴图，不凭空增加材质或磨损。"
            )
            exposure = (
                "人物与背景服从同一次拍摄的曝光、白平衡、反光与景深，人物暗面与原环境自然衔接，保留合理遮挡与有限暗部，不默认补成均匀明亮的美容照。"
            )
            artifacts = "默认避免蜡质高光、过度虚化或过锐的衣料纹理，不刻意添加毛孔、皱纹、斑点、汗水或噪点。"
    # Reference/filter handling and the finish itself are not custom retouching
    # instructions. Only a separate retouching rule suppresses skin's default.
    custom_rules = existing
    parts = (scope, reference, capture, face, detail, material, exposure, artifacts)
    for part in parts:
        if part:
            custom_rules = custom_rules.replace(re.sub(r"\s+", " ", part).strip(), "")
    if re.search(
        r"磨皮|美颜(?:滤镜|修图)?|skin\s+smoothing|skin\s+retouching|beauty\s+filter",
        custom_rules,
        re.I,
    ):
        skin_default = ""
    # Complete independent rules, not a lone skin-tone phrase, own deduplication.
    return _join(*(
        part for part in (*parts, skin_default)
        if part and re.sub(r"\s+", " ", part).strip() not in existing
    ))


def append_daily_context_to_english_prompt(english_prompt: str, source_prompt: str) -> str:
    """Keep the resolved identity and daily context during EN conversion."""
    labels = {
        "今日穿搭": "Today's outfit",
        "当前时间段": "Current time period",
        "当前状态": "Current state",
        "当前心情": "Current mood",
        "今日日程基调": "Today's schedule theme",
        "当前日程事件": "Current schedule event",
        "当前日程场景": "Current schedule scene",
        "今日时令 / 节日氛围": "Today's seasonal or holiday atmosphere",
    }
    lines = []
    source = str(source_prompt or "")
    character = re.search(r"^角色设定：([\s\S]*?)\n【角色设定结束】", source, re.M)
    identity = f"Character settings from AstrBot:\n{character.group(1).strip()}" if character else ""
    if character:
        source = source[:character.start()] + source[character.end():]
    for source_label, english_label in labels.items():
        period = r"(?:（[^）\n]+）|\([^\)\n]+\))?" if source_label == "今日穿搭" else ""
        match = re.search(rf"^{re.escape(source_label)}{period}：(.+)$", source, re.M)
        if match:
            lines.append(f"{english_label}: {match.group(1).strip()}")
    if re.search(r"^腿部日程约束：", source, re.M):
        lines.append(
            "For leg-focused images, daily context is only a time, scene, and atmosphere reference. "
            "It must not override the locked pose, camera, framing, or complete lower outfit, "
            "and must not copy the schedule's original action or outfit change."
        )
    if not lines:
        return _join(identity, english_prompt)
    return _join(identity, english_prompt, "Daily context (follow unless the user explicitly overrides it):", *lines)


def extract_user_prompt(action: str) -> str:
    """Extract free-form user text from a wrapped selfie action."""
    text = str(action or "").strip()
    match = re.search(r"(?:用户补充要求优先|用户补充要求|用户指定内容|额外要求|用户要求)[:：]\s*(.+)", text, re.S)
    if match:
        value = match.group(1)
        value = re.sub(r"\s*【(?:pose|pose_detail|shot|cos|cam|legs|legs_face|leg_view|leg_scene|leg_support|leg_capture_style|leg_state|face_mode|crop_mode|leg_expression|wear|outfit|frame|legwear_category|hosiery|leg_accessory):[a-z0-9_|,\u4e00-\u9fff]+】\s*", " ", value)
        value = re.sub(r"\s*【leg_view_title:[^】]+】\s*", " ", value)
        value = re.sub(r"\s*【(?:combo|angle):[^】]+】\s*", " ", value)
        value = re.sub(r"\s*【(?:姿势池|场景池)·[^】]+】\s*", " ", value)
        # Older group actions placed their built-in medium after the supplement.
        if has_group_composition_contract(text):
            for output in APPEARANCE_OUTPUT_PROMPTS_ZH.values():
                if output not in text[:match.start()] and value.rstrip().endswith(output):
                    value = value.rstrip()[:-len(output)]
        value = strip_group_outfit_contract(value, strip_rule=False)
        return re.sub(r"\s+", " ", value).strip(" 。")
    if explicit_selfie_action_mode(text) or any(marker in text for marker in ("【自拍 / 看看模式】", "【他拍 / 看看你模式】", "【自拍 / 看看COS模式】", "【他拍 / 看看COS模式】", "【第一视角 / 看看COS模式】", "【合影 / 合照模式】", "看看腿。", "【legs:outfit】", "成年人物日常下半身穿搭展示", "【唯一姿势·不可混用】")):
        return ""
    return strip_group_outfit_contract(text, strip_rule=False)


def extract_generated_action_contract(action: str) -> str:
    """Keep the generated action body separate from its user supplement."""
    text = str(action or "").strip()
    match = re.search(r"\s*(?:用户补充要求优先|用户补充要求|用户指定内容)[:：]", text)
    if match:
        text = text[: match.start()].rstrip(" 。")
    return strip_group_outfit_contract(text)


def explicit_selfie_action_mode(action: str) -> str:
    """Generated command markers take precedence over words inside descriptions."""
    raw = str(action or "")
    for marker, mode in (
        ("【自拍 / 看看模式】", "selfie"),
        ("【他拍 / 看看你模式】", "third"),
        ("【shot:crop_waist】", "selfie"),
        ("【legs:outfit】", "legs"),
        ("【cos:", "cos"),
        ("【cos：", "cos"),
    ):
        if marker in raw:
            return mode
    if has_group_composition_contract(raw):
        return "group"
    return ""


def has_daily_staging_contract(action: str) -> bool:
    return explicit_selfie_action_mode(action) in {"selfie", "third"} and bool(
        re.search(r"【shot:[a-z_]+】", str(action or ""))
    )


def has_explicit_gaze_request(text: str) -> bool:
    return bool(re.search(
        r"视线|目光|眼神|闭眼|闭目|眯眼|看向|望向|看着|看镜头|看彼此|看别处|不看|"
        r"\b(?:gaze|looking|look at|eyes closed|eye contact)\b",
        str(text or ""), re.I,
    ))


def build_selfie_builtin_prompt(
    action: str,
    *,
    language: str = "zh",
    has_reference_image: bool = False,
    extra_reference_count: int = 0,
    appearance_type: str = "auto",
    user_text: str = "",
    action_content: str = "",
    has_wardrobe_reference: bool = False,
    wardrobe_item_name: str = "",
) -> str:
    """Build a compact central built-in prompt; user text is appended separately."""
    raw_action = str(action or "").strip()
    mode = explicit_selfie_action_mode(raw_action)
    raw_is_cos = mode == "cos" or (not mode and "看看cos" in raw_action.lower())
    raw_is_group = mode == "group" or (not mode and not raw_is_cos and any(
        marker in raw_action for marker in ("合影", "合照", "同框", "多人合照", "group photo", "group_photo")
    ))
    raw_is_legs = mode == "legs" or (not mode and not raw_is_cos and not raw_is_group and any(
        marker in raw_action
        for marker in ("看看腿", "腿部", "下半身穿搭", "穿搭展示", "【legs:outfit】", "【pose:")
    ))
    translated_user = str(user_text or "").strip()
    viewpoint_change = has_viewpoint_change_request(
        _join(raw_action, str(action_content or ""), translated_user)
    )
    effective_appearance_type = resolve_appearance_type(
        appearance_type,
        _join(extract_user_prompt(raw_action), translated_user),
    )
    if raw_is_legs and not has_leg_focus_contract(raw_action):
        action = ensure_leg_focus_action(
            raw_action,
            has_reference_image,
            appearance_type=effective_appearance_type,
        )
    if raw_is_cos:
        raw_action = finalize_cos_prompt_for_request(
            raw_action,
            appearance_type=effective_appearance_type,
            has_refs=has_reference_image,
        )
        action = finalize_cos_prompt_for_request(
            str(action or ""),
            appearance_type=effective_appearance_type,
            has_refs=has_reference_image,
        )
        action_content = finalize_cos_prompt_for_request(
            str(action_content or ""),
            appearance_type=effective_appearance_type,
            has_refs=has_reference_image,
        )
        action_content = adapt_authored_prompt_for_medium(
            action_content,
            effective_appearance_type,
            has_reference_image=has_reference_image,
        )
    elif raw_is_legs:
        if not has_leg_focus_contract(raw_action):
            raw_action = adapt_authored_prompt_for_medium(
                raw_action,
                effective_appearance_type,
                has_reference_image=has_reference_image,
            )
        if not has_leg_focus_contract(str(action or "")):
            action = adapt_authored_prompt_for_medium(
                str(action or ""),
                effective_appearance_type,
                has_reference_image=has_reference_image,
            )
        if not has_leg_focus_contract(str(action_content or "")):
            action_content = adapt_authored_prompt_for_medium(
                str(action_content or ""),
                effective_appearance_type,
                has_reference_image=has_reference_image,
            )
    effective_medium = "real" if effective_appearance_type in FACE_COVER_PROMPTS else effective_appearance_type
    rendered_action = str(action_content or action or "").strip()

    def finish(*parts: str, final_style: str = "") -> str:
        prompt = _join(*parts)
        outfit_rule = group_outfit_prompt(raw_action, language) if raw_is_group else ""
        if outfit_rule:
            prompt = _join(strip_group_outfit_contract(prompt), outfit_rule)
        body_identity = build_body_identity_prompt(
            language=language,
            has_identity_reference=has_reference_image,
            is_group=raw_is_group,
            is_legs=raw_is_legs,
        )
        if body_identity not in prompt:
            prompt = _join(prompt, body_identity)
        if raw_is_group and not any(marker in prompt for marker in ("合影对象转换：", "Companion conversion:")):
            prompt = _join(prompt, build_group_companion_identity_prompt(
                language, appearance_type=effective_appearance_type,
            ))
        if raw_is_group and not any(marker in prompt for marker in ("合影参考映射：", "Group reference mapping:")):
            prompt = _join(prompt, build_group_reference_mapping(
                extra_reference_count, has_reference_image=has_reference_image, language=language,
            ))
        if raw_is_group and effective_medium == "real" and not any(
            marker in prompt for marker in ("主角真人化规则：", "Real identity reconstruction:")
        ):
            prompt = _join(prompt, build_real_identity_reference_prompt(language))
        if raw_is_group and not any(marker in prompt for marker in ("合影现场细节：", "Group scene detail:")):
            prompt = _join(prompt, group_scene_prompt(language))
        realism = photographic_realism_prompt(
            effective_appearance_type,
            language=language,
            has_reference_image=has_reference_image,
            # ``action_content`` is not emitted by every language/mode path
            # (notably the compact Chinese selfie scaffold).  Only inspect
            # text that is both a source of custom rules and part of the
            # assembled prompt when deciding whether realism is already there.
            existing_text=_join(prompt, raw_action),
        )
        face_cover = face_cover_prompt(
            effective_appearance_type, language=language, existing_text=prompt,
        )
        if effective_appearance_type in ANIME_APPEARANCE_TYPES:
            selected_style = anime_style_prompt(effective_appearance_type, language)
            if selected_style and selected_style not in prompt:
                final_style = _join(final_style, selected_style)
        return _join(prompt, realism, face_cover, final_style)

    is_cos = raw_is_cos
    covered_eyes = "【cos_eye:full_cover】" in str(action).lower()
    is_group = raw_is_group
    is_legs = raw_is_legs
    leg_reference_rule = ""
    if is_legs and has_reference_image and not any(
        rule in rendered_action for rule in LEGFOCUS_REFERENCE_RULES.values()
    ):
        leg_reference_rule = LEGFOCUS_REFERENCE_RULES["en" if language == "en" else "zh"]
    leg_pool_reference_rule = ""
    outfit_match = re.search(r"【outfit:([a-z_]+)】", str(action))
    if (
        is_legs
        and has_reference_image
        and outfit_match
        and get_leg_focus_outfit(outfit_match.group(1))
    ):
        leg_pool_reference_rule = LEGFOCUS_POOL_REFERENCE_PROMPTS["en" if language == "en" else "zh"]
    is_group_contract = is_group and has_group_composition_contract(str(action))
    feet_cropped = is_legs and is_leg_calf_crop_action(str(action))
    leg_face_context = is_legs and feet_cropped and has_leg_face_context(str(action))
    if language == "en":
        wardrobe_lines = []
        if has_wardrobe_reference and not (is_cos or is_group or is_legs):
            wardrobe_lines.append(
                "Reference image 2 is the custom wardrobe clothing reference. Transfer only the clothing, material, color, cut, pattern, and accessories; never transfer its person's identity, face, hair, body, gender, expression, or background. Reference image 1 remains the identity anchor."
            )
            if str(wardrobe_item_name or "").strip():
                wardrobe_lines.append(f"Wardrobe item name: {str(wardrobe_item_name).strip()}.")
        style = {
            "real": "realistic photographic",
            "auto": "the primary identity reference's visual medium",
        }.get(effective_medium, "the primary reference's visual medium")
        if effective_appearance_type in ANIME_APPEARANCE_TYPES:
            style = ANIME_STYLE_OPENING_EN.get(effective_appearance_type, "anime")
        if effective_appearance_type in ANIME_APPEARANCE_TYPES:
            anime_opening = ANIME_STYLE_OPENING_EN.get(effective_appearance_type, "anime")
            opening = (
                f"Create one cohesive {anime_opening} illustration with a natural vertical legwear-focused outfit composition."
                if is_legs and feet_cropped
                else f"Create one cohesive {anime_opening} illustration with a complete vertical outfit composition."
                if is_legs
                else f"Create one cohesive {anime_opening} cosplay illustration."
                if is_cos
                else f"Create one cohesive {anime_opening} group-photo illustration with framing set by the selected composition contract."
                if is_group_contract
                else f"Create one cohesive {anime_opening} illustration in vertical smartphone selfie composition."
            )
        elif is_legs:
            opening = (
                f"Create one natural {style} vertical legwear-focused outfit photograph."
                if feet_cropped
                else f"Create one natural {style} vertical full-length outfit photograph."
            )
        elif is_cos:
            opening = (
                "Create one live-action cosplay photograph following the selected camera, pose, framing, scene, and lighting."
                if effective_medium == "real"
                else f"Create one natural {style} COS cover photo."
            )
        elif is_group_contract:
            opening = f"Create one natural {style} group photograph following the selected composition contract."
        else:
            opening = f"Create one natural {style} vertical smartphone cover photo."
        lines = [opening]
        if has_daily_staging_contract(raw_action):
            from ..features.persona import extra_overrides_outfit

            outfit_rule = (
                "Preserve the main subject's identity and follow the user's requested outfit."
                if extra_overrides_outfit(extract_user_prompt(raw_action))
                else "Preserve the main subject's identity and the resolved daily outfit."
            )
            lines = [
                f"Create one cohesive {style} vertical everyday image following the selected capture contract.",
                outfit_rule + " The contract below controls camera, framing, pose, gaze, scene, and lighting; do not add another shot or force eye contact.",
                "Use the primary identity reference for the same person; extra references only supply explicitly requested details."
                if has_reference_image else "Use the character settings as the identity anchor; default to an adult woman when gender is unspecified.",
                rendered_action,
            ]
            lines.extend(wardrobe_lines)
            if translated_user and translated_user not in rendered_action:
                lines.append(f"User request: {translated_user}")
            return finish(*lines)
        if is_legs:
            lines = [
                leg_reference_rule if has_reference_image
                else "Use the character settings as the subject's identity anchor.",
                leg_pool_reference_rule,
                rendered_action,
                leg_focus_appearance_prompt(effective_appearance_type, "en", rendered_action),
            ]
            if extra_reference_count:
                lines.append("Use extra references only for the specific clothing or visual details requested; do not let them override the selected camera or pose.")
            if translated_user and translated_user not in rendered_action:
                lines.append(f"User request: {translated_user}")
            return finish(*lines)
        if is_cos:
            lines.extend([
                COS_COVERED_EYES_IDENTITY_CONTRACT_EN
                if has_reference_image and covered_eyes
                else COS_IDENTITY_CONTRACT_EN
                if has_reference_image
                else "Use the character settings as the stable identity anchor; default to an adult woman when gender is unspecified.",
                COS_HAIR_OVERRIDE_CONTRACT_EN,
                "Follow the complete COS action contract below exactly once. Preserve its selected outfit, pose, scene, camera, and single framing without adding another camera or crop choice.",
                rendered_action,
            ])
            if extra_reference_count:
                lines.append(
                    "Use extra references only for details explicitly requested by the user; do not override the selected outfit, framing, pose, expression, makeup, or visual medium."
                )
        elif not is_group_contract:
            lines.extend([
                "Keep the main subject's identity, gender, face, hair, body proportions, and overall appearance stable; change expression naturally with the scene.",
                "When facing the camera, keep natural focused eye contact unless the request says otherwise.",
            ])
        if has_reference_image and not (is_cos or is_group_contract):
            lines.append(
                (
                    "Use reference image 1 as the identity anchor. The selected appearance type controls the rendered visual medium; do not copy the reference's medium."
                    if effective_appearance_type != "auto"
                    else "Use reference image 1 as the primary identity and visual-medium anchor; extra references must not replace or override the primary subject's visual medium."
                )
            )
            if viewpoint_change and not is_legs:
                lines.append(
                    "The requested camera view takes priority over the reference projection. Preserve identity cues, but do not copy the reference head orientation, facial projection, shoulder line, or pose. Reconstruct the face naturally for this view; in profile or three-quarter views, let far-side features be naturally occluded instead of forcing both eyes into view."
                )
        elif not is_cos and not is_group_contract:
            lines.append("Use the character settings as the stable identity anchor; default to an adult woman when gender is unspecified.")
        if extra_reference_count and not (is_cos or is_group_contract):
            lines.append(
                "Use extra references only for independent companions or explicitly requested clothing, pose, composition, lighting, or scene. Extra references must not override the primary subject's visual medium."
            )
        lines.extend(wardrobe_lines)
        if is_group:
            if is_group_contract:
                lines.extend([
                    "Follow the selected group composition contract below as the sole source for people, scene, pose, gaze, and framing.",
                    rendered_action,
                ])
            else:
                lines.extend([
                    "Turn each referenced person or non-person subject into an independent complete person with clear boundaries; do not leave toys or flat cutouts.",
                    "Keep everyone in one coherent group-photo composition with natural positions, scale, perspective, framing, and friendly interaction.",
                ])
        elif not is_cos:
            lines.extend([
                "Keep a vertical close half-body everyday photo, with coherent light, color, depth, camera perspective, clothing, and scene relationships.",
                "Keep visible anatomy complete and natural: one left and one right hand or foot, connected limbs, and complete fingers or toes.",
            ])
        pose = re.search(r"【(?:pose|shot):([a-z_]+)】", str(action))
        if pose and not is_group_contract:
            pose_id = pose.group(1)
            pose_descriptions = {
                "sofa_front_crop": "Sit naturally at the front edge of a sofa with both feet grounded.",
                "chair_side_crop": "Sit naturally on a wooden chair in a slight three-quarter view with both feet grounded.",
                "sofa_cross_crop": "Use a relaxed seated pose on a sofa without crossing the legs.",
                "floor_knees_crop": "Stand naturally by a window with one foot half a step forward.",
                "sofa_occlusion_crop": "Sit comfortably at the side of a sofa with both feet grounded and unobstructed.",
                "stool_edge_crop": "Sit naturally on a stable low stool with both feet grounded.",
                "floor_side_kneel_crop": "Walk at an easy pace on a flat path with balanced posture.",
                "seat_knees_cross_crop": "Stand naturally with feet about shoulder-width apart and arms relaxed.",
                "floor_topdown_cross_crop": "Follow the explicitly requested overhead angle with a stable seated pose.",
                "first_person_topdown_legs_crop": "Use the explicitly requested first-person downward view with both legs naturally aligned.",
                "staggered_stair_step_crop": "Stand on broad steps with one foot on a lower step and the other on the upper step; keep a stable balance and eye-level lower-body framing.",
                "cross_step_snapshot_crop": "Capture a light walking step with the front foot crossing naturally ahead of the weight-bearing leg; keep ankles aligned and the lower-body view sharp.",
                "turn_and_settle_crop": "Show a gentle half-turn ending in a stable stance, with one foot lightly touching down and the other bearing weight; keep the lower-body framing natural.",
                "bench_side_sit_crop": "Sit at one end of a bench in a relaxed side-facing pose, with one heel grounded and the other leg comfortably bent; keep the lower outfit and feet unobstructed.",
                "toe_touch_step_crop": "Stand beside a broad low step with one foot grounded and the other toe lightly touching the first step; keep a stable eye-level lower-body view.",
                "back_staggered_step_crop": "Show the subject from behind with feet in a comfortable staggered stance; keep shoulders, hips, and head facing away without looking back.",
                "sit": "Sit naturally on a chair or sofa with both feet grounded.",
                "sit_crop": "Sit naturally on a chair or sofa with both feet grounded.",
                "kneel": "Use a stable seated pose on a chair or sofa.",
                "kneel_crop": "Use a stable seated pose on a chair or sofa.",
                "side_lie": "Use a relaxed seated pose with balanced posture.",
                "side_lie_crop": "Use a relaxed seated pose with balanced posture.",
                "hug_knee": "Use a comfortable seated pose with feet resting naturally.",
                "hug_knee_crop": "Use a comfortable seated pose with feet resting naturally.",
                "cross_leg": "Use a relaxed seated pose with feet resting naturally.",
                "cross_leg_crop": "Use a relaxed seated pose with feet resting naturally.",
                "windowsill": "Sit on a stable chair beside a window.",
                "windowsill_crop": "Sit on a stable chair beside a window.",
                "kneel_up": "Use a relaxed seated pose on a stable chair.",
                "kneel_front": "Use a relaxed seated pose on a stable chair.",
                "floor_fold": "Use a relaxed seated pose with feet resting naturally.",
                "one_knee_fix": "Stand naturally with one foot half a step forward.",
                "floor_knees_up_crop": "Use a relaxed seated pose on a stable chair.",
                "reclined_knees_crop": "Sit comfortably while keeping the torso upright.",
                "desk_sit_crop": "Sit naturally on a chair beside a desk.",
                "bed_supine_crop": "Use a relaxed seated pose on a stable chair.",
            }
            pose_text = pose_descriptions.get(pose_id)
            lines.append(pose_text or f"Keep the selected composition tag: {pose_id}.")
        user_line = ""
        if translated_user and translated_user not in rendered_action:
            user_line = f"User request: {translated_user}"
        final_style_contract = {
            "real": "Final visual medium: a cohesive realistic human photograph. Selfie, phone, camera, and COS wording controls composition and content, not a different visual medium.",
        }.get(effective_medium, "") if not is_group_contract else (
            "Final visual medium: a cohesive realistic human photograph. "
            + build_real_identity_reference_prompt("en")
            if effective_medium == "real" else ""
        )
        if effective_appearance_type in ANIME_APPEARANCE_TYPES and not is_group_contract:
            final_style_contract = (
                "Final visual medium: a cohesive 2D anime illustration. Selfie, phone, camera, photo, and COS wording controls framing and content only; never render photorealistically or mix anime and live-action styles."
                if effective_appearance_type == "anime" else
                f"Final visual medium: a cohesive {ANIME_STYLE_OPENING_EN.get(effective_appearance_type, 'anime')} illustration. "
                "Selfie, phone, camera, photo, and COS wording controls framing and content only; never render photorealistically or mix anime and live-action styles."
            )
        return finish(*lines, user_line, final_style=final_style_contract)

    user = translated_user or extract_user_prompt(action)
    if is_legs:
        lines = [
            leg_reference_rule if has_reference_image
            else "按角色设定保持主角身份和自然体态。",
            leg_pool_reference_rule,
            rendered_action,
            leg_focus_appearance_prompt(effective_appearance_type, "zh", rendered_action),
        ]
        if user and user not in rendered_action:
            lines.append(f"用户补充要求：{user}")
        return finish(*lines)
    camera_match = re.search(r"【cam:(selfie|third)】", str(action))
    camera_kind = str(camera_match.group(1) if camera_match else "selfie")
    wear_match = re.search(r"【wear:(daily|custom|white|black|bare|barefoot|pantyhose)】", str(action))
    selected_wear = str(wear_match.group(1) if wear_match else "daily")
    foot_target_zh = "足部" if selected_wear == "barefoot" else "鞋履"
    lower_outfit_display_zh = "下装和赤足双脚" if selected_wear == "barefoot" else "下装、袜装与鞋履"
    foot_visibility_zh = "双脚自然赤足并清晰可见" if selected_wear == "barefoot" else "日常袜装与鞋履清楚可见"
    camera_line_zh = (
        "第一人称腿部展示构图：本人视线自然朝向腿部，使用普通手机焦段与正常拍摄距离；近侧膝部和大腿不贴近镜头，避免夸张近大远小。"
        if feet_cropped and camera_kind == "selfie"
        else f"全身镜前自拍：人物从头部到{foot_target_zh}完整入镜，手机自然持握且不遮挡主要穿搭。"
        if camera_kind == "selfie"
        else "第三人称腿部穿搭近中景照片：摄影者完全在画面外，以普通焦段和自然透视取景。"
        if feet_cropped
        else f"第三人称全身日常照片：拍摄者完全在画面外，人物从头部到{foot_target_zh}完整入镜。"
    )
    if is_legs and feet_cropped:
        legs_line = camera_line_zh + (
            "上身和肩颈随姿势自然入画，头脸入镜时视线、表情和上肢动作与腿部姿势连贯；不为露脸改变取景。"
            if leg_face_context
            else "上身、肩颈和头脸可随姿势自然入画，不强制裁过肩部或通过镜面、倒影补出脸。"
        ) + f"成年人物腿部穿搭近中景：视觉主体为腿部服装与姿势轮廓，不强求头到脚完整入镜，也不为拍全身拉远；{foot_visibility_zh}，所选服装完整、身体比例自然。"
    elif is_legs:
        legs_line = camera_line_zh + f"成年人物全身穿搭照片，头部、上衣、下装与{foot_target_zh}完整入镜，以正常拍摄距离自然呈现整体穿搭。"
    else:
        legs_line = ""
    if is_legs:
        photo_type_line = (
            "这是第一人称手机自拍照片。"
            if camera_kind == "selfie"
            else "这是第三人称摄影照片。"
        )
    elif is_cos:
        photo_type_line = "这是 COS 换装成片，构图以动作中的单一相机和构图约束为准。"
    else:
        photo_type_line = "这是自拍/日常照片。"
    identity_line = (
        "参考图用于保持主角身份和自然体态，服装以本次锁定搭配为准。"
        if is_legs
        else "参考图只锁定主角身份、脸型五官、性别、肤色和身体比例。"
        if is_cos
        else "固定主角身份：脸型五官、发型发色、性别、体态与整体长相保持稳定；表情按本次场景自然变化。"
    )
    eye_line = (
        "本次套装的眼罩遮挡双眼，材质与纹样按套装描述保留，不要求复现参考图中可见的双眼；"
        "头部、视线和表情按已选姿势保持连贯，鼻唇轮廓和眼罩边缘清晰。"
        if is_cos and covered_eyes
        else (
            "COS 套装或用户明确要求的歪头、仰头、低头、闭眼或夸张表情应保留；"
            "未指定时自然参考形象图，头部、视线和表情保持连贯；优先保留脸型轮廓、五官比例、眼睛和嘴唇轮廓，面部边缘清晰、肤色自然。"
            if is_cos
            else "" if is_legs else "正对镜头时自然看向镜头，眼神有焦点。"
        )
    )
    leg_crop_line = (
        f"以腿部穿搭和姿势轮廓为视觉主体，近中景范围随视角与姿势自然呈现可见的{lower_outfit_display_zh}，不强制裁过肩部或拍全身；肢体比例自然连续，避免家具遮挡足部。"
        if is_legs and feet_cropped
        else ""
    )
    outfit_match = re.search(r"【outfit:([a-z_]+)】", str(action))
    outfit = get_leg_focus_outfit(outfit_match.group(1) if outfit_match else "")
    if outfit:
        outfit_parts = [str(outfit.get("bottoms") or outfit.get("skirt") or "").strip()]
        if outfit.get("shoes"):
            outfit_parts.append(str(outfit["shoes"]).strip())
        leg_outfit_line = f"代码已锁定下装服饰组合：{'、'.join(part for part in outfit_parts if part)}。"
        if selected_wear == "barefoot":
            leg_outfit_line += "双脚保持自然赤足，不添加袜子或鞋履。"
    else:
        leg_outfit_line = (
            "裙装或鞋履按用户明确指定内容执行。"
            if is_legs and outfit_match
            else ""
        )
    return finish(
        photo_type_line,
        identity_line,
        eye_line,
        COS_HAIR_OVERRIDE_CONTRACT_ZH if is_cos else "",
        (
            "参考图用于保持主角身份和自然体态；额外参考图仅提供用户指定的服装、姿势、构图、光线或场景。"
            if is_legs and not feet_cropped
            else (
                f"主角形象参考图用于保持身份与自然体态，按当前选定的腰线至{foot_target_zh}构图呈现"
                + ("下装和自然赤足双脚，不添加袜子或鞋履；" if selected_wear == "barefoot" else "袜装穿搭；")
                + "默认不露头，除非动作合同明确允许配套露脸。"
            )
            if is_legs
            else "参考图一只锁定主角身份和身体比例；额外参考图只用于用户指定的服装、姿势、构图、光线或场景。"
            if is_cos
            else "参考图一只作为主角身份锚点，额外参考图提供各自同框对象的原型，按合影对象转换规则处理。"
            if is_group
            else "参考图一只作为主角身份锚点，额外参考图只用于服装、姿势、构图、光线或场景。"
        ) if has_reference_image else "按角色设定保持主角身份稳定，未说明性别时默认成年女性。",
        "" if is_legs else ("合影对象必须落实为独立完整人物，站位自然，边界清晰。" if is_group else ""),
        legs_line,
        leg_outfit_line,
        leg_crop_line,
        (
            "参考图二是自定义衣橱服装参考图，只迁移衣服、材质、颜色、版型、印花和配饰；"
            "禁止迁移其中人物的脸型、五官、发型发色、体态、性别、表情或背景，人物身份始终以参考图一为准。"
            + (f"衣橱服装名称：{str(wardrobe_item_name).strip()}。" if str(wardrobe_item_name or "").strip() else "")
            if has_wardrobe_reference and not (is_cos or is_group or is_legs)
            else ""
        ),
        (
            "按本次合影构图完整安排同框人物，光线、色调、景深和相机透视统一。"
            if is_group else "竖屏近景半身，光线、色调、景深和相机透视统一。"
        ) if not is_legs else "",
        f"用户要求：{user}" if user else "",
    )


def build_batch_failure_llm_prompt(*, reason: str, index: int, total: int, done_files: int, will_continue: bool) -> str:
    continuation = "还会继续尝试后面的图片" if will_continue else "后面的图片这次先不继续了"
    return _join(
        "请给用户写一句自然、柔和的简体中文说明，延续当前对话身份。",
        f"一次多张图片请求中，第 {index}/{total} 张未完成；已经得到 {done_files} 张。",
        f"确定原因只有：{str(reason or '这张没有顺利完成')[:160]}。{continuation}。",
        "只输出一句 12-45 字的话，不要用不确定猜测，不要罗列多个原因，不要提工具、模型、提示词、配置、审核、任务或内部流程。",
    )
