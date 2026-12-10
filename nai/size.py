"""Resolve explicit NAI canvas requests without using global image settings."""

import re

from ..core.constants import NAI_DEFAULT_SIZE, NAI_SIZES
from ..core.models import normalize_nai_size
from ..core.utils import normalize_aspect_ratio_value, normalize_image_aspect_value, parse_image_dimensions
from ..prompts.command_parser import extract_requested_aspect_value


def strip_nai_size_hint(text: str) -> str:
    value = extract_requested_aspect_value(text)
    if not value or value.lower() in {"portrait", "vertical", "landscape", "horizontal", "square"}:
        return text
    return re.sub(rf"(?<!\w){re.escape(value)}(?!\w)", " ", text).strip()


def resolve_nai_prompt_size(text: str, default_size: str = NAI_DEFAULT_SIZE, *, reference_aspect: str = "") -> str:
    fallback = normalize_nai_size(default_size)
    requested = extract_requested_aspect_value(text).strip().lower()
    aliases = {
        "方图": "1024x1024", "防图": "1024x1024", "方形": "1024x1024", "正方形": "1024x1024", "square": "1024x1024",
        "小方图": "512x512",
        **dict.fromkeys(("竖图", "窄图", "竖屏", "纵向", "人像构图", "portrait", "vertical"), "832x1216"),
        **dict.fromkeys(("横图", "宽图", "横屏", "横向", "landscape", "horizontal"), "1216x832"),
    }
    if requested in aliases:
        return aliases[requested]
    dimensions = parse_image_dimensions(requested)
    if dimensions:
        size = f"{dimensions[0]}x{dimensions[1]}"
        return size if size in NAI_SIZES else fallback
    if normalize_image_aspect_value(requested) == "原比例":
        requested = reference_aspect
    ratio = normalize_aspect_ratio_value(requested)
    if ratio:
        for size in NAI_SIZES:
            if normalize_aspect_ratio_value(size) == ratio:
                return size
    return fallback
