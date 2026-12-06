"""Bundled categorized prompts from curated sources; no network or weighted draws."""

from __future__ import annotations

import random
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..core.prompt_data import PromptDataError, read_nonempty_list, read_versioned_json
from .command_parser import extract_command_count


DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "random_image"
ITEM_FIELDS = frozenset({"author", "prompt", "title_en", "id", "title"})


def _alias_key(value: str) -> str:
    return "".join(str(value).split()).casefold()


@dataclass(frozen=True)
class PromptCategory:
    id: str
    title: str
    aliases: tuple[str, ...]
    file: str
    count: int


@dataclass(frozen=True)
class RandomImagePrompt:
    id: str
    category: str
    title: str
    title_en: str
    prompt: str
    author: str


@lru_cache(maxsize=1)
def random_image_categories() -> tuple[PromptCategory, ...]:
    index = read_versioned_json(DATA_PATH / "index.json", "随机提示词索引")
    categories = []
    seen_ids: set[str] = set()
    seen_aliases: dict[str, str] = {}
    for raw in read_nonempty_list(index, "categories", "随机提示词分类"):
        if not isinstance(raw, Mapping):
            raise PromptDataError("随机提示词分类必须是对象")
        category_id = raw.get("id")
        title = raw.get("title")
        aliases = raw.get("aliases")
        count = raw.get("count")
        if (not isinstance(category_id, str) or not re.fullmatch(r"[a-z0-9_]+", category_id)
                or category_id in seen_ids or raw.get("file") != category_id + ".json"
                or not isinstance(title, str) or not title.strip()
                or not isinstance(aliases, list) or any(not isinstance(alias, str) or not alias.strip() for alias in aliases)
                or type(count) is not int or count < 1):
            raise PromptDataError(f"随机提示词分类格式错误: {category_id}")
        category = PromptCategory(category_id, title, tuple(aliases), raw["file"], count)
        for alias in (category.id, category.title, *category.aliases):
            key = _alias_key(alias)
            if key in seen_aliases and seen_aliases[key] != category.id:
                raise PromptDataError(f"随机提示词分类别名冲突: {alias}")
            seen_aliases[key] = category.id
        seen_ids.add(category.id)
        categories.append(category)
    if index.get("total") != sum(category.count for category in categories):
        raise PromptDataError("随机提示词索引总数与分类计数不一致")
    return tuple(categories)


def resolve_random_category(value: str) -> str:
    key = _alias_key(value)
    if key in {"", "全部", "随机", "all"}:
        return ""
    for category in random_image_categories():
        if any(key == _alias_key(alias) for alias in (category.id, category.title, *category.aliases)):
            return category.id
    raise ValueError(f"未知类别：{value}。可发送 /生图help 查看随机提示词类别。")


def parse_random_request(text: str, max_count: int) -> tuple[str, int]:
    category, count = extract_command_count(
        str(text).strip().lstrip("：:").strip(), max_count,
        allow_attached=True, allow_trailing=True,
    )
    return resolve_random_category(category), count


@lru_cache(maxsize=1)
def load_random_image_prompts() -> tuple[RandomImagePrompt, ...]:
    prompts = []
    seen: set[str] = set()
    for category in random_image_categories():
        payload = read_versioned_json(DATA_PATH / category.file, f"随机提示词{category.title}")
        items = read_nonempty_list(payload, "items", "随机提示词")
        if payload.get("category") != category.id or len(items) != category.count:
            raise PromptDataError(f"随机提示词分类或数量不一致: {category.id}")
        for item in items:
            if (not isinstance(item, Mapping)
                    or set(item) != ITEM_FIELDS
                    or any(not isinstance(item[key], str) for key in ITEM_FIELDS)
                    or any(not item[key].strip() for key in ("id", "title", "prompt"))
                    or item["id"] in seen):
                raise PromptDataError(f"随机提示词字段格式错误或编号重复: {category.title}")
            prompts.append(RandomImagePrompt(
                id=item["id"], category=category.id, title=item["title"], prompt=item["prompt"],
                title_en=item["title_en"], author=item["author"],
            ))
            seen.add(item["id"])
    return tuple(prompts)


def sample_random_image_prompts(category: str, count: int) -> tuple[RandomImagePrompt, ...]:
    category = resolve_random_category(category)
    candidates = tuple(item for item in load_random_image_prompts() if not category or item.category == category)
    if count > len(candidates):
        raise ValueError(f"该类别仅有 {len(candidates)} 条提示词，请减少数量。")
    return tuple(random.sample(candidates, count))


def random_prompt_metadata(item: RandomImagePrompt, index: int, total: int) -> str:
    category = next(category.title for category in random_image_categories() if category.id == item.category)
    lines = [f"随机提示词 {index}/{total}：{item.title}"]
    if item.title_en and item.title_en != item.title:
        lines.append(f"英文标题：{item.title_en}")
    lines.append(f"类别：{category}")
    if item.author:
        lines.append(f"作者：{item.author}")
    return "\n".join(lines)
