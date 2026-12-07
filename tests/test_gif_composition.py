"""Local GIF fallback must preserve frame order, timing and source alignment."""

import asyncio
import base64
from io import BytesIO
from unittest.mock import AsyncMock

from PIL import Image, ImageDraw, ImageFont, ImageSequence
import pytest

from astrbot_plugin_selfie_image.core import gif_animation
from astrbot_plugin_selfie_image.core.gif_animation import compose_gif, gif_grid, gif_request_prompt
from astrbot_plugin_selfie_image.core.providers import ImageGenerateRequest, ImageGenerateResult, ImageReference, OpenAIImageAdapter
from astrbot_plugin_selfie_image.prompts.command_parser import extract_gif_options
from test_image_output_format import image_bytes, target


def png_bytes(image):
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def storyboard(count, *, numeric=False, cols=None, rows=None):
    cols, rows = (cols, rows) if cols and rows else gif_grid(count)
    image = Image.new("RGB", (cols * 80, rows * 64), "white")
    draw = ImageDraw.Draw(image)
    for index in range(count):
        col, row = index % cols, index // cols
        x, y = col * 80, row * 64
        if numeric:
            font = ImageFont.load_default(size=23 + row % 4)
            draw.text((x + 20 + col % 5, y + 16 - row % 3), str(index + 1), fill="black", font=font)
        else:
            draw.rectangle((x + 2, y + 2, x + 77, y + 61), fill=(index, 110, 175))
            draw.rectangle((x + 6 + index % 20, y + 25, x + 10 + index % 20, y + 35), fill="black")
    return png_bytes(image)


def decode(data):
    with Image.open(BytesIO(data)) as gif:
        return [(frame.convert("RGB"), frame.info.get("duration")) for frame in ImageSequence.Iterator(gif)]


@pytest.mark.parametrize("text,original,expected", [
    ("bounce", "", 9), ("16帧gif", "", 16), ("17帧gif", "", 17),
    ("128帧gif", "", 128), ("256帧gif", "", 256), ("999帧gif", "", 256),
    ("9" * 5000 + "帧gif", "", 256), ("译文 24帧gif", "512帧gif", 256),
    ("译文", "128帧gif", 128),
    ("9帧gif 改成128帧gif", "", 128),
    ("24帧gif", "9帧gif 改成128帧gif", 128),
])
def test_frame_options_and_clamp(text, original, expected):
    cleaned, frames = extract_gif_options(text, original_text=original)
    assert frames == expected
    prompt = gif_request_prompt(cleaned, frames)
    assert f"exactly {expected} frames, 200 milliseconds" in prompt
    if "帧gif" in text:
        assert f"{expected}帧gif" in cleaned
    if "999帧gif" in text or len(text) > 1000:
        assert "256帧gif" in prompt and "999帧gif" not in prompt


@pytest.mark.parametrize("count", [17, 24, 128, 256])
def test_storyboard_fallback_preserves_order_motion_and_duration(count):
    gif = compose_gif([storyboard(count)], count, "a moving square", 10 * 1024 * 1024)
    frames = decode(gif)
    assert len(frames) == count
    for index, (frame, duration) in enumerate(frames):
        assert duration == 200
        # The square moves inside the frame; composition must not recenter it.
        black = frame.convert("L").point(lambda value: 255 if value < 20 else 0).getbbox()
        assert black[0] == 6 + index % 20
        color = frame.getpixel((40, 10))
        assert abs(color[0] - index) <= 5


@pytest.mark.parametrize("count,cols,rows", [(128, 8, 16), (256, 16, 16)])
@pytest.mark.parametrize("scale", [1, 2, 4])
def test_numeric_storyboard_aligns_content_without_cutting(count, cols, rows, scale):
    sheet = Image.open(BytesIO(storyboard(count, numeric=True, cols=cols, rows=rows)))
    sheet = sheet.resize((sheet.width * scale, sheet.height * scale), Image.Resampling.LANCZOS)
    gif = compose_gif([png_bytes(sheet)], count, "数字计数", 10 * 1024 * 1024)
    frames = decode(gif)
    boxes = [frame.convert("L").point(lambda value: 255 if value < 160 else 0).getbbox() for frame, _ in frames]
    centers = [(box[0] + box[2]) / 2 for box in boxes]
    assert len(frames) == count and max(centers) - min(centers) <= 1
    assert len({box[3] for box in boxes}) <= 2
    assert all(box[0] > 0 and box[2] < frames[0][0].width for box in boxes)


@pytest.mark.parametrize("count,returned", [(16, "sheet"), (17, "sheet"), (128, "gif"), (256, "plain"), (256, "broken"), (256, "wrong_grid")])
def test_adapter_fallback_threshold_and_existing_gif_short_circuit(monkeypatch, count, returned):
    async def run():
        sheet = storyboard(count)
        data = {
            "sheet": sheet, "gif": image_bytes(), "plain": image_bytes("PNG", 1),
            "broken": b"GIF89a", "wrong_grid": storyboard(16),
        }[returned]
        result = ImageGenerateResult(images=[data], source_media=[{"type": "url", "value": "https://example.test/original"}])
        adapter = OpenAIImageAdapter(target("https://example.test"), None)
        adapter.generate_image = AsyncMock(return_value=result)
        if returned == "gif":
            monkeypatch.setattr("astrbot_plugin_selfie_image.core.providers.compose_gif", lambda *_: pytest.fail("Existing GIF must bypass composition"))
        output = await adapter.generate(ImageGenerateRequest(prompt="bounce", output_format="gif", frame_count=count))
        adapter.generate_image.assert_awaited_once()
        if returned == "gif":
            assert output.images == [data] and not output.error
        elif count > 16 and returned == "sheet":
            assert len(output.images) == len(output.source_media) == 2 and not output.error
            assert len(decode(output.images[0])) == count
            assert base64.b64decode(output.source_media[0]["value"]) == output.images[0]
            assert output.images[1] == sheet and output.source_media[1]["type"] == "url"
        else:
            assert output.error and not output.images and not output.source_media

    asyncio.run(run())


def test_separate_frames_and_output_budget():
    frames = [png_bytes(Image.new("RGB", (16, 16), (index * 8, 20, 90))) for index in range(17)]
    gif = compose_gif(frames, 17, "bounce", 1024 * 1024)
    assert len(decode(gif)) == 17
    with pytest.raises(ValueError):
        compose_gif(frames, 17, "bounce", 100)
    with pytest.raises(ValueError):
        compose_gif([*frames[:-1], png_bytes(Image.new("RGB", (18, 16)))], 17, "bounce", 1024 * 1024)


def test_repeated_frames_keep_total_duration_without_fabricating_motion():
    red = png_bytes(Image.new("RGB", (16, 16), "red"))
    blue = png_bytes(Image.new("RGB", (16, 16), "blue"))
    frames = decode(compose_gif([red] * 16 + [blue], 17, "bounce", 1024 * 1024))
    assert len(frames) == 2
    assert [duration for _, duration in frames] == [3200, 200]
    assert frames[0][0].getpixel((0, 0)) == (255, 0, 0)
    assert frames[1][0].getpixel((0, 0)) == (0, 0, 255)
    with pytest.raises(ValueError, match="多帧动画"):
        compose_gif([red] * 17, 17, "bounce", 1024 * 1024)


def test_total_pixel_budget_is_checked_before_decoding_extra_frames(monkeypatch):
    frame = png_bytes(Image.new("RGB", (16, 16), "red"))
    conversions = []
    convert = Image.Image.convert

    def tracked_convert(image, *args, **kwargs):
        conversions.append(image.size)
        return convert(image, *args, **kwargs)

    monkeypatch.setattr(gif_animation, "MAX_COMPOSITION_PIXELS", 16 * 16 * 16)
    monkeypatch.setattr(Image.Image, "convert", tracked_convert)
    with pytest.raises(ValueError, match="像素数"):
        compose_gif([frame] * 17, 17, "bounce", 1024 * 1024)
    assert conversions == [(16, 16)] * 16


def test_numeric_word_does_not_prevent_verified_color_storyboard_fallback():
    frames = decode(compose_gif([storyboard(24)], 24, "小方块移动，不要文字和数字", 1024 * 1024))
    assert len(frames) == 24


def test_transparent_static_frames_are_composited_on_white():
    source = [png_bytes(Image.new("RGBA", (16, 16), (index * 12, 0, 255, 128))) for index in range(17)]
    frames = decode(compose_gif(source, 17, "bounce", 1024 * 1024))
    assert len(frames) == 17
    assert frames[0][0].getpixel((0, 0)) == (127, 127, 255)
    assert frames[-1][0].getpixel((0, 0)) == (223, 127, 255)


@pytest.mark.parametrize("defect", ["missing", "extra", "no_gutters", "numeric_missing", "numeric_cut"])
def test_unreliable_storyboards_are_rejected(defect):
    count = 24
    sheet = Image.open(BytesIO(storyboard(count, numeric=defect.startswith("numeric"))))
    draw = ImageDraw.Draw(sheet)
    if defect in {"missing", "numeric_missing"}:
        draw.rectangle((80, 64, 159, 127), fill="white")
    elif defect == "extra":
        count = 23
    elif defect == "no_gutters":
        sheet = Image.new("RGB", sheet.size, (30, 70, 100))
    else:
        draw.rectangle((79, 10, 81, 40), fill="black")
    with pytest.raises(ValueError, match="可靠切分"):
        compose_gif([png_bytes(sheet)], count, "数字计数" if defect.startswith("numeric") else "bounce", 1024 * 1024)


def test_echoed_reference_is_not_used_as_a_generated_storyboard():
    async def run():
        sheet = storyboard(24)
        adapter = OpenAIImageAdapter(target("https://example.test"), None)
        adapter.generate_edit = AsyncMock(return_value=ImageGenerateResult(images=[sheet]))
        result = await adapter.generate(ImageGenerateRequest(
            prompt="bounce", output_format="gif", frame_count=24, images=[ImageReference(sheet)],
        ))
        assert result.error and not result.images

    asyncio.run(run())
