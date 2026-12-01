"""Validated data for random group-photo compositions."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, List

from ..core.prompt_data import PromptDataError, read_nonempty_list, read_versioned_json
from .command_parser import normalize_aspect_ratio_value, parse_prompt_options


DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "group" / "compositions.json"


def _load_group_compositions() -> List[Dict[str, Any]]:
    payload = read_versioned_json(DATA_PATH, "合影构图池")
    items = read_nonempty_list(payload, "items", "合影构图池")
    compositions: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(items):
        if not isinstance(raw, Mapping):
            raise PromptDataError(f"合影构图第 {index + 1} 项必须是对象")
        item = dict(raw)
        item_id = str(item.get("id") or "").strip()
        if not item_id or item_id in seen:
            raise PromptDataError(f"合影构图 id 缺失或重复: {item_id or index + 1}")
        if not str(item.get("title") or "").strip() or not str(item.get("prompt") or "").strip():
            raise PromptDataError(f"合影构图缺少标题或提示词: {item_id}")
        try:
            weight = int(item.get("weight", 1))
        except (TypeError, ValueError) as exc:
            raise PromptDataError(f"合影构图权重格式错误: {item_id}") from exc
        if weight < 1:
            raise PromptDataError(f"合影构图权重必须大于零: {item_id}")
        item["id"] = item_id
        item["weight"] = weight
        item["title"] = str(item["title"]).strip()
        item["prompt"] = str(item["prompt"]).strip()
        orientation = str(item.get("orientation") or "front").strip()
        framing = str(item.get("framing") or "near").strip()
        if orientation not in {"front", "side", "back", "mixed"}:
            raise PromptDataError(f"合影朝向格式错误: {item_id}")
        if framing not in {"near", "medium", "environment", "close_medium"}:
            raise PromptDataError(f"合影景别格式错误: {item_id}")
        compound = item.get("compound", False)
        if not isinstance(compound, bool):
            raise PromptDataError(f"合影复合组合标记必须为布尔值: {item_id}")
        item["orientation"] = orientation
        item["framing"] = framing
        item["compound"] = compound
        aspect = normalize_aspect_ratio_value(str(item.get("aspect_ratio", "4:3")))
        if not aspect:
            raise PromptDataError(f"合影画幅比例格式错误: {item_id}")
        item["aspect_ratio"] = aspect
        themes = item.get("outfit_themes", [])
        if not isinstance(themes, list) or any(
            not isinstance(theme, str) or not theme.strip() or re.search(r"[\r\n【】]", theme)
            for theme in themes
        ):
            raise PromptDataError(f"合影服饰主题必须是非空名称数组: {item_id}")
        item["outfit_themes"] = list(dict.fromkeys(theme.strip() for theme in themes))
        seen.add(item_id)
        compositions.append(item)
    return compositions


# Explicit requests need neutral staging without drawing a conflicting scene.
# These fallbacks are deliberately excluded from the JSON random pool.
GROUP_EXPLICIT_COMPOSITIONS = (
    {
        "id": "group_portrait", "weight": 5, "orientation": "front",
        "framing": "near", "compound": False, "aspect_ratio": "4:3",
        "prompt": "本次采用自然近景合影构图，保持所有同框对象数量与身份不变。",
    },
    {
        "id": "group_environment", "weight": 3, "orientation": "front",
        "framing": "environment", "compound": False, "aspect_ratio": "3:2",
        "prompt": "本次采用中远景环境合影构图，所有同框对象和周围场景都清楚，保持对象数量与身份不变。",
    },
    {
        "id": "back_view", "weight": 1, "orientation": "back",
        "framing": "medium", "compound": False, "aspect_ratio": "4:3",
        "prompt": "本次合影采用背面构图：主角背对镜头，头部与肩胯朝向一致，不回头、不回眸、不扭颈；采用中景，保证所有同框对象自然入镜；双手放松垂在身侧，不凭空增加支撑物；其他同框对象按用户提供的实际人数和站位自然安排，不增删人物。",
    },
    {
        "id": "side_profile", "weight": 2, "orientation": "side",
        "framing": "medium", "compound": False, "aspect_ratio": "4:3",
        "prompt": "本次主角采用自然侧身构图：身体、肩线和头部朝向一致，不回头硬露正脸；采用中景，保证所有同框对象自然入镜；其他同框对象按用户提供的实际人数和站位自然安排，不增删人物。",
    },
)

GROUP_COMPOSITIONS = _load_group_compositions()
GROUP_COMPOSITIONS_BY_ID = {
    str(item["id"]): item for item in (*GROUP_EXPLICIT_COMPOSITIONS, *GROUP_COMPOSITIONS)
}


def group_scene_prompt(language: str = "zh") -> str:
    """Ground the selected scene without changing its medium or staging."""
    if language == "en":
        return (
            "Group scene detail: use one continuous, physically usable location. Keep a few context-appropriate material textures, "
            "signs of use and everyday objects visible at the selected distance; respect a requested plain backdrop or uncluttered set. "
            "Feet, seats and supporting hands make believable contact with the ground or furniture, with corresponding fabric compression and contact shadows. "
            "Light comes from plausible sources in this scene or the user's specified lighting, with consistent falloff, reflections and exposure; "
            "do not invent fill lights or make distant scenery illuminate faces. Keep enough background detail to identify the location. "
            "Prioritize the user's scene, props, lighting and style; do not add unrelated clutter, haze or decorative glow."
        )
    return (
        "合影现场细节：以本次场景为连续、可实际使用的空间，按取景距离保留少量贴合地点的材质、使用痕迹和生活物件；"
        "明确要求的纯色背景或整洁布景不强加杂物。脚底、坐靠和手部支撑与地面或家具切实接触，衣料受压与接触阴影对应。"
        "光线来自场景中合理存在或用户指定的光源，亮暗衰减、反射与曝光一致，不凭空补光或让远处景物照亮面容；"
        "背景保留足以辨认地点的细节。用户指定的场景、物件、光线和风格优先，不添加无关杂物、雾气或装饰光晕。"
    )


def has_group_composition_contract(text: str) -> bool:
    match = re.search(r"【shot:([a-z0-9_]+)】", str(text or ""), re.I)
    return bool(match and match.group(1) in GROUP_COMPOSITIONS_BY_ID)


def group_composition_aspect_ratio(action: str) -> str:
    """Resolve the selected scene's default without drawing a new composition."""
    match = re.search(r"【shot:([a-z0-9_]+)】", str(action or ""), re.I)
    item = GROUP_COMPOSITIONS_BY_ID.get(match.group(1)) if match else None
    return str(item.get("aspect_ratio", "4:3")) if item else ""


def requested_group_aspect_ratio(text: str, fallback: str = "") -> str:
    """Keep an unspecified canvas distinct from an explicitly requested ratio."""
    unset = "group_composition_default"
    _, aspect, _ = parse_prompt_options(text, fallback or unset)
    return "" if aspect == unset else aspect


def group_outfit_record_context(action: str) -> Dict[str, str]:
    """Read an already selected outfit; rendering and retries never draw again."""
    text = str(action or "")
    if not re.search(r"【group_outfit_source:(?:scene_pool|user|reference)】", text):
        return {}
    shot = re.search(r"【shot:([a-z0-9_]+)】", text, re.I)
    if not shot or shot.group(1) not in GROUP_COMPOSITIONS_BY_ID:
        return {}
    context = {"group_scene_id": shot.group(1)}
    for field in ("theme", "source", "scope"):
        match = re.search(rf"【group_outfit_{field}:([^】\r\n]+)】", text)
        if match:
            context[f"group_outfit_{field}"] = match.group(1)
    return context


def strip_group_outfit_contract(text: str, *, strip_rule: bool = True) -> str:
    """Keep the outfit decision out of translation and free-form user text."""
    value = str(text or "")
    if strip_rule:
        value = re.sub(r"(?m)^(?:合影服饰规则：|Group outfit rule:)[^\r\n]*(?:\r?\n|$)", "", value)
    return re.sub(r"【group_outfit_(?:theme|source|scope):[^】\r\n]+】", "", value).strip()


_OUTFIT_THEME_EN = {
    "jk": "JK-inspired collegiate uniforms, adapted to each person's gender without changing age",
    "泳装": "swimwear", "连体泳装": "one-piece swimwear", "运动泳装": "sport swimwear",
    "睡衣": "pajamas", "家居服": "loungewear", "旗袍": "qipao", "现代旗袍": "modern qipao",
    "休闲装": "casual wear", "时尚休闲装": "fashionable casual wear", "连衣裙": "dresses",
    "运动装": "sportswear", "针织穿搭": "knitwear", "礼服": "formalwear", "汉服": "hanfu",
    "浴衣": "yukata", "派对装": "party outfits", "度假装": "resort wear",
}


def group_outfit_prompt(action: str, language: str = "zh") -> str:
    context = group_outfit_record_context(action)
    source = context.get("group_outfit_source")
    theme = context.get("group_outfit_theme", "")
    partial = context.get("group_outfit_scope") == "remaining"
    if language == "en":
        if source == "scene_pool" and theme:
            name = _OUTFIT_THEME_EN.get(theme.casefold(), theme)
            scope = (
                "Honor explicitly assigned outfits; the remaining people share this theme. For people using the theme: "
                if partial else "Everyone shares this theme. "
            )
            return (
                f"Group outfit rule: selected theme: {name}. " + scope
                + "Cuts and colors may differ; references preserve each person's identity and natural build, not their old clothing."
            )
        if source == "user":
            return (
                "Group outfit rule: follow the user's assigned, preserved or excluded clothing; explicit text details take priority over clothing references. "
                "Keep reference outfits only for people without a clothing request, and never restore excluded garments."
            )
        if source == "reference":
            return "Group outfit rule: keep each person's reference outfit; when none is available, dress naturally for the scene."
    else:
        if source == "scene_pool" and theme:
            name = "jk 学院风制服，按各自性别适配且不改变年龄" if theme.casefold() == "jk" else theme
            scope = "用户明确锁定服饰的人物按要求，其余人物采用此主题" if partial else "同框人物按此主题自然搭配"
            return (
                f"合影服饰规则：本次主题为{name}；{scope}，款式与配色可不同，参考图保持各自身份与自然体态，服饰以本次选择为准。"
            )
        if source == "user":
            return (
                "合影服饰规则：服饰按用户本次指定、保留或排除要求执行，文字细节优先于服装参考；"
                "未指定服饰的人物沿用各自参考，不恢复被排除的衣物。"
            )
        if source == "reference":
            return "合影服饰规则：服饰沿用各自参考；无衣装参考时按场景自然搭配。"
    return ""
