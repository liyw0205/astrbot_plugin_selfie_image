"""Plugin configuration lifecycle and web management helpers."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import secrets
import shutil
from contextlib import contextmanager
from collections.abc import Mapping, MutableMapping
from typing import Any, Dict, List, Optional

try:  # Windows and POSIX expose different advisory file-lock APIs.
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover - exercised on Windows hosts
    fcntl = None

try:  # pragma: no cover - exercised on Windows hosts
    import msvcrt  # type: ignore
except ImportError:
    msvcrt = None

try:
    from astrbot.api import logger
except ImportError:
    from astrbot.api.utils import logger

from ..core.constants import LEGACY_CONFIG_FILENAME, LEGACY_PLUGIN_NAME
from ..core.models import (
    AICatConfig,
    DEFAULT_CONFIG,
    deep_merge,
    normalize_config_tree,
    normalize_legacy_keys,
    preflight_config_channels,
    split_values,
    strip_channel_timeouts,
    is_masked_secret,
    usable_api_keys,
    normalize_proxy_entry,
    normalize_provider_type,
    public_proxy_row,
)
from ..core.utils import (
    load_json_file,
    load_json_file_result,
    redact_sensitive_data,
    redact_sensitive_text,
    save_json_file,
)

WEB_STARTUP_CONFIG_KEYS = ("web", "webEnable", "webHost", "webPort", "webToken")
DEFAULT_WEB_TOKEN = str(DEFAULT_CONFIG["web"].get("token") or "changeme").strip().lower()


class ConfigImportValidationError(RuntimeError):
    """A submitted configuration was rejected by the preflight validator."""


class ConfigRevisionConflictError(RuntimeError):
    """A web client attempted to save a stale full configuration snapshot."""

    def __init__(self, expected: int, current: int) -> None:
        self.expected = int(expected)
        self.current = int(current)
        super().__init__(
            f"配置已被其他页面更新（当前版本 {self.current}，提交版本 {self.expected}），请重新读取后再保存"
        )


@contextmanager
def _cross_process_file_lock(path: str):
    """Hold a portable advisory lock shared by plugin instances.

    ``threading.RLock`` protects one plugin object only.  The sidecar lock is
    deliberately separate from the config file because config writes use an
    atomic replace, which would otherwise detach a lock held on the old inode.
    """
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    handle = open(path, "a+b")
    locked = False
    try:
        if os.name == "nt" and msvcrt is not None:
            # msvcrt.locking requires a byte to exist and the file pointer at
            # the beginning of the locked range.
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            locked = True
        elif fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            locked = True
        # A platform without either module has no native advisory-lock API.
        # Keep the context usable there; supported Windows/POSIX hosts always
        # take one of the branches above.
        yield
    finally:
        if locked:
            try:
                if os.name == "nt" and msvcrt is not None:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                elif fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()
        else:
            handle.close()


# Credentials are never sent to the browser.  The dashboard still submits the
# complete channel list when saving, so these markers must round-trip without
# replacing an existing secret.  Keep the set deliberately small and explicit
# to avoid treating a real (albeit short) key as a placeholder.
WEB_SECRET_PLACEHOLDERS = frozenset(
    {"", "******", "[REDACTED]", "<REDACTED>", "«redacted»", "redacted", "masked", "hidden", "已隐藏"}
)


def _is_web_secret_placeholder(value: Any) -> bool:
    return is_masked_secret(value) or str(value or "").strip().lower() in WEB_SECRET_PLACEHOLDERS


def _channel_credential_fields(row: Any) -> tuple[Any, Any, bool, bool]:
    """Read snake/camel credential fields while retaining presence metadata."""
    if not isinstance(row, dict):
        return "", [], False, False
    has_key = "api_key" in row or "apiKey" in row
    has_keys = "api_keys" in row or "apiKeys" in row
    key_values = [row.get(field) for field in ("api_key", "apiKey") if field in row]
    keys_values = [row.get(field) for field in ("api_keys", "apiKeys") if field in row]
    key = next((value for value in key_values if usable_api_keys(value)), key_values[0] if key_values else "")
    keys = next((value for value in keys_values if usable_api_keys(value)), keys_values[0] if keys_values else [])
    return key, keys, has_key, has_keys


def _channel_identity(row: Any) -> str:
    if not isinstance(row, dict):
        return ""
    return str(
        row.get("id")
        or row.get("channel_id")
        or row.get("channelId")
        or ""
    ).strip()


def _ensure_channel_ids(config: Dict[str, Any]) -> None:
    """Assign stable identities to legacy rows and explicit channel copies."""
    for key in ("image_channels", "audit_channels"):
        seen = set()
        for row in config.get(key) or []:
            if not isinstance(row, dict):
                continue
            identity = _channel_identity(row)
            if not identity or identity in seen:
                identity = "ch_" + secrets.token_hex(12)
            row["id"] = identity
            seen.add(identity)


def _mask_web_channel_credentials(config: Dict[str, Any]) -> Dict[str, Any]:
    """Return a dashboard-safe config copy with channel API keys masked."""
    safe = copy.deepcopy(config if isinstance(config, dict) else {})
    for key in ("image_channels", "audit_channels"):
        rows = safe.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            for field in ("api_key", "apiKey"):
                if row.get(field):
                    row[field] = "******"
            for field in ("api_keys", "apiKeys"):
                if not row.get(field):
                    continue
                # Keep the field shape so older/custom UIs do not mistake it
                # for a missing value, but never reveal key count or content.
                row[field] = ["******"]
            if row.get("proxy"):
                row["proxy"] = redact_sensitive_text(str(row["proxy"]))
    proxies = safe.get("proxies")
    if isinstance(proxies, list):
        safe["proxies"] = [
            public_proxy_row({**(normalize_proxy_entry(row) or {}), **row})
            for row in proxies if isinstance(row, dict)
        ]
    return safe


def _restore_web_channel_credentials(
    patch: Dict[str, Any],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    """Restore existing channel keys when the dashboard sends mask markers."""
    result = copy.deepcopy(patch if isinstance(patch, dict) else {})
    current = current if isinstance(current, dict) else {}
    for key in ("image_channels", "audit_channels"):
        rows = result.get(key)
        old_rows = current.get(key)
        if not isinstance(rows, list) or not isinstance(old_rows, list):
            continue
        old_by_id = {}
        old_by_name = {}
        for old in old_rows:
            if not isinstance(old, dict):
                continue
            identity = _channel_identity(old)
            if identity:
                old_by_id[identity] = old
            name = str(old.get("name") or "").strip()
            if name:
                old_by_name[name] = old if name not in old_by_name else None
        for row in rows:
            if not isinstance(row, dict):
                continue
            identity = _channel_identity(row)
            old = old_by_id.get(identity) if identity else old_by_name.get(str(row.get("name") or "").strip())
            if not old:
                continue
            if not identity:
                # Name-only legacy clients may keep secrets only on the same
                # endpoint; a new explicit identity never falls back by name.
                endpoint_changed = False
                for aliases in (("base_url", "baseUrl"), ("provider_type", "providerType", "api_type", "apiType")):
                    if not any(field in row for field in aliases):
                        continue
                    incoming = next((row[field] for field in aliases if row.get(field)), "")
                    previous = next((old[field] for field in aliases if old.get(field)), "")
                    if aliases[0] == "provider_type":
                        incoming = normalize_provider_type(incoming or "openai")
                        previous = normalize_provider_type(previous or "openai")
                    else:
                        incoming = str(incoming).strip().rstrip("/")
                        previous = str(previous).strip().rstrip("/")
                    endpoint_changed |= incoming != previous
                if endpoint_changed:
                    continue
                if _channel_identity(old):
                    row["id"] = _channel_identity(old)
            if old.get("proxy") and row.get("proxy") == redact_sensitive_text(str(old["proxy"])):
                row["proxy"] = old["proxy"]
            incoming_key, incoming_keys, has_key, has_keys = _channel_credential_fields(row)
            old_key, old_keys, _, _ = _channel_credential_fields(old)
            old_real_keys = usable_api_keys(old_keys)
            old_real_primary = usable_api_keys(old_key)
            incoming_real_keys = usable_api_keys(incoming_keys)
            incoming_real_primary = usable_api_keys(incoming_key)
            incoming_masked = (has_key and _is_web_secret_placeholder(incoming_key)) or (
                has_keys
                and (
                    _is_web_secret_placeholder(incoming_keys)
                    or (
                        isinstance(incoming_keys, (list, tuple))
                        and all(_is_web_secret_placeholder(item) for item in incoming_keys)
                    )
                )
            )

            # A typed key wins over an old masked api_keys array. Otherwise
            # restore the old real value, including when the browser omitted
            # the credential fields entirely.
            if incoming_real_primary or incoming_real_keys:
                row["api_key"] = copy.deepcopy(incoming_key if incoming_real_primary else incoming_real_keys[0])
                row.pop("apiKey", None)
                row.pop("api_keys", None)
                row.pop("apiKeys", None)
                if not incoming_real_primary and len(incoming_real_keys) > 1:
                    row["api_keys"] = copy.deepcopy(incoming_real_keys)
            elif incoming_masked or not has_key and not has_keys:
                if old_real_primary:
                    row["api_key"] = copy.deepcopy(old_key)
                elif old_real_keys:
                    row["api_key"] = copy.deepcopy(old_real_keys[0])
                row.pop("apiKey", None)
                row.pop("api_keys", None)
                row.pop("apiKeys", None)
                if old_real_keys and isinstance(old_keys, (list, tuple)) and len(old_real_keys) > 1:
                    row["api_keys"] = copy.deepcopy(old_real_keys)
    return result


def _restore_web_proxy_credentials(
    patch: Dict[str, Any],
    current: Dict[str, Any],
) -> Dict[str, Any]:
    """Restore proxy passwords hidden by the dashboard export contract."""
    result = copy.deepcopy(patch if isinstance(patch, dict) else {})
    old_rows = current.get("proxies") if isinstance(current, dict) else []
    rows = result.get("proxies")
    if not isinstance(rows, list) or not isinstance(old_rows, list):
        return result
    old_by_id = {
        str(row.get("id") or "").strip(): row
        for row in old_rows
        if isinstance(row, dict) and str(row.get("id") or "").strip()
    }
    for row in rows:
        if not isinstance(row, dict):
            continue
        identity = str(row.get("id") or "").strip()
        old = old_by_id.get(identity)
        if not isinstance(old, dict):
            continue
        # A domain patch may omit the credential field altogether.  Existing
        # proxy identities must keep their password in that case just like a
        # full masked dashboard snapshot; only a newly added id can start
        # without credentials.
        if "username" not in row and old.get("username"):
            row["username"] = copy.deepcopy(old["username"])
        if "username" in row and not str(row.get("username") or "").strip():
            row["password"] = ""
            row["has_auth"] = False
            continue
        incoming = row.get("password")
        if "password" not in row or _is_web_secret_placeholder(incoming):
            previous = old.get("password")
            if previous and not _is_web_secret_placeholder(previous):
                row["password"] = copy.deepcopy(previous)
    return result


class ConfigurationMixin:
    def get_config_preflight_for_web(self) -> Dict[str, Any]:
        """Return a credential-free startup/configuration readiness summary."""
        try:
            report = preflight_config_channels(getattr(self, "raw_config", {}))
        except Exception as exc:
            logger.error("[SelfieImage] 渠道配置预检异常: %s", type(exc).__name__, exc_info=True)
            return {
                "status": "error",
                "ok": False,
                "ready": False,
                "channel_count": 0,
                "valid_count": 0,
                "enabled_count": 0,
                "ready_count": 0,
                "invalid_count": 0,
                "auto_disabled_count": 0,
                "errors": [{"field": "config", "message": "配置预检异常，请查看启动日志"}],
            }

        results = []
        for key in ("image_channels", "audit_channels"):
            rows = report.get(key) if isinstance(report, dict) else []
            if isinstance(rows, list):
                results.extend(row for row in rows if isinstance(row, dict))
        generation_results = [
            row for row in results if str(row.get("kind") or "").strip().lower() == "image"
        ]
        errors = [
            {
                "field": str(item.get("field") or "config"),
                "message": redact_sensitive_text(str(item.get("message") or "配置无效"))[:320],
            }
            for item in (report.get("errors") or [])
            if isinstance(item, dict)
        ][:50]
        valid_count = sum(1 for row in results if row.get("ok"))
        enabled_count = sum(1 for row in results if row.get("enabled"))
        ready_count = sum(
            1
            for row in generation_results
            if row.get("ok") and row.get("enabled") and int(row.get("model_count") or 0) > 0
        )
        invalid_count = sum(1 for row in results if not row.get("ok"))
        auto_disabled_count = sum(1 for row in results if row.get("auto_disabled"))
        if errors:
            status = "invalid"
        elif not generation_results:
            status = "unconfigured"
        elif not ready_count:
            status = "unavailable"
        else:
            status = "ok"
        return {
            "status": status,
            "ok": not errors,
            "ready": bool(ready_count),
            "channel_count": len(results),
            "valid_count": valid_count,
            "enabled_count": enabled_count,
            "ready_count": ready_count,
            "invalid_count": invalid_count,
            "auto_disabled_count": auto_disabled_count,
            "errors": errors,
        }

    def log_config_preflight(self) -> Dict[str, Any]:
        """Log startup readiness without ever including channel credentials."""
        report = self.get_config_preflight_for_web()
        status = str(report.get("status") or "error")
        if status == "ok":
            logger.info(
                "[SelfieImage] 渠道配置预检通过: %s/%s 个生成渠道可用",
                report.get("ready_count", 0),
                report.get("channel_count", 0),
            )
        else:
            logger.warning(
                "[SelfieImage] 渠道配置预检状态=%s: %s",
                status,
                "；".join(redact_sensitive_text(str(item.get("message") or "")) for item in report.get("errors", []))
                or "没有可用的生成渠道",
            )
        return report

    def _migrate_legacy_data_dir(self, plugin_data_dir: str) -> None:
        if os.path.exists(self.data_dir):
            return
        legacy_dir = os.path.join(plugin_data_dir, LEGACY_PLUGIN_NAME)
        if not os.path.isdir(legacy_dir):
            return
        try:
            shutil.copytree(legacy_dir, self.data_dir)
            logger.info(f"[SelfieImage] 已迁移旧数据目录: {legacy_dir} -> {self.data_dir}")
        except Exception as exc:
            logger.warning(f"[SelfieImage] 迁移旧数据目录失败: {exc}", exc_info=True)

    def _migrate_legacy_config_file(self) -> None:
        legacy_path = os.path.join(self.data_dir, LEGACY_CONFIG_FILENAME)
        if os.path.exists(self.config_path) or not os.path.exists(legacy_path):
            return
        try:
            with _cross_process_file_lock(f"{self.config_path}.lock"):
                # Re-check after taking the shared lock: another instance may
                # have completed the migration while this one was waiting.
                if os.path.exists(self.config_path):
                    return
                shutil.copy2(legacy_path, self.config_path)
            logger.info(f"[SelfieImage] 已迁移旧配置文件: {legacy_path} -> {self.config_path}")
        except Exception as exc:
            logger.warning(f"[SelfieImage] 迁移旧配置文件失败: {exc}", exc_info=True)

    def _migrate_config_file_schema(self) -> Dict[str, Any]:
        path = str(getattr(self, "config_path", "") or "")
        if not path or not os.path.exists(path):
            return {"migrated": False, "reason": "absent"}
        with _cross_process_file_lock(f"{path}.lock"):
            return self._migrate_config_file_schema_unlocked()

    def _migrate_config_file_schema_unlocked(self) -> Dict[str, Any]:
        """Upgrade a persisted config without risking the only good copy.

        ``AICatConfig.from_dict`` already performs the in-memory legacy-key
        conversion.  Startup additionally persists that conversion so a
        schema-v1 file is not reinterpreted on every restart.  The original
        file is copied to a stable ``.bak`` before the atomic write and is
        restored if the write or read-back check fails.
        """
        path = str(getattr(self, "config_path", "") or "")
        if not path or not os.path.exists(path):
            return {"migrated": False, "reason": "absent"}
        try:
            with open(path, "r", encoding="utf-8-sig") as file:
                source = json.load(file)
        except Exception as exc:
            # A malformed file must remain untouched; the normal loader will
            # fall back to defaults and the user can recover the source file.
            logger.warning(
                "[SelfieImage] 配置迁移跳过：文件无法解析（%s）",
                type(exc).__name__,
            )
            return {"migrated": False, "reason": "invalid"}
        if not isinstance(source, dict) or not source:
            return {"migrated": False, "reason": "empty"}
        try:
            version = int(source.get("schema_version") or 1)
        except Exception:
            version = 1
        legacy_keys = any(
            key in source
            for key in (
                "imageChannels",
                "auditChannels",
                "imageModelCallMode",
                "randomImageModel",
            )
        )
        if version >= 2 and not legacy_keys:
            return {"migrated": False, "reason": "current", "schema_version": version}

        backup_path = f"{path}.bak"
        try:
            migrated = AICatConfig.from_dict(source).raw
            migrated = self._strip_web_startup_config(migrated)
            migrated["schema_version"] = 2
            # Keep a recoverable copy before replacing the live file.  The
            # backup is intentionally deterministic for operator discovery.
            shutil.copy2(path, backup_path)
            save_json_file(path, migrated)
            with open(path, "r", encoding="utf-8-sig") as file:
                persisted = json.load(file)
            if not isinstance(persisted, dict) or int(persisted.get("schema_version") or 0) < 2:
                raise RuntimeError("迁移后回读 schema_version 无效")
            return {
                "migrated": True,
                "schema_version": int(persisted.get("schema_version") or 2),
                "backup_path": backup_path,
            }
        except Exception as exc:
            # Do not leave a partially migrated file behind.  ``backup_path``
            # may not exist when the copy itself failed, so only restore when
            # it is known to contain the original bytes.
            if os.path.exists(backup_path):
                try:
                    shutil.copy2(backup_path, path)
                except Exception:
                    logger.error("[SelfieImage] 配置迁移失败且无法恢复原文件", exc_info=True)
            logger.warning(
                "[SelfieImage] 配置 schema 迁移失败，已保留原文件（%s）",
                type(exc).__name__,
                exc_info=True,
            )
            return {"migrated": False, "reason": "failed"}

    def _config_object_to_dict(self, value: Any) -> Dict[str, Any]:
        if value is None:
            return {}
        if isinstance(value, Mapping):
            return {str(key): self._plain_config_value(item) for key, item in value.items()}
        for method_name in ("to_dict", "dict", "model_dump"):
            method = getattr(value, method_name, None)
            if not callable(method):
                continue
            try:
                converted = method()
                if isinstance(converted, Mapping):
                    return {str(key): self._plain_config_value(item) for key, item in converted.items()}
            except Exception:
                continue
        items = getattr(value, "items", None)
        if callable(items):
            try:
                return {str(key): self._plain_config_value(item) for key, item in items()}
            except Exception:
                pass
        keys = getattr(value, "keys", None)
        if callable(keys):
            try:
                return {str(key): self._plain_config_value(value[key]) for key in keys()}
            except Exception:
                pass
        return {}

    def _plain_config_value(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(key): self._plain_config_value(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._plain_config_value(item) for item in value]
        if isinstance(value, tuple):
            return [self._plain_config_value(item) for item in value]
        return copy.deepcopy(value)

    def _generate_web_token(self) -> str:
        return secrets.token_urlsafe(24)

    def _set_mapping_web_token(self, data: MutableMapping[str, Any], token: str) -> None:
        web = data.get("web")
        if isinstance(web, MutableMapping):
            web_value = web.get("value")
            if isinstance(web_value, MutableMapping):
                token_value = web_value.get("token")
                if isinstance(token_value, MutableMapping) and "value" in token_value:
                    token_value["value"] = token
                else:
                    web_value["token"] = token
            else:
                token_value = web.get("token")
                if isinstance(token_value, MutableMapping) and "value" in token_value:
                    token_value["value"] = token
                else:
                    web["token"] = token
        else:
            data["web"] = {"token": token}
        if "webToken" in data:
            legacy_token = data.get("webToken")
            if isinstance(legacy_token, MutableMapping) and "value" in legacy_token:
                legacy_token["value"] = token
            else:
                data["webToken"] = token

    def _try_persist_native_web_token(self, token: str) -> bool:
        persisted = False
        if self._native_config is not None:
            try:
                if isinstance(self._native_config, MutableMapping):
                    self._set_mapping_web_token(self._native_config, token)
                else:
                    native_config = self._config_object_to_dict(self._native_config)
                    self._set_mapping_web_token(native_config, token)
                    update = getattr(self._native_config, "update", None)
                    if callable(update):
                        update(native_config)
                    else:
                        for key, value in native_config.items():
                            self._native_config[key] = value
                save_config = getattr(self._native_config, "save_config", None)
                if callable(save_config):
                    save_config()
                persisted = True
            except Exception as exc:
                logger.warning("[SelfieImage] 随机 Web Token 写回 AstrBot 配置对象失败（%s）", type(exc).__name__)

        if self._native_config_path:
            try:
                native_file_config = load_json_file(self._native_config_path)
                self._set_mapping_web_token(native_file_config, token)
                save_json_file(self._native_config_path, native_file_config)
                persisted = True
            except Exception as exc:
                logger.warning("[SelfieImage] 随机 Web Token 写回 AstrBot 配置文件失败（%s）", type(exc).__name__)
        return persisted

    def _extract_native_key_config(self, native_config: Dict[str, Any]) -> Dict[str, Any]:
        normalized = normalize_legacy_keys(normalize_config_tree(copy.deepcopy(native_config or {})))
        web = normalized.get("web") if isinstance(normalized.get("web"), dict) else {}
        key_config = {"web": copy.deepcopy(DEFAULT_CONFIG["web"])}
        for key in ("enable", "host", "port", "token"):
            if key in web:
                key_config["web"][key] = web[key]
        if str(key_config["web"].get("token") or "").strip().lower() == DEFAULT_WEB_TOKEN:
            token = self._generate_web_token()
            key_config["web"]["token"] = token
            persisted = self._try_persist_native_web_token(token)
            suffix = "已写回 AstrBot 原生配置" if persisted else "未能自动写回配置，请手动保存"
            logger.warning(f"[SelfieImage] web.token 为默认 changeme，已自动生成随机 Web Token（{suffix}）；请在 AstrBot 插件配置中查看或设置 Token。")
        return key_config

    def _strip_web_startup_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        cleaned = copy.deepcopy(data if isinstance(data, dict) else {})
        for key in WEB_STARTUP_CONFIG_KEYS:
            cleaned.pop(key, None)
        for key in ("botName", "bot_name", "personality"):
            cleaned.pop(key, None)
        return cleaned

    def _config_revision_path(self) -> str:
        return f"{str(getattr(self, 'config_path', '') or '')}.revision.json"

    def _config_lock_path(self) -> str:
        return f"{str(getattr(self, 'config_path', '') or '')}.lock"

    def _config_file_fingerprint(self) -> str:
        """Return the content fingerprint used to detect external writers."""
        path = str(getattr(self, "config_path", "") or "")
        if not path or not os.path.exists(path):
            return ""
        digest = hashlib.sha256()
        try:
            with open(path, "rb") as file:
                for chunk in iter(lambda: file.read(1024 * 1024), b""):
                    digest.update(chunk)
        except FileNotFoundError:
            # An atomic writer can remove/replace the path between exists() and
            # open(); treat that as the same state as a missing config.
            return ""
        except OSError as exc:
            raise RuntimeError("配置文件读取失败，已停止覆盖原文件") from exc
        return digest.hexdigest()

    def _read_config_revision_state(self) -> tuple[int, str, bool]:
        """Read sidecar revision and reconcile it with the live file.

        The boolean reports whether the sidecar was missing/invalid or carried
        a fingerprint that no longer matches the config.  Callers holding the
        cross-process lock may persist the returned state to publish the
        detected external change.
        """
        fingerprint = self._config_file_fingerprint()
        result = load_json_file_result(self._config_revision_path())
        metadata = result.data if result.ok and isinstance(result.data, dict) else {}
        try:
            revision = max(1, int(metadata.get("revision") or 1))
        except (TypeError, ValueError):
            revision = 1
        previous_fingerprint = str(metadata.get("fingerprint") or "")
        valid = bool(result.ok and previous_fingerprint == fingerprint)
        if valid:
            return revision, fingerprint, False

        # A fingerprint mismatch means a writer that did not share our sidecar
        # (an older plugin build, manual edit, or restored backup) changed the
        # config.  Advance the shared revision before accepting any write.
        if previous_fingerprint != fingerprint and (
            result.ok or getattr(self, "_config_fingerprint", None) is not None
        ):
            revision = max(revision + 1, int(getattr(self, "_config_revision", 1) or 1) + 1)
        return revision, fingerprint, True

    def _write_config_revision_state(self, revision: int, fingerprint: str) -> None:
        """Publish revision/fingerprint after the config replace succeeds."""
        save_json_file(
            self._config_revision_path(),
            {
                "version": 1,
                "revision": max(1, int(revision)),
                "fingerprint": str(fingerprint or ""),
            },
        )

    def _initialize_config_revision_state(self) -> None:
        """Load the shared state without rewriting a healthy config on startup."""
        if not str(getattr(self, "config_path", "") or ""):
            self._config_revision = max(1, int(getattr(self, "_config_revision", 1) or 1))
            self._config_fingerprint = ""
            return
        try:
            with _cross_process_file_lock(self._config_lock_path()):
                revision, fingerprint, changed = self._read_config_revision_state()
                if changed:
                    try:
                        self._write_config_revision_state(revision, fingerprint)
                    except Exception:
                        # The live config remains readable even when its optional
                        # metadata sidecar cannot be written (read-only installs).
                        logger.warning(
                            "[SelfieImage] 配置 revision 元数据写入失败，继续使用内存保护",
                            exc_info=True,
                        )
                self._config_revision = revision
                self._config_fingerprint = fingerprint
        except (OSError, RuntimeError):
            # Let the structured JSON loader below classify the source as
            # unreadable/corrupt. Do not turn a protected read failure into a
            # constructor crash or an empty-config overwrite opportunity.
            self._config_revision = max(1, int(getattr(self, "_config_revision", 1) or 1))
            self._config_fingerprint = None
            logger.warning("[SelfieImage] 配置 revision 指纹读取失败，已停用该文件的写回保护", exc_info=True)

    def _peek_config_revision(self) -> int:
        """Read the shared revision for GET responses without mutating memory."""
        if not str(getattr(self, "config_path", "") or ""):
            return max(1, int(getattr(self, "_config_revision", 1) or 1))
        try:
            with _cross_process_file_lock(self._config_lock_path()):
                revision, _fingerprint, changed = self._read_config_revision_state()
                if changed:
                    # Publishing here lets another stale instance observe the
                    # same external edit, while failure remains non-fatal for
                    # read-only dashboard requests.
                    try:
                        self._write_config_revision_state(revision, _fingerprint)
                    except Exception:
                        pass
                return revision
        except Exception:
            return max(1, int(getattr(self, "_config_revision", 1) or 1))

    def _refresh_config_from_disk_if_needed(self) -> bool:
        """Adopt a healthy external config before serving a dashboard GET."""
        baseline = getattr(self, "_config_fingerprint", None)
        if baseline is None or not str(getattr(self, "config_path", "") or ""):
            return False
        try:
            with _cross_process_file_lock(self._config_lock_path()):
                current = self._config_file_fingerprint()
                if current == baseline:
                    return False
                result = load_json_file_result(self.config_path)
                # Never replace a healthy in-memory config with a corrupt or
                # unreadable external file.  The existing storage guard will
                # prevent a subsequent write from destroying that file.
                if not result.ok and result.status != "missing":
                    return False
                source, normalized = self._build_config_from_result(result)
                if getattr(self, "_config_storage_blocked", False):
                    return False
                # An external writer may not use our advisory lock.  Do not
                # publish a mixed snapshot when the file changed mid-read.
                if self._config_file_fingerprint() != current:
                    return False
                revision, fingerprint, changed = self._read_config_revision_state()
                if changed:
                    try:
                        self._write_config_revision_state(revision, fingerprint)
                    except Exception:
                        logger.warning(
                            "[SelfieImage] 外部配置刷新时 revision 元数据写入失败",
                            exc_info=True,
                        )
                self._config_revision = revision
                self._config_fingerprint = fingerprint
            self.raw_config = source
            self.config = normalized
            scheduler = getattr(self, "_image_scheduler", None)
            if scheduler is not None:
                scheduler.set_limit(self.config.image_max_concurrent_tasks)
            return True
        except Exception:
            logger.warning("[SelfieImage] 读取外部配置更新失败，继续使用当前内存配置", exc_info=True)
            return False

    def _load_initial_config(self) -> Dict[str, Any]:
        source, _ = self._load_initial_config_state()
        return source

    def _build_config_from_result(self, result: Any) -> tuple[Dict[str, Any], AICatConfig]:
        """Normalize one already-read JSON result without touching the file again."""
        self._config_storage_status = {
            "ok": result.ok,
            "status": result.status,
            "error": result.error,
            "source": self.config_path,
        }
        self._config_storage_blocked = not result.ok
        persisted = self._strip_web_startup_config(result.data)
        normalized_persisted = normalize_legacy_keys(normalize_config_tree(persisted))
        permission_source = normalized_persisted.get("permission") if isinstance(normalized_persisted.get("permission"), dict) else {}
        legacy_usable_list = (
            bool(split_values(permission_source.get("usable_users")) or split_values(permission_source.get("usable_groups")))
            and "usable_users_enabled" not in permission_source
        )
        source = strip_channel_timeouts(
            normalize_legacy_keys(normalize_config_tree(deep_merge(DEFAULT_CONFIG, normalized_persisted)))
        )
        if legacy_usable_list:
            source.setdefault("permission", {})["usable_users_enabled"] = True
        source["web"] = copy.deepcopy(self.key_config["web"])
        _ensure_channel_ids(source)
        normalized = AICatConfig.from_dict(source)
        source.setdefault("image", {})["max_concurrent_tasks"] = normalized.image_max_concurrent_tasks
        normalized.raw.setdefault("image", {})["max_concurrent_tasks"] = normalized.image_max_concurrent_tasks
        for key in ("proxies", "image_channels", "audit_channels"):
            source[key] = copy.deepcopy(normalized.raw[key])
        source["monitoring"] = copy.deepcopy(normalized.raw["monitoring"])
        for key in ("image_channels", "audit_channels"):
            channels = getattr(normalized, key)
            names = [channel.name for channel in channels]
            if len(names) == len(set(names)):
                continue
            # Duplicate names make channel/proxy write-back non-idempotent.
            # Preserve the former final parse only for this legacy edge case.
            normalized = AICatConfig.from_dict(source)
            break
        return source, normalized

    def _load_initial_config_state(self) -> tuple[Dict[str, Any], AICatConfig]:
        """Load raw/runtime config together, reusing normalization when safe."""
        # Revision is deliberately kept out of the persisted JSON.  It is a
        # transport guard for browser snapshots.  The sidecar extends that
        # guard across plugin instances without exposing metadata in config.
        self._initialize_config_revision_state()
        result = load_json_file_result(self.config_path)
        return self._build_config_from_result(result)

    def _persist_config(self) -> None:
        with self._config_lock:
            if getattr(self, "_config_storage_blocked", False):
                raise RuntimeError("配置文件读取失败，已停止覆盖原文件")
            with _cross_process_file_lock(self._config_lock_path()):
                disk_revision, disk_fingerprint, changed = self._read_config_revision_state()
                local_fingerprint = getattr(self, "_config_fingerprint", None)
                local_revision = max(1, int(getattr(self, "_config_revision", 1) or 1))

                # The caller has already applied the candidate to memory.  Do
                # this check before replacing the file so a stale instance can
                # safely roll its runtime state back in _apply_raw_config.
                if local_fingerprint is not None and local_fingerprint != disk_fingerprint:
                    if changed:
                        try:
                            self._write_config_revision_state(disk_revision, disk_fingerprint)
                        except Exception:
                            pass
                    raise ConfigRevisionConflictError(local_revision, disk_revision)
                if local_fingerprint is not None and local_revision != disk_revision:
                    raise ConfigRevisionConflictError(local_revision, disk_revision)

                web_config = self._strip_web_startup_config(self.raw_config)
                save_json_file(self.config_path, web_config)
                new_fingerprint = self._config_file_fingerprint()
                new_revision = max(local_revision, disk_revision, 1) + 1
                try:
                    self._write_config_revision_state(new_revision, new_fingerprint)
                except Exception:
                    # The config replace succeeded.  Keep the in-memory state
                    # current; a later writer will reconcile the sidecar from
                    # the fingerprint if the optional metadata write failed.
                    logger.warning(
                        "[SelfieImage] 配置 revision 元数据写入失败，已保留配置文件",
                        exc_info=True,
                    )
                self._config_storage_status = {
                    "ok": True,
                    "status": "ok",
                    "error": "",
                    "source": self.config_path,
                }
                self._config_revision = new_revision
                self._config_fingerprint = new_fingerprint

    def get_config_revision(self) -> int:
        """Return the shared revision used for conditional web writes."""
        return self._peek_config_revision()

    def _apply_raw_config(self, raw: Dict[str, Any]) -> None:
        raw = self._strip_web_startup_config(raw)
        next_config = strip_channel_timeouts(
            normalize_legacy_keys(normalize_config_tree(deep_merge(DEFAULT_CONFIG, raw)))
        )
        next_config["web"] = copy.deepcopy(self.key_config["web"])
        _ensure_channel_ids(next_config)
        next_runtime = AICatConfig.from_dict(next_config)
        for key in ("proxies", "image_channels", "audit_channels"):
            next_config[key] = copy.deepcopy(next_runtime.raw[key])
        next_config["monitoring"] = copy.deepcopy(next_runtime.raw["monitoring"])
        next_config["group_chat_configs"] = copy.deepcopy(next_runtime.group_chat_configs)
        next_config.setdefault("image", {})["max_concurrent_tasks"] = next_runtime.image_max_concurrent_tasks
        previous_raw = getattr(self, "raw_config", None)
        previous_config = getattr(self, "config", None)
        scheduler = getattr(self, "_image_scheduler", None)
        previous_limit = getattr(previous_config, "image_max_concurrent_tasks", None)
        self.raw_config = next_config
        self.config = next_runtime
        try:
            self._persist_config()
        except Exception:
            if previous_raw is not None:
                self.raw_config = previous_raw
            if previous_config is not None:
                self.config = previous_config
            if scheduler is not None and previous_limit is not None:
                scheduler.set_limit(previous_limit)
            raise
        if scheduler is None:
            from ..generation.image_scheduler import ImageJobScheduler

            self._image_scheduler = ImageJobScheduler(self.config.image_max_concurrent_tasks)
        else:
            scheduler.set_limit(self.config.image_max_concurrent_tasks)

    def _start_web_server(self) -> None:
        if not self.config.web_enable:
            return
        host = str(getattr(self.config, "web_host", "") or "").strip()
        token = str(getattr(self.config, "web_token", "") or "").strip()
        if not token and host not in {"127.0.0.1", "localhost", "::1"}:
            logger.error(
                "[SelfieImage] 拒绝启动独立 Web：监听地址 %s 不是本机且 Token 为空。"
                "请设置 Web Token，或把监听地址改回 127.0.0.1。",
                host,
            )
            return
        try:
            self.web_server.start(host, self.config.web_port)
            logger.info(f"[SelfieImage] Flask Web 已启动: http://{host}:{self.config.web_port}")
        except Exception as exc:
            logger.error(f"[SelfieImage] Flask Web 启动失败: {exc}", exc_info=True)

    def get_config_for_web(self) -> Dict[str, Any]:
        self._refresh_config_from_disk_if_needed()
        # The browser only needs to know that a credential exists.  Returning
        # the actual key here made a read-only dashboard session a credential
        # exfiltration vector; save requests restore masked values below.
        return _mask_web_channel_credentials(self._strip_web_startup_config(self.raw_config))

    def export_config_for_web(self, *, raw: bool = False) -> Dict[str, Any]:
        self._refresh_config_from_disk_if_needed()
        if raw:
            # Raw export is explicit and operator-triggered. Never expose it
            # through the normal config GET response or browser state.
            exported = copy.deepcopy(self._strip_web_startup_config(self.raw_config))
        else:
            exported = redact_sensitive_data(self.get_config_for_web())
        if isinstance(exported, dict):
            exported["schema_version"] = int(exported.get("schema_version") or 2)
            if not raw:
                exported["_export_note"] = "API key、Token、代理密码已脱敏；导入前请补回凭据。"
        return exported

    def preview_config_import(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self._refresh_config_from_disk_if_needed()
        candidate = payload.get("config") if isinstance(payload.get("config"), dict) else payload
        if not isinstance(candidate, dict):
            raise ValueError("配置必须是 JSON 对象")
        candidate = _restore_web_channel_credentials(candidate, self.raw_config)
        candidate = _restore_web_proxy_credentials(candidate, self.raw_config)
        merged = deep_merge(self.raw_config, candidate)
        from ..core.models import preflight_config_channels
        report = preflight_config_channels(merged)
        return {
            "ok": bool(report.get("ok")),
            "schema_version": 2,
            "errors": report.get("errors", []),
            "config": redact_sensitive_data(candidate),
        }

    def import_config_from_web(
        self, payload: Dict[str, Any], *, expected_revision: Optional[int] = None
    ) -> Dict[str, Any]:
        candidate = payload.get("config") if isinstance(payload.get("config"), dict) else payload
        if not isinstance(candidate, dict):
            raise ValueError("配置必须是 JSON 对象")
        before = copy.deepcopy(self.raw_config)
        try:
            preview = self.preview_config_import(candidate)
            if not preview["ok"]:
                raise ConfigImportValidationError("配置预检未通过")
            return self.update_config_from_web(candidate, expected_revision=expected_revision)
        except ConfigRevisionConflictError:
            # A stale snapshot must never trigger the legacy rollback path:
            # the current in-memory config belongs to the other writer.
            raise
        except Exception:
            # Validation failures do not mutate state. Avoid rewriting the
            # same file (and advancing its revision) just to roll back a
            # candidate that was never published.
            if self.raw_config != before:
                self._apply_raw_config(before)
                self._persist_config()
            raise

    def list_proxies_for_web(self, *, mask_password: bool = True) -> List[Dict[str, Any]]:
        from ..core.models import normalize_proxies_list, public_proxy_row
        rows = normalize_proxies_list((self.raw_config or {}).get("proxies") or [])
        return [public_proxy_row(row, mask_password=mask_password) for row in rows]

    def _find_proxy_row(self, proxy_id: str) -> Dict[str, Any]:
        from ..core.models import normalize_proxies_list
        pid = str(proxy_id or "").strip()
        if not pid:
            raise ValueError("缺少代理 id")
        for row in normalize_proxies_list((self.raw_config or {}).get("proxies") or []):
            if str(row.get("id") or "") == pid:
                return row
        raise ValueError("代理不存在")

    async def test_proxy_connectivity(self, proxy_id: str = "", proxy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from ..core.models import normalize_proxy_entry
        from ..core.proxy import probe_proxy_connectivity
        if proxy_id:
            row = self._find_proxy_row(proxy_id)
        else:
            row = normalize_proxy_entry(proxy or {})
            if not row:
                raise ValueError("代理参数无效")
        result = await probe_proxy_connectivity(str(row.get("url") or ""))
        result["proxy_id"] = str(row.get("id") or proxy_id or "")
        result["proxy_name"] = str(row.get("name") or "")
        return result

    async def test_proxy_quality(self, proxy_id: str = "", proxy: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        from ..core.models import normalize_proxy_entry
        from ..core.proxy import probe_proxy_quality
        if proxy_id:
            row = self._find_proxy_row(proxy_id)
        else:
            row = normalize_proxy_entry(proxy or {})
            if not row:
                raise ValueError("代理参数无效")
        result = await probe_proxy_quality(str(row.get("url") or ""))
        result["proxy_id"] = str(row.get("id") or proxy_id or "")
        result["proxy_name"] = str(row.get("name") or "")
        return result

    def update_config_from_web(
        self, patch: Dict[str, Any], *, expected_revision: Optional[int] = None
    ) -> Dict[str, Any]:
        with self._config_lock:
            if expected_revision is not None and int(expected_revision) != self.get_config_revision():
                raise ConfigRevisionConflictError(expected_revision, self.get_config_revision())
            patch = self._strip_web_startup_config(patch)
            patch.pop("revision", None)
            patch = _restore_web_channel_credentials(patch, self.raw_config)
            patch = _restore_web_proxy_credentials(patch, self.raw_config)
            from ..core.models import normalize_proxies_list

            for row in patch.get("proxies") or []:
                if isinstance(row, dict) and normalize_proxies_list([row]) == []:
                    raise ValueError("代理配置无效，请检查地址、端口以及账号密码是否完整")
            merged = deep_merge(self.raw_config, patch)
            permission_patch = patch.get("permission")
            if isinstance(permission_patch, dict):
                for key in ("blocked_user_reasons", "whitelist_user_reasons"):
                    if key in permission_patch:
                        merged.setdefault("permission", {})[key] = copy.deepcopy(permission_patch[key])
            from ..core.models import preflight_config_channels, sanitize_channels_for_save

            # Soft-fix empty-model channels before merge persist (auto-disable).
            sanitize_channels_for_save(merged)
            if isinstance(patch, dict):
                sanitize_channels_for_save(patch)
            report = preflight_config_channels(merged)
            channel_keys = (
                "image_channels",
                "audit_channels",
                "imageChannels",
                "auditChannels",
            )
            if isinstance(patch, dict) and any(key in patch for key in channel_keys):
                if not report.get("ok"):
                    raise RuntimeError(report.get("message") or "渠道配置预检未通过")
                # Prefer sanitized tree from preflight when present.
                if isinstance(report.get("config"), dict):
                    for key in ("image_channels", "audit_channels"):
                        if key in report["config"]:
                            merged[key] = report["config"][key]
            self._apply_raw_config(merged)
            return self.get_config_for_web()
