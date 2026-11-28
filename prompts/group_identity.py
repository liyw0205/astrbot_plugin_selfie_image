"""Companion conversion rules shared by group-photo prompt builders."""


def build_group_companion_identity_prompt(language: str = "zh") -> str:
    if language == "en":
        return (
            "Companion conversion: only designated companions are converted; keep the main subject and references assigned as scenery, clothing or props in their roles.\n"
            "Real human companions retain their identity, gender and confirmed build. Other sources, including animals, anime, toys and scenery, "
            "each become an independent adult woman; only an explicit gender request in the user's current instruction overrides this default.\n"
            "Keep recognizable colors, patterns, hair, accessories and personality in a natural human design matching the main subject's medium, "
            "without source-species anatomy, toy materials, exaggerated chibi proportions or object structure.\n"
            "Convert each designated subject once, never incidental background objects. Identity and body continuity apply after conversion; clothing follows this request's outfit choice. "
            "Keep people distinct with natural adult anatomy, no invented measurements, natural occlusion and the selected crop; a full-body view is not required."
        )
    return (
        "合影对象转换：仅处理指定同伴，不改变 AI 主角；背景、服装或道具参考按指定用途使用。\n"
        "真人同伴沿用本人身份、性别与可确认体态；其余原型（动物、二次元、玩偶、景物等）各拟人为独立成年女性，性别仅由用户本次明确要求覆盖。\n"
        "以配色、纹样、发型、饰品和气质保留原型辨识度，按主角媒介画为自然人类，不沿用原物种结构、玩具材质、夸张Q版或景物形态。\n"
        "每个指定对象只转换一次，不将背景物件增作人物；身份与体态沿用均以转换后为准，服饰按本次选择，未知身材不写死尺寸或模板。人物各自独立，结构自然连贯，保持自然遮挡和本次裁切，不强制全身。"
    )
