"""Keep the three reference poses reachable with their intended camera crops."""

import re

import pytest

from astrbot_plugin_selfie_image.cos import cos_looks as cos
from astrbot_plugin_selfie_image.cos.cos_looks_loader import validate_json_catalog
from astrbot_plugin_selfie_image.features.persona import PersonaManager


POSE_VIEWS = (
    ("rear_oblique_bent_arms_head_level", "rear_oblique_low_long_portrait", 3),
    ("front_arms_raised_arch", "front_raised_arms_asymmetric_low_close", 3),
    ("standing_high_knee_forward_palm", "low_oblique_high_knee_palm_landscape_crop", 2),
)
SCENE_PATHS = tuple(
    (pose_id, scene_id, framing_id)
    for pose_id, framing_id, _ in POSE_VIEWS
    for scene_id, scene in cos.COS_RANDOM_SCENE_CLASSES.items()
    if pose_id in scene["pose_ids"]
)
NAMED_REQUESTS = tuple(
    (pose_id, framing_id, request)
    for pose_id, framing_id, _ in POSE_VIEWS
    for request in dict.fromkeys((*cos.COS_POSE_REQUEST_ALIASES[pose_id], pose_id))
)


def selected_id(prompt, key):
    match = re.search(rf"【cos_{key}:([a-z0-9_]+)】", prompt)
    assert match, f"missing {key} in {prompt}"
    return match.group(1)


def assert_pose_view(action, pose_id, framing_id):
    assert selected_id(action, "pose") == pose_id
    assert selected_id(action, "framing") == framing_id
    assert action.count(cos.COS_RANDOM_POSE_CLASSES[pose_id]["prompt"]) == 1
    assert action.count(cos.COS_FRAMING_CLASSES[framing_id]["prompt"]) == 1
    assert "【cos_composition:" not in action
    assert "附加构图强化：" not in action
    assert "握持唯一一部普通手机" not in action


def test_reference_catalog_has_paired_scene_and_camera_paths():
    assert validate_json_catalog() == []
    for pose_id, expected_scenes in (
        (POSE_VIEWS[0][0], {"photo_studio", "costume_atelier", "living_room_rug"}),
        (POSE_VIEWS[2][0], {"pose_reference_room", "photo_studio", "costume_atelier"}),
    ):
        pose = cos.COS_RANDOM_POSE_CLASSES[pose_id]
        assert set(pose["scene_ids"]) == expected_scenes
        assert {scene_id for pid, scene_id, _ in SCENE_PATHS if pid == pose_id} == expected_scenes
        framing = cos.COS_FRAMING_CLASSES[pose["framing_ids"][0]]
        assert set(framing["scene_ids"]) == expected_scenes
        assert framing["random_camera_ids"] == pose["random_camera_ids"] == ["third"]


@pytest.mark.parametrize("pose_id,framing_id,pose_request", NAMED_REQUESTS)
def test_named_reference_survives_rotation_and_final_prompt(tmp_path, pose_id, framing_id, pose_request):
    action = cos.build_cos_look_action(
        pose_request, force_id="roxy_cream", camera="third", has_refs=True,
        avoid_poses=set(cos.COS_RANDOM_POSE_CLASSES),
        avoid_scenes=set(cos.COS_RANDOM_SCENE_CLASSES),
        avoid_framings=set(cos.COS_FRAMING_CLASSES),
    )
    assert_pose_view(action, pose_id, framing_id)
    final = PersonaManager(str(tmp_path)).build_selfie_prompt(
        action, bot_name="", personality="", has_reference_image=True,
        has_external_reference=False,
    )
    assert_pose_view(final, pose_id, framing_id)
    pose = cos.COS_RANDOM_POSE_CLASSES[pose_id]
    if pose.get("orientation") == "back" or pose.get("face_out_of_frame"):
        assert "本次兼容神态：" not in final
        assert "本次兼容妆造：" not in final
    assert "除非用户要求遮脸，否则主角面部清晰自然" not in final


@pytest.mark.parametrize("pose_id,scene_id,framing_id", SCENE_PATHS)
@pytest.mark.parametrize("random_value", [0.0, 1.0], ids=["curated_fallback", "atomic"])
def test_reference_is_randomly_reachable_in_every_compatible_scene(
    monkeypatch, pose_id, scene_id, framing_id, random_value,
):
    monkeypatch.setattr(cos.random, "random", lambda: random_value)
    action = cos.build_cos_look_action(
        force_id="roxy_cream", camera="third",
        avoid_poses=set(cos.COS_RANDOM_POSE_CLASSES) - {pose_id},
        avoid_scenes=set(cos.COS_RANDOM_SCENE_CLASSES) - {scene_id},
    )
    assert_pose_view(action, pose_id, framing_id)
    assert selected_id(action, "scene") == scene_id
    assert "【cos_combo:" not in action


def test_reference_weights_reach_the_picker_without_hidden_penalties(monkeypatch):
    captured = {}

    def capture(population, *, weights, k):
        captured.update(zip(population, weights))
        assert k == 1
        return [population[0]]

    monkeypatch.setattr(cos.random, "choices", capture)
    cos._pick_cos_pose(pose_id for pose_id, _, _ in POSE_VIEWS)
    assert captured == {pose_id: weight for pose_id, _, weight in POSE_VIEWS}
    assert cos._cos_pose_selection_weight(POSE_VIEWS[0][0]) == cos._cos_pose_selection_weight("front_raised_arm")
    assert cos._cos_pose_selection_weight(POSE_VIEWS[2][0]) == cos._cos_pose_selection_weight("standing_support_other_knee_up_foot_down")


@pytest.mark.parametrize("camera", ["third", "first", "selfie"])
def test_asymmetric_arms_keep_camera_compatibility_and_both_hands(camera):
    pose_id, framing_id, _ = POSE_VIEWS[1]
    action = cos.build_cos_look_action(
        "摄影棚 非对称抬臂轻仰", force_id="roxy_cream", camera=camera,
    )
    assert_pose_view(action, pose_id, framing_id)
    assert "一低一高的非对称轮廓" in action
    assert "高举侧手或部分前臂可以自然越过上缘" in action
    if camera == "selfie":
        assert "采用固定或定时自拍" in action


def test_reference_details_do_not_replace_hair_or_old_knee_actions():
    rear = cos.COS_RANDOM_POSE_CLASSES[POSE_VIEWS[0][0]]["prompt"]
    assert "两条前臂收回头部附近" in rear
    assert "现有头发按原发型自然垂落" in rear
    knee = cos.COS_RANDOM_POSE_CLASSES[POSE_VIEWS[2][0]]["prompt"]
    assert "同一小腿从膝部向斜下方折回" in knee
    assert "手掌立起并偏向镜头" in knee
    assert "另一只手在胸肩侧较靠后的地方轻抬" in knee
    for pose_id in ("standing_support_leg_other_knee_high_bent", "standing_support_other_knee_up_foot_down"):
        assert cos._requested_cos_pose(cos.COS_POSE_REQUEST_ALIASES[pose_id][0]) == pose_id
        assert cos.COS_RANDOM_POSE_CLASSES[pose_id]["random_weight"] == 2
        assert "手掌立起并偏向镜头" not in cos.COS_RANDOM_POSE_CLASSES[pose_id]["prompt"]


@pytest.mark.parametrize("pose_id,framing_id", [(pose_id, framing_id) for pose_id, framing_id, _ in POSE_VIEWS])
def test_explicit_camera_crop_still_overrides_the_dedicated_view(pose_id, framing_id):
    action = cos.build_cos_look_action(
        f"{pose_id} 低机位近景", force_id="roxy_cream", camera="third",
    )
    assert selected_id(action, "pose") == pose_id
    assert selected_id(action, "framing") == "user"
    assert cos.COS_FRAMING_CLASSES[framing_id]["prompt"] not in action


@pytest.mark.parametrize("ratio", ["横屏16:9", "竖屏9:16"])
def test_high_knee_keeps_the_requested_ratio_and_face_crop(ratio):
    pose_id = POSE_VIEWS[2][0]
    action = cos.build_cos_look_action(
        f"{pose_id} {ratio}", force_id="roxy_cream", camera="third",
    )
    assert selected_id(action, "pose") == pose_id
    assert selected_id(action, "framing") == "user"
    assert ratio in action
    assert "头脸按近景取景位于画外" in action
    assert "本次兼容神态：" not in action
    assert "本次兼容妆造：" not in action
