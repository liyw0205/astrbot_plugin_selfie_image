"""Capture final requests through command parsing and the real batch runner."""

import asyncio
import json
import os
import random
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts.group_prompt_pool import GROUP_COMPOSITIONS_BY_ID, group_outfit_record_context
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager


COMMANDS = {
    "cos_third": ("cmd_look_cos", "/看看COS 2 洛琪希·奶油睡衣 他拍 自然站姿 摄影棚"),
    "cos_selfie": ("cmd_look_cos", "/看看COS 2 洛琪希·奶油睡衣 自拍 自然站姿 摄影棚"),
    "cos_first": ("cmd_look_cos", "/看看COS 2 洛琪希·奶油睡衣 第一视角 自然站姿 摄影棚"),
    "cos_rear": ("cmd_look_cos", "/看看COS 2 洛琪希·奶油睡衣 他拍 背面发型近景"),
    "cos_back": ("cmd_look_cos", "/看看COS 2 希露菲叶特 他拍 背身"),
    "cos_blindfold": ("cmd_look_cos", "/看看COS 2 美杜莎·黑紫短裙基础灵基 他拍 自然站姿 面部特写"),
    "cos_closed": ("cmd_look_cos", "/看看COS 2 洛琪希·奶油睡衣 他拍 安静低眸 温柔"),
    "cos_expression": ("cmd_look_cos", "/看看COS 2 洛琪希·奶油睡衣 他拍 自然站姿 温柔 自然妆"),
    "cos_makeup_expression": ("cmd_look_cos", "/看看COS 2 洛琪希·奶油睡衣 他拍 自然站姿 平静 温柔妆"),
    "selfie": ("cmd_selfie", "/自拍 2 手持红色雨伞"),
    "selfie_back": ("cmd_selfie", "/自拍 2 背身坐在床边整理发丝"),
    "selfie_heart": ("cmd_selfie", "/自拍 2 双手比心"),
    "selfie_crop": ("cmd_selfie", "/自拍 2 漏腰"),
    "third": ("cmd_look_you", "/看看你 2 手持红色雨伞"),
    "third_back": ("cmd_look_you", "/看看你 2 背面抬手整理发丝"),
    "legs": ("cmd_look_legs", "/看看腿 2 黑丝"),
    "group": ("cmd_group_selfie", "/合影 2 和一位成年女性在咖啡馆"),
}
# Cover every command once, then vary shared prompt dimensions on representative paths.
COMMAND_PROMPT_CASES = [
    *((mode, "真人", "zh", False) for mode in COMMANDS),
    *(
        (mode, medium, language, refs)
        for mode in ("cos_third", "selfie", "group", "legs")
        for medium, language, refs in (
            ("动漫", "en", True),
            ("自动", "fallback", 2),
            ("真人", "fallback", False),
        )
    ),
]


async def capture_command(tmp_path, mode, medium, language, message_refs=False, *, message_override=None):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.persona = PersonaManager(tmp_path)
    plugin.persona.set_appearance_type(medium)
    plugin.config = AICatConfig.from_dict({})
    plugin.presets = ImagePresetManager(tmp_path)
    plugin._ensure_daily_selfie_schedule = AsyncMock()
    plugin._persona_identity_reference = lambda **_kw: ImageReference(data=b"identity", mime_type="image/png")
    plugin._prompt_en_needed = lambda *_a, **_kw: language != "zh"
    plugin._translate_prompt_to_english = AsyncMock(
        side_effect=lambda text, **_kw: (text, {"applied": language == "en"})
    )
    plugin._quota_error_message = lambda *_a: ""
    plugin._rate_limit_error_message = lambda *_a: ""
    references = [
        ImageReference(data=f"external-{index}".encode(), mime_type="image/png")
        for index in range(int(message_refs))
    ]
    plugin._event_reference_images = AsyncMock(return_value=references)
    plugin._event_reference_images_with_stats = AsyncMock(return_value=(references, len(references), 0))
    plugin._build_contextual_progress_text = AsyncMock(return_value="progress")
    plugin._record_bot_text_context = lambda *_a: None
    plugin._image_batch_queue_expected = lambda *_a: False
    plugin._run_image_generation = AsyncMock(return_value={"success": True})
    captured = {}
    plugin.start_command_image_task = lambda *_a, **kw: captured.update(kw) or "task"

    async def run_shots(**kwargs):
        return [await kwargs["run_one"](index) for index in range(kwargs["total"])]

    plugin._run_counted_generation_shots = run_shots
    method, message = COMMANDS[mode]
    if message_override is not None:
        message = message_override
    event = SimpleNamespace(message_str=message, plain_result=lambda text: text)
    state = random.getstate()
    try:
        random.seed(17)
        results = [result async for result in getattr(plugin, method)(event)]
        assert results and "runner" in captured, results
        await captured["runner"]("")
    finally:
        random.setstate(state)
    calls = plugin._run_image_generation.call_args_list
    assert len(calls) == 2
    records = [{
        "command": message,
        "medium": medium,
        "translation": language,
        "message_refs": bool(message_refs),
        "message_reference_count": int(message_refs),
        "prompt": call.args[0],
        "action": call.kwargs["original_prompt"],
    } for call in calls]
    audit_dir = os.environ.get("SELFIE_PROMPT_AUDIT_DIR")
    if audit_dir:
        target = Path(audit_dir)
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{mode}-{medium}-{language}-{int(message_refs)}.json").write_text(
            json.dumps(records, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
        )
    return records


@pytest.mark.parametrize(
    ("selection", "description"),
    [
        ("西施", "游戏CG风格"),
        ("原神 纳西妲", "在游戏厅里微笑"),
        ("西施", "额外提示词：背景有原神游戏海报，夜景"),
    ],
)
def test_cos_extra_descriptions_survive_each_final_batch_prompt(tmp_path, selection, description):
    from astrbot_plugin_selfie_image.cos.cos_looks import match_cos_look_sets

    expected_ids = {item["id"] for item in match_cos_look_sets(selection)}
    records = asyncio.run(capture_command(
        tmp_path, "cos_third", "动漫", "zh",
        message_override=f"/看看COS {selection} {description} -c 2",
    ))
    for record in records:
        for text in (record["action"], record["prompt"]):
            assert description in text
            marker = re.search(r"【cos:([a-z0-9_]+)】", text)
            assert marker is not None
            assert marker.group(1) in expected_ids


@pytest.mark.parametrize("query", ["外八字蹲姿吐舌 上身预设", "上身预设，外八字蹲姿吐舌"])
def test_cos_action_and_random_upper_survive_into_each_final_prompt(tmp_path, monkeypatch, query):
    from astrbot_plugin_selfie_image.studio.studio import upper_prompt_presets

    upper = next(item for item in upper_prompt_presets() if item["title"] == "侧胸镂空")
    monkeypatch.setattr(
        "astrbot_plugin_selfie_image.studio.studio.dynamic_prompt_preset_groups",
        lambda: [("上身预设", [upper])],
    )
    records = asyncio.run(capture_command(
        tmp_path, "cos_first", "真人", "zh", message_override=f"/看看COS 2 {query}",
    ))
    for record in records:
        for text in (record["action"], record["prompt"]):
            assert "成年女性角色外八字蹲在地上，正对镜头" in text
            assert "一只手横着挡在胸前，吐舌头" in text
            assert "大面积侧向镂空结构" in text
            assert "正面主体衣片保持完整" in text
            assert "从斜侧面能够清楚看到" in text
            assert "【cos_pose:" not in text
            assert "本次指定姿势按以下细节执行：人物站在" not in text
            assert "上身预设" not in text and "外八字蹲姿吐舌" not in text


@pytest.mark.parametrize("mode", ["group", "selfie", "third", "legs", "cos_third"])
@pytest.mark.parametrize("language", ["zh", "en", "fallback"])
@pytest.mark.parametrize("extra", ["", "手持红色雨伞"])
def test_current_command_mentions_never_reach_final_generation_prompts(tmp_path, mode, language, extra):
    _, message = COMMANDS[mode]
    mentions = " ".join(f"@测试角色{index}({123456780 + index})" for index in range(6))
    message = f"{message} {mentions} {extra}"
    records = asyncio.run(capture_command(
        tmp_path, mode, "真人", language, message_refs=6, message_override=message,
    ))
    for record in records:
        for text in (record["action"], record["prompt"]):
            assert "@测试角色" not in text
            assert all(str(123456780 + index) not in text for index in range(6))
            if extra:
                assert extra in text


@pytest.mark.parametrize("language", ["zh", "en", "fallback"])
@pytest.mark.parametrize("extra", ["", "随机"])
def test_mentions_only_group_command_draws_scenes_and_outfits_per_shot(tmp_path, language, extra):
    mentions = " ".join(f"@测试角色{index}({123456780 + index})" for index in range(6))
    records = asyncio.run(capture_command(
        tmp_path, "group", "真人", language, message_refs=6,
        message_override=f"/合影 2 {mentions} {extra}",
    ))
    selected_scenes = []
    for record in records:
        context = group_outfit_record_context(record["action"])
        assert context["group_outfit_source"] == "scene_pool"
        composition = GROUP_COMPOSITIONS_BY_ID[context["group_scene_id"]]
        assert context["group_outfit_theme"] in composition["outfit_themes"]
        assert composition["prompt"] in record["prompt"]
        selected_scenes.append(context["group_scene_id"])
    assert selected_scenes[0] != selected_scenes[1]


@pytest.mark.parametrize("mode,medium,language,message_refs", COMMAND_PROMPT_CASES)
def test_command_final_prompts_have_one_owner_per_rule(tmp_path, mode, medium, language, message_refs):
    records = asyncio.run(capture_command(tmp_path, mode, medium, language, message_refs))
    for record in records:
        prompt = record["prompt"]
        assert len(re.findall(r"磨皮|skin smoothing", prompt)) <= int(medium != "动漫")
        assert "即使套装正文只写长发" not in prompt
        assert "Complete unspecified hairstyle details naturally" not in prompt
        assert "本次未指定视角，随机采用" not in prompt
        assert "按用户指定的镜头构图执行" not in prompt
        assert "镜头视角优先于参考图投影" not in prompt or not mode.startswith("cos")
        assert prompt.count("本次兼容神态：") <= 1
        assert prompt.count("本次兼容妆造：") <= 1
        assert "眼神柔软，保留鼻梁" not in prompt
        if mode.startswith("cos") or mode in {"selfie", "selfie_back", "selfie_heart", "selfie_crop", "third", "third_back"}:
            assert "表情眼神按本次场景重画" not in prompt
            assert "除非用户要求遮脸，否则主角面部清晰自然" not in prompt
        if mode in {"cos_rear", "cos_back"}:
            assert "本次兼容神态：" not in prompt
            assert "本次兼容妆造：" not in prompt
        if mode == "cos_rear":
            assert prompt.count("不回头、不回眸、不扭颈") == 1
        if mode == "cos_back":
            assert "长发自然垂落背部" not in prompt
        if mode == "cos_blindfold":
            assert "【cos_eye:full_cover】" in record["action"]
            expression = prompt.split("本次兼容神态：", 1)[1].split("本次兼容妆造：", 1)[0]
            makeup = prompt.split("本次兼容妆造：", 1)[1].split("用户补充", 1)[0].split("【cos:", 1)[0]
            assert not re.search(r"眼神|目光|视线|眼睑|眼角|眉|睫毛|眼线|眼影|眼妆", expression + makeup)
        if mode == "cos_closed":
            expression = prompt.split("本次兼容神态：", 1)[1].split("本次兼容妆造：", 1)[0]
            assert not re.search(r"眼神|目光|视线|抬眼|看向镜头", expression)
        if mode == "cos_expression":
            assert "【cos_expression:gentle】" in record["action"]
            assert "【cos_makeup:natural_clean】" in record["action"]
            assert "用户补充要求优先：温柔" not in prompt
        if mode == "cos_makeup_expression":
            assert "【cos_expression:calm】" in record["action"]
            assert "【cos_makeup:soft_feminine】" in record["action"]
            assert "用户补充要求优先：平静" not in prompt
            assert "神态温柔放松" not in prompt
        if mode == "selfie_back":
            assert "在用户指定的床沿或座位边自然坐下" in prompt
        if mode == "third_back":
            assert "一只手自然整理发丝" in prompt
        if "雨伞" in record["command"]:
            assert prompt.count("手持红色雨伞") == 1
