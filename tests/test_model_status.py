from astrbot_plugin_selfie_image.generation.generation_records import build_model_status

import pytest


def test_model_status_aggregates_models_and_keeps_unused_targets() -> None:
    now = 1_000_000.0
    events = [
        {
            "timestamp": now - 10,
            "channel": "主渠道",
            "model": "image-a",
            "label": "主渠道/image-a",
            "success": True,
            "elapsed_seconds": 2.0,
            "media_type": "image",
        },
        {
            "timestamp": now - 20,
            "channel": "主渠道",
            "model": "image-a",
            "label": "主渠道/image-a",
            "success": False,
            "elapsed_seconds": 9.0,
            "error_category": "timeout",
            "media_type": "image",
        },
        {
            "timestamp": now - 30,
            "channel": "备用渠道",
            "model": "image-b",
            "label": "备用渠道/image-b",
            "success": False,
            "error_category": "auth",
            "media_type": "image",
        },
        {
            "timestamp": now - 5,
            "channel": "视频渠道",
            "model": "video-a",
            "label": "视频渠道/video-a",
            "success": False,
            "error_category": "server",
            "media_type": "video",
        },
    ]
    status = build_model_status(
        events,
        enabled_targets=[
            {"channel": "主渠道", "model": "image-a", "label": "主渠道/image-a"},
            {"channel": "新渠道", "model": "image-c", "label": "新渠道/image-c"},
        ],
        now=now,
        window_seconds=86400,
    )

    rows = {row["label"]: row for row in status["models"]}
    assert rows["主渠道/image-a"]["attempts"] == 2
    assert rows["主渠道/image-a"]["successes"] == 1
    assert rows["主渠道/image-a"]["status"] == "异常"
    assert rows["备用渠道/image-b"]["status"] == "验证失败"
    assert rows["新渠道/image-c"]["status"] == "未使用"
    assert "视频渠道/video-a" not in rows
    assert status["overall_status"] == "异常"
    assert status["model_count"] == 3


def test_model_status_uses_latest_event_for_recent_state_and_old_rows_are_visible() -> None:
    now = 2_000_000.0
    status = build_model_status(
        [
            {
                "timestamp": now - 5,
                "channel": "旧渠道",
                "success": False,
                "error_category": "server",
            },
            {
                "timestamp": now - 10,
                "channel": "新渠道",
                "model": "model-a",
                "label": "新渠道/model-a",
                "success": False,
                "error_category": "timeout",
            },
            {
                "timestamp": now - 1,
                "channel": "新渠道",
                "model": "model-a",
                "label": "新渠道/model-a",
                "success": True,
                "elapsed_seconds": 1.5,
            },
            *[
                {
                    "timestamp": now - 20 - index,
                    "channel": "新渠道",
                    "model": "model-a",
                    "label": "新渠道/model-a",
                    "success": True,
                    "elapsed_seconds": 1.5,
                }
                for index in range(8)
            ],
        ],
        now=now,
        window_seconds=3600,
    )
    rows = {row["label"]: row for row in status["models"]}
    assert rows["旧渠道/历史模型未标识"]["status"] == "断流"
    assert rows["新渠道/model-a"]["status"] == "降级"
    assert rows["新渠道/model-a"]["last_success"] is True
    assert rows["新渠道/model-a"]["last_error_category"] == ""


def test_model_status_recommends_from_recent_evidence_without_exposing_error_text() -> None:
    now = 3_000_000.0
    events = []
    for index in range(3):
        events.append({
            "timestamp": now - index - 1,
            "channel": "主渠道",
            "model": "优先模型",
            "label": "主渠道/优先模型",
            "success": True,
            "elapsed_seconds": 1.0,
        })
    for index in range(4):
        events.append({
            "timestamp": now - index - 10,
            "channel": "主渠道",
            "model": "备选模型",
            "label": "主渠道/备选模型",
            "success": index != 0,
            "elapsed_seconds": 2.0,
            "error_category": "timeout_poll" if index == 0 else "",
        })
    for index in range(3):
        events.append({
            "timestamp": now - index - 20,
            "channel": "主渠道",
            "model": "鉴权模型",
            "label": "主渠道/鉴权模型",
            "success": False,
            "error_category": "auth",
        })
    events.append({
        "timestamp": now - 30,
        "channel": "主渠道",
        "model": "新模型",
        "label": "主渠道/新模型",
        "success": True,
    })

    status = build_model_status(
        events,
        model_priority=["主渠道/备选模型", "主渠道/优先模型"],
        now=now,
        window_seconds=86400,
    )
    rows = {row["label"]: row for row in status["models"]}
    assert rows["主渠道/优先模型"]["recommendation"] == "建议优先"
    assert rows["主渠道/备选模型"]["recommendation"] == "可作备选"
    assert rows["主渠道/鉴权模型"]["recommendation"] == "暂不推荐"
    assert rows["主渠道/新模型"]["recommendation"] == "样本不足"
    assert status["recommended_models"] == ["主渠道/优先模型"]
    assert status["models"][0]["label"] == "主渠道/优先模型"
    assert "私密" not in rows["主渠道/鉴权模型"]["recommendation_reason"]


def test_model_status_priority_is_stable_for_equal_recommendations() -> None:
    now = 4_000_000.0
    events = []
    for model in ("model-a", "model-b"):
        events.extend(
            {
                "timestamp": now - index - (1 if model == "model-a" else 10),
                "channel": "渠道",
                "model": model,
                "label": f"渠道/{model}",
                "success": True,
            }
            for index in range(3)
        )
    status = build_model_status(
        events,
        model_priority=["渠道/model-b", "渠道/model-a"],
        now=now,
        window_seconds=86400,
    )
    assert [item["label"] for item in status["models"]] == ["渠道/model-b", "渠道/model-a"]


def test_model_status_report_renders_a_png(tmp_path) -> None:
    import pytest
    from PIL import Image

    from astrbot_plugin_selfie_image.main import SelfieImagePlugin

    if SelfieImagePlugin._status_report_font(14) is None:
        pytest.skip("A Chinese TrueType font is not installed in this test environment")

    plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
    plugin.data_dir = str(tmp_path)
    report = plugin._render_model_status_image(
        {
            "window_seconds": 86400,
            "updated_at": 1_000_000,
            "overall_status": "正常",
            "model_count": 1,
            "channel_count": 1,
            "available_count": 1,
            "alert_count": 0,
            "unused_count": 0,
            "models": [
                {
                    "label": "主渠道/image-a",
                    "status": "正常",
                    "success_rate": 1.0,
                    "successes": 2,
                    "attempts": 2,
                    "average_elapsed_seconds": 1.25,
                    "last_success": True,
                    "history": "■" * 24,
                    "error_categories": {},
                }
            ],
            "alerts": [],
        }
    )
    assert report is not None
    with Image.open(report) as image:
        assert image.format == "PNG"
        assert image.width == 1080
        assert image.height > 500
        assert image.getpixel((0, 0)) == (238, 247, 248)


@pytest.mark.parametrize("count,page", [(0, 1), (1, 1), (2, 1), (6, 1), (10, 1), (11, 2), (11, 999)])
def test_model_status_cards_render_empty_odd_and_paginated_models(tmp_path, monkeypatch, count, page) -> None:
    from PIL import Image, ImageDraw
    from astrbot_plugin_selfie_image.main import SelfieImagePlugin

    if SelfieImagePlugin._status_report_font(14) is None:
        pytest.skip("A Chinese TrueType font is not installed in this test environment")
    drawn = []
    original_text = ImageDraw.ImageDraw.text

    def record_text(draw, xy, text, *args, **kwargs):
        drawn.append((xy, text, kwargs.get("font")))
        return original_text(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record_text)
    plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
    plugin.data_dir = str(tmp_path)
    models = [{"channel": "渠道名称很长" * 10, "model": f"unique-model-{index}",
               "status": "验证失败", "attempts": 1, "successes": 0,
               "error_categories": {"auth": 1}, "history": "×" * 24}
              for index in range(count)]
    report = plugin._render_model_status_image({"models": models}, page=page)
    assert report is not None
    labels = [value for _, value, _ in drawn]
    if page > 1:
        assert "unique-model-10" in labels
        assert "unique-model-0" not in labels
        assert any("7d 1" in value for value in labels)
    elif count == 0:
        assert "暂无模型记录" in labels
    else:
        assert "unique-model-0" in labels
    if count >= 2 and page == 1:
        first = next(xy for xy, value, _ in drawn if value == "unique-model-0")
        second = next(xy for xy, value, _ in drawn if value == "unique-model-1")
        assert first[1] == second[1]
        assert first[0] < second[0]
    with Image.open(report) as image:
        assert image.height <= 1600
        # Long channel names must leave room for the adjacent status badge.
        for (x, _), value, face in drawn:
            if value.startswith("渠道名称很长"):
                # Must not collide with the status badge on the right of the card.
                badge_left = 428 if x < 500 else 932
                assert x + ImageDraw.Draw(image).textlength(value, font=face) < badge_left


def test_model_status_report_keeps_text_fallback_when_font_is_missing(tmp_path, monkeypatch) -> None:
    from astrbot_plugin_selfie_image.main import SelfieImagePlugin

    plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
    plugin.data_dir = str(tmp_path)
    monkeypatch.setattr(plugin, "_status_report_font", lambda _size: None)
    assert plugin._render_model_status_image({"models": []}) is None


def test_model_status_font_uses_windows_chinese_fonts(monkeypatch) -> None:
    import astrbot_plugin_selfie_image.main as main_module

    class Mask:
        size = (1, 1)

        def __init__(self, value: str) -> None:
            self.value = value

        def getbbox(self):
            return (0, 0, 1, 1)

        def __bytes__(self):
            return self.value.encode("utf-8")

    class Font:
        def getmask(self, value: str):
            return Mask(value)

    class FontLoader:
        @staticmethod
        def truetype(path: str, size: int):
            assert path.replace("\\", "/").lower().endswith("fonts/msyh.ttc")
            return Font()

    monkeypatch.setenv("WINDIR", "C:\\Windows")
    monkeypatch.delenv("ASTRBOT_STATUS_FONT", raising=False)
    monkeypatch.setattr(
        main_module.os.path,
        "isfile",
        lambda path: path.replace("\\", "/").lower().endswith("fonts/msyh.ttc"),
    )
    monkeypatch.setattr(main_module, "ImageFont", FontLoader)

    assert isinstance(main_module.SelfieImagePlugin._status_report_font(20), Font)


def test_model_status_font_rejects_missing_glyph_boxes(monkeypatch) -> None:
    import astrbot_plugin_selfie_image.main as main_module

    class MissingGlyphMask:
        size = (1, 1)

        def getbbox(self):
            return (0, 0, 1, 1)

        def __bytes__(self):
            return b"same tofu box"

    class Font:
        def getmask(self, _value: str):
            return MissingGlyphMask()

    class FontLoader:
        @staticmethod
        def truetype(_path: str, _size: int):
            return Font()

    monkeypatch.setenv("WINDIR", "C:\\Windows")
    monkeypatch.delenv("ASTRBOT_STATUS_FONT", raising=False)
    monkeypatch.setattr(
        main_module.os.path,
        "isfile",
        lambda path: path.replace("\\", "/").lower().endswith("fonts/msyh.ttc"),
    )
    monkeypatch.setattr(main_module, "ImageFont", FontLoader)

    assert main_module.SelfieImagePlugin._status_report_font(20) is None


def test_image_status_service_formats_text_and_pages_without_plugin_runtime() -> None:
    from astrbot_plugin_selfie_image.generation.model_status_report import ImageStatusService

    service = ImageStatusService()
    assert service.format_age(1000, now=1060) == "1 分钟前"
    assert service.format_age(0, now=1060) == "无请求"
    assert service.error_label("timeout_poll") == "轮询超时"
    assert service.error_label("custom") == "custom"

    status = {
        "window_seconds": 3600,
        "updated_at": 1_700_000_000,
        "overall_status": "降级",
        "model_count": 2,
        "channel_count": 2,
        "available_count": 1,
        "alert_count": 1,
        "unused_count": 0,
        "models": [
            {
                "label": "channel/model-a",
                "status": "异常",
                "attempts": 2,
                "successes": 1,
                "success_rate": 0.5,
                "average_elapsed_seconds": 2.5,
                "last_success": False,
                "last_error_category": "timeout_poll",
                "last_timestamp": 1000,
                "history": "■×",
                "error_categories": {"timeout_poll": 1},
                "consecutive_failures": 1,
            },
            {"label": "channel/model-b", "status": "正常"},
        ],
        "alerts": ["渠道最近发生超时"],
    }
    text = service.format_text(status, page=1, page_size=1)
    assert "统计窗口：最近 1 小时" in text
    assert "channel/model-a" in text
    assert "最近状态：轮询超时" in text
    assert "主要错误：轮询超时 1" in text
    assert "连续失败：1 次" in text
    assert "下一页：/生图状态 1h 2" in text

    last_page = service.format_text(status, page=999, page_size=1)
    assert "第 2/2 页" in last_page
    assert "channel/model-b" in last_page
    assert "下一页：/生图状态 1h 1" in last_page


def test_image_status_service_displays_model_recommendation_as_advice() -> None:
    from astrbot_plugin_selfie_image.generation.model_status_report import ImageStatusService

    text = ImageStatusService().format_text(
        {
            "window_seconds": 3600,
            "updated_at": 1_700_000_000,
            "overall_status": "正常",
            "model_count": 1,
            "channel_count": 1,
            "available_count": 1,
            "alert_count": 0,
            "unused_count": 0,
            "recommended_models": ["channel/model-a"],
            "models": [
                {
                    "label": "channel/model-a",
                    "status": "正常",
                    "attempts": 3,
                    "successes": 3,
                    "success_rate": 1.0,
                    "recommendation": "建议优先",
                    "history": "■" * 24,
                }
            ],
        }
    )
    assert "建议优先模型（仅供参考，不会修改配置）" in text
    assert "建议：建议优先（仅供参考，不会修改配置）" in text


@pytest.mark.parametrize("count,expected_pages,expected_slots", [
    (1, 1, 1), (5, 1, 5), (6, 1, 6), (7, 1, 7), (9, 1, 9),
    (10, 1, 10), (11, 2, 11), (20, 2, 20), (21, 3, 21),
])
def test_model_status_page_size_is_between_six_and_ten(count, expected_pages, expected_slots, tmp_path, monkeypatch):
    from astrbot_plugin_selfie_image.generation.model_status_report import render_model_status_report

    models = [{"channel": "c", "model": f"m{i}", "status": "正常", "attempts": 1, "successes": 1} for i in range(count)]
    pages = []
    for page in range(1, expected_pages + 1):
        seen = []
        # Count slots by intercepting rounded_rectangle with card width 480.
        import PIL.ImageDraw as draw_mod
        orig_rr = draw_mod.ImageDraw.rounded_rectangle
        boxes = []
        def rr(self, xy, radius=0, **kw):
            if int(xy[2] - xy[0]) == 480 and int(xy[3] - xy[1]) == 200:
                boxes.append(xy)
            return orig_rr(self, xy, radius=radius, **kw)
        monkeypatch.setattr(draw_mod.ImageDraw, "rounded_rectangle", rr)
        img = render_model_status_report({"models": models, "window_seconds": 604800}, font_loader=lambda _s: None, error_label=lambda e: e, page=page) if False else None
        # Use real fonts via plugin helper
        from astrbot_plugin_selfie_image.main import SelfieImagePlugin
        plugin = SelfieImagePlugin.__new__(SelfieImagePlugin)
        plugin.data_dir = str(tmp_path)
        monkeypatch.setattr(plugin, "_status_report_font", SelfieImagePlugin._status_report_font, raising=False)
        p = plugin._render_model_status_image({"models": models, "window_seconds": 604800}, page=page)
        assert p is not None
        pages.append(len(boxes))
        from PIL import Image
        with Image.open(p) as im:
            assert im.width == 1080
            assert im.height <= 1660
        monkeypatch.setattr(draw_mod.ImageDraw, "rounded_rectangle", orig_rr)
    assert pages[:-1] == [10] * (expected_pages - 1)
    last_count = expected_slots - (expected_pages - 1) * 10
    assert pages[-1] == (10 if last_count > 6 else 6)


def test_model_status_totals_aggregate_all_models_not_page_only():
    from astrbot_plugin_selfie_image.generation.generation_records import build_model_status
    from astrbot_plugin_selfie_image.generation.model_status_report import ImageStatusService

    now = 1_800_000_000
    events = []
    for i in range(12):
        events.append({"timestamp": now - 10 * i - 1, "media_type": "image", "channel": "c1", "model": f"m{i%3}", "success": i % 2 == 0, "elapsed_seconds": 10.0, "error_category": "" if i % 2 == 0 else "timeout"})
    status = build_model_status(events, enabled_targets=[], window_seconds=86400, now=now)
    assert status["total_attempts"] == 12
    assert status["total_successes"] == 6
    assert status["total_failures"] == 6
    assert status["overall_success_rate"] == 0.5
    text = ImageStatusService().format_text(status, page=1)
    assert "窗口总计：请求 12 次，成功 6，失败 6，成功率 50.00%" in text
