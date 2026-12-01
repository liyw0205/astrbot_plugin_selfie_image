"""Contact sheets preserve access rules, layout and original cached assets."""

import asyncio
import copy
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
import pytest

from astrbot_plugin_selfie_image.generation import recent_image_records as recent
from astrbot_plugin_selfie_image.main import SelfieImagePlugin


class Event:
    user_id = "u1"
    group_id = "g1"
    role = "member"
    unified_msg_origin = "qq:group:g1"

    def __init__(self):
        self.sent = []

    def plain_result(self, text):
        return text

    def image_result(self, path):
        return Path(path)

    async def send(self, path):
        with Image.open(path) as image:
            self.sent.append((path, image.copy(), image.format))


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    obj = object.__new__(SelfieImagePlugin)
    obj.data_dir = str(tmp_path)
    obj.generated_dir = str(tmp_path / "images")
    Path(obj.generated_dir).mkdir()
    obj.config = SimpleNamespace()
    obj._records = []
    obj._records_lock = threading.RLock()
    obj._permission_denied_message = lambda _: ""
    monkeypatch.setattr(recent, "GRID_WIDTH", 302)
    return obj


def add_image(plugin, color="red", size=(80, 120), **fields):
    name = f"image-{len(plugin._records)}.png"
    with Image.new("RGB", size, color) as image:
        image.save(Path(plugin.generated_dir) / name)
    row = {
        "user_id": "u1", "group_id": "g1", "lookup_scope": "qq:group:g1",
        "success": True, "time": f"2026-11-30 12:00:{len(plugin._records):02d}",
        "generated_image_paths": [name], **fields,
    }
    plugin._records.append(row)
    return row


def render(plugin, path):
    count = recent.build_recent_image_grid(plugin, Event(), str(path))
    with Image.open(path) as image:
        assert image.format == "JPEG"
        assert image.mode == "RGB"
        return count, image.copy()


def close_color(actual, expected, tolerance=12):
    assert all(abs(a - b) <= tolerance for a, b in zip(actual, expected)), (actual, expected)


def test_fifteen_newest_fill_three_by_five_with_one_pixel_lines_and_no_margin(plugin, tmp_path):
    for index in range(18):
        add_image(plugin, color=(index * 10, 30, 120), size=(80, 80), pinned=index == 0)
    # Storage may put old pinned records first; the collage still follows time.
    plugin._records.reverse()
    original_records = copy.deepcopy(plugin._records)
    original_bytes = {path: path.read_bytes() for path in Path(plugin.generated_dir).iterdir()}
    count, image = render(plugin, tmp_path / "grid.jpg")
    assert count == 15
    assert image.size == (302, 504)
    for slot in range(15):
        x = slot % 3 * 101
        y = slot // 3 * 101
        close_color(image.getpixel((x + 30, y + 30)), ((17 - slot) * 10, 30, 120))
    close_color(image.getpixel((0, 0)), (170, 30, 120))
    close_color(image.getpixel((301, 503)), (30, 30, 120))
    for x in (100, 201):
        close_color(image.getpixel((x, 50)), recent.SEPARATOR_COLOR)
        assert image.getpixel((x - 2, 50)) != image.getpixel((x, 50))
        assert image.getpixel((x + 2, 50)) != image.getpixel((x, 50))
    for y in (100, 201, 302, 403):
        close_color(image.getpixel((50, y)), recent.SEPARATOR_COLOR)
    assert plugin._records == original_records
    assert all(path.read_bytes() == data for path, data in original_bytes.items())


def test_mixed_ratios_fill_each_row_without_padding_or_crop(plugin, tmp_path):
    # Newest row: 1:2 red, 1:1 green, 3:2 blue; equal heights and proportional widths.
    add_image(plugin, color="blue", size=(120, 80))
    add_image(plugin, color="lime", size=(80, 80))
    first = add_image(plugin, color="red", size=(40, 80))
    path = Path(plugin.generated_dir) / first["generated_image_paths"][0]
    with Image.open(path) as image:
        image.paste("yellow", (0, 0, 40, 8))
        image.paste("cyan", (0, 72, 40, 80))
        image.save(path)
    count, image = render(plugin, tmp_path / "grid.jpg")
    assert count == 3
    close_color(image.getpixel((25, 2)), (255, 255, 0))
    close_color(image.getpixel((25, 98)), (0, 255, 255))
    close_color(image.getpixel((1, 50)), (255, 0, 0))
    close_color(image.getpixel((48, 50)), (255, 0, 0))
    close_color(image.getpixel((51, 50)), (0, 255, 0))
    close_color(image.getpixel((150, 50)), (0, 255, 0))
    close_color(image.getpixel((152, 50)), (0, 0, 255))
    close_color(image.getpixel((301, 50)), (0, 0, 255))
    close_color(image.getpixel((25, 150)), (255, 255, 255))


@pytest.mark.parametrize("count", [1, 4, 14])
def test_missing_slots_are_white_and_keep_five_rows(plugin, tmp_path, count):
    for _ in range(count):
        add_image(plugin, size=(80, 80))
    used, image = render(plugin, tmp_path / "grid.jpg")
    assert used == count
    assert image.size == (302, 504)
    for slot in range(15):
        pixel = image.getpixel((slot % 3 * 101 + 50, slot // 3 * 101 + 50))
        close_color(pixel, (255, 0, 0) if slot < count else (255, 255, 255))


def test_access_scopes_audit_failures_and_delivery_failures(plugin, tmp_path):
    allowed = add_image(plugin)
    add_image(plugin, user_id="u2")
    add_image(plugin, lookup_scope="qq:group:g2")
    add_image(plugin, user_id="", group_id="", lookup_scope="")
    add_image(plugin, media_type="auxiliary")
    add_image(plugin, response_data={"stage": "output_audit", "blocked_images_retained": True})
    add_image(plugin, blocked_images_retained=True)
    add_image(plugin, stage="output_audit")
    add_image(plugin, success=False)
    delivery = add_image(plugin, success=False, generation_success=True, delivery_failed=True)
    paths = recent._record_images(plugin, Event())
    assert paths == delivery["generated_image_paths"] + allowed["generated_image_paths"]
    admin = Event()
    admin.role = "admin"
    assert len(recent._record_images(plugin, admin)) == 5
    assert recent.build_recent_image_grid(plugin, Event(), str(tmp_path / "grid.jpg")) == 2


def test_skips_missing_corrupt_oversized_and_escaping_files_then_fills_from_older(plugin, tmp_path, monkeypatch):
    for _ in range(15):
        add_image(plugin, size=(80, 80))
    good = plugin._records[-1]["generated_image_paths"][0]
    add_image(plugin, generated_image_paths=[good, good])
    add_image(plugin, generated_image_paths=["missing.png"])
    corrupt = add_image(plugin)
    (Path(plugin.generated_dir) / corrupt["generated_image_paths"][0]).write_bytes(b"bad image")
    add_image(plugin, size=(300, 1))
    plugin.config.image_max_image_dimension = 256
    outside = tmp_path / "outside.png"
    Image.new("RGB", (80, 80), "blue").save(outside)
    (Path(plugin.generated_dir) / "link.png").symlink_to(outside)
    add_image(plugin, generated_image_paths=["link.png", "../outside.png"])
    large = add_image(plugin)
    large_path = Path(plugin.generated_dir) / large["generated_image_paths"][0]
    with large_path.open("r+b") as handle:
        handle.truncate(4097)
    monkeypatch.setattr(recent, "MAX_SOURCE_BYTES", 4096)
    assert recent.build_recent_image_grid(plugin, Event(), str(tmp_path / "grid.jpg")) == 15
    assert outside.exists()


def test_multifile_record_and_timestamp_take_precedence_over_bulk_created_ts(plugin, tmp_path):
    first = add_image(plugin, created_ts=9999999999)
    second = add_image(plugin, created_ts=1)
    plugin._records[:] = [first, second]
    second["generated_image_paths"].append(first["generated_image_paths"][0])
    assert recent._record_images(plugin, Event())[:2] == second["generated_image_paths"]
    assert recent.build_recent_image_grid(plugin, Event(), str(tmp_path / "grid.jpg")) == 2


def test_transparent_images_use_white_and_exif_orientation_is_applied(tmp_path):
    transparent = tmp_path / "transparent.png"
    with Image.new("RGBA", (40, 80), (0, 0, 0, 0)) as image:
        image.save(transparent)
    data, width, height = recent._image_thumbnail(str(transparent), SimpleNamespace())
    assert (width, height) == (40, 80)
    with Image.open(BytesIO(data)) as image:
        close_color(image.getpixel((10, 10)), (255, 255, 255))
    rotated = tmp_path / "rotate.jpg"
    with Image.new("RGB", (80, 40), "red") as image:
        exif = Image.Exif()
        exif[274] = 6
        image.save(rotated, exif=exif)
    _, width, height = recent._image_thumbnail(str(rotated), SimpleNamespace())
    assert (width, height) == (40, 80)


@pytest.mark.parametrize("suffix,format_name,expected", [
    (".gif", "GIF", (255, 0, 0)),
    (".png", "PNG", (0, 0, 255)),
])
def test_animation_uses_gif_first_and_apng_second_frame(tmp_path, suffix, format_name, expected):
    path = tmp_path / ("animated" + suffix)
    with Image.new("RGB", (20, 30), "red") as first, Image.new("RGB", (20, 30), "blue") as second:
        first.save(path, format_name, save_all=True, append_images=[second], duration=100, loop=0)
    data, _, _ = recent._image_thumbnail(str(path), SimpleNamespace())
    with Image.open(BytesIO(data)) as image:
        close_color(image.getpixel((10, 15)), expected)


def test_pixel_limit_skips_image_without_decoding_it(tmp_path, monkeypatch):
    path = tmp_path / "large.png"
    with Image.new("RGB", (80, 200), "red") as image:
        image.save(path)
    monkeypatch.setattr(recent, "DEFAULT_MAX_IMAGE_PIXELS", 10000)
    with patch.object(Image.Image, "load", side_effect=AssertionError("must reject before decode")):
        with pytest.raises(ValueError, match="geometry"):
            recent._image_thumbnail(str(path), SimpleNamespace())


@pytest.mark.parametrize("chunk", [b"fdAT", b"fcTL"])
def test_truncated_apng_frame_is_skipped_and_older_image_is_used(plugin, tmp_path, chunk):
    add_image(plugin, color="lime")
    broken = add_image(plugin)
    path = Path(plugin.generated_dir) / broken["generated_image_paths"][0]
    with Image.new("RGB", (20, 30), "red") as first, Image.new("RGB", (20, 30), "blue") as second:
        first.save(path, "PNG", save_all=True, append_images=[second], duration=100, loop=0)
    data = path.read_bytes()
    path.write_bytes(data[:data.rindex(chunk) - 4])
    count, image = render(plugin, tmp_path / "grid.jpg")
    assert count == 1
    close_color(image.getpixel((30, 30)), (0, 255, 0))


def test_canvas_is_bounded_for_tall_images(plugin, tmp_path, monkeypatch):
    for _ in range(15):
        add_image(plugin, size=(10, 200))
    monkeypatch.setattr(recent, "MAX_GRID_HEIGHT", 1200)
    monkeypatch.setattr(recent, "MAX_GRID_PIXELS", 60000)
    count, image = render(plugin, tmp_path / "grid.jpg")
    assert count == 15
    assert image.height <= 1200
    assert image.width * image.height <= 60000


@pytest.mark.parametrize("simple", [True, False])
def test_command_acknowledges_before_io_and_sends_jpg_before_cleaning_temp_files(plugin, simple):
    add_image(plugin)
    plugin.config.group_chat_configs = {"g1": {"simple_mode": simple}}
    event = Event()
    main_thread = threading.get_ident()
    worker_threads = []
    original = recent._image_thumbnail

    def capture(*args):
        worker_threads.append(threading.get_ident())
        assert not plugin._records_lock._is_owned()
        return original(*args)

    async def run():
        command = plugin.cmd_recent_image_records(event)
        assert await anext(command) == "稍等，我把最近的图片整理一下。"
        assert not worker_threads
        assert not event.sent
        return [item async for item in command]

    with patch.object(recent, "_image_thumbnail", side_effect=capture):
        assert asyncio.run(run()) == []
    assert worker_threads and all(item != main_thread for item in worker_threads)
    path, _, format_name = event.sent[0]
    assert format_name == "JPEG"
    assert not path.exists()
    assert not path.parent.exists()
    assert len(list(Path(plugin.generated_dir).iterdir())) == 1


def test_command_denied_empty_and_failed_send_cleanup(plugin):
    async def run(event):
        return [item async for item in plugin.cmd_recent_image_records(event)]

    plugin._permission_denied_message = lambda _: "denied"
    with patch.object(recent, "build_recent_image_grid", side_effect=AssertionError("no IO")):
        assert asyncio.run(run(Event())) == ["denied"]
    plugin._permission_denied_message = lambda _: ""
    event = Event()
    assert "没有可查看" in asyncio.run(run(event))[-1]
    assert not event.sent
    add_image(plugin)
    with patch.object(event, "send", side_effect=RuntimeError("send failed")):
        assert "暂时无法发送" in asyncio.run(run(event))[-1]
    assert not list(Path(plugin.data_dir).glob("recent-images-*"))
    assert len(plugin._records) == 1
    assert not plugin._records[0].get("pinned")
    assert len(list(Path(plugin.generated_dir).iterdir())) == 1


def test_concurrent_commands_use_distinct_temp_files(plugin):
    add_image(plugin)
    events = [Event(), Event()]
    barrier = threading.Barrier(2)
    original = recent.build_recent_image_grid

    def build(*args):
        barrier.wait(timeout=5)
        return original(*args)

    async def run(event):
        return [item async for item in plugin.cmd_recent_image_records(event)]

    with patch.object(recent, "build_recent_image_grid", side_effect=build), ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda event: asyncio.run(run(event)), events)) == [
            ["稍等，我把最近的图片整理一下。"],
            ["稍等，我把最近的图片整理一下。"],
        ]
    assert events[0].sent[0][0] != events[1].sent[0][0]
    assert not list(Path(plugin.data_dir).glob("recent-images-*"))


def test_render_error_cleans_partial_output(plugin):
    add_image(plugin)

    def fail(_plugin, _event, path):
        Path(path).write_bytes(b"partial jpg")
        raise OSError("failed save")

    async def run():
        return [item async for item in plugin.cmd_recent_image_records(Event())]

    with patch.object(recent, "build_recent_image_grid", side_effect=fail):
        assert "暂时无法发送" in asyncio.run(run())[-1]
    assert not list(Path(plugin.data_dir).glob("recent-images-*"))
    assert len(list(Path(plugin.generated_dir).iterdir())) == 1


def test_cancelling_command_leaves_no_temp_file_after_worker_finishes(plugin):
    add_image(plugin)
    started = threading.Event()
    finish = threading.Event()
    event = Event()
    original = recent.build_recent_image_grid

    def build(*args):
        started.set()
        assert finish.wait(timeout=5)
        return original(*args)

    async def run():
        async def consume():
            return [item async for item in plugin.cmd_recent_image_records(event)]

        task = asyncio.create_task(consume())
        try:
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            finish.set()

    with patch.object(recent, "build_recent_image_grid", side_effect=build):
        asyncio.run(run())
    assert not event.sent
    assert not list(Path(plugin.data_dir).glob("recent-images-*"))
