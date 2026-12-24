"""Independent forward material tests: no AstrBot, images, or live APIs needed."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from astrbot_plugin_selfie_image.generation.forward_materials import (
    ForwardMaterialError, cached_forward_materials, forward_image_groups,
    forward_image_sources, forward_materials_for_llm, parse_forward_materials,
    parse_reverse_arguments, resolve_forward_materials,
)
from astrbot_plugin_selfie_image.generation import reverse_material_service
from astrbot_plugin_selfie_image.main import SelfieImagePlugin


def text(value):
    return {"type": "text", "data": {"text": value}}


def image(value, **extra):
    return {"type": "image", "data": {"url": value, **extra}}


def node(*parts):
    return {"type": "node", "data": {"content": list(parts)}}


def forward(*nodes):
    return {"type": "forward", "data": {"content": list(nodes)}}


def event(*parts, bot=None):
    return SimpleNamespace(message_obj=SimpleNamespace(message=list(parts)), bot=bot)


def resolve(host, **limits):
    return asyncio.run(resolve_forward_materials(host, **limits))


def assert_error(code, func, *args, **kwargs):
    with pytest.raises(ForwardMaterialError) as caught:
        func(*args, **kwargs)
    assert caught.value.code == code
    assert str(caught.value)


@pytest.mark.parametrize("argument,index,requirements", [
    ("3 这是角色，保留帽子", 3, "这是角色，保留帽子"),
    ("  2\n保留衣服\n忽略背景  ", 2, "保留衣服\n忽略背景"),
    ("1", 1, ""), ("", None, ""), ("3girls, white dress", None, "3girls, white dress"),
    ("EELN82 保留衣服", None, "EELN82 保留衣服"), ("3这是角色", None, "3这是角色"),
])
def test_arguments_only_consume_standalone_leading_index(argument, index, requirements):
    assert parse_reverse_arguments(argument) == (index, requirements)


@pytest.mark.parametrize("argument", ["0 保留帽子", "-1", "99999999999999999999999"])
def test_invalid_index_is_not_used_as_material(argument):
    assert_error("invalid_index", parse_reverse_arguments, argument)


def test_plain_current_command_is_not_quote_material():
    host = event(text("/查看生图提示词 3 保留帽子"), image("https://current"))
    result = parse_forward_materials(host)
    assert result.messages == [] and not result.quote_requested and not result.is_forward
    assert resolve(host) == result


def test_expanded_mapping_nodes_keep_message_order_text_and_image_association():
    host = event(forward(node(text("第一条"), image("https://a", file="a.image")),
                         node(text("第二条")), node(image("https://b"))), text("/查看生图提示词"))
    result = parse_forward_materials(host)
    assert result.is_forward and not result.quote_requested
    assert [message.index for message in result.messages] == [1, 2, 3]
    assert [message.text for message in result.messages] == ["第一条", "第二条", ""]
    assert result.messages[0].image_sources == ["a.image", "https://a"]
    assert result.messages[2].image_sources == ["https://b"]
    assert result.select(2).text == "[消息 2]\n第二条"
    assert result.select(3).image_sources == ["https://b"]
    assert result.select().messages == result.messages
    assert "/查看" not in result.text


def test_reverse_command_index_organizes_only_the_selected_message(monkeypatch):
    selected = {}

    async def organize(_plugin, _event, bundle, *, nai=False, requirements=""):
        selected["material"] = bundle
        selected["nai"] = nai
        selected["requirements"] = requirements
        yield "消息 2 · 图片 1", ("反向提示词",)

    monkeypatch.setattr(reverse_material_service, "organize_forward_messages", organize)
    plugin = object.__new__(SelfieImagePlugin)
    plugin._permission_denied_message = lambda _event: ""
    host = event(forward(node(text("第一条")), node(text("第二条"), image("https://b"))))
    host.message_str = ""
    host.plain_result = lambda value: value

    async def collect():
        return [
            item async for item in plugin._cmd_reverse_image_prompt(host, "2 保留帽子")
        ]

    replies = asyncio.run(collect())
    assert [message.text for message in selected["material"].messages] == ["第二条"]
    assert selected["requirements"] == "保留帽子"
    assert selected["nai"] is False
    assert selected["material"].messages[0].image_sources == ["https://b"]
    assert replies[0] == "稍等，我整理一下提示词。"
    assert replies[1] == "消息 2 · 图片 1"
    assert "反向提示词" in replies[2]


def test_object_nodes_and_reply_wrappers_are_supported():
    Plain = type("Plain", (), {})
    Image = type("Image", (), {})
    Node = type("Node", (), {})
    Nodes = type("Nodes", (), {})
    Reply = type("Reply", (), {})
    plain = Plain()
    plain.text = "正文"
    picture = Image()
    picture.file, picture.url = "local.png", "https://original"
    first = Node()
    first.content = [plain, picture]
    nodes = Nodes()
    nodes.nodes = [first]
    reply = Reply()
    reply.chain = [nodes]
    reply.message_str = ""
    result = parse_forward_materials(event(reply))
    assert result.quote_requested and result.is_forward
    assert result.messages[0].text == "正文"
    assert result.image_sources == ["local.png", "https://original"]


def test_nested_nodes_are_depth_first_and_empty_containers_not_numbered():
    host = event(forward(node(text("父节点"), forward(node(text("子一")), node(text("子二")))),
                         node(forward(node(text("子三")))), node(text("末条"))))
    result = parse_forward_materials(host)
    assert [message.text for message in result.messages] == ["父节点", "子一", "子二", "子三", "末条"]
    assert len(set(message.path for message in result.messages)) == 5
    assert result.select(3).messages[0].index == 3


def test_empty_leaf_preserves_sequence_but_selection_is_explicit_failure():
    result = parse_forward_materials(event(forward(node({"type": "face"}), node(text("第二条")))))
    assert len(result.messages) == 2 and result.select(2).messages[0].text == "第二条"
    assert_error("no_material", result.select, 1)
    for index in (0, -1, 3, True, "1"):
        assert_error("index_out_of_range", result.select, index)


def test_duplicate_protocol_roots_do_not_duplicate_actual_messages():
    parts = [forward(node(text("相同正文")), node(text("相同正文")))]
    host = event(*parts)
    host.message_obj.raw_message = {"message": parts}
    host.raw_message = {"message": parts}
    result = parse_forward_materials(host)
    assert [message.text for message in result.messages] == ["相同正文", "相同正文"]


def test_raw_forward_is_preferred_to_transcoded_reply_text_stub():
    host = event({"type": "reply", "message": [text("[转发聊天记录]")]})
    host.raw_message = {"message": [forward(node(text("真实正文")))]}
    assert parse_forward_materials(host).messages[0].text == "真实正文"


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("api_attribute", [False, True])
def test_reply_get_msg_then_real_forward_id_get_forward_msg_with_routing(wrapped, api_attribute):
    payload = {"message": [{"type": "forward", "data": {"id": "real-forward-resource"}}]}
    forward_payload = {"messages": [{"sender": {"nickname": "someone"}, "content": [text("first"), image("https://a")]},
                                    {"sender": {}, "message": [text("second")]}]}
    api = SimpleNamespace(call_action=AsyncMock(side_effect=[{"data": payload} if wrapped else payload,
                                                            {"data": {"data": forward_payload}} if wrapped else forward_payload]))
    host = event({"type": "reply", "data": {"id": "77"}}, bot=SimpleNamespace(api=api) if api_attribute else api)
    host.message_obj.raw_message = {"self_id": "bot-one"}
    result = resolve(host)
    assert result.quote_requested and result.is_forward
    assert [message.text for message in result.messages] == ["first", "second"]
    assert result.messages[0].image_sources == ["https://a"]
    assert api.call_action.await_args_list == [call("get_msg", message_id=77, self_id="bot-one"),
                                              call("get_forward_msg", id="real-forward-resource", self_id="bot-one")]


def test_expanded_reply_needs_no_api_and_preserves_text_image_and_line_breaks():
    host = event({"type": "reply", "data": {"id": 77}, "message": [text("第一行\n第二行"), image("https://a")]})
    result = resolve(host)
    assert not result.is_forward and result.quote_requested
    assert result.messages[0].text == "第一行\n第二行"
    assert result.image_sources == ["https://a"]


def test_reply_metadata_inside_a_resolved_message_is_not_expanded_as_material():
    payload = {"message": [
        {"type": "reply", "data": {"id": "66"}},
        text("这张反推大概是：纯文字内容"),
    ]}
    api = SimpleNamespace(call_action=AsyncMock(return_value=payload))
    host = event({"type": "reply", "data": {"id": "77"}}, bot=SimpleNamespace(api=api))

    result = resolve(host)

    assert result.quote_requested and not result.is_forward
    assert [message.text for message in result.messages] == ["这张反推大概是：纯文字内容"]
    assert result.image_sources == []
    assert api.call_action.await_args_list == [call("get_msg", message_id=77)]


@pytest.mark.parametrize("parts,text_value,sources", [
    ((text("只发文字"),), "只发文字", []),
    ((image("https://only-image"),), "", ["https://only-image"]),
    ((text("图文"), image("https://mixed")), "图文", ["https://mixed"]),
])
def test_forward_nodes_support_pure_text_pure_image_and_mixed_messages(parts, text_value, sources):
    result = parse_forward_materials(event(forward(node(*parts))))
    assert result.is_forward and len(result.messages) == 1
    assert result.messages[0].text == text_value
    assert result.messages[0].image_sources == sources


def test_missing_ids_and_unresolved_pure_parse_fail_without_api_calls():
    api = SimpleNamespace(call_action=AsyncMock())
    assert_error("unresolved_reference", parse_forward_materials, event({"type": "forward", "data": {"id": "x"}}, bot=api))
    api.call_action.assert_not_called()
    assert_error("missing_id", resolve, event({"type": "forward"}))
    assert_error("api_unavailable", resolve, event({"type": "reply", "data": {"id": 1}}))


@pytest.mark.parametrize("payload", [None, {}, {"data": {"wrong": []}}, {"retcode": 100, "data": {"messages": []}}])
def test_invalid_and_failed_api_payloads_are_clear_failures(payload):
    api = SimpleNamespace(call_action=AsyncMock(return_value=payload))
    expected = "unavailable" if isinstance(payload, dict) and payload.get("retcode") else "invalid_payload"
    assert_error(expected, resolve, event({"type": "forward", "data": {"id": "x"}}, bot=api))
    api.call_action.assert_awaited_once()


def test_api_exception_is_not_retried_or_exposed_as_material():
    api = SimpleNamespace(call_action=AsyncMock(side_effect=RuntimeError("API key secret")))
    with pytest.raises(ForwardMaterialError) as caught:
        resolve(event({"type": "reply", "data": {"id": 1}}, bot=api))
    assert caught.value.code == "unavailable" and "secret" not in str(caught.value)
    api.call_action.assert_awaited_once()


def test_timeout_is_distinct_and_cancellation_propagates():
    api = SimpleNamespace(call_action=AsyncMock(side_effect=asyncio.TimeoutError))
    assert_error("timeout", resolve, event({"type": "forward", "data": {"id": "x"}}, bot=api))
    api.call_action.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        resolve(event({"type": "forward", "data": {"id": "x"}}, bot=api))


def test_api_calls_are_cached_per_resolution_but_node_occurrences_retained():
    ref = {"type": "forward", "data": {"id": "same"}}
    api = SimpleNamespace(call_action=AsyncMock(return_value={"messages": [node(text("same"))]}))
    result = resolve(event(forward(node(ref), node(ref)), bot=api))
    assert [message.text for message in result.messages] == ["same", "same"]
    api.call_action.assert_awaited_once_with("get_forward_msg", id="same")


def test_recursive_remote_ids_fail_instead_of_returning_partial_transcript():
    ref = {"type": "forward", "data": {"id": "same"}}
    api = SimpleNamespace(call_action=AsyncMock(return_value={"messages": [node(text("partial")), node(ref)]}))
    assert_error("cycle", resolve, event(ref, bot=api))
    api.call_action.assert_awaited_once()


@pytest.mark.parametrize("limit,code,host", [
    ({"max_messages": 1}, "message_limit", event(forward(node(text("first")), node(text("second"))))),
    ({"max_chars": 5}, "text_limit", event(forward(node(text("123456"))))),
    ({"max_sources": 1}, "image_limit", event(forward(node(image("a"), image("b"))))),
    ({"max_depth": 2}, "depth_limit", event(forward(node(forward(node(text("deep"))))))),
    ({"max_segments": 2}, "segment_limit", event(forward(node(text("deep"))))),
])
def test_limits_never_silently_truncate(limit, code, host):
    assert_error(code, parse_forward_materials, host, **limit)


def test_remote_api_limit_is_explicit():
    api = SimpleNamespace(call_action=AsyncMock(return_value={"message": [{"type": "forward", "data": {"id": "x"}}]}))
    assert_error("api_limit", resolve, event({"type": "reply", "data": {"id": 1}}, bot=api), max_api_calls=1)
    api.call_action.assert_awaited_once()


def test_python_cycles_fail_and_ignored_sender_images_are_not_material():
    body = []
    body.append(body)
    assert_error("cycle", parse_forward_materials, event(forward(node(body))))
    host = event(forward({"sender": {"avatar": image("https://avatar")}, "content": [text("body")]}))
    assert parse_forward_materials(host).image_sources == []


def test_raw_cq_forward_is_resolved_and_image_representations_remain_associated():
    api = SimpleNamespace(call_action=AsyncMock(return_value={"messages": [node(text("body[CQ:image,file=a,url=https://a]"))]}))
    host = event({"type": "reply", "message": "[CQ:forward,id=resource]"}, bot=api)
    result = resolve(host)
    assert result.messages[0].text == "body"
    assert result.messages[0].image_sources == ["a", "https://a"]
    api.call_action.assert_awaited_once_with("get_forward_msg", id="resource")


def test_incomplete_forward_cannot_be_replaced_by_neighbor_text():
    host = event(forward(node(text("available")), node({"type": "forward"})))
    assert_error("missing_id", resolve, host)


def test_empty_forward_and_invalid_reply_id_are_not_direct_input():
    api = SimpleNamespace(call_action=AsyncMock(return_value={"messages": []}))
    assert_error("no_material", resolve, event({"type": "forward", "data": {"id": "x"}}, bot=api))
    assert_error("invalid_id", resolve, event({"type": "reply", "data": {"id": "invalid"}}, bot=api))


@pytest.mark.parametrize("limits", [{"max_chars": 0}, {"max_messages": True}, {"timeout": 0}])
def test_invalid_configuration_is_rejected(limits):
    with pytest.raises(ValueError):
        parse_forward_materials(event(), **limits)



def test_forward_material_helpers_preserve_image_groups():
    material = parse_forward_materials(event(forward(node(image("https://a", file="a")))))
    assert forward_image_groups(material) == [["a", "https://a"]]
    assert forward_image_sources(material) == ["a"]


def test_forward_materials_for_llm_resolves_once_and_caches():
    api = SimpleNamespace(call_action=AsyncMock(return_value={
        "status": "ok", "retcode": 0,
        "data": {"messages": [node(text("1girl, red dress"), image("https://cdn.example/a.png"))]},
    }))
    host = event({"type": "reply", "chain": [{"type": "forward", "data": {"id": "fw1"}}]}, bot=api)

    first = asyncio.run(forward_materials_for_llm(host))
    second = asyncio.run(forward_materials_for_llm(host))

    assert first is not None and first is second
    assert "1girl, red dress" in first.text
    assert forward_image_sources(first) == ["https://cdn.example/a.png"]
    assert api.call_action.await_count == 1
    assert cached_forward_materials(host) is first


def test_forward_sources_enter_the_forward_reference_bucket():
    from astrbot_plugin_selfie_image.features.reference_collector import ReferenceCollector

    host = SimpleNamespace(message_obj=None, message=None, raw_message=None)
    collector = ReferenceCollector(
        max_bytes=1024 * 1024,
        forward_sources=["https://cdn.example/fwd.png", "fwd-local.png"],
    )
    buckets = collector.collect_source_buckets(host)
    assert buckets["forward"] == ["https://cdn.example/fwd.png", "fwd-local.png"]


def _json_card(resid="resid-123"):
    import json
    card = {
        "app": "com.tencent.multimsg",
        "meta": {"detail": {"resid": resid, "source": "群聊的聊天记录", "summary": "查看1条转发消息"}},
    }
    return {"type": "json", "data": {"data": json.dumps(card, ensure_ascii=False)}}


def test_json_multimsg_card_resolves_via_resid():
    api = SimpleNamespace(call_action=AsyncMock(return_value={
        "status": "ok", "retcode": 0,
        "data": {"messages": [{"sender": {"user_id": 1}, "message": [text("1girl, red dress")]}]},
    }))
    host = event({"type": "reply", "id": "1853831208", "chain": [_json_card()]}, bot=api)

    result = resolve(host)

    assert result.is_forward is True
    assert "1girl, red dress" in result.text
    api.call_action.assert_awaited_once_with("get_forward_msg", id="resid-123")


def test_non_forward_json_card_is_not_a_forward_material():
    host = event({"type": "json", "data": {"data": '{"app":"com.tencent.miniapp","meta":{}}'}})
    with pytest.raises(ForwardMaterialError) as caught:
        parse_forward_materials(host)
    assert caught.value.code == "no_material"


def test_fill_command_prompt_from_forward_uses_json_card_and_caches():
    from astrbot_plugin_selfie_image.generation.forward_materials import fill_command_prompt_from_forward

    api = SimpleNamespace(call_action=AsyncMock(return_value={
        "status": "ok", "retcode": 0,
        "data": {"messages": [node(text("1girl, red dress"))]},
    }))
    host = event({"type": "reply", "id": "99", "chain": [_json_card()]}, bot=api)

    first, err1 = asyncio.run(fill_command_prompt_from_forward(host, ""))
    second, err2 = asyncio.run(fill_command_prompt_from_forward(host, "--ar 16:9"))

    assert err1 == "" and err2 == ""
    assert "1girl, red dress" in first
    assert "1girl, red dress" in second and "--ar 16:9" in second
    assert api.call_action.await_count == 1


def test_nai_command_uses_json_multimsg_forward_prompt(tmp_path, monkeypatch):
    from astrbot_plugin_selfie_image.nai import commands as nai_commands
    from tests.test_nai_commands import plugin_for_nai

    monkeypatch.setattr(nai_commands.prompt_pack, "require_or_start", lambda *_a: True)
    plugin, captured = plugin_for_nai(tmp_path)
    api = SimpleNamespace(call_action=AsyncMock(return_value={
        "status": "ok", "retcode": 0,
        "data": {"messages": [node(text("1girl, solo, blue hair, cherry blossoms"))]},
    }))

    class NaiEvent:
        message_str = "nai"
        unified_msg_origin = "session-a"
        bot = api

        def __init__(self):
            self.message_obj = SimpleNamespace(
                message=[{"type": "reply", "id": "1853831208", "chain": [_json_card()]}],
            )

        def plain_result(self, value):
            return value

        def get_sender_id(self):
            return "user"

    host = NaiEvent()

    async def run():
        return [item async for item in plugin.cmd_nai(host)]

    messages = asyncio.run(run())

    assert messages and "请输入提示词" not in messages[0]
    assert "NAI 正在生成" in messages[0]
    assert "1girl, solo, blue hair, cherry blossoms" in captured["summary"]["user_prompt"]
