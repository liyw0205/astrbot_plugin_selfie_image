"""Optional prompt-data packs downloaded from GitHub Releases.

The plugin ships no prompt catalogs in the release ZIP. Installed data lives
under ``<plugin.data_dir>/prompt_packs/<pack>/current``. Bundled development
copies remain readable as a migration fallback so upgrades never lose pools.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO = "liyw0205/astrbot_plugin_selfie_image"
RELEASE_TAG = "prompt-packs-v1"
PACKS_ROOT = "prompt_packs"
MANIFEST_NAME = "manifest.json"
MAX_ARCHIVE_BYTES = 24 * 1024 * 1024
MAX_MEMBER_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 64 * 1024 * 1024
MAX_FILES = 400
STALL_SECONDS = 15
USER_AGENT = "SelfieImage-PromptPack/1.0"

PACK_SPECS = {
    "cos": {
        "label": "COS 池",
        "archive": "cos_pack.zip",
        "paths": ("cos/**",),
        "command_hint": "/看看COS",
        "detail": "COS 套装与服装提示词",
    },
    "random_image": {
        "label": "随机提示词",
        "archive": "random_image_pack.zip",
        "paths": ("random_image/**",),
        "command_hint": "/随机提示词、/随机生图",
        "detail": "分类随机提示词库",
    },
    "random_nai_sfw": {
        "label": "NAI 常规提示词",
        "archive": "random_nai_sfw_pack.zip",
        "paths": ("nai/**",),
        "command_hint": "/随机nai提示词、/随机nai生图",
        "detail": "NAI 4.5 / NAI 5 常规随机提示词",
    },
}
PACK_IDS = tuple(PACK_SPECS)

MIRRORS = (
    ("gh-proxy", "https://gh-proxy.com/https://github.com/"),
    ("ghfast", "https://ghfast.top/https://github.com/"),
    ("ghproxy", "https://ghproxy.net/https://github.com/"),
    ("github", "https://github.com/"),
)

_TASK_LOCK = threading.RLock()
_TASKS: dict[str, "DownloadState"] = {}
_PREFERRED_MIRRORS: list[tuple[str, str]] = []


class PromptPackError(RuntimeError):
    """A pack cannot be downloaded, validated, or installed."""


class DownloadCancelled(PromptPackError):
    """The user cancelled an in-flight pack download."""


@dataclass
class DownloadState:
    task_id: str
    pack: str
    status: str = "queued"
    phase: str = ""
    message: str = "排队中…"
    mirror: str = ""
    mirror_label: str = ""
    downloaded: int = 0
    total: int = 0
    percent: int = 0
    speed_bps: int = 0
    elapsed_seconds: float = 0.0
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    cancel_requested: bool = False
    result: dict[str, Any] | None = None


def normalize_pack(pack: str) -> str:
    value = str(pack or "").strip().lower().replace("-", "_")
    if value not in PACK_SPECS:
        raise PromptPackError(f"不支持的数据包：{pack}")
    return value


def pack_label(pack: str) -> str:
    return str(PACK_SPECS[normalize_pack(pack)]["label"])


def pack_archive(pack: str) -> str:
    return str(PACK_SPECS[normalize_pack(pack)]["archive"])


def _pack_root(data_dir: str | os.PathLike[str], pack: str) -> Path:
    return Path(data_dir) / PACKS_ROOT / normalize_pack(pack)


def install_dir(data_dir: str | os.PathLike[str], pack: str) -> Path:
    return _pack_root(data_dir, pack) / "current"


def normalized_root(pack: str, root: Path) -> Path:
    """Archives keep their source prefix; return the directory readers expect."""
    prefix = Path(str(PACK_SPECS[normalize_pack(pack)]["paths"][0]).split("/", 1)[0])
    nested = root / prefix
    return nested if nested.is_dir() else root


def _legacy_dir(pack: str) -> Path | None:
    root = Path(__file__).resolve().parents[1] / "data"
    if pack == "cos":
        return root / "cos"
    if pack == "random_image":
        return root / "random_image"
    if pack == "random_nai_sfw":
        return root / "nai"
    return None


def data_dir_for(pack: str, data_dir: str | os.PathLike[str]) -> Path | None:
    """Return installed data, then a bundled development copy, if present."""
    pack = normalize_pack(pack)
    installed = install_dir(data_dir, pack)
    if installed.is_dir():
        nested = normalized_root(pack, installed)
        marker = nested / ("looks/index.json" if pack == "cos" else "index.json")
        if pack == "random_nai_sfw":
            needed = ("random_nai45_1.json", "random_nai45_2.json", "random_nai5_1.json", "random_nai5_2.json")
            if all((nested / name).is_file() for name in needed):
                return nested
        elif marker.is_file():
            return nested
    legacy = _legacy_dir(normalize_pack(pack))
    if legacy and legacy.is_dir():
        if pack == "cos":
            return legacy if (legacy / "looks" / "index.json").is_file() else None
        if pack == "random_image":
            return legacy if (legacy / "index.json").is_file() else None
        if pack == "random_nai_sfw":
            needed = ("random_nai45_1.json", "random_nai45_2.json", "random_nai5_1.json", "random_nai5_2.json")
            return legacy if all((legacy / name).is_file() for name in needed) else None
    return None


def is_installed(data_dir: str | os.PathLike[str], pack: str) -> bool:
    return data_dir_for(pack, data_dir) == install_dir(data_dir, pack)


def ensure_available(data_dir: str | os.PathLike[str], pack: str) -> Path:
    resolved = data_dir_for(pack, data_dir)
    if resolved is not None:
        _activate(pack, resolved)
        return normalized_root(pack, resolved)
    label = pack_label(pack)
    raise PromptPackError(
        f"{label}数据尚未下载。请在 Web「预设管理」点「下载数据包」，"
        f"或在机器人发送 {PACK_SPECS[normalize_pack(pack)]['command_hint']} 自动下载。"
    )


def require_or_start(data_dir: str | os.PathLike[str], pack: str) -> Path:
    """Ensure a pack exists; start its background download when missing."""
    resolved = data_dir_for(pack, data_dir)
    if resolved is not None:
        _activate(pack, resolved)
        return normalized_root(pack, resolved)
    task = start_download_task(data_dir, pack)
    label = pack_label(pack)
    if task.get("status") in {"queued", "running"}:
        raise PromptPackError(
            f"{label}数据尚未下载，已自动开始下载，请稍后重试。"
            f"也可在 Web「预设管理」查看进度。"
        )
    if task.get("status") == "succeeded":
        return ensure_available(data_dir, pack)
    raise PromptPackError(f"{label}数据下载失败：{task.get('error') or task.get('message') or '未知错误'}")


def _activate(pack: str, resolved: Path) -> None:
    try:
        if pack == "cos":
            from ..cos import cos_looks_loader
            if Path(cos_looks_loader.COS_DATA_DIR) != resolved or not cos_looks_loader.COS_JSON_LOOK_SETS:
                cos_looks_loader.reload_catalog(str(resolved))
        elif pack == "random_image":
            from ..prompts import random_image_pool
            if random_image_pool.data_path() != resolved:
                random_image_pool.configure_data_path(resolved)
        elif pack == "random_nai_sfw":
            from ..nai import random_prompts
            if random_prompts.data_path() != resolved:
                random_prompts.configure_data_path(resolved)
    except Exception:
        pass

def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _url_for(base: str, asset: str) -> str:
    return f"{base}{REPO}/releases/download/{RELEASE_TAG}/{asset}"


def _mirror_label(name: str) -> str:
    for label, _base in MIRRORS:
        if label == name:
            return "GitHub 直连" if label == "github" else label
    return name or "未知源"


def _stream_to_file(
    url: str,
    destination: Path,
    *,
    timeout: int,
    progress: Callable[[int, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    total = 0
    written = 0
    last_data = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=max(5, min(timeout, 30))) as response:
            try:
                total = int(response.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            if total > MAX_ARCHIVE_BYTES:
                raise PromptPackError("资源体积异常")
            with destination.open("wb") as handle:
                while True:
                    if should_stop and should_stop():
                        raise DownloadCancelled("下载已取消")
                    if time.monotonic() - last_data > STALL_SECONDS:
                        raise PromptPackError("下载停滞，切换加速源")
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    last_data = time.monotonic()
                    written += len(chunk)
                    if written > MAX_ARCHIVE_BYTES:
                        raise PromptPackError("资源体积超过上限")
                    handle.write(chunk)
                    if progress:
                        progress(written, total)
    except DownloadCancelled:
        raise
    except PromptPackError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise PromptPackError("发行版资源不存在，请检查 Release 是否已发布") from exc
        raise PromptPackError(f"下载失败：HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PromptPackError(f"下载源不可用：{exc}") from exc
    if written <= 0:
        raise PromptPackError("下载源返回空内容")
    return written


def _download_with_fallback(
    asset: str,
    *,
    destination: Path,
    timeout: int,
    report: Callable[[dict[str, Any]], None],
    should_stop: Callable[[], bool] | None,
    expected_bytes: Any = None,
) -> str:
    errors: list[str] = []
    mirror_order = _PREFERRED_MIRRORS or list(MIRRORS)
    for label, base in mirror_order:
        if should_stop and should_stop():
            raise DownloadCancelled("下载已取消")
        url = _url_for(base, asset)
        report({
            "phase": "download", "mirror": label, "mirror_label": _mirror_label(label),
            "message": f"正在通过 {_mirror_label(label)} 下载…",
            "downloaded": 0, "total": int(expected_bytes or 0), "percent": 0,
            "elapsed_seconds": 0.0,
        })
        started = time.monotonic()
        last_emit = 0.0

        def on_progress(written: int, total: int) -> None:
            nonlocal last_emit
            now = time.monotonic()
            if now - last_emit < 0.4 and (not total or written < total):
                return
            last_emit = now
            percent = min(99, int(written * 100 / total)) if total else 0
            elapsed = max(0.001, now - started)
            report({
                "phase": "download", "mirror": label, "mirror_label": _mirror_label(label),
                "message": f"正在通过 {_mirror_label(label)} 下载…",
                "downloaded": written, "total": total, "percent": percent,
                "speed_bps": int(written / elapsed), "elapsed_seconds": round(elapsed, 1),
            })

        try:
            _stream_to_file(url, destination, timeout=timeout, progress=on_progress, should_stop=should_stop)
            globals()["_PREFERRED_MIRRORS"] = [(label, base)] + [
                (other, other_base) for other, other_base in MIRRORS if other != label
            ]
            return label
        except DownloadCancelled:
            raise
        except PromptPackError as exc:
            errors.append(f"{_mirror_label(label)}：{exc}")
            destination.unlink(missing_ok=True)
    raise PromptPackError("所有下载源均失败：" + "；".join(errors))


def _validate_manifest(pack: str, value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or value.get("version") != 1:
        raise PromptPackError("清单格式不受支持")
    if value.get("pack") != pack:
        raise PromptPackError("清单数据包类型不匹配")
    archive = value.get("archive")
    if not isinstance(archive, Mapping):
        raise PromptPackError("清单缺少压缩包信息")
    if archive.get("name") != pack_archive(pack):
        raise PromptPackError("清单压缩包名称不匹配")
    if type(archive.get("size")) is not int or not 0 < archive["size"] <= MAX_ARCHIVE_BYTES:
        raise PromptPackError("清单压缩包体积非法")
    digest = archive.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise PromptPackError("清单压缩包哈希非法")
    files = value.get("files")
    if not isinstance(files, Mapping) or not files or len(files) > MAX_FILES:
        raise PromptPackError("清单文件列表非法")
    for name, info in files.items():
        if not isinstance(name, str) or not _safe_member(name) or not name.endswith((".json", ".md")):
            raise PromptPackError(f"清单包含非法文件：{name}")
        if not isinstance(info, Mapping):
            raise PromptPackError(f"清单条目格式错误：{name}")
        size = info.get("size")
        file_digest = info.get("sha256")
        if type(size) is not int or not 0 < size <= MAX_MEMBER_BYTES:
            raise PromptPackError(f"清单文件体积非法：{name}")
        if not isinstance(file_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", file_digest):
            raise PromptPackError(f"清单文件哈希非法：{name}")
    return dict(value)


def _safe_member(name: str) -> bool:
    path = Path(name)
    return bool(name) and not path.is_absolute() and ".." not in path.parts and "\\" not in name


def _extract(archive: Path, manifest: Mapping[str, Any], target: Path) -> None:
    expected = manifest["files"]
    root = target.parent
    temp = Path(tempfile.mkdtemp(prefix=".pack-", dir=root.parent))
    try:
        staging = temp / "files"
        staging.mkdir()
        total = 0
        with zipfile.ZipFile(archive) as bundle:
            names = [info.filename for info in bundle.infolist() if not info.is_dir()]
            if sorted(names) != sorted(expected):
                raise PromptPackError("压缩包内容与清单不一致")
            for info in bundle.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                if not _safe_member(name):
                    raise PromptPackError(f"压缩包包含非法路径：{name}")
                if info.file_size > MAX_MEMBER_BYTES:
                    raise PromptPackError(f"{name}：解压体积超限")
                total += info.file_size
                if total > MAX_TOTAL_BYTES:
                    raise PromptPackError("压缩包解压总体积超限")
                try:
                    data = bundle.read(info)
                except zipfile.BadZipFile as exc:
                    raise PromptPackError(f"{name}：压缩包损坏") from exc
                entry = expected[name]
                if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
                    raise PromptPackError(f"{name}：哈希校验失败")
                destination = staging / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(data)
        (staging / "install.json").write_text(json.dumps({
            "version": 1,
            "pack": manifest["pack"],
            "release": str(manifest.get("release") or RELEASE_TAG),
            "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "files": len(expected),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        backup = target.with_name(f"{target.name}.old")
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        if target.exists():
            target.replace(backup)
        try:
            staging.replace(target)
        except Exception:
            if backup.exists() and not target.exists():
                backup.replace(target)
            raise
        shutil.rmtree(backup, ignore_errors=True)
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def install(data_dir: str | os.PathLike[str], pack: str, *, timeout: int = 120, progress: Callable[[dict[str, Any]], None] | None = None, should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
    pack = normalize_pack(pack)
    target = install_dir(data_dir, pack)
    target.parent.mkdir(parents=True, exist_ok=True)
    create = getattr(target.parent, "mkdir", None)
    report = progress or (lambda _state: None)
    workdir = Path(tempfile.mkdtemp(prefix=".pack-dl-", dir=target.parent))
    try:
        manifest_path = workdir / MANIFEST_NAME
        archive_path = workdir / pack_archive(pack)
        _download_with_fallback(f"{pack}_manifest.json", destination=manifest_path, timeout=timeout, report=report, should_stop=should_stop)
        manifest = _validate_manifest(pack, json.loads(manifest_path.read_text(encoding="utf-8")))
        _download_with_fallback(pack_archive(pack), destination=archive_path, timeout=timeout, report=report, should_stop=should_stop, expected_bytes=manifest["archive"]["size"])
        if _sha256_file(archive_path) != manifest["archive"]["sha256"]:
            raise PromptPackError("压缩包整体哈希校验失败")
        report({"phase": "install", "message": "正在校验并安装…", "percent": 100, "downloaded": archive_path.stat().st_size, "total": archive_path.stat().st_size})
        _extract(archive_path, manifest, target)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return status(data_dir, pack)


def status(data_dir: str | os.PathLike[str], pack: str) -> dict[str, Any]:
    pack = normalize_pack(pack)
    installed_dir = install_dir(data_dir, pack)
    resolved = data_dir_for(pack, data_dir)
    meta: dict[str, Any] = {}
    try:
        meta = json.loads((installed_dir / "install.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {}
    task = task_snapshot(pack)
    return {
        "pack": pack,
        "label": pack_label(pack),
        "installed": resolved is not None,
        "installed_dir": str(resolved or ""),
        "bundled_fallback": bool(resolved and resolved != installed_dir),
        "release": str(meta.get("release") or ""),
        "installed_at": str(meta.get("installed_at") or ""),
        "files": int(meta.get("files") or 0),
        "download_task": task,
        "command_hint": str(PACK_SPECS[pack]["command_hint"]),
        "detail": str(PACK_SPECS[pack].get("detail") or ""),
        "mirrors": [{"id": label, "label": _mirror_label(label)} for label, _base in MIRRORS],
    }


def statuses(data_dir: str | os.PathLike[str]) -> dict[str, Any]:
    return {"packs": {pack: status(data_dir, pack) for pack in PACK_IDS}}


def start_download_task(data_dir: str | os.PathLike[str], pack: str) -> dict[str, Any]:
    pack = normalize_pack(pack)
    task_dir = str(data_dir)
    with _TASK_LOCK:
        current = _TASKS.get(pack)
        if current and current.status in {"queued", "running"}:
            return _snapshot(current) or {}
        state = DownloadState(task_id=f"pack-{pack}-{int(time.time() * 1000)}", pack=pack)
        _TASKS[pack] = state

    def worker() -> None:
        with _TASK_LOCK:
            state.status = "running"
            state.started_at = time.time()
        try:
            result = install(task_dir, pack, progress=lambda update: _apply_progress(state, update), should_stop=lambda: state.cancel_requested)
        except DownloadCancelled:
            with _TASK_LOCK:
                state.status = "cancelled"
                state.message = "下载已取消"
                state.finished_at = time.time()
            return
        except Exception as exc:
            with _TASK_LOCK:
                state.status = "failed"
                state.error = str(exc)
                state.message = f"下载失败：{exc}"
                state.finished_at = time.time()
            return
        with _TASK_LOCK:
            state.status = "succeeded"
            state.percent = 100
            state.message = f"{pack_label(pack)}已安装"
            state.finished_at = time.time()
            state.result = result
        clear_data_caches()
        _activate(pack, install_dir(task_dir, pack))

    threading.Thread(target=worker, name=f"prompt-pack-{pack}", daemon=True).start()
    return _snapshot(state) or {}


def _apply_progress(state: DownloadState, update: Mapping[str, Any]) -> None:
    with _TASK_LOCK:
        if _TASKS.get(state.pack) is not state:
            return
        for key in ("phase", "message", "mirror", "mirror_label", "downloaded", "total", "percent", "speed_bps", "elapsed_seconds"):
            if key in update and update[key] is not None:
                setattr(state, key, update[key])


def _snapshot(state: DownloadState | None) -> dict[str, Any] | None:
    if state is None:
        return None
    with _TASK_LOCK:
        elapsed = (state.finished_at or time.time()) - (state.started_at or time.time())
        return {
            "task_id": state.task_id, "pack": state.pack, "status": state.status,
            "phase": state.phase, "message": state.message, "mirror": state.mirror,
            "mirror_label": state.mirror_label, "downloaded": state.downloaded,
            "total": state.total, "percent": state.percent, "speed_bps": state.speed_bps,
            "error": state.error, "elapsed_seconds": state.elapsed_seconds or round(max(0.0, elapsed), 1),
            "result": state.result,
        }


def task_snapshot(pack: str = "") -> dict[str, Any] | list[dict[str, Any]] | None:
    with _TASK_LOCK:
        if pack:
            return _snapshot(_TASKS.get(normalize_pack(pack)))
        return [snapshot for state in _TASKS.values() if (snapshot := _snapshot(state)) is not None]


def cancel_download_task(pack: str) -> dict[str, Any] | None:
    with _TASK_LOCK:
        state = _TASKS.get(normalize_pack(pack))
        if state and state.status in {"queued", "running"}:
            state.cancel_requested = True
            state.message = "正在取消…"
        return _snapshot(state) or {}


def remove(data_dir: str | os.PathLike[str], pack: str) -> None:
    pack = normalize_pack(pack)
    target = install_dir(data_dir, pack)
    shutil.rmtree(target, ignore_errors=True)
    shutil.rmtree(target.with_name(f"{target.name}.old"), ignore_errors=True)
    with _TASK_LOCK:
        _TASKS.pop(pack, None)


def clear_data_caches() -> None:
    """Best-effort invalidation across pools after an install/remove."""
    try:
        from ..prompts import random_image_pool
        random_image_pool.clear_random_image_cache()
    except Exception:
        pass
    try:
        from ..nai.random_prompts import clear_random_nai_cache
        clear_random_nai_cache()
    except Exception:
        pass
    try:
        from ..webui import random_prompt_catalog
        cache_clear = getattr(random_prompt_catalog, "clear_random_prompt_catalog_cache", None)
        if callable(cache_clear):
            cache_clear()
    except Exception:
        pass
    try:
        from ..webui.nai_prompt_catalog import clear_nai_prompt_catalog_cache
        clear_nai_prompt_catalog_cache()
    except Exception:
        pass
    try:
        from ..cos import cos_looks
        if getattr(cos_looks, "COS_LOOK_SETS", None):
            cos_looks._sync_loader_state()
    except Exception:
        pass
