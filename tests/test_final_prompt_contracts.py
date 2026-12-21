"""Regression checks on the assembled prompts without calling an image model."""

import asyncio
import json
import random
import re
from collections import Counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from astrbot_plugin_selfie_image.cos.cos_looks import (
    COS_FRAMING_CLASSES,
    COS_RANDOM_POSE_CLASSES,
    build_cos_look_action,
    finalize_cos_prompt_for_request,
    get_cos_look_by_id,
    looks_like_cos_prompt,
)
from astrbot_plugin_selfie_image.cos.leg_focus import (
    LEGFOCUS_HOSIERY_STYLES,
    LEGFOCUS_HOSIERY_RULE,
    LEGFOCUS_OUTFIT_POOL,
    LEGFOCUS_POOL_REFERENCE_PROMPTS,
    LEGFOCUS_ANATOMY_RULE,
    LEGFOCUS_APPEARANCE_PROMPTS,
    LEGFOCUS_FRAMING,
    LEGFOCUS_CAMERA_FRAMINGS,
    LEGFOCUS_REFERENCE_RULES,
    LEGFOCUS_SCENE_RULE,
    LEGFOCUS_SCENE_BY_ID,
    compatible_leg_compositions,
    has_leg_focus_contract,
    LEGFOCUS_VIEW_BY_ID,
    LEGFOCUS_POSE_BY_ID,
    LegFocusDataError,
    build_leg_focus_action,
)
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts.prompt_templates import (
    COS_HAIR_OVERRIDE_CONTRACT_EN,
    COS_HAIR_OVERRIDE_CONTRACT_ZH,
    build_selfie_builtin_prompt,
    extract_generated_action_contract,
    extract_user_prompt,
    resolve_appearance_type,
)
from astrbot_plugin_selfie_image.prompts.command_parser import extract_prompt_aspect_ratio, parse_prompt_options
from astrbot_plugin_selfie_image.prompts.selfie_actions import (
    build_group_selfie_action,
    build_selfie_look_action,
    build_third_person_look_action,
)


def plugin_for_prompts(tmp_path, english=False):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.persona = PersonaManager(tmp_path)
    plugin.config = SimpleNamespace(image_max_batch_count=10)
    plugin._ensure_daily_selfie_schedule = AsyncMock()
    plugin._persona_identity_reference = lambda **_kw: ImageReference(data=b"identity", mime_type="image/png")
    plugin._prompt_en_needed = lambda *_a, **_kw: english
    # Exercise the supported translation-failure fallback without a network LLM.
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": False}))
    return plugin


@pytest.mark.parametrize("english", [False, True])
@pytest.mark.parametrize("appearance", ["auto", "real", "anime"])
@pytest.mark.parametrize("with_identity", [False, True])
def test_group_companion_conversion_survives_final_prompt_building(tmp_path, english, appearance, with_identity):
    plugin = plugin_for_prompts(tmp_path, english)
    plugin.persona.set_appearance_type(appearance)
    if not with_identity:
        plugin._persona_identity_reference = lambda **_kw: None
    companions = [ImageReference(data=b"non-human-companion", mime_type="image/png")]
    action = build_group_selfie_action(
        "与引用的玩偶合影", has_refs=True, appearance_type=appearance,
        has_identity_reference=with_identity,
    )

    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, action, companions, cos_selection=plugin._select_group_references(companions),
    ))

    assert [ref.data for ref in refs] == ([b"identity"] if with_identity else []) + [b"non-human-companion"]
    assert "合影对象转换：" in prompt
    assert "各拟人为独立成年女性" in prompt
    assert "性别仅由用户本次明确要求覆盖" in prompt
    assert "真人同伴沿用本人身份、性别" in prompt
    assert "不改变 AI 主角" in prompt
    assert "背景、服装或道具参考按指定用途使用" in prompt
    assert "拟人或指定性别转换先执行" in prompt
    assert prompt.count("合影对象转换：") == 1
    for old_rule in ("有明确性别线索则按对应性别", "参考图或文字已明确性别则按该性别", "无明确性别时默认成年女性"):
        assert old_rule not in prompt


@pytest.mark.parametrize("language", ["zh", "en"])
def test_group_builtin_restores_conversion_when_translated_contract_omits_it(language):
    prompt = build_selfie_builtin_prompt(
        "合影 【shot:group_portrait】", language=language,
        has_reference_image=True, extra_reference_count=1,
        action_content="Follow the selected group scene with an independent companion.",
    )
    if language == "en":
        assert "each become an independent adult woman" in prompt
        assert "only an explicit gender request in the user's current instruction" in prompt
        assert "keep the main subject" in prompt
        assert "Apply companion humanization or requested gender conversion first" in prompt
    else:
        assert "各拟人为独立成年女性" in prompt
        assert "性别仅由用户本次明确要求覆盖" in prompt


def test_group_reference_description_keeps_nonhuman_design_cues_and_conversion_priority():
    plugin = object.__new__(SelfieImagePlugin)
    plugin.config = SimpleNamespace(image_ocr_model="")
    plugin._call_text_llm = AsyncMock(return_value="参考图二：蓝色玩偶，银色纹样；人体身材未知")
    prompt = build_selfie_builtin_prompt("合影", has_reference_image=True, extra_reference_count=1)

    description, meta = asyncio.run(plugin._describe_reference_images_for_generation(
        object(), [b"identity", b"toy"], prompt_contract=prompt,
    ))

    instruction = plugin._call_text_llm.call_args.args[1]
    assert "待拟人对象须逐一标明" in instruction
    assert "不因非人而略过" in instruction
    assert "不覆盖合同中的成年女性默认" in instruction
    assert "按图号逐人记录" in instruction
    assert "不混用人物特征" in instruction
    assert "未展示或被遮挡的部分保持未知" in instruction
    assert "各图特征标明归属" in instruction
    assert "蓝色玩偶" in description
    assert meta["scope"] == "contract_identity"


@pytest.mark.parametrize("english", [False, True])
def test_cycling_selfie_command_reaches_final_prompt_without_schedule_or_pose_conflicts(tmp_path, english):
    from astrbot_plugin_selfie_image.features.daily_schedule import DailySchedule, ScheduleEvent
    from astrbot_plugin_selfie_image.features.persona import daily_schedule_date_key
    from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

    plugin = plugin_for_prompts(tmp_path, english)
    plugin.config = AICatConfig.from_dict({})
    plugin.presets = ImagePresetManager(tmp_path)
    plugin.persona.set_appearance_type("anime")
    schedule = DailySchedule(
        date=daily_schedule_date_key(), route_id="regression", theme="室内读书休息",
        mood="放松", seed="regression",
        events=[ScheduleEvent(
            id="all-day", start="00:00", end="23:59", title="卧室阅读", scene="卧室沙发",
            action="捧书低头坐着", status="刚换好睡衣准备休息", outfit_ref="main",
        )],
        outfits={"main": "宽松条纹睡衣"},
    )
    plugin.persona._persist_daily_selfie_profile(plugin.persona._profile_from_timeline(schedule))
    plugin.persona.current_wardrobe_item = lambda: SimpleNamespace(id="old", name="条纹睡衣")
    plugin.persona.current_wardrobe_reference = lambda: ImageReference(data=b"old-wardrobe", mime_type="image/png")
    plugin._period_scene_light_pools = lambda _kind: (["卧室沙发"], ["暖黄台灯"])
    plugin._quota_error_message = lambda *_a: ""
    plugin._rate_limit_error_message = lambda *_a: ""
    plugin._event_reference_images = AsyncMock(return_value=[])
    plugin._build_contextual_progress_text = AsyncMock(return_value="progress")
    plugin._record_bot_text_context = lambda *_a: None
    plugin._image_batch_queue_expected = lambda *_a: False
    captured = {}
    plugin.start_command_image_task = lambda *_a, **kw: captured.update(kw["summary"]) or "task"
    query = "穿贴身运动衣背对镜头骑车，略微回头，竖屏实拍"
    event = SimpleNamespace(message_str=f"/自拍 {query}", plain_result=lambda text: text)

    async def invoke():
        return [item async for item in plugin.cmd_selfie(event)]

    asyncio.run(invoke())
    action = captured["original_prompt"]
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert captured["aspect_ratio"] == "9:16"
    assert selected_contract_id(action, "shot") == "activity"
    assert "机位方向按用户要求" in action
    assert "画外固定机位活动自拍" in action
    assert query in prompt
    assert refs
    assert [ref.data for ref in refs] == [b"identity"]
    assert [ref.data for ref in plugin._selfie_reference_images(action, [])] == [b"identity"]
    assert "用户指定穿搭" in prompt
    assert "写实真人照片" in prompt
    assert plugin.persona.analyze_selfie_intent(action).change_clothes
    for conflict in (
        "宽松条纹睡衣", "室内读书休息", "卧室阅读", "卧室沙发", "捧书低头坐着",
        "刚换好睡衣准备休息", "暖黄台灯", "不回头", "不回眸", "纯背面", "头部顺着",
        "整理发丝", "整理袖口", "搭在腿上", "今日穿搭", "2D 柔光京阿尼", "动漫自拍画面",
    ):
        assert conflict not in prompt


def test_activity_camera_contract_suppresses_schedule_staging_but_keeps_outfit_and_mood(tmp_path):
    from astrbot_plugin_selfie_image.features.daily_schedule import DailySchedule, ScheduleEvent
    from astrbot_plugin_selfie_image.features.persona import daily_schedule_date_key

    persona = PersonaManager(tmp_path)
    schedule = DailySchedule(
        date=daily_schedule_date_key(), route_id="action-camera", theme="日程主题不应入图",
        mood="心情线索保留", seed="action-camera",
        events=[ScheduleEvent(
            id="all-day", start="00:00", end="23:59", title="日程事件不应入图",
            scene="日程场景不应入图", action="日程动作不应入图", status="日程状态不应入图",
            outfit_ref="main",
        )],
        outfits={"main": "今日穿搭保留"},
    )
    persona._persist_daily_selfie_profile(persona._profile_from_timeline(schedule))
    action = build_selfie_look_action(
        "在舞蹈室坐地压腿拉伸",
        preferred_scene="日程场景不应入图",
        preferred_gesture="日程动作不应入图",
    )
    prompt = persona.build_selfie_prompt(action, "小助", "自然", False, 0)

    assert "【shot:activity】" in prompt
    assert "今日穿搭保留" in prompt
    assert "心情线索保留" in prompt
    for conflict in (
        "日程主题不应入图", "日程事件不应入图", "日程场景不应入图",
        "日程动作不应入图", "日程状态不应入图",
    ):
        assert conflict not in prompt


def selected_contract_id(prompt, key):
    return re.search(rf"【{key}:([a-z_]+)】", prompt).group(1)


@pytest.mark.parametrize("builder", [build_selfie_look_action, build_third_person_look_action])
@pytest.mark.parametrize("activity", [
    "骑车", "骑自行车", "骑单车", "跑步", "游泳", "滑雪", "练瑜伽",
    "舞蹈室拉伸", "坐着压腿拉伸", "练舞",
])
def test_explicit_activities_do_not_receive_indoor_staging(builder, activity):
    action = builder(
        f"{activity}，竖屏实拍",
        scene_light_provider=lambda _kind: (["卧室沙发"], ["暖黄台灯"]),
    )
    assert "【shot:activity】" in action
    assert activity in action
    assert "卧室沙发" not in action
    assert "暖黄台灯" not in action
    assert "小动作：" not in action
    assert "动作瞬间：" not in action
    assert "手臂自然伸向镜头" not in action


@pytest.mark.parametrize("query,shot", [
    ("背对镜头，不要回头", "back_view"),
    ("背对镜头，不要略微回头", "back_view"),
    ("背面侧身，不回头", "back_three_quarter"),
    ("背对镜头，略微回头", "back_lookback"),
    ("背后三分之四，轻轻回望", "back_lookback"),
])
def test_user_head_turn_is_independent_of_body_orientation(query, shot):
    action = build_selfie_look_action(query)
    assert selected_contract_id(action, "shot") == shot
    if shot == "back_lookback":
        assert "不回头" not in action


@pytest.mark.parametrize("text,expected", [
    ("骑车", True), ("骑行服", False), ("穿贴身运动衣", False),
    ("不要骑车", False), ("不要再去骑车", False), ("不骑车，改为跑步", True),
    ("舞蹈室拉伸", True), ("坐着压腿拉伸", True), ("练舞", True),
    ("不要做拉伸", False), ("不要压腿", False), ("拉伸面料", False),
])
def test_activity_detection_distinguishes_actions_from_clothing_and_negations(text, expected):
    from astrbot_plugin_selfie_image.features.persona import (
        extra_overrides_context,
        has_explicit_activity_request,
    )

    assert has_explicit_activity_request(text) is expected
    assert extra_overrides_context(text) is expected


@pytest.mark.parametrize("text", [
    "拍一张你办公的照片",
    "拍张工作照",
    "在办公室里工作时拍一张",
    "坐在工位前敲键盘",
    "在电脑前处理邮件",
    "公司加班中",
    "去写字楼参加会议",
    "在家远程办公",
    "居家远程工作",
    "值班时拍一张工作照",
    "在咖啡馆工作",
    "working from home",
    "a selfie at the office",
    "working at a cafe",
    "a work selfie at my desk",
])
def test_workplace_language_is_recognized_as_explicit_context(text):
    from astrbot_plugin_selfie_image.features.persona import (
        extra_overrides_context,
        has_explicit_activity_request,
        has_explicit_work_request,
    )

    assert has_explicit_work_request(text)
    assert has_explicit_activity_request(text)
    assert extra_overrides_context(text)


@pytest.mark.parametrize("text", [
    "不要在办公室拍照",
    "不办公，改成卧室自拍",
    "不在公司工作，只拍日常生活照",
    "不想办公，改成卧室自拍",
    "不要工作服，拍日常照",
    "上班穿搭展示",
    "办公用品参考图",
    "do not work in an office",
])
def test_workplace_language_detection_respects_negation_and_clothing(text):
    from astrbot_plugin_selfie_image.features.persona import (
        extra_overrides_context,
        has_explicit_work_request,
    )

    assert not has_explicit_work_request(text)
    if "办公室" in text:
        assert not extra_overrides_context(text)


@pytest.mark.parametrize(("text", "expected_scene"), [
    ("拍一张你办公的照片", "办公室工位"),
    ("在家远程办公", "居家书桌工位"),
    ("在咖啡馆工作", ""),
    ("working at a cafe", ""),
])
def test_work_scene_hints_follow_explicit_location_not_daily_event(text, expected_scene):
    action = build_selfie_look_action(
        text,
        preferred_scene="咖啡馆靠窗座位",
        preferred_gesture="在咖啡馆里喝咖啡并查看邮件",
    )

    if expected_scene:
        assert f"场景倾向：{expected_scene}" in action
    else:
        assert "场景倾向：" not in action
    assert "咖啡馆靠窗座位" not in action
    assert "在咖啡馆里喝咖啡并查看邮件" not in action
    assert "【shot:activity】" in action


@pytest.mark.parametrize("text,expected", [
    ("穿贴身运动衣", True), ("换成修身连体服", True), ("穿蓝色瑜伽服", True),
    ("穿过马路", False), ("背对镜头骑车", False), ("按今天的穿搭骑车", False),
])
def test_clothing_instructions_are_distinct_from_activity_and_daily_outfit_requests(text, expected):
    from astrbot_plugin_selfie_image.features.persona import extra_overrides_outfit

    assert extra_overrides_outfit(text) is expected


def realism_action(mode, medium, request=""):
    if mode == "legs":
        return build_leg_focus_action(request, force_pose="kneeling_sit_back")
    if mode == "cos":
        return build_cos_look_action(
            request, appearance_type=medium, force_id="roxy_cream", camera="third",
        )
    if mode == "group":
        return build_group_selfie_action(
            request, appearance_type=medium, has_identity_reference=True,
        )
    builder = build_third_person_look_action if mode == "third" else build_selfie_look_action
    return builder(
        ("漏腰 " if mode == "waist" else "") + request,
        appearance_type=medium,
        scene_light_provider=lambda _kind: (["书桌旁"], ["暖台灯"]),
    )


def expected_rendered_action_contract(action, appearance_type="auto", *, has_refs=True):
    if looks_like_cos_prompt(action):
        action = finalize_cos_prompt_for_request(
            action,
            appearance_type=appearance_type,
            has_refs=has_refs,
        )
    return extract_generated_action_contract(action)


@pytest.mark.parametrize("mode", ["selfie", "third", "waist", "group", "cos", "legs"])
@pytest.mark.parametrize("medium", ["auto", "real", "anime"])
@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("user_text", ["", "沿用参考图的场景与光线"])
def test_shared_realism_rules_reach_all_final_requests_once(
    tmp_path, mode, medium, english, translation_applied, user_text,
):
    plugin = plugin_for_prompts(tmp_path, english)
    plugin.persona.set_appearance_type(medium)
    plugin._translate_prompt_to_english = AsyncMock(
        side_effect=lambda text, **_kw: (text, {"applied": translation_applied})
    )
    action = realism_action(mode, medium, user_text)
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert len(refs) == 1
    use_english = english and (not user_text or translation_applied)
    detail = "local skin-tone variation" if use_english else "局部肤色差异"
    reference = "Do not automatically copy its room" if use_english else "不自动沿用其中的房间"
    assert prompt.count(detail) == int(medium != "anime")
    assert prompt.count(reference) == int(medium != "anime")
    for rule in (
        ("The face follows the selected pose" if use_english else "面部服从本次姿势"),
        ("existing hair strands" if use_english else "已有发束与材质"),
        ("subject's shadowed areas" if use_english else "人物暗面与原环境"),
    ):
        assert prompt.count(rule) == int(medium == "real")
    if medium == "auto":
        assert ("only when the primary identity reference" if use_english else "仅在主形象参考图") in prompt
        assert "真实皮肤，" not in prompt
    if medium != "anime":
        assert ("an explicitly requested photographic style takes priority" if use_english else "用户明确指定的摄影风格优先") in prompt
        assert ("follow an explicit request to reuse its scene" if use_english else "用户明确要求沿用参考图的场景") in prompt
    contract = expected_rendered_action_contract(
        action,
        resolve_appearance_type(medium, user_text),
        has_refs=bool(refs),
    )
    assert prompt.count(contract) == 1


@pytest.mark.parametrize("mode", ["selfie", "group", "cos", "legs"])
@pytest.mark.parametrize("user_text", ["更真实一点", "像真人一样"])
@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
def test_per_request_realism_override_survives_final_assembly(
    tmp_path, mode, user_text, english, translation_applied,
):
    plugin = plugin_for_prompts(tmp_path, english)
    plugin.persona.set_appearance_type("anime")
    plugin._translate_prompt_to_english = AsyncMock(
        side_effect=lambda text, **_kw: (text, {"applied": translation_applied})
    )
    action = realism_action(mode, resolve_appearance_type("anime", user_text), user_text)
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert ("local skin-tone variation" if english and translation_applied else "局部肤色差异") in prompt
    assert ("The face follows the selected pose" if english and translation_applied else "面部服从本次姿势") in prompt
    assert "最终画面统一为 2D" not in prompt
    assert "Final visual medium: a cohesive 2D" not in prompt


@pytest.mark.parametrize("mode", ["selfie", "group", "cos", "legs"])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_builtin_realism_rules_do_not_require_an_identity_reference(mode, language):
    action = realism_action(mode, "real")
    prompt = build_selfie_builtin_prompt(action, language=language, appearance_type="real")
    assert ("local skin-tone variation" if language == "en" else "局部肤色差异") in prompt
    assert ("Do not automatically copy its room" if language == "en" else "不自动沿用其中的房间") not in prompt


@pytest.mark.parametrize("mode", ["selfie", "group", "cos", "legs"])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_rebuilding_builtin_prompts_keeps_realism_once(mode, language):
    action = realism_action(mode, "real")
    kwargs = dict(language=language, appearance_type="real", has_reference_image=True)
    prompt = build_selfie_builtin_prompt(action, **kwargs)
    rebuilt = build_selfie_builtin_prompt(action, action_content=prompt, **kwargs)
    assert rebuilt.count("local skin-tone variation" if language == "en" else "局部肤色差异") == 1
    assert rebuilt.count("Do not automatically copy its room" if language == "en" else "不自动沿用其中的房间") == 1
    assert rebuilt.count("Body continuity:" if language == "en" else "身材保持：") == 1


@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
def test_all_look_modes_keep_the_selected_contract_in_final_request(tmp_path, english, translation_applied):
    plugin = plugin_for_prompts(tmp_path, english)
    if translation_applied:
        plugin._translate_prompt_to_english = AsyncMock(
            side_effect=lambda text, **_kw: (text, {"applied": True})
        )
    random.seed(5)
    actions = [
        build_selfie_look_action("侧身"),
        build_selfie_look_action("穿黑丝"),
        build_selfie_look_action("测试角色 COS"),
        build_selfie_look_action("露腰", has_refs=True),
        build_third_person_look_action("背对镜头"),
        build_leg_focus_action("不要第三人称，第一人称 不要沙发 不要脚踝交叠 白色短袜"),
        build_group_selfie_action("三人合影，穿黑丝"),
        build_cos_look_action("侧身"),
    ]
    for action in actions:
        prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
        contract = expected_rendered_action_contract(
            action,
            plugin.persona.get_appearance_type(),
            has_refs=bool(refs),
        )
        assert prompt.count(contract) == 1
        assert len(refs) == 1
        supplement = re.search(r"(?:用户补充要求优先|用户补充要求|用户指定内容)[:：]", action)
        if supplement:
            assert extract_user_prompt(action) in prompt
            assert prompt.count("User request:") <= 1
        if "【legs:outfit】" not in action:
            assert "【legs:outfit】" not in prompt


def test_cos_and_group_contracts_receive_dedicated_anatomy_constraints(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    cos_action = build_cos_look_action("自然站立", force_id="roxy_cream")
    group_action = build_group_selfie_action("三人合影")

    cos_prompt = plugin.persona.build_selfie_prompt(cos_action, "", "", False, 0)
    group_prompt = plugin.persona.build_selfie_prompt(group_action, "", "", False, 0)

    assert "姿势重心稳定、可自然维持；髋、膝、踝沿同侧腿部连续" in cos_prompt
    assert "可见手臂沿肩、肘、腕连续连接" in cos_prompt
    assert "各人姿势稳定、比例自然" in group_prompt
    assert "四肢与关节连续，手脚归属清楚" in group_prompt


@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("pose_id,query,forbidden_views", [
    ("half_turn", "灯会 自然侧身", {"two_thirds", "side_profile", "rear_three_quarter"}),
    ("side_profile", "摄影棚 纯侧身", {"three_quarter_front", "two_thirds", "rear_three_quarter"}),
    ("wall_lean_curve", "摄影棚 扶墙侧身", {"three_quarter_front", "two_thirds", "side_profile"}),
    ("rear_edge_curve", "摄影棚 背身侧边前倾", {"three_quarter_front", "two_thirds", "side_profile"}),
    ("rear_hip_shift", "摄影棚 背身偏侧展示身材", {"three_quarter_front", "two_thirds", "side_profile"}),
])
def test_cos_direction_families_do_not_mix_in_final_request(
    tmp_path, english, translation_applied, pose_id, query, forbidden_views,
):
    plugin = plugin_for_prompts(tmp_path, english)
    if translation_applied:
        plugin._translate_prompt_to_english = AsyncMock(
            side_effect=lambda text, **_kw: (text, {"applied": True})
        )

    def prefer_conflicting_view(values):
        for view_id in ("side_profile", "two_thirds", "three_quarter_front", "rear_three_quarter"):
            if view_id in values:
                return view_id
        return values[0]

    with patch("astrbot_plugin_selfie_image.cos.cos_looks.random.choice", side_effect=prefer_conflicting_view):
        action = build_cos_look_action(
            query, force_id="ancient_white_blue_backless_gauze", camera="third",
        )
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))

    assert len(refs) == 1
    assert f"【cos_pose:{pose_id}】" in prompt
    framing_id = re.search(r"【cos_framing:([a-z_]+)】", prompt).group(1)
    assert framing_id not in forbidden_views
    assert prompt.count(COS_RANDOM_POSE_CLASSES[pose_id]["prompt"]) == 1
    assert prompt.count(COS_FRAMING_CLASSES[framing_id]["prompt"]) == 1
    for view_id in forbidden_views:
        assert COS_FRAMING_CLASSES[view_id]["prompt"] not in prompt
    assert "侧面或侧后方拍摄" not in prompt
    if pose_id == "half_turn":
        assert "胸口斜向镜头" in prompt
        assert "头部与胸口同向" in prompt
    elif pose_id == "side_profile":
        assert "仅呈现自然可见的一侧五官" in prompt


@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("external_reference", [False, True])
@pytest.mark.parametrize("look_id,forbidden", [
    ("yao_deer_theme", ("浅金或浅粉色",)),
    ("hok_huamulan_moqi_jiaofeng", ()),
    ("jinhsi_dragon_lord", ()),
    ("rem_blue_lolita", ()),
    ("ancient_mint_floral_short_ruqun", ("后垂黑色长发",)),
    ("ancient_pink_blue_floral_collar", ("深色长发", "低髻或发髻")),
    ("ancient_blue_floral_halter_doudou", ("低髻或丸子发髻",)),
    ("xishi_xuxiangsi", ("粉白或淡粉色", "发髻或团子", "白色或粉色辫子")),
    ("shaosiyuan_red_gold_sleeves", ("长发或双马尾",)),
    ("xiao_qiao_white_bear", ("长卷或中长假发",)),
    ("xiaoqiao_line_dog", ("青蓝或湖蓝色", "熊耳或狗耳",)),
    ("shorekeeper_stellar", ("短长发", "短长裙")),
    ("hok_diaochan_fumeng_fanhua", ("双人画面", "另一人物", "绿色长发")),
    ("hok_wangzhaojun_changye_huansheng", ("假发与头部固定饰件：星夜纹上衣",)),
    ("douluo3_ya_li_healer", ("浅色长发假发",)),
    ("douluo2_zhang_lexuan_moon", ("深色长发假发",)),
    ("wuthering_lumi_polar", ("浅色短假发",)),
    ("roxy_cream", ("可搭浅薰衣草",)),
    ("white_hair_black_bow_apron", ()),
    ("camellya_red_rose", ()),
    ("wuthering_roccia_stage", ()),
])
def test_cos_hair_rules_cover_costumes_and_reference_sources_in_final_request(
    tmp_path, english, translation_applied, external_reference, look_id, forbidden,
):
    plugin = plugin_for_prompts(tmp_path, english)
    if translation_applied:
        plugin._translate_prompt_to_english = AsyncMock(
            side_effect=lambda text, **_kw: (text, {"applied": True})
        )
    action = build_cos_look_action(
        "摄影棚 自然站姿", force_id=look_id, camera="third", has_refs=external_reference,
    )
    references = [ImageReference(data=b"external", mime_type="image/png")] if external_reference else []
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, references))

    assert len(refs) == 1
    assert refs[0].data == (b"external" if external_reference else b"identity")
    outfit_body = get_cos_look_by_id(look_id)["prompt"].split("不要额外人物", 1)[0]
    assert prompt.count(outfit_body) == 1
    for fragment in forbidden:
        assert fragment not in prompt
    if look_id == "yao_deer_theme":
        assert "整顶浅粉色双辫假发" in prompt
        assert "发际线处发丝、短齐刘海、两侧鬓发与粗辫均为同一浅粉色" in prompt
    elif look_id in {"hok_huamulan_moqi_jiaofeng", "jinhsi_dragon_lord", "rem_blue_lolita"}:
        assert "假发" not in outfit_body
    elif look_id == "white_hair_black_bow_apron":
        assert "刘海中央一缕深色挑染" in prompt
    elif look_id == "camellya_red_rose":
        assert "黑色挑染和红色发尾" in prompt
    elif look_id == "wuthering_roccia_stage":
        assert "蓝紫渐变长发" in prompt
        assert "两侧卷发带粉色挑染" in prompt
    elif look_id == "wuthering_lumi_polar":
        assert "局部发束带蓝绿色挑染" in prompt
    assert "发型发色来自参考图一" not in prompt
    hair_contract = COS_HAIR_OVERRIDE_CONTRACT_EN if english else COS_HAIR_OVERRIDE_CONTRACT_ZH
    assert prompt.count(hair_contract) == 1


@pytest.mark.parametrize("query", [
    "不要第三人称，第一人称", "非自拍", "notselfie", "不要沙发",
    "不要脚踝交叠", "不要袜子", "不穿鞋和袜子", "不要黑丝", "白色短袜", "白色堆堆袜",
    "双手撑床", "单手撑地", "第三人称 低机位仰拍", "第三人称 斜侧拍",
    "晒腿", "主要看腿形", "看腿形",
])
def test_leg_constraints_survive_final_persona_and_reference_selection(tmp_path, query):
    plugin = plugin_for_prompts(tmp_path)
    for seed in range(12):
        random.seed(seed)
        action = build_leg_focus_action(query)
        prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
        assert query in prompt
        assert prompt.count(f"用户补充要求优先：{query}。") == 1
        if query.startswith("不要第三人称"):
            assert "【cam:selfie】" in prompt
        if query in {"非自拍", "notselfie"}:
            assert "【cam:third】" in prompt
        if query == "不要沙发":
            assert "【leg_scene:sofa】" not in prompt
        if query == "不要脚踝交叠":
            assert "【pose:seated_ankle_cross】" not in prompt
        if query in {"不要袜子", "不穿鞋和袜子", "不要黑丝"}:
            assert "【wear:black】" not in prompt
        if query in {"不要袜子", "不穿鞋和袜子"}:
            assert "【wear:white】" not in prompt
        if query == "双手撑床":
            assert "【leg_scene:bed_surface】" in prompt
        if query == "单手撑地":
            assert re.search(r"【leg_scene:(?:bedroom_rug|living_room_rug)】", prompt)
        if query == "白色堆堆袜":
            assert not any(style["prompt"] in prompt for style in LEGFOCUS_HOSIERY_STYLES)
            assert "不额外随机其他袜装或赤足" in prompt
        if query == "第三人称 斜侧拍":
            view_id = re.search(r"【leg_view:([a-z_]+)】", prompt).group(1)
            assert LEGFOCUS_VIEW_BY_ID[view_id]["direction"] == "oblique"


@pytest.mark.parametrize("query", ["赤足", "白色短袜", "白色堆堆袜", "不要袜子", "不要鞋子"])
def test_leg_reference_detail_override_does_not_also_preserve_old_socks(tmp_path, query):
    plugin = plugin_for_prompts(tmp_path)
    action = build_leg_focus_action(query, has_refs=True)
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, action, [ImageReference(data=b"external", mime_type="image/png")]
    ))
    assert refs[0].data == b"external"
    assert "袜鞋与配饰，只调整姿势和构图" not in prompt
    assert "其余服饰沿用原图" in prompt
    assert prompt.count(query) >= 1


@pytest.mark.parametrize("english", [False, True])
def test_random_leg_outfit_replaces_reference_clothing_but_reference_outfit_does_not(
    tmp_path, english,
):
    outfit = next(item for item in LEGFOCUS_OUTFIT_POOL if item["id"] == "lace_blouse_skirt")
    plugin = plugin_for_prompts(tmp_path, english)
    random_action = build_leg_focus_action(has_refs=False, force_outfit=outfit["id"])
    assert f"【outfit:{outfit['id']}】" in random_action

    random_prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, random_action, []
    ))
    assert refs[0].data == b"identity"
    assert outfit["prompt"] in random_prompt
    assert LEGFOCUS_POOL_REFERENCE_PROMPTS["en" if english else "zh"] in random_prompt

    reference_action = build_leg_focus_action(has_refs=True)
    assert "【outfit:reference】" in reference_action
    reference_prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, reference_action, []
    ))
    assert "保留原有上装、下装、连体结构、袜鞋与配饰。" in reference_prompt
    assert LEGFOCUS_POOL_REFERENCE_PROMPTS["zh"] not in reference_prompt


@pytest.mark.parametrize("english", [False, True])
@pytest.mark.parametrize("pose_id,outfit_id,scene_id,support_id", [
    ("edge_knees_together_dangle", "blouse_fitted_mini", "bed_edge", "raised_edge"),
    ("seated_knees_offset", "tweed_short_skirt_set", "gaming_chair", "seat_edge"),
])
def test_leg_skirt_camera_and_coverage_survive_final_prompt_assembly(
    tmp_path, english, pose_id, outfit_id, scene_id, support_id,
):
    from astrbot_plugin_selfie_image.cos.leg_focus import (
        LEGFOCUS_OUTFIT_CAPTURE_PROFILES, get_leg_focus_outfit, has_leg_focus_contract,
    )

    outfit = get_leg_focus_outfit(outfit_id)
    assert outfit["capture_profile"] == "skirt"
    action = build_leg_focus_action(
        force_pose=pose_id, force_outfit=outfit_id, preferred_scene=scene_id,
        force_view="third_oblique_low",
    )
    plugin = plugin_for_prompts(tmp_path, english)
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    view_id = re.search(r"【leg_view:([a-z_]+)】", prompt).group(1)
    view = LEGFOCUS_VIEW_BY_ID[view_id]
    assert view["camera"] == "third"
    assert view["direction"] in {"oblique", "side"}
    assert view["elevation"] == "up"
    assert f"【leg_scene:{scene_id}】" in prompt
    assert f"【leg_support:{support_id}】" in prompt
    assert f"【outfit:{outfit_id}】" in prompt
    assert has_leg_focus_contract(prompt)
    assert refs[0].data == b"identity"
    assert prompt.count(outfit["prompt"]) == 1
    assert prompt.count(LEGFOCUS_OUTFIT_CAPTURE_PROFILES["skirt"]["coverage_prompt"]) == 1
    assert prompt.count(LEGFOCUS_POSE_BY_ID[pose_id]["prompt"]) == 1
    assert prompt.count(view["prompt"]) == 1
    assert sum(item["prompt"] in prompt for item in LEGFOCUS_OUTFIT_POOL) == 1
    assert LEGFOCUS_VIEW_BY_ID["third_front_low"]["prompt"] not in prompt
    assert "俯拍" not in prompt
    for language in ("zh", "en"):
        builtin = build_selfie_builtin_prompt(action, language=language, has_reference_image=True)
        assert builtin.count(outfit["prompt"]) == 1
        assert builtin.count(view["prompt"]) == 1
        assert builtin.count(LEGFOCUS_OUTFIT_CAPTURE_PROFILES["skirt"]["coverage_prompt"]) == 1


@pytest.mark.parametrize("english", [False, True])
def test_leg_legacy_front_skirt_retry_preserves_clothes_and_changes_camera(tmp_path, english):
    from astrbot_plugin_selfie_image.cos.leg_focus import (
        LEGFOCUS_OUTFIT_CAPTURE_PROFILES, get_leg_focus_outfit, has_leg_focus_contract,
    )

    outfit_id = "blouse_fitted_mini"
    outfit = get_leg_focus_outfit(outfit_id)
    legacy = (
        LEGFOCUS_VIEW_BY_ID["third_front_low"]["prompt"] + outfit["prompt"]
        + " 【legs:outfit】 【frame:leg_detail】 【pose:edge_single_foot_flex】"
        " 【leg_view:third_front_low】 【leg_scene:bed_edge】 【leg_support:raised_edge】"
        f" 【cam:third】 【wear:white】 【outfit:{outfit_id}】"
    )
    assert not has_leg_focus_contract(legacy)
    plugin = plugin_for_prompts(tmp_path, english)
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, legacy, []))
    assert has_leg_focus_contract(prompt)
    assert "【pose:edge_knees_together_dangle】" in prompt
    assert "【leg_scene:bed_edge】" in prompt
    assert "【outfit:blouse_fitted_mini】" in prompt
    selected_view_id = re.search(r"【leg_view:([a-z_]+)】", prompt).group(1)
    selected_view = LEGFOCUS_VIEW_BY_ID[selected_view_id]
    assert selected_view["camera"] == "third"
    assert selected_view["direction"] in {"oblique", "side"}
    assert selected_view["elevation"] == "up"
    assert "【wear:white】" in prompt
    assert LEGFOCUS_VIEW_BY_ID["third_front_low"]["prompt"] not in prompt
    assert prompt.count(outfit["prompt"]) == 1
    assert prompt.count(LEGFOCUS_OUTFIT_CAPTURE_PROFILES["skirt"]["coverage_prompt"]) == 1
    assert prompt.count(LEGFOCUS_FRAMING) == 1
    assert prompt.count("Body continuity:" if english else "身材保持：") == 1


@pytest.mark.parametrize("query", ["第三人称 第一人称", "侧拍 正前方", "第一人称 全身"])
def test_incompatible_leg_requests_are_rejected_before_prompt_generation(query):
    with pytest.raises(LegFocusDataError):
        build_leg_focus_action(query)


@pytest.mark.parametrize("external_reference", [False, True])
@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("pose_id,view_id", [
    ("edge_knees_together_dangle", "third_front_low"),
    ("edge_knees_together_dangle", "third_side_low"),
    ("edge_knees_together_ankles_apart", "third_front_low"),
    ("kneeling_sit_back", "self_forward_down"),
    ("kneeling_upright", "self_steep_down"),
    ("kneeling_upright", "third_oblique_low"),
    ("kneeling_sit_back", "self_mirror_front_down"),
    ("kneeling_upright", "self_mirror_left_down"),
    ("seated_thigh_gentle_pinch", "self_forward_down"),
    ("seated_knees_offset", "self_right_down"),
    ("mirror_side_sit_shins_overlap", "self_mirror_left_gentle_down"),
    ("mirror_seated_knees_apart_feet_together", "self_mirror_front_gentle_down"),
    ("chair_self_parallel_knees_offset", "self_right_down"),
    ("kneeling_relaxed_apart", "third_kneeling_oblique_down"),
    ("chair_thigh_cross_slant", "third_oblique_low"),
])
def test_reference_leg_silhouettes_keep_their_camera_specific_crop_in_final_request(
    tmp_path, external_reference, english, translation_applied, pose_id, view_id,
):
    plugin = plugin_for_prompts(tmp_path, english)
    if translation_applied:
        plugin._translate_prompt_to_english = AsyncMock(
            side_effect=lambda text, **_kw: (text, {"applied": True})
        )
    action = build_leg_focus_action(
        has_refs=external_reference, force_pose=pose_id, force_view=view_id,
        force_face_mode="none",
    )
    refs = [ImageReference(data=b"external", mime_type="image/png")] if external_reference else []
    prompt, selected_refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, refs))
    pose = LEGFOCUS_POSE_BY_ID[pose_id]
    camera = LEGFOCUS_VIEW_BY_ID[view_id]["camera"]
    framing_key = "mirror" if LEGFOCUS_VIEW_BY_ID[view_id].get("capture_mode") == "mirror" else camera
    assert prompt.count(pose["prompt"]) == 1
    assert prompt.count(LEGFOCUS_FRAMING) == 1
    assert prompt.count(LEGFOCUS_SCENE_RULE) == 1
    assert prompt.count(pose["crop_prompts"][framing_key]) == 1
    assert prompt.count(LEGFOCUS_CAMERA_FRAMINGS[framing_key]) == 1
    assert sum(prompt.count(rule) for rule in LEGFOCUS_REFERENCE_RULES.values()) == 1
    assert "严格遵循以上已锁定的看看腿动作合同" not in prompt
    if pose_id in {"edge_knees_together_dangle", "edge_knees_together_ankles_apart", "chair_thigh_cross_slant", "kneeling_upright"} and camera == "third":
        assert camera == "third"
        assert "第一人称" not in prompt
        assert "俯拍" not in prompt
        assert "仰拍" in prompt
    for other_camera, crop in pose["crop_prompts"].items():
        if other_camera != framing_key:
            assert crop not in prompt
    if camera == "selfie":
        assert "第一人称腰线至足部照片" not in prompt
        assert "从胸下或腰线附近裁" not in prompt
        assert "允许上身、肩颈和头脸入画" not in prompt
        assert "头部与面部保持画外" in prompt
        assert "所选服装原有的露肩、锁骨和腰腹自然保留" in prompt
        assert "头部、脸部和肩部不入镜" not in prompt
    assert "脚端四周留出少量余量" not in prompt
    assert "腰头至双脚完整" not in prompt
    if pose_id.startswith("edge_"):
        assert "【leg_support:raised_edge】" in prompt
        assert "双脚落在地面" not in prompt
        assert "不贴近脚端" not in prompt
        assert "不贴近脚底" not in prompt
    if external_reference:
        assert selected_refs[0].data == b"external"
        assert "【outfit:reference】" in prompt


@pytest.mark.parametrize("face_mode", ["none", "half", "full"])
@pytest.mark.parametrize("pose_id", list(LEGFOCUS_POSE_BY_ID))
def test_every_leg_pose_view_reaches_final_request_without_duplicate_instructions(tmp_path, pose_id, face_mode):
    plugin = plugin_for_prompts(tmp_path)
    pose = LEGFOCUS_POSE_BY_ID[pose_id]
    for scene, support_id, view in compatible_leg_compositions(pose):
        view_id = view["id"]
        if face_mode not in view.get("face_modes", ["none"]):
            continue
        action = build_leg_focus_action(
            scene["id"], has_refs=True, force_pose=pose_id, force_view=view_id, force_face_mode=face_mode,
        )
        assert has_leg_focus_contract(action)
        prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
            None, action, [ImageReference(data=b"external", mime_type="image/png")]
        ))
        if pose_id == "reclined_offset_legs":
            assert view["camera"] == "selfie"
            assert "第三人称" not in prompt
        if view["camera"] == "third":
            assert "第一人称" not in prompt
            assert "本人看向自己双腿" not in prompt
            assert not re.search(r"(?:持手机|持机)向下拍摄", prompt)
        else:
            assert "第三人称" not in prompt
            assert view["elevation"] in {"down", "level"}
            assert "人物外部" not in prompt
        if support_id in {"seat_edge", "raised_edge", "chair_seat", "armrest", "backrest"}:
            if view.get("capture_mode") == "mirror":
                assert view["camera"] == "selfie", (pose_id, view_id)
                assert view["elevation"] in {"down", "level"}, (pose_id, view_id)
            elif view["camera"] == "selfie":
                assert view["camera"] == "selfie", (pose_id, view_id)
                assert view["elevation"] == "down", (pose_id, view_id)
            else:
                assert view["camera"] == "third", (pose_id, view_id)
                expected_elevations = (
                    {"up", "down"} if view_id == "third_seated_oblique_down"
                    else {"level"} if view_id == "third_oblique_level"
                    else {"up"}
                )
                assert view["elevation"] in expected_elevations, (pose_id, view_id)
                expected_camera_phrase = {
                    "down": "向下倾斜", "level": "平视", "up": "仰拍",
                }[view["elevation"]]
                assert expected_camera_phrase in view["prompt"]
        if pose_id == "reclined_same_side_knees":
            assert view["camera"] == "selfie", (pose_id, support_id, view_id)
        if pose["posture"] in {"lying", "side_lying", "prone", "reclined"} and view["camera"] == "third":
            assert view["elevation"] == "level", (pose_id, support_id, view_id)
        if pose["posture"] == "prone":
            assert view["camera"] == "third", (pose_id, support_id, view_id)
        assert f"【leg_scene:{scene['id']}】" in prompt
        assert f"【leg_support:{support_id}】" in prompt
        assert prompt.count("左右均指人物自身") == 1
        assert prompt.count(LEGFOCUS_ANATOMY_RULE) == 1
        assert prompt.count(LEGFOCUS_HOSIERY_RULE) == 1
        assert prompt.index(LEGFOCUS_ANATOMY_RULE) < prompt.index(LEGFOCUS_FRAMING)
        assert "实际可见部位为画面主体" in prompt
        assert "双腿各自沿同侧髋、膝、踝连续" in prompt
        from astrbot_plugin_selfie_image.features.persona import anatomy_constraint_lines
        for line in anatomy_constraint_lines(style="legs"):
            assert line in prompt
        assert prompt.index(LEGFOCUS_ANATOMY_RULE) < prompt.index("人物皮肤保持其本人自然肤色")
        assert prompt.index("人物皮肤保持其本人自然肤色") < prompt.index(LEGFOCUS_HOSIERY_RULE)
        assert not re.search(r"腿部近照|取至小腿或脚端|脚端随(?:画幅|构图)|取至屈膝与部分小腿", prompt)
        framing_key = "mirror" if view.get("capture_mode") == "mirror" else view["camera"]
        for selected in (
            action, LEGFOCUS_FRAMING, LEGFOCUS_CAMERA_FRAMINGS[framing_key],
            view["prompt"], pose["prompt"],
            LEGFOCUS_SCENE_RULE,
            scene.get("support_scene_prompts", {}).get(support_id) or scene["prompt"],
            scene["supports"][support_id],
        ):
            assert prompt.count(selected) == 1, (pose_id, view_id, selected)
        assert prompt.count(pose["crop_prompts"][framing_key]) == (1 if face_mode == "none" else 0)
        sentences = [part.strip() for part in re.split(r"[。\n]", prompt) if part.strip()]
        duplicates = [part for part, count in Counter(sentences).items() if count > 1]
        assert not duplicates, (pose_id, view_id, duplicates)
        assert "允许上身、肩颈和头脸入画" not in prompt
        if face_mode == "none":
            assert "头部与面部保持画外" in prompt
        else:
            assert "头部与面部保持画外" not in prompt
            assert "本次神态按 COS 表情模板执行" in prompt
            assert f"【face_mode:{face_mode}】" in prompt
        assert "所选服装原有的露肩、锁骨和腰腹自然保留" in prompt
        assert "头部、脸部和肩部不入镜" not in prompt
        assert "胸部留在画外" not in prompt
        assert "从胸下或腰线附近裁" not in prompt
        if pose_id == "side_seated_front_support":
            assert "双手与前臂保持连续" in prompt
            assert "不因裁切而截断手腕" in prompt
        if pose_id == "side_folded_legs":
            assert "前后腿自然错层但不堆叠" in prompt
            assert "不把两条腿融合成一团" in prompt
        if pose_id == "one_knee_side_support":
            assert "相机退开保持普通焦段" in prompt
            assert "近端腿不占满画面" in prompt
        if pose_id == "side_lying_offset_legs":
            assert "近侧大腿和膝盖不贴近镜头" in prompt
            assert "避免夸张近大远小" in prompt
        assert "约与坐姿膝部同高" not in prompt
        assert "腰头至双脚完整" not in prompt
        assert "第一人称腰线至" not in prompt


@pytest.mark.parametrize("pose_id", [
    "edge_knees_together_ankles_apart", "chair_thigh_cross_slant",
    "edge_knees_together_dangle", "edge_knees_together_slant",
])
def test_supported_third_person_poses_use_low_views_only(pose_id):
    pose = LEGFOCUS_POSE_BY_ID[pose_id]
    combinations = compatible_leg_compositions(pose, camera="third")
    assert combinations
    assert all(view["camera"] == "third" for _, _, view in combinations)
    assert all(view["direction"] in {"front", "oblique", "side"} for _, _, view in combinations)
    assert all(
                view["elevation"] == (
                    "down" if view["id"] == "third_seated_oblique_down"
                    else "level" if view["id"] == "third_oblique_level"
                    else "up"
                )
        for _, _, view in combinations
    )
    explicit_self_view = build_leg_focus_action(force_pose=pose_id, force_camera="selfie")
    assert "【cam:selfie】" in explicit_self_view
    assert f"【pose:{pose_id}】" in explicit_self_view


@pytest.mark.parametrize("pose_id,scenes,supports,camera", [
    ("edge_knees_together_slant", {"bed_edge", "bedroom_bench", "gaming_chair", "desk_chair", "indoor_cabinet"}, {"raised_edge"}, "third"),
    ("reclined_same_side_knees", {"bed_surface", "sofa", "floor_window", "bedroom_chaise", "pool_lounger"}, {"reclined_surface"}, "selfie"),
    ("standing_weight_shift", {"indoor_desk", "indoor_cabinet"}, {"standing_edge"}, "third"),
])
def test_added_leg_poses_keep_their_required_support_and_camera(pose_id, scenes, supports, camera):
    pose = LEGFOCUS_POSE_BY_ID[pose_id]
    combinations = compatible_leg_compositions(pose)
    if pose_id == "standing_weight_shift":
        third_person = [item for item in combinations if item[2]["camera"] == "third"]
        mirror = [item for item in combinations if item[2].get("capture_mode") == "mirror"]
        assert {scene["id"] for scene, _, _ in third_person} == scenes
        assert {support for _, support, _ in third_person} <= supports
        assert {scene["id"] for scene, _, _ in mirror} == {"floor_mirror"}
    else:
        camera_combinations = compatible_leg_compositions(pose, camera=camera)
        assert {scene["id"] for scene, _, _ in camera_combinations} == scenes
        assert {support for _, support, _ in camera_combinations} <= supports
        assert {view["camera"] for _, _, view in camera_combinations} == {camera}
    if camera == "third":
        assert all(
            view["elevation"] == ("down" if view["id"] == "third_seated_oblique_down" else "up")
            for _, _, view in compatible_leg_compositions(pose, camera="third")
        )
    else:
        assert {view["id"] for _, _, view in compatible_leg_compositions(pose, camera="selfie")} == {
            "self_left_down", "self_right_down",
        }
    for query in (("卧室地毯",) if pose_id == "standing_weight_shift" else ("卧室地毯", "落地镜")):
        with pytest.raises(LegFocusDataError, match="不兼容"):
            build_leg_focus_action(query, force_pose=pose_id)
    if pose_id == "standing_weight_shift":
        mirror_action = build_leg_focus_action("落地镜", force_pose=pose_id)
        assert "【cam:selfie】" in mirror_action
        assert "【leg_scene:floor_mirror】" in mirror_action
    explicit_camera = build_leg_focus_action("第三人称 俯拍", force_pose=pose_id)
    assert f"【pose:{pose_id}】" in explicit_camera
    assert "【cam:third】" in explicit_camera
    assert has_leg_focus_contract(explicit_camera)


@pytest.mark.parametrize("appearance_type", ["auto", "real", "anime"])
@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("external_reference", [False, True])
def test_leg_appearance_details_reach_the_final_request_once(
    tmp_path, appearance_type, english, translation_applied, external_reference,
):
    plugin = plugin_for_prompts(tmp_path, english)
    plugin.persona.set_appearance_type(appearance_type)
    if translation_applied:
        plugin._translate_prompt_to_english = AsyncMock(
            side_effect=lambda text, **_kw: (text, {"applied": True})
        )
    action = build_leg_focus_action(force_pose="reclined_same_side_knees", has_refs=external_reference)
    refs = [ImageReference(data=b"external", mime_type="image/png")] if external_reference else []
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, refs))
    language = "en" if english else "zh"
    appearance = LEGFOCUS_APPEARANCE_PROMPTS[appearance_type][language]
    assert prompt.count(appearance) == 1
    assert prompt.count(action) == 1
    assert "【cam:selfie】" in prompt
    assert "第三人称" not in prompt
    for other_type, translations in LEGFOCUS_APPEARANCE_PROMPTS.items():
        for other_language, line in translations.items():
            if (other_type, other_language) != (appearance_type, language):
                assert line not in prompt


@pytest.mark.parametrize("appearance_type", ["auto", "real", "anime"])
@pytest.mark.parametrize("language", ["zh", "en"])
def test_leg_builtin_templates_append_appearance_before_return_without_repeating_it(appearance_type, language):
    action = build_leg_focus_action(force_pose="edge_single_foot_flex", has_refs=True)
    kwargs = dict(language=language, appearance_type=appearance_type, has_reference_image=True)
    prompt = build_selfie_builtin_prompt(action, **kwargs)
    appearance = LEGFOCUS_APPEARANCE_PROMPTS[appearance_type][language]
    assert prompt.count(appearance) == 1
    assert prompt.count(action) == 1
    rebuilt = build_selfie_builtin_prompt(action, action_content=prompt, **kwargs)
    assert rebuilt.count(appearance) == 1
    assert rebuilt.count(action) == 1
    camera = re.search(r"【cam:(selfie|third)】", action).group(1)
    assert f"【cam:{camera}】" in rebuilt
    if camera == "third":
        assert "本人看向自己双腿" not in rebuilt


@pytest.mark.parametrize("scene_query,scene_id,view_id", [
    ("室内桌边", "indoor_desk", "self_forward_down"),
    ("卧室地毯", "bedroom_rug", "self_left_down"),
    ("客厅地毯", "living_room_rug", "self_right_down"),
])
def test_kneeling_leg_actions_keep_both_knees_on_a_supported_surface(tmp_path, scene_query, scene_id, view_id):
    plugin = plugin_for_prompts(tmp_path)
    action = build_leg_focus_action(
        f"第一人称 {scene_query} 俯拍", has_refs=True,
        force_pose="kneeling_sit_back", force_view=view_id,
    )
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, action, [ImageReference(data=b"external", mime_type="image/png")]
    ))
    assert f"【leg_scene:{scene_id}】" in prompt
    assert "【leg_support:flat_ground】" in prompt
    assert prompt.count(LEGFOCUS_POSE_BY_ID["kneeling_sit_back"]["prompt"]) == 1
    assert "双膝自然靠近落在平整硬质地面上" in prompt
    assert "第三人称" not in prompt
    explicit_third_person = build_leg_focus_action(
        f"第三人称 {scene_query}", force_pose="kneeling_sit_back",
    )
    assert f"【leg_scene:{scene_id}】" in explicit_third_person
    assert "【cam:third】" in explicit_third_person
    assert has_leg_focus_contract(explicit_third_person)


@pytest.mark.parametrize("pose_id", [
    "chair_thigh_cross_slant",
])
def test_crossed_leg_final_requests_keep_each_foot_with_its_own_leg(tmp_path, pose_id):
    plugin = plugin_for_prompts(tmp_path)
    for view_id in (
        view_id for refs in LEGFOCUS_POSE_BY_ID[pose_id]["camera_views"].values()
        for view_id in refs
    ):
        action = build_leg_focus_action(has_refs=True, force_pose=pose_id, force_view=view_id)
        prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
            None, action, [ImageReference(data=b"external", mime_type="image/png")]
        ))
        assert prompt.count("左右均指人物自身") == 1
        assert "右脚" in prompt and "左脚" in prompt
        assert not re.search(r"右(?:膝|踝|小腿)[^，；。]*连到[^，；。]*左脚", prompt)
        assert not re.search(r"左(?:膝|踝|小腿)[^，；。]*连到[^，；。]*右脚", prompt)
        if pose_id.startswith("chair_"):
            assert "悬空的右脚" in prompt
            assert re.search(r"左脚(?:着地|稳放地面)", prompt)
            assert "两脚均放在同一支撑平面" not in prompt
        elif pose_id == "edge_feet_overlap":
            assert "双脚离地" in prompt
            assert "膝部与小腿不交叉" in prompt
        else:
            support_id = re.search(r"【leg_support:([a-z_]+)】", prompt).group(1)
            assert support_id in {"raised_soft_surface", "ground_surface"}
            assert "双脚离地" not in prompt


@pytest.mark.parametrize("query,pose_id,detail_id", [
    ("小腿倒V", "edge_knees_together_ankles_apart", "toes_relaxed"),
    ("倒V双脚轻勾", "edge_knees_together_ankles_apart", "both_toes_soft_flex"),
    ("单脚轻勾", "edge_knees_together_dangle", "one_toe_soft_flex"),
    ("双脚悬垂", "edge_knees_together_dangle", "toes_relaxed"),
])
@pytest.mark.parametrize("external_reference", [False, True])
def test_dangling_foot_variants_keep_their_pose_camera_and_clothing(tmp_path, query, pose_id, detail_id, external_reference):
    plugin = plugin_for_prompts(tmp_path)
    view_id = "third_front_low"
    action = build_leg_focus_action(
        f"第三人称 床沿 {query}", has_refs=external_reference, force_view=view_id,
        force_pose_detail=detail_id,
    )
    refs = [ImageReference(data=b"external", mime_type="image/png")] if external_reference else []
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, refs))
    assert f"【pose:{pose_id}】" in prompt
    assert f"【pose_detail:{detail_id}】" in prompt
    assert "【leg_support:raised_edge】" in prompt
    assert "【cam:third】" in prompt
    assert f"【leg_view:{view_id}】" in prompt
    assert prompt.count(LEGFOCUS_POSE_BY_ID[pose_id]["prompt"]) == 1
    assert "双脚离地" in prompt
    assert "脚掌落地" not in prompt
    assert "必须赤足" not in prompt
    if "flex" in pose_id or "overlap" in pose_id:
        assert "脚尖自然下垂" not in prompt
    if external_reference:
        assert "保留原有上装、下装、连体结构、袜鞋与配饰" in prompt
    if "ankles_apart" in pose_id:
        assert "脚踝间距略大于膝间距" in prompt
        explicit_side_view = build_leg_focus_action("第三人称 侧拍", force_pose=pose_id)
        assert "【cam:third】" in explicit_side_view
        assert "【pose:edge_knees_together_ankles_apart】" in explicit_side_view


@pytest.mark.parametrize("query,scene_id,view_id", [
    ("第一人称 室内桌边 俯拍", "indoor_desk", "self_forward_down"),
    ("第一人称 软垫 偏左 俯拍", "floor_cushion", "self_left_down"),
    ("第一人称 卧室地毯 俯拍", "bedroom_rug", "self_forward_down"),
    ("第一人称 客厅地毯 偏右 俯拍", "living_room_rug", "self_right_down"),
])
def test_kneeling_self_view_uses_a_compatible_surface(tmp_path, query, scene_id, view_id):
    plugin = plugin_for_prompts(tmp_path)
    action = build_leg_focus_action(query, has_refs=True, force_pose="kneeling_sit_back", force_view=view_id)
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, action, [ImageReference(data=b"external", mime_type="image/png")]
    ))
    assert "【leg_scene:" + scene_id + "】" in prompt
    assert "【leg_support:flat_ground】" in prompt
    assert prompt.count(LEGFOCUS_VIEW_BY_ID[view_id]["prompt"]) == 1
    assert "第三人称" not in prompt


@pytest.mark.parametrize("external_reference", [False, True])
@pytest.mark.parametrize("query,pose_id,view_id,support_id", [
    ("落地镜", "kneeling_upright", "self_mirror_front_down", "flat_ground"),
    ("穿衣镜", "kneeling_sit_back", "self_mirror_left_down", "flat_ground"),
    ("全身镜", "kneeling_sit_back", "self_mirror_right_down", "flat_ground"),
    ("镜前", "kneeling_upright", "self_mirror_left_down", "flat_ground"),
])
@pytest.mark.parametrize("english", [False, True])
def test_floor_mirror_scene_uses_visible_mirror_and_consistent_selfie_in_final_prompt(
    tmp_path, external_reference, query, pose_id, view_id, support_id, english,
):
    plugin = plugin_for_prompts(tmp_path, english)
    action = build_leg_focus_action(
        query, has_refs=external_reference, force_pose=pose_id, force_view=view_id,
    )
    refs = [ImageReference(data=b"external", mime_type="image/png")] if external_reference else []
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, refs))
    assert "【leg_scene:floor_mirror】" in prompt
    assert "【cam:selfie】" in prompt
    assert f"【leg_support:{support_id}】" in prompt
    assert prompt.count(LEGFOCUS_CAMERA_FRAMINGS["mirror"]) == 1
    assert prompt.count(LEGFOCUS_POSE_BY_ID[pose_id]["crop_prompts"]["mirror"]) == 1
    assert prompt.count(LEGFOCUS_POSE_BY_ID[pose_id]["hand_prompts"]["mirror"]) == 1
    assert LEGFOCUS_POSE_BY_ID[pose_id]["hand_prompts"]["direct"] not in prompt
    assert LEGFOCUS_CAMERA_FRAMINGS["selfie"] not in prompt
    assert "镜面占据主要画幅" in prompt
    assert "画幅边缘自然入画" not in prompt
    assert "本人看向自己双腿" not in prompt
    assert "设备留在画外" not in prompt
    assert prompt.count(LEGFOCUS_SCENE_BY_ID["floor_mirror"]["support_scene_prompts"][support_id]) == 1
    assert "第三人称" not in prompt
    assert "头部到足部完整入镜" not in prompt
    if external_reference:
        assert "【outfit:reference】" in prompt


def test_floor_mirror_is_excluded_from_all_third_person_selections():
    for pose in LEGFOCUS_POSE_BY_ID.values():
        combinations = compatible_leg_compositions(pose, scene_ids="floor_mirror")
        assert all(view["camera"] == "selfie" for _, _, view in combinations)
        assert all(view.get("capture_mode") == "mirror" for _, _, view in combinations)
        assert not compatible_leg_compositions(pose, camera="third", scene_ids="floor_mirror")
    for query, options in (
        ("第三人称 落地镜", {}),
        ("落地镜", {"force_camera": "third"}),
        ("落地镜", {"force_view": "third_front_low"}),
        ("落地镜 全身", {}),
    ):
        with pytest.raises(LegFocusDataError, match="不兼容|不支持"):
            build_leg_focus_action(query, **options)


def test_leg_mirror_views_require_a_mirror_and_rebuild_obsolete_edge_only_record(tmp_path):
    from astrbot_plugin_selfie_image.cos.leg_focus import has_leg_focus_contract

    for view in LEGFOCUS_VIEW_BY_ID.values():
        if view.get("capture_mode") != "mirror":
            continue
        combinations = [
            combination for pose in LEGFOCUS_POSE_BY_ID.values()
            for combination in compatible_leg_compositions(pose, view_id=view["id"])
        ]
        assert combinations
        assert {scene["id"] for scene, _, _ in combinations} == {"floor_mirror"}
        pose_id = next(
            pose["id"] for pose in LEGFOCUS_POSE_BY_ID.values()
            if view["id"] in pose["camera_views"].get("selfie", [])
        )
        with pytest.raises(LegFocusDataError, match="不兼容"):
            build_leg_focus_action("床上", force_pose=pose_id, force_view=view["id"])
    legacy = (
        "镜框与局部镜面在腿部远端的画幅边缘自然入画。本人看向自己双腿。"
        " 【legs:outfit】 【frame:leg_detail】 【pose:kneeling_upright】"
        " 【leg_view:self_forward_down】 【leg_scene:floor_mirror】 【leg_support:flat_ground】"
        " 【cam:selfie】 【wear:black】 【outfit:reference】"
    )
    assert not has_leg_focus_contract(legacy)
    plugin = plugin_for_prompts(tmp_path)
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, legacy, [ImageReference(data=b"external", mime_type="image/png")],
    ))
    assert has_leg_focus_contract(prompt)
    assert "【leg_scene:floor_mirror】" in prompt
    assert "【pose:kneeling_upright】" in prompt
    assert "【outfit:reference】" in prompt
    assert prompt.count(LEGFOCUS_CAMERA_FRAMINGS["mirror"]) == 1
    assert "画幅边缘自然入画" not in prompt
    assert "本人看向自己双腿" not in prompt


@pytest.mark.parametrize("pose_id,query", [
    ("seated_thigh_gentle_pinch", "室内桌边 并膝轻捏大腿"),
    ("seated_knees_offset", "电竞椅 自视并膝错位"),
])
def test_new_leg_self_view_seated_variants_keep_subjective_crop_and_compatible_seat(tmp_path, pose_id, query):
    plugin = plugin_for_prompts(tmp_path)
    action = build_leg_focus_action(query)
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert f"【pose:{pose_id}】" in prompt
    assert "【cam:selfie】" in prompt
    assert re.search(r"【leg_support:(?:chair_seat|seat_edge)】", prompt)
    assert prompt.count(LEGFOCUS_CAMERA_FRAMINGS["selfie"]) == 1
    assert prompt.count(LEGFOCUS_POSE_BY_ID[pose_id]["prompt"]) == 1
    assert "第三人称" not in prompt
    assert "镜面自拍" not in prompt
    if pose_id == "seated_knees_offset":
        third_person = build_leg_focus_action("第三人称", force_pose=pose_id)
        assert "【cam:third】" in third_person
    else:
        third_person = build_leg_focus_action("第三人称", force_pose=pose_id)
        assert "【cam:third】" in third_person
        assert "【pose:" in third_person


def test_leg_high_kneeling_camera_stays_off_seats_and_skirts(tmp_path):
    pose_id, view_id = "kneeling_single_knee_grounded", "third_kneeling_oblique_down"
    for scene, support, view in compatible_leg_compositions(LEGFOCUS_POSE_BY_ID[pose_id], view_id=view_id):
        assert support == "flat_ground"
        assert scene["id"] not in {"bed_edge", "gaming_chair", "desk_chair"}
        assert view["camera"] == "third" and view["elevation"] == "down"
    action = build_leg_focus_action(
        "室内平整地面 分膝跪姿 俯拍", force_pose=pose_id, force_view=view_id,
        preferred_scene="室内平整地面",
    )
    plugin = plugin_for_prompts(tmp_path)
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert "【leg_scene:indoor_flat_ground】" in prompt
    assert f"【pose:{pose_id}】" in prompt
    assert prompt.count(LEGFOCUS_VIEW_BY_ID[view_id]["prompt"]) == 1
    assert "第一人称" not in prompt
    assert "【crop_mode:shoulder_crop】" in prompt
    assert "所有接触点高度一致" in prompt
    assert "左膝与右脚掌直接落在同一块平整硬质地面上" in prompt
    assert "厚软垫上" not in prompt
    outfit = next(outfit for outfit in LEGFOCUS_OUTFIT_POOL if outfit["prompt"] in prompt)
    assert outfit["capture_profile"] == "shorts"
    assert "kneeling" in outfit["compatible_postures"]
    with pytest.raises(LegFocusDataError, match="不兼容"):
        build_leg_focus_action(force_pose=pose_id, force_view=view_id, force_outfit="blouse_fitted_mini")


def test_full_body_request_is_still_distinct_from_full_length_mirror():
    action = build_leg_focus_action("不要全身镜 全身")
    assert "【frame:full_outfit】" in action
    view_id = re.search(r"【leg_view:([a-z_]+)】", action).group(1)
    assert re.search(r"【cam:(selfie|third)】", action)
    assert re.search(r"【face_mode:(half|full)】", action).group(1) in LEGFOCUS_VIEW_BY_ID[view_id].get(
        "face_modes", ["none"],
    )
    assert "【leg_scene:floor_mirror】" not in action


def test_elevated_seats_keep_external_low_views_and_explicit_self_view_variants():
    seat_supports = {"seat_edge", "raised_edge", "wide_edge", "armrest", "backrest", "chair_seat"}
    raised_views = set()
    for pose in LEGFOCUS_POSE_BY_ID.values():
        for _, support, view in compatible_leg_compositions(pose):
            if support not in seat_supports:
                continue
            if view.get("capture_mode") == "mirror":
                assert view["camera"] == "selfie"
                assert view["elevation"] in {"down", "level"}
            elif view["camera"] == "selfie":
                assert support in seat_supports
                assert view["camera"] == "selfie"
                assert view["elevation"] == "down"
            else:
                assert view["camera"] == "third", (pose["id"], support, view["id"])
                assert view["elevation"] == (
                    "down" if view["id"] == "third_seated_oblique_down"
                    else "level" if view["id"] == "third_oblique_level"
                    else "up"
                ), (pose["id"], support, view["id"])
            if support == "raised_edge":
                if view["camera"] == "third":
                    assert view["elevation"] == (
                        "down" if view["id"] == "third_seated_oblique_down"
                        else "level" if view["id"] == "third_oblique_level"
                        else "up"
                    ), (pose["id"], view["id"])
                    raised_views.add(view["direction"])
                else:
                    assert view["elevation"] == "down", (pose["id"], view["id"])
    assert raised_views == {"front", "oblique", "side"}


@pytest.mark.parametrize("pose_id", [
    "chair_thigh_cross_slant", "edge_knees_together_ankles_apart",
    "edge_knees_together_dangle",
])
@pytest.mark.parametrize("query", ["第一人称", "俯拍"])
def test_explicit_seat_edge_pose_can_use_user_selected_self_view_or_downward_camera(pose_id, query):
    action = build_leg_focus_action(query, force_pose=pose_id)
    assert f"【pose:{pose_id}】" in action
    view_id = re.search(r"【leg_view:([a-z_]+)】", action).group(1)
    view = LEGFOCUS_VIEW_BY_ID[view_id]
    if query == "第一人称":
        assert view["camera"] == "selfie"
    else:
        assert view["elevation"] == "down"


@pytest.mark.parametrize("pose_id", [
    "chair_thigh_cross_slant", "edge_knees_together_ankles_apart",
    "edge_knees_together_dangle",
])
def test_seat_edge_poses_still_reject_unsupported_top_down_camera(pose_id):
    with pytest.raises(LegFocusDataError, match="不兼容"):
        build_leg_focus_action("顶拍", force_pose=pose_id)


@pytest.mark.parametrize("pose_id,scene_id,view_id,support_id,camera,new_camera", [
    ("edge_knees_together_dangle", "bed_edge", "self_left_down", "raised_edge", "selfie", "selfie"),
    ("chair_thigh_cross_slant", "living_room_chair", "self_right_down", "chair_seat", "selfie", "third"),
    ("kneeling_sit_back", "floor_window", "third_oblique_low", "flat_ground", "third", "selfie"),
    ("kneeling_upright", "floor_window", "third_oblique_low", "flat_ground", "third", "selfie"),
])
@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
def test_obsolete_leg_requests_are_rebuilt_with_current_support_and_camera(
    tmp_path, pose_id, scene_id, view_id, support_id, camera, new_camera, english, translation_applied,
):
    from astrbot_plugin_selfie_image.cos.leg_focus import has_leg_focus_contract

    legacy = (
        "本人看向自己双腿的第一人称主观视角。沿自身右侧腿线偏右斜俯拍。"
        f" 【legs:outfit】 【frame:leg_detail】 【pose:{pose_id}】"
        f" 【leg_view:{view_id}】 【leg_scene:{scene_id}】 【leg_support:{support_id}】"
        f" 【cam:{camera}】 【wear:black】 【outfit:reference】"
    )
    assert not has_leg_focus_contract(legacy)
    plugin = plugin_for_prompts(tmp_path, english)
    if translation_applied:
        plugin._translate_prompt_to_english = AsyncMock(
            side_effect=lambda text, **_kw: (text, {"applied": True})
        )
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, legacy, [ImageReference(data=b"external", mime_type="image/png")]
    ))
    assert has_leg_focus_contract(prompt)
    assert f"【cam:{new_camera}】" in prompt
    selected_view_id = re.search(r"【leg_view:([a-z_]+)】", prompt).group(1)
    if new_camera != camera:
        assert selected_view_id != view_id
    else:
        assert any(
            item[2]["id"] == selected_view_id and item[2]["camera"] == new_camera
            for item in compatible_leg_compositions(LEGFOCUS_POSE_BY_ID[pose_id])
        )
    assert prompt.count("左右均指人物自身") == 1
    if new_camera == "selfie":
        assert "第三人称" not in prompt
        expected_support = "flat_ground" if pose_id.startswith("kneeling") else support_id
        assert f"【leg_support:{expected_support}】" in prompt
    else:
        assert "第一人称" not in prompt
        selected_view_id = re.search(r"【leg_view:([a-z_]+)】", prompt).group(1)
        selected_view = LEGFOCUS_VIEW_BY_ID[selected_view_id]
        assert selected_view["prompt"] in prompt
        expected_camera_phrase = {
            "down": "向下倾斜",
            "level": "平视",
            "up": "仰拍",
        }[selected_view["elevation"]]
        assert expected_camera_phrase in prompt
        assert re.search(r"【leg_support:(?:raised_edge|chair_seat)】", prompt)


@pytest.mark.parametrize("query,pose_id,view_id,scene_id", [
    ("第一人称 落地窗前 并膝自然跪坐", "kneeling_sit_back", "self_forward_down", "floor_window"),
    ("第一人称 落地窗前 直身跪姿 偏左俯拍", "kneeling_upright", "self_left_down", "floor_window"),
    ("第三人称 室内桌边 直身跪姿 仰拍", "kneeling_upright", "third_oblique_low", "indoor_desk"),
])
def test_lying_and_kneeling_keep_support_projection_and_crop_in_final_prompt(
    tmp_path, query, pose_id, view_id, scene_id,
):
    plugin = plugin_for_prompts(tmp_path)
    action = build_leg_focus_action(query, has_refs=True, force_view=view_id)
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, action, [ImageReference(data=b"external", mime_type="image/png")]
    ))
    assert refs[0].data == b"external"
    assert f"【pose:{pose_id}】" in prompt
    assert f"【leg_scene:{scene_id}】" in prompt
    assert prompt.count(LEGFOCUS_POSE_BY_ID[pose_id]["prompt"]) == 1
    assert prompt.count(LEGFOCUS_VIEW_BY_ID[view_id]["prompt"]) == 1
    assert prompt.count(f"用户补充要求优先：{query}。") == 1
    assert "【outfit:reference】" in prompt
    if pose_id.startswith("kneeling_"):
        assert "【leg_support:flat_ground】" in prompt
    if pose_id == "kneeling_sit_back":
        assert "小腿与脚自然位于身后画外" in prompt


@pytest.mark.parametrize("pose_id", [
    "edge_knees_together_dangle", "edge_knees_together_ankles_apart",
    "chair_thigh_cross_slant",
])
def test_folded_and_forward_legs_do_not_randomly_use_head_on_level_camera(pose_id):
    action = build_leg_focus_action(force_pose=pose_id, force_view="self_forward_down")
    assert f"【pose:{pose_id}】" in action
    assert "【leg_view:self_forward_down】" in action
    assert has_leg_focus_contract(action)


def test_random_third_person_selection_keeps_front_views_and_side_variation():
    counts = Counter()
    with patch("astrbot_plugin_selfie_image.cos.leg_focus.random", random.Random(20261108)):
        for _ in range(400):
            action = build_leg_focus_action("第三人称")
            view_id = re.search(r"【leg_view:([a-z_]+)】", action).group(1)
            counts[LEGFOCUS_VIEW_BY_ID[view_id]["direction"]] += 1
    assert set(counts) == {"front", "oblique", "side"}, counts


def test_wider_first_person_framing_keeps_the_subjects_actual_visible_range(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    action = build_leg_focus_action(force_pose="kneeling_sit_back", force_view="self_forward_down")
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert prompt.count("第一人称主观视角") == 1
    assert "普通手机焦段和正常拍摄距离" in prompt
    assert "脚端依实际视线与遮挡自然入镜" in prompt
    assert "近侧大腿和膝盖不贴近镜头" in prompt
    assert "腰线至足部照片" not in prompt
    assert "双脚完整入镜" not in prompt


def test_suspended_knees_use_front_view_and_avoid_random_stirrup_socks():
    from astrbot_plugin_selfie_image.cos.leg_focus import LEGFOCUS_HOSIERY_STYLES

    pose_id = "edge_knees_together_ankles_apart"
    pose = LEGFOCUS_POSE_BY_ID[pose_id]
    assert pose["camera_views"]["third"] == ["third_front_low", "third_seated_oblique_down"]
    assert set(pose["camera_views"]["selfie"]) == {
        "self_forward_down", "self_left_down", "self_right_down",
    }
    assert "stirrup" in pose["disallowed_hosiery_kinds"]

    action = build_leg_focus_action(
        "黑丝", force_pose=pose_id, force_view="third_front_low",
    )
    assert "双脚离地后自然放松、彼此分开" in action
    assert not any(
        style["kind"] == "stirrup" and style["prompt"] in action
        for style in LEGFOCUS_HOSIERY_STYLES
    )
    with pytest.raises(LegFocusDataError, match="袜型不兼容"):
        build_leg_focus_action(
            "白色踩脚袜", force_pose=pose_id, force_view="third_front_low",
        )


@pytest.mark.parametrize("pose_id", ["edge_knees_together_dangle", "edge_knees_together_ankles_apart"])
def test_edge_leg_poses_keep_third_person_views_and_avoid_stirrup(pose_id):
    from astrbot_plugin_selfie_image.cos.leg_focus import LEGFOCUS_HOSIERY_STYLES

    pose = LEGFOCUS_POSE_BY_ID[pose_id]
    assert set(pose["camera_views"]) == {"selfie", "third"}
    assert pose["camera_views"]["third"]
    assert set(pose["camera_views"]["selfie"]) == {
        "self_forward_down", "self_left_down", "self_right_down",
    }
    assert "stirrup" in pose["disallowed_hosiery_kinds"]
    action = build_leg_focus_action(
        "黑丝", force_pose=pose_id, force_view="third_front_low",
    )
    assert "【leg_view:third_front_low】" in action
    assert not any(
        style["kind"] == "stirrup" and style["prompt"] in action
        for style in LEGFOCUS_HOSIERY_STYLES
    )


@pytest.mark.parametrize("query,expected_aspect", [("", "9:16"), ("方图", "1:1"), ("--ar 3:4", "3:4")])
def test_leg_batch_initial_square_neck_outfit_keeps_requested_aspect(tmp_path, query, expected_aspect):
    plugin = plugin_for_prompts(tmp_path)
    plugin.config.image_default_aspect_ratio = "自动"
    plugin.config.image_default_resolution = "1K"
    plugin.presets = SimpleNamespace(resolve=lambda prompt: {"prompt": prompt})
    outfit = next(item for item in LEGFOCUS_OUTFIT_POOL if item["id"] == "sleep_square_neck_slip")
    with patch("astrbot_plugin_selfie_image.cos.leg_focus.pick_leg_focus_outfit", return_value=outfit):
        action = build_leg_focus_action(query, force_pose="chair_thigh_cross_slant", force_view="third_oblique_low")
    assert "【outfit:sleep_square_neck_slip】" in action
    _, aspect, _, _, _ = plugin._resolve_image_preset(action)
    assert aspect == expected_aspect
    assert parse_prompt_options(action, default_aspect_ratio="自动")[1] == expected_aspect


def test_group_leg_description_is_not_routed_into_leg_mode(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    random.seed(5)
    action = build_group_selfie_action("多人合影 黑丝")
    intent = plugin.persona.analyze_selfie_intent(action)
    assert intent.is_group_photo and not intent.is_legs_only
    for language in ("zh", "en"):
        prompt = build_selfie_builtin_prompt(action, language=language)
        assert "【legs:outfit】" not in prompt


def test_close_selfie_has_one_framing_and_crop_waist_keeps_reference_context(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices", return_value=["close_portrait"]):
        action = build_selfie_look_action()
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert "近景胸像" in prompt
    assert "画面至少到腰线" not in prompt
    cropped = build_selfie_look_action("露腰", has_refs=True)
    assert "不另加沙发或床" in cropped
    assert "放松地坐着或靠在深色沙发/床边" not in cropped


def test_back_three_quarter_pose_survives_final_persona_prompt_without_hands_down(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    action = build_selfie_look_action(
        "背面侧身",
        scene_light_provider=lambda _kind: (["卧室窗边"], ["窗光"]),
    )
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))

    assert "【shot:back_three_quarter】" in prompt
    assert "背后三分之四角度" in prompt
    assert "双手按当前小动作自然配合" in prompt
    assert "双手放松垂在身侧" not in prompt


def test_back_three_quarter_group_alias_uses_the_matching_composition():
    action = build_group_selfie_action("两人背面侧身合影")

    assert "【shot:rear_three_quarter_group】" in action
    assert "背后三分之四角度" in action


@pytest.mark.parametrize("item_id,anchor", [
    ("studio_topdown_cluster_group", "光轴垂直向下"),
    ("living_rug_layered_recline_group", "可在地毯或沙发边随意坐靠"),
    ("window_seated_standing_group", "相机从窗侧前方轻俯拍"),
    ("lantern_corridor_staggered_group", "近处檐下照明灯照清面部"),
    ("petal_hot_spring_waterline_group", "池边壁灯照出石材颗粒"),
])
@pytest.mark.parametrize("english", [False, True])
def test_group_compound_survives_final_prompt_with_headshot_identity(tmp_path, item_id, anchor, english):
    from astrbot_plugin_selfie_image.prompts.group_prompt_pool import GROUP_COMPOSITIONS_BY_ID

    plugin = plugin_for_prompts(tmp_path, english)
    companion = ImageReference(data=b"companion-headshot", mime_type="image/png")
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices", return_value=[item_id]):
        action = plugin._build_group_selfie_action("三人合影", has_refs=True)
    selection = plugin._select_group_references([companion])
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, action, [companion], cos_selection=selection,
    ))

    assert GROUP_COMPOSITIONS_BY_ID[item_id]["prompt"] in prompt
    assert anchor in prompt
    assert "窗光或暖灯" not in prompt
    assert "竖屏手机近景半身" not in prompt
    assert "头像、遮挡或非人原型未能确认的部分视为未知" in prompt
    assert "各人体型不混用、互换或平均" in prompt
    assert plugin.persona.analyze_selfie_intent(action).is_group_photo


def test_reference_description_uses_locked_contract_scope(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    plugin.config = SimpleNamespace(image_ocr_model="")
    plugin._call_text_llm = AsyncMock(return_value="相同人物，长发。")
    contract = build_leg_focus_action("赤足", has_refs=True)
    _, meta = asyncio.run(plugin._describe_reference_images_for_generation(
        object(), [b"external"], prompt_contract=contract
    ))
    instruction = plugin._call_text_llm.call_args.args[1]
    assert contract in instruction
    assert "不要描述原图的姿势" in instruction
    assert "未被本次要求替换的衣物" in instruction
    assert "未展示或无法确认的身体特征未知" in instruction
    assert "按图片编号及图中人物分别记录" in instruction
    assert "不把服装模特或同伴的身材写成主角身材" in instruction
    assert "不估算具体身高、体重或围度" in instruction
    assert "用户要求明确指定沿用某张参考" in instruction
    assert meta["scope"] == "contract_identity"


def test_batch_keeps_user_supplement_without_locking_random_legwear(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    plugin._run_image_generation = AsyncMock(return_value={"success": True})

    async def run_shots(**kwargs):
        return [await kwargs["run_one"](index) for index in range(kwargs["total"])]

    plugin._run_counted_generation_shots = run_shots
    for source, action in (
        ("command-look-legs", build_leg_focus_action()),
        ("command-group-selfie", build_group_selfie_action("三人合影，手持同一束花")),
    ):
        with patch.object(plugin, "_build_leg_focus_action", wraps=plugin._build_leg_focus_action) as build_legs:
            asyncio.run(plugin._run_selfie_batches_unlocked(
                "", None, action, [], source, 2, "9:16", "1K", "失败"
            ))
            if source == "command-look-legs":
                assert all(not call.kwargs["force_legwear"] for call in build_legs.call_args_list)
            else:
                for call in plugin._run_image_generation.call_args_list[-2:]:
                    assert "三人合影，手持同一束花" in call.args[0]


@pytest.mark.parametrize("english,translation_applied", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("mode,query", [
    ("group", "三人侧身合影 黑丝"),
    ("selfie", "背对镜头"),
    ("selfie", "看看腿 第一人称 电竞椅 白色短袜"),
    ("selfie", "看看腿 第一人称 落地镜 白色短袜"),
])
def test_canvas_final_requests_use_the_same_mode_contracts(tmp_path, english, translation_applied, mode, query):
    plugin = plugin_for_prompts(tmp_path, english)
    if translation_applied:
        plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": True}))
    plugin.config = AICatConfig.from_dict({})
    plugin.persona.set_appearance_type("anime")
    plugin.persona.ensure_daily_selfie_profile = AsyncMock()
    session = {
        "id": "canvas", "template": "group" if mode == "group" else "selfie",
        "graph": {"mode": mode, "prompt": query, "count": 1},
        "slots": [{"id": "ref", "image_path": "reference.png"}],
    }
    store = SimpleNamespace(get=lambda _: session, attach_run_finish=lambda *_a, **_kw: None)
    plugin.studio = store
    plugin._resolve_studio_refs = lambda *_a, **_kw: ([(b"external", "image/png")], ["ref"])
    plugin._task_cancel_requested = lambda _: False
    plugin._web_task_timestamp = lambda: "now"
    state = {}
    plugin._set_web_image_task = lambda _, **fields: state.update(fields)
    plugin.get_web_image_task = lambda _: state
    plugin._wait_for_record_commits = AsyncMock()
    plugin._record_task = lambda _: None
    plugin._run_image_generation = AsyncMock(return_value={"success": True, "image_paths": ["generated.png"]})
    asyncio.run(plugin._run_studio_task("task", "canvas"))
    assert state["status"] == "succeeded", state.get("error")
    request = plugin._run_image_generation.call_args.kwargs
    action = request["original_prompt"]
    assert request["prompt"].count(extract_generated_action_contract(action)) == 1
    if mode == "group":
        assert plugin.persona.analyze_selfie_intent(action).is_group_photo
        assert "【legs:outfit】" not in request["prompt"]
        assert "柔光京阿尼" in request["prompt"]
    elif "看看腿" in query:
        framing = "mirror" if "落地镜" in query else "selfie"
        other_framing = "selfie" if framing == "mirror" else "mirror"
        assert LEGFOCUS_CAMERA_FRAMINGS[framing] in request["prompt"]
        assert LEGFOCUS_CAMERA_FRAMINGS[other_framing] not in request["prompt"]
        assert "【cam:selfie】" in action
        assert "白色短袜" in request["prompt"]
    else:
        assert "主角背对镜头" in request["prompt"]


def test_llm_group_contract_is_not_wrapped_again(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    action = build_group_selfie_action("背对镜头合影")
    prepared, _, _ = plugin._prepare_llm_selfie_action(action, False)
    assert prepared == action


@pytest.mark.parametrize("english", [False, True])
def test_group_explicit_identity_outfit_and_scene_survive_random_staging(tmp_path, english):
    plugin = plugin_for_prompts(tmp_path, english)
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": True}))
    random.seed(5)
    query = "两位男性，在咖啡馆穿黑色西装合影"
    action = build_group_selfie_action(query, has_identity_reference=True)
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert query in prompt
    for conflict in ("城市高处天台", "成年女性穿", "米色运动短裤", "粉色短裤"):
        assert conflict not in prompt


@pytest.mark.parametrize("english", [False, True])
def test_period_outfit_survives_final_prompt_conversion(tmp_path, english):
    from astrbot_plugin_selfie_image.features.persona import current_period, local_date_key

    plugin = plugin_for_prompts(tmp_path, english)
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": True}))
    outfit = "DAILY_OUTFIT_SENTINEL 蓝衬衫白长裙"
    plugin.persona.data["daily_selfie_profile"] = {
        "date": local_date_key(), "outfit": outfit,
        "outfit_by_period": {current_period(): outfit}, "source": "fallback",
    }
    action = build_selfie_look_action()
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert prompt.count(outfit) == 1


@pytest.mark.parametrize("english", [False, True])
def test_leg_face_request_uses_a_compatible_visible_face_crop(tmp_path, english):
    from astrbot_plugin_selfie_image.cos.leg_focus import has_leg_face_context, has_leg_focus_contract

    plugin = plugin_for_prompts(tmp_path, english)
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": True}))
    action = build_leg_focus_action("露脸 微笑")
    assert has_leg_face_context(action)
    assert has_leg_focus_contract(action)
    view_id = re.search(r"【leg_view:([a-z_]+)】", action).group(1)
    face_mode = re.search(r"【face_mode:(half|full)】", action).group(1)
    assert face_mode in LEGFOCUS_VIEW_BY_ID[view_id].get("face_modes", ["none"])
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert "微笑" in prompt
    assert "头部、脸部和肩部不入镜" not in prompt
    if "【face_mode:half】" in action:
        assert "头部到足部完整入镜" not in prompt
        assert "本次神态按 COS 表情模板执行" in prompt
    elif "【frame:full_outfit】" in action:
        assert "头部到足部完整入镜" in prompt
    else:
        assert "完整面部清晰进入画面" in prompt


def test_leg_focus_explicit_no_face_overrides_automatic_framing():
    action = build_leg_focus_action("不露脸", force_pose="standing_weight_shift", force_camera="third")
    assert "头部与面部保持画外" in action
    assert "【face_mode:none】" in action
    assert "【legs_face:context】" not in action
    assert "【leg_expression:" not in action


def test_leg_shoulder_crop_locks_upper_edge_for_the_sofa_oblique_view():
    action = build_leg_focus_action(
        "沙发侧坐 右前方斜俯拍 35度 到肩不露脸",
        force_pose="sofa_side_sit_knees_together",
        force_view="third_seated_oblique_down",
        force_crop_mode="shoulder_crop",
    )

    assert "【crop_mode:shoulder_crop】" in action
    assert "【leg_view:third_seated_oblique_down】" in action
    assert "【pose:sofa_side_sit_knees_together】" in action
    assert "画面上缘严格裁在肩线下方" in action
    assert "头部与面部保持画外" in action
    for conflicting_crop in (
        "头部到足部完整入镜", "允许上身、肩颈和头脸入画", "不强制裁过肩部", "头脸可自然入画",
    ):
        assert conflicting_crop not in action


def test_explicit_pose_and_view_can_override_random_compatibility_without_exposing_ids():
    from astrbot_plugin_selfie_image.cos.leg_focus import (
        LEGFOCUS_POSE_BY_ID, LegFocusDataError, compatible_leg_compositions,
    )

    pose_id, view_id = "kneeling_sit_back", "third_front_low"
    assert not compatible_leg_compositions(LEGFOCUS_POSE_BY_ID[pose_id], camera="third", view_id=view_id)
    action = build_leg_focus_action(force_pose=pose_id, force_view=view_id)
    assert f"【pose:{pose_id}】" in action
    assert f"【leg_view:{view_id}】" in action
    assert has_leg_focus_contract(action)

    for _ in range(20):
        random_action = build_leg_focus_action()
        random_pose = re.search(r"【pose:([a-z_]+)】", random_action).group(1)
        random_view = re.search(r"【leg_view:([a-z_]+)】", random_action).group(1)
        assert any(
            item[2]["id"] == random_view
            for item in compatible_leg_compositions(LEGFOCUS_POSE_BY_ID[random_pose])
        )

    for kwargs, secret in (
        ({"force_view": "private_camera_id_7"}, "private_camera_id_7"),
        ({"force_pose": "private_pose_id_7"}, "private_pose_id_7"),
    ):
        with pytest.raises(LegFocusDataError) as raised:
            build_leg_focus_action(**kwargs)
        assert secret not in str(raised.value)
        assert not re.search(r"\b[a-z]+_[a-z0-9_]+\b", str(raised.value))


def test_leg_angle_parser_selects_structured_yaw_pitch_and_height():
    from astrbot_plugin_selfie_image.cos.leg_focus import parse_requested_leg_angles

    filters = parse_requested_leg_angles("第三人称 右前45度 俯视35度 高于肩线")
    assert filters["yaw_range"] == (40, 50)
    assert filters["pitch_range"] == (30, 40)
    assert filters["camera_height"] == "above_shoulder"
    action = build_leg_focus_action(
        "沙发侧坐 第三人称 右前45度 俯视35度 高于肩线",
        force_pose="sofa_side_sit_knees_together",
    )
    assert "向下倾斜约35度" in action
    assert "人物右前方" in action


def test_leg_face_modes_produce_distinct_face_crops():
    half = build_leg_focus_action(
        force_pose="standing_weight_shift", force_camera="third",
        force_framing="full_outfit", force_face_mode="half",
    )
    full = build_leg_focus_action(
        force_pose="standing_weight_shift", force_camera="third",
        force_framing="full_outfit", force_face_mode="full",
    )

    assert "【face_mode:half】" in half
    assert "仅呈现自然侧脸或半脸" in half
    assert "完整面部清晰进入画面" not in half
    assert "【face_mode:full】" in full
    assert "完整面部清晰进入画面" in full


@pytest.mark.parametrize(
    ("phrase", "mode", "crop"),
    [
        ("正脸入镜", "full", "完整面部清晰进入画面"),
        ("完整面部", "full", "完整面部清晰进入画面"),
        ("半脸", "half", "仅呈现自然侧脸或半脸"),
        ("侧脸", "half", "仅呈现自然侧脸或半脸"),
    ],
)
def test_leg_face_crop_aliases_open_the_requested_mode(phrase, mode, crop):
    action = build_leg_focus_action(phrase)

    assert f"【face_mode:{mode}】" in action
    assert crop in action


def test_leg_batch_caps_hosiery_and_interleaves_categories():
    from astrbot_plugin_selfie_image.generation.selfie_batch_workflow import _plan_legwear_categories

    for total in range(2, 25):
        categories = _plan_legwear_categories(total)
        hosiery_count = sum(category != "bare_legs" for category in categories)
        assert len(categories) == total
        assert hosiery_count <= total // 2
        assert all(left != right for left, right in zip(categories, categories[1:]))
    assert _plan_legwear_categories(10).count("bare_legs") == 5


@pytest.mark.parametrize("query,expected", [
    ("不要他拍，自拍", "selfie"),
    ("不要第三人称，第一视角", "first"),
    ("不要自拍，第一视角", "first"),
    ("不要自拍", "third"),
    ("非自拍", "third"),
    ("不要使用第三人称，自拍", "selfie"),
])
def test_cos_camera_negation_is_not_a_positive_camera_request(query, expected):
    from astrbot_plugin_selfie_image.cos.cos_looks import parse_requested_cos_camera

    assert parse_requested_cos_camera(query) == expected
    action = build_cos_look_action(query, force_id="ancient_white_blue_backless_gauze")
    assert f"【cam:{expected}】" in action


@pytest.mark.parametrize("query", ["穿红色连衣裙", "穿上红色连衣裙", "身穿黑色西装"])
@pytest.mark.parametrize("english", [False, True])
def test_selfie_outfit_override_does_not_keep_a_daily_outfit_lock(tmp_path, query, english):
    from astrbot_plugin_selfie_image.features.persona import current_period, local_date_key

    plugin = plugin_for_prompts(tmp_path, english)
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": True}))
    plugin.persona.data["daily_selfie_profile"] = {
        "date": local_date_key(), "outfit": "OLD_DAILY_OUTFIT",
        "outfit_by_period": {current_period(): "OLD_DAILY_OUTFIT"}, "source": "fallback",
    }
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices", return_value=["mirror_half"]):
        action = build_selfie_look_action(query)
    assert plugin.persona.analyze_selfie_intent(action).change_clothes
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert query in prompt
    for conflict in ("OLD_DAILY_OUTFIT", "今日穿搭", "今日上衣", "resolved daily outfit"):
        assert conflict not in prompt


@pytest.mark.parametrize("command,label", [
    ("cmd_selfie", "自拍"), ("cmd_look_cos", "看看COS"),
    ("cmd_look_legs", "看看腿"), ("cmd_group_selfie", "合影"),
])
@pytest.mark.parametrize("ratio,resolution,default_ratio", [
    ("1:1", "2K", "9:16"), ("9:16", "4K", "9:16"), ("3:4", "2K", "自动"),
])
@pytest.mark.parametrize("use_preset", [False, True])
def test_commands_keep_explicit_image_options(tmp_path, command, label, ratio, resolution, default_ratio, use_preset):
    from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

    plugin = plugin_for_prompts(tmp_path)
    plugin.config = AICatConfig.from_dict({})
    plugin.config.image_default_aspect_ratio = default_ratio
    plugin.presets = ImagePresetManager(tmp_path)
    preset = "OPTION_TEST_PRESET" if use_preset else ""
    if use_preset:
        plugin.presets.add(preset, "柔和灯光 16:9 --ar 16:9 --res 4K")
    plugin._quota_error_message = lambda *_a: ""
    plugin._rate_limit_error_message = lambda *_a: ""
    plugin._event_reference_images = AsyncMock(return_value=[])
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
    plugin._build_contextual_progress_text = AsyncMock(return_value="progress")
    plugin._record_bot_text_context = lambda *_a: None
    plugin._image_batch_queue_expected = lambda *_a: False
    captured = {}
    plugin.start_command_image_task = lambda *_a, **kw: captured.update(kw["summary"]) or "task"
    event = SimpleNamespace(message_str=f"/{label} {preset} 微笑 --ar {ratio} --res {resolution}", plain_result=lambda text: text)

    async def invoke():
        return [item async for item in getattr(plugin, command)(event)]

    asyncio.run(invoke())
    assert captured["aspect_ratio"] == ratio
    assert captured["resolution"] == resolution
    assert captured["preset_name"] == preset


@pytest.mark.parametrize("text", [
    "眼罩横向贴合双眼区域与上鼻梁", "佩戴方形耳坠", "衣服有纵向开口",
    "horizontal stripes on the dress", "square-neck dress", "landscape painting on the wall",
])
def test_outfit_and_prop_directions_do_not_change_canvas_aspect(text):
    assert extract_prompt_aspect_ratio(text) == ""
    assert parse_prompt_options(text, default_aspect_ratio="3:4")[1] == "3:4"


@pytest.mark.parametrize("text,expected", [
    ("横向", "16:9"), ("画面横向", "16:9"), ("横向构图", "16:9"),
    ("纵向构图", "9:16"), ("方形画布", "1:1"), ("正方形", "1:1"),
    ("landscape format", "16:9"), ("portrait orientation", "9:16"),
    ("square canvas", "1:1"),
])
def test_canvas_direction_requests_still_set_aspect(text, expected):
    assert extract_prompt_aspect_ratio(text) == expected


@pytest.mark.parametrize("query,default_ratio,expected,resolution,preset_value", [
    ("", "9:16", "9:16", "自动", ""),
    ("", "3:4", "3:4", "自动", ""),
    ("", "1:1", "1:1", "自动", ""),
    ("", "16:9", "16:9", "自动", ""),
    ("", "自动", "自动", "自动", ""),
    ("眼罩横向贴合双眼", "9:16", "9:16", "自动", ""),
    ("佩戴方形耳坠", "9:16", "9:16", "自动", ""),
    ("横屏", "9:16", "16:9", "自动", ""),
    ("画面横向", "9:16", "16:9", "自动", ""),
    ("方图", "9:16", "1:1", "自动", ""),
    ("尺寸 1024x1536", "9:16", "2:3", "自动", ""),
    ("--ar 16:9 --res 2K", "9:16", "16:9", "2K", ""),
    ("", "9:16", "3:4", "2K", '{"prompt":"柔和灯光","aspect_ratio":"3:4","resolution":"2K"}'),
    ("--ar 9:16 --res 1K", "9:16", "9:16", "1K", "柔和灯光 16:9 --ar 16:9 --res 4K"),
    ("16:9", "9:16", "16:9", "自动", "柔和灯光 9:16"),
    ("", "3:4", "9:16", "自动", "柔和灯光 9:16"),
])
@pytest.mark.parametrize("framing_id", ["", "side_profile_4_5"])
def test_cos_command_canvas_parameters_reach_every_batch_request(
    tmp_path, monkeypatch, query, default_ratio, expected, resolution, preset_value, framing_id,
):
    from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

    plugin = plugin_for_prompts(tmp_path)
    plugin.config = AICatConfig.from_dict({})
    plugin.config.image_default_aspect_ratio = default_ratio
    plugin.presets = ImagePresetManager(tmp_path)
    preset_name = "CANVAS_TEST_PRESET" if preset_value else ""
    if preset_value:
        assert plugin.presets.add(preset_name, preset_value)[0]
    plugin._quota_error_message = lambda *_a: ""
    plugin._rate_limit_error_message = lambda *_a: ""
    plugin._event_reference_images = AsyncMock(return_value=[])
    plugin._build_contextual_progress_text = AsyncMock(return_value="progress")
    plugin._record_bot_text_context = lambda *_a: None
    plugin._image_batch_queue_expected = lambda *_a: False
    plugin._run_image_generation = AsyncMock(return_value={"success": True})
    captured = {}
    plugin.start_command_image_task = lambda *_a, **kw: captured.update(kw) or "task"

    async def run_shots(**kwargs):
        return [await kwargs["run_one"](index) for index in range(kwargs["total"])]

    plugin._run_counted_generation_shots = run_shots
    build_action = plugin._build_cos_look_action

    def build_blindfold_action(*args, **kwargs):
        kwargs.update(force_id="ninghongye_plain_white_snake", camera="third")
        return build_action(*args, **kwargs)

    monkeypatch.setattr(plugin, "_build_cos_look_action", build_blindfold_action)
    monkeypatch.setattr("astrbot_plugin_selfie_image.cos.cos_looks.random", random.Random(0))
    if framing_id:
        def fixed_framing(**kwargs):
            return dict(
                COS_FRAMING_CLASSES[framing_id], view_id=framing_id,
                outfit_text=kwargs["outfit"], extra_request_text=kwargs["extra_request"],
                randomized_from_options=False, explicit=False, composition={},
            )

        monkeypatch.setattr("astrbot_plugin_selfie_image.cos.cos_looks.pick_cos_framing", fixed_framing)
    event = SimpleNamespace(
        message_str=f"/看看COS 10 {preset_name} {query}", plain_result=lambda text: text,
    )

    async def invoke():
        output = [item async for item in plugin.cmd_look_cos(event)]
        assert output
        await captured["runner"]("")

    asyncio.run(invoke())
    summary = captured["summary"]
    assert "眼罩横向贴合" in summary["original_prompt"]
    if framing_id:
        assert "4:5" in summary["original_prompt"]
    assert summary["requested_count"] == 10
    assert summary["aspect_ratio"] == expected
    assert summary["resolution"] == resolution
    assert summary["preset_name"] == preset_name
    assert plugin._run_image_generation.call_count == 10
    for call in plugin._run_image_generation.call_args_list:
        assert call.args[1:3] == (expected, resolution)


@pytest.mark.parametrize("has_refs", [False, True])
def test_crop_waist_expansion_deduplicates_builtin_and_retains_extra(tmp_path, has_refs):
    from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager

    plugin = plugin_for_prompts(tmp_path)
    plugin.config = AICatConfig.from_dict({})
    plugin.presets = ImagePresetManager(tmp_path)
    expanded, _, _, _ = plugin._expand_user_text_with_preset("露腰，手持红色雨伞")
    action = build_selfie_look_action(expanded, has_refs)
    assert action.count("唯一调整是将原有上衣的下摆缩短至露出自然腰线的长度") == 1
    assert "手持红色雨伞" in action
    if has_refs:
        assert "姿势、表情、机位、场景和光线沿用参考图" in action
        assert "放松地坐着或靠在深色沙发/床边" not in action
    plugin.presets.add("漏腰", "露腰，自定义青色背景，手持蓝色雨伞")
    custom, _, _, _ = plugin._expand_user_text_with_preset("露腰")
    assert "自定义青色背景，手持蓝色雨伞" in build_selfie_look_action(custom, has_refs)


@pytest.mark.parametrize("english", [False, True])
def test_special_cos_keeps_user_supplement_in_final_prompt(tmp_path, english):
    plugin = plugin_for_prompts(tmp_path, english)
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": True}))
    look_id = "original_dream_angel_white_wing"
    action = build_cos_look_action("手持红色雨伞", force_id=look_id)
    assert extract_user_prompt(action) == "手持红色雨伞"
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert "手持红色雨伞" in prompt
    assert get_cos_look_by_id(look_id)["prompt"] in prompt
    for marker in ("【cos_pose:", "【cos_scene:", "【cos_framing:"):
        assert marker not in prompt


def test_llm_cos_contract_is_not_wrapped_again(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    action = build_cos_look_action("手持红色雨伞", force_id="original_dream_angel_white_wing")
    assert plugin._prepare_llm_selfie_action(action, False)[0] == action


@pytest.mark.parametrize("query", ["不要微笑", "不需要露脸", "不要看向镜头", "不露脸 微笑"])
def test_negated_leg_face_request_keeps_the_default_crop(query):
    action = build_leg_focus_action(query)
    assert "【frame:leg_detail】" in action
    assert "【legs_face:context】" not in action


def test_leg_face_request_follows_the_selected_view_face_policy():
    with pytest.raises(LegFocusDataError, match="不支持指定的露脸方式"):
        build_leg_focus_action("露脸 自拍", force_view="self_forward_down")

    mirror = build_leg_focus_action("露脸 自拍", force_view="self_mirror_standing_front_level")
    assert "【cam:selfie】" in mirror
    assert "【face_mode:half】" in mirror


@pytest.mark.parametrize("combo_id", ["combo_01", "combo_08", "combo_06", "combo_10"])
def test_leg_combo_cleans_stale_action_clauses_and_keeps_locked_body_anchors(monkeypatch, caplog, combo_id):
    from astrbot_plugin_selfie_image.cos import leg_focus

    combo = leg_focus.LEGFOCUS_COMBO_BY_ID[combo_id]
    pose = leg_focus.LEGFOCUS_POSE_BY_ID[combo["pose"]]
    monkeypatch.setitem(leg_focus.LEGFOCUS_POSE_BY_ID, pose["id"], {
        **pose,
        "prompt": pose["prompt"] + "正面平拍，镜头与肩同高；全身入镜。回头看镜头。抬头看镜头。",
    })
    action = leg_focus.build_leg_focus_action(combo_id)
    for conflict in ("正面平拍", "与肩同高", "全身入镜", "回头看镜头", "抬头看镜头"):
        assert conflict not in action
    assert pose["prompt"] in action
    assert action.count("本张姿势支撑：") == 1
    assert action.count("承托位置硬约束：") == 1
    assert "姿态可维持" in action[:300]
    assert "手部支撑硬约束：" in action
    assert f"【leg_support:{combo['support']}】" in action
    assert f"【crop_mode:{combo['crop_mode']}】" in action
    assert leg_focus.has_leg_focus_contract(action)
    assert "leg prompt conflict cleanup" in caplog.text


@pytest.mark.parametrize("scene", ["床上", "沙发", "沙滩垫"])
def test_kneeling_rejects_soft_support_before_prompt_assembly(scene):
    with pytest.raises(LegFocusDataError, match="不兼容"):
        build_leg_focus_action(scene, force_pose="kneeling_sit_back")


@pytest.mark.parametrize("combo_id", ["combo_05", "combo_03"])
def test_visible_face_requires_a_real_expression_template(monkeypatch, combo_id):
    from astrbot_plugin_selfie_image.cos import cos_looks

    monkeypatch.setattr(cos_looks, "_pick_scene_expression", lambda *_: ("", ""))
    with pytest.raises(LegFocusDataError, match="COS 表情模板"):
        build_leg_focus_action(combo_id)


def test_final_leg_prompt_cleanup_uses_effective_combo_angle_and_crop():
    from astrbot_plugin_selfie_image.cos.leg_focus import clean_leg_focus_prompt

    action = build_leg_focus_action("combo_01")
    dirty = action + "\n参考描述：与膝等高，正面平拍。回头看镜头。全身入镜。\n同侧髋膝踝连续。"
    final = clean_leg_focus_prompt(dirty, action)
    assert "与膝等高" not in final
    assert "正面平拍" not in final
    assert "回头看镜头" not in final
    assert "全身入镜" not in final
    assert "同侧髋膝踝连续" in final
    assert action in final
    assert clean_leg_focus_prompt(final, action) == final
    assert clean_leg_focus_prompt("普通绘图提示词") == "普通绘图提示词"


def test_reported_supine_combo_uses_one_support_and_consistent_camera_height():
    action = build_leg_focus_action("combo_04 沙滩垫")
    assert "【angle:pitch=0,yaw=90】" in action
    assert "【leg_scene:beach_mat】" in action
    assert "机位与人物肩线同高" not in action
    assert "腿部与唯一主承托面附近" in action
    assert "无遮挡侧前方" not in action
    assert "同一张宽长沙滩垫完整承托" in action
    assert "低软垫" not in action
    assert "主承托面类型：ground" in action
    assert action.count("本张姿势支撑：") == 1


def test_random_leg_selection_never_restores_risky_poses_through_combos_or_details():
    from astrbot_plugin_selfie_image.cos import leg_focus

    with patch.object(leg_focus.random, "random", return_value=0):
        for _ in range(80):
            action = leg_focus.build_leg_focus_action()
            pose_id = re.search(r"【pose:([a-z_]+)】", action).group(1)
            pose = leg_focus.LEGFOCUS_POSE_BY_ID[pose_id]
            assert pose.get("risk") != "high"
            detail = re.search(r"【pose_detail:([a-z_]+)】", action)
            if detail:
                assert next(item for item in pose["detail_variants"] if item["id"] == detail.group(1)).get("risk") != "high"
    explicit = leg_focus.build_leg_focus_action(force_pose="edge_knees_together_dangle", force_pose_detail="one_toe_soft_flex")
    assert "【pose_detail:one_toe_soft_flex】" in explicit


@pytest.mark.parametrize("source,query", [
    ("command-selfie", "穿红色连衣裙"),
    ("command-group-selfie", "两位男性，在咖啡馆穿黑色西装合影"),
    ("command-look-legs", "露脸 微笑"),
    ("command-look-cos", "梦境天使白翼 手持红色雨伞"),
])
def test_batch_rebuild_preserves_prompt_fixes(tmp_path, source, query):
    plugin = plugin_for_prompts(tmp_path)
    builders = {
        "command-selfie": build_selfie_look_action,
        "command-group-selfie": build_group_selfie_action,
        "command-look-legs": build_leg_focus_action,
        "command-look-cos": build_cos_look_action,
    }
    action = builders[source](query)
    plugin._run_image_generation = AsyncMock(return_value={"success": True})

    async def run_shots(**kwargs):
        return [await kwargs["run_one"](index) for index in range(kwargs["total"])]

    plugin._run_counted_generation_shots = run_shots
    asyncio.run(plugin._run_selfie_batches_unlocked(
        "", None, action, [], source, 3, "9:16", "1K", "失败", rebuild_extra_request=query,
    ))
    assert plugin._run_image_generation.call_count == 3
    for call in plugin._run_image_generation.call_args_list:
        prompt = call.args[0]
        assert prompt.count("身材保持：") == 1
        assert (
            "头像、遮挡或非人原型未能确认的部分视为未知"
            if source == "command-group-selfie" else "未展示或无法确认的身体特征视为未知"
        ) in prompt
        if source == "command-selfie":
            assert "穿红色连衣裙" in prompt
            assert "今日穿搭" not in prompt
        elif source == "command-group-selfie":
            assert query in prompt
            assert "城市高处天台" not in prompt
        elif source == "command-look-legs":
            assert "微笑" in prompt
            assert "头部、脸部和肩部不入镜" not in prompt
        else:
            assert "手持红色雨伞" in prompt
            assert "【cos_mode:special】" in prompt


@pytest.mark.parametrize("builder", [build_selfie_look_action, build_third_person_look_action, build_group_selfie_action])
def test_explicit_gaze_is_not_overridden_by_camera_defaults(tmp_path, builder):
    plugin = plugin_for_prompts(tmp_path)
    for seed in range(12):
        random.seed(seed)
        action = builder("不看镜头，目光看向侧边")
        prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
        assert "不看镜头，目光看向侧边" in prompt
        for forced in ("必须看向镜头", "眼神对焦镜头", "优先与镜头有眼神交流", "正对镜头时自然看向镜头", "对镜头轻轻点头笑"):
            assert forced not in prompt


def test_quick_draw_variants_are_composed_before_sending(tmp_path):
    plugin = plugin_for_prompts(tmp_path)
    plugin.config = AICatConfig.from_dict({})
    plugin._validate_web_test_selection = lambda _: None
    plugin._find_web_retry_target = lambda *_a, **_kw: SimpleNamespace(label="test")
    plugin._record_task = lambda _: None
    plugin._run_image_generation = AsyncMock(return_value={"success": True, "image_paths": ["generated.png"]})
    plugin.build_creative_variations = lambda *_a, **_kw: [
        {"prompt": "自然自拍，窗边"}, {"prompt": "自然自拍，书桌边"},
    ]
    result = asyncio.run(plugin.web_test_image({
        "prompt": "自然自拍", "use_selfie_reference": True,
        "variation_enabled": True, "count": 2,
    }))
    assert result["success"], result.get("error")
    for call, scene in zip(plugin._run_image_generation.call_args_list, ("窗边", "书桌边")):
        assert scene in call.kwargs["prompt"]
        assert "参考图一是主角身份锚点" in call.kwargs["prompt"]
        assert call.kwargs["refs"][0].data == b"identity"


@pytest.mark.parametrize("refs", [[], [ImageReference(data=b"external", mime_type="image/png")]])
def test_plain_drawing_requests_preserve_the_user_prompt(tmp_path, refs):
    plugin = plugin_for_prompts(tmp_path)
    plugin._run_image_generation = AsyncMock(return_value={"success": True})
    raw = "正面站姿，摄影者留在画外；只按参考服装，不额外换装。"
    asyncio.run(plugin._draw_passthrough_once(None, raw, "9:16", "1K", refs, "command-draw"))
    call = plugin._run_image_generation.call_args
    assert call.args[0] == raw
    assert call.args[3] == refs


@pytest.mark.parametrize("mode", ["selfie", "third", "group", "cos", "legs"])
@pytest.mark.parametrize("has_identity", [False, True])
@pytest.mark.parametrize("english,translated", [(False, False), (True, False), (True, True)])
def test_body_continuity_reaches_final_prompts_without_fixing_a_build(
    tmp_path, mode, has_identity, english, translated,
):
    plugin = plugin_for_prompts(tmp_path, english)
    plugin._persona_identity_reference = lambda **_kw: (
        ImageReference(data=b"identity-headshot", mime_type="image/png") if has_identity else None
    )
    plugin._translate_prompt_to_english = AsyncMock(
        side_effect=lambda text, **_kw: (text, {"applied": translated})
    )
    action = realism_action(mode, "auto", "不看镜头，保持原定姿势")
    companions = [ImageReference(data=b"companion-headshot", mime_type="image/png")] if mode == "group" else []
    selection = plugin._select_group_references(companions) if mode == "group" else None
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(
        None, action, companions, cos_selection=selection,
    ))
    use_english = english and translated
    assert prompt.count("Body continuity:" if use_english else "身材保持：") == 1
    if mode == "group":
        rules = (
            (
                "Headshots, occlusion and non-human sources leave unseen traits unknown",
                "without guessing build from faces, names or clothing, inventing measurements or a fixed template",
                "without copying the reference pose",
                "only an explicit user request changes named traits or stylized proportions",
                "Fit outfits to the person",
                "averaging or swapping bodies",
            ) if use_english else (
                "头像、遮挡或非人原型未能确认的部分视为未知",
                "不从脸型、名字或衣服推定身材、尺寸或固定模板",
                "不复制参考姿势",
                "仅用户明确要求可调整指定特征或风格化比例",
                "衣装适配本人",
                "各人体型不混用、互换或平均",
            )
        )
        for rule in rules:
            assert rule in prompt
        assert [ref.data for ref in refs] == ([b"identity-headshot"] if has_identity else []) + [b"companion-headshot"]
        if has_identity:
            assert ("reference image 1 belongs only to the main subject" if use_english else "参考图一仅对应主角") in prompt
        else:
            assert ("all supplied companion references belong only to companions" if use_english else "所有同伴参考仅对应同伴，不借作主角身份") in prompt
    else:
        assert ("unseen or uncertain body traits unknown" if use_english else "未展示或无法确认的身体特征视为未知") in prompt
        assert ("invent measurements or a fixed body template" if use_english else "不编造尺寸或套用固定身材模板") in prompt
        assert ("without copying the reference pose" if use_english else "不复制原图姿势") in prompt
        assert ("Only an explicit user request" if use_english else "只有用户明确要求时") in prompt
        assert ("costume character designs do not supply a replacement build" if use_english else "不迁移服装参考人物或角色原设的体型") in prompt
        if has_identity:
            assert refs[0].data == b"identity-headshot"
            assert ("selected main identity reference only for reliably visible" if use_english else "本次选定的主角身份参考中可靠可见") in prompt
        else:
            assert ("body traits explicitly established" if use_english else "仅沿用当前人设中明确设定的身体特征") in prompt
    if mode == "legs":
        assert ("confirmed leg shape, thickness, and thigh-to-calf relationships" if use_english else "能确认的腿型、粗细与大腿小腿关系") in prompt
    assert prompt.count(expected_rendered_action_contract(action, "auto", has_refs=bool(refs))) == 1


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("mode", ["selfie", "group", "cos", "legs"])
def test_body_continuity_also_covers_direct_builtin_prompts(language, mode):
    action = realism_action(mode, "anime")
    prompt = build_selfie_builtin_prompt(action, language=language, has_reference_image=True)
    assert prompt.count("Body continuity:" if language == "en" else "身材保持：") == 1
    assert ("headshot" if language == "en" else "头像") in prompt.lower()
    if mode == "group":
        assert ("averaging or swapping bodies" if language == "en" else "各人体型不混用、互换或平均") in prompt


@pytest.mark.parametrize("english", [False, True])
def test_wardrobe_body_never_replaces_headshot_identity(tmp_path, english):
    plugin = plugin_for_prompts(tmp_path, english)
    plugin.persona.current_wardrobe_item = lambda: SimpleNamespace(id="test", name="宽松猫纹短裤")
    plugin.persona.current_wardrobe_reference = lambda: ImageReference(data=b"outfit-model", mime_type="image/png")
    action = build_selfie_look_action()
    prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert [ref.data for ref in refs] == [b"identity", b"outfit-model"]
    assert ("custom wardrobe clothing reference" if english else "自定义衣橱服装参考图") in prompt
    assert ("costume character designs do not supply a replacement build" if english else "不迁移服装参考人物或角色原设的体型") in prompt
    assert ("unseen or uncertain body traits unknown" if english else "未展示或无法确认的身体特征视为未知") in prompt


@pytest.mark.parametrize("mode", ["selfie", "group", "cos", "legs"])
def test_explicit_body_change_does_not_get_dropped(tmp_path, mode):
    plugin = plugin_for_prompts(tmp_path)
    query = "只让手臂更有肌肉感，其余体型保持；改为Q版比例"
    action = realism_action(mode, "anime", query)
    prompt, _, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    assert query in prompt
    if mode == "group":
        assert "仅用户明确要求可调整指定特征或风格化比例" in prompt
    else:
        assert "只有用户明确要求时才改变指定的身体特征或风格化比例" in prompt
        assert "包括明确要求的 Q 版变换" in prompt


def test_cos_body_templates_are_removed_without_changing_clothing():
    firefly = get_cos_look_by_id("firefly_star_rail_sleeping_cabin")["prompt"]
    white_shirt = get_cos_look_by_id("original_chiaroscuro_white_shirt")["prompt"]
    assert "身形成熟丰润" not in firefly
    assert "腿部比例修长" not in firefly
    assert "S型轮廓" not in firefly
    assert "自然纤细的成年人体比例" not in white_shirt
    for prompt in (firefly, white_shirt):
        assert "不预设" in prompt
        assert "可确认" in prompt
    assert "宽大白色棉质纽扣衬衫" in white_shirt
    assert "黑色宽松" in get_cos_look_by_id("zzz_sunna_private_sportswear")["prompt"]


@pytest.mark.parametrize("mode", ["selfie", "group", "cos", "legs"])
def test_selfie_retry_keeps_visible_body_without_fixed_proportions(tmp_path, mode):
    plugin = plugin_for_prompts(tmp_path)
    action = realism_action(mode, "anime")
    plugin.config.image_enable_llm_tool = True
    plugin.config.image_max_image_size_mb = 10
    plugin._last_llm_generation = lambda *_a: {"kind": "selfie", "params": {"action": action}}
    record = {"id": "record", "image_code": "code", "original_prompt": action,
              "generated_image_paths": ["previous.png"]}
    plugin._llm_retry_source_record = lambda *_a: record
    plugin._remember_llm_generation = lambda *_a: None
    plugin._update_last_llm_generation = lambda *_a, **_kw: None
    previous = ImageReference(data=b"previous-result", mime_type="image/png")
    current = ImageReference(data=b"current-reference", mime_type="image/png")
    plugin._load_retry_source_image = lambda *_a: previous
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([current], 1, 0))
    plugin._quoted_reply_ids = lambda _event: []
    plugin._lookup_prompt_image = lambda *_args: (record, "image match", [])
    plugin._run_llm_image_request = AsyncMock(return_value="ok")
    final_contract = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, [current]))[0]
    revised = final_contract + "\n本轮修订：身材比例不对，保留用户指定的Q版风格。"
    plugin._call_text_llm = AsyncMock(return_value=json.dumps({
        "prompt": revised,
        "generation_mode": "img2img", "preserve": ["原提示词中的身体与风格要求"],
        "change": ["身材比例按本轮反馈修正"],
        "reference_roles": [{"image_index": 1, "role": "AI身份参考",
                             "instruction": "保留可见身份与身体特征，不复制参考姿势"}],
        "aspect_ratio": "",
    }, ensure_ascii=False))

    assert asyncio.run(plugin.tool_retry_last_generation(None, "身材比例不对，保留Q版风格")) == "ok"
    call = plugin._run_llm_image_request.call_args
    prompt = call.args[1]
    assert prompt.count("身材保持：") == 1
    if mode == "group":
        assert "头像、遮挡或非人原型未能确认的部分视为未知" in prompt
        assert "不从脸型、名字或衣服推定身材、尺寸或固定模板" in prompt
    else:
        assert "未展示或无法确认的身体特征视为未知" in prompt
        assert "不编造尺寸或套用固定身材模板" in prompt
    assert "7至7.5头身" not in prompt
    assert final_contract in prompt
    assert "身材比例不对，保留用户指定的Q版风格" in prompt
    # Explicit current references must not silently acquire the recent output.
    assert call.kwargs["reference_images"] == [current]
    payload = json.loads(plugin._call_text_llm.call_args.args[1])
    assert payload["base_prompt"] == action
    assert payload["feedback"] == "身材比例不对，保留Q版风格"
    if mode == "group":
        assert "各人体型不混用、互换或平均" in prompt
        assert "合影中参考图一只锚定主角" not in prompt
    if mode == "legs":
        assert "未知腿部不预设" in prompt
