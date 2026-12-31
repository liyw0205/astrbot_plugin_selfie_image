#!/usr/bin/env python3
"""Build the three optional prompt-data release archives and one manifest."""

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

PACKS = {
    "cos": ("data/cos", "cos"),
    "random_image": ("data/random_image", "random_image"),
    "random_nai_sfw": ("data/nai", "nai"),
}
# Packs with their own builder/source verification (e.g. third-party data).
SEPARATE_BUILD_PACKS = {"anima_characters"}
INCLUDE_PATTERNS = {
    "cos": lambda path: path.is_file() and path.suffix == ".json" and "research" not in path.parts,
    "random_image": lambda path: path.is_file() and path.suffix in {".json", ".md"},
    "random_nai_sfw": lambda path: (
        path.is_file() and path.suffix == ".json"
        and (
            path.name in {"artist_presets.json", "reference.json"}
            or (
                path.name.startswith(("random_nai45_", "random_nai5_"))
                and "_nsfw_" not in path.name
            )
        )
    ),
}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def collect(pack: str) -> list[Path]:
    source, _prefix = PACKS[pack]
    root = ROOT / source
    predicate = INCLUDE_PATTERNS[pack]
    return sorted(path for path in root.rglob("*") if predicate(path))


def build(out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "version": 1,
        "release": RELEASE_TAG,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "packs": {},
    }
    for pack in PACK_SPECS:
        if pack in SEPARATE_BUILD_PACKS:
            print(f"{pack}: skipped (build with scripts/build_anima_character_pack.py)")
            continue
        files = collect(pack)
        if not files:
            raise SystemExit(f"{pack}: source data is empty")
        _source, prefix = PACKS[pack]
        archive = out_dir / PACK_SPECS[pack]["archive"]
        entries = {}
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
            for path in files:
                relative = path.relative_to(ROOT / _source).as_posix()
                name = relative
                data = path.read_bytes()
                entries[name] = {"size": len(data), "sha256": sha256(data)}
                bundle.writestr(name, data)
        archive_bytes = archive.stat().st_size
        manifest["packs"][pack] = {
            "label": PACK_SPECS[pack]["label"],
            "archive": {
                "name": archive.name,
                "size": archive_bytes,
                "sha256": sha256(archive.read_bytes()),
            },
            "files": entries,
        }
        print(f"{pack}: {len(files)} files, {archive_bytes / 1024 / 1024:.2f} MB")
    # The plugin currently consumes one manifest per pack. Publish the combined
    # manifest plus thin per-pack manifests to keep validation explicit.
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    for pack, item in manifest["packs"].items():
        thin = {
            "version": 1,
            "pack": pack,
            "release": RELEASE_TAG,
            "generated_at": manifest["generated_at"],
            "archive": item["archive"],
            "files": item["files"],
        }
        (out_dir / f"{pack}_manifest.json").write_text(
            json.dumps(thin, ensure_ascii=False, indent=2), encoding="utf-8",
        )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(ROOT / "dist" / "prompt_packs"))
    args = parser.parse_args()
    build(Path(args.out).expanduser().resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
