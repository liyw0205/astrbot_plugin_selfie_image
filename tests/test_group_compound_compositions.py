"""Check complete group staging through selection, batching and validation."""

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from astrbot_plugin_selfie_image.core.prompt_data import PromptDataError
from astrbot_plugin_selfie_image.generation.selfie_batch_workflow import SelfieBatchWorkflow
from astrbot_plugin_selfie_image.prompts import group_prompt_pool
from astrbot_plugin_selfie_image.prompts.group_prompt_pool import (
    GROUP_COMPOSITIONS,
    GROUP_COMPOSITIONS_BY_ID,
    GROUP_EXPLICIT_COMPOSITIONS,
    has_group_composition_contract,
)
from astrbot_plugin_selfie_image.prompts.selfie_actions import build_group_selfie_action
from astrbot_plugin_selfie_image.prompts.prompt_templates import build_selfie_builtin_prompt


COMPOUND_IDS = {
    "studio_topdown_cluster_group",
    "living_rug_layered_recline_group",
    "window_seated_standing_group",
    "lantern_corridor_staggered_group",
    "petal_hot_spring_waterline_group",
    "shoulder_close_waist_fabric_group",
    "night_window_seated_toast_group",
    "neon_club_dance_pause_group",
    "ktv_dual_mic_chorus_group",
    "glowing_pool_edge_seated_group",
    "illuminated_pool_deck_staggered_group",
    "sunset_beach_shoreline_walk_group",
    "blue_hour_beach_picnic_group",
    "aquarium_tunnel_blue_gaze_group",
    "velvet_theatre_stage_sit_group",
    "rain_tong_lau_umbrella_cluster_group",
    "aurora_glass_dome_recline_group",
    "sea_cave_tidal_mirror_crouch_group",
    "gothic_candle_banquet_lean_group",
    "lighthouse_storm_rear_wind_group",
    "rose_conservatory_side_recline_group",
    "desert_tent_topdown_recline_group",
    "fireworks_rooftop_upward_huddle_group",
}


@pytest.mark.parametrize("query", [
    "", "合影", "三人合照", "5人同框", "多人合影 随机", "双人合影 动漫",
    "合影 场景随机，姿势随机", "真人合照 随便",
])
def test_unspecified_group_staging_can_draw_each_compound(query):
    for item_id in COMPOUND_IDS:
        with patch(
            "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
            return_value=[item_id],
        ) as choose:
            action = build_group_selfie_action(query, has_refs=True)

        population = choose.call_args.args[0]
        assert COMPOUND_IDS <= set(population)
        assert choose.call_args.kwargs["weights"] == [
            GROUP_COMPOSITIONS_BY_ID[key]["weight"] for key in population
        ]
        assert GROUP_COMPOSITIONS_BY_ID[item_id]["prompt"] in action
        assert f"【shot:{item_id}】" in action
        assert "窗光或暖灯" not in action
        assert "竖屏手机近景半身" not in action
        assert "不使用远景" not in action
        assert "同框人物的正面、侧面或背侧朝向自然错开" not in action
        assert action.count("合影对象转换：") == 1
        assert "身份与体态沿用均以转换后为准，服饰按本次选择" in action
        assert not {item["id"] for item in GROUP_EXPLICIT_COMPOSITIONS} & set(population)


@pytest.mark.parametrize("query", [
    "海边合影", "三人合影，手持同一束花", "合影 正上方顶拍",
    "合影 不要温泉", "合影 横屏", "合照 夜晚蓝光",
])
def test_explicit_group_staging_is_not_replaced_by_a_random_compound(query):
    with patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
        side_effect=lambda population, **_kw: [population[0]],
    ) as choose:
        action = build_group_selfie_action(query)

    assert set(choose.call_args.args[0]) == {"group_portrait", "group_environment"}
    assert f"用户补充要求：{query}" in action
    assert not any(GROUP_COMPOSITIONS_BY_ID[key]["prompt"] in action for key in COMPOUND_IDS)


@pytest.mark.parametrize("item_id", sorted(COMPOUND_IDS))
def test_group_random_draw_avoids_the_previous_compound(item_id):
    with patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
        side_effect=lambda population, **_kw: [population[0]],
    ) as choose:
        action = build_group_selfie_action("多人合影", avoid_shot=item_id)

    assert item_id not in choose.call_args.args[0]
    assert COMPOUND_IDS - {item_id} <= set(choose.call_args.args[0])
    assert f"【shot:{item_id}】" not in action


def test_group_batch_redraws_compounds_without_copying_generated_staging():
    plugin = SimpleNamespace(
        _normalize_count=int,
        _build_group_selfie_action=build_group_selfie_action,
    )
    with patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
        return_value=["studio_topdown_cluster_group"],
    ):
        initial = build_group_selfie_action("三人合影 随机")
    workflow = SelfieBatchWorkflow(
        plugin, "group-test", None, initial, [], "command-group-selfie",
        4, "9:16", "1K", "failed", rebuild_extra_request="三人合影 随机",
    )
    workflow._prepare_rebuild()
    remaining = iter(sorted(COMPOUND_IDS - {"studio_topdown_cluster_group"}))

    def choose_next(population, **_kw):
        selected = next(remaining)
        assert selected in population
        assert workflow.last_shot not in population
        return [selected]

    with patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
        side_effect=choose_next,
    ):
        actions = workflow._build_actions()

    ids = [re.search(r"【shot:([a-z_]+)】", action).group(1) for action in actions]
    assert len(set(ids)) == 4
    for item_id, action in zip(ids, actions):
        assert "用户补充要求：三人合影 随机" in action
        assert GROUP_COMPOSITIONS_BY_ID[item_id]["prompt"] in action
        assert sum(GROUP_COMPOSITIONS_BY_ID[key]["prompt"] in action for key in COMPOUND_IDS) == 1


def test_group_loader_keeps_explicit_fallbacks_outside_the_random_pool():
    assert len(GROUP_COMPOSITIONS) == 28
    assert {item["id"] for item in GROUP_COMPOSITIONS if item["compound"]} == COMPOUND_IDS
    assert not {item["id"] for item in GROUP_EXPLICIT_COMPOSITIONS} & {
        item["id"] for item in GROUP_COMPOSITIONS
    }
    assert not GROUP_COMPOSITIONS_BY_ID["group_portrait"]["compound"]


@pytest.mark.parametrize("item", GROUP_COMPOSITIONS, ids=lambda item: item["id"])
def test_group_scene_prompts_leave_cast_and_individual_actions_to_the_request(item):
    prompt = item["prompt"]
    assert not re.search(r"(?:\d+\s*[-–]\s*(?:\d+|n)|[一二三四五六七八九十两\d]+)\s*[人位名]", prompt)
    for fixed_role in ("主角", "其余人", "画面左端", "画面右端"):
        assert fixed_role not in prompt


@pytest.mark.parametrize("query, item_id", [
    ("背面合影", "back_view"),
    ("侧面合影", "side_profile"),
    ("背后三分之四合影", "rear_three_quarter_group"),
])
def test_explicit_group_orientation_survives_simple_composition_removal(query, item_id):
    action = build_group_selfie_action(query)

    assert f"【shot:{item_id}】" in action
    assert GROUP_COMPOSITIONS_BY_ID[item_id]["prompt"] in action
    assert has_group_composition_contract(action)


@pytest.mark.parametrize("item_id", sorted(COMPOUND_IDS))
@pytest.mark.parametrize("appearance", ["auto", "real", "anime"])
def test_compound_final_prompt_preserves_its_staging_and_one_conversion_rule(tmp_path, item_id, appearance):
    from astrbot_plugin_selfie_image.features.persona import PersonaManager

    persona = PersonaManager(tmp_path)
    persona.set_appearance_type(appearance)
    with patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
        return_value=[item_id],
    ):
        action = build_group_selfie_action("5人合影", has_refs=True, appearance_type=appearance)
    prompt = persona.build_selfie_prompt(
        action, bot_name="AI", personality="", has_reference_image=True, extra_reference_count=2,
    )

    assert GROUP_COMPOSITIONS_BY_ID[item_id]["prompt"] in prompt
    assert prompt.count("合影对象转换：") == 1
    assert prompt.count("合影现场细节：") == 1
    assert prompt.count("身材保持：") == 1
    assert "用户补充要求：5人合影" in prompt
    if appearance == "anime":
        assert "最终画面统一为 2D 柔光京阿尼风格动漫插画" in prompt
        assert "局部肤色差异" not in prompt
    elif appearance == "auto":
        assert "人物与场景统一沿用主形象参考的媒介" in prompt
        assert "以下真人摄影质感规则仅在主形象参考图或角色设定为真人摄影时生效" in prompt
    else:
        assert "像在现场拍下的聚会或旅行记录" in prompt
        assert "局部肤色差异" in prompt


@pytest.mark.parametrize("translated", [False, True])
def test_group_scene_grounding_survives_english_translation_and_rebuilding(translated):
    with patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices",
        return_value=["living_rug_layered_recline_group"],
    ):
        action = build_group_selfie_action("三人合影", appearance_type="real")
    content = (
        "Three friends resting on a living-room rug, with compressed sofa cushions, cup marks and side-window light."
        if translated else action
    )
    prompt = build_selfie_builtin_prompt(
        action, language="en", appearance_type="real", action_content=content,
    )
    rebuilt = build_selfie_builtin_prompt(
        action, language="en", appearance_type="real", action_content=prompt,
    )

    expected_scene = content if translated else GROUP_COMPOSITIONS_BY_ID["living_rug_layered_recline_group"]["prompt"]
    for result in (prompt, rebuilt):
        assert sum(result.count(marker) for marker in ("合影现场细节：", "Group scene detail:")) == 1
        assert expected_scene in result
    if translated:
        assert "do not invent fill lights or make distant scenery illuminate faces" in prompt
        assert "respect a requested plain backdrop or uncluttered set" in prompt


@pytest.mark.parametrize("appearance", ["auto", "real", "anime"])
def test_user_plain_backdrop_and_lighting_keep_priority_over_scene_details(tmp_path, appearance):
    from astrbot_plugin_selfie_image.features.persona import PersonaManager

    query = "三人合影，在纯白背景前，只用侧面闪光，不要任何道具"
    persona = PersonaManager(tmp_path)
    persona.set_appearance_type(appearance)
    action = build_group_selfie_action(query, appearance_type=appearance)
    prompt = persona.build_selfie_prompt(action, "AI", "", True, 1)

    assert query in prompt
    assert "明确要求的纯色背景或整洁布景不强加杂物" in prompt
    assert "用户指定的场景、物件、光线和风格优先" in prompt
    assert "窗光或暖灯" not in prompt
    assert not any(item["prompt"] in prompt for item in GROUP_COMPOSITIONS)


def test_group_loader_rejects_a_text_boolean_for_compound_flag():
    item = dict(GROUP_COMPOSITIONS_BY_ID["studio_topdown_cluster_group"], compound="false")
    with patch.object(group_prompt_pool, "read_versioned_json", return_value={"version": 1, "items": [item]}):
        with pytest.raises(PromptDataError, match="复合组合标记必须为布尔值"):
            group_prompt_pool._load_group_compositions()
