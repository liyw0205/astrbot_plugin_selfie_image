"""Canvas hints, quality precedence, and independent NAI dimensions."""

import pytest

from astrbot_plugin_selfie_image.core.providers import (
    map_aspect_ratio_to_gpt_image_size, resolve_image_resolution,
)
from astrbot_plugin_selfie_image.core.utils import normalize_aspect_ratio_value
from astrbot_plugin_selfie_image.prompts.command_parser import (
    expand_user_text_with_preset, merge_quoted_prompt, parse_prompt_options,
)


@pytest.mark.parametrize("alias,ratio", [
    ("横图", "16:9"), ("宽图", "16:9"), ("竖图", "9:16"),
    ("窄图", "9:16"), ("方图", "1:1"), ("防图", "1:1"),
])
def test_canvas_aliases_in_flags_arguments_and_prose(alias, ratio):
    assert parse_prompt_options(f"cat --ar {alias}")[1] == ratio
    assert parse_prompt_options("cat", aspect_ratio=alias)[1] == ratio
    assert parse_prompt_options(f"cat，{alias}。")[1] == ratio
    assert normalize_aspect_ratio_value(alias) == ratio
    assert map_aspect_ratio_to_gpt_image_size(alias, "4K") == map_aspect_ratio_to_gpt_image_size(ratio, "4K")


@pytest.mark.parametrize("hint", ["自动比例", "比例：自动", "--ar auto", "--ar 自动比例"])
def test_explicit_auto_aspect_overrides_defaults_and_presets(tmp_path, hint):
    from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

    assert parse_prompt_options(f"cat {hint}", default_aspect_ratio="1:1") == ("cat", "自动", "自动")
    presets = ImagePresetManager(str(tmp_path))
    presets.add("TEST_PRESET", "cat 16:9 --res 4K")
    assert expand_user_text_with_preset(f"TEST_PRESET {hint}", presets=presets,
        default_aspect_ratio="1:1", default_resolution="自动")[1] == "自动"


def test_last_explicit_ratio_and_numeric_ratio_beat_pixel_size():
    assert parse_prompt_options("cat --ar 1:1 --ar 16:9")[1] == "16:9"
    assert parse_prompt_options("cat 16:9 size:4096x2048")[1:] == ("16:9", "4K")
    assert parse_prompt_options("cat size:4096x2048")[1:] == ("2:1", "4K")
    assert parse_prompt_options("cat 分辨率：2048 × 4096")[1:] == ("1:2", "4K")
    assert parse_prompt_options("cat --ar １６：９")[1] == "16:9"
    assert parse_prompt_options("cat 横图 size:4096x4096")[1] == "16:9"


@pytest.mark.parametrize("fields", [
    "画质：2K size:4096x2048", "size:4096x2048 画质：2K",
    "--quality 2K --size 4096x2048", "--size 4096x2048 --quality 2K",
    "画质：2K 分辨率：8192x4096", "--res 4096x2048 --quality 2K",
])
def test_quality_wins_over_pixel_resolution_in_any_order(fields):
    cleaned, ratio, quality = parse_prompt_options(f"cat --ar 16:9 {fields}")
    assert (cleaned, ratio, quality) == ("cat", "16:9", "2K")
    assert map_aspect_ratio_to_gpt_image_size(ratio, quality) == "3072x1728"


@pytest.mark.parametrize("hint", ["画质：自动", "自动画质", "清晰度：自动清晰度", "--quality auto"])
def test_auto_quality_is_a_control_not_prompt_text(hint):
    assert parse_prompt_options(f"cat {hint}", default_resolution="4K") == ("cat", "9:16", "自动")
    assert parse_prompt_options(merge_quoted_prompt(hint, "cat --res 4K"))[2] == "自动"


@pytest.mark.parametrize("value", ["自动画质", "自动清晰度", "自动分辨率"])
def test_auto_quality_still_uses_only_the_model_tier_suffix(value):
    assert resolve_image_resolution(value, "model-hd") == "1K"
    assert resolve_image_resolution(value, "model-8k") == "8K"


def test_pixel_size_uses_longest_edge_not_substring():
    assert parse_prompt_options("cat --size 8192x4096")[2] == "8K"
    assert parse_prompt_options("cat --size 2048x1024")[2] == "2K"
    assert parse_prompt_options("cat --size 14096x1024")[2] != "4K"


def test_negated_original_and_auto_ratio_are_not_controls():
    assert parse_prompt_options("cat，不要 原比例，避免 自动比例")[1] == "9:16"


@pytest.mark.parametrize("hint,ratio", [("横图", "16:9"), ("窄图", "9:16"), ("防图", "1:1"), ("自动比例", "自动")])
def test_controls_only_quoted_request_replaces_old_ratio(hint, ratio):
    assert parse_prompt_options(merge_quoted_prompt(hint, "cat --ar 1:1"))[1] == ratio


def test_prose_ratio_quote_preserves_quality_count_and_nai_alias():
    from astrbot_plugin_selfie_image.nai.size import resolve_nai_prompt_size

    merged = merge_quoted_prompt("横图 4K -c 2 --format png", "cat --ar 1:1 --res 1K")
    assert parse_prompt_options(merged)[1:] == ("16:9", "4K")
    assert "-c 2" in merged and "--format png" in merged
    assert resolve_nai_prompt_size(merged, "512x512") == "1216x832"
    assert parse_prompt_options("cat 比例：横图") == ("cat", "16:9", "自动")


@pytest.mark.parametrize("hint,expected", [
    ("方图", "1024x1024"), ("小方图", "512x512"), ("竖图", "832x1216"), ("横图", "1216x832"),
    ("比例：方图", "1024x1024"), ("比例：小方图", "512x512"), ("比例：竖图", "832x1216"), ("比例：横图", "1216x832"),
    ("--ar 1:1", "1024x1024"), ("--ar 13:19", "832x1216"), ("--ar 19:13", "1216x832"),
    ("--ar 832:1216", "832x1216"), ("--size 512×512", "512x512"), ("--size 1216x832", "1216x832"),
    ("--ar 16:9", None), ("--ar 9:16", None), ("--ar 2:3", None),
    ("--size 4096x4096", None), ("--ar 自动", None), ("自动比例", None),
    ("--ar 横图 --size 512x512 --res 8K", "1216x832"),
    ("--ar 1:1 --size 512x512", "1024x1024"), ("--ar 2:3 --size 1216x832", None),
])
@pytest.mark.parametrize("default", ["512x512", "832x1216", "1216x832", "1024x1024"])
def test_nai_explicit_sizes_and_unsupported_ratios(hint, expected, default):
    from astrbot_plugin_selfie_image.nai.size import resolve_nai_prompt_size

    assert resolve_nai_prompt_size(f"1girl, solo {hint}", default) == (expected or default)


def test_nai_original_ratio_matches_only_supported_canvases():
    from astrbot_plugin_selfie_image.nai.size import resolve_nai_prompt_size

    assert resolve_nai_prompt_size("原比例", "512x512", reference_aspect="13:19") == "832x1216"
    assert resolve_nai_prompt_size("原比例", "512x512", reference_aspect="16:9") == "512x512"


@pytest.mark.parametrize("v5", [False, True])
@pytest.mark.parametrize("hint,expected", [("横图", "1216x832"), ("小方图", "512x512"), ("--ar 2:3", "1024x1024")])
def test_nai_command_uses_independent_size_in_summary_and_request(tmp_path, v5, hint, expected):
    from test_nai_commands import plugin_for_nai, run_command

    plugin, captured = plugin_for_nai(tmp_path)
    plugin.config.image_nai_size = "1024x1024"
    plugin.config.image_default_resolution = "8K"
    plugin.config.image_default_aspect_ratio = "21:9"
    run_command(plugin, captured, f"/{'nai5' if v5 else 'nai'} 1girl, solo {hint}", v5=v5)
    assert captured["summary"]["nai_size"] == expected
    assert captured["summary"]["resolution"] == expected
    call = plugin._run_image_generation.call_args
    assert call.args[1:3] == (expected.replace("x", ":"), expected)
    assert call.kwargs["record_context"]["nai_size"] == expected


@pytest.mark.parametrize("v5", [False, True])
@pytest.mark.parametrize("hint,expected", [("横图", "1216x832"), ("小方图", "512x512"), ("13:19", "832x1216"), ("比例：16:9", "1024x1024")])
def test_random_nai_accepts_size_hints_without_confusing_count(monkeypatch, v5, hint, expected):
    import asyncio
    from test_random_nai_prompts import consume, event, plugin
    from astrbot_plugin_selfie_image.nai import commands, random_prompts

    p = plugin()
    p.config.image_nai_size = "1024x1024"
    model = "nai5" if v5 else "nai4.5"
    monkeypatch.setattr(commands, "sample_random_nai_prompts", lambda *_a: (random_prompts.load_random_nai_prompts(model)[0],))
    handler = p.cmd_random_nai5_image if v5 else p.cmd_random_nai_image
    asyncio.run(consume(handler(event(f"/随机{'nai5' if v5 else 'nai'}生图 -c 1 {hint}"))))
    task = p.start_command_image_task.call_args.kwargs
    assert task["summary"]["nai_size"] == expected
    asyncio.run(task["runner"]("test-size"))
    assert p._run_image_generation.call_args.kwargs["record_context"]["nai_size"] == expected
