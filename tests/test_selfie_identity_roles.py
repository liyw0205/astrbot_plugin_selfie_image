"""Final selfie image-order bindings must not change selection or shot contracts."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.features.reference_collector import CosReferenceSelection
from astrbot_plugin_selfie_image.generation.identity_roles import IdentityRoleError
from astrbot_plugin_selfie_image.generation.selfie_batch_workflow import SelfieBatchWorkflow


AVATAR = "https://q4.qlogo.cn/headimg_dl?dst_uin=100&spec=640"


def event(text="看看你", mentions=()):
    return SimpleNamespace(user_id="100", get_sender_id=lambda: "100", message_str=text,
                           message_obj=SimpleNamespace(message=[
                               {"type": "at", "data": {"qq": uid}} for uid in mentions]))


def setup(refs, *, selection=None, request=None, count=2, response=""):
    async def build(_event, action, _extra, **kwargs):
        return "已有自拍合同：" + action, list(refs), {"enabled": False}

    async def shots(**kwargs):
        return {"results": [await kwargs["run_one"](index) for index in range(kwargs["total"])]}

    plugin = SimpleNamespace(
        _normalize_count=lambda n: n, _bot_account_ids=lambda _event: ["900"],
        _build_selfie_prompt_and_refs_for_event=AsyncMock(side_effect=build),
        _run_counted_generation_shots=AsyncMock(side_effect=shots),
        _run_image_generation=AsyncMock(return_value={"ok": True}),
        _resolve_model_request_targets=lambda *_args: ([], "", ""),
        _call_text_llm=AsyncMock(return_value=response),
        _collect_event_references=AsyncMock(),
    )
    workflow = SelfieBatchWorkflow(plugin, "task-1", request or event(), "自拍动作",
                                   list(refs), "llm-generate-selfie", count, "", "", "失败",
                                   cos_selection=selection)
    return plugin, workflow


def role_plan(refs, *, targets=None, prompt="不要把这一句覆盖到shot中"):
    return json.dumps({"prompt": prompt, "identity_targets": targets or [], "reference_roles": [
        {"image_index": index, "role": "身份" if index == 1 else "模板", "instruction": "仅参考角色"}
        for index in range(1, len(refs) + 1)
    ]})


def test_persona_wardrobe_and_extra_final_order_preserves_selection_summary_without_llm():
    persona = ImageReference(data=b"persona")
    wardrobe = ImageReference(data=b"wardrobe")
    template = ImageReference(data=b"template", is_action_template=True)
    selection = CosReferenceSelection(identity_ref=persona, wardrobe_ref=wardrobe, extra_refs=[template],
                                      identity_source="persona", roles={"persona": 1, "wardrobe": 1},
                                      raw_total_count=3, deduplicated_total_count=3)
    before = selection.summary()
    plugin, workflow = setup(selection.refs, selection=selection)
    # Original incoming refs differ from the final selection's provider order.
    workflow.extra_refs = [template, wardrobe]
    asyncio.run(workflow.run())
    plugin._call_text_llm.assert_not_awaited()
    plugin._collect_event_references.assert_not_awaited()
    assert selection.summary() == before
    for call in plugin._run_image_generation.await_args_list:
        assert call.args[3] == [persona, wardrobe, template]
        assert "参考图1（主体身份）" in call.args[0]
        assert "参考图2（服装）" in call.args[0]
        assert "参考图3（动作模板）" in call.args[0]
        assert call.kwargs["reference_selection"] == before
        assert len(call.kwargs["record_context"]["identity_context"]["reference_roles"]) == 3


def test_legacy_persona_prepended_before_extras_uses_final_image_numbers():
    persona, template = ImageReference(data=b"persona"), ImageReference(data=b"template", is_action_template=True)
    plugin, workflow = setup([persona, template])
    workflow.extra_refs = [template]
    asyncio.run(workflow.run())
    prompt = plugin._run_image_generation.await_args.args[0]
    assert "参考图1（主体身份）" in prompt and "参考图2（动作模板）" in prompt
    plugin._call_text_llm.assert_not_awaited()


def test_multiple_shots_plan_once_and_keep_their_own_pose_contract():
    avatar, template = ImageReference(data=b"avatar", source_url=AVATAR), ImageReference(data=b"template")
    target = {"user_id": "100", "role": "主体身份", "instruction": "身份保持"}
    plugin, workflow = setup([avatar, template], request=event("画一个我的版本", mentions=["200"]),
                             response=role_plan([avatar, template], targets=[target]))

    async def build(_event, action, _extra):
        return f"合同{plugin._build_selfie_prompt_and_refs_for_event.await_count}：{action}", [avatar, template], {}

    plugin._build_selfie_prompt_and_refs_for_event.side_effect = build
    asyncio.run(workflow.run())
    plugin._call_text_llm.assert_awaited_once()
    plugin._collect_event_references.assert_not_awaited()
    prompts = [call.args[0] for call in plugin._run_image_generation.await_args_list]
    assert prompts[0].startswith("合同1") and prompts[1].startswith("合同2")
    assert all("不要把这一句" not in prompt for prompt in prompts)
    assert all("参考图1（主体身份）" in prompt for prompt in prompts)


def test_ready_sender_binding_uses_avatar_actual_index_without_replanning():
    persona, wardrobe = ImageReference(data=b"persona"), ImageReference(data=b"wardrobe")
    avatar = ImageReference(data=b"avatar", source_url=AVATAR)
    selection = CosReferenceSelection(identity_ref=persona, wardrobe_ref=wardrobe, extra_refs=[avatar])
    plugin, workflow = setup(selection.refs, selection=selection, request=event("画一个我的版本"))
    asyncio.run(workflow.run())
    plugin._call_text_llm.assert_not_awaited()
    plugin._collect_event_references.assert_not_awaited()
    context = plugin._run_image_generation.await_args.kwargs["record_context"]["identity_context"]
    assert context["identity_targets"][0]["image_index"] == 3
    assert "参考图3（主体身份）" in plugin._run_image_generation.await_args.args[0]
    assert "参考图1（原主体参考）" in plugin._run_image_generation.await_args.args[0]
    assert "参考图2（服装）" in plugin._run_image_generation.await_args.args[0]


def test_internally_resolved_selection_keeps_wardrobe_numbers_and_summary():
    persona, wardrobe = ImageReference(data=b"persona"), ImageReference(data=b"wardrobe")
    selection = CosReferenceSelection(identity_ref=persona, wardrobe_ref=wardrobe)
    plugin, workflow = setup(selection.refs)
    plugin.persona = SimpleNamespace()
    plugin._select_selfie_references = lambda *_args: selection
    asyncio.run(workflow.run())
    assert plugin._build_selfie_prompt_and_refs_for_event.await_args.kwargs["cos_selection"] is selection
    call = plugin._run_image_generation.await_args
    assert "参考图1（主体身份）" in call.args[0] and "参考图2（服装）" in call.args[0]
    assert call.kwargs["reference_selection"] == selection.summary()
    plugin._call_text_llm.assert_not_awaited()


def test_selected_identity_not_in_final_refs_fails_without_collection_or_submission():
    refs = [ImageReference(data=b"persona")]
    target = {"user_id": "100", "role": "主体", "instruction": "仅身份"}
    plugin, workflow = setup(refs, request=event("画一个我的版本"), response=role_plan(refs, targets=[target]))
    with pytest.raises(IdentityRoleError, match="不在最终参考图"):
        asyncio.run(workflow.run())
    plugin._collect_event_references.assert_not_awaited()
    plugin._run_image_generation.assert_not_awaited()


def test_final_order_change_does_not_reuse_wrong_role_indices():
    refs = [ImageReference(data=b"one"), ImageReference(data=b"two")]
    plugin, workflow = setup(refs)

    async def build(_event, action, _extra):
        final = refs if plugin._build_selfie_prompt_and_refs_for_event.await_count == 1 else list(reversed(refs))
        return action, final, {}

    plugin._build_selfie_prompt_and_refs_for_event.side_effect = build
    with pytest.raises(IdentityRoleError, match="顺序改变"):
        asyncio.run(workflow.run())
    assert plugin._run_image_generation.await_count == 1


@pytest.mark.parametrize("protocol", ["[CQ:at,qq=200]", "@200", "[At:200]"])
def test_final_provider_prompt_protocol_residue_fails_closed(protocol):
    refs = [ImageReference(data=b"reference")]
    plugin, workflow = setup(refs, request=event("换成这个人", mentions=["200"]), response=role_plan(refs))
    plugin._build_selfie_prompt_and_refs_for_event.return_value = ("自拍" + protocol, refs, {})
    plugin._build_selfie_prompt_and_refs_for_event.side_effect = None
    with pytest.raises(IdentityRoleError, match="平台身份标记"):
        asyncio.run(workflow.run())
    plugin._run_image_generation.assert_not_awaited()


def test_explicit_picture_text_at_is_preserved_for_each_shot():
    refs = [ImageReference(data=b"reference")]
    plugin, workflow = setup(refs, request=event("自拍，标牌文字写‘@100’"))
    plugin._build_selfie_prompt_and_refs_for_event.return_value = ("自拍，标牌文字写‘@100’", refs, {})
    plugin._build_selfie_prompt_and_refs_for_event.side_effect = None
    asyncio.run(workflow.run())
    assert all("@100" in call.args[0] for call in plugin._run_image_generation.await_args_list)
    plugin._call_text_llm.assert_not_awaited()


def test_failed_planning_is_cached_not_retried_by_later_shot():
    refs = [ImageReference(data=b"reference")]
    plugin, workflow = setup(refs, request=event("换成这个人", mentions=["200"]), response="not-json")

    async def run():
        for _ in range(2):
            with pytest.raises(IdentityRoleError):
                await workflow._bind_final_roles("自拍合同", refs)

    asyncio.run(run())
    plugin._call_text_llm.assert_awaited_once()
    plugin._run_image_generation.assert_not_awaited()


def test_later_shot_validates_its_own_protocol_residue_without_new_planning():
    refs = [ImageReference(data=b"reference")]
    plugin, workflow = setup(refs, request=event("换成这个人", mentions=["200"]), response=role_plan(refs))

    async def build(_event, action, _extra):
        prefix = "自拍合同" if plugin._build_selfie_prompt_and_refs_for_event.await_count == 1 else "自拍@200"
        return prefix + action, refs, {}

    plugin._build_selfie_prompt_and_refs_for_event.side_effect = build
    with pytest.raises(IdentityRoleError, match="平台身份标记"):
        asyncio.run(workflow.run())
    assert plugin._run_image_generation.await_count == 1
    plugin._call_text_llm.assert_awaited_once()


def test_concurrent_shots_share_one_role_planning_call():
    refs = [ImageReference(data=b"reference")]
    plugin, workflow = setup(refs, request=event("换成这个人", mentions=["200"]), response=role_plan(refs))

    async def run():
        return await asyncio.gather(workflow._bind_final_roles("合同1", refs),
                                    workflow._bind_final_roles("合同2", refs))

    results = asyncio.run(run())
    assert results[0][0].startswith("合同1") and results[1][0].startswith("合同2")
    plugin._call_text_llm.assert_awaited_once()
