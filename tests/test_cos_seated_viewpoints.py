"""Exercise the twelve proposal bundles through random selection and prompts."""

import re

import pytest

from astrbot_plugin_selfie_image.cos import cos_looks as cos
from astrbot_plugin_selfie_image.cos import cos_looks_loader as loader
from astrbot_plugin_selfie_image.features.persona import PersonaManager


BUNDLES = (
    ("hanging_basket_relaxed_knees_up", "window_woven_hanging_chair", "hanging_basket_front_gentle_high_medium"),
    ("hanging_cushion_compact_knees_together", "window_cushioned_hanging_chair", "hanging_cushion_front_low_full_seated"),
    ("hanging_basket_staggered_knees_low_view", "window_woven_hanging_chair", "hanging_basket_oblique_low_staggered_knees"),
    ("hanging_cushion_diagonal_recline_bent_legs", "window_woven_hanging_chair", "hanging_basket_low_diagonal_bent_legs"),
    ("gaming_chair_staggered_knees_one_leg_out", "cartoon_gaming_chair_room", "gaming_chair_low_staggered_leg_directions"),
    ("wide_sofa_supported_sit_legs_forward", "window_wide_sofa_chair", "wide_sofa_front_low_feet_foreground"),
    ("sofa_rear_supported_forward_lean", "gray_sofa_left_armrest_room", "sofa_rear_high_left_armrest_medium"),
    ("old_alley_standing_forward_edge_support", "old_brick_alley_low_wall", "old_alley_front_high_supported_lean"),
    ("upper_body_high_oblique_waist_hand_crop", "dark_stone_detail_room", "upper_body_high_oblique_neck_to_waist"),
    ("rear_oblique_folded_leg_seat_hanger_hold", "dark_bench_hanger_corner", "bench_rear_high_folded_leg_hanger_contact"),
    ("stone_floor_kneel_high_oblique_crop", "dry_gray_stone_floor", "stone_floor_high_oblique_chin_to_knees"),
    ("bathroom_mirror_seated_knees_together", "bathroom_round_mirror_stool", "bathroom_round_mirror_seated_medium"),
)


def selected_id(prompt, key):
    match = re.search(rf"【cos_{key}:([a-z0-9_]+)】", prompt)
    assert match, f"missing {key}"
    return match.group(1)


def assert_bundle(action, pose_id, scene_id, framing_id):
    assert selected_id(action, "pose") == pose_id
    assert selected_id(action, "scene") == scene_id
    assert selected_id(action, "framing") == framing_id
    assert "【cam:third】" in action
    assert "【cos_composition:" not in action
    assert cos.COS_RANDOM_POSE_CLASSES[pose_id]["prompt"] in action
    assert cos.COS_RANDOM_SCENE_CLASSES[scene_id]["prompt"] in action
    assert cos.COS_FRAMING_CLASSES[framing_id]["prompt"] in action
    assert "握持唯一一部普通手机" not in action
    pose_lights = cos.COS_RANDOM_POSE_CLASSES[pose_id].get("lighting_ids")
    lighting_id = selected_id(action, "lighting")
    assert lighting_id in cos.COS_RANDOM_SCENE_CLASSES[scene_id]["lighting_ids"]
    if pose_lights:
        assert lighting_id in pose_lights
    assert action.count(cos.COS_JSON_LIGHTINGS[lighting_id]["prompt"]) == 1


@pytest.mark.parametrize("pose_id,scene_id,framing_id", BUNDLES)
@pytest.mark.parametrize("request_kind", ["alias", "compact_alias", "id"])
def test_named_bundle_keeps_its_contract_with_exhausted_rotation(
    tmp_path, pose_id, scene_id, framing_id, request_kind,
):
    request = {
        "alias": cos.COS_POSE_REQUEST_ALIASES[pose_id][0],
        "compact_alias": cos.COS_POSE_REQUEST_ALIASES[pose_id][1],
        "id": pose_id,
    }[request_kind]
    action = cos.build_cos_look_action(
        request, force_id="roxy_off_shoulder_sleep_dress", has_refs=True,
        avoid_poses=list(cos.COS_RANDOM_POSE_CLASSES),
        avoid_scenes=list(cos.COS_RANDOM_SCENE_CLASSES),
        avoid_framings=list(cos.COS_FRAMING_CLASSES),
    )
    final = PersonaManager(str(tmp_path)).build_selfie_prompt(
        action, bot_name="", personality="", has_reference_image=True,
        has_external_reference=False,
    )
    assert_bundle(final, pose_id, scene_id, framing_id)
    assert cos.get_cos_look_by_id("roxy_off_shoulder_sleep_dress")["prompt"] in final
    if cos.COS_RANDOM_POSE_CLASSES[pose_id].get("face_out_of_frame") or (
        cos.COS_RANDOM_POSE_CLASSES[pose_id].get("orientation") == "back"
    ):
        assert "本次兼容神态：" not in final
        assert "本次兼容妆造：" not in final


@pytest.mark.parametrize("pose_id,scene_id,framing_id", BUNDLES)
@pytest.mark.parametrize("random_value", [0.0, 1.0], ids=["curated", "atomic"])
def test_bundle_is_randomly_reachable_without_a_named_request(
    monkeypatch, pose_id, scene_id, framing_id, random_value,
):
    monkeypatch.setattr(cos.random, "random", lambda: random_value)
    action = cos.build_cos_look_action(
        force_id="roxy_off_shoulder_sleep_dress", camera="third",
        avoid_poses=set(cos.COS_RANDOM_POSE_CLASSES) - {pose_id},
        avoid_scenes=set(cos.COS_RANDOM_SCENE_CLASSES) - {scene_id},
    )
    assert_bundle(action, pose_id, scene_id, framing_id)
    assert ("【cos_combo:" in action) is (random_value == 0.0)


@pytest.mark.parametrize("index", [3, 4])
def test_pose_light_is_stable_but_explicit_light_still_wins(index):
    pose_id, scene_id, _ = BUNDLES[index]
    assert cos._pick_scene_lighting(scene_id, pose_id)[0] == (
        "window_direct_daylight" if index == 3 else "window_lateral"
    )
    assert cos._pick_scene_lighting(scene_id, pose_id, "红色侧光")[0] == "user"


def test_original_gaming_chair_bundle_keeps_its_warm_light():
    pose_id = "home_gaming_chair_side_sit_crossed_leg_feet_suspended"
    action = cos.build_cos_look_action(pose_id, force_id="roxy_cream", camera="third")
    assert selected_id(action, "pose") == pose_id
    assert selected_id(action, "framing") == "gaming_chair_crossed_leg_feet_suspended"
    assert selected_id(action, "lighting") == "warm_room_diffuse"


def test_mirror_scene_survives_camera_adaptation():
    pose_id, scene_id, framing_id = BUNDLES[-1]
    action = cos.build_cos_look_action(pose_id, force_id="roxy_cream")
    assert_bundle(action, pose_id, scene_id, framing_id)
    assert "圆镜前独立小凳" in action
    assert "同一人物的一处正常倒影" in action
    assert "不同时添加镜外另一具身体" in action
    assert "圆室内环境" not in action


@pytest.mark.parametrize("lighting_ids", [["unknown_light"], ["room_diffuse"]])
def test_catalog_rejects_invalid_or_unreachable_pose_lighting(monkeypatch, lighting_ids):
    pose_id = BUNDLES[3][0]
    monkeypatch.setitem(loader.COS_JSON_POSES, pose_id, {
        **loader.COS_JSON_POSES[pose_id], "lighting_ids": lighting_ids,
    })
    assert any(f"pose {pose_id}:" in issue for issue in loader.validate_json_catalog())
