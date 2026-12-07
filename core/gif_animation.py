"""GIF request policy and local composition of verified static storyboards."""

from __future__ import annotations

import math
import re
from io import BytesIO
from statistics import median
from typing import Sequence

from PIL import Image, ImageChops, ImageStat

DEFAULT_GIF_FRAMES = 9
GIF_FRAME_DURATION_MS = 200
MAX_GIF_FRAMES = 256
NATIVE_GIF_FRAMES = 16
MAX_COMPOSITION_PIXELS = 64 * 1024 * 1024
GIF_FRAME_HINT_RE = re.compile(
    r"(?<![0-9A-Za-z_./+%-])(?P<count>[1-9][0-9]*)\s*帧\s*gif(?![A-Za-z0-9_./-])", re.I,
)
_NUMBER_SEQUENCE_RE = re.compile(
    r"数字|计数|数到|从\s*\d+\s*(?:到|至)\s*\d+|\b(?:numbers?|count(?:ing|er)?)\b|\bfrom\s+\d+\s+to\s+\d+\b", re.I,
)


def normalize_gif_frames(value: object = None) -> int:
    text = str(value or "").strip()
    if not text.isascii() or not text.isdigit() or not text.strip("0"):
        return DEFAULT_GIF_FRAMES
    text = text.lstrip("0")
    return MAX_GIF_FRAMES if len(text) > 3 else max(2, min(MAX_GIF_FRAMES, int(text)))


def gif_frames_from_prompt(prompt: str) -> int:
    hints = list(GIF_FRAME_HINT_RE.finditer(str(prompt or "")))
    return normalize_gif_frames(hints[-1].group("count")) if hints else DEFAULT_GIF_FRAMES


def clamp_gif_frame_hints(prompt: str, frame_count: int | None = None) -> str:
    def replace(match: re.Match[str]) -> str:
        count = normalize_gif_frames(match.group("count") if frame_count is None else frame_count)
        return str(count) + match.group(0)[len(match.group("count")):]

    return GIF_FRAME_HINT_RE.sub(replace, prompt)


def gif_grid(frame_count: int) -> tuple[int, int]:
    rows = math.isqrt(frame_count)
    while frame_count % rows:
        rows -= 1
    cols = frame_count // rows
    if cols > rows * 2:
        cols = math.ceil(math.sqrt(frame_count))
        rows = math.ceil(frame_count / cols)
    return cols, rows


def gif_request_prompt(prompt: str, frame_count: int) -> str:
    count = normalize_gif_frames(frame_count)
    instruction = f"Generate a looping GIF with exactly {count} frames, {GIF_FRAME_DURATION_MS} milliseconds per frame."
    if count > NATIVE_GIF_FRAMES:
        cols, rows = gif_grid(count)
        instruction += (
            f" If animated GIF output is unavailable, return one static storyboard with exactly {cols} columns"
            f" and {rows} rows of equal-sized frames, ordered left to right then top to bottom."
            f" The first {count} cells are animation frames; leave any remaining cells blank."
            " Separate cells with thin straight white gutters. No frame labels, captions, perspective or overlapping cells."
            " Keep the camera, background, scale and frame origins consistent while preserving the intended motion."
        )
    return f"{clamp_gif_frame_hints(prompt, count)}\n\n{instruction}".strip()


def has_animated_gif(images: Sequence[bytes]) -> bool:
    for data in images:
        if not data.startswith((b"GIF87a", b"GIF89a")):
            continue
        try:
            with Image.open(BytesIO(data)) as image:
                image.seek(1)
                image.load()
                return True
        except (OSError, ValueError, EOFError, Image.DecompressionBombError):
            continue
    return False


def _spans(values: Sequence[int]) -> list[tuple[int, int]]:
    spans = []
    start = None
    for index, active in enumerate([*values, 0]):
        if active and start is None:
            start = index
        elif not active and start is not None:
            spans.append((start, index))
            start = None
    return spans


def _boundaries(spans: list[tuple[int, int]], length: int) -> list[int]:
    return [0, *[(left[1] + right[0]) // 2 for left, right in zip(spans, spans[1:])], length]


def _open_static(data: bytes, max_bytes: int, max_pixels: int = MAX_COMPOSITION_PIXELS) -> Image.Image:
    if not data or len(data) > max_bytes:
        raise ValueError("静态图文件超过合成限制")
    with Image.open(BytesIO(data)) as image:
        if getattr(image, "n_frames", 1) != 1 or image.width * image.height > max_pixels:
            raise ValueError("合成需要像素数受限的静态分镜图")
        if "A" not in image.getbands() and "transparency" not in image.info:
            return image.convert("RGB")
        rgba = image.convert("RGBA")
        background = Image.new("RGB", image.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background


def _number_frames(source: Image.Image, count: int) -> list[Image.Image]:
    gray = source.convert("L")
    if sum(gray.histogram()[235:]) < source.width * source.height * 0.6:
        raise ValueError("数字分镜不是清晰白底")
    red, green, blue = source.split()
    if max(ImageStat.Stat(ImageChops.difference(red, green)).mean + ImageStat.Stat(ImageChops.difference(green, blue)).mean) > 8:
        raise ValueError("数字分镜不是单色图")
    mask = gray.point(lambda value: 255 if value < 160 else 0)
    activity = mask.resize((1, source.height), Image.Resampling.BOX)
    rows = _spans([value > 1 for value in activity.tobytes()])
    if not 2 <= len(rows) <= 16:
        raise ValueError("无法确认数字分镜的行数")
    cols = math.ceil(count / len(rows))
    if not 2 <= cols <= 16:
        raise ValueError("无法确认数字分镜的列数")
    ys = _boundaries(rows, source.height)
    boxes = []
    for row in range(len(rows)):
        for col in range(cols):
            left, right = round(col * source.width / cols), round((col + 1) * source.width / cols)
            top, bottom = ys[row:row + 2]
            box = mask.crop((left, top, right, bottom)).getbbox()
            if len(boxes) == count:
                if box:
                    raise ValueError("分镜包含多于请求帧数的内容")
                continue
            if box is None or box[0] == 0 or box[2] == right - left:
                raise ValueError("数字分镜有空格或切割线穿过内容")
            glyphs = _spans(mask.crop((left + box[0], top + box[1], left + box[2], top + box[3])).getprojection()[0])
            if any(b[0] - a[1] > (box[3] - box[1]) * 0.45 for a, b in zip(glyphs, glyphs[1:])):
                raise ValueError("数字分镜格内疑似包含多个画面")
            boxes.append((left + box[0], top + box[1], left + box[2], top + box[3]))
    frame_size = (source.width // cols, source.height // len(rows))
    target_height = int(median(bottom - top for left, top, right, bottom in boxes))
    baseline = (frame_size[1] + target_height) // 2
    frames = []
    for left, top, right, bottom in boxes:
        margin = max(2, round(source.width / 418))
        patch = source.crop((max(0, left - margin), max(0, top - margin), min(source.width, right + margin), min(source.height, bottom + margin)))
        scale = target_height / (bottom - top)
        patch = patch.resize((max(1, round(patch.width * scale)), max(1, round(patch.height * scale))), Image.Resampling.LANCZOS)
        box = patch.convert("L").point(lambda value: 255 if value < 160 else 0).getbbox()
        if box is None or box[2] - box[0] > frame_size[0] - 2 or box[3] - box[1] > frame_size[1] - 2:
            raise ValueError("数字无法完整放入固定画幅")
        frame = Image.new("RGB", frame_size, "white")
        frame.paste(patch, ((frame_size[0] - (box[2] - box[0])) // 2 - box[0], baseline - box[3]))
        frames.append(frame)
    return frames


def _storyboard_frames(source: Image.Image, count: int) -> list[Image.Image]:
    foreground = source.convert("L").point(lambda value: 255 if value < 235 else 0)
    columns, rows = map(_spans, foreground.getprojection())
    if not 2 <= len(columns) <= 16 or not 2 <= len(rows) <= 16:
        raise ValueError("静态图没有可确认的分镜间隔")
    if not count <= len(columns) * len(rows) < count + len(columns):
        raise ValueError("静态分镜格数与请求帧数不匹配")
    xs, ys = _boundaries(columns, source.width), _boundaries(rows, source.height)
    widths = [b - a for a, b in zip(xs, xs[1:])]
    heights = [b - a for a, b in zip(ys, ys[1:])]
    width, height = int(median(widths)), int(median(heights))
    if min(width, height) < 8 or any(abs(value - expected) > expected * 0.2 for values, expected in ((widths, width), (heights, height)) for value in values):
        raise ValueError("分镜格尺寸不一致，不能可靠合成")
    frames = []
    for row in range(len(rows)):
        for col in range(len(columns)):
            box = (xs[col], ys[row], xs[col + 1], ys[row + 1])
            if len(frames) == count:
                if foreground.crop(box).getbbox():
                    raise ValueError("多余分镜格不是空白")
                continue
            if not foreground.crop(box).getbbox():
                raise ValueError("分镜缺少有效画面")
            left = round((box[0] + box[2] - width) / 2)
            top = round((box[1] + box[3] - height) / 2)
            # Align cell origins, not the moving subject within each cell.
            frames.append(source.crop((left, top, left + width, top + height)))
    return frames


def _encode_gif(frames: list[Image.Image], max_bytes: int) -> bytes:
    if sum(frame.width * frame.height for frame in frames) > MAX_COMPOSITION_PIXELS:
        raise ValueError("动画总像素数超过本地合成限制")
    # A shared palette reduces color flicker without a second full-size atlas.
    atlas = Image.new("RGB", (64 * 16, 64 * math.ceil(len(frames) / 16)), "white")
    for index, frame in enumerate(frames):
        atlas.paste(frame.resize((64, 64), Image.Resampling.BOX), ((index % 16) * 64, (index // 16) * 64))
    palette = atlas.quantize(colors=256, method=Image.Quantize.MEDIANCUT)
    indexed = [frame.quantize(palette=palette, dither=Image.Dither.NONE) for frame in frames]
    buffer = BytesIO()
    indexed[0].save(buffer, "GIF", save_all=True, append_images=indexed[1:], duration=GIF_FRAME_DURATION_MS, loop=0, disposal=2, optimize=False)
    data = buffer.getvalue()
    if len(data) > max_bytes or not has_animated_gif([data]):
        raise ValueError("合成结果过大或没有形成多帧动画")
    return data


def compose_gif(images: Sequence[bytes], frame_count: int, prompt: str, max_bytes: int) -> bytes:
    """Use complete frames or a verified grid; never chop an ordinary photo."""
    count = normalize_gif_frames(frame_count)
    if count <= NATIVE_GIF_FRAMES:
        raise ValueError("仅超过 16 帧的请求允许本地合成")
    if len(images) == count:
        frames = []
        pixels = 0
        for data in images:
            frame = _open_static(data, max_bytes, MAX_COMPOSITION_PIXELS - pixels)
            pixels += frame.width * frame.height
            if frames and frame.size != frames[0].size:
                raise ValueError("静态帧尺寸不一致")
            frames.append(frame)
        return _encode_gif(frames, max_bytes)
    for data in images:
        try:
            source = _open_static(data, max_bytes)
            if _NUMBER_SEQUENCE_RE.search(prompt):
                try:
                    frames = _number_frames(source, count)
                except ValueError:
                    frames = _storyboard_frames(source, count)
            else:
                frames = _storyboard_frames(source, count)
            return _encode_gif(frames, max_bytes)
        except (OSError, ValueError, EOFError, Image.DecompressionBombError):
            continue
    raise ValueError("未找到与请求帧数匹配、可可靠切分的静态分镜图")
