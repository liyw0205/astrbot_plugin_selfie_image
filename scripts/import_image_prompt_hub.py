#!/usr/bin/env python3
"""Curate ImagePromptHub and preserve verified additional bundled sources."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from pathlib import Path
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "random_image"
ITEM_FIELDS = frozenset({"author", "prompt", "title_en", "id", "title"})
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
    if not isinstance(item, dict):
        raise ValueError("upstream prompt must be an object")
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


def _unique_curation_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate curation key: {key}")
        result[key] = value
    return result


def load_curation(directory: Path, upstream_ids: set[str], categories: set[str]) -> dict:
    rules = json.loads(
        (directory / "curation.json").read_text(encoding="utf-8"),
        object_pairs_hook=_unique_curation_object,
    )
    if (not isinstance(rules, dict)
            or set(rules) != {"version", "excluded_ids", "category_overrides", "title_overrides"}
            or type(rules["version"]) is not int or rules["version"] != 1):
        raise ValueError("invalid curation schema or version")
    excluded = rules["excluded_ids"]
    category_overrides = rules["category_overrides"]
    title_overrides = rules["title_overrides"]
    if (not isinstance(excluded, list)
            or any(not isinstance(item_id, str) or not item_id.strip() for item_id in excluded)
            or not isinstance(category_overrides, dict) or not isinstance(title_overrides, dict)):
        raise ValueError("invalid curation rule types")
    if len(excluded) != len(set(excluded)):
        raise ValueError("duplicate excluded id in curation")
    referenced = set(excluded) | set(category_overrides) | set(title_overrides)
    unknown = referenced - upstream_ids
    if unknown:
        raise ValueError(f"unknown curation ids: {', '.join(sorted(unknown))}")
    if set(excluded) & (set(category_overrides) | set(title_overrides)):
        raise ValueError("excluded curation ids cannot have overrides")
    for item_id, category in category_overrides.items():
        if not isinstance(category, str) or category not in categories:
            raise ValueError(f"invalid curation category: {item_id}")
    for item_id, titles in title_overrides.items():
        if (not isinstance(titles, dict) or set(titles) != {"title", "title_en"}
                or any(not isinstance(value, str) or not value.strip() for value in titles.values())):
            raise ValueError(f"incomplete curation title override: {item_id}")
    return rules


def prompt_key(prompt: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", prompt)).strip()


def additional_prompt_fingerprint(items: list[tuple[str, dict]]) -> str:
    rows = sorted((dict(category=category, **item) for category, item in items), key=lambda row: row["id"])
    raw = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_additional_prompts(index: dict, directory: Path) -> dict[str, tuple[str, dict]]:
    sources = index.get("additional_sources", [])
    if not isinstance(sources, list):
        raise ValueError("additional sources must be an array")
    if not sources:
        return {}
    prefixes = {}
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("invalid additional source")
        prefix = source.get("id_prefix")
        if (not isinstance(prefix, str) or not re.fullmatch(r"[a-z][a-z0-9]*_", prefix)
                or prefix in prefixes or type(source.get("count")) is not int or source["count"] < 1
                or not isinstance(source.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", source["sha256"])):
            raise ValueError("invalid additional source prefix, count or SHA-256")
        prefixes[prefix] = []
    additional = {}
    for category in index["categories"]:
        category_id = category["id"]
        if (not isinstance(category_id, str) or not re.fullmatch(r"[a-z0-9_]+", category_id)
                or category["file"] != category_id + ".json"):
            raise ValueError("invalid additional source category path")
        payload = json.loads((directory / category["file"]).read_text(encoding="utf-8"))
        if (not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1
                or payload.get("category") != category_id or not isinstance(payload.get("items"), list)
                or len(payload["items"]) != category["count"]):
            raise ValueError(f"invalid additional source category: {category_id}")
        for item in payload["items"]:
            item_id = item.get("id") if isinstance(item, dict) else None
            if not isinstance(item_id, str):
                raise ValueError("invalid bundled prompt id")
            prefix = next((prefix for prefix in prefixes if item_id.startswith(prefix)), None)
            if prefix is None:
                continue
            if (set(item) != ITEM_FIELDS or any(not isinstance(item[key], str) for key in ITEM_FIELDS)
                    or any(not item[key].strip() for key in ("id", "title", "prompt"))):
                raise ValueError(f"invalid additional prompt fields: {item_id}")
            if item_id in additional:
                raise ValueError(f"duplicate additional prompt id: {item_id}")
            additional[item_id] = (category_id, item)
            prefixes[prefix].append((category_id, item))
    for source in sources:
        items = prefixes[source["id_prefix"]]
        if len(items) != source["count"] or additional_prompt_fingerprint(items) != source["sha256"]:
            raise ValueError(f"additional source count or SHA-256 mismatch: {source['id_prefix']}")
    return additional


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
    normalized_items = {}
    for item in upstream:
        normalized = normalize(item)
        if normalized["id"] in normalized_items:
            raise ValueError(f"duplicate id: {normalized['id']}")
        normalized_items[normalized["id"]] = (classify(item), normalized)
    rules = load_curation(directory, set(normalized_items), set(grouped))
    additional = load_additional_prompts(index, directory)
    seen_bodies = {prompt_key(item["prompt"]) for _, item in normalized_items.values()}
    for item_id, (category_id, item) in additional.items():
        if item_id in normalized_items:
            raise ValueError(f"duplicate id across sources: {item_id}")
        body = prompt_key(item["prompt"])
        if body in seen_bodies:
            raise ValueError(f"duplicate prompt across sources: {item_id}")
        seen_bodies.add(body)
        grouped[category_id].append(item)
    excluded = set(rules["excluded_ids"])
    for item_id, (category_id, normalized) in normalized_items.items():
        if item_id in excluded:
            continue
        category_id = rules["category_overrides"].get(item_id, category_id)
        if category_id not in grouped:
            raise ValueError(f"unknown category: {category_id}")
        normalized.update(rules["title_overrides"].get(item_id, {}))
        grouped[category_id].append(normalized)
    # Validate every category and serialize all output before touching the files.
    outputs = {}
    for category in index["categories"]:
        items = sorted(grouped[category["id"]], key=lambda item: item["id"])
        if not items:
            raise ValueError(f"empty category: {category['id']}")
        category["count"] = len(items)
        payload = {"version": 1, "category": category["id"], "items": items}
        outputs[category["file"]] = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    index["total"] = sum(category["count"] for category in index["categories"])
    index["source"]["sha256"] = digest
    outputs["index.json"] = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    for filename, content in outputs.items():
        (directory / filename).write_text(content, encoding="utf-8")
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
