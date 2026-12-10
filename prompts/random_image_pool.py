"""Bundled categorized prompts from curated sources; no network or weighted draws."""

from __future__ import annotations

import json
import random
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..core.prompt_data import PromptDataError, read_nonempty_list, read_versioned_json
from .command_parser import extract_command_count


DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "random_image"
_BUNDLED_DATA_PATH = DATA_PATH
_ACTIVE_PATH: Path | None = None
ITEM_FIELDS = frozenset({"author", "prompt", "title_en", "id", "title"})


def configure_data_path(path: Path | str | None) -> None:
    global _ACTIVE_PATH
    _ACTIVE_PATH = Path(path) if path else None
    random_image_categories.cache_clear()
    load_random_image_prompts.cache_clear()


def data_path() -> Path:
    # Tests and operators may intentionally replace DATA_PATH; an explicit
    # override wins, otherwise use the installed pack when one is active.
    if DATA_PATH != _BUNDLED_DATA_PATH:
        return DATA_PATH
    return _ACTIVE_PATH or DATA_PATH


def ensure_available(data_dir: str) -> Path:
    from ..core import prompt_pack
    resolved = prompt_pack.require_or_start(data_dir, "random_image")
    configure_data_path(resolved)
    return resolved


def clear_random_image_cache() -> None:
    random_image_categories.cache_clear()
    load_random_image_prompts.cache_clear()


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
    index = read_versioned_json(data_path() / "index.json", "随机提示词索引")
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
        payload = read_versioned_json(data_path() / category.file, f"随机提示词{category.title}")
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


def _healthy_data_path(path: Path, *, needs_cos_index: bool = False) -> bool:
    marker = path / ("looks/index.json" if needs_cos_index else "index.json")
    if not marker.is_file():
        return False
    try:
        json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return True


def sample_random_image_prompts(category: str, count: int, data_dir: str = "") -> tuple[RandomImagePrompt, ...]:
    if data_dir and not _healthy_data_path(data_path()):
        ensure_available(data_dir)
    category = resolve_random_category(category)
    try:
        candidates = tuple(
            item for item in load_random_image_prompts()
            if not category or item.category == category
        )
    except PromptDataError as exc:
        if data_dir:
            from ..core import prompt_pack
            raise prompt_pack.PromptPackError(
                prompt_pack.corrupt_pack_message(data_dir, "random_image", exc)
            ) from exc
        raise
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
