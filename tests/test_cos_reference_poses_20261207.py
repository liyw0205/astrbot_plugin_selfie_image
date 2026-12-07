"""Keep the two Dec. 7 reference poses paired with their intended views."""

import re

import pytest

from astrbot_plugin_selfie_image.cos import cos_looks as cos
from astrbot_plugin_selfie_image.cos.cos_looks_loader import validate_json_catalog


POSES = (
    ("soft_seat_upright_upward_gaze", "window_wide_sofa_chair", "soft_seat_high_angle_close", "third"),
    ("armchair_crossed_leg_mirror_selfie", "mirror_armchair_selfie_room", "armchair_mirror_selfie_full_body", "selfie"),
)


def selected_id(prompt, key):
    match = re.search(rf"【cos_{key}:([a-z0-9_]+)】", prompt)
    assert match, f"missing {key} in {prompt}"
    return match.group(1)


@pytest.mark.parametrize("pose_id,scene_id,framing_id,camera", POSES)
def test_reference_pose_has_randomly_reachable_scene_and_view(
    pose_id, scene_id, framing_id, camera,
):
    assert validate_json_catalog() == []
    action = cos.build_cos_look_action(
        force_id="roxy_cream",
        camera=camera,
        avoid_poses=set(cos.COS_RANDOM_POSE_CLASSES) - {pose_id},
        avoid_scenes=set(cos.COS_RANDOM_SCENE_CLASSES) - {scene_id},
    )
    assert selected_id(action, "pose") == pose_id
    assert selected_id(action, "scene") == scene_id
    assert selected_id(action, "framing") == framing_id
    assert "【cos_composition:" not in action
    assert cos.COS_RANDOM_POSE_CLASSES[pose_id]["prompt"] in action
    assert cos.COS_RANDOM_SCENE_CLASSES[scene_id]["prompt"] in action
    assert cos.COS_FRAMING_CLASSES[framing_id]["prompt"] in action
    if camera == "selfie":
        assert "握持唯一一部手机" in action
        assert "镜中只出现同一人物的一处倒影" in action
        assert "采用固定或定时自拍" not in action
        assert "握持唯一一部普通手机" not in action.split("本次套装：", 1)[0]


@pytest.mark.parametrize("pose_id,scene_id,framing_id,camera", POSES)
def test_reference_pose_alias_resolves_to_its_catalog_entry(
    pose_id, scene_id, framing_id, camera,
):
    action = cos.build_cos_look_action(
        cos.COS_POSE_REQUEST_ALIASES[pose_id][0],
        force_id="roxy_cream",
        camera=camera,
    )
    assert selected_id(action, "pose") == pose_id
    assert selected_id(action, "scene") == scene_id
    assert selected_id(action, "framing") == framing_id
