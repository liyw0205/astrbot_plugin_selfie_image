"""Read-only, bounded Web views of the bundled random prompt library."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from functools import lru_cache
from threading import RLock

from ..prompts.random_image_pool import (
    PromptCategory,
    RandomImagePrompt,
    load_random_image_prompts,
    random_image_categories,
    resolve_random_category,
)
from .services import WebContractError


PREVIEW_LENGTH = 240
_CATALOG_LOCK = RLock()


@dataclass(frozen=True)
class RandomPromptCatalog:
    categories: tuple[PromptCategory, ...]
    items: tuple[RandomImagePrompt, ...]
    by_id: dict[str, RandomImagePrompt]
    searchable: tuple[str, ...]
    revision: str


@lru_cache(maxsize=1)
def _load_catalog() -> RandomPromptCatalog:
    categories = random_image_categories()
    items = load_random_image_prompts()
    titles = {category.id: category.title for category in categories}
    digest = hashlib.sha256()
    digest.update(json.dumps(
        [(category.id, category.title, category.aliases, category.count) for category in categories],
        ensure_ascii=False,
    ).encode("utf-8"))
    searchable = []
    for item in items:
        digest.update(json.dumps(
            [item.id, item.category, item.title, item.title_en, item.author, item.prompt],
            ensure_ascii=False,
        ).encode("utf-8"))
        searchable.append("\n".join(
            (item.title, item.title_en, item.author, titles[item.category], item.prompt)
        ).casefold())
    return RandomPromptCatalog(
        categories, items, {item.id: item for item in items}, tuple(searchable), digest.hexdigest(),
    )


def random_prompt_catalog() -> RandomPromptCatalog:
    # lru_cache alone can build the same large index twice on concurrent first reads.
    with _CATALOG_LOCK:
        return _load_catalog()


def clear_random_prompt_catalog_cache() -> None:
    _load_catalog.cache_clear()
    _matching_indexes.cache_clear()


def ensure_available(data_dir: str) -> None:
    from ..core import prompt_pack
    prompt_pack.ensure_available(data_dir, "random_image")


@lru_cache(maxsize=64)
def _matching_indexes(revision: str, category: str, query: str) -> tuple[int, ...]:
    catalog = random_prompt_catalog()
    if revision != catalog.revision:
        raise WebContractError("随机提示词库已更新，请刷新列表", 409)
    return tuple(
        index for index, item in enumerate(catalog.items)
        if (not category or item.category == category)
        and (not query or query in catalog.searchable[index])
    )


def catalog_metadata() -> dict:
    catalog = random_prompt_catalog()
    return {
        "revision": catalog.revision,
        "total": len(catalog.items),
        "series_options": [
            {"id": category.id, "title": category.title, "count": category.count}
            for category in catalog.categories
        ],
    }


def catalog_page(*, series: str, query: str, offset: int, limit: int, revision: str = "") -> dict:
    catalog = random_prompt_catalog()
    if revision and revision != catalog.revision:
        raise WebContractError("随机提示词库已更新，请刷新列表", 409)
    try:
        category = resolve_random_category(series)
    except ValueError as exc:
        raise WebContractError("未知随机提示词系列", 400) from exc
    indexes = _matching_indexes(catalog.revision, category, query.strip().casefold())
    return {
        "revision": catalog.revision, "total": len(indexes), "offset": offset, "limit": limit,
        "items": [
            {
                "id": item.id, "category": item.category, "title": item.title[:200],
                "title_en": item.title_en[:300], "author": item.author[:200],
                "preview": item.prompt[:PREVIEW_LENGTH],
                "truncated": len(item.prompt) > PREVIEW_LENGTH,
            }
            for index in indexes[offset:offset + limit]
            for item in (catalog.items[index],)
        ],
    }


def catalog_detail(prompt_id: str, *, revision: str = "") -> dict:
    catalog = random_prompt_catalog()
    if revision and revision != catalog.revision:
        raise WebContractError("随机提示词库已更新，请刷新列表", 409)
    item = catalog.by_id.get(prompt_id)
    if item is None:
        raise WebContractError("随机提示词不存在", 404)
    return {
        "revision": catalog.revision, "id": item.id, "category": item.category,
        "title": item.title, "title_en": item.title_en, "author": item.author, "prompt": item.prompt,
    }
