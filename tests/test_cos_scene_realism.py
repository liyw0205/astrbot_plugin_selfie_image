"""Keep optional COS scene details compatible with explicit user staging."""

import pytest

from astrbot_plugin_selfie_image.cos import cos_looks as cos
from astrbot_plugin_selfie_image.cos.cos_looks_loader import (
    COS_JSON_SCENES,
    validate_json_catalog,
)
from astrbot_plugin_selfie_image.features.persona import PersonaManager


FOLLOWUP_SCENE_IDS = (
    "old_town_lane",
    "library_wood",
    "museum_hall",
    "festival_lantern",
    "stone_staircase",
    "greenhouse",
    "snowy_courtyard",
    "tea_room_window",
    "japanese_veranda",
    "japanese_ink_room",
    "old_city_rooftop",
    "costume_atelier",
    "shrine_interior",
    "theater_dressing_room",
)


@pytest.mark.parametrize("scene_id", FOLLOWUP_SCENE_IDS)
@pytest.mark.parametrize("camera", ["third", "first", "selfie"])
@pytest.mark.parametrize("omit_details", [False, True])
def test_followup_details_reach_final_prompt_once_and_obey_user_staging(
    tmp_path, scene_id, camera, omit_details,
):
    scene = COS_JSON_SCENES[scene_id]
    assert isinstance(scene.get("detail_prompt"), str)
    assert scene["detail_prompt"].strip()

    request = scene["aliases"][0] + ("，不要杂物" if omit_details else "")
    action = cos.build_cos_look_action(request, force_id="roxy_cream", camera=camera)
    final = PersonaManager(str(tmp_path)).build_selfie_prompt(
        action, bot_name="", personality="", has_reference_image=False,
        has_external_reference=False,
    )

    assert f"【cos_scene:{scene_id}】" in final
    assert final.count(scene["prompt"]) == 1
    assert final.count(scene["detail_prompt"]) == int(not omit_details)
    assert final.count("场景可选现场细节：") == int(not omit_details)


@pytest.mark.parametrize("value", [None, [], {}, 1])
def test_scene_detail_prompt_rejects_non_string_values(monkeypatch, value):
    monkeypatch.setitem(COS_JSON_SCENES["garden_walkway"], "detail_prompt", value)

    assert "scene garden_walkway: detail_prompt must be a string" in validate_json_catalog()


@pytest.mark.parametrize(
    "user_text,omitted",
    [
        ("纯色背景", True),
        ("背景保持纯色", True),
        ("背景留白", True),
        ("背景空无一物", True),
        ("极简背景", True),
        ("不要杂物", True),
        ("不加背景道具", True),
        ("咖啡馆桌面不要杯子", True),
        ("背景不要书", True),
        ("背景不要纯色", False),
        ("不要杯子放在桌上", True),
        ("背景不要出现可读文字", False),
        ("干净整洁的客厅", False),
        ("不要空背景", False),
        ("不要弄成空背景", False),
        ("不喜欢纯色背景", False),
        ("不要手机遮脸", False),
    ],
)
def test_explicit_background_constraints_only_suppress_optional_details(user_text, omitted):
    assert cos._requests_omit_cos_scene_details(user_text) is omitted


@pytest.mark.parametrize(
    "user_text,scene_id,include_details",
    [
        ("庭院小径", "garden_walkway", True),
        ("庭院小径，背景留白", "garden_walkway", False),
        ("庭院小径，不要空背景", "garden_walkway", True),
        ("客厅地毯，干净整洁", "living_room_rug", True),
        ("客厅地毯，背景不要杂物", "living_room_rug", False),
        ("咖啡馆，桌面不要杯子", "cafe_corner", False),
        ("咖啡馆，不出现可读文字", "cafe_corner", True),
        ("咖啡馆，不要手机遮脸", "cafe_corner", True),
    ],
)
def test_variation_keeps_scene_skeleton_and_obeys_optional_detail_request(
    user_text, scene_id, include_details,
):
    variation = cos.pick_cos_variation("roxy_cream", extra_request=user_text, camera="third")
    scene = COS_JSON_SCENES[scene_id]

    assert variation["scene_id"] == scene_id
    assert scene["prompt"] in variation["prompt"]
    if include_details:
        assert scene["detail_prompt"] in variation["prompt"]
    else:
        assert scene["detail_prompt"] not in variation["prompt"]


def test_custom_scene_does_not_receive_random_scene_details():
    variation = cos.pick_cos_variation("roxy_cream", extra_request="场景：红色摄影幕布")

    assert variation["scene_id"] == "user"
    assert "场景可选现场细节：" not in variation["prompt"]


def test_negative_normalization_preserves_scene_specific_signage_constraints():
    scene_prompt = "安静的古街巷口，不出现招牌文字或路人。"

    normalized = cos.normalize_cos_prompt_negatives(scene_prompt)

    assert scene_prompt in normalized


def test_random_scene_details_reach_the_final_cos_prompt_once(tmp_path):
    scene = COS_JSON_SCENES["garden_walkway"]
    action = cos.build_cos_look_action(
        "庭院小径", force_id="roxy_cream", camera="third",
    )

    assert action.count(scene["detail_prompt"]) == 1
    assert "场景中已指定的结构、材质与现场细节在原有取景范围内自然可辨" in action
    assert "只保留与姿势有关的墙面" not in action

    final = PersonaManager(str(tmp_path)).build_selfie_prompt(
        action, bot_name="", personality="", has_reference_image=False,
        has_external_reference=False,
    )
    assert final.count(scene["detail_prompt"]) == 1
