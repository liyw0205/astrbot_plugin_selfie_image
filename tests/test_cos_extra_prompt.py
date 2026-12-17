"""Keep supplementary descriptions out of hard COS series constraints."""

import pytest

from astrbot_plugin_selfie_image.cos.cos_looks import (
    _weighted_compatible_scene_ids,
    cos_query_has_series_constraint,
    match_cos_look_sets,
    pick_cos_look_set,
)


def test_new_cos_scenes_are_weighted_against_the_existing_pool():
    selected = _weighted_compatible_scene_ids(
        ["photo_studio", "miniature_manga_desk", "arcade_claw_machine", "studio_ultra_low_wide"],
        "custom_cos_id",
    )
    assert selected.count("photo_studio") == 4
    assert selected.count("miniature_manga_desk") == 3
    assert selected.count("arcade_claw_machine") == 3
    assert selected.count("studio_ultra_low_wide") == 3


@pytest.mark.parametrize(
    ("query", "selection"),
    [
        ("西施 游戏CG风格", "西施"),
        ("西施 摄影作品", "西施"),
        ("西施 高质量摄影作品", "西施"),
        ("西施 画面像摄影作品一样", "西施"),
        ("原神 纳西妲 在游戏厅里微笑", "原神 纳西妲"),
        ("原神 纳西妲 不要游戏", "原神 纳西妲"),
        ("原神 纳西妲 系列构图使用暖色光", "原神 纳西妲"),
        ("西施 额外提示词：原神游戏海报，夜景", "西施"),
        ("原神 纳西妲 附加提示词=王者荣耀游戏CG风格", "原神 纳西妲"),
        ("洛琪希·奶油睡衣 补充要求：游戏厅里，柔光", "洛琪希·奶油睡衣"),
    ],
)
def test_extra_descriptions_keep_the_selected_cos_pool(query, selection):
    expected = {item["id"] for item in match_cos_look_sets(selection)}
    assert expected
    assert {item["id"] for item in match_cos_look_sets(query)} == expected
    assert cos_query_has_series_constraint(query) == cos_query_has_series_constraint(selection)
    assert pick_cos_look_set(query=query)["id"] in expected


@pytest.mark.parametrize(
    "query",
    ["游戏厅背景", "摄影作品", "画面像摄影作品一样", "额外提示词：原神游戏海报，夜景"],
)
def test_descriptions_without_a_cos_selection_can_still_use_random_outfits(query):
    assert not cos_query_has_series_constraint(query)
    assert match_cos_look_sets(query) == []
    assert pick_cos_look_set(query=query)


@pytest.mark.parametrize(
    "query",
    ["未知作品 西施", "不存在的游戏 西施", "未知系列 西施", "王者荣耀 原神"],
)
def test_explicit_unknown_or_conflicting_series_still_do_not_fall_back(query):
    assert cos_query_has_series_constraint(query)
    assert match_cos_look_sets(query) == []
    assert pick_cos_look_set(query=query) == {}
