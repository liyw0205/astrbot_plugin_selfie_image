"""Validated data for random group-photo compositions."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, List

from ..core.prompt_data import PromptDataError, read_nonempty_list, read_versioned_json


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
        seen.add(item_id)
        compositions.append(item)
    return compositions


# Explicit requests need neutral staging without drawing a conflicting scene.
# These fallbacks are deliberately excluded from the JSON random pool.
GROUP_EXPLICIT_COMPOSITIONS = (
    {
        "id": "group_portrait", "weight": 5, "orientation": "front",
        "framing": "near", "compound": False,
        "prompt": "本次采用自然竖屏近景合影构图，保持所有同框对象数量与身份不变。",
    },
    {
        "id": "group_environment", "weight": 3, "orientation": "front",
        "framing": "environment", "compound": False,
        "prompt": "本次采用竖屏中远景环境合影构图，所有同框对象和周围场景都清楚，保持对象数量与身份不变。",
    },
    {
        "id": "back_view", "weight": 1, "orientation": "back",
        "framing": "medium", "compound": False,
        "prompt": "本次合影采用背面构图：主角背对镜头，头部与肩胯朝向一致，不回头、不回眸、不扭颈；采用竖屏中景，保证所有同框对象自然入镜；双手放松垂在身侧，不凭空增加支撑物；其他同框对象按用户提供的实际人数和站位自然安排，不增删人物。",
    },
    {
        "id": "side_profile", "weight": 2, "orientation": "side",
        "framing": "medium", "compound": False,
        "prompt": "本次主角采用自然侧身构图：身体、肩线和头部朝向一致，不回头硬露正脸；采用竖屏中景，保证所有同框对象自然入镜；其他同框对象按用户提供的实际人数和站位自然安排，不增删人物。",
    },
)

GROUP_COMPOSITIONS = _load_group_compositions()
GROUP_COMPOSITIONS_BY_ID = {
    str(item["id"]): item for item in (*GROUP_EXPLICIT_COMPOSITIONS, *GROUP_COMPOSITIONS)
}


def has_group_composition_contract(text: str) -> bool:
    match = re.search(r"【shot:([a-z0-9_]+)】", str(text or ""), re.I)
    return bool(match and match.group(1) in GROUP_COMPOSITIONS_BY_ID)
