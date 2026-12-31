"""Download and validate the optional NSFW random-NAI prompt pack.

The pack is intentionally *not* bundled with the plugin.  It lives in a GitHub
release asset and is installed into the plugin data directory, so upgrading the
plugin never ships NSFW data by accident.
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

REPO = "liyw0205/astrbot_plugin_selfie_image"
RELEASE_TAG = "nai-prompt-pack-v1"
ASSET_NAME = "nai_nsfw_prompts.zip"
MANIFEST_NAME = "nai_nsfw_manifest.json"
PACK_VERSION = 1

BASE_URL = f"https://github.com/{REPO}/releases/download/{RELEASE_TAG}"
ARCHIVE_URL = f"{BASE_URL}/{ASSET_NAME}"
MANIFEST_URL = f"{BASE_URL}/{MANIFEST_NAME}"

# Mirrors follow fls-go's one-click installer probes (2026-12-30); the empty
# prefix is GitHub itself and stays as the final fallback.
MIRRORS: tuple[tuple[str, str], ...] = (
    ("gh.monlor", "https://gh.monlor.com/"),
    ("gh-proxy", "https://gh-proxy.com/"),
    ("edgeone", "https://edgeone.gh-proxy.org/"),
    ("gh-proxy.org", "https://gh-proxy.org/"),
    ("ghproxy.net", "https://ghproxy.net/"),
    ("github", ""),
)
PROBE_TIMEOUT = 8
PROBE_BYTES = 64 * 1024
STALL_SECONDS = 12

INSTALL_DIRNAME = "nai_nsfw"
USER_AGENT = "astrbot-plugin-selfie-image/nai-nsfw-installer"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_MEMBER_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
FILE_PATTERN = re.compile(r"^random_nai(45|5)_nsfw_\d{2}\.json$")
NSFW_TAG = re.compile(r"(?<![a-z0-9])nsfw(?![a-z0-9])", re.IGNORECASE)
MODEL_BY_STEM = {"random_nai45_nsfw": "nai4.5", "random_nai5_nsfw": "nai5"}


class NsfwPackError(RuntimeError):
    """The pack is missing, corrupt, or could not be installed."""


class DownloadCancelled(NsfwPackError):
    """The download task was cancelled by the user."""


@dataclass(frozen=True)
class PackStatus:
    installed: bool
    active: bool
    release: str
    installed_at: str
    total_bytes: int
    counts: dict[str, int]
    files: int
    error: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "installed": self.installed,
            "active": self.active,
            "release": self.release,
            "installed_at": self.installed_at,
            "total_bytes": self.total_bytes,
            "counts": self.counts,
            "files": self.files,
            "error": self.error,
            "download_url": ARCHIVE_URL,
            "tag": RELEASE_TAG,
        }


def install_dir(data_dir: str | os.PathLike[str]) -> Path:
    return Path(data_dir) / INSTALL_DIRNAME


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _url_for(base: str, asset: str) -> str:
    return f"{base}{BASE_URL}/{asset}"


def _stream_to_file(
    url: str,
    destination: Path,
    *,
    timeout: int,
    progress: Callable[[int, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> int:
    """Stream one mirror to ``destination``; raise promptly on stall or cancel."""
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/octet-stream,application/json;q=0.9,*/*;q=0.8",
    })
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
                raise NsfwPackError(f"资源体积异常（{total} 字节）")
            with destination.open("wb") as handle:
                while True:
                    if should_stop and should_stop():
                        raise DownloadCancelled("下载已取消")
                    if time.monotonic() - last_data > STALL_SECONDS:
                        raise NsfwPackError("下载停滞，切换加速源")
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    last_data = time.monotonic()
                    written += len(chunk)
                    if written > MAX_ARCHIVE_BYTES:
                        raise NsfwPackError("资源体积超过上限")
                    handle.write(chunk)
                    if progress:
                        progress(written, total)
    except DownloadCancelled:
        raise
    except NsfwPackError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise NsfwPackError("发行版资源不存在，请确认 GitHub Release 已发布") from exc
        raise NsfwPackError(f"加速源 HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise NsfwPackError(f"加速源不可用：{exc}") from exc
    if not total and written <= 0:
        raise NsfwPackError("加速源返回空内容")
    return written


def _validate_manifest(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or value.get("version") != PACK_VERSION:
        raise NsfwPackError("发行版清单格式不受支持")
    files = value.get("files")
    if not isinstance(files, Mapping) or not files:
        raise NsfwPackError("发行版清单缺少文件列表")
    for name, info in files.items():
        if not isinstance(name, str) or not FILE_PATTERN.match(name):
            raise NsfwPackError(f"清单包含非法文件名：{name}")
        if not isinstance(info, Mapping):
            raise NsfwPackError(f"清单条目格式错误：{name}")
        digest = info.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise NsfwPackError(f"清单哈希非法：{name}")
        if type(info.get("size")) is not int or not 0 < info["size"] <= MAX_MEMBER_BYTES:
            raise NsfwPackError(f"清单体积非法：{name}")
    return dict(value)


def _validate_payload(payload: Any, model: str, name: str) -> int:
    if not isinstance(payload, Mapping) or payload.get("version") != 1:
        raise NsfwPackError(f"{name}: version 必须为 1")
    if payload.get("model") != model or payload.get("rating") != "nsfw":
        raise NsfwPackError(f"{name}: model/rating 不匹配")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise NsfwPackError(f"{name}: items 为空")
    if type(payload.get("count")) is not int or payload["count"] != len(items):
        raise NsfwPackError(f"{name}: count 与条目数不一致")
    for row in items:
        if not isinstance(row, Mapping):
            raise NsfwPackError(f"{name}: 条目格式错误")
        positive = row.get("positive")
        if not isinstance(positive, str) or not positive.strip() or not NSFW_TAG.search(positive):
            raise NsfwPackError(f"{name}: 条目缺少 nsfw 标签")
        if row.get("rating") != "nsfw":
            raise NsfwPackError(f"{name}: 条目 rating 必须为 nsfw")
    return len(items)


def _extract(archive: bytes, manifest: Mapping[str, Any], target: Path) -> dict[str, int]:
    counts = {"nai4.5": 0, "nai5": 0}
    expected = manifest["files"]
    temp_root = Path(tempfile.mkdtemp(prefix=".nai-nsfw-", dir=target.parent))
    try:
        archive_path = temp_root / ASSET_NAME
        archive_path.write_bytes(archive)
        staging = temp_root / "files"
        staging.mkdir()
        total = 0
        with zipfile.ZipFile(archive_path) as bundle:
            names = [info.filename for info in bundle.infolist() if not info.is_dir()]
            if sorted(names) != sorted(expected):
                raise NsfwPackError("压缩包内容与清单不一致")
            for info in bundle.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                if not FILE_PATTERN.match(name) or "/" in name or "\\" in name:
                    raise NsfwPackError(f"压缩包包含非法路径：{name}")
                if info.file_size > MAX_MEMBER_BYTES:
                    raise NsfwPackError(f"{name}: 解压体积超限")
                total += info.file_size
                if total > MAX_TOTAL_BYTES:
                    raise NsfwPackError("压缩包解压总体积超限")
                try:
                    data = bundle.read(info)
                except zipfile.BadZipFile as exc:
                    raise NsfwPackError(f"{name}: 压缩包损坏（{exc}）") from exc
                entry = expected[name]
                if len(data) != entry["size"] or _sha256(data) != entry["sha256"]:
                    raise NsfwPackError(f"{name}: 哈希校验失败")
                model = MODEL_BY_STEM[name.rsplit("_", 1)[0]]
                counts[model] += _validate_payload(json.loads(data.decode("utf-8")), model, name)
                (staging / name).write_bytes(data)
        metadata = {
            "version": PACK_VERSION,
            "release": str(manifest.get("release") or RELEASE_TAG),
            "installed_at": str(manifest.get("generated_at") or ""),
            "counts": counts,
            "files": len(expected),
            "total_bytes": sum(int(entry["size"]) for entry in expected.values()),
        }
        (staging / "install.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        # Swap in the new directory before removing the old one so a crash
        # between the two steps can still recover the previous install.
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
        shutil.rmtree(temp_root, ignore_errors=True)
    _STATUS_CACHE.pop(str(target), None)
    return counts


def install(
    data_dir: str | os.PathLike[str],
    *,
    timeout: int = 120,
    progress: Callable[[dict[str, Any]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> PackStatus:
    """Download through the fastest working mirror, verify, and install."""
    target = install_dir(data_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    cleanup_stale_workdirs(target.parent)
    report = progress or (lambda _state: None)
    if not _preferred_mirrors:
        # Rank mirrors once per process so the first download already starts
        # from the fastest source instead of discovering failures serially.
        try:
            probe_mirrors(timeout=min(timeout, PROBE_TIMEOUT))
        except Exception:
            pass
    workdir = Path(tempfile.mkdtemp(prefix=".nai-nsfw-dl-", dir=target.parent))
    try:
        manifest_path = workdir / MANIFEST_NAME
        archive_path = workdir / ASSET_NAME
        _download_with_fallback(
            MANIFEST_NAME, destination=manifest_path, timeout=timeout, report=report,
            should_stop=should_stop, phase="清单",
        )
        manifest = _validate_manifest(json.loads(manifest_path.read_text(encoding="utf-8")))
        _download_with_fallback(
            ASSET_NAME, destination=archive_path, timeout=timeout, report=report,
            should_stop=should_stop, phase="数据包", expected_bytes=manifest.get("archive_size"),
        )
        expected_digest = str(manifest.get("archive_sha256") or "")
        if expected_digest and _sha256(archive_path.read_bytes()) != expected_digest:
            raise NsfwPackError("数据包整体哈希校验失败，请重试")
        size = archive_path.stat().st_size
        mirror = _preferred_mirrors[0][0] if _preferred_mirrors else "github"
        report({"phase": "install", "message": "正在校验并安装…", "mirror": mirror,
                "mirror_label": _mirror_label(mirror), "downloaded": size,
                "total": size, "percent": 100})
        _extract(archive_path.read_bytes(), manifest, target)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return status(data_dir, active=False)


def _mirror_label(name: str) -> str:
    for label, _base in MIRRORS:
        if label == name:
            return "GitHub 直连" if label == "github" else label
    return name or "未知加速源"


def _download_with_fallback(
    asset: str,
    *,
    destination: Path,
    timeout: int,
    report: Callable[[dict[str, Any]], None],
    should_stop: Callable[[], bool] | None,
    phase: str,
    expected_bytes: Any = None,
) -> tuple[int, str]:
    """Stream one asset to ``destination``, trying mirrors until one succeeds."""
    errors: list[str] = []
    # Probe only the tiny manifest; the archive reuses the winning mirror first.
    mirror_order = MIRRORS if asset == MANIFEST_NAME else _preferred_mirrors
    if not mirror_order:
        mirror_order = MIRRORS
    for label, base in mirror_order:
        if should_stop and should_stop():
            raise DownloadCancelled("下载已取消")
        url = _url_for(base, asset)
        report({"phase": "download", "asset": asset, "mirror": label,
                "mirror_label": _mirror_label(label), "message": f"正在通过 {_mirror_label(label)} 下载{phase}…",
                "downloaded": 0, "total": int(expected_bytes or 0), "percent": 0})
        started = time.monotonic()
        last_emit = 0.0
        try:
            def on_progress(written: int, total: int) -> None:
                nonlocal last_emit
                now = time.monotonic()
                if now - last_emit < 0.4 and (not total or written < total):
                    return
                last_emit = now
                percent = min(99, int(written * 100 / total)) if total else 0
                elapsed = max(0.001, now - started)
                report({
                    "phase": "download", "asset": asset, "mirror": label,
                    "mirror_label": _mirror_label(label),
                    "message": f"正在通过 {_mirror_label(label)} 下载{phase}…",
                    "downloaded": written, "total": total, "percent": percent,
                    "speed_bps": int(written / elapsed),
                })

            written = _stream_to_file(
                url, destination, timeout=timeout, progress=on_progress, should_stop=should_stop,
            )
            if asset == MANIFEST_NAME:
                globals()["_preferred_mirrors"] = [(label, base)] + [
                    (other, base2) for other, base2 in MIRRORS if other != label
                ]
            return written, label
        except DownloadCancelled:
            raise
        except NsfwPackError as exc:
            errors.append(f"{_mirror_label(label)}：{exc}")
            destination.unlink(missing_ok=True)
    raise NsfwPackError("所有加速源均失败：" + "；".join(errors))


_preferred_mirrors: list[tuple[str, str]] = []


@dataclass
class _DownloadState:
    task_id: str
    status: str = "queued"
    phase: str = ""
    message: str = "排队中…"
    mirror: str = ""
    mirror_label: str = ""
    downloaded: int = 0
    total: int = 0
    percent: int = 0
    speed_bps: int = 0
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    cancel_requested: bool = False
    result: dict[str, Any] | None = None


_task_lock = threading.RLock()
_task: _DownloadState | None = None
_task_thread: threading.Thread | None = None

# counts are derived from 14 JSON shards; cache them until any shard changes.
_STATUS_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], str, dict[str, int], int]] = {}


def _now() -> float:
    return time.time()


def task_snapshot() -> dict[str, Any] | None:
    with _task_lock:
        if _task is None:
            return None
        elapsed = (_task.finished_at or _now()) - (_task.started_at or _now())
        return {
            "task_id": _task.task_id,
            "status": _task.status,
            "phase": _task.phase,
            "message": _task.message,
            "mirror": _task.mirror,
            "mirror_label": _task.mirror_label,
            "downloaded": _task.downloaded,
            "total": _task.total,
            "percent": _task.percent,
            "speed_bps": _task.speed_bps,
            "error": _task.error,
            "elapsed_seconds": round(max(0.0, elapsed), 1),
            "result": _task.result,
        }


def start_download_task(data_dir: str | os.PathLike[str]) -> dict[str, Any]:
    """Start (or reuse) the background download; survives page refreshes."""
    global _task, _task_thread
    with _task_lock:
        if _task is not None and _task.status in ("queued", "running"):
            return task_snapshot() or {}
        task_dir = str(data_dir)
        _task = _DownloadState(task_id=f"nai-nsfw-{int(_now() * 1000)}", status="queued")
        state = _task

    def progress(update: Mapping[str, Any]) -> None:
        with _task_lock:
            if _task is not state:
                return
            for key in ("phase", "message", "mirror", "mirror_label", "downloaded", "total", "percent", "speed_bps"):
                if key in update and update[key] is not None:
                    setattr(state, key, update[key])

    def worker() -> None:
        with _task_lock:
            state.status = "running"
            state.started_at = _now()
        try:
            result = install(task_dir, progress=progress,
                             should_stop=lambda: state.cancel_requested)
        except DownloadCancelled:
            with _task_lock:
                state.status = "cancelled"
                state.message = "下载已取消"
                state.finished_at = _now()
            return
        except Exception as exc:
            with _task_lock:
                state.status = "failed"
                state.error = str(exc)
                state.message = f"下载失败：{exc}"
                state.finished_at = _now()
            return
        with _task_lock:
            state.status = "succeeded"
            state.percent = 100
            state.message = "NSFW 提示词包已安装"
            state.finished_at = _now()
            state.result = result.as_dict()  # type: ignore[attr-defined]

    thread = threading.Thread(target=worker, name="nai-nsfw-download", daemon=True)
    _task_thread = thread
    thread.start()
    return task_snapshot() or {}


def cancel_download_task(task_id: str = "") -> dict[str, Any]:
    global _task
    with _task_lock:
        if _task is None or _task.status not in ("queued", "running"):
            return task_snapshot() or {}
        if task_id and task_id != _task.task_id:
            return task_snapshot() or {}
        _task.cancel_requested = True
        _task.message = "正在取消…"
        return task_snapshot() or {}


def _probe_candidate(label: str, base: str, timeout: int) -> int | None:
    """Return elapsed milliseconds when a mirror answers, else ``None``."""
    url = _url_for(base, MANIFEST_NAME)
    started = time.monotonic()
    for headers in (
        {"User-Agent": USER_AGENT, "Range": f"bytes=0-{PROBE_BYTES - 1}"},
        {"User-Agent": USER_AGENT},
    ):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                if response.read(PROBE_BYTES):
                    return max(1, int((time.monotonic() - started) * 1000))
        except Exception:
            continue
    return None


def probe_mirrors(timeout: int = PROBE_TIMEOUT) -> list[dict[str, Any]]:
    """Probe mirrors concurrently so a dead source cannot delay the others."""
    from concurrent.futures import ThreadPoolExecutor

    def measure(item: tuple[str, str]) -> dict[str, Any]:
        label, base = item
        started = time.monotonic()
        elapsed_ms = _probe_candidate(label, base, timeout)
        elapsed = max(0.001, time.monotonic() - started)
        if elapsed_ms is None:
            return {"mirror": label, "label": _mirror_label(label), "status": "unreachable",
                    "bytes": 0, "elapsed_ms": int(elapsed * 1000), "speed_bps": 0}
        size = PROBE_BYTES
        return {"mirror": label, "label": _mirror_label(label), "status": "ok",
                "bytes": size, "elapsed_ms": elapsed_ms, "speed_bps": int(size / elapsed)}

    with ThreadPoolExecutor(max_workers=max(1, len(MIRRORS)), thread_name_prefix="nai-mirror-probe") as pool:
        results = list(pool.map(measure, MIRRORS))
    ranked = sorted((row for row in results if row["status"] == "ok"),
                    key=lambda row: row["elapsed_ms"])
    if ranked:
        globals()["_preferred_mirrors"] = [
            next(((label, base) for label, base in MIRRORS if label == row["mirror"]))
            for row in ranked
        ] + [(label, base) for label, base in MIRRORS if label not in {row["mirror"] for row in ranked}]
    return results


def remove(data_dir: str | os.PathLike[str]) -> None:
    target = install_dir(data_dir)
    shutil.rmtree(target, ignore_errors=True)
    shutil.rmtree(target.with_name(f"{target.name}.old"), ignore_errors=True)
    cleanup_stale_workdirs(target.parent)
    _STATUS_CACHE.pop(str(target), None)


def cleanup_stale_workdirs(parent: str | os.PathLike[str], *, max_age: float = 3600.0) -> int:
    """Remove leftover temp/staging directories from crashed downloads or swaps."""
    root = Path(parent)
    if not root.is_dir():
        return 0
    now = time.time()
    removed = 0
    for path in root.iterdir():
        if not path.is_dir():
            continue
        name = path.name
        if not (name.startswith(".nai-nsfw-") or name == f"{INSTALL_DIRNAME}.old"):
            continue
        try:
            if now - path.stat().st_mtime < max_age:
                continue
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
        except OSError:
            continue
    return removed


def _read_install_meta(target: Path) -> dict[str, Any]:
    try:
        meta = json.loads((target / "install.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def status(data_dir: str | os.PathLike[str], *, active: bool = False) -> PackStatus:
    target = install_dir(data_dir)
    if not target.is_dir():
        return PackStatus(False, active, "", "", 0, {}, 0, "")
    files = sorted(path for path in target.glob("random_nai*_nsfw_*.json") if FILE_PATTERN.match(path.name))
    if not files:
        return PackStatus(False, active, "", "", 0, {}, 0, "安装目录缺少数据文件")
    meta = _read_install_meta(target)
    total_bytes = 0
    signature: list[tuple[str, int, int]] = []
    for path in files:
        try:
            info = path.stat()
        except OSError as exc:
            return PackStatus(False, active, "", "", 0, {}, len(files), f"{path.name}: {exc}")
        total_bytes += int(info.st_size)
        signature.append((path.name, int(info.st_size), int(info.st_mtime_ns)))
    cached = _STATUS_CACHE.get(str(target))
    if cached and cached[0] == tuple(signature) and cached[1] == str(meta.get("installed_at") or ""):
        return PackStatus(
            True, active, str(meta.get("release") or ""), str(meta.get("installed_at") or ""),
            total_bytes, dict(cached[2]), len(files), "",
        )
    counts: dict[str, int] = {}
    error = ""
    for path in files:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            model = str(payload.get("model") or "")
            if model not in ("nai4.5", "nai5"):
                raise NsfwPackError("model 非法")
            counts[model] = counts.get(model, 0) + int(payload.get("count") or 0)
        except (OSError, ValueError, NsfwPackError, TypeError) as exc:
            error = f"{path.name}: {exc}"
            break
    if not error:
        _STATUS_CACHE[str(target)] = (
            tuple(signature), str(meta.get("installed_at") or ""), dict(counts), total_bytes,
        )
    return PackStatus(
        installed=not error,
        active=active,
        release=str(meta.get("release") or ""),
        installed_at=str(meta.get("installed_at") or ""),
        total_bytes=total_bytes,
        counts=counts if not error else {},
        files=len(files),
        error=error,
    )


def load_pool(data_dir: str | os.PathLike[str], model: str) -> list[dict[str, Any]]:
    """Return raw rows for one model, or raise when the pack is not installed."""
    stem = "random_nai45_nsfw" if model == "nai4.5" else "random_nai5_nsfw" if model == "nai5" else ""
    if not stem:
        raise NsfwPackError("不支持的 NAI 版本")
    target = install_dir(data_dir)
    files = sorted(target.glob(f"{stem}_*.json"))
    if not files:
        raise NsfwPackError("NSFW 提示词包尚未下载")
    rows: list[dict[str, Any]] = []
    for path in files:
        payload = json.loads(path.read_text(encoding="utf-8"))
        items = payload.get("items")
        if not isinstance(items, list):
            raise NsfwPackError(f"{path.name}: 数据格式错误")
        rows.extend(dict(item) for item in items if isinstance(item, Mapping))
    return rows
