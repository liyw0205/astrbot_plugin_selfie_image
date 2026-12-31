#!/usr/bin/env python3
"""Build the optional Anima character database release archive and manifest.

Source files come from Vincent54122/anima-tagger (MIT) ``data/character_db``:
  characters.json.gz, tags.json.gz, character_tags.npz, LICENSE

Output (default ``dist/anima_characters_pack/``):
  anima_characters_pack.zip    the four upstream files plus meta.json
  anima_characters_manifest.json   sizes + SHA-256 for download verification

Usage:
  python3 scripts/build_anima_character_pack.py --source /tmp/anima_db
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parent) not in sys.path:
    sys.path.insert(0, str(ROOT.parent))

from astrbot_plugin_selfie_image.core.prompt_pack import PACK_SPECS, RELEASE_TAG  # noqa: E402

PACK = "anima_characters"
ARCHIVE_NAME = PACK_SPECS[PACK]["archive"]
MANIFEST_NAME = f"{PACK}_manifest.json"
SOURCE_FILES = ("characters.json.gz", "tags.json.gz", "character_tags.npz", "LICENSE")
UPSTREAM = {
    "repository": "https://github.com/Vincent54122/anima-tagger",
    "path": "data/character_db",
    "license": "MIT",
    "commit": "05d174897d8f1d57d70b0bd74c2ff28166a9b7bd",
    "character_file_sha256": "bc6e684628ca23f021ffdd1614861e62ebdd3a55b23f2c88605a213a03694a83",
    "tags_file_sha256": "e784c528a616bd3372170f38720f3e98016ec0b6153ab9fe8710eb8fd358553c",
    "character_tags_file_sha256": "6d570544b410d99fe8ed48e93d5392ed785ae02dde6630249222946d6db00124",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def fail(message: str) -> None:
    print(f"FAIL: {message}", file=sys.stderr)
    raise SystemExit(1)


def verify_source(source: Path) -> dict[str, Path]:
    missing = [name for name in SOURCE_FILES if not (source / name).is_file()]
    if missing:
        fail(f"{source} 缺少角色库文件: {'、'.join(missing)}")
    for name, key in (
        ("characters.json.gz", "character_file_sha256"),
        ("tags.json.gz", "tags_file_sha256"),
        ("character_tags.npz", "character_tags_file_sha256"),
    ):
        actual = sha256_file(source / name)
        if actual != UPSTREAM[key]:
            fail(f"{name} 与上游固定版本不一致: {actual} != {UPSTREAM[key]}")
    return {name: source / name for name in SOURCE_FILES}


def build(source: Path, out_dir: Path) -> dict:
    files = verify_source(source)
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "version": 1,
        "pack": PACK,
        "repository": UPSTREAM["repository"],
        "path": UPSTREAM["path"],
        "license": UPSTREAM["license"],
        "commit": UPSTREAM["commit"],
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "note": "离线 Danbooru 角色库，供 /查看nai提示词 --anima 做角色名与常见外观锚定。",
    }
    blobs = {**{name: path.read_bytes() for name, path in files.items()},
             "meta.json": json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8")}
    entries = {name: {"size": len(data), "sha256": sha256_bytes(data)} for name, data in blobs.items()}
    archive = out_dir / ARCHIVE_NAME
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for name, data in blobs.items():
            bundle.writestr(name, data)
    archive_bytes = archive.stat().st_size
    manifest = {
        "version": 1,
        "pack": PACK,
        "release": RELEASE_TAG,
        "generated_at": meta["generated_at"],
        "archive": {
            "name": archive.name,
            "size": archive_bytes,
            "sha256": sha256_file(archive),
        },
        "files": entries,
    }
    (out_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    print(f"{PACK}: {len(blobs)} files, {archive_bytes / 1024 / 1024:.2f} MB")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="directory with the four upstream files")
    parser.add_argument("--out", default=str(ROOT / "dist" / "anima_characters_pack"))
    args = parser.parse_args()
    build(Path(args.source).expanduser().resolve(), Path(args.out).expanduser().resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
