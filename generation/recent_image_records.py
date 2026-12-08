"""Build a bounded JPG contact sheet from locally cached, accessible records."""

from __future__ import annotations

from collections.abc import Mapping
from io import BytesIO
import math
import os
import stat
from statistics import median
from typing import Any

from PIL import Image, ImageOps, UnidentifiedImageError

from ..core.utils import (
    DEFAULT_MAX_IMAGE_DIMENSION,
    DEFAULT_MAX_IMAGE_PIXELS,
    image_validation_limits,
)
from .generation_records import _record_timestamp


COLUMNS = 3
ROWS = 5
LIMIT = COLUMNS * ROWS
GRID_WIDTH = 3074
MAX_GRID_HEIGHT = 16384
MAX_GRID_PIXELS = 32 * 1024 * 1024
MAX_SOURCE_BYTES = 32 * 1024 * 1024
THUMBNAIL_SIDE = 3072
SEPARATOR_COLOR = (174, 180, 184)


def _record_images(plugin: Any, event: Any) -> list[str]:
    snapshots = []
    with plugin._records_lock:
        getter = getattr(plugin, "_iter_generation_records", None)
        records = getter() if callable(getter) else plugin._records
        for record in records:
            if not plugin._prompt_record_allowed(event, record):
                continue
            if str(record.get("media_type") or "image") != "image":
                continue
            response = record.get("response_data")
            response = response if isinstance(response, Mapping) else {}
            if any(item.get("stage") == "output_audit" or item.get("blocked_images_retained")
                   for item in (record, response)):
                continue
            if not (record.get("success") or record.get("generation_success")
                    or record.get("delivery_failed") or record.get("status") == "delivery_failed"
                    or response.get("generation_success")):
                continue
            paths = record.get("generated_image_paths")
            if not isinstance(paths, (list, tuple)):
                continue
            snapshots.append({
                **{key: record.get(key) for key in ("time", "created_ts", "timestamp", "updated_ts")},
                "paths": tuple(path for path in paths if isinstance(path, str) and path),
            })
    # Pinning changes storage order, but must never change the chronological grid.
    snapshots.sort(key=_record_timestamp, reverse=True)
    return [path for row in snapshots for path in row["paths"]]


def _image_thumbnail(path: str, config: Any) -> tuple[bytes, int, int]:
    if not stat.S_ISREG(os.stat(path).st_mode):
        raise ValueError("Not a regular image file")
    max_dimension, max_pixels, _ = image_validation_limits(config)
    max_dimension = min(max_dimension, DEFAULT_MAX_IMAGE_DIMENSION)
    max_pixels = min(max_pixels, DEFAULT_MAX_IMAGE_PIXELS)
    with open(path, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SOURCE_BYTES:
            raise ValueError("Image exceeds the contact sheet input limit")
        data = handle.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError("Image exceeds the contact sheet input limit")
    with Image.open(BytesIO(data)) as opened:
        if max(opened.size) > max_dimension or opened.width * opened.height > max_pixels:
            raise ValueError("Image geometry exceeds the contact sheet input limit")
        if opened.format == "PNG" and getattr(opened, "is_animated", False):
            opened.seek(1)
        with ImageOps.exif_transpose(opened) as oriented:
            oriented.thumbnail((THUMBNAIL_SIDE, THUMBNAIL_SIDE), Image.Resampling.LANCZOS)
            with oriented.convert("RGBA") as rgba, Image.new("RGB", oriented.size, "white") as rgb:
                rgb.paste(rgba, mask=rgba.getchannel("A"))
                output = BytesIO()
                rgb.save(output, "JPEG", quality=95, subsampling=0)
                return output.getvalue(), rgb.width, rgb.height


def _layout(images: list[tuple[bytes, int, int]], width: int):
    default_ratio = median(w / h for _, w, h in images)
    slots = images + [None] * (LIMIT - len(images))
    content_width = width - COLUMNS + 1
    cells = []
    y = 0
    for row in range(ROWS):
        items = slots[row * COLUMNS:(row + 1) * COLUMNS]
        ratios = [item[1] / item[2] if item else default_ratio for item in items]
        total = sum(ratios)
        height = max(1, round(content_width / total))
        cumulative = 0.0
        previous = 0
        for column, (item, ratio) in enumerate(zip(items, ratios)):
            cumulative += ratio
            edge = max(previous + 1, min(content_width - (COLUMNS - column - 1),
                                         round(content_width * cumulative / total)))
            cells.append((item, previous + column, y, edge - previous, height))
            previous = edge
        y += height + (row < ROWS - 1)
    return cells, y


def build_recent_image_grid(plugin: Any, event: Any, output_path: str) -> int:
    """Return the number of images rendered, or zero without creating a file.

    The caller owns the output directory and its lifetime. Only compressed
    thumbnails survive selection; full source images are decoded one at a time.
    """
    images = []
    seen = set()
    for relative in _record_images(plugin, event):
        try:
            path = plugin._cache_absolute_path(relative)
            identity = os.path.realpath(path)
            if identity in seen:
                continue
            seen.add(identity)
            images.append(_image_thumbnail(path, plugin.config))
        except (OSError, ValueError, SyntaxError, UnidentifiedImageError, Image.DecompressionBombError):
            continue
        if len(images) == LIMIT:
            break
    if not images:
        return 0

    width = GRID_WIDTH
    while True:
        cells, height = _layout(images, width)
        if height <= MAX_GRID_HEIGHT and width * height <= MAX_GRID_PIXELS:
            break
        factor = min(MAX_GRID_HEIGHT / height, math.sqrt(MAX_GRID_PIXELS / (width * height)))
        reduced = max(COLUMNS * 2 - 1, min(width - 1, int(width * factor)))
        if reduced >= width:
            raise ValueError("Contact sheet geometry exceeds the output limit")
        width = reduced

    with Image.new("RGB", (width, height), SEPARATOR_COLOR) as grid:
        for item, x, y, cell_width, cell_height in cells:
            if item is None:
                grid.paste("white", (x, y, x + cell_width, y + cell_height))
                continue
            with Image.open(BytesIO(item[0])) as thumbnail:
                with thumbnail.resize((cell_width, cell_height), Image.Resampling.LANCZOS) as resized:
                    grid.paste(resized, (x, y))
        grid.save(output_path, "JPEG", quality=95, subsampling=0, optimize=True)
    return len(images)
