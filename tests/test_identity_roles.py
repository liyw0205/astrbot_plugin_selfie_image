"""Offline tests for identity and image role binding."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.generation.identity_roles import (
    IDENTITY_ROLE_SYSTEM, IdentityRoleError, bind_generation_roles, current_identity_candidates,
    resolve_identity_candidates,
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


def test_numeric_qq_number_is_an_explicit_identity_candidate():
    event = make_event()
    event.message_str = "画一个2650115317的版本"
    candidates = current_identity_candidates(Plugin(plan()), event, event.message_str)
    assert [(row["user_id"], row["kind"]) for row in candidates] == [("2650115317", "qq_number")]
    assert candidates[0]["avatar"] == "https://q4.qlogo.cn/headimg_dl?dst_uin=2650115317&spec=640"


def test_displayed_at_mention_digits_are_not_duplicated_as_typed_qq_number():
    event = make_event(mentions=[("123456780", "测试角色0")])
    event.message_str = "画一个@测试角色0(123456780)的版本"
    candidates = current_identity_candidates(Plugin(plan()), event, event.message_str)
    assert [(row["user_id"], row["kind"]) for row in candidates] == [
        ("123456780", "mentioned_user"),
    ]


def test_qq_avatar_identity_is_planned_and_downloaded():
    uid = "2650115317"
    avatar = f"https://q4.qlogo.cn/headimg_dl?dst_uin={uid}&spec=640"
    response = plan(
        prompt="画这个 QQ 用户的版本",
        identity_targets=[{"user_id": uid, "role": "主体身份", "instruction": "使用该用户头像的可见身份"}],
        reference_roles=[],
    )
    plugin = Plugin(response)
    plugin._collect_event_references.return_value = SimpleNamespace(
        extra=[ImageReference(data=b"qq-avatar", source_url=avatar)], failed_count=0,
    )
    event = make_event()
    event.message_str = f"画一个{uid}的版本"

    prompt, refs, metadata = asyncio.run(bind_generation_roles(plugin, event, event.message_str, []))

    assert [ref.source_url for ref in refs] == [avatar]
    assert metadata["identity_targets"][0]["image_index"] == 1
    assert "参考图1（主体身份）" in prompt
    plugin._collect_event_references.assert_awaited_once()
    assert plugin._collect_event_references.await_args.kwargs["extra_sources"] == [avatar]


def test_group_nickname_candidate_and_context_identity_are_available_to_planner():
    response = plan(
        prompt="画群成员小胖的版本",
        identity_targets=[{"user_id": "200", "role": "主体身份", "instruction": "使用头像可见身份"}],
        reference_roles=[],
    )
    plugin = Plugin(response)
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[{
        "user_id": "200", "nickname": "小明", "card": "小胖", "names": ["小胖", "小明"],
    }]))
    plugin._format_context_for_llm_async = AsyncMock(
        return_value="用户: [10:00] 小胖(ID:200): 早上好",
    )
    plugin._collect_event_references.return_value = SimpleNamespace(
        extra=[ImageReference(data=b"member-avatar", source_url="avatar")], failed_count=0,
    )
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个小胖的版本"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))
    assert [(row["user_id"], row["kind"]) for row in candidates] == [("200", "group_member")]

    prompt, refs, metadata = asyncio.run(bind_generation_roles(
        plugin, event, event.message_str, [], include_context_identity=True,
    ))
    assert refs[0].source_url
    assert metadata["identity_targets"][0]["user_id"] == "200"
    payload = json.loads(plugin._call_text_llm.await_args.args[1])
    assert "小胖(ID:200)" in payload["conversation_context"]
    assert payload["identity_candidates"] == [
        {"user_id": "200", "label": "小胖", "kind": "group_member"},
    ]


def test_context_alias_can_resolve_pronoun_identity_when_llm_requests_context():
    response = plan(
        prompt="按上下文指代的人物画版本",
        identity_targets=[{"user_id": "12345", "role": "主体身份", "instruction": "使用头像可见身份"}],
        reference_roles=[],
    )
    plugin = Plugin(response)
    plugin._format_context_for_llm_async = AsyncMock(
        return_value="用户: [10:00] 小胖(ID:12345): 我刚发了图",
    )
    event = make_event()
    event.message_str = "画他的版本"

    candidates = asyncio.run(resolve_identity_candidates(
        plugin, event, event.message_str, include_context=True,
    ))
    assert [(row["user_id"], row["label"], row["kind"]) for row in candidates] == [
        ("12345", "小胖", "context_user"),
    ]

    prompt, refs, metadata = asyncio.run(bind_generation_roles(
        plugin, event, event.message_str, [], include_context_identity=True,
    ))
    assert refs and metadata["identity_targets"][0]["user_id"] == "12345"
    payload = json.loads(plugin._call_text_llm.await_args.args[1])
    assert "小胖(ID:12345)" in payload["conversation_context"]
    assert payload["identity_candidates"] == [
        {"user_id": "12345", "label": "小胖", "kind": "context_user"},
    ]


def test_network_character_name_stays_text_when_no_avatar_candidate_matches():
    plugin = Plugin(plan())
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[{
        "user_id": "200", "nickname": "小明", "card": "小胖", "names": ["小胖", "小明"],
    }]))
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个初音未来的版本"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))
    prompt, refs, metadata = asyncio.run(bind_generation_roles(
        plugin, event, event.message_str, [], include_context_identity=False,
    ))

    assert candidates == []
    assert refs == []
    assert prompt == event.message_str
    assert metadata["identity_targets"] == []
    plugin._call_text_llm.assert_not_awaited()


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
def test_model_cannot_select_unmentioned_or_bot_identity_is_ignored_not_bound(bad):
    plugin = Plugin(plan(**bad))
    event = make_event(mentions=[("200", "Alice")])
    prompt, refs, metadata = asyncio.run(bind_generation_roles(
        plugin, event, "画一个我的版本", [ImageReference(data=b"ref")],
    ))
    # An unresolvable nickname/identity is optional: drop it instead of
    # failing the whole generation or fetching the wrong avatar.
    assert metadata["identity_targets"] == []
    assert refs == [ImageReference(data=b"ref")]
    assert "身份参考图" not in prompt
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


def test_echoed_display_mention_of_bound_identity_is_removed_not_failed():
    event = make_event(mentions=[("2824134689", "肥肥")])
    event.message_str = "@肥肥(2824134689) 你变成玩偶和她合影"
    avatar = "https://q4.qlogo.cn/headimg_dl?dst_uin=2824134689&spec=640"
    response = plan(
        prompt="把@肥肥(2824134689)变成玩偶，与她合影",
        identity_targets=[{
            "user_id": "2824134689", "role": "同框对象",
            "instruction": "使用头像身份，与 AI 主角合影",
        }],
        reference_roles=[{"image_index": 1, "role": "主体身份", "instruction": "AI 主角"}],
    )
    plugin = Plugin(response)
    plugin._collect_event_references = AsyncMock(return_value=SimpleNamespace(
        extra=[ImageReference(data=b"fetched-avatar", source_url=avatar)], failed_count=0,
    ))

    prompt, _, metadata = asyncio.run(bind_generation_roles(
        plugin, event, event.message_str, [ImageReference(data=b"avatar")],
    ))

    assert "@肥肥(2824134689)" not in prompt
    assert "身份" in prompt or "主体" in prompt
    assert metadata["identity_targets"][0]["user_id"] == "2824134689"


def test_quote_image_is_labeled_visual_material_for_planner(monkeypatch):
    from astrbot_plugin_selfie_image.generation.identity_roles import resolve_visual_materials

    class BucketCollector:
        def collect_source_buckets(self, _event):
            return {
                "message": [],
                "quote": ["https://cdn.example/bot-selfie.png"],
                "forward": [],
                "at_avatar": [],
                "context": [],
                "extra": [],
                "persona": [],
            }

    async def collector_factory(_event, **_kwargs):
        return BucketCollector()

    plugin = SimpleNamespace(_reference_collector=collector_factory)
    event = make_event()
    ref = ImageReference(data=b"quote-image", source_url="https://cdn.example/bot-selfie.png")

    materials = asyncio.run(resolve_visual_materials(plugin, event, [ref]))

    assert materials == [{"image_index": 1, "source": "quote"}]


def test_planner_payload_includes_visual_materials_with_origins():
    event = make_event(mentions=[("200", "Alice")])
    event.message_str = "@Alice 和这张图里的人合影"
    avatar = "https://q4.qlogo.cn/headimg_dl?dst_uin=200&spec=640"
    response = plan(
        prompt="AI 主角与图2 中人物合影",
        identity_targets=[{"user_id": "200", "role": "同框对象", "instruction": "使用头像身份"}],
        reference_roles=[
            {"image_index": 1, "role": "主体身份", "instruction": "AI 主角"},
            {"image_index": 2, "role": "同框人物", "instruction": "按引用图人物出现"},
        ],
    )
    plugin = Plugin(response)
    plugin._collect_event_references = AsyncMock(return_value=SimpleNamespace(
        extra=[ImageReference(data=b"fetched-avatar", source_url=avatar)], failed_count=0,
    ))
    plugin._reference_collector = None

    _, _, metadata = asyncio.run(bind_generation_roles(
        plugin, event, event.message_str,
        [
            ImageReference(data=b"ai-avatar", source_url=avatar),
            ImageReference(data=b"quote-image"),
        ],
    ))

    payload = json.loads(plugin._call_text_llm.await_args.args[1])
    assert payload["visual_materials"] == [
        {"image_index": 1, "source": "extra"},
        {"image_index": 2, "source": "extra"},
    ]
    assert any(item["user_id"] == "200" and item["kind"] == "mentioned_user"
               for item in payload["identity_candidates"])


def test_nickname_falls_back_to_context_when_group_members_unavailable():
    plugin = Plugin(plan())
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[]))
    plugin._format_context_for_llm_async = AsyncMock(
        return_value="用户: 小胖(ID:12345): 大家好",
    )
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个小胖的版本"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))

    assert [(row["user_id"], row["kind"]) for row in candidates] == [("12345", "context_user")]


def test_ambiguous_group_nickname_is_not_guessed():
    plugin = Plugin(plan())
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[
        {"user_id": "200", "nickname": "小胖", "card": "", "names": ["小胖"]},
        {"user_id": "300", "nickname": "小胖", "card": "", "names": ["小胖"]},
    ]))
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个小胖的版本"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))

    assert candidates == []


def test_unresolved_nickname_is_described_without_binding():
    response = plan(
        prompt="画一个小胖形象的版本，文字描述人物",
        identity_targets=[],
        reference_roles=[],
    )
    plugin = Plugin(response)
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[]))
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个小胖的版本"

    prompt, refs, metadata = asyncio.run(bind_generation_roles(
        plugin, event, event.message_str, [],
    ))

    assert refs == []
    assert metadata["identity_targets"] == []
    plugin._collect_event_references.assert_not_awaited()


def test_nickname_matching_does_not_split_ascii_or_short_names():
    from astrbot_plugin_selfie_image.generation.identity_roles import _name_mentioned

    assert _name_mentioned("Alice", "画一个 Alice 的版本")
    assert not _name_mentioned("Al", "画一个 Alice 的版本")
    assert not _name_mentioned("A", "画一个 Alice 的版本")
    assert _name_mentioned("小胖", "画一个小胖的版本")
    assert not _name_mentioned("胖", "画一个小胖的版本")


def test_group_nickname_with_parenthetical_alias_matches_base_name():
    plugin = Plugin(plan())
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[
        {"user_id": "3908144540", "nickname": "机器猫（o 画空格）", "card": "",
         "names": ["机器猫（o 画空格）"]},
        {"user_id": "200", "nickname": "小明", "card": "", "names": ["小明"]},
    ]))
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个机器猫的版本"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))

    assert [(row["user_id"], row["label"], row["kind"]) for row in candidates] == [
        ("3908144540", "机器猫", "group_member"),
    ]


def test_duplicate_group_nickname_resolved_by_quoted_message_author():
    plugin = Plugin(plan())
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[
        {"user_id": "2824134689", "nickname": "肥肥", "card": "", "names": ["肥肥"]},
        {"user_id": "1713249156", "nickname": "肥肥", "card": "", "names": ["肥肥"]},
    ]))
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个肥肥的版本"
    event.message_obj.quote.sender_id = "2824134689"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))

    assert [(row["user_id"], row["label"], row["kind"]) for row in candidates] == [
        ("2824134689", "肥肥", "group_member"),
    ]


def test_duplicate_group_nickname_without_quote_evidence_stays_unbound():
    plugin = Plugin(plan())
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[
        {"user_id": "2824134689", "nickname": "肥肥", "card": "", "names": ["肥肥"]},
        {"user_id": "1713249156", "nickname": "肥肥", "card": "", "names": ["肥肥"]},
    ]))
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个肥肥的版本"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))

    assert candidates == []


def test_duplicate_nickname_falls_back_to_most_recent_context_speaker():
    plugin = Plugin(plan())
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[
        {"user_id": "1713249156", "nickname": "肥肥", "card": "", "names": ["肥肥"]},
        {"user_id": "2824134689", "nickname": "肥肥", "card": "", "names": ["肥肥"]},
    ]))
    plugin._format_context_for_llm_async = AsyncMock(return_value=(
        "用户: 肥肥(ID:1713249156): 早上好\n"
        "用户: 肥肥(ID:2824134689): 刚刚说话"
    ))
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个肥肥的版本"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))

    assert [(row["user_id"], row["kind"]) for row in candidates] == [("2824134689", "group_member")]


def test_quoted_author_wins_over_recent_context_for_duplicate_nickname():
    plugin = Plugin(plan())
    plugin.qq_group_cache = SimpleNamespace(list_members=AsyncMock(return_value=[
        {"user_id": "1713249156", "nickname": "肥肥", "card": "", "names": ["肥肥"]},
        {"user_id": "2824134689", "nickname": "肥肥", "card": "", "names": ["肥肥"]},
    ]))
    plugin._format_context_for_llm_async = AsyncMock(return_value=(
        "用户: 肥肥(ID:2824134689): 刚刚说话"
    ))
    event = make_event()
    event.group_id = "12"
    event.message_str = "画一个肥肥的版本"
    event.message_obj.quote.sender_id = "1713249156"

    candidates = asyncio.run(resolve_identity_candidates(plugin, event, event.message_str))

    assert [(row["user_id"], row["kind"]) for row in candidates] == [("1713249156", "group_member")]
