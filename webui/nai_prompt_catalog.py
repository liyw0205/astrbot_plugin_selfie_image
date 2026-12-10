"""Read-only, paged NAI recipes with derived, non-destructive theme labels."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from threading import RLock

from ..nai.prompts import _top_level_tags
from ..nai.random_prompts import MODEL_LABELS, RandomNaiPrompt, format_random_nai_prompt, load_random_nai_prompts
from .services import WebContractError


# Labels are additive themes, not content ratings. Only positive tags contribute.
THEMES = (
    ("portrait", "肖像特写", "portrait|close-up|upper body|bust|face focus"),
    ("fullbody", "全身构图", "full body|wide shot"),
    ("sideback", "侧面背面", "from side|from behind|back view|profile"),
    ("multiple", "双人多人", "2girls|3girls|4girls|5girls|6+girls|2boys|3boys|multiple girls|multiple boys|group"),
    ("maid", "女仆", "maid|maid dress|maid headdress|maid apron"),
    ("uniform", "制服校园", "uniform|school uniform|serafuku|sailor collar|sailor uniform|military uniform|police uniform|nurse|blazer|school"),
    ("japanese", "和风", "kimono|yukata|hakama|miko|japanese clothes|japanese clothing|shrine|torii"),
    ("chinese", "中式旗袍", "chinese clothes|chinese clothing|china dress|chinese dress|qipao|cheongsam|hanfu"),
    ("dress", "裙装礼服", "dress|evening gown|wedding dress|gown|ball gown|cocktail dress|sundress|frilled dress|black dress|white dress|red dress|blue dress|lolita fashion|gothic lolita"),
    ("swimwear", "泳装海滩", "swimsuit|bikini|one-piece swimsuit|school swimsuit|beach|pool|swimming pool|swimming"),
    ("casual", "日常穿搭", "casual|shirt|t-shirt|sweater|hoodie|jacket|shorts|pants|jeans|cardigan|denim"),
    ("homewear", "家居内搭", "pajamas|nightgown|lingerie|underwear|camisole|bra|panties|negligee"),
    ("animal", "兽耳角色", "animal ears|cat ears|dog ears|fox ears|bunny ears|wolf ears|tail|cat tail|fox tail|rabbit ears"),
    ("fantasy", "奇幻", "fantasy|elf|pointy ears|fairy|angel|demon|wings|dragon|witch|wizard|magic|staff|armor"),
    ("scifi", "科幻机甲", "science fiction|sci-fi|cyberpunk|mecha|robot|android|spacesuit|space|spacecraft|mechanical arms"),
    ("indoors", "室内", "indoors|bedroom|bed|room|living room|classroom|office|kitchen|bathroom|cafe|library"),
    ("nature", "自然风景", "nature|forest|tree|trees|flower|flowers|flower field|garden|mountain|mountains|river|lake|ocean|sea|waterfall|grass|meadow|snow"),
    ("urban", "都市街景", "city|cityscape|street|alley|urban|building|buildings|rooftop|skyscraper|neon lights|traffic light"),
    ("action", "动作战斗", "action|fighting|battle|running|jumping|sword|katana|gun|handgun|rifle|weapon|holding weapon"),
)
THEME_TITLES = {key: title for key, title, _ in THEMES} | {"other": "其他主题"}
_WEIGHT_MARKER = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*::|::")
_CATALOG_LOCK = RLock()
PREVIEW_LENGTH = 240


def _positive_tags(text: str) -> set[str]:
    # Weight openers include a number; bare :: closes the innermost group.
    # Keep nesting so a positive subgroup cannot escape a negative parent.
    parts = []
    enabled = [True]
    start = 0
    for marker in _WEIGHT_MARKER.finditer(text):
        if enabled[-1]:
            parts.append(text[start:marker.start()])
        if marker[1] is not None:
            enabled.append(enabled[-1] and float(marker[1]) > 0)
        elif len(enabled) > 1:
            enabled.pop()
        parts.append(",")
        start = marker.end()
    if enabled[-1]:
        parts.append(text[start:])
    plain = "".join(parts).replace("，", ",").translate(str.maketrans("", "", "{}[]"))
    result = set()
    for tag in _top_level_tags(plain):
        tag = tag.strip()
        if tag:
            result.add(re.sub(r"\s+", " ", tag.casefold().replace("_", " ")))
    return result


def classify_nai_prompt(item: RandomNaiPrompt) -> tuple[str, ...]:
    tags = _positive_tags(item.positive)
    for character in item.character_prompts:
        tags.update(_positive_tags(character.prompt))
    categories = tuple(
        key for key, _, aliases in THEMES
        if tags.intersection(aliases.split("|")) or (key == "multiple" and len(item.character_prompts) > 1)
    )
    return categories or ("other",)


@dataclass(frozen=True)
class NaiPromptCatalog:
    items: tuple[RandomNaiPrompt, ...]
    by_id: dict[str, int]
    categories: tuple[tuple[str, ...], ...]
    searchable: tuple[str, ...]
    revision: str


@lru_cache(maxsize=1)
def _load_catalog() -> NaiPromptCatalog:
    items = tuple(item for model in MODEL_LABELS for item in load_random_nai_prompts(model))
    return _build_catalog(items, "sfw")


@lru_cache(maxsize=4)
def _load_catalog_for(pool: str, data_dir: str) -> NaiPromptCatalog:
    from ..nai.random_prompts import load_random_nai_nsfw_prompts

    items = tuple(item for model in MODEL_LABELS for item in load_random_nai_nsfw_prompts(model, data_dir))
    return _build_catalog(items, "nsfw")


def _build_catalog(items: tuple, pool: str) -> NaiPromptCatalog:
    categories = tuple(classify_nai_prompt(item) for item in items)
    digest = hashlib.sha256()
    digest.update(pool.encode("utf-8"))
    digest.update(json.dumps(THEME_TITLES, ensure_ascii=False).encode("utf-8"))
    searchable = []
    for item, themes in zip(items, categories):
        fields = [item.id, item.model, item.title, item.author, item.collection,
                  item.source_entry_id, item.positive, item.negative, item.character_data(), themes]
        digest.update(json.dumps(fields, ensure_ascii=False).encode("utf-8"))
        searchable.append("\n".join((
            item.id, item.title, item.author, item.collection, item.positive, item.negative,
            *(value for c in item.character_prompts for value in (c.label, c.prompt, c.negative)),
            *(THEME_TITLES[key] for key in themes),
        )).casefold())
    return NaiPromptCatalog(items, {item.id: index for index, item in enumerate(items)},
                            categories, tuple(searchable), digest.hexdigest())


def nai_prompt_catalog() -> NaiPromptCatalog:
    with _CATALOG_LOCK:
        return _load_catalog()


def nai_prompt_catalog_for(pool: str = "sfw", data_dir: str = "") -> NaiPromptCatalog:
    with _CATALOG_LOCK:
        if pool != "nsfw":
            if data_dir:
                from ..nai.random_prompts import ensure_sfw_available
                ensure_sfw_available(data_dir)
            return _load_catalog()
        return _load_catalog_for("nsfw", str(data_dir or ""))


def clear_nai_prompt_catalog_cache() -> None:
    _load_catalog.cache_clear()
    _load_catalog_for.cache_clear()
    _matching_indexes.cache_clear()


def catalog_metadata(pool: str = "sfw", data_dir: str = "") -> dict:
    catalog = nai_prompt_catalog_for(pool, data_dir)
    counts = Counter(key for themes in catalog.categories for key in themes)
    model_counts = Counter(item.model for item in catalog.items)
    theme_model_counts = Counter((key, item.model) for item, themes in zip(catalog.items, catalog.categories) for key in themes)
    return {
        "revision": catalog.revision, "total": len(catalog.items), "pool": "nsfw" if pool == "nsfw" else "sfw",
        "model_options": [{"id": model, "title": title, "count": model_counts[model]} for model, title in MODEL_LABELS.items()],
        "category_options": [
            {"id": key, "title": title, "count": counts[key],
             "model_counts": {model: theme_model_counts[key, model] for model in MODEL_LABELS}}
            for key, title in THEME_TITLES.items() if counts[key]
        ],
    }


def _check_revision(catalog: NaiPromptCatalog, revision: str) -> None:
    if revision and revision != catalog.revision:
        raise WebContractError("NAI 提示词库已更新，请刷新列表", 409)


@lru_cache(maxsize=64)
def _matching_indexes(revision: str, model: str, category: str, query: str, pool: str = "sfw",
                      data_dir: str = "") -> tuple[int, ...]:
    catalog = nai_prompt_catalog_for(pool, data_dir)
    _check_revision(catalog, revision)
    return tuple(index for index, item in enumerate(catalog.items)
                 if (not model or item.model == model)
                 and (not category or category in catalog.categories[index])
                 and (not query or query in catalog.searchable[index]))


def catalog_page(*, model: str, category: str, query: str, offset: int, limit: int, revision: str = "",
                 pool: str = "sfw", data_dir: str = "") -> dict:
    catalog = nai_prompt_catalog_for(pool, data_dir)
    _check_revision(catalog, revision)
    model = {"nai": "nai4.5", "nai45": "nai4.5"}.get(model, model)
    if model and model not in MODEL_LABELS:
        raise WebContractError("未知 NAI 提示词版本", 400)
    if category and category not in THEME_TITLES:
        raise WebContractError("未知 NAI 提示词分类", 400)
    indexes = _matching_indexes(catalog.revision, model, category, query.strip().casefold(),
                                "nsfw" if pool == "nsfw" else "sfw", str(data_dir or ""))
    return {
        "revision": catalog.revision, "total": len(indexes), "offset": offset, "limit": limit,
        "pool": "nsfw" if pool == "nsfw" else "sfw",
        "items": [
            {"id": item.id, "model": item.model, "title": item.title[:200], "author": item.author[:200],
             "categories": catalog.categories[index], "preview": item.positive[:PREVIEW_LENGTH],
             "truncated": len(item.positive) > PREVIEW_LENGTH, "character_count": len(item.character_prompts)}
            for index in indexes[offset:offset + limit] for item in (catalog.items[index],)
        ],
    }


def catalog_detail(prompt_id: str, *, revision: str = "", pool: str = "sfw", data_dir: str = "") -> dict:
    catalog = nai_prompt_catalog_for(pool, data_dir)
    _check_revision(catalog, revision)
    index = catalog.by_id.get(prompt_id)
    if index is None:
        raise WebContractError("NAI 提示词不存在", 404)
    item = catalog.items[index]
    return {
        "revision": catalog.revision, "id": item.id, "model": item.model, "title": item.title,
        "author": item.author, "collection": item.collection, "categories": catalog.categories[index],
        "positive": item.positive, "negative": item.negative, "character_prompts": item.character_data(),
        "prompt": format_random_nai_prompt(item),
    }
