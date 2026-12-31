"""Stable image codes and transport-independent prompt lookup."""

from __future__ import annotations

import copy
import hashlib
import os
import re
import secrets
import time
from contextlib import ExitStack
from io import BytesIO
from typing import Any, Iterable, Mapping

from PIL import Image, ImageOps, ImageStat
from ..core.media_memory import MEDIA_DECODE_SLOTS

from ..core.utils import (
    event_group_id,
    event_user_id,
    extract_quote_text,
    load_json_file,
    normalize_cache_path,
    prompt_reference_image_data,
    save_json_file,
)


CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
CODE_PATTERN = re.compile(r"(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*[0-9])[A-Z0-9]{6}")


def new_image_code(used: set[str]) -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if code not in used and any(c.isalpha() for c in code) and any(c.isdigit() for c in code):
            return code


def image_fingerprint(data: bytes) -> dict[str, Any]:
    try:
        with MEDIA_DECODE_SLOTS, ExitStack() as resources:
            opened = resources.enter_context(Image.open(BytesIO(data)))
            is_apng = opened.format == "PNG" and bool(getattr(opened, "is_animated", False))
            if (is_apng or opened.info.get("default_image")) and getattr(opened, "n_frames", 1) > 1:
                opened.seek(1)
            transposed = ImageOps.exif_transpose(opened)
            resources.callback(transposed.close)
            image = transposed.convert("RGB")
            resources.callback(image.close)
            gray = image.convert("L")
            resources.callback(gray.close)
            horizontal_image = resources.enter_context(gray.resize((9, 8), Image.Resampling.LANCZOS))
            small_image = resources.enter_context(gray.resize((8, 8), Image.Resampling.LANCZOS))
            color_image = resources.enter_context(image.resize((1, 1)))
            horizontal = list(horizontal_image.tobytes())
            small = list(small_image.tobytes())
            average = sum(small) / 64
            dhash = sum((horizontal[y * 9 + x] > horizontal[y * 9 + x + 1]) << (y * 8 + x) for y in range(8) for x in range(8))
            ahash = sum((pixel > average) << i for i, pixel in enumerate(small))
            return {
                "version": 1, "width": image.width, "height": image.height,
                "dh": f"{dhash:016x}", "ah": f"{ahash:016x}", "gray": small,
                "rgb": [round(v) for v in ImageStat.Stat(color_image).mean],
            }
    except Exception:
        return {}


def prompt_reference_md5s(data: bytes) -> list[str]:
    """Return raw and selected-frame digests for prompt record matching."""
    if not data:
        return []
    selected = prompt_reference_image_data(data)
    return list(dict.fromkeys(hashlib.md5(value).hexdigest() for value in (data, selected)))


def fingerprint_distance(left: Mapping[str, Any], right: Mapping[str, Any]) -> float | None:
    try:
        if any(len(fp["gray"]) != 64 or len(fp["rgb"]) != 3 for fp in (left, right)):
            return None
        ratio = (left["width"] / left["height"]) / (right["width"] / right["height"])
        if not 0.97 <= ratio <= 1.03:
            return None
        dh = (int(left["dh"], 16) ^ int(right["dh"], 16)).bit_count()
        ah = (int(left["ah"], 16) ^ int(right["ah"], 16)).bit_count()
        gray = sum(abs(a - b) for a, b in zip(left["gray"], right["gray"])) / 64
        color = max(abs(a - b) for a, b in zip(left["rgb"], right["rgb"]))
        if dh > 12 or ah > 12 or gray > 20 or color > 24:
            return None
        return dh + ah + gray / 2 + color / 4
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def prompt_selection_snapshot(text: str) -> dict[str, str]:
    return dict(re.findall(
        r"【(cos(?:_[a-z_]+)?|legs?(?:_[a-z_]+)?|pose|scene|cam|frame|outfit|wear|angle|support|shot|combo|crop_mode|face_mode):([a-zA-Z0-9_.,=|+\-\u4e00-\u9fff]+)】",
        str(text or ""),
    ))


def record_final_prompt(record: Mapping[str, Any]) -> str:
    request = record.get("request_data") or {}
    if not isinstance(request, Mapping):
        request = {}
    if str(request.get("retry_mode") or "").strip():
        return str(
            request.get("request_prompt")
            or record.get("request_prompt")
            or record.get("final_prompt")
            or record.get("prompt")
            or record.get("original_prompt")
            or ""
        )
    return str(
        record.get("original_prompt")
        or request.get("original_prompt")
        or record.get("request_prompt")
        or record.get("final_prompt")
        or record.get("prompt")
        or ""
    )


def record_prompt_details(record: Mapping[str, Any]) -> tuple[str, str, dict[str, str]]:
    request = record.get("request_data") or {}
    if not isinstance(request, Mapping):
        request = {}
    original = str(record.get("original_prompt") or request.get("original_prompt") or record_final_prompt(record))
    final = str(
        record.get("final_prompt") or request.get("final_prompt")
        or request.get("request_prompt_en") or request.get("request_prompt")
        or record.get("request_prompt") or record.get("prompt") or ""
    )
    saved = record.get("prompt_selection")
    selection = dict(saved) if isinstance(saved, Mapping) else {}
    selection.update(prompt_selection_snapshot(original))
    selection.update(prompt_selection_snapshot(final))
    return original, final, selection


class PromptLookupMixin:
    def _reverse_prompt_path(self) -> str:
        root = str(getattr(self, "data_dir", "") or "")
        return os.path.join(root, "prompt_reverse_records.json") if root else ""

    def _reverse_prompt_rows(self) -> list[dict[str, Any]]:
        if not hasattr(self, "_prompt_reverse_records"):
            path = self._reverse_prompt_path()
            data = load_json_file(path) if path else {}
            self._prompt_reverse_records = [r for r in data.get("records", []) if isinstance(r, dict)][:100]
        return self._prompt_reverse_records

    def _new_prompt_code_locked(self) -> str:
        rows = [*getattr(self, "_records", []), *self._reverse_prompt_rows()]
        used = {str(r.get("image_code") or "").upper() for r in rows}
        database = self._record_database()
        if database is not None:
            used.update(database.image_codes())
        return new_image_code(used)

    def _backfill_database_prompt_codes(self, database):
        seen = {str(r.get("image_code") or "").upper() for r in self._reverse_prompt_rows()}
        used = seen | database.image_codes()
        patches = []
        for row in database.iter_records(summary=True):
            code = str(row.get("image_code") or "").upper()
            if not CODE_PATTERN.fullmatch(code) or code in seen or row.get("image_code") != code:
                if not CODE_PATTERN.fullmatch(code) or code in seen:
                    code = new_image_code(used)
                patches.append((str(row["id"]), code))
            used.add(code)
            seen.add(code)
        # Close the read snapshot before opening any writer connection.
        for record_id, code in patches:
            record = database.get_record(record_id)
            if record is not None:
                record["image_code"] = code
                database.upsert_record(record)

    def _backfill_prompt_codes(self, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if self._record_database_degraded():
            return records
        seen = {str(r.get("image_code") or "").upper() for r in self._reverse_prompt_rows()}
        used = seen | {str(r.get("image_code") or "").upper() for r in records}
        changed = []
        for record in records:
            code = str(record.get("image_code") or "").upper()
            if not CODE_PATTERN.fullmatch(code) or code in seen:
                code = new_image_code(used)
            if record.get("image_code") != code:
                record["image_code"] = code
                changed.append(record)
            used.add(code)
            seen.add(code)
        if changed:
            database = self._record_database()
            if database is not None:
                for record in changed:
                    database.upsert_record(record)
            elif getattr(self, "records_path", ""):
                save_json_file(self.records_path, {"records": records})
        return records

    def _prompt_record_patch(self, record_id: str, changes: Mapping[str, Any]) -> dict[str, Any] | None:
        self._require_record_store_writable()
        with self._records_lock:
            record = self._generation_record(record_id)
            if record is None:
                return None
            record.update(changes)
            database = self._record_database()
            if database is not None:
                database.upsert_record(record)
                self._refresh_record_summary_cache()
            elif getattr(self, "records_path", ""):
                save_json_file(self.records_path, {"records": self._records})
            return copy.deepcopy(record)

    def _prompt_record_allowed(self, event: Any, record: Mapping[str, Any]) -> bool:
        if self._is_admin_event(event):
            return True
        user = event_user_id(event)
        if not user or user != str(record.get("user_id") or ""):
            return False
        scope = str(record.get("lookup_scope") or "")
        if scope:
            return scope == self._context_session_key(event)
        return str(record.get("group_id") or "") == event_group_id(event)

    def _prompt_records_for_event(self, event: Any) -> list[dict[str, Any]]:
        with self._records_lock:
            return [copy.deepcopy(r) for r in self._iter_generation_records() if self._prompt_record_allowed(event, r)]

    def _prompt_record_by_code(self, event: Any, code: str) -> dict[str, Any] | None:
        with self._records_lock:
            for row in self._iter_generation_records(summary=True):
                if row.get("image_code") == code.upper() and self._prompt_record_allowed(event, row):
                    return copy.deepcopy(self._generation_record(row["id"]))
        return None

    def _prompt_records_from_quote_text(self, event: Any, text: str) -> list[dict[str, Any]]:
        codes = set(re.findall(r"生图编号[：:]\s*([A-Z0-9]{6})(?![A-Z0-9])", text, re.I))
        return [row for code in codes if (row := self._prompt_record_by_code(event, code))]

    def recent_generated_record_for_event(self, event: Any) -> dict[str, Any] | None:
        """Find the latest generated image for this user/chat for context reuse.

        Uses the lightweight record index first; unlike ``_recent_prompt_record``
        this must stay cheap because the intent gate runs on ordinary messages.
        """
        user = event_user_id(event)
        group = event_group_id(event)
        scope = self._context_session_key(event) if hasattr(self, "_context_session_key") else ""
        source = str(group or user or "").strip()
        if not source:
            return None
        query = getattr(self, "query_asset_records", None)
        if not callable(query):
            return None
        try:
            rows, _ = query(source=source, limit=50)
        except Exception:
            return None
        getter = getattr(self, "get_record_for_web", None)
        for row in rows or []:
            if not isinstance(row, Mapping):
                continue
            if user and str(row.get("user_id") or "") and str(row.get("user_id")) != str(user):
                continue
            if group and str(row.get("group_id") or "") and str(row.get("group_id")) != str(group):
                continue
            if not row.get("generated_image_paths"):
                continue
            if row.get("success") is False or row.get("generation_success") is False:
                continue
            record: Any = None
            record_id = str(row.get("id") or "").strip()
            if record_id and callable(getter):
                try:
                    record = getter(record_id)
                except Exception:
                    record = None
            if not isinstance(record, Mapping):
                record = row
            if user and str(record.get("user_id") or "") != str(user):
                continue
            if scope and record.get("lookup_scope") and str(record.get("lookup_scope")) != scope:
                continue
            if group and str(record.get("group_id") or "") and str(record.get("group_id")) != str(group):
                continue
            if not record.get("generated_image_paths"):
                continue
            return dict(record)
        return None

    def _recent_prompt_record(self, event: Any) -> dict[str, Any] | None:
        user = event_user_id(event)
        scope = self._context_session_key(event)
        return next((r for r in self._prompt_records_for_event(event)
                     if r.get("generated_image_paths") and str(r.get("user_id") or "") == user
                     and (r.get("lookup_scope") == scope if r.get("lookup_scope")
                          else str(r.get("group_id") or "") == event_group_id(event))), None)

    def _prompt_record_for_file(self, file_path: str) -> dict[str, Any] | None:
        relative = self._cache_relative_path(file_path)
        with self._records_lock:
            return next((copy.deepcopy(r) for r in self._iter_generation_records()
                         if relative in {normalize_cache_path(path) for path in r.get("generated_image_paths") or []}), None)

    def _redelivery_record_for_file(self, event: Any, file_path: str) -> dict[str, Any] | None:
        relative = self._cache_relative_path(file_path)
        scope = self._context_session_key(event)
        with self._records_lock:
            matches = [r for r in self._iter_generation_records()
                       if relative in {normalize_cache_path(path) for path in r.get("generated_image_paths") or []}]
            scoped = [r for r in matches if r.get("lookup_scope") == scope or any(
                item.get("scope") == scope for item in r.get("delivery_messages", [])
                if isinstance(item, Mapping)
            )]
            # Legacy queues contain paths, not record IDs. Never guess between
            # records sharing a file or attribute a retry to another session.
            if scoped:
                matches = scoped
            else:
                matches = [r for r in matches if not r.get("lookup_scope") and not r.get("delivery_messages")]
            return copy.deepcopy(matches[0]) if len(matches) == 1 else None

    def _remember_prompt_delivery(self, event: Any, record: Mapping[str, Any], receipt: Any) -> None:
        self._remember_prompt_deliveries(event, [(record, receipt)])

    def _remember_prompt_deliveries(
        self, event: Any, deliveries: Iterable[tuple[Mapping[str, Any], Any]],
    ) -> None:
        def message_id(value: Any) -> str:
            if isinstance(value, Mapping):
                found = value.get("message_id") or value.get("msg_id")
                return str(found) if found is not None else message_id(value.get("data"))
            if isinstance(value, bool):
                return ""
            if isinstance(value, (str, int)):
                return str(value)
            return str(getattr(value, "message_id", "") or "")

        scope = self._context_session_key(event)
        by_record: dict[str, list[dict[str, str]]] = {}
        aliases_by_record: dict[str, list[str]] = {}
        for record, receipt in deliveries:
            record_id = str(record.get("id") or "").strip()
            mid = message_id(receipt)
            if record_id and mid:
                by_record.setdefault(record_id, []).append({"scope": scope, "message_id": mid})
            if record_id:
                aliases_by_record.setdefault(record_id, []).extend(
                    str(digest) for digest in record.get("image_alias_md5s", [])
                    if re.fullmatch(r"[a-f0-9]{32}", str(digest))
                )
        if not by_record and not any(aliases_by_record.values()):
            return
        if self._record_database_degraded():
            return
        with self._records_lock:
            changed = []
            for current in (self._generation_record(key) for key in by_record.keys() | aliases_by_record.keys()):
                if current is None:
                    continue
                record_id = str(current.get("id") or "")
                additions = by_record.get(record_id, [])
                aliases = aliases_by_record.get(record_id, [])
                if not additions and not aliases:
                    continue
                messages = list(current.get("delivery_messages") or [])
                updated = False
                for item in additions:
                    if item not in messages:
                        messages.append(item)
                        updated = True
                current_aliases = list(current.get("image_alias_md5s") or [])
                merged_aliases = list(dict.fromkeys([*current_aliases, *aliases]))[-24:]
                if merged_aliases != current_aliases:
                    current["image_alias_md5s"] = merged_aliases
                    updated = True
                if not updated:
                    continue
                current["delivery_messages"] = messages[-32:]
                changed.append(current)
            if not changed:
                return
            database = self._record_database()
            if database is not None:
                for current in changed:
                    database.upsert_record(current)
                self._refresh_record_summary_cache()
            elif getattr(self, "records_path", ""):
                save_json_file(self.records_path, {"records": self._records})

    def _lookup_prompt_image(self, event: Any, refs: list[Any], reply_ids: list[str]) -> tuple[dict[str, Any] | None, str, list[dict[str, Any]]]:
        records = [r for r in self._prompt_records_for_event(event) if r.get("generated_image_paths")]
        scope = self._context_session_key(event)
        messages = [r for r in records if any(m.get("scope") == scope and str(m.get("message_id")) in reply_ids for m in r.get("delivery_messages", []))]
        if len(messages) == 1:
            self._remember_prompt_aliases(messages[0], refs)
            return messages[0], "引用消息", []
        if len(messages) > 1:
            return None, "引用消息包含多张图片，请确认编号", messages[:3]
        quoted = self._prompt_records_from_quote_text(event, extract_quote_text(event))
        if len(quoted) == 1:
            self._remember_prompt_aliases(quoted[0], refs)
            return quoted[0], "引用消息编号", []
        if len(quoted) > 1:
            return None, "引用消息包含多个编号，请确认", quoted[:3]
        if not refs:
            return None, "", []
        digests = {digest for ref in refs for digest in prompt_reference_md5s(ref.data)}
        exact = [r for r in records if digests.intersection([r.get("md5"), *(r.get("image_alias_md5s") or [])])]
        if len(exact) == 1:
            return exact[0], "图片校验", []
        if len(exact) > 1:
            return None, "多个记录使用同一图片", exact[:3]
        wanted = [image_fingerprint(ref.data) for ref in refs]
        candidates = []
        for record in records:
            fingerprint = record.get("image_fingerprint") or {}
            if not fingerprint:
                loaded = self._load_cache_image_bytes(record["generated_image_paths"][0])
                if loaded:
                    fingerprint = image_fingerprint(loaded[0])
                    variants = self._image_md5_variants(loaded[0])
                    record = self._prompt_record_patch(str(record["id"]), {
                        "image_fingerprint": fingerprint,
                        "image_alias_md5s": list(dict.fromkeys([*(record.get("image_alias_md5s") or []), *variants]))[-24:],
                    }) or record
                    if digests.intersection(variants):
                        candidates.append((0.0, record, True))
                        continue
            distances = [d for fp in wanted if fp for d in [fingerprint_distance(fp, fingerprint)] if d is not None]
            if distances:
                candidates.append((min(distances), record, False))
        candidates.sort(key=lambda item: item[0])
        if candidates:
            distance, record, exact_variant = candidates[0]
            gap = candidates[1][0] - distance if len(candidates) > 1 else 100
            gray = (record.get("image_fingerprint") or {}).get("gray") or [0]
            textured = max(gray) - min(gray) >= 30
            if (exact_variant and not any(c[2] for c in candidates[1:])) or (textured and distance <= 8 and gap >= 6):
                return record, "图片校验" if exact_variant else "图片相似匹配", []
            return None, "图片相似，请确认编号", [item[1] for item in candidates[:3]]
        return None, "", []

    def _remember_prompt_aliases(self, record: Mapping[str, Any], refs: list[Any]) -> None:
        with self._records_lock:
            current = self._generation_record(record.get("id"))
            if current is not None:
                fingerprint = current.get("image_fingerprint") or {}
                # A quote can also contain an unrelated attachment. Only learn
                # aliases whose visual content agrees with the selected record.
                digests = [digest for ref in refs
                           if fingerprint_distance(image_fingerprint(ref.data), fingerprint) is not None
                           for digest in prompt_reference_md5s(ref.data)]
                if not digests:
                    return
                values = [*(current.get("image_alias_md5s") or []), *digests]
                self._prompt_record_patch(str(current["id"]), {"image_alias_md5s": list(dict.fromkeys(values))[-24:]})

    def _remember_prompt_candidates(self, event: Any, refs: list[Any], candidates: list[dict[str, Any]]) -> None:
        if not refs:
            return
        with self._records_lock:
            now = time.monotonic()
            pending = getattr(self, "_prompt_confirmations", {})
            pending = {k: v for k, v in pending.items() if now - v["created"] < 600}
            key = (self._context_session_key(event), event_user_id(event))
            pending.pop(key, None)
            fingerprints = [(prompt_reference_md5s(ref.data), image_fingerprint(ref.data)) for ref in refs]
            aliases = {
                str(row["id"]): [digest for digests, fp in fingerprints
                                 if fingerprint_distance(fp, row.get("image_fingerprint") or {}) is not None
                                 for digest in digests]
                for row in candidates
            }
            pending[key] = {"created": now, "aliases": aliases}
            self._prompt_confirmations = dict(list(pending.items())[-100:])

    def _confirm_prompt_candidate(self, event: Any, record: Mapping[str, Any]) -> None:
        with self._records_lock:
            key = (self._context_session_key(event), event_user_id(event))
            pending = getattr(self, "_prompt_confirmations", {}).pop(key, None)
            if not pending or time.monotonic() - pending["created"] >= 600:
                return
            aliases = pending["aliases"].get(str(record["id"])) or []
            if aliases:
                current = self._generation_record(record["id"])
                if current:
                    values = [*(current.get("image_alias_md5s") or []), *aliases]
                    self._prompt_record_patch(str(record["id"]), {"image_alias_md5s": list(dict.fromkeys(values))[-24:]})

    def _save_reverse_prompt(
        self, event: Any, image: bytes | None, prompt: str, *,
        prompt_format: str = "plain", details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._records_lock:
            row = {
                "image_code": self._new_prompt_code_locked(), "prompt": prompt,
                "kind": "reverse_prompt",
                "user_id": event_user_id(event), "group_id": event_group_id(event),
                "lookup_scope": self._context_session_key(event),
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if image is None:
                row["input_type"] = "text"
            else:
                row["md5"] = hashlib.md5(image).hexdigest()
            if prompt_format in {"nai", "anima"} or details is not None:
                fields = dict(details or {})
                negative = str(fields.pop("negative_prompt", "") or "")
                if prompt_format in {"nai", "anima"}:
                    row["prompt_format"] = prompt_format
                    row["negative_prompt"] = negative if prompt_format == "nai" else ""
                fields.pop("prompt", None)
                row["prompt_details"] = fields
            self._prompt_reverse_records = [row, *self._reverse_prompt_rows()][:100]
            path = self._reverse_prompt_path()
            if path:
                save_json_file(path, {"records": self._prompt_reverse_records})
            return copy.deepcopy(row)

    def _reverse_prompt_by_code(self, event: Any, code: str) -> dict[str, Any] | None:
        with self._records_lock:
            return next((copy.deepcopy(r) for r in self._reverse_prompt_rows() if r.get("image_code") == code.upper() and self._prompt_record_allowed(event, r)), None)
