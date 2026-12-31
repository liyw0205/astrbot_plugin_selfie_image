"""Offline Danbooru character library for Anima prompts.

Adapted from Vincent54122/anima-tagger (MIT License, ``tools/_character_tagdb.py``
and ``tools/char_lookup.py``) and reduced to pure standard-library readers so
the plugin does not need numpy, tokenizers or onnxruntime.  The data files are
an optional release pack (``anima_characters``) downloaded on first use.
"""

from __future__ import annotations

import array
import ast
import gzip
import json
import re
import struct
import sys
import threading
import zipfile
from pathlib import Path
from typing import Any, Iterable, Mapping

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - standalone validation
    import logging
    logger = logging.getLogger(__name__)

PACK = "anima_characters"
DATA_FILES = ("meta.json", "characters.json.gz", "tags.json.gz", "character_tags.npz")
LICENSE_FILE = "LICENSE"

# Per-field pickiness for character presets, copied from anima-tagger:
# (minimum % of the character's pictures, minimum share of the field's most
# common tag, maximum number of tags)
PRESET_RULES = {
    "subject": (30, 0.0, 2),
    "hair": (28, 0.0, 5),
    "eyes": (28, 0.0, 2),
    "body": (30, 0.0, 4),
    "outfit": (15, 0.40, 3),
    "top": (10, 0.30, 8),
    "bottom": (10, 0.35, 4),
    "legwear": (10, 0.35, 4),
    "accessories": (10, 0.30, 6),
    "expression": (20, 0.0, 1),
    "pose": (15, 0.0, 2),
    "view": (15, 0.0, 1),
    "background": (15, 0.0, 2),
}
PRESET_FALLBACK_PERCENT = {"hair": 8, "eyes": 8}
IDENTITY_SLOTS = ("subject", "character", "hair", "eyes", "body")
DEFAULT_OUTFIT_SLOTS = ("outfit", "top", "bottom", "legwear", "accessories")
MAX_QUERY_LENGTH = 80
MAX_MENTIONS = 3

_WEIGHT = re.compile(r"^\((.+):\s*-?\d*\.?\d+\)$")
_WORD = re.compile(r"[a-z0-9][a-z0-9_'()\-]*")
_NPY_DTYPES = {"<u4": "I", "<u2": "H", "|u1": "B", "<u1": "B", "<i4": "i", "<i2": "h"}

_LOCK = threading.RLock()
_ACTIVE_PATH: Path | None = None
_CACHE: dict[str, "CharacterDB"] = {}


class CharacterLibraryError(RuntimeError):
    """The optional character library is missing or unreadable."""


def data_path() -> Path | None:
    """Directory currently used by readers, or None when detached."""
    return _ACTIVE_PATH


def configure_data_path(path: str | Path | None) -> None:
    """Point readers at an installed pack directory (or detach)."""
    global _ACTIVE_PATH
    _ACTIVE_PATH = Path(path) if path else None


def clear_cache() -> None:
    """Forget parsed databases after an install/remove."""
    global _CACHE
    with _LOCK:
        _CACHE = {}


def _installed(data_dir: str | Path) -> Path | None:
    directory = Path(data_dir)
    if not all((directory / name).is_file() for name in DATA_FILES):
        return None
    return directory


def _ready_directory(data_dir: str | Path) -> Path | None:
    """Return an installed library directory without starting a download."""
    active = data_path()
    if active is not None and _installed(active) is not None:
        return active
    if not str(data_dir or "").strip():
        return None
    try:
        from ..core import prompt_pack
        resolved = prompt_pack.data_dir_for(PACK, data_dir)
    except Exception:
        resolved = None
    return _installed(resolved) if resolved is not None else None


def ensure(data_dir: str | Path, *, start_download: bool = True) -> tuple[Path | None, str]:
    """Return a usable library directory; begin the pack download when missing.

    The second element is ``"ready"``, ``"downloading"`` or ``"unavailable"``.
    A missing library never blocks the Anima prompt flow: it only enriches it.
    """
    resolved = data_path()
    if resolved is not None and all((resolved / name).is_file() for name in DATA_FILES):
        return resolved, "ready"
    if not start_download or not str(data_dir or "").strip():
        return None, "unavailable"
    try:
        from ..core import prompt_pack
        resolved = prompt_pack.require_or_start(data_dir, PACK)
    except Exception as exc:
        state = "unavailable"
        try:
            task = prompt_pack.task_snapshot(PACK)
            if isinstance(task, Mapping) and task.get("status") in {"queued", "running"}:
                state = "downloading"
        except Exception:
            pass
        if state == "unavailable":
            logger.info("[SelfieImage] Anima 角色库暂不可用，先按无角色库继续: %s", exc)
        else:
            logger.info("[SelfieImage] Anima 角色库首次下载已开始")
        return None, state
    return _installed(resolved), "ready"


def _normalize(value: str) -> str:
    text = str(value or "").strip()
    match = _WEIGHT.match(text)
    if match:
        text = match.group(1)
    text = text.replace("\\(", "(").replace("\\)", ")")
    return re.sub(r"\s+", "_", text.strip().lower())


def fmt_tag(tag: str) -> str:
    """Format a database tag the way Anima prompts expect: lowercase, spaces."""
    text = str(tag or "").strip().replace("\\(", "(").replace("\\)", ")")
    return " ".join(text.replace("_", " ").split()).lower()


def _match_rank(name: str, query: str, tokens: list[str]) -> int:
    index = name.find(query)
    if index == 0 or (index > 0 and name[index - 1] in "_(-/:"):
        return 0
    if index > 0:
        return 1
    if len(tokens) > 1 and all(token in name for token in tokens):
        return 1
    return -1


def _match(name: str, aliases: Iterable[str], query: str, tokens: list[str]) -> tuple[int, str | None]:
    rank = _match_rank(name, query, tokens)
    if rank < 0:
        for alias in aliases:
            if alias.startswith(query):
                return 0, alias
    return rank, None


def _read_npy(archive: zipfile.ZipFile, member: str, expected: str) -> array.array:
    raw = archive.read(member)
    if raw[:6] != b"\x93NUMPY":
        raise CharacterLibraryError(f"角色库数据格式异常：{member}")
    major = raw[6]
    if major == 1:
        header_len = struct.unpack_from("<H", raw, 8)[0]
        header_start, payload_start = 10, 10 + header_len
    else:
        header_len = struct.unpack_from("<I", raw, 8)[0]
        header_start, payload_start = 12, 12 + header_len
    header = ast.literal_eval(raw[header_start:payload_start].decode("latin1"))
    if not isinstance(header, Mapping) or header.get("descr") != expected:
        raise CharacterLibraryError(f"角色库数据类型不符：{member}")
    if header.get("fortran_order"):
        raise CharacterLibraryError(f"角色库数据顺序不符：{member}")
    typecode = _NPY_DTYPES.get(str(header.get("descr")))
    if typecode is None:
        raise CharacterLibraryError(f"角色库数据类型不支持：{member}")
    values = array.array(typecode)
    values.frombytes(raw[payload_start:])
    if sys.byteorder == "big":
        values.byteswap()
    shape = header.get("shape") or (len(values),)
    if len(shape) != 1 or shape[0] != len(values):
        raise CharacterLibraryError(f"角色库数据尺寸不符：{member}")
    return values


class CharacterDB:
    """Character lookup plus the common-look slots of anima-tagger."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        self._lock = threading.RLock()
        self._loaded = False
        self.characters: list[list[Any]] = []
        self.char_id: dict[str, int] = {}
        self.alias_id: dict[str, int] = {}
        self.char_aliases: list[tuple[str, ...]] = []
        self.tags: list[tuple[str, int, int, float]] = []
        self.tag_id: dict[str, int] = {}
        self.field_ids: list[str] = []
        self.field_index: dict[str, int] = {}
        self.soft: set[int] = set()
        self.implies: dict[int, set[int]] = {}
        self.colors: tuple[str, ...] = ()
        self.groups: dict[str, dict[str, Any]] = {}
        self.group_of: dict[int, str] = {}
        self.series: list[tuple[str, int]] = []
        self.by_field: dict[str, list[int]] = {}
        self.c_indptr: array.array = array.array("I")
        self.c_tags: array.array = array.array("H")
        self.c_pct: array.array = array.array("B")
        self.meta: dict[str, Any] = {}

    # --------------------------------------------------------------- loading
    def load(self) -> "CharacterDB":
        if self._loaded:
            return self
        with self._lock:
            if self._loaded:
                return self
            try:
                with gzip.open(self.directory / "tags.json.gz", "rt", encoding="utf8") as handle:
                    meta = json.load(handle)
                with gzip.open(self.directory / "characters.json.gz", "rt", encoding="utf8") as handle:
                    characters = json.load(handle)
                with zipfile.ZipFile(self.directory / "character_tags.npz") as archive:
                    indptr = _read_npy(archive, "indptr.npy", "<u4")
                    tags = _read_npy(archive, "tags.npy", "<u2")
                    percent = _read_npy(archive, "percent.npy", "|u1")
            except (OSError, ValueError, KeyError, zipfile.BadZipFile, CharacterLibraryError) as exc:
                raise CharacterLibraryError(f"Anima 角色库读取失败：{exc}") from exc
            self.meta = _load_meta(self.directory / "meta.json")
            self.field_ids = [field["id"] for field in meta["fields"]]
            self.field_index = {field_id: index for index, field_id in enumerate(self.field_ids)}
            self.tags = [tuple(tag) for tag in meta["tags"]]
            self.tag_id = {tag[0]: index for index, tag in enumerate(self.tags)}
            self.by_field = {field_id: [] for field_id in self.field_ids}
            for index, tag in enumerate(self.tags):
                self.by_field.setdefault(self.field_ids[int(tag[1])], []).append(index)
            self.implies = {int(key): set(value) for key, value in meta.get("implies", {}).items()}
            self.soft = {int(value) for value in meta.get("soft", ())}
            self.colors = tuple(f"{color}_" for color in meta.get("colors", ()))
            self.groups = {
                name: {"tags": list(group["tags"]), "multi": set(group.get("multi") or ())}
                for name, group in meta.get("groups", {}).items()
            }
            self.group_of = {
                tag_id: name for name, group in self.groups.items() for tag_id in group["tags"]
            }
            self.series = [tuple(row) for row in meta.get("series", ())]
            self.characters = characters
            self.char_id = {row[0]: index for index, row in enumerate(characters)}
            self.char_aliases = [tuple(row[3] or ()) for row in characters]
            self.alias_id = {}
            for index, (name, _count, _series, aliases, _clean) in enumerate(characters):
                for alias in aliases or ():
                    normalized = _normalize(alias)
                    if normalized:
                        self.alias_id.setdefault(normalized, index)
            if len(indptr) != len(characters) + 1:
                raise CharacterLibraryError("角色库索引与角色数量不一致")
            if len(tags) != len(percent):
                raise CharacterLibraryError("角色库标签与占比长度不一致")
            self.c_indptr, self.c_tags, self.c_pct = indptr, tags, percent
            self._loaded = True
        return self

    # -------------------------------------------------------------- lookups
    def _char_pairs(self, index: int) -> list[tuple[int, int]]:
        start, end = int(self.c_indptr[index]), int(self.c_indptr[index + 1])
        return list(zip(self.c_tags[start:end], self.c_pct[start:end]))

    def _char_field_tags(self, index: int) -> dict[str, list[tuple[int, int]]]:
        fields: dict[str, list[tuple[int, int]]] = {}
        for tag_id, percent in self._char_pairs(index):
            field = self.field_ids[self.tags[tag_id][1]]
            fields.setdefault(field, []).append((tag_id, percent))
        return fields

    def _dedupe(self, tag_ids: Iterable[int]) -> list[int]:
        implied: set[int] = set()
        for tag_id in tag_ids:
            implied |= self.implies.get(tag_id, set())
        return [tag_id for tag_id in tag_ids if tag_id not in implied]

    def _is_colour_variant(self, tag_id: int, parent_id: int) -> bool:
        name, parent = self.tags[tag_id][0], self.tags[parent_id][0]
        return name.endswith("_" + parent) and name[: -len(parent)] in self.colors

    def _subject_order(self, tag_id: int) -> int:
        if self.group_of.get(tag_id) == "subject":
            return 0
        return 1 if self.tags[tag_id][0] == "solo" else 2

    def _select(self, field: str, items: list[tuple[int, int]], min_percent: int | None = None) -> list[int]:
        min_pct, relative, max_tags = PRESET_RULES[field]
        if min_percent is not None:
            min_pct = min(min_pct, min_percent)
        percent = {tag_id: value for tag_id, value in items if tag_id not in self.soft}
        candidates = [tag_id for tag_id, value in percent.items() if value >= min_pct]
        by_group: dict[str, list[int]] = {}
        for tag_id in candidates:
            group = self.group_of.get(tag_id)
            if group:
                by_group.setdefault(group, []).append(tag_id)
        drop: set[int] = set()
        for group, members in by_group.items():
            members.sort(key=lambda tag_id: (-percent[tag_id], tag_id))
            best = members[0]
            for tag_id in members[1:]:
                if best in self.implies.get(tag_id, ()) and percent[tag_id] >= 0.5 * percent[best]:
                    best = tag_id
            keep = [best]
            if self.groups[group]["multi"] & set(candidates):
                keep += [
                    tag_id for tag_id in members
                    if tag_id != best
                    and best not in self.implies.get(tag_id, ())
                    and tag_id not in self.implies.get(best, ())
                    and percent[tag_id] >= 0.4 * percent[best]
                ][:1]
            drop |= set(members) - set(keep)
        candidates = [tag_id for tag_id in candidates if tag_id not in drop]
        dropped: set[int] = set()
        variants_of: dict[int, list[int]] = {}
        for tag_id in candidates:
            for parent in self.implies.get(tag_id, ()):
                if parent in percent and percent[tag_id] < 0.2 * percent[parent]:
                    dropped.add(tag_id)
                elif self._is_colour_variant(tag_id, parent):
                    variants_of.setdefault(parent, []).append(tag_id)
        for variants in variants_of.values():
            variants = sorted((tag_id for tag_id in variants if tag_id not in dropped),
                              key=lambda tag_id: (-percent[tag_id], tag_id))
            dropped |= {
                tag_id for tag_id in variants[1:] if percent[tag_id] < 0.75 * percent[variants[0]]
            }
        candidates = self._dedupe([tag_id for tag_id in candidates if tag_id not in dropped])
        if candidates:
            top = max(percent[tag_id] for tag_id in candidates)
            candidates = [
                tag_id for tag_id in candidates if percent[tag_id] >= relative * top
            ]
        candidates.sort(key=lambda tag_id: (self.group_of.get(tag_id) != "subject", -percent[tag_id], tag_id))
        return candidates[:max_tags]

    def character_preset(self, name: str):
        """The usual look of a character, or None when unknown."""
        index = self.char_id.get(_normalize(name))
        if index is None:
            return None
        row = self.characters[index]
        per_field = self._char_field_tags(index)
        fields: dict[str, list[str]] = {"character": [row[0], row[2]] if row[2] else [row[0]]}
        for field in self.field_ids:
            if field == "character":
                continue
            items = per_field.get(field, [])
            picked = self._select(field, items)
            if not picked and field in PRESET_FALLBACK_PERCENT:
                picked = self._select(field, items, PRESET_FALLBACK_PERCENT[field])
            if field == "subject":
                solo = self.tag_id["solo"]
                picked = sorted(picked + ([solo] if solo not in picked else []), key=self._subject_order)
            fields[field] = [self.tags[tag_id][0] for tag_id in picked]
        return {"character": row[0], "series": row[2], "count": row[1], "fields": fields}

    def search_characters(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        text = _normalize(query)
        if not text:
            return []
        tokens = [token for token in text.split("_") if token]
        found = []
        for index, row in enumerate(self.characters):
            rank, alias = _match(row[0], self.char_aliases[index], text, tokens)
            if rank >= 0:
                found.append((rank, -int(row[1]), index, alias))
        found.sort(key=lambda item: (item[0], item[1], item[2]))
        return [
            {
                "tag": fmt_tag(self.characters[index][0]),
                "raw_tag": self.characters[index][0],
                "series": fmt_tag(self.characters[index][2]) if self.characters[index][2] else "",
                "count": self.characters[index][1],
                "alias": alias,
            }
            for _rank, _count, index, alias in found[:limit]
        ]

    def lookup(self, query: str, limit: int = 8) -> dict[str, Any]:
        """Return the char_lookup.py-compatible payload for one query."""
        self.load()
        raw = str(query or "").strip()[:MAX_QUERY_LENGTH]
        candidates = self.search_characters(raw, limit=limit)
        preset = self.character_preset(raw)
        if preset is None and candidates:
            preset = self.character_preset(candidates[0]["raw_tag"])
        if preset is None:
            return {"query": raw, "matched": None, "candidates": candidates}
        slots: dict[str, list[str]] = {}
        for field, tags in preset["fields"].items():
            if field == "character":
                normalized = [fmt_tag(preset["character"])]
            else:
                normalized = [fmt_tag(tag) for tag in tags if tag]
            if normalized:
                slots[field] = normalized
        identity: list[str] = []
        for slot in IDENTITY_SLOTS:
            for tag in slots.get(slot, ()):
                if tag not in identity:
                    identity.append(tag)
        outfit: list[str] = []
        for slot in DEFAULT_OUTFIT_SLOTS:
            for tag in slots.get(slot, ()):
                if tag not in outfit:
                    outfit.append(tag)
        core: list[str] = []
        for tag in identity + outfit:
            if tag not in core:
                core.append(tag)
        return {
            "query": raw,
            "matched": {
                "character": fmt_tag(preset["character"]),
                "raw_character": preset["character"],
                "series": fmt_tag(preset["series"]) if preset["series"] else "",
                "count": preset["count"],
            },
            "candidates": [
                {
                    "character": row["tag"],
                    "raw_character": row["raw_tag"],
                    "series": row["series"],
                    "count": row["count"],
                }
                for row in candidates
            ],
            "slots": slots,
            "identity_tags": identity,
            "default_outfit_tags": outfit,
            "core_tags": core,
        }

    def find_mentions(self, text: str, limit: int = MAX_MENTIONS) -> list[dict[str, Any]]:
        """Locate known characters named in ASCII text (requirements or source)."""
        self.load()
        words = _WORD.findall(str(text or "").lower())
        matches: list[dict[str, Any]] = []
        seen: set[int] = set()
        for start in range(len(words)):
            for size in range(1, 4):
                end = start + size
                if end > len(words):
                    break
                phrase = "_".join(words[start:end])
                index = self.char_id.get(phrase)
                if index is None:
                    index = self.alias_id.get(phrase)
                if index is None or index in seen:
                    continue
                seen.add(index)
                matches.append(self._preset_payload(index))
                if len(matches) >= limit:
                    return matches
        return matches

    def _preset_payload(self, index: int) -> dict[str, Any]:
        row = self.characters[index]
        preset = self.character_preset(row[0]) or {
            "character": row[0], "series": row[2], "count": row[1], "fields": {"character": [row[0]]},
        }
        slots: dict[str, list[str]] = {}
        for field, tags in preset["fields"].items():
            if field == "character":
                normalized = [fmt_tag(preset["character"])]
            else:
                normalized = [fmt_tag(tag) for tag in tags if tag]
            if normalized:
                slots[field] = normalized
        identity: list[str] = []
        for slot in IDENTITY_SLOTS:
            for tag in slots.get(slot, ()):
                if tag not in identity:
                    identity.append(tag)
        outfit: list[str] = []
        for slot in DEFAULT_OUTFIT_SLOTS:
            for tag in slots.get(slot, ()):
                if tag not in outfit:
                    outfit.append(tag)
        return {
            "matched": {
                "character": fmt_tag(preset["character"]),
                "series": fmt_tag(preset["series"]) if preset["series"] else "",
                "count": preset["count"],
            },
            "slots": slots,
            "identity_tags": identity,
            "default_outfit_tags": outfit,
        }


def _load_meta(path: Path) -> dict[str, Any]:
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _db_for(directory: str | Path) -> CharacterDB:
    key = str(Path(directory).resolve())
    with _LOCK:
        db = _CACHE.get(key)
        if db is None:
            db = CharacterDB(Path(key))
            _CACHE[key] = db
        return db


def lookup(data_dir: str | Path, query: str, limit: int = 8) -> dict[str, Any]:
    """Look up one character from the installed library; raises when missing."""
    directory = _installed(data_dir)
    if directory is None:
        path, state = ensure(data_dir)
        directory = path
        if directory is None:
            raise CharacterLibraryError(
                "Anima 角色库尚未下载完成" if state == "downloading" else "Anima 角色库暂不可用"
            )
    return _db_for(directory).lookup(query, limit=limit)


def match_character(data_dir: str | Path, query: str, limit: int = 8) -> dict[str, Any] | None:
    """Exact/alias match from an installed library, without starting a download."""
    directory = _ready_directory(data_dir)
    if directory is None or not str(query or "").strip():
        return None
    payload = _db_for(directory).lookup(query, limit=limit)
    if not payload.get("matched"):
        return None
    return payload


def find_mentions(data_dir: str | Path, text: str, limit: int = MAX_MENTIONS) -> list[dict[str, Any]]:
    """Character presets for names mentioned in ``text``; empty when unavailable."""
    directory = _installed(data_dir)
    if directory is None:
        path, _state = ensure(data_dir)
        if path is None:
            return []
        directory = path
    return _db_for(directory).find_mentions(text, limit=limit)


def character_context(data_dir: str | Path, text: str, limit: int = MAX_MENTIONS) -> tuple[list[dict[str, Any]], str]:
    """Return matched presets and the ensure() state for one Anima request."""
    directory, state = ensure(data_dir)
    if directory is None:
        return [], state
    return _db_for(directory).find_mentions(text, limit=limit), state


def format_anchor_notes(presets: Iterable[Mapping[str, Any]], *, limit: int = 14) -> str:
    """Build a compact, bounded anchor block for the LLM instruction."""
    lines: list[str] = []
    for preset in presets:
        matched = preset.get("matched") if isinstance(preset, Mapping) else None
        if not isinstance(matched, Mapping):
            continue
        character = str(matched.get("character") or "").strip()
        if not character:
            continue
        series = str(matched.get("series") or "").strip()
        label = f"- {character}" + (f"（{series}）" if series else "")
        identity = [str(tag) for tag in preset.get("identity_tags") or () if tag]
        outfit = [str(tag) for tag in preset.get("default_outfit_tags") or () if tag]
        if identity:
            label += "；身份/外观：" + ", ".join(identity[:limit])
        if outfit:
            label += "；常见服饰：" + ", ".join(outfit[:limit])
        lines.append(label)
    return "\n".join(lines)


def anchor_context(
    data_dir: str | Path, text: str, limit: int = MAX_MENTIONS,
) -> tuple[str, list[dict[str, Any]], str]:
    """Return (instruction notes, matched characters, library state) for one request."""
    presets, state = character_context(data_dir, text, limit=limit)
    notes = format_anchor_notes(presets)
    characters = []
    for preset in presets:
        matched = preset.get("matched") if isinstance(preset, Mapping) else None
        if isinstance(matched, Mapping):
            characters.append({
                "character": str(matched.get("character") or ""),
                "series": str(matched.get("series") or ""),
                "count": int(matched.get("count") or 0),
            })
    return notes, characters, state


def annotate_result(
    result: Mapping[str, Any] | Any,
    data_dir: str | Path,
    *,
    state: str = "",
    anchors: Iterable[str] = (),
) -> Mapping[str, Any] | Any:
    """Attach library metadata to a parsed Anima result (dict only)."""
    if not isinstance(result, dict):
        return result
    if state:
        result["character_library"] = state
    anchor_names = [str(name) for name in anchors if name]
    if anchor_names:
        result["character_anchors"] = anchor_names
    character = str(result.get("character") or "").strip()
    match = match_character(data_dir, character) if character else None
    if match:
        matched = match.get("matched") or {}
        result["character_library_match"] = {
            "character": str(matched.get("character") or ""),
            "series": str(matched.get("series") or ""),
            "identity_tags": [str(tag) for tag in match.get("identity_tags") or ()],
        }
    return result


def merged_text(*parts: str) -> str:
    return "\n".join(part for part in (str(item or "") for item in parts) if part.strip())
