#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本地 data/nai 下的 NSFW 分片打成 GitHub Release 资产。

输出（默认 dist/nai_nsfw/）：
  nai_nsfw_prompts.zip      14 个 random_nai*_nsfw_NN.json
  nai_nsfw_manifest.json    文件大小与 SHA-256，供插件下载后校验

用法：
  python3 scripts/build_nai_prompt_pack.py
  python3 scripts/build_nai_prompt_pack.py --source data/nai --out dist/nai_nsfw
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[1]
FILE_PATTERN = re.compile(r"^random_nai(45|5)_nsfw_\d{2}\.json$")
NSFW_TAG = re.compile(r"(?<![a-z0-9])nsfw(?![a-z0-9])", re.IGNORECASE)
MODEL_BY_STEM = {"random_nai45_nsfw": "nai4.5", "random_nai5_nsfw": "nai5"}
PACK_VERSION = 1
ASSET_NAME = "nai_nsfw_prompts.zip"
MANIFEST_NAME = "nai_nsfw_manifest.json"
MAX_PER_FILE = 1000


def fail(message: str) -> NoReturn:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def validate_file(path: Path) -> tuple[str, int]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        fail(f"无法解析 {path.name}: {exc}")
    if not isinstance(payload, dict) or payload.get("version") != 1:
        fail(f"{path.name}: version 必须为 1")
    stem = path.name.rsplit("_", 1)[0]
    model = MODEL_BY_STEM.get(stem)
    if model is None:
        fail(f"{path.name}: 无法识别模型")
    if payload.get("model") != model or payload.get("rating") != "nsfw":
        fail(f"{path.name}: model/rating 不匹配")
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        fail(f"{path.name}: items 为空")
    if len(items) > MAX_PER_FILE:
        fail(f"{path.name}: {len(items)} 条超过单文件上限 {MAX_PER_FILE}")
    if type(payload.get("count")) is not int or payload["count"] != len(items):
        fail(f"{path.name}: count 与条目数不一致")
    ids: set[str] = set()
    for row in items:
        if not isinstance(row, dict):
            fail(f"{path.name}: 条目格式错误")
        positive = row.get("positive")
        if not isinstance(positive, str) or not positive.strip() or not NSFW_TAG.search(positive):
            fail(f"{path.name}: 条目缺少 nsfw 标签")
        if row.get("rating") != "nsfw":
            fail(f"{path.name}: 条目 rating 必须为 nsfw")
        prompt_id = row.get("id")
        if not isinstance(prompt_id, str) or not prompt_id.strip() or prompt_id in ids:
            fail(f"{path.name}: 条目 id 缺失或重复")
        ids.add(prompt_id)
    return model, len(items)


def build(source: Path, out_dir: Path) -> dict:
    files = sorted(path for path in source.glob("random_nai*_nsfw_*.json") if FILE_PATTERN.match(path.name))
    if not files:
        fail(f"{source} 下没有 random_nai*_nsfw_NN.json")

    seen: set[str] = set()
    entries: dict[str, dict] = {}
    counts = {"nai4.5": 0, "nai5": 0}
    for path in files:
        if path.name in seen:
            fail(f"重复文件 {path.name}")
        seen.add(path.name)
        model, count = validate_file(path)
        counts[model] += count
        data = path.read_bytes()
        entries[path.name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}

    out_dir.mkdir(parents=True, exist_ok=True)
    archive = out_dir / ASSET_NAME
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for path in files:
            bundle.write(path, arcname=path.name)

    manifest = {
        "version": PACK_VERSION,
        "release": "nai-prompt-pack-v1",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "archive_size": archive.stat().st_size,
        "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "counts": counts,
        "files": entries,
    }
    manifest_path = out_dir / MANIFEST_NAME
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "archive": archive,
        "manifest": manifest_path,
        "files": len(files),
        "counts": counts,
        "archive_bytes": archive.stat().st_size,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", default=str(ROOT / "data" / "nai"))
    parser.add_argument("--out", default=str(ROOT / "dist" / "nai_nsfw"))
    args = parser.parse_args()
    result = build(Path(args.source).expanduser().resolve(), Path(args.out).expanduser().resolve())
    print(f"打包完成：{result['files']} 个文件，{result['archive_bytes'] / 1024 / 1024:.2f} MB")
    print(f"  NAI4.5 {result['counts']['nai4.5']} 条 / NAI5 {result['counts']['nai5']} 条")
    print(f"  压缩包 {result['archive']}")
    print(f"  清单   {result['manifest']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
