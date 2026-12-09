"""Regression checks for the wearable six-category original COS batch."""

import json
import re
from pathlib import Path

import pytest

from astrbot_plugin_selfie_image.cos import cos_looks as cos
from astrbot_plugin_selfie_image.cos.cos_looks_loader import validate_json_catalog
from astrbot_plugin_selfie_image.features.persona import PersonaManager


ROOT = Path(__file__).resolve().parents[1]
BATCH_PREFIX = "_design_20261205_"
CATEGORIES = {
    "nun": "修女",
    "gown": "礼服",
    "apron": "围裙",
    "miko": "巫女",
    "ancient": "古风",
    "qipao": "旗袍",
}
BATCH = [item for item in cos.COS_LOOK_SETS if BATCH_PREFIX in item["id"]]
CROP_CONTRACT = "服装细节服从本次已选动作与取景，只描绘自然入画的部分。"
RETIRED_CLAUSES = (
    "完整呈现整套服装",
    "硬挺装饰固定在衣身上",
    "从锁骨下方向裙摆密集排列",
    "避免普通薄纱仙女裙",
    "。。",
)


@pytest.mark.parametrize("prefix,category", CATEGORIES.items())
def test_each_category_keeps_twenty_registered_ids(prefix, category):
    payload = json.loads(
        (ROOT / "data" / "cos" / "looks" / f"{category}.json").read_text(encoding="utf-8")
    )
    source = [item for item in payload["items"] if BATCH_PREFIX in item["id"]]
    expected = [f"{prefix}_design_20261205_{index:02d}" for index in range(1, 21)]

    assert payload["schema_version"] == 1
    assert [item["id"] for item in source] == expected
    assert all(item["cos_type"] == category for item in source)
    assert {item["id"]: item for item in source} == {
        item["id"]: item for item in BATCH if item["cos_type"] == category
    }
    assert validate_json_catalog() == []


@pytest.mark.parametrize("item", BATCH, ids=lambda item: item["id"])
def test_authored_prompt_keeps_identity_and_respects_selected_crop(item):
    prompt = item["prompt"]

    assert prompt.startswith("以形象图中的成年女性为唯一 COS 主体")
    assert "保留人物身份、五官与自然体态" in prompt
    assert f"换装为「{item['title']}」" in prompt
    assert prompt.count(CROP_CONTRACT) == 1
    assert not any(clause in prompt for clause in RETIRED_CLAUSES)
    assert cos.audit_cos_look_catalog([item]) == []
    assert [match["id"] for match in cos.match_cos_look_sets(item["title"])] == [item["id"]]


def test_new_titles_do_not_reintroduce_large_structural_costumes():
    assert len(BATCH) == 120
    assert len({item["id"] for item in BATCH}) == 120
    assert len({item["title"] for item in BATCH}) == 120
    structural_title = re.compile(
        r"胸甲|裙甲|腰甲|肩甲|背甲|外骨架|骨架|肩框|雕塑|百层|双塔|巨结|钟形|开屏|反弹琵琶"
    )
    assert not [(item["id"], item["title"]) for item in BATCH if structural_title.search(item["title"])]


@pytest.mark.parametrize("appearance", ["auto", "anime"])
def test_batch_negative_normalization_stays_single_and_medium_aware(appearance):
    shared = (
        cos._COS_ANIME_NEGATIVE_PROMPT
        if appearance == "anime"
        else cos._COS_AUTO_REFERENCE_NEGATIVE_PROMPT
    )
    for item in BATCH:
        prompt = cos.normalize_cos_prompt_negatives(
            item["prompt"], appearance, preserve_reference_medium=True,
        )
        assert prompt.count(shared) == 1
        assert cos.normalize_cos_prompt_negatives(
            prompt, appearance, preserve_reference_medium=True,
        ) == prompt
        assert CROP_CONTRACT in prompt


def test_fish_theme_is_local_embroidery_not_whole_body_scale_layers():
    item = cos.get_cos_look_by_id("qipao_design_20261205_13")
    prompt = item["prompt"]

    assert "鱼鳞纹用细银线平绣表现" in prompt
    assert "右腰侧一条窄带" in prompt
    assert "胸口、背部和大部分裙身素净" in prompt
    assert "不铺满衣身或叠加实体鳞片" in prompt
    assert all(term in prompt for term in ("立领", "右斜襟", "盘扣", "省缝"))


@pytest.mark.parametrize("item", [item for item in BATCH if item["cos_type"] == "围裙"], ids=lambda item: item["id"])
def test_aprons_have_complete_base_outfits_and_real_fastening(item):
    assert "内搭" in item["prompt"]
    assert any(term in item["prompt"] for term in ("腰带", "腰后", "后腰"))
    assert any(term in item["prompt"] for term in ("短裙", "底裙", "连衣裙"))


@pytest.mark.parametrize("look_id", ["apron_design_20261205_03", "apron_design_20261205_17"])
def test_waist_aprons_do_not_request_bib_or_shoulder_straps(look_id):
    prompt = cos.get_cos_look_by_id(look_id)["prompt"]

    assert "半围裙" in prompt
    assert "只有" in prompt
    assert "不加胸片或肩带" in prompt or "不增加胸片、翻领或肩带" in prompt


def test_miko_name_matches_actual_hakama_and_ancient_name_does_not_force_action():
    miko = cos.get_cos_look_by_id("miko_design_20261205_13")
    ancient = cos.get_cos_look_by_id("ancient_design_20261205_02")

    assert "绯袴" in miko["title"]
    assert "深绯宽腿长袴" in miko["prompt"]
    assert "琵琶" not in ancient["title"] + ancient["prompt"]
    assert "不加腰后硬披或指定旋转动作" in ancient["prompt"]


@pytest.mark.parametrize("prefix", CATEGORIES)
@pytest.mark.parametrize("camera", ["third", "first", "selfie"])
@pytest.mark.parametrize("appearance", ["auto", "anime"])
def test_each_series_reaches_final_prompt_without_overriding_closeup(
    tmp_path, prefix, camera, appearance,
):
    look_id = f"{prefix}_design_20261205_01"
    item = cos.get_cos_look_by_id(look_id)
    action = cos.build_cos_look_action(
        "摄影棚 自然站姿 头肩近景", force_id=look_id, camera=camera,
        has_refs=True, appearance_type=appearance,
    )
    persona = PersonaManager(str(tmp_path))
    persona.set_appearance_type(appearance)
    final = persona.build_selfie_prompt(
        action, bot_name="", personality="", has_reference_image=True,
        has_external_reference=True, extra_reference_count=1,
    )

    assert f"【cos:{look_id}】" in final
    assert f"【cam:{camera}】" in final
    assert item["title"] in final
    assert final.count(CROP_CONTRACT) == 1
    assert "头肩近景" in final
    assert "用户提供的引用图片作为本次主角身份来源" in final
    assert not any(clause in final for clause in RETIRED_CLAUSES)


def test_fish_qipao_keeps_explicit_pool_closeup_without_full_outfit_demand():
    action = cos.build_cos_look_action(
        "蓝池胸口水位漂浮", force_id="qipao_design_20261205_13", camera="third",
    )

    assert "【cos_pose:blue_pool_upper_body_float_ancient_style_close_portrait】" in action
    assert "【cos_framing:blue_pool_chest_waterline_close】" in action
    assert "水面没过胸口" in action
    assert "完整呈现整套服装" not in action
    assert "鱼鳞纹用细银线平绣表现" in action
    assert CROP_CONTRACT in action
