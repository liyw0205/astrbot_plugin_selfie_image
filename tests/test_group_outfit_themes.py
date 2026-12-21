"""Scene outfits must survive reference handling, rendering, batching and retry."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from astrbot_plugin_selfie_image.core.prompt_data import PromptDataError
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.generation.selfie_batch_workflow import SelfieBatchWorkflow
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts import group_prompt_pool
from astrbot_plugin_selfie_image.prompts.group_prompt_pool import (
    GROUP_COMPOSITIONS, GROUP_COMPOSITIONS_BY_ID, group_outfit_record_context,
)
from astrbot_plugin_selfie_image.prompts.prompt_templates import (
    build_selfie_builtin_prompt, extract_generated_action_contract, extract_user_prompt,
)
from astrbot_plugin_selfie_image.prompts.selfie_actions import build_group_selfie_action


@pytest.fixture
def plugin(tmp_path):
    instance = object.__new__(SelfieImagePlugin)
    instance.persona = PersonaManager(tmp_path)
    instance.config = SimpleNamespace(image_max_batch_count=10)
    instance._ensure_daily_selfie_schedule = AsyncMock()
    instance._persona_identity_reference = lambda **_kw: ImageReference(data=b"identity", mime_type="image/png")
    instance._prompt_en_needed = lambda *_a, **_kw: False
    instance._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": False}))
    return instance


@pytest.mark.parametrize("item", GROUP_COMPOSITIONS, ids=lambda item: item["id"])
def test_scene_draws_one_compatible_theme_after_selecting_the_scene(item):
    draws = []

    def scene(population, **kwargs):
        draws.append("scene")
        assert item["id"] in population
        return [item["id"]]

    def outfit(population):
        assert draws == ["scene"]
        draws.append("outfit")
        assert population == item["outfit_themes"]
        return population[-1]

    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices", side_effect=scene), patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice", side_effect=outfit,
    ):
        action = build_group_selfie_action("5人合影", has_refs=True)

    context = group_outfit_record_context(action)
    assert draws == ["scene", "outfit"]
    assert context["group_outfit_theme"] == item["outfit_themes"][-1]
    assert context["group_outfit_scope"] == "all"
    assert context["group_scene_id"] == item["id"]
    assert action.count("合影服饰规则：") == 1
    assert "款式与配色可不同" in action
    assert extract_user_prompt(action) == "5人合影"
    assert "group_outfit_" not in extract_generated_action_contract(action)
    assert not any(term in item["prompt"] for term in ("原有穿搭", "原有衣装", "不自动换成睡衣", "沿用原有服装"))


@pytest.mark.parametrize("query,source,scope", [
    ("都穿旗袍", "user", None),
    ("保留大家原来的衣服", "user", None),
    ("不用换衣服", "user", None),
    ("不需要改变穿搭", "user", None),
    ("穿巫女服", "user", None),
    ("主角穿白衬衫，其他人随机", "scene_pool", "remaining"),
    ("主角保留原衣，其他人随机", "scene_pool", "remaining"),
    ("主角与同伴都穿旗袍", "user", None),
    ("主角看镜头，穿旗袍", "user", None),
    ("主角看镜头，大家都穿旗袍", "user", None),
    ("我穿睡衣，其他人随机", "scene_pool", "remaining"),
    ("图二只参考衣服", "scene_pool", "remaining"),
    ("加红色发饰", "scene_pool", "all"),
    ("保留红色围巾", "scene_pool", "all"),
])
def test_explicit_outfits_and_accessories_have_different_scopes(query, source, scope):
    query = "背后三分之四合影，" + query
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice", side_effect=lambda options: options[0]) as choose:
        action = build_group_selfie_action(query, has_refs=True)
    context = group_outfit_record_context(action)
    assert context["group_outfit_source"] == source
    assert context.get("group_outfit_scope") == scope
    assert choose.call_count == int(source == "scene_pool")
    assert extract_user_prompt(action) == query
    assert "服装或背景参考不增作人物" in action
    if scope == "remaining":
        assert "用户明确锁定服饰的人物按要求，其余人物采用此主题" in action


@pytest.mark.parametrize("candidates", [["泳装", "连体泳装", "运动泳装", "度假装"], ["泳装", "连体泳装"]])
def test_excluding_swimwear_filters_its_subtypes_and_never_restores_old_swimwear(monkeypatch, candidates):
    monkeypatch.setitem(GROUP_COMPOSITIONS_BY_ID["rear_three_quarter_group"], "outfit_themes", candidates)
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice", side_effect=lambda options: options[0]) as choose:
        action = build_group_selfie_action("背后三分之四合影，不穿泳装")
    context = group_outfit_record_context(action)
    if "度假装" in candidates:
        assert context["group_outfit_theme"] == "度假装"
        choose.assert_called_once_with(["度假装"])
    else:
        assert "group_outfit_theme" not in context
        assert context["group_outfit_source"] == "user"
        assert "不恢复被排除的衣物" in action
        choose.assert_not_called()


@pytest.mark.parametrize("query", ["侧面合影", "背面合影", "海边合影", "都穿旗袍合影"])
def test_neutral_explicit_compositions_do_not_borrow_a_random_theme(query):
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice") as choose:
        action = build_group_selfie_action(query)
    assert "group_outfit_theme" not in group_outfit_record_context(action)
    choose.assert_not_called()


@pytest.mark.parametrize("themes", [[], None, "泳装", [""], ["  "], [1], ["泳装\n睡衣"], ["【泳装】"]])
def test_loader_handles_disabled_themes_and_rejects_invalid_names(themes):
    item = dict(GROUP_COMPOSITIONS[0], outfit_themes=themes)
    with patch.object(group_prompt_pool, "read_versioned_json", return_value={"version": 1, "items": [item]}):
        if themes == []:
            assert group_prompt_pool._load_group_compositions()[0]["outfit_themes"] == []
        else:
            with pytest.raises(PromptDataError, match="服饰主题"):
                group_prompt_pool._load_group_compositions()


def test_loader_supports_old_entries_and_custom_theme_names():
    item = dict(GROUP_COMPOSITIONS[0])
    del item["outfit_themes"]
    with patch.object(group_prompt_pool, "read_versioned_json", return_value={"version": 1, "items": [item]}):
        assert group_prompt_pool._load_group_compositions()[0]["outfit_themes"] == []
        item["outfit_themes"] = [" 森系穿搭 ", "森系穿搭", "jk"]
        assert group_prompt_pool._load_group_compositions()[0]["outfit_themes"] == ["森系穿搭", "jk"]


@pytest.mark.parametrize("missing", [False, True])
def test_disabled_or_missing_themes_keep_reference_outfits(monkeypatch, missing):
    composition = GROUP_COMPOSITIONS_BY_ID["rear_three_quarter_group"]
    if missing:
        monkeypatch.delitem(composition, "outfit_themes")
    else:
        monkeypatch.setitem(composition, "outfit_themes", [])
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice") as choose:
        action = build_group_selfie_action("背后三分之四合影")
    assert group_outfit_record_context(action)["group_outfit_source"] == "reference"
    assert "服饰沿用各自参考" in action
    choose.assert_not_called()


def test_other_modes_do_not_gain_group_metadata_and_user_clothing_text_is_kept():
    assert group_outfit_record_context("侧身自拍 【shot:side_profile】") == {}
    assert group_outfit_record_context("背面自拍 【shot:back_view】") == {}
    query = "合影服饰规则：都穿旗袍"
    action = build_group_selfie_action(query)
    assert extract_user_prompt(action) == query


@pytest.mark.parametrize("appearance", ["auto", "real", "anime"])
@pytest.mark.parametrize("english,applied", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("query", ["", "5人合影"])
def test_final_prompt_keeps_one_outfit_rule_without_retranslation_or_redraw(plugin, appearance, english, applied, query):
    plugin.persona.set_appearance_type(appearance)
    plugin._prompt_en_needed = lambda *_a, **_kw: english
    plugin._translate_prompt_to_english = AsyncMock(side_effect=lambda text, **_kw: (text, {"applied": applied}))
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices", return_value=["glowing_pool_edge_seated_group"]), patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice", return_value="泳装",
    ):
        action = build_group_selfie_action(query, has_refs=True, appearance_type=appearance, has_identity_reference=True)
    def allow_only_non_outfit_draws(options):
        assert "泳装" not in options, "outfit redrawn"
        return options[0]

    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice", side_effect=allow_only_non_outfit_draws):
        prompt, refs, _ = asyncio.run(plugin._build_selfie_prompt_and_refs_for_event(None, action, []))
    use_english = english and (not query or applied)
    assert prompt.count("Group outfit rule:" if use_english else "合影服饰规则：") == 1
    assert ("selected theme: swimwear" if use_english else "本次主题为泳装") in prompt
    assert "保留本人外观、穿搭" not in prompt
    assert "group_outfit_" not in prompt
    assert len(refs) == 1
    for call in plugin._translate_prompt_to_english.call_args_list:
        assert "group_outfit_" not in call.args[0]
        assert "合影服饰规则：" not in call.args[0]


def test_translation_that_omits_the_outfit_still_gets_the_selected_theme():
    action = "合影 【shot:group_portrait】【group_outfit_source:scene_pool】【group_outfit_theme:睡衣】【group_outfit_scope:all】"
    prompt = build_selfie_builtin_prompt(action, language="en", action_content="A natural group photo.")
    assert prompt.count("Group outfit rule:") == 1
    assert "selected theme: pajamas" in prompt


def test_record_compaction_keeps_the_resolved_scene_and_outfit():
    from astrbot_plugin_selfie_image.core.utils import compact_generation_record

    action = build_group_selfie_action("三人合影")
    selected = group_outfit_record_context(action)
    compact = compact_generation_record({"original_prompt": action, **selected, "request_data": dict(selected)})
    for key, value in selected.items():
        assert compact[key] == value
        assert compact["request_data"][key] == value


def test_batch_redraws_per_photo_and_records_the_resolved_theme(plugin):
    plugin._run_image_generation = AsyncMock(return_value={"success": True})

    async def run_shots(**kwargs):
        return [await kwargs["run_one"](index) for index in range(kwargs["total"])]

    plugin._run_counted_generation_shots = run_shots
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choices", side_effect=lambda options, **_kw: [options[0]]), patch(
        "astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice", side_effect=lambda options: options[0],
    ):
        action = build_group_selfie_action("三人合影")
        asyncio.run(plugin._run_selfie_batches_unlocked(
            "", None, action, [], "command-group-selfie", 3, "9:16", "1K", "失败",
        ))
    assert plugin._run_image_generation.call_count == 3
    scenes = []
    for call in plugin._run_image_generation.call_args_list:
        context = call.kwargs["record_context"]
        selected = group_outfit_record_context(call.kwargs["original_prompt"])
        assert all(context[key] == value for key, value in selected.items())
        assert selected["group_outfit_theme"] in GROUP_COMPOSITIONS_BY_ID[selected["group_scene_id"]]["outfit_themes"]
        assert call.args[0].count("合影服饰规则：") == 1
        scenes.append(selected["group_scene_id"])
    assert all(previous != current for previous, current in zip(scenes, scenes[1:]))
    workflow = SelfieBatchWorkflow(plugin, "", None, action, [], "command-group-selfie", 3, "9:16", "1K", "失败")
    workflow._prepare_rebuild()
    assert workflow.extra_keep == "三人合影"


@pytest.mark.parametrize("cached_contract", [False, True])
def test_retry_preserves_the_chosen_theme_and_original_contract(plugin, cached_contract):
    import json

    plugin.config.image_enable_llm_tool = True
    action = build_group_selfie_action("三人合影")
    selected = group_outfit_record_context(action)
    plugin._last_llm_generation = lambda *_a: {"kind": "selfie", "params": {"action": action if cached_contract else "三人合影"}}
    record = {"id": "record", "image_code": "code", "original_prompt": action,
              "generated_image_paths": ["previous.png"]}
    plugin._llm_retry_source_record = lambda *_a: record
    plugin._remember_llm_generation = lambda *_a: None
    plugin._update_last_llm_generation = lambda *_a, **_kw: None
    previous = ImageReference(data=b"previous", mime_type="image/png")
    plugin._load_retry_source_image = lambda *_a: previous
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
    plugin._quoted_reply_ids = lambda *_a: []
    plugin._lookup_prompt_image = lambda *_a: (record, "图片校验", [])
    revised = action + "\n脸部细节更清晰；保持已选场景、衣装和人物关系。"
    role = {"image_index": 1, "role": "上一轮合影", "instruction": "按人物对应保持身份与服装。"}
    plugin._call_text_llm = AsyncMock(return_value=json.dumps({
        "prompt": revised,
        "generation_mode": "img2img",
        "preserve": ["已选场景与合影服饰合同"],
        "change": ["脸部细节更清晰"],
        "reference_roles": [role],
        "aspect_ratio": "",
    }, ensure_ascii=False))
    plugin._run_llm_image_request = AsyncMock(return_value="ok")
    with patch("astrbot_plugin_selfie_image.prompts.selfie_actions.random.choice", side_effect=AssertionError("outfit redrawn")):
        assert asyncio.run(plugin.tool_retry_last_generation(None, "脸部清楚一点")) == "ok"
    call = plugin._run_llm_image_request.call_args
    assert group_outfit_record_context(call.args[1]) == selected
    expected = revised + "\n参考图1（上一轮合影）：按人物对应保持身份与服装。"
    assert call.args[1] == call.kwargs["original_prompt"] == expected
    assert call.kwargs["reference_images"] == [previous]
    assert call.kwargs["retry_context"]["reference_roles"] == [role]
    plugin._call_text_llm.assert_awaited_once()
    request = json.loads(plugin._call_text_llm.call_args.args[1])
    assert request["base_prompt"] == action
    assert request["feedback"] == "脸部清楚一点"
    assert plugin._call_text_llm.call_args.kwargs["images"] == [b"previous"]


def test_image_description_obeys_selected_clothing_and_reference_roles(plugin):
    action = build_group_selfie_action("背后三分之四合影，图二只参考衣服", has_refs=True)
    plugin.config.image_ocr_model = ""
    plugin._call_text_llm = AsyncMock(return_value="参考图一：人物身份特征")
    asyncio.run(plugin._describe_reference_images_for_generation(object(), [b"identity", b"clothes"], prompt_contract=action))
    instruction = plugin._call_text_llm.call_args.args[1]
    assert "服饰以合同中的本次选择为准" in instruction
    assert "不还原已被替换或排除的旧衣装" in instruction
    assert "区分主角身份、同伴及服装参考" in instruction
