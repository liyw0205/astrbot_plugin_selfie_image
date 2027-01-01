"""Version-specific bundled NAI recipes, loaded lazily with no network requests."""

from __future__ import annotations

import random
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from ..core.prompt_data import PromptDataError, read_nonempty_list, read_versioned_json
from ..prompts.command_parser import extract_command_count


DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "nai"
_BUNDLED_DATA_PATH = DATA_PATH
_ACTIVE_PATH: Path | None = None
MODEL_FILES = {"nai4.5": ("random_nai45_1.json", "random_nai45_2.json"), "nai5": ("random_nai5_1.json", "random_nai5_2.json")}
MODEL_LABELS = {"nai4.5": "NAI 4.5", "nai5": "NAI 5"}
POOL_LABELS = {"sfw": "常规", "nsfw": "NSFW"}
POOLS = ("sfw", "nsfw")


@dataclass(frozen=True)
class NaiCharacterPrompt:
    label: str
    prompt: str
    negative: str


@dataclass(frozen=True)
class RandomNaiPrompt:
    id: str
    model: str
    title: str
    positive: str
    negative: str
    character_prompts: tuple[NaiCharacterPrompt, ...]
    author: str
    collection: str
    source_entry_id: str

    def character_data(self) -> list[dict[str, str]]:
        return [{"label": c.label, "prompt": c.prompt, "negative": c.negative} for c in self.character_prompts]


def prompt_key(item: RandomNaiPrompt) -> tuple[str, tuple[str, ...]]:
    def normalized(text: str) -> str:
        return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).lower()).strip()

    return normalized(item.positive), tuple(normalized(c.prompt) for c in item.character_prompts)


def normalize_pool(value: str | None) -> str:
    """Return a supported pool id; anything unknown falls back to SFW."""
    text = str(value or "").strip().lower()
    return text if text in POOLS else "sfw"


@lru_cache(maxsize=2)
def load_random_nai_prompts(model: str) -> tuple[RandomNaiPrompt, ...]:
    if model not in MODEL_FILES:
        raise ValueError("不支持的随机 NAI 提示词版本")
    label = MODEL_LABELS[model] + " 随机提示词"
    rows: list[dict] = []
    for file in MODEL_FILES[model]:
        payload = read_versioned_json(data_path() / file, label)
        part = read_nonempty_list(payload, "items", label)
        if payload.get("model") != model or type(payload.get("count")) is not int or payload["count"] != len(part):
            raise PromptDataError(f"{label}版本或数量不一致")
        rows.extend(part)
    if len(rows) > 2000:
        raise PromptDataError(f"{label}版本或数量不一致")
    return _build_items(rows, model, label)


@lru_cache(maxsize=4)
def load_random_nai_nsfw_prompts(model: str, data_dir: str = "") -> tuple[RandomNaiPrompt, ...]:
    """Load the downloaded NSFW pack; never falls back to the SFW pool."""
    from . import nsfw_pack

    if model not in MODEL_FILES:
        raise ValueError("不支持的随机 NAI 提示词版本")
    label = MODEL_LABELS[model] + " NSFW 随机提示词"
    if not str(data_dir or "").strip():
        raise PromptDataError("NSFW 提示词包尚未下载，请先在 Web 预设管理中下载")
    try:
        rows = nsfw_pack.load_pool(data_dir, model)
    except nsfw_pack.NsfwPackError as exc:
        raise PromptDataError(str(exc)) from exc
    if not rows:
        raise PromptDataError(f"{label}为空")
    return _build_items(rows, model, label)


def configure_data_path(path: Path | str | None) -> None:
    global _ACTIVE_PATH
    _ACTIVE_PATH = Path(path) if path else None
    clear_random_nai_cache()


def data_path() -> Path:
    if DATA_PATH != _BUNDLED_DATA_PATH:
        return DATA_PATH
    return _ACTIVE_PATH or DATA_PATH


def ensure_sfw_available(data_dir: str) -> Path:
    from ..core import prompt_pack
    resolved = prompt_pack.require_or_start(data_dir, "random_nai_sfw")
    configure_data_path(resolved)
    return resolved


def _build_items(rows: list[dict], model: str, label: str) -> tuple[RandomNaiPrompt, ...]:
    items = []
    ids: set[str] = set()
    keys = set()
    for row in rows:
        if (not isinstance(row, Mapping)
                or any(not isinstance(row.get(key), str) for key in ("id", "title", "positive", "negative"))
                or any(not row[key].strip() for key in ("id", "title", "positive"))
                or row["id"] in ids or not isinstance(row.get("character_prompts"), list)
                or not isinstance(row.get("source"), Mapping)):
            raise PromptDataError(f"{label}字段错误或编号重复")
        characters = []
        for character in row["character_prompts"]:
            if not isinstance(character, Mapping) or any(not isinstance(character.get(key), str) for key in ("label", "prompt", "negative")):
                raise PromptDataError(f"{label}角色分区格式错误")
            characters.append(NaiCharacterPrompt(character["label"], character["prompt"], character["negative"]))
        source = row["source"]
        if any(not isinstance(source.get(key), str) for key in ("author", "collection", "entry_id")):
            raise PromptDataError(f"{label}来源格式错误")
        item = RandomNaiPrompt(row["id"], model, row["title"], row["positive"], row["negative"],
            tuple(characters), source["author"], source["collection"], source["entry_id"])
        key = prompt_key(item)
        if key in keys:
            raise PromptDataError(f"{label}提示词重复")
        keys.add(key)
        ids.add(item.id)
        items.append(item)
    return tuple(items)


def clear_random_nai_cache() -> None:
    load_random_nai_prompts.cache_clear()
    load_random_nai_nsfw_prompts.cache_clear()
    _sfw_candidates.cache_clear()


def parse_random_nai_count(message: str, maximum: int, command: str) -> int:
    remaining, count = extract_command_count(str(message).strip().lstrip(":：").strip(), maximum,
        allow_attached=True, allow_trailing=True)
    if remaining.strip():
        raise ValueError(f"用法：/{command} [数量]，或 /{command} -c 数量。")
    return count


def _sfw_data_complete(path: Path) -> bool:
    for name in ("random_nai45_1.json", "random_nai45_2.json", "random_nai5_1.json", "random_nai5_2.json"):
        marker = path / name
        if not marker.is_file():
            return False
    return True


# A conservative tag screen, not an image safety guarantee. Never inspect
# negative captions, which commonly list exactly the terms being excluded.
_EXPLICIT_TAG = re.compile(
    r"\b(?:nsfw|uncensored|explicit|porn(?:ographic|ography)?|nude|naked|nudity|topless|bottomless|"
    r"nipples?|areolae?|genitals?|penis|pussy|vagina|anus|breasts out|sex|intercourse|"
    r"fellatio|blowjob|masturbation|orgasm|ejaculation|cum|dildo|penetration)\b"
    r"|裸体|全裸|露点|露乳|乳头|性器官|性交|色情"
)
_WEIGHT = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+))\s*::|::")


def _has_explicit_positive(text: str) -> bool:
    text = unicodedata.normalize("NFKC", text).casefold().replace("_", " ")
    if not _EXPLICIT_TAG.search(text):
        return False
    # A positive subgroup inside a negative/zero-weight group is still excluded.
    enabled = [True]
    start = 0
    for marker in _WEIGHT.finditer(text):
        if enabled[-1] and _EXPLICIT_TAG.search(text, start, marker.start()):
            return True
        if marker[1] is not None:
            enabled.append(enabled[-1] and float(marker[1]) > 0)
        elif len(enabled) > 1:
            enabled.pop()
        start = marker.end()
    return enabled[-1] and bool(_EXPLICIT_TAG.search(text, start))


@lru_cache(maxsize=2)
def _sfw_candidates(items: tuple[RandomNaiPrompt, ...]) -> tuple[RandomNaiPrompt, ...]:
    return tuple(item for item in items if not _has_explicit_positive(item.positive)
                 and not any(_has_explicit_positive(c.prompt) for c in item.character_prompts))


def sample_random_nai_prompts(model: str, count: int, pool: str = "sfw", data_dir: str = "") -> tuple[RandomNaiPrompt, ...]:
    pool = normalize_pool(pool)
    if pool == "nsfw":
        items = load_random_nai_nsfw_prompts(model, data_dir)
    else:
        if data_dir and not _sfw_data_complete(data_path()):
            ensure_sfw_available(data_dir)
        try:
            items = _sfw_candidates(load_random_nai_prompts(model))
        except PromptDataError as exc:
            if data_dir:
                from ..core import prompt_pack
                raise prompt_pack.PromptPackError(
                    prompt_pack.corrupt_pack_message(data_dir, "random_nai_sfw", exc)
                ) from exc
            raise
    if not items:
        raise PromptDataError(f"{MODEL_LABELS[model]} {POOL_LABELS[pool]}池没有可用提示词，请检查提示词包。")
    if count < 1 or count > len(items):
        raise ValueError(f"该版本仅有 {len(items)} 条提示词，请减少数量。")
    return tuple(random.sample(items, count))


def format_random_nai_prompt(item: RandomNaiPrompt) -> str:
    lines = ["正向提示词：", item.positive, "", "负向提示词：", item.negative or "来源未提供。"]
    for index, character in enumerate(item.character_prompts, 1):
        lines.extend(["", f"角色 {index}（{character.label or '无标签'}）正向：", character.prompt or "来源未提供。",
            "", f"角色 {index} 负向：", character.negative or "来源未提供。"])
    return "\n".join(lines)
