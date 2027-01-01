"""Persistent reverse-prompt history storage, permissions, and service helpers (P3-B).

This module is self-contained and is called by the plugin entry point and Web
controllers.  It never stores image bytes or base64 in the JSON file: only
cache-relative references inside the plugin image cache (``image_cache``).

Suggested dashboard HTML wiring (insert by lead into ``index.source.html``):

Button (e.g. in the prompt / test toolbar or records header):

    <button type="button" class="secondary" id="openReverseHistoryBtn" onclick="openReverseHistoryDrawer()">反推历史</button>

Optional inline panel container (only needed when embedding the panel on a page
without opening the modal drawer):

    <div id="reverseHistoryPanel" class="reverse-history-panel" data-inline="1">
      <div class="between"><h2>反推历史</h2><button type="button" class="secondary" onclick="loadReverseHistory(1)">刷新</button></div>
      <div class="rh-filters">
        <input id="rhKeyword" type="search" placeholder="搜索作品、角色或提示词" onkeydown="if(event.key==='Enter')loadReverseHistory(1)">
        <select id="rhSourceType" onchange="loadReverseHistory(1)">
          <option value="">全部来源</option><option value="自家生成图">自家生成图</option>
          <option value="上传图片">上传图片</option><option value="引用文字">引用文字</option>
        </select>
        <select id="rhFormat" onchange="loadReverseHistory(1)">
          <option value="">全部格式</option><option value="nai">NAI</option>
          <option value="anima">Anima</option><option value="plain">中文描述</option>
        </select>
        <button type="button" class="secondary" onclick="loadReverseHistory(1)">筛选</button>
        <button type="button" class="secondary" id="rhCompareBtn" onclick="openReverseCompare()" disabled>对比所选 (0)</button>
      </div>
      <div id="reverseHistoryStatus" class="status rh-status" aria-live="polite"></div>
      <div id="reverseHistoryList" class="rh-list"></div>
      <div id="reverseHistoryPager" class="actions rh-pager"></div>
    </div>

Modal drawer HTML (recommended — works out of the box with openReverseHistoryDrawer):

    <div id="reverseHistoryModal" class="modal-mask rh-modal-mask" role="dialog" aria-modal="true" aria-labelledby="reverseHistoryTitle" hidden onclick="if(event.target===this)closeReverseHistoryDrawer()">
      <div class="modal rh-modal">
        <div class="between rh-modal-head">
          <h2 id="reverseHistoryTitle">反推历史</h2>
          <button type="button" class="secondary" onclick="closeReverseHistoryDrawer()" aria-label="关闭反推历史">关闭</button>
        </div>
        <div class="modal-body rh-modal-body">
          <div class="rh-filters">
            <input id="rhKeyword" type="search" placeholder="搜索作品、角色或提示词" aria-label="搜索反推历史" onkeydown="if(event.key==='Enter')loadReverseHistory(1)">
            <select id="rhSourceType" aria-label="来源类型" onchange="loadReverseHistory(1)">
              <option value="">全部来源</option><option value="自家生成图">自家生成图</option>
              <option value="上传图片">上传图片</option><option value="引用文字">引用文字</option>
            </select>
            <select id="rhFormat" aria-label="提示词格式" onchange="loadReverseHistory(1)">
              <option value="">全部格式</option><option value="nai">NAI</option>
              <option value="anima">Anima</option><option value="plain">中文描述</option>
            </select>
            <button type="button" class="secondary" onclick="loadReverseHistory(1)">筛选</button>
            <button type="button" class="secondary" id="rhCompareBtn" onclick="openReverseCompare()" disabled>对比所选 (0)</button>
          </div>
          <div id="reverseHistoryStatus" class="status rh-status" aria-live="polite"></div>
          <div id="reverseHistoryList" class="rh-list"></div>
          <div id="reverseHistoryPager" class="actions rh-pager"></div>
        </div>
      </div>
    </div>
    <div id="reverseCompareModal" class="modal-mask rh-modal-mask" role="dialog" aria-modal="true" aria-labelledby="reverseCompareTitle" hidden onclick="if(event.target===this)this.classList.remove('show'),this.hidden=true">
      <div class="modal rh-modal rh-compare-modal">
        <div class="between rh-modal-head"><h2 id="reverseCompareTitle">对比结果</h2><button type="button" class="secondary" onclick="closeReverseCompare()">关闭</button></div>
        <div class="modal-body" id="reverseCompareBody"></div>
      </div>
    </div>

Source include directives (note: ``.css`` directives belong inside a ``<style>`` tag):

    <style><!-- dashboard-source: reverse_history.css --></style>
    <!-- inside the main inline <script> block, before bootstrap.js: -->
    <!-- dashboard-source: reverse_history.js -->
"""

from __future__ import annotations

import copy
import json
import os
import re
import secrets
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from ..core.utils import (
    event_group_id,
    event_user_id,
    normalize_cache_path,
    redact_sensitive_text,
    resolve_cache_path,
    save_json_file,
)

DEFAULT_MAX_ITEMS = 500
DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
MAX_TEXT_LENGTH = 20000
HISTORY_FILENAME = "reverse_prompt_history.json"

# Per-plugin locks keep concurrent async-to-thread writers serialized without
# sharing state across separate plugin instances in tests.
_STORE_LOCKS: dict[int, threading.RLock] = {}
_STORE_LOCKS_GUARD = threading.Lock()

_UNKNOWN_TOKENS = {"", "unknown", "n/a", "none", "null", "未知", "未确定", "无法确认", "无法确认 / 不适用", "原创", "不适用"}

WORK_LABELS = ("作品", "出处", "来源作品", "所属作品", "work")
CHAR_LABELS = ("角色", "人物", "角色名", "人物角色", "character")
# Conservative, explicit-label extraction only (never guess names from prose).
_LABEL_VALUE_RE = re.compile(
    r"(?:^|[\n；;])\s*(?:作品来源|作品名称|所属作品|出处作品|作品|出处|work)\s*[：:]\s*([^\n；;]{1,80})",
    re.IGNORECASE,
)
_WORK_SOURCE_RE = re.compile(r"^(?:影视|动漫|游戏)\s*《([^》\n]{1,80})》")
_CHAR_LABEL_RE = re.compile(
    r"(?:^|[\n；;])\s*(?:角色名称|人物角色|角色名|角色|人物|character)\s*[：:]\s*([^\n]{1,120})",
    re.IGNORECASE,
)
_UNCERTAIN_HINT_RE = re.compile(
    r"(不确定|无法确认|未能确认|角色不明|疑似|可能为|可能是|未确定|unknown|uncertain|guess)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Locking and JSON persistence
# ---------------------------------------------------------------------------


def _plugin_lock(plugin: Any) -> threading.RLock:
    key = id(plugin)
    with _STORE_LOCKS_GUARD:
        lock = _STORE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STORE_LOCKS[key] = lock
        return lock


def _data_dir(plugin: Any) -> str:
    return str(getattr(plugin, "data_dir", "") or "").strip()


def history_file_path(plugin: Any) -> str:
    root = _data_dir(plugin)
    return os.path.join(root, HISTORY_FILENAME) if root else ""


def _max_items(plugin: Any) -> int:
    cfg = getattr(plugin, "config", None)
    for source in (cfg, plugin):
        if source is None:
            continue
        value = None
        if isinstance(source, Mapping):
            value = source.get("reverse_history_max_items")
        else:
            value = getattr(source, "reverse_history_max_items", None)
            image_cfg = getattr(source, "image", None)
            if value is None and isinstance(image_cfg, Mapping):
                value = image_cfg.get("reverse_history_max_items")
        try:
            if value is not None and int(value) > 0:
                return max(1, min(10000, int(value)))
        except (TypeError, ValueError):
            pass
    return DEFAULT_MAX_ITEMS


def _read_rows_unlocked(plugin: Any) -> list[dict[str, Any]]:
    cached = getattr(plugin, "_reverse_history_rows_cache", None)
    path = history_file_path(plugin)
    if isinstance(cached, list) and getattr(plugin, "_reverse_history_cache_path", "") == path:
        return copy.deepcopy(cached)
    rows: list[dict[str, Any]] = []
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            raw = payload.get("records") if isinstance(payload, Mapping) else payload
            if isinstance(raw, list):
                rows = [dict(item) for item in raw if isinstance(item, Mapping)]
        except (OSError, ValueError):
            rows = []
    limit = _max_items(plugin)
    rows = rows[:limit]
    try:
        setattr(plugin, "_reverse_history_rows_cache", copy.deepcopy(rows))
        setattr(plugin, "_reverse_history_cache_path", path)
    except Exception:
        pass
    return rows


def _write_rows_unlocked(plugin: Any, rows: list[dict[str, Any]]) -> None:
    path = history_file_path(plugin)
    if not path:
        raise ValueError("插件 data_dir 不可用，无法保存反推历史。")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Atomic write via temp file + os.replace (project's canonical helper).
    save_json_file(path, {"version": 1, "records": rows})
    setattr(plugin, "_reverse_history_rows_cache", copy.deepcopy(rows))
    setattr(plugin, "_reverse_history_cache_path", path)


# ---------------------------------------------------------------------------
# Field normalization and conservative work/character extraction
# ---------------------------------------------------------------------------


def _clean_text(value: Any, limit: int = MAX_TEXT_LENGTH) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if len(text) > limit:
        return text[:limit]
    return text


def _meaningful(value: Any) -> bool:
    text = str(value or "").strip()
    return bool(text) and text.lower() not in _UNKNOWN_TOKENS and text not in _UNKNOWN_TOKENS


def _clean_characters(value: Any) -> list[str]:
    if isinstance(value, str):
        parts = re.split(r"[,，、/;；\n]+", value)
        raw: list[Any] = parts
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        raw = list(value)
    else:
        return []
    out: list[str] = []
    for item in raw:
        text = _clean_text(item, 80)
        if _meaningful(text) and text not in out:
            out.append(text)
        if len(out) >= 16:
            break
    return out


def _normalize_character_prompts(raw: Any) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return rows
    for item in raw[:16]:
        if isinstance(item, Mapping):
            pos = item.get("prompt", item.get("positive", item.get("char_caption", "")))
            neg = item.get("negative_prompt", item.get("negative", item.get("char_negative", "")))
            extra = {
                key: _clean_text(val, 200)
                for key, val in item.items()
                if key not in {"prompt", "positive", "char_caption", "negative_prompt", "negative", "char_negative"}
                and isinstance(val, (str, int, float))
            }
        elif isinstance(item, str):
            pos, neg, extra = item, "", {}
        else:
            continue
        row: dict[str, Any] = {
            "prompt": _clean_text(pos, 6000),
            "negative_prompt": _clean_text(neg, 6000),
        }
        row.update(extra)
        if row["prompt"] or row["negative_prompt"]:
            rows.append(row)
    return rows


def _extract_from_summary_text(text: str) -> tuple[str, list[str], bool]:
    """Conservative regex extraction from model/user text.

    Returns (work, characters, uncertain).  Never invents names from unlabelled
    prose and keeps an uncertainty flag when names are absent or hedged.
    """
    work = ""
    characters: list[str] = []
    if not text:
        return work, characters, True
    match = _LABEL_VALUE_RE.search(text)
    if match:
        candidate = match.group(1).strip().strip("《》")
        wm = _WORK_SOURCE_RE.match("动漫《" + candidate + "》") if "《" in match.group(1) else None
        if wm:
            candidate = wm.group(1)
        if _meaningful(candidate) and "无法确认" not in candidate and "未知" not in candidate:
            work = candidate
    if not work:
        # Label like "作品来源：动漫《原神》" — pull the bracketed title only.
        src_match = re.search(r"作品来源\s*[：:]\s*[^\n]*?《([^》\n]{1,80})》", text)
        if src_match and _meaningful(src_match.group(1)):
            work = src_match.group(1).strip()

    cm = _CHAR_LABEL_RE.search(text)
    if cm:
        raw_chars = cm.group(1)
        # Strip parenthetical uncertainty note for names but remember hedging.
        uncertain_tail = bool(_UNCERTAIN_HINT_RE.search(raw_chars))
        cleaned = re.sub(r"[（(][^）)]*(?:不确定|无法确认|未确定|疑似|可能)[^）)]*[）)]", "", raw_chars)
        cleaned = cleaned.split("（")[0].split("(")[0]
        characters = _clean_characters(cleaned)
        if not characters and not uncertain_tail:
            characters = _clean_characters(raw_chars)
    uncertain = (not characters) or bool(_UNCERTAIN_HINT_RE.search(text)) or (not work and "原创" not in text)
    return work, characters, uncertain


def _determine_format(parsed: Mapping[str, Any], meta: Mapping[str, Any]) -> str:
    for candidate in (meta.get("format"), meta.get("prompt_format"), parsed.get("prompt_format")):
        text = str(candidate or "").strip().lower()
        if text in {"nai", "novelai"}:
            return "nai"
        if text == "anima":
            return "anima"
        if text in {"plain", "zh", "中文", "中文描述", "text"}:
            return "plain"
    source = str(parsed.get("prompt_source") or "").lower()
    if source in {"anima"} or (meta.get("anima") is True):
        return "anima"
    if parsed.get("negative_prompt") is not None or source == "metadata" or meta.get("nai") is True:
        return "nai"
    return "plain"


def _determine_source_type(parsed: Mapping[str, Any], meta: Mapping[str, Any], explicit: str, has_image: bool) -> str:
    explicit_text = str(explicit or "").strip()
    if explicit_text:
        return explicit_text[:40]
    meta_type = str(meta.get("source_type") or "").strip()
    # parsed["source_type"] is the *work origin* (影视/动漫/游戏/原创/未知), NOT
    # the image input category, so do not blindly reuse it as input source_type.
    if meta_type in {"自家生成图", "上传图片", "引用文字", "元数据读取", "引用图片"}:
        return meta_type
    prompt_source = str(parsed.get("prompt_source") or "").lower()
    if prompt_source == "metadata" or meta_type == "metadata":
        return "自家生成图" if meta.get("image_code") else ("上传图片" if has_image else "引用文字")
    if meta.get("image_code") or meta.get("from_own_generation"):
        return "自家生成图"
    if has_image:
        return "上传图片"
    return "引用文字"


def resolve_model_label(plugin: Any, *, nai: bool = False, anima: bool = False, text_only: bool = False, explicit: str = "") -> str:
    """Best-effort model label without modifying plugin state."""
    if str(explicit or "").strip():
        return str(explicit).strip()[:160]
    if not text_only:
        configured = str(getattr(getattr(plugin, "config", None), "image_reverse_prompt_model", "") or "").strip()
        if configured:
            return configured[:160]
    return "当前会话 LLM"


# ---------------------------------------------------------------------------
# Cache path helpers (references only, never image bytes)
# ---------------------------------------------------------------------------


def _cache_roots(plugin: Any) -> tuple[str, ...]:
    roots: list[str] = []
    generated = str(getattr(plugin, "generated_dir", "") or "").strip()
    if generated:
        roots.append(os.path.realpath(os.path.abspath(generated)))
    data_dir = _data_dir(plugin)
    if data_dir:
        roots.append(os.path.realpath(os.path.abspath(os.path.join(data_dir, "image_cache"))))
        roots.append(os.path.realpath(os.path.abspath(os.path.join(data_dir, "media_sources"))))
    return tuple(dict.fromkeys(root for root in roots if root))


def normalize_allowed_image_path(plugin: Any, path: Any) -> str:
    """Normalize a cache-relative path; reject escapes and foreign directories."""
    text = normalize_cache_path(path)
    if not text or "://" in text or "\x00" in text or text.startswith("/"):
        return ""
    if re.match(r"^[a-zA-Z]:/", text):
        return ""
    generated = str(getattr(plugin, "generated_dir", "") or "").strip()
    if not generated and _data_dir(plugin):
        generated = os.path.join(_data_dir(plugin), "image_cache")
    if not generated:
        return ""
    # Support paths written relative to data_dir (e.g. "image_cache/foo.png").
    candidates = [text]
    prefix = os.path.basename(os.path.abspath(generated)).replace("\\", "/")
    if text.startswith(prefix + "/"):
        candidates.insert(0, text[len(prefix) + 1 :])
    for candidate in candidates:
        try:
            abs_path = resolve_cache_path(generated, candidate)
        except ValueError:
            continue
        rel = normalize_cache_path(os.path.relpath(abs_path, os.path.abspath(generated)))
        if rel.startswith("../"):
            continue
        return rel
    return ""


def _sanitize_image_paths(plugin: Any, image_paths: Any) -> list[str]:
    if isinstance(image_paths, str):
        values: Sequence[Any] = [image_paths]
    elif isinstance(image_paths, Sequence):
        values = image_paths
    else:
        return []
    out: list[str] = []
    for item in values:
        rel = normalize_allowed_image_path(plugin, item)
        if rel and rel not in out:
            out.append(rel)
        if len(out) >= 4:
            break
    return out


def _load_image_bytes(plugin: Any, rel_path: str) -> Optional[bytes]:
    loader = getattr(plugin, "_load_cache_image_bytes", None)
    if callable(loader):
        try:
            loaded = loader(rel_path)
            if loaded and isinstance(loaded, tuple) and loaded[0]:
                return bytes(loaded[0])
        except Exception:
            pass
    generated = str(getattr(plugin, "generated_dir", "") or "").strip()
    if not generated and _data_dir(plugin):
        generated = os.path.join(_data_dir(plugin), "image_cache")
    try:
        abs_path = resolve_cache_path(generated, rel_path)
    except ValueError:
        return None
    try:
        with open(abs_path, "rb") as handle:
            data = handle.read()
        return data or None
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Permissions — aligned with PromptLookupMixin._prompt_record_allowed
# ---------------------------------------------------------------------------


def is_reverse_history_admin(plugin: Any, event: Any) -> bool:
    if event is None:
        return False
    checker = getattr(plugin, "_is_admin_event", None)
    if callable(checker):
        try:
            return bool(checker(event))
        except Exception:
            return False
    role = str(getattr(event, "role", "") or "").strip().lower()
    return role in {"admin", "owner"}


def reverse_history_record_allowed(plugin: Any, event: Any, record: Mapping[str, Any]) -> bool:
    """Match ``_prompt_record_allowed`` for chat-side lookup/rederive/draw.

    - Admin events: allowed (explicit admin rule in `_prompt_record_allowed`).
    - Normal users: must match ``user_id`` AND the session scope
      (``lookup_scope == context_session_key`` when present, else ``group_id``).
      When neither user_id nor lookup_scope exists on legacy rows, refuse.
    """
    if event is None or not isinstance(record, Mapping):
        return False
    if is_reverse_history_admin(plugin, event):
        return True
    user = event_user_id(event)
    if not user or user != str(record.get("user_id") or ""):
        return False
    scope = str(record.get("lookup_scope") or "")
    session_keyer = getattr(plugin, "_context_session_key", None)
    current_scope = str(session_keyer(event) if callable(session_keyer) else (getattr(event, "unified_msg_origin", "") or ""))
    if scope:
        return bool(current_scope) and scope == current_scope
    group = event_group_id(event)
    rec_group = str(record.get("group_id") or "")
    # Private records without scope must not leak into group contexts.
    if not group and not rec_group and current_scope:
        return False
    return rec_group == group and bool(group)


def get_reverse_history_record(
    plugin: Any, history_id: str, *, event: Any = None, is_admin: bool = False, include_paths: bool = True
) -> Optional[dict[str, Any]]:
    hid = _clean_text(history_id, 80)
    if not hid:
        return None
    lock = _plugin_lock(plugin)
    with lock:
        rows = _read_rows_unlocked(plugin)
    target = next((row for row in rows if str(row.get("id")) == hid), None)
    if target is None:
        return None
    if not (is_admin or is_reverse_history_admin(plugin, event)):
        if event is None or not reverse_history_record_allowed(plugin, event, target):
            return None
    return _public_record(plugin, target, include_paths=include_paths)


# ---------------------------------------------------------------------------
# Public service functions
# ---------------------------------------------------------------------------


def record_reverse_history(
    plugin: Any,
    event: Any = None,
    *,
    parsed_result: Any,
    model: str = "",
    elapsed_seconds: float = 0.0,
    source_type: str = "",
    image_paths: Any = None,
    image_code: str = "",
    raw_request_text: str = "",
    meta: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """Record one successful reverse/organize result and return the stored row.

    ``image_paths`` only accepts cache-relative references inside the plugin
    image cache.  Absolute paths or URLs are ignored (callers can save bytes to
    cache first and pass the returned relative path).
    """
    meta = dict(meta or {}) if isinstance(meta, Mapping) else {}
    if isinstance(parsed_result, Mapping):
        parsed: dict[str, Any] = dict(parsed_result)
    else:
        parsed = {"prompt": str(parsed_result or "")}

    positive = _clean_text(parsed.get("prompt", parsed.get("positive", "")), MAX_TEXT_LENGTH)
    negative = _clean_text(parsed.get("negative_prompt", parsed.get("negative", "")), MAX_TEXT_LENGTH)
    character_prompts = _normalize_character_prompts(parsed.get("character_prompts"))

    fmt = _determine_format(parsed, meta)
    has_image = bool(image_paths) or bool(image_code) or bool(meta.get("has_image"))
    rec_source_type = _determine_source_type(parsed, meta, source_type, has_image)

    # 1) Prefer structured fields already present in parsed_result.
    raw_work = parsed.get("work")
    work = _clean_text(raw_work, 120) if _meaningful(raw_work) else ""
    raw_char = parsed.get("characters", parsed.get("character", parsed.get("char", "")))
    characters = _clean_characters(raw_char)
    char_uncertain = bool(parsed.get("character_uncertain") or meta.get("character_uncertain"))

    # 2) Conservative fallback from explicit label lines in summary/prompt/extra text.
    outfit = _clean_text(parsed.get("outfit", parsed.get("extra_notes", "")), 2000)
    summary_text = "\n".join(
        part for part in (
            _clean_text(parsed.get("summary"), 2000),
            raw_request_text if not has_image else "",
            outfit if outfit != "不适用" else "",
        ) if part
    )
    extracted_work, extracted_chars, extracted_uncertain = _extract_from_summary_text(summary_text)
    if not work and extracted_work:
        work = extracted_work
    had_structured_chars = bool(characters)
    if not had_structured_chars and extracted_chars:
        characters = extracted_chars
        # Regex-extracted names come from loose text rather than the model's
        # structured `character` field — keep uncertainty explicit.
        char_uncertain = True
    if not characters:
        char_uncertain = True
    elif not had_structured_chars and extracted_uncertain:
        char_uncertain = True

    origin_label = str(parsed.get("source_type") or meta.get("work_source") or "").strip()
    summary_parts: list[str] = []
    style = _clean_text(parsed.get("style"), 30)
    if style and style != "未确定":
        summary_parts.append(f"风格：{style}")
    if origin_label and origin_label not in _UNKNOWN_TOKENS:
        summary_parts.append(f"来源：{origin_label}" + (f"《{work}》" if work and origin_label in {"影视", "动漫", "游戏"} else ""))
    elif work:
        summary_parts.append(f"作品：{work}")
    summary_parts.append("角色：" + ("、".join(characters) if characters else "无法确认"))
    if char_uncertain:
        summary_parts.append("角色存疑")
    extra_notes = outfit
    if meta.get("metadata_source"):
        extra_notes = (extra_notes + "\n" if extra_notes and extra_notes != "不适用" else "") + f"元数据来源：{meta['metadata_source']}"

    # Image code: explicit parameter > meta > saved reverse record.
    code = _clean_text(image_code or meta.get("image_code") or parsed.get("image_code"), 16).upper()
    prompt_source = str(parsed.get("prompt_source") or meta.get("prompt_source") or "")
    model_label = resolve_model_label(
        plugin,
        nai=(fmt == "nai"),
        anima=(fmt == "anima"),
        text_only=not has_image,
        explicit=model,
    )
    if prompt_source == "metadata" and not str(model).strip():
        model_label = "PNG 元数据（未调用模型）"
    try:
        elapsed = max(0.0, round(float(elapsed_seconds or 0.0), 3))
    except (TypeError, ValueError):
        elapsed = 0.0

    user_id = event_user_id(event) if event is not None else _clean_text(meta.get("user_id"), 80)
    group_id = event_group_id(event) if event is not None else _clean_text(meta.get("group_id"), 80)
    if event is not None:
        session_fn = getattr(plugin, "_context_session_key", None)
        lookup_scope = str(session_fn(event) if callable(session_fn) else (getattr(event, "unified_msg_origin", "") or "")).strip()
    else:
        lookup_scope = _clean_text(meta.get("lookup_scope"), 200)

    # Optional caller-provided forward-material session key (never fabricated).
    source_session_key = _clean_text(
        meta.get("source_session_key") or meta.get("session_key") or lookup_scope or group_id or user_id, 200,
    )

    clean_paths = _sanitize_image_paths(plugin, image_paths)
    uncertainty: dict[str, Any] = {"character": bool(char_uncertain)}
    if not work and origin_label != "原创":
        uncertainty["work"] = True

    entry = {
        "id": "rh_" + secrets.token_hex(8),
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "created_ts": round(time.time(), 3),
        "image_code": code,
        "source_type": rec_source_type,
        "input_type": "image" if (has_image or clean_paths) else "text",
        "work": work,
        "work_origin": origin_label if origin_label in {"影视", "动漫", "游戏", "原创", "未知"} else "",
        "characters": characters,
        "character": characters[0] if characters else "",
        "model": model_label,
        "elapsed_seconds": elapsed,
        "format": fmt,
        "prompt_format": fmt,
        "positive": positive,
        "prompt": positive,
        "negative": negative,
        "negative_prompt": negative,
        "character_prompts": character_prompts,
        "summary": " · ".join(summary_parts),
        "extra_notes": extra_notes if extra_notes != "不适用" else "",
        "prompt_source": prompt_source or ("metadata" if prompt_source == "metadata" else "llm"),
        "metadata_source": _clean_text(meta.get("metadata_source") or parsed.get("metadata_source"), 40),
        "raw_request_text": _clean_text(raw_request_text, 4000),
        "source_session_key": source_session_key,
        "user_id": user_id,
        "group_id": group_id,
        "lookup_scope": lookup_scope,
        "image_paths": clean_paths,
        "uncertainty": uncertainty,
        "character_uncertain": bool(char_uncertain),
    }

    limit = _max_items(plugin)
    lock = _plugin_lock(plugin)
    with lock:
        rows = _read_rows_unlocked(plugin)
        rows = [entry, *rows][:limit]
        _write_rows_unlocked(plugin, rows)
    return copy.deepcopy(entry)


def _public_record(plugin: Any, record: Mapping[str, Any], *, include_paths: bool = True) -> dict[str, Any]:
    """Return a JSON-safe copy with thumbnail hints for the web panel."""
    item = copy.deepcopy(dict(record))
    item["positive"] = str(item.get("positive") or item.get("prompt") or "")
    item["prompt"] = item["positive"]
    item["negative"] = str(item.get("negative") or item.get("negative_prompt") or "")
    item["negative_prompt"] = item["negative"]
    paths = [normalize_allowed_image_path(plugin, p) for p in (item.get("image_paths") or [])]
    paths = [p for p in paths if p]
    if include_paths:
        item["image_paths"] = paths
        item["thumbnail_path"] = paths[0] if paths else ""
        item["thumbnail_url"] = f"/api/cache-image?path={paths[0]}" if paths else ""
    else:
        # Keep only the cache-relative reference required for thumbnail rendering.
        item["image_paths"] = paths[:1]
        item["thumbnail_path"] = paths[0] if paths else ""
        item["thumbnail_url"] = f"/api/cache-image?path={paths[0]}" if paths else ""
    return item


def get_reverse_history_for_web(plugin: Any, query: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Paginated, filtered history for the admin-authenticated Web dashboard.

    ``query`` is a plain mapping of strings/numbers (``page``, ``page_size``,
    ``keyword``, ``source_type``, ``format``, plus optional ``event`` for chat
    scoped listing).  Web callers must already be admin-authenticated by the
    route layer.
    """
    query = dict(query or {}) if isinstance(query, Mapping) else {}

    def _int_param(name: str, default: int, lo: int, hi: int) -> int:
        try:
            val = int(query.get(name, default))
        except (TypeError, ValueError):
            val = default
        return max(lo, min(hi, val))

    page = _int_param("page", 1, 1, 10_000_000)
    page_size = _int_param("page_size", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    keyword = _clean_text(query.get("keyword"), 200).lower()
    source_type = _clean_text(query.get("source_type"), 40)
    fmt = _clean_text(query.get("format"), 20).lower()
    if fmt == "novelai":
        fmt = "nai"
    elif fmt in {"中文描述", "zh", "text"}:
        fmt = "plain"

    event = query.get("event")
    is_admin = bool(query.get("is_admin")) or (event is not None and is_reverse_history_admin(plugin, event))
    lock = _plugin_lock(plugin)
    with lock:
        rows = _read_rows_unlocked(plugin)

    filtered: list[dict[str, Any]] = []
    for row in rows:
        if event is not None and not is_admin and not reverse_history_record_allowed(plugin, event, row):
            continue
        if source_type and str(row.get("source_type") or "") != source_type:
            continue
        row_fmt = str(row.get("format") or row.get("prompt_format") or "plain").lower()
        if fmt and row_fmt != fmt:
            continue
        if keyword:
            haystack = "\n".join([
                str(row.get("id") or ""),
                str(row.get("image_code") or ""),
                str(row.get("work") or ""),
                " ".join(row.get("characters") or []) if isinstance(row.get("characters"), list) else str(row.get("characters") or ""),
                str(row.get("model") or ""),
                str(row.get("positive") or row.get("prompt") or ""),
                str(row.get("negative") or row.get("negative_prompt") or ""),
                str(row.get("summary") or ""),
            ]).lower()
            if keyword not in haystack:
                continue
        filtered.append(row)

    total = len(filtered)
    start = (page - 1) * page_size
    items = [_public_record(plugin, row, include_paths=True) for row in filtered[start : start + page_size]]
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (total + page_size - 1) // page_size),
    }


def list_reverse_history_for_event(plugin: Any, event: Any, *, limit: int = 20, keyword: str = "") -> list[dict[str, Any]]:
    """Chat-side list restricted by ``reverse_history_record_allowed``."""
    result = get_reverse_history_for_web(
        plugin, {"page": 1, "page_size": max(1, min(MAX_PAGE_SIZE, int(limit))), "keyword": keyword, "event": event},
    )
    return result["items"]


def plan_reverse_rederive(plugin: Any, history_id: str, *, event: Any = None, is_admin: bool = False) -> dict[str, Any]:
    """Build parameters for the existing reverse flow without touching other images.

    Returns a dict with:
      ``history_id``, ``image`` (bytes|None), ``image_bytes`` (bytes|None),
      ``image_paths``, ``format`` ('anima'|'nai'|'plain'), ``nai``, ``anima``,
      ``requirements``, ``raw_request_text``, ``source_text``, ``model``,
      ``source_type``, ``previous_record``.

    Raises ``ValueError`` when the record is missing/unauthorized, when an image
    record's cache file is missing (never substitutes another image), or when a
    text record has no recoverable source text.
    """
    # Only web routes (which pass is_admin=True explicitly) bypass chat scope.
    # Omitting event without is_admin=True is treated as an unauthorized chat call.
    item = get_reverse_history_record(
        plugin, history_id, event=event, is_admin=bool(is_admin),
    )
    if item is None:
        raise ValueError("未找到该反推记录，或没有访问权限。")

    fmt = str(item.get("format") or item.get("prompt_format") or "plain").lower()
    if fmt not in {"nai", "anima"}:
        fmt = "plain"
    paths = [str(p) for p in (item.get("image_paths") or []) if str(p).strip()]
    image: Optional[bytes] = None
    loaded_path = ""
    for rel in paths:
        data = _load_image_bytes(plugin, rel)
        if data:
            image = data
            loaded_path = rel
            break
    # Also allow re-deriving from an owned generation code's cached image ONLY
    # when it belongs to the same allowed record/user scope — we resolve it via
    # prompt_lookup's permission-checked code lookup and never guess.
    code = str(item.get("image_code") or "").strip()
    if image is None and code and event is not None:
        by_code = getattr(plugin, "_prompt_record_by_code", None)
        if callable(by_code):
            try:
                gen_rec = by_code(event, code)
            except Exception:
                gen_rec = None
            if isinstance(gen_rec, Mapping):
                for rel in gen_rec.get("generated_image_paths") or []:
                    safe_rel = normalize_allowed_image_path(plugin, rel)
                    data = _load_image_bytes(plugin, safe_rel) if safe_rel else None
                    if data:
                        image = data
                        loaded_path = safe_rel
                        if safe_rel and safe_rel not in paths:
                            paths.append(safe_rel)
                        break

    raw_req = str(item.get("raw_request_text") or "").strip()
    is_text_record = item.get("input_type") == "text" or not paths
    source_text = ""
    if image is None:
        # Text-organize record (no original cached image). Only re-run from text
        # when we actually saved source material text — otherwise ask for image.
        if is_text_record and raw_req:
            source_text = raw_req
        elif item.get("source_type") == "引用文字" and raw_req:
            source_text = raw_req
        else:
            raise ValueError("原缓存图片已失效或被清理，请重新发送图片后再反推（不会使用其他图片代替）。")

    requirements = raw_req if image is not None else ""
    return {
        "history_id": item["id"],
        "image": image,
        "image_bytes": image,
        "image_path": loaded_path,
        "image_paths": paths,
        "format": fmt,
        "nai": fmt == "nai",
        "anima": fmt == "anima",
        "requirements": requirements,
        "raw_request_text": raw_req,
        "source_text": source_text,
        "text_only": image is None,
        "model": str(item.get("model") or ""),
        "source_type": str(item.get("source_type") or ""),
        "previous_record": item,
    }


def to_test_draw_payload(history_item: Mapping[str, Any], target: str = "zh") -> dict[str, Any]:
    """Convert a history row into a prefill payload for the quick-draw form.

    Never triggers generation by itself.  Returns prompt text, negative text,
    format hints and model suggestions for the caller / frontend.
    """
    target_norm = str(target or "zh").strip().lower()
    if target_norm in {"nai", "novelai"}:
        mode = "nai"
    elif target_norm in {"anima"}:
        mode = "anima"
    else:
        mode = "zh"

    positive = str(history_item.get("positive") or history_item.get("prompt") or "").strip()
    negative = str(history_item.get("negative") or history_item.get("negative_prompt") or "").strip()
    char_rows = _normalize_character_prompts(history_item.get("character_prompts"))

    # Append character blocks into the positive prompt so a flat prompt box still
    # carries character分区 details when copying into #testPrompt.
    char_extra = [row["prompt"] for row in char_rows if row.get("prompt")]
    combined_prompt = positive
    if char_extra:
        combined_prompt = positive + ("\n" if positive else "") + "\n".join(char_extra)

    fmt = str(history_item.get("format") or history_item.get("prompt_format") or "plain")
    model_hint = str(history_item.get("model") or "")
    return {
        "prompt": combined_prompt,
        "positive": combined_prompt,
        "base_prompt": positive,
        "negative": negative if (mode == "nai" or target_norm == "nai") else "",
        "negative_prompt": negative if (mode == "nai" or target_norm == "nai") else "",
        "character_prompts": char_rows,
        "format": mode if mode != "zh" else ("plain" if fmt == "plain" else fmt),
        "source_format": fmt,
        "model": model_hint,
        "model_suggestion": model_hint,
        "suggested_tab": "test",
        "auto_submit": False,
        "notes": f"来源：{history_item.get('source_type') or ''}，原模型：{model_hint or '未知'}。已填入试画提示词，请确认后再点击开始试画。",
    }


__all__ = [
    "DEFAULT_MAX_ITEMS",
    "HISTORY_FILENAME",
    "record_reverse_history",
    "get_reverse_history_for_web",
    "get_reverse_history_record",
    "list_reverse_history_for_event",
    "reverse_history_record_allowed",
    "is_reverse_history_admin",
    "plan_reverse_rederive",
    "to_test_draw_payload",
    "normalize_allowed_image_path",
    "resolve_model_label",
    "redact_sensitive_text",
]
