"""Companion conversion rules shared by group-photo prompt builders."""


def build_real_identity_reference_prompt(language: str = "zh") -> str:
    if language == "en":
        return (
            "Real identity reconstruction: when the main subject's reference is anime or illustration, use it only for "
            "recognizable identity cues such as hair silhouette and color, palette, accessories, and signature details. "
            "Rebuild a natural human face consistent with the reference's apparent age and gender, with naturally sized eyes, "
            "visible eyelids, dimensional nose and lips, subtle facial asymmetry, and realistic skin texture and tone variation. "
            "Do not reproduce anime eye scale, line art, cel shading, flat facial features, doll-like symmetry, or plastic skin."
        )
    return (
        "主角真人化规则：若身份参考是动漫或插画，只提取发型轮廓与发色、配色、饰品和标志细节等身份线索；"
        "按参考图可辨认的年龄感与性别重建自然真人面部，眼睛比例自然，眼睑清楚，鼻唇有立体结构，面部轻微不对称，"
        "皮肤呈现真实纹理和局部肤色变化。不要照搬动漫眼睛比例、线稿、赛璐璐平涂、扁平五官、玩偶式对称或塑料皮肤。"
    )


def build_group_companion_identity_prompt(
    language: str = "zh", *, appearance_type: str = "auto"
) -> str:
    if language == "en":
        design_rule = (
            "Treat each anime or illustrated reference as a character design sheet, not as a face or anatomy template. "
            "Preserve that character's recognizable palette, hairstyle silhouette, accessories and signature details, while giving every companion a distinct live-action adult identity. "
            "Reconstruct believable adult facial proportions with naturally sized irises, visible eyelid and nose structure, dimensional lips, subtle asymmetry, and skin with fine texture and local tone variation. "
            "Do not carry over oversized anime eyes, line-art features, cel shading, flat faces, chibi head-to-body ratios, doll-like symmetry, vinyl or porcelain skin, or a 3D toy finish. "
            "Keep similar-looking characters distinct instead of blending their faces, hair or accessories. "
            "Rebuild other nonhuman sources with adult human anatomy as well, without source-species or object structure."
            if appearance_type in {"real", "real_emoji", "real_white_circle"} else
            "Keep recognizable colors, patterns, hair, accessories and personality in a natural human design matching the main subject's medium, "
            "without source-species anatomy, toy materials, exaggerated chibi proportions or object structure."
        )
        return (
            "Companion conversion: only designated companions are converted; keep the main subject and references assigned as scenery, clothing or props in their roles.\n"
            "Real human companions retain their identity, gender and confirmed build. Other sources, including animals, anime, toys and scenery, "
            "each become an independent adult woman; only an explicit gender request in the user's current instruction overrides this default.\n"
            f"{design_rule}\n"
            "Convert each designated subject once, never incidental background objects. Identity and body continuity apply after conversion; clothing follows this request's outfit choice. "
            "Keep people distinct with natural adult anatomy, no invented measurements, natural occlusion and the selected crop; a full-body view is not required."
        )
    design_rule = (
        "把动漫或插画参考当作角色设计稿，而不是脸部和人体结构模板；保留每个角色可辨认的配色、发型轮廓、饰品与标志细节，"
        "同时为每位同伴重建彼此不同的成年真人身份。五官采用自然的成年人比例：虹膜大小适中，眼睑、鼻梁与鼻翼、唇部有真实起伏，"
        "面部轻微不对称，皮肤有细腻纹理和局部肤色变化。不要沿用夸张动漫大眼、线稿五官、赛璐璐平涂、扁平脸、Q版大头身比例、"
        "玩偶式对称、塑料或瓷质皮肤和3D玩具质感；相似角色也要分别保留身份，不混合脸、发型或饰品。"
        "其他非人原型同样按自然成年人体重建，不保留原物种或景物结构。"
        if appearance_type in {"real", "real_emoji", "real_white_circle"} else
        "以配色、纹样、发型、饰品和气质保留原型辨识度，按主角媒介画为自然人类，不沿用原物种结构、玩具材质、夸张Q版或景物形态。"
    )
    return (
        "合影对象转换：仅处理指定同伴，不改变 AI 主角；背景、服装或道具参考按指定用途使用。\n"
        "真人同伴沿用本人身份、性别与可确认体态；其余原型（动物、二次元、玩偶、景物等）各拟人为独立成年女性，性别仅由用户本次明确要求覆盖。\n"
        f"{design_rule}\n"
        "每个指定对象只转换一次，不将背景物件增作人物；身份与体态沿用均以转换后为准，服饰按本次选择，未知身材不写死尺寸或模板。人物各自独立，结构自然连贯，保持自然遮挡和本次裁切，不强制全身。"
    )


def build_group_reference_mapping(
    extra_reference_count: int, *, has_reference_image: bool, language: str = "zh"
) -> str:
    """Map actual submitted image indices without assuming an image is a person."""
    count = max(0, int(extra_reference_count))
    if not count:
        return ""
    start = 2 if has_reference_image else 1
    indices = ", ".join(str(index) for index in range(start, start + count))
    if language == "en":
        anchor = "Reference image 1 anchors the AI main subject. " if has_reference_image else "The AI main subject follows the character settings. "
        return (
            f"Group reference mapping: {anchor}Extra reference image indices: {indices}. "
            "Identify the designated companions in each image first, preserving their source index and individual design cues through conversion and staging. "
            "Each distinct designated companion appears once; similar hair or colors do not make different characters the same person. "
            "Only treat repeated views as one person when they depict the same identity; keep multiple designated people in a single image distinct. "
            "References assigned only to scenery, clothing or props add no people. Image count is not person count; the cast includes the AI main subject. "
            "Fit the entire cast within the chosen crop using staggered positions or camera distance, without hiding or dropping companions."
        )
    anchor = "参考图1为 AI 主角身份图。" if has_reference_image else "AI 主角按角色设定生成。"
    return (
        f"合影参考映射：{anchor}额外参考图编号：{indices}。"
        "先逐图识别指定同伴，在转换和安排站位时保持图号与各自标志特征的对应；每位不同的指定同伴只出现一次，"
        "发色或造型相近不等于同一个人；仅当多图确为同一身份时合并重复视图，单图内多个指定同伴仍分别保留。"
        "仅用作场景、服装或道具的图不增加人物，图片张数不直接等于人数，人数包含 AI 主角。"
        "通过错落站位或调整拍摄距离，让所有指定人物自然进入选定裁切，不以挡住或删去同伴来腾位置。"
    )
