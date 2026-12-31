"""NovelAI artist strings using the existing persistent preset store."""

from __future__ import annotations

from pathlib import Path
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

from ..core.prompt_data import read_nonempty_list, read_versioned_json
from ..prompts.preset import ImagePreset, ImagePresetManager


DATA_PATH = Path(__file__).resolve().parents[1] / "data" / "nai" / "artist_presets.json"


def _data_path() -> Path:
    """Follow the active NAI data pack without making plugin startup download it."""
    from . import random_prompts

    root = random_prompts.data_path()
    if root == getattr(random_prompts, "_BUNDLED_DATA_PATH", root):
        return DATA_PATH
    return root / "artist_presets.json"


@dataclass
class NaiArtistPreset(ImagePreset):
    enabled: bool = False


class NaiArtistPresetManager(ImagePresetManager):
    PRESET_FILENAME = "nai_artist_presets.json"

    def __init__(self, data_dir: str):
        self._settings: Optional[dict] = None
        self._settings_path: Optional[Path] = None
        super().__init__(data_dir)

    @property
    def settings(self) -> dict:
        path = _data_path()
        if self._settings is None or self._settings_path != path:
            self._settings = read_versioned_json(path, "NAI 画师串")
            self._settings_path = path
        return self._settings

    def _preset_from_payload(self, payload: Dict[str, object]) -> NaiArtistPreset:
        preset = super()._preset_from_payload(payload)
        return NaiArtistPreset(**self._preset_payload(preset), enabled=payload.get("enabled") is True)

    def _prepare_management_payload(
        self, payload: Dict[str, object],
    ) -> Tuple[Optional[Tuple[str, str, ImagePreset]], str]:
        if not isinstance(payload, dict):
            return super()._prepare_management_payload(payload)
        if "enabled" in payload and not isinstance(payload["enabled"], bool):
            return None, "画师串启用状态必须是布尔值"
        payload = dict(payload)
        name = str(payload.get("original_name") or payload.get("originalName") or payload.get("name") or "").strip()
        existing = self.presets.get(name)
        if "prompt" not in payload and "enabled" in payload:
            if existing is None:
                return None, f"画师串不存在: {name}"
            # Toggle only the flag while retaining all editable fields.
            payload = {**self._preset_payload(existing), **payload}
        elif "enabled" not in payload:
            payload["enabled"] = bool(existing and existing.enabled)
        return super()._prepare_management_payload(payload)

    def enabled_artists(self) -> Tuple[list[str], str]:
        enabled = [
            (name, self._join_prompt([preset.prompt, preset.extra_prompt]))
            for name, preset in sorted(self.list(), key=lambda item: item[0].casefold())
            if preset.enabled
        ]
        return [name for name, _ in enabled], ", ".join(prompt for _, prompt in enabled)

    @staticmethod
    def _builtin_seed() -> Dict[str, Dict[str, str]]:
        path = _data_path()
        if not path.is_file():
            # The NAI data pack may be downloaded after plugin initialization.
            return {}
        payload = read_versioned_json(path, "NAI 画师串")
        records = read_nonempty_list(payload, "presets", "NAI 画师串")
        seed: Dict[str, Dict[str, str]] = {}
        for row in records:
            if not isinstance(row, dict):
                raise ValueError("NAI 画师串必须是对象")
            name = str(row.get("name") or "").strip()
            prompt = str(row.get("prompt") or "").strip()
            if not name or not prompt or name in seed:
                raise ValueError(f"NAI 画师串缺少名称、提示词或名称重复: {name}")
            seed[name] = {"prompt": prompt, "description": str(row.get("description") or "")}
        return seed

    def _legacy_builtin_removals(self) -> Dict[str, str]:
        """Earlier bundled artist presets that are no longer shipped."""
        return {
            "奈夫 naff": "artist:y naf, [artist:chronozbergh]",
            "cunnyfunky": (
                "artist:ask (askani), [artist:mika pikazo], [artist:wlop], "
                "realistic skin, subsurface lighting, volumetric lighting, painterly, thick paint"
            ),
        }

    def _legacy_builtin_replacements(self) -> Dict[str, str]:
        """Older bundled prompt whose fixed label should upgrade in place."""
        return {
            "鬼针草": "artist:oniharigusa, [artist:ke-ta], [artist:shimiba ryonosuke]",
        }

    def find_artist(self, name: str) -> Tuple[str, str]:
        for key, preset in self.list():
            if key.casefold() == str(name or "").strip().casefold():
                return key, self._join_prompt([preset.prompt, preset.extra_prompt])
        return "", ""
