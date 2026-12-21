"""Offline tests for identity and image role binding."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.generation.identity_roles import (
    IDENTITY_ROLE_SYSTEM, IdentityRoleError, bind_generation_roles, current_identity_candidates,
)


def make_event(*, sender="100", mentions=(), bot="900", quote_mentions=()):
    message = [{"type": "text", "data": {"text": "画一个我的版本"}}]
    message.extend({"type": "at", "data": {"qq": uid, "name": name}} for uid, name in mentions)
    quoted = [{"type": "at", "data": {"qq": uid, "name": name}} for uid, name in quote_mentions]
    return SimpleNamespace(
        user_id=sender,
        message_str="画一个我的版本",
        get_sender_id=lambda: sender,
        get_self_id=lambda: bot,
        message_obj=SimpleNamespace(message=message, quote=SimpleNamespace(message=quoted)),
    )


def plan(prompt="以参考身份重画图1，图2作为服装参考。文字写‘@原样’", **changes):
    value = {
        "prompt": prompt,
        "identity_targets": [{"user_id": "100", "role": "主体身份", "instruction": "使用头像可见面部特征，不推测身材"}],
        "reference_roles": [{"image_index": 1, "role": "模板", "instruction": "保留动作与构图"}],
    }
    value.update(changes)
    return json.dumps(value, ensure_ascii=False)


class Plugin:
    def __init__(self, response):
        self._call_text_llm = AsyncMock(return_value=response)
        self._bot_account_ids = lambda _event: ["900"]
        self._collect_event_references = AsyncMock(return_value=SimpleNamespace(
            extra=[ImageReference(data=b"avatar", source_url="avatar")], failed_count=0,
        ))


def test_candidate_builder_uses_only_current_mentions_excludes_bot_sender_and_quote_author():
    event = make_event(mentions=[("900", "Bot"), ("100", "Me"), ("200", "Alice")], quote_mentions=[("300", "Quoted")])
    plugin = Plugin(plan())
    candidates = current_identity_candidates(plugin, event, "把人物换成 @Alice")
    assert [row["user_id"] for row in candidates] == ["200"]
    assert candidates[0]["kind"] == "mentioned_user"
    with_sender = current_identity_candidates(plugin, event, "换成我，再和@Alice合影")
    assert [row["user_id"] for row in with_sender] == ["100", "200"]
    assert with_sender[0]["kind"] == "current_sender"
    sender_only_event = make_event(mentions=[])
    assert [row["user_id"] for row in current_identity_candidates(
        plugin, sender_only_event, "把这张图换成我的头像",
    )] == ["100"]


def test_image_role_binding_uses_one_call_and_appends_selected_avatar_after_real_refs():
    response = plan(identity_targets=[
        {"user_id": "100", "role": "主体身份", "instruction": "仅身份，不迁移衣服"},
        {"user_id": "200", "role": "合影对象", "instruction": "与主角并排"},
    ], reference_roles=[
        {"image_index": 1, "role": "动作模板", "instruction": "跟随手势"},
        {"image_index": 2, "role": "服装", "instruction": "仅用衣服"},
    ])
    plugin = Plugin(response)
    plugin._collect_event_references.return_value = SimpleNamespace(
        extra=[ImageReference(data=b"sender"), ImageReference(data=b"other")], failed_count=0,
    )
    event = make_event(mentions=[("200", "Alice")])
    refs = [ImageReference(data=b"template"), ImageReference(data=b"clothes")]
    prompt, bound, metadata = asyncio.run(bind_generation_roles(plugin, event, "把模板人物换成我并与@Alice合影", refs))
    assert [ref.data for ref in bound] == [b"template", b"clothes", b"sender", b"other"]
    assert "参考图1（动作模板）" in prompt and "参考图2（服装）" in prompt
    assert "参考图3（主体身份）" in prompt and "参考图4（合影对象）" in prompt
    assert "@原样" in prompt
    assert metadata["identity_targets"][1]["user_id"] == "200"
    plugin._call_text_llm.assert_awaited_once()
    kwargs = plugin._call_text_llm.await_args.kwargs
    assert kwargs["system"] == IDENTITY_ROLE_SYSTEM and kwargs["timeout"] == 45
    assert kwargs["allow_provider_fallback"] is False
    assert kwargs["images"] == [b"template", b"clothes"]
    plugin._collect_event_references.assert_awaited_once()
    assert plugin._collect_event_references.await_args.kwargs["extra_sources"] == [
        "https://q4.qlogo.cn/headimg_dl?dst_uin=100&spec=640",
        "https://q4.qlogo.cn/headimg_dl?dst_uin=200&spec=640",
    ]


def test_no_identity_or_multi_image_skips_extra_llm_call():
    plugin = Plugin(plan())
    event = SimpleNamespace(user_id="100", message_str="画一只猫", message_obj=SimpleNamespace(message=[], quote=None))
    ref = ImageReference(data=b"one")
    prompt, refs, metadata = asyncio.run(bind_generation_roles(plugin, event, "画一只猫", [ref]))
    assert (prompt, refs) == ("画一只猫", [ref])
    assert metadata["reference_roles"] == []
    plugin._call_text_llm.assert_not_awaited()


def test_trusted_router_sender_binding_does_not_depend_on_prompt_keywords():
    plugin = Plugin(plan())
    event = SimpleNamespace(
        user_id="100", message_str="画一张穿红裙子的照片",
        message_obj=SimpleNamespace(message=[], quote=None),
    )
    ref = ImageReference(data=b"actual-sender-avatar", source_url="avatar")
    ready = {
        "prompt": "画一张穿红裙子的照片",
        "identity_targets": [{"user_id": "100", "role": "主体身份", "instruction": "仅锚定当前发话人的可见身份"}],
        "reference_roles": [{"image_index": 1, "role": "主体身份", "instruction": "仅锚定当前发话人的可见身份"}],
    }
    prompt, refs, metadata = asyncio.run(bind_generation_roles(
        plugin, event, "画一张穿红裙子的照片", [ref], ready_binding=ready,
    ))
    assert refs == [ref]
    assert metadata["identity_targets"][0]["image_index"] == 1
    assert "参考图1（主体身份）" in prompt
    plugin._call_text_llm.assert_not_awaited()
    plugin._collect_event_references.assert_not_awaited()


@pytest.mark.parametrize("bad", [
    {"identity_targets": [{"user_id": "300", "role": "主体", "instruction": "不可选"}]},
    {"identity_targets": [{"user_id": "900", "role": "主体", "instruction": "Bot"}]},
])
def test_model_cannot_select_unmentioned_or_bot_identity(bad):
    plugin = Plugin(plan(**bad))
    event = make_event(mentions=[("200", "Alice")])
    with pytest.raises(IdentityRoleError):
        asyncio.run(bind_generation_roles(plugin, event, "画一个我的版本", [ImageReference(data=b"ref")]))
    plugin._collect_event_references.assert_not_awaited()


def test_bad_image_index_or_failed_avatar_fails_closed():
    plugin = Plugin(plan(reference_roles=[{"image_index": 2, "role": "模板", "instruction": "越界"}]))
    event = make_event()
    with pytest.raises(IdentityRoleError, match="图片序号"):
        asyncio.run(bind_generation_roles(plugin, event, "画一个我的版本", [ImageReference(data=b"ref")]))
    plugin._collect_event_references.assert_not_awaited()

    plugin = Plugin(plan())
    plugin._collect_event_references.return_value = SimpleNamespace(extra=[], failed_count=1)
    with pytest.raises(IdentityRoleError, match="头像读取失败"):
        asyncio.run(bind_generation_roles(plugin, event, "画一个我的版本", [ImageReference(data=b"ref")]))


def test_text_model_failure_is_not_retried_or_replaced_with_nickname():
    plugin = Plugin(plan())
    plugin._call_text_llm.side_effect = RuntimeError("provider failed")
    with pytest.raises(IdentityRoleError, match="未提交生图"):
        asyncio.run(bind_generation_roles(plugin, make_event(mentions=[("200", "Alice")]), "换成@Alice", [ImageReference(data=b"ref")]))
    plugin._call_text_llm.assert_awaited_once()
    plugin._collect_event_references.assert_not_awaited()


def test_raw_mention_formats_are_collected_and_quoted_author_is_not():
    event = make_event(mentions=[], quote_mentions=[("300", "Quoted")])
    event.message_obj.raw_message = "[CQ:at,qq=200] 换成这个人"
    candidates = current_identity_candidates(Plugin(plan()), event, "换成这个人")
    assert [row["user_id"] for row in candidates] == ["200"]


def test_ready_binding_reuses_router_avatar_without_model_or_download():
    plugin = Plugin("")
    refs = [ImageReference(data=b"avatar"), ImageReference(data=b"meme", is_action_template=True)]
    ready = {"identity_targets": [{"user_id": "100", "image_index": 1, "role": "主体身份", "instruction": "头像身份"}],
             "reference_roles": [{"image_index": 1, "role": "主体身份", "instruction": "头像身份"},
                                 {"image_index": 2, "role": "模板", "instruction": "动作模板"}]}
    prompt, bound, metadata = asyncio.run(bind_generation_roles(plugin, make_event(), "画一个我的版本", refs, ready_binding=ready))
    assert bound == refs and metadata["identity_targets"][0]["image_index"] == 1
    assert "参考图2" in prompt
    plugin._call_text_llm.assert_not_awaited()
    plugin._collect_event_references.assert_not_awaited()


def test_raw_request_survives_paraphrase_and_existing_avatar_is_reused():
    plugin = Plugin(plan(reference_roles=[{"image_index": 1, "role": "身份", "instruction": "当前头像"}]))
    ref = ImageReference(data=b"avatar", source_url="https://q4.qlogo.cn/headimg_dl?dst_uin=100&spec=640")
    _, bound, metadata = asyncio.run(bind_generation_roles(plugin, make_event(), "专属形象照", [ref]))
    assert bound == [ref]
    payload = json.loads(plugin._call_text_llm.await_args.args[1])
    assert payload["original_request"] == "画一个我的版本"
    assert payload["request"] == "专属形象照"
    assert metadata["identity_targets"][0]["image_index"] == 1
    plugin._collect_event_references.assert_not_awaited()


@pytest.mark.parametrize("response", [
    plan(reference_roles=[]),
    plan(prompt="画[CQ:at,qq=100]"),
    plan(prompt="画@100"),
    plan(prompt="画@Alice"),
])
def test_incomplete_roles_and_protocol_leaks_are_rejected(response):
    plugin = Plugin(response)
    with pytest.raises(IdentityRoleError):
        asyncio.run(bind_generation_roles(plugin, make_event(), "画一个我的版本", [ImageReference(data=b"image")]))
    plugin._collect_event_references.assert_not_awaited()


def test_explicit_picture_text_is_kept_by_protocol_gate():
    plugin = Plugin(plan(prompt="标牌文字写‘@100’，下方邮箱为 person@example.com"))
    event = make_event()
    event.message_str = "画一个我的版本，标牌写‘@100’"
    prompt, _, _ = asyncio.run(bind_generation_roles(plugin, event, event.message_str, [ImageReference(data=b"image")]))
    assert "@100" in prompt and "person@example.com" in prompt


@pytest.mark.parametrize("prompt,refs", [("x" * 13000, []), ("画猫", [ImageReference(data=b"x")] * 17)])
def test_input_limits_do_not_silently_truncate(prompt, refs):
    plugin = Plugin(plan())
    with pytest.raises(IdentityRoleError):
        asyncio.run(bind_generation_roles(plugin, make_event(), prompt, refs))
    plugin._call_text_llm.assert_not_awaited()


def test_ready_binding_with_other_current_user_cannot_bypass_semantic_planning():
    plugin = Plugin(plan(identity_targets=[], reference_roles=[{"image_index": 1, "role": "模板", "instruction": "模板"}]))
    ready = {"identity_targets": [{"user_id": "100", "role": "主体", "instruction": "现有头像"}],
             "reference_roles": [{"image_index": 1, "role": "身份", "instruction": "头像"}]}
    asyncio.run(bind_generation_roles(plugin, make_event(mentions=[("200", "Alice")]), "换成我", [ImageReference(data=b"image")], ready_binding=ready))
    plugin._call_text_llm.assert_awaited_once()


def test_fabricated_sender_paraphrase_does_not_replace_original_authorization():
    plugin = Plugin(plan())
    event = make_event()
    event.message_str = "画一个小猫"
    prompt, refs, _ = asyncio.run(bind_generation_roles(plugin, event, "画一个我的版本", []))
    assert prompt == "画一个我的版本" and refs == []
    plugin._call_text_llm.assert_not_awaited()


def test_image_sequence_pseudo_mentions_are_excluded_but_numeric_nickname_is_a_user():
    candidates = current_identity_candidates(Plugin(plan()), make_event(mentions=[("200", "图片1"), ("300", "12345")]), "换成这人")
    assert [row["user_id"] for row in candidates] == ["300"]


def test_ready_binding_invalid_user_or_incomplete_image_roles_fails():
    plugin = Plugin("")
    ready = {"identity_targets": [{"user_id": "300", "role": "主体", "instruction": "头像"}],
             "reference_roles": [{"image_index": 1, "role": "身份", "instruction": "头像"}]}
    with pytest.raises(IdentityRoleError):
        asyncio.run(bind_generation_roles(plugin, make_event(), "我的版本", [ImageReference(data=b"image")], ready_binding=ready))
    plugin._call_text_llm.assert_not_awaited()


def test_final_selection_planning_does_not_collect_missing_identity_avatar():
    plugin = Plugin(plan())
    with pytest.raises(IdentityRoleError, match="不在最终参考图"):
        asyncio.run(bind_generation_roles(plugin, make_event(), "画一个我的版本", [ImageReference(data=b"image")],
                                          allow_additional_refs=False))
    plugin._call_text_llm.assert_awaited_once()
    plugin._collect_event_references.assert_not_awaited()


def test_final_selection_ready_binding_validates_actual_avatar_source():
    plugin = Plugin("")
    ready = {"identity_targets": [{"user_id": "100", "image_index": 2, "role": "身份", "instruction": "头像"}],
             "reference_roles": [{"image_index": index, "role": "参考", "instruction": "参考"} for index in (1, 2)]}
    refs = [ImageReference(data=b"persona"), ImageReference(data=b"not-avatar", source_url="unknown")]
    with pytest.raises(IdentityRoleError, match="不在最终参考图"):
        asyncio.run(bind_generation_roles(plugin, make_event(), "画一个我的版本", refs,
                                          ready_binding=ready, allow_additional_refs=False))
    plugin._call_text_llm.assert_not_awaited()
    plugin._collect_event_references.assert_not_awaited()
