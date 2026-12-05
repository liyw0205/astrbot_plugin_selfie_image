#!/usr/bin/env python3
"""Normalize a pinned ImagePromptHub snapshot into one JSON per category."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "random_image"
NATIVE_CATEGORIES = {
    "photography": "photography", "food": "photography",
    "portrait": "character", "character": "character", "character-portrait": "character",
    "scene": "scene", "cinematic": "scene", "short_video": "scene",
    "dance_action": "scene", "social_dance": "scene", "game_scifi": "scene", "vfx_fantasy": "scene",
    "ancient": "historical", "wuxia_history": "historical",
    "illustration": "illustration", "card": "illustration",
    "anime": "anime", "animation": "anime", "anime_adaptation": "anime",
    "3d": "3d", "3d_cute": "3d", "3d_render": "3d",
    "text_render": "poster", "poster": "poster", "social_poster": "poster",
    "infographic": "infographic", "product": "product", "advertising": "product",
    "product_poster": "product", "logo": "brand", "architecture": "architecture",
    "ui": "ui", "game_ui": "ui", "document": "document",
    "摄影与照片级写实": "photography", "UI / UX 与社交媒体": "ui",
    "字体排版与海报设计": "poster", "角色与一致性": "character",
    "信息图、教育与文档": "infographic", "图像编辑与风格迁移": "illustration",
}
# Ordered by output format, then subject/style. Match English words, not
# fragments such as "ui" in "build" or "art" in "starting".
KEYWORDS = (
    ("ui", r"界面|网页|网站|仪表盘|应用截图|游戏截图|\b(?:ui|ux|dashboard|website|app interface)\b"),
    ("infographic", r"信息图|信息图表|数据图表|流程图|教学图|教程图|\b(?:infographic|flowchart|diagram)\b"),
    ("document", r"杂志|书籍|书封|书页|封面|报纸|文档|菜单|\b(?:magazine|book cover|newspaper|document|menu)\b"),
    ("brand", r"标志|徽标|品牌视觉|品牌识别|\b(?:logo|brand identity|branding)\b"),
    ("poster", r"海报|排版|字体|通缉令|缩略图|\b(?:poster|typography|thumbnail)\b"),
    ("3d", r"手办|潮玩|玩具|玩偶|毛毡|黏土|粘土|等轴测|\b(?:3d|figurine|toy|plush|isometric|clay)\b"),
    ("anime", r"动漫|漫画|二次元|动画|\b(?:anime|manga|comic|animation)\b"),
    ("historical", r"古风|国风|武侠|仙侠|汉服|唐朝|明朝|清朝|水墨|\b(?:wuxia|xianxia|hanfu|ancient china)\b"),
    ("illustration", r"插画|绘画|水彩|油画|素描|涂鸦|彩铅|概念艺术|版画|\b(?:illustration|watercolor|painting|sketch|doodle|concept art)\b"),
    ("product", r"产品|商品|包装|电商|广告|\b(?:product|packaging|advertisement|commercial|e-commerce)\b"),
    ("architecture", r"建筑|室内设计|空间设计|平面图|\b(?:architecture|architectural|interior design|floor plan)\b"),
    ("photography", r"摄影|写实|照片|抓拍|街拍|影棚|自拍|胶片|\b(?:photo|photography|photographic|photorealistic|realistic|selfie|candid|polaroid)\b"),
    ("character", r"人物|角色|人像|肖像|头像|模特|穿搭|\b(?:portrait|character|model|outfit)\b"),
    ("scene", r"风景|场景|景观|叙事|城市夜景|\b(?:landscape|scenery|scene|cinematic)\b"),
)
GENERIC_TITLE_PREFIX = re.compile(
    r"^(个人资料\s*/\s*头像|信息图\s*/\s*教育视觉图|漫画\s*/\s*故事板|"
    r"电商主图|产品营销|社交媒体帖子|YouTube 缩略图|游戏素材)\s*-\s*(.+)$", re.I,
)


def clean_metadata(value: object) -> str:
    return str(value or "").encode("utf-8", "ignore").decode("utf-8").strip()


def classify(item: dict) -> str:
    native = clean_metadata(item.get("nativeCategory")).lstrip("️ ")
    if native in NATIVE_CATEGORIES:
        return NATIVE_CATEGORIES[native]
    title = clean_metadata(item.get("title"))
    prefixed = GENERIC_TITLE_PREFIX.match(title)
    if prefixed:
        title = prefixed.group(2)
    for text in (title + " " + clean_metadata(item.get("titleEn")), str(item["prompt"])[:1200]):
        text = re.sub(
            r"\b(?:no|not|without|avoid)\s+(?:\w+\s+){0,2}(?:anime|photorealistic|photorealism|photography|3d|logo)\b"
            r"|(?:不要|禁止|避免|非)(?:动漫|写实|摄影|3D|标志)", "", text, flags=re.I,
        )
        for category, pattern in KEYWORDS:
            if re.search(pattern, text, re.I):
                return category
    return "other"


def normalize(item: dict) -> dict:
    for key in ("id", "title", "prompt"):
        if not isinstance(item.get(key), str) or not item[key].strip():
            raise ValueError(f"missing {key}: {item.get('id')}")
    # Preserve the prompt verbatim, including JSON, newlines and placeholders.
    item["prompt"].encode("utf-8")
    return {
        "author": clean_metadata(item.get("author")),
        "prompt": item["prompt"],
        "title_en": clean_metadata(item.get("titleEn")),
        "id": item["id"],
        "title": clean_metadata(item["title"]),
    }


def import_snapshot(raw: bytes, directory: Path = DATA) -> dict:
    index_path = directory / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    digest = hashlib.sha256(raw).hexdigest()
    expected = index["source"].get("sha256")
    if expected and digest != expected:
        raise ValueError("input SHA-256 does not match the pinned ImagePromptHub snapshot")
    upstream = json.loads(raw)
    if not isinstance(upstream, list) or not upstream:
        raise ValueError("upstream prompts must be a nonempty array")
    grouped = {category["id"]: [] for category in index["categories"]}
    seen = set()
    for item in upstream:
        normalized = normalize(item)
        if normalized["id"] in seen:
            raise ValueError(f"duplicate id: {normalized['id']}")
        seen.add(normalized["id"])
        grouped[classify(item)].append(normalized)
    for category in index["categories"]:
        items = sorted(grouped[category["id"]], key=lambda item: item["id"])
        if not items:
            raise ValueError(f"empty category: {category['id']}")
        category["count"] = len(items)
        payload = {"version": 1, "category": category["id"], "items": items}
        (directory / category["file"]).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    index["total"] = len(seen)
    index["source"]["sha256"] = digest
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"total": index["total"], "categories": {cat["title"]: cat["count"] for cat in index["categories"]}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="local upstream JSON; otherwise download the pinned revision")
    args = parser.parse_args()
    index = json.loads((DATA / "index.json").read_text(encoding="utf-8"))
    source = index["source"]
    if args.input:
        raw = args.input.read_bytes()
    else:
        repo = source["repository"].removeprefix("https://github.com/")
        url = f"https://raw.githubusercontent.com/{repo}/{source['revision']}/{source['path']}"
        with urlopen(url, timeout=60) as response:
            raw = response.read()
    print(json.dumps(import_snapshot(raw), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
