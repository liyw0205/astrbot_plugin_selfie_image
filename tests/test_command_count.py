"""Legacy counts stay in the command prefix, never in a prompt body."""

import pytest

from astrbot_plugin_selfie_image.prompts.command_parser import (
    extract_command_count,
    merge_quoted_prompt,
    parse_prompt_options,
)


@pytest.mark.parametrize("attached,trailing", [(False, False), (False, True), (True, False), (True, True)])
@pytest.mark.parametrize("text", [
    "1girl, playstation 2 graphics",
    "1.2::playstation 2 graphics::",
    "portrait 1.2::playstation 2 graphics::",
    "a scene featuring playstation 2 graphics",
    "a scene featuring 3张 discarded papers",
    "人物 站在 街边 3路公交车旁",
    "1girl, solo, playstation 2 graphics",
    "--seed 2 portrait",
])
def test_prompt_body_numbers_are_never_legacy_counts(text, attached, trailing):
    assert extract_command_count(text, 100, allow_attached=attached, allow_trailing=trailing) == (text, 1)


@pytest.mark.parametrize("attached", [False, True])
@pytest.mark.parametrize("option", ["-c 3", "-c3", "-c=3"])
@pytest.mark.parametrize("position", ["prefix", "middle", "suffix"])
def test_explicit_count_is_allowed_anywhere_and_keeps_weighted_prompt(option, position, attached):
    parts = ["1girl, solo,", "1.2::playstation 2 graphics::"]
    index = {"prefix": 0, "middle": 1, "suffix": 2}[position]
    text = " ".join([*parts[:index], option, *parts[index:]])
    assert extract_command_count(text, 100, allow_attached=attached, allow_trailing=True) == (" ".join(parts), 3)


@pytest.mark.parametrize("text,body,count", [
    ("3 西施", "西施", 3),
    ("西施 3", "西施", 3),
    ("洛琪希 夜景 3", "洛琪希 夜景", 3),
    ("洛琪希 夜景 3张", "洛琪希 夜景", 3),
    ("3/西施", "西施", 3),
    ("西施／3", "西施", 3),
])
def test_legacy_counts_still_work_in_first_three_parameter_positions(text, body, count):
    assert extract_command_count(text, 100, allow_trailing=True) == (body, count)
    assert extract_command_count(text, 100, allow_attached=True) == (body, count)


@pytest.mark.parametrize("text", ["3旗袍", "旗袍3", "3张西施", "洛琪希 夜景3"])
def test_attached_legacy_count_still_works_in_prefix(text):
    expected = "洛琪希 夜景" if text.startswith("洛琪希") else "西施" if "西施" in text else "旗袍"
    assert extract_command_count(text, 100, allow_attached=True) == (expected, 3)


@pytest.mark.parametrize("controls", ["3", "3张", "-c 3", "-c3", "-c=3"])
@pytest.mark.parametrize("quoted_count", ["", "2 ", "2张 "])
def test_current_count_overrides_long_quoted_body_without_scanning_it(controls, quoted_count):
    body = "1girl, solo, short hair, 1.2::playstation 2 graphics::"
    merged = merge_quoted_prompt(f"{controls} --ar 2:3 --res 2K", f"{quoted_count}{body} --ar 1:1")
    prompt, count = extract_command_count(merged, 100, allow_trailing=True)
    assert (parse_prompt_options(prompt), count) == ((body, "2:3", "2K"), 3)
