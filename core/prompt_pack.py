"""Optional prompt-data packs downloaded from GitHub Releases.

The plugin ships no prompt catalogs in the release ZIP. Installed data lives
under ``<plugin.data_dir>/prompt_packs/<pack>/current``. Bundled development
copies remain readable as a migration fallback so upgrades never lose pools.
"""

from __future__ import annotations

import hashlib
import json
import logging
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
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from astrbot.api import logger
except ImportError:  # pragma: no cover - standalone validation
    logger = logging.getLogger(__name__)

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
        "command_hint": "/nai、/随机nai提示词、/随机nai生图",
        "detail": "NAI 4.5 / NAI 5 常规随机提示词、画师串与参考图规则",
    },
    "anima_characters": {
        "label": "Anima 角色库",
        "archive": "anima_characters_pack.zip",
        "paths": ("anima_characters/**",),
        "command_hint": "/查看nai提示词 --anima",
        "detail": "anima-tagger 离线 Danbooru 角色库：角色标签与常见外观",
        "extensions": (".json", ".md", ".gz", ".npz"),
        "max_member_bytes": 8 * 1024 * 1024,
        "max_archive_bytes": 16 * 1024 * 1024,
    },
}
PACK_IDS = tuple(PACK_SPECS)

# Mirrors follow fls-go's one-click installer probes (2026-12-30), with
# GitHub itself kept as the final fallback.  The first five are prefix
# accelerators: append the complete https://github.com/... URL.
MIRRORS = (
    ("gh.monlor", "https://gh.monlor.com/https://github.com/"),
    ("gh-proxy", "https://gh-proxy.com/https://github.com/"),
    ("edgeone", "https://edgeone.gh-proxy.org/https://github.com/"),
    ("gh-proxy.org", "https://gh-proxy.org/https://github.com/"),
    ("ghproxy.net", "https://ghproxy.net/https://github.com/"),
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


def _pack_spec(pack: str) -> Mapping[str, Any]:
    try:
        return PACK_SPECS[normalize_pack(pack)]
    except PromptPackError:
        return {}


def _pack_max_member_bytes(pack: str) -> int:
    spec = _pack_spec(pack)
    return int(spec.get("max_member_bytes") or MAX_MEMBER_BYTES)


def _pack_max_archive_bytes(pack: str) -> int:
    spec = _pack_spec(pack)
    return int(spec.get("max_archive_bytes") or MAX_ARCHIVE_BYTES)


def _manifest_member_allowed(pack: str, name: str) -> bool:
    spec = _pack_spec(pack)
    if name == "LICENSE":
        return bool(spec.get("extensions"))
    extensions = tuple(spec.get("extensions") or (".json", ".md"))
    return name.endswith(extensions)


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


def _pack_markers(pack: str, root: Path) -> tuple[Path, ...]:
    """Return the files that make one installed pack minimally usable."""
    if pack == "cos":
        return (root / "looks" / "index.json",)
    if pack == "random_image":
        return (root / "index.json",)
    if pack == "anima_characters":
        return tuple(root / name for name in (
            "meta.json", "characters.json.gz", "tags.json.gz", "character_tags.npz",
        ))
    return tuple(root / name for name in (
        "random_nai45_1.json", "random_nai45_2.json",
        "random_nai5_1.json", "random_nai5_2.json",
        "artist_presets.json", "reference.json",
    ))


def _healthy_pack_root(pack: str, root: Path) -> bool:
    markers = _pack_markers(pack, root)
    if not all(path.is_file() for path in markers):
        return False
    try:
        for path in markers[:1]:
            json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    return True


def _legacy_dir(pack: str) -> Path | None:
    root = Path(__file__).resolve().parents[1] / "data"
    if pack == "cos":
        return root / "cos"
    if pack == "random_image":
        return root / "random_image"
    if pack == "random_nai_sfw":
        return root / "nai"
    return None


def _legacy_disabled_marker(data_dir: str | os.PathLike[str], pack: str) -> Path:
    return _pack_root(data_dir, pack) / "legacy-disabled"


def _migration_marker(data_dir: str | os.PathLike[str]) -> Path:
    return Path(data_dir) / PACKS_ROOT / ".legacy-migration-v1"


def data_dir_for(pack: str, data_dir: str | os.PathLike[str]) -> Path | None:
    """Return healthy installed data, then a read-only bundled fallback."""
    pack = normalize_pack(pack)
    installed = install_dir(data_dir, pack)
    if installed.is_dir():
        nested = normalized_root(pack, installed)
        if _healthy_pack_root(pack, nested):
            return nested
    if _legacy_disabled_marker(data_dir, pack).exists():
        return None
    legacy = _legacy_dir(pack)
    if legacy and legacy.is_dir():
        if _healthy_pack_root(pack, legacy):
            return legacy
    return None


def installed_corrupt(data_dir: str | os.PathLike[str], pack: str) -> bool:
    """True when an installation exists but its reader-facing data is broken."""
    pack = normalize_pack(pack)
    installed = install_dir(data_dir, pack)
    if not installed.is_dir():
        return False
    return not _healthy_pack_root(pack, normalized_root(pack, installed))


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


def recover_corrupt_pack(data_dir: str | os.PathLike[str], pack: str, error: BaseException | None = None) -> dict[str, Any]:
    """Detach corrupt data, suppress bundled fallback, and redownload it."""
    pack = normalize_pack(pack)
    _deactivate(pack)
    marker = _legacy_disabled_marker(data_dir, pack)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"version": 1, "pack": pack}), encoding="utf-8")
    target = install_dir(data_dir, pack)
    if target.exists():
        logger.warning("提示词包数据损坏，准备重新下载: pack=%s error=%s", pack, error or "unknown")
        shutil.rmtree(target, ignore_errors=True)
    return start_download_task(data_dir, pack)


def corrupt_pack_message(data_dir: str | os.PathLike[str], pack: str, error: BaseException | None = None) -> str:
    """Start repair and produce the first-use command response."""
    task = recover_corrupt_pack(data_dir, pack, error)
    label = pack_label(pack)
    if task.get("status") in {"queued", "running"}:
        return f"{label}数据损坏，已自动重新下载。请稍后重试，也可在 Web「预设管理」查看进度。"
    return f"{label}数据损坏且重新下载失败：{task.get('error') or task.get('message') or '未知错误'}"


def require_or_start(data_dir: str | os.PathLike[str], pack: str) -> Path:
    """Ensure a pack exists; repair a corrupt install or start a download."""
    resolved = data_dir_for(pack, data_dir)
    if resolved is not None:
        try:
            _activate(pack, resolved)
            return normalized_root(pack, resolved)
        except PromptPackError as exc:
            reason = exc
            corrupt = True
    else:
        reason = None
        corrupt = installed_corrupt(data_dir, pack)
    if corrupt:
        message = corrupt_pack_message(data_dir, pack, reason)
        raise PromptPackError(message)
    task = start_download_task(data_dir, pack)
    label = pack_label(pack)
    if task.get("status") in {"queued", "running"}:
        raise PromptPackError(
            f"{label}数据尚未下载，已自动开始下载。请稍后重试，也可在 Web「预设管理」查看进度。"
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
        elif pack == "anima_characters":
            from ..generation import anima_character_db
            if anima_character_db.data_path() != resolved:
                anima_character_db.configure_data_path(resolved)
    except Exception as exc:
        logger.exception("提示词包激活失败: pack=%s path=%s", pack, resolved)
        raise PromptPackError(f"{pack_label(pack)}数据读取失败：{exc}") from exc


def _deactivate(pack: str) -> None:
    """Detach readers from a path that is no longer guaranteed to exist."""
    try:
        if pack == "random_image":
            from ..prompts import random_image_pool
            random_image_pool.configure_data_path(None)
        elif pack == "random_nai_sfw":
            from ..nai import random_prompts
            random_prompts.configure_data_path(None)
        elif pack == "anima_characters":
            from ..generation import anima_character_db
            anima_character_db.configure_data_path(None)
        elif pack == "cos":
            from ..cos import cos_looks, cos_looks_loader
            cos_looks_loader.clear_catalog_state()
            cos_looks._sync_loader_state()
    except Exception:
        logger.exception("提示词包失活失败: pack=%s", pack)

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
    max_bytes: int = MAX_ARCHIVE_BYTES,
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
            if total > max_bytes:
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
                    if written > max_bytes:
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


def _stream_to_head(url: str, *, timeout: int, max_bytes: int = 65536) -> tuple[int, float]:
    """Read enough of a probe URL to measure reachability and throughput."""
    started = time.monotonic()
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=max(5, min(timeout, 20))) as response:
            status = int(getattr(response, "status", 200) or 200)
            if status >= 400:
                raise PromptPackError(f"HTTP {status}")
            read = 0
            while read < max_bytes:
                chunk = response.read(min(16384, max_bytes - read))
                if not chunk:
                    break
                read += len(chunk)
            if read <= 0:
                raise PromptPackError("下载源返回空内容")
    except urllib.error.HTTPError as exc:
        raise PromptPackError(f"HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise PromptPackError(f"下载源不可用：{exc}") from exc
    elapsed = max(0.001, time.monotonic() - started)
    return read, read / elapsed


def probe_mirrors(*, asset: str, timeout: int, should_stop: Callable[[], bool] | None = None) -> list[tuple[str, str]]:
    """Probe all sources concurrently and return the fastest usable order."""
    order: list[tuple[str, str, float]] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, len(MIRRORS)), thread_name_prefix="prompt-pack-probe") as pool:
        futures = {
            pool.submit(_stream_to_head, _url_for(base, asset), timeout=timeout): (label, base)
            for label, base in MIRRORS
        }
        for future in as_completed(futures):
            if should_stop and should_stop():
                raise DownloadCancelled("下载已取消")
            label, base = futures[future]
            try:
                _read, speed = future.result()
                order.append((label, base, speed))
            except Exception as exc:
                errors.append(f"{_mirror_label(label)}：{exc}")
    order.sort(key=lambda item: (-item[2], item[0]))
    if not order:
        raise PromptPackError("所有下载源均不可用：" + "；".join(errors))
    return [(label, base) for label, base, _speed in order]


def _download_with_fallback(
    asset: str,
    *,
    destination: Path,
    timeout: int,
    report: Callable[[dict[str, Any]], None],
    should_stop: Callable[[], bool] | None,
    expected_bytes: Any = None,
    mirror_order: list[tuple[str, str]] | None = None,
    max_bytes: int = MAX_ARCHIVE_BYTES,
) -> str:
    errors: list[str] = []
    order = list(mirror_order or _PREFERRED_MIRRORS or MIRRORS)
    for label, base in order:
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
            _stream_to_file(
                url, destination, timeout=timeout, progress=on_progress,
                should_stop=should_stop, max_bytes=max_bytes,
            )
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
    if type(archive.get("size")) is not int or not 0 < archive["size"] <= _pack_max_archive_bytes(pack):
        raise PromptPackError("清单压缩包体积非法")
    digest = archive.get("sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise PromptPackError("清单压缩包哈希非法")
    files = value.get("files")
    if not isinstance(files, Mapping) or not files or len(files) > MAX_FILES:
        raise PromptPackError("清单文件列表非法")
    for name, info in files.items():
        if (
            not isinstance(name, str) or not _safe_member(name)
            or not _manifest_member_allowed(pack, name)
        ):
            raise PromptPackError(f"清单包含非法文件：{name}")
        if not isinstance(info, Mapping):
            raise PromptPackError(f"清单条目格式错误：{name}")
        size = info.get("size")
        file_digest = info.get("sha256")
        if type(size) is not int or not 0 < size <= _pack_max_member_bytes(pack):
            raise PromptPackError(f"清单文件体积非法：{name}")
        if not isinstance(file_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", file_digest):
            raise PromptPackError(f"清单文件哈希非法：{name}")
    return dict(value)


def _safe_member(name: str) -> bool:
    path = Path(name)
    return bool(name) and not path.is_absolute() and ".." not in path.parts and "\\" not in name


def _extract(archive: Path, manifest: Mapping[str, Any], target: Path) -> None:
    expected = manifest["files"]
    member_limit = _pack_max_member_bytes(str(manifest.get("pack") or ""))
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
                if info.file_size > member_limit:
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


def _legacy_file_allowed(pack: str, path: Path) -> bool:
    if not path.is_file():
        return False
    if pack == "anima_characters":
        return False
    if pack == "cos":
        return path.suffix == ".json" and "research" not in path.parts
    if pack == "random_image":
        return path.suffix in {".json", ".md"}
    return (
        path.suffix == ".json"
        and (
            path.name in {"artist_presets.json", "reference.json"}
            or (
                path.name.startswith(("random_nai45_", "random_nai5_"))
                and "_nsfw_" not in path.name
            )
        )
    )


def _copy_or_link(source: Path, destination: Path) -> None:
    try:
        link = getattr(os, "link", None)
        if link is None:
            raise OSError("hard links unsupported")
        link(source, destination)
    except (OSError, AttributeError):
        shutil.copy2(source, destination)


def _copy_legacy_tree(pack: str, source: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for path in source.rglob("*"):
        if not _legacy_file_allowed(pack, path):
            continue
        relative = path.relative_to(source)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_or_link(path, target)


def _legacy_pack_source(pack: str) -> Path | None:
    """Return a healthy repository copy that predates external packs."""
    legacy = _legacy_dir(pack)
    return legacy if legacy and _healthy_pack_root(pack, legacy) else None


def migrate_legacy_packs(data_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Copy healthy bundled catalogs into the installed-pack layout once."""
    migrated: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    marker = _migration_marker(data_dir)
    if marker.exists():
        return {"migrated": migrated, "skipped": skipped, "failed": failed}
    for pack in PACK_IDS:
        target = install_dir(data_dir, pack)
        source = _legacy_pack_source(pack)
        if target.is_dir():
            if source is None or data_dir_for(pack, data_dir) is not None:
                skipped.append(pack)
                continue
            logger.warning("提示词包安装损坏，准备用随包数据恢复: pack=%s", pack)
        if source is None:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".pack-migrate-", dir=target.parent))
        try:
            files = staging / "files"
            _copy_legacy_tree(pack, source, files)
            (files / "install.json").write_text(json.dumps({
                "version": 1, "pack": pack, "release": "bundled-migration",
                "installed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "files": sum(1 for path in files.rglob("*") if path.is_file()),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            backup = target.with_name(f"{target.name}.old")
            shutil.rmtree(backup, ignore_errors=True)
            if target.exists():
                target.replace(backup)
            try:
                files.replace(target)
            except Exception:
                if backup.exists() and not target.exists():
                    backup.replace(target)
                raise
            shutil.rmtree(backup, ignore_errors=True)
            migrated.append(pack)
            logger.info("提示词包迁移完成: pack=%s source=%s", pack, source)
        except Exception:
            failed.append(pack)
            logger.exception("提示词包迁移失败: pack=%s source=%s", pack, source)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
    if failed:
        logger.warning("提示词包迁移未全部完成，下次启动继续重试: %s", ", ".join(failed))
        return {"migrated": migrated, "skipped": skipped, "failed": failed}
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"version": 1, "migrated": migrated}), encoding="utf-8")
    except OSError:
        logger.warning("提示词包迁移标记写入失败: %s", marker)
    return {"migrated": migrated, "skipped": skipped, "failed": failed}


def install(data_dir: str | os.PathLike[str], pack: str, *, timeout: int = 120, progress: Callable[[dict[str, Any]], None] | None = None, should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
    pack = normalize_pack(pack)
    target = install_dir(data_dir, pack)
    target.parent.mkdir(parents=True, exist_ok=True)
    report = progress or (lambda _state: None)
    workdir = Path(tempfile.mkdtemp(prefix=".pack-dl-", dir=target.parent))
    try:
        manifest_path = workdir / MANIFEST_NAME
        archive_path = workdir / pack_archive(pack)
        report({"phase": "probe", "message": "正在并发测速下载源…", "percent": 0})
        mirror_order = probe_mirrors(
            asset=f"{pack}_manifest.json", timeout=timeout, should_stop=should_stop,
        )
        archive_limit = _pack_max_archive_bytes(pack)
        _download_with_fallback(
            f"{pack}_manifest.json", destination=manifest_path, timeout=timeout,
            report=report, should_stop=should_stop, mirror_order=mirror_order,
            max_bytes=archive_limit,
        )
        manifest = _validate_manifest(pack, json.loads(manifest_path.read_text(encoding="utf-8")))
        _download_with_fallback(
            pack_archive(pack), destination=archive_path, timeout=timeout, report=report,
            should_stop=should_stop, expected_bytes=manifest["archive"]["size"],
            mirror_order=mirror_order, max_bytes=archive_limit,
        )
        if _sha256_file(archive_path) != manifest["archive"]["sha256"]:
            raise PromptPackError("压缩包整体哈希校验失败")
        report({"phase": "install", "message": "正在校验并安装…", "percent": 100, "downloaded": archive_path.stat().st_size, "total": archive_path.stat().st_size})
        _extract(archive_path, manifest, target)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    _legacy_disabled_marker(data_dir, pack).unlink(missing_ok=True)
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
    corrupt = installed_corrupt(data_dir, pack)
    return {
        "pack": pack,
        "label": pack_label(pack),
        "installed": resolved is not None,
        "corrupt": corrupt,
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
        try:
            clear_data_caches()
            resolved = data_dir_for(pack, task_dir)
            if resolved is None:
                raise PromptPackError("安装完成但数据目录不可用")
            _activate(pack, resolved)
        except Exception as exc:
            with _TASK_LOCK:
                state.status = "failed"
                state.error = str(exc)
                state.message = f"安装后激活失败：{exc}"
                state.finished_at = time.time()
            return
        with _TASK_LOCK:
            state.status = "succeeded"
            state.percent = 100
            state.message = f"{pack_label(pack)}已安装"
            state.finished_at = time.time()
            state.result = result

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
    with _TASK_LOCK:
        state = _TASKS.get(pack)
        if state and state.status in {"queued", "running"}:
            raise PromptPackError(f"{pack_label(pack)}正在下载，请先取消下载")
    target = install_dir(data_dir, pack)
    _deactivate(pack)
    marker = _legacy_disabled_marker(data_dir, pack)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"version": 1, "pack": pack}), encoding="utf-8")
    shutil.rmtree(target, ignore_errors=True)
    shutil.rmtree(target.with_name(f"{target.name}.old"), ignore_errors=True)
    with _TASK_LOCK:
        _TASKS.pop(pack, None)
    clear_data_caches()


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
    try:
        from ..generation import anima_character_db
        anima_character_db.clear_cache()
    except Exception:
        pass
