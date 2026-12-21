"""Offline contracts for semantic retry planning (no real model or image I/O)."""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.generation.retry_plan import (
    MAX_RETRY_PLAN_IMAGES,
    MAX_RETRY_PLAN_INPUT_CHARS,
    MAX_RETRY_PLAN_OUTPUT_CHARS,
    RETRY_PLAN_SYSTEM,
    RetryPlanError,
    plan_retry,
)


def _plan(**changes):
    result = {
        "prompt": "银发人物站在窗边，穿蓝色外套。标牌逐字写着‘Hello @world’。",
        "generation_mode": "img2img",
        "preserve": ["银发人物身份", "窗边构图"],
        "change": ["保留上一轮蓝色外套修改", "加入用户指定标牌文字"],
        "reference_roles": [{"image_index": 1, "role": "主体身份", "instruction": "保留脸部身份，不复制原服装"}],
        "aspect_ratio": "3:4",
    }
    result.update(changes)
    return result


def _ref(data=b"image-1"):
    return SimpleNamespace(data=data, mime_type="image/png", source_url="private-cache-path")


def _run(plugin, *, refs=None, base_prompt="原有效提示词", feedback="修改画面", source_record=None, event=None):
    return asyncio.run(plan_retry(
        plugin, event, base_prompt=base_prompt, feedback=feedback,
        refs=[_ref()] if refs is None else refs,
        source_record={} if source_record is None else source_record,
    ))


def test_one_call_has_nonempty_system_exact_images_timeout_and_no_fallback():
    expected = _plan(reference_roles=[
        {"image_index": 1, "role": "身份", "instruction": "身份参考"},
        {"image_index": 2, "role": "服装", "instruction": "只使用服装"},
    ])
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected)))
    event = SimpleNamespace(message_str="@张三 换成他", get_sender_id=lambda: "sender-1", message_obj={
        "message": [{"type": "at", "data": {"qq": "1234", "name": "张三"}}],
    })
    refs = [_ref(b"first"), _ref(b"second")]
    assert _run(plugin, refs=refs, event=event) == expected
    plugin._call_text_llm.assert_awaited_once()
    args, kwargs = plugin._call_text_llm.call_args
    assert args[0] is event
    assert kwargs == {
        "system": RETRY_PLAN_SYSTEM, "images": [b"first", b"second"],
        "timeout": 60, "allow_provider_fallback": False,
    }
    assert RETRY_PLAN_SYSTEM.strip()
    payload = json.loads(args[1])
    assert payload["reference_images"] == [{"image_index": 1}, {"image_index": 2}]
    assert payload["event_context"]["mentions"] == [{"user_id": "1234", "label": "张三"}]
    assert payload["event_context"]["sender_id"] == "sender-1"
    assert "private-cache-path" not in args[1]


def test_cumulative_edits_and_exact_picture_text_are_model_data_not_raw_appends():
    expected = _plan()
    record = {
        "original_prompt": "红色外套", "generated_image_paths": ["not-an-input-image"],
        "request_data": {
            "last_feedback": "改成蓝色外套", "retry_plan": {"prompt": "银发人物穿蓝色外套"},
            "api_key": "secret", "images": ["not-an-input-image"],
        },
    }
    before = copy.deepcopy(record)
    base = "银发人物穿蓝色外套，窗边站立"
    feedback = "@张三(1234) 保持上次蓝色外套；标牌写‘Hello @world’"
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected, ensure_ascii=False)))
    result = _run(plugin, base_prompt=base, feedback=feedback, source_record=record)
    assert result == expected
    assert feedback not in result["prompt"]
    assert "Hello @world" in result["prompt"]
    assert "@张三" not in result["prompt"] and "1234" not in result["prompt"]
    payload = json.loads(plugin._call_text_llm.call_args.args[1])
    assert payload["base_prompt"] == base and payload["feedback"] == feedback
    assert payload["source_record"]["request_data"]["last_feedback"] == "改成蓝色外套"
    assert payload["source_record"]["request_data"]["retry_plan"]["prompt"] == "银发人物穿蓝色外套"
    assert "secret" not in plugin._call_text_llm.call_args.args[1]
    assert record == before


@pytest.mark.parametrize("feedback", ["不要参考图，从零画", "再来一张", "保留语义但完全重新设计"])
def test_mode_is_model_decision_not_local_keyword_route(feedback):
    expected = _plan(generation_mode="text2img", reference_roles=[])
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected)))
    assert _run(plugin, feedback=feedback) == expected
    assert plugin._call_text_llm.call_args.kwargs["images"] == [b"image-1"]
    assert "用户明确不要参考图" in plugin._call_text_llm.call_args.kwargs["system"]


def test_text_only_plan_without_any_images_is_valid():
    expected = _plan(generation_mode="text2img", reference_roles=[], aspect_ratio="")
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected)))
    assert _run(plugin, refs=[]) == expected
    assert plugin._call_text_llm.call_args.kwargs["images"] == []


def test_text_only_retry_plan_explicitly_returns_no_roles_for_downstream_binder():
    expected = _plan(generation_mode="text2img", reference_roles=[])
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected)))
    result = _run(plugin, refs=[_ref(b"old-identity-image")], feedback="从零设计")
    assert result["generation_mode"] == "text2img"
    assert result["reference_roles"] == []
    # Planner sees genuine refs to judge the request, but downstream must use
    # the validated text2img result (and not silently reuse these images).
    assert plugin._call_text_llm.call_args.kwargs["images"] == [b"old-identity-image"]


def test_second_retry_uses_previous_effective_revision_as_base_prompt():
    first_prompt = "初始：窗边白裙"
    effective_previous_prompt = "窗边白裙；上一轮已改为蓝色外套并保留自然比例"
    expected = _plan(
        prompt=effective_previous_prompt + "；本轮再加柔和晨光",
        change=["延续蓝色外套和自然比例", "加入柔和晨光"],
    )
    record = {
        "original_prompt": first_prompt,
        "request_data": {
            "retry_plan": {"prompt": effective_previous_prompt},
            "last_feedback": "蓝色外套并保留自然比例",
        },
    }
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected, ensure_ascii=False)))

    result = _run(
        plugin,
        base_prompt=effective_previous_prompt,
        feedback="加柔和晨光",
        source_record=record,
    )

    assert result == expected
    request = json.loads(plugin._call_text_llm.call_args.args[1])
    assert request["base_prompt"] == effective_previous_prompt
    assert request["source_record"]["original_prompt"] == first_prompt
    assert request["source_record"]["request_data"]["retry_plan"]["prompt"] == effective_previous_prompt


def test_fenced_json_is_accepted_without_free_text_or_extra_call():
    expected = _plan()
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value="```json\n" + json.dumps(expected) + "\n```"))
    assert _run(plugin) == expected
    plugin._call_text_llm.assert_awaited_once()


def test_missing_text_model_rejects_without_old_prompt_fallback():
    with pytest.raises(RetryPlanError, match="未配置可用的文本模型"):
        _run(SimpleNamespace())


@pytest.mark.parametrize("response", [None, "", "no JSON", "[]", "{\"prompt\":\"old\"}", '{"prompt":"x","prompt":"y"}'])
def test_invalid_response_rejects_once_without_old_prompt_fallback(response):
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=response))
    with pytest.raises(RetryPlanError, match="重绘规划失败"):
        _run(plugin)
    plugin._call_text_llm.assert_awaited_once()


@pytest.mark.parametrize("failure", [TimeoutError("sensitive-endpoint"), RuntimeError("secret")])
def test_model_exception_is_clear_and_not_retried_or_exposed(failure):
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(side_effect=failure))
    with pytest.raises(RetryPlanError, match="文本模型调用失败") as error:
        _run(plugin)
    assert str(failure) not in str(error.value)
    plugin._call_text_llm.assert_awaited_once()


def test_img2img_without_real_refs_rejects_even_if_history_has_images():
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan())))
    with pytest.raises(RetryPlanError, match="没有可用参考图片"):
        _run(plugin, refs=[], source_record={"generated_image_paths": ["old.png"]})
    plugin._call_text_llm.assert_awaited_once()


@pytest.mark.parametrize("mode", ["selfie", "video", "IMG2IMG", None, [], {}])
def test_unsupported_generation_modes_reject_with_clear_error(mode):
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan(generation_mode=mode))))
    with pytest.raises(RetryPlanError, match="不支持的 generation_mode"):
        _run(plugin)
    plugin._call_text_llm.assert_awaited_once()


@pytest.mark.parametrize("index", [0, -1, 2, True, "1", 1.0, None])
def test_reference_indices_are_integers_in_actual_refs_range(index):
    role = {"image_index": index, "role": "主体", "instruction": "身份参考"}
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan(reference_roles=[role]))))
    with pytest.raises(RetryPlanError, match="参考图序号"):
        _run(plugin, source_record={"generated_image_paths": ["old1.png", "old2.png"]})
    plugin._call_text_llm.assert_awaited_once()


@pytest.mark.parametrize("changes,match", [
    ({"prompt": "  "}, "完整修订提示词"),
    ({"preserve": "keep"}, "preserve"),
    ({"change": [" "]}, "change"),
    ({"reference_roles": {}}, "reference_roles"),
    ({"reference_roles": []}, "明确参考图角色"),
    ({"generation_mode": "text2img"}, "纯文生图不能"),
    ({"aspect_ratio": "0:4"}, "aspect_ratio"),
    ({"aspect_ratio": "原比例"}, "aspect_ratio"),
    ({"extra": "not allowed"}, "规划字段"),
])
def test_required_field_types_and_mode_contract(changes, match):
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan(**changes))))
    with pytest.raises(RetryPlanError, match=match):
        _run(plugin)
    plugin._call_text_llm.assert_awaited_once()


@pytest.mark.parametrize("roles,match", [
    ([{"image_index": 1, "role": "主体"}], "必须包含"),
    ([{"image_index": 1, "role": "", "instruction": "使用身份"}], "不能为空"),
    ([_plan()["reference_roles"][0]] * 2, "序号重复"),
])
def test_reference_roles_are_complete_and_nonduplicated(roles, match):
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan(reference_roles=roles))))
    with pytest.raises(RetryPlanError, match=match):
        _run(plugin)


@pytest.mark.parametrize("ref", [_ref(b""), _ref(None), _ref("not bytes"), object()])
def test_invalid_refs_reject_before_model_call_without_reindexing(ref):
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan())))
    with pytest.raises(RetryPlanError, match="图片数据"):
        _run(plugin, refs=[ref])
    plugin._call_text_llm.assert_not_awaited()


def test_bare_retry_without_source_is_rejected_before_model_call():
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan())))
    with pytest.raises(RetryPlanError, match="没有可用的原始画面"):
        _run(plugin, base_prompt="", feedback="请再来一张", refs=[])
    plugin._call_text_llm.assert_not_awaited()


def test_nontrivial_feedback_without_source_is_left_to_the_model():
    expected = _plan(generation_mode="text2img", reference_roles=[])
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected)))
    assert _run(plugin, base_prompt="", feedback="把画面改成夜景", refs=[]) == expected
    plugin._call_text_llm.assert_awaited_once()


def test_bare_retry_with_external_reference_is_allowed_and_left_to_the_model():
    expected = _plan()
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected)))
    assert _run(plugin, base_prompt="", feedback="再来一张", refs=[_ref(b"external")]) == expected
    plugin._call_text_llm.assert_awaited_once()


def test_reference_count_over_limit_is_rejected_without_silent_truncation():
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan())))
    refs = [_ref(str(index).encode()) for index in range(MAX_RETRY_PLAN_IMAGES + 1)]
    with pytest.raises(RetryPlanError, match="未静默截断"):
        _run(plugin, refs=refs)
    plugin._call_text_llm.assert_not_awaited()


def test_input_length_over_limit_is_rejected_without_silent_truncation():
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(_plan())))
    with pytest.raises(RetryPlanError, match="输入过长"):
        _run(plugin, base_prompt="x" * MAX_RETRY_PLAN_INPUT_CHARS)
    plugin._call_text_llm.assert_not_awaited()


def test_output_length_over_limit_is_rejected_after_one_model_call():
    response = json.dumps(_plan(prompt="x" * MAX_RETRY_PLAN_OUTPUT_CHARS))
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=response))
    with pytest.raises(RetryPlanError, match="输出过长"):
        _run(plugin)
    plugin._call_text_llm.assert_awaited_once()


@pytest.mark.parametrize("marker", [
    "[CQ:at,qq=1234]", "[At:1234]", "<@1234>", "<at:1234>",
    '<qqbot-at-user id="1234" />', "@1234",
])
def test_protocol_mentions_are_rejected_but_explicit_picture_text_is_preserved(marker):
    prompt = f"银发人物站在窗边 {marker}" if marker == "@1234" else (
        f"画面中的标牌逐字写着 Hello @world {marker}"
    )
    expected = _plan(prompt=prompt)
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected, ensure_ascii=False)))
    with pytest.raises(RetryPlanError, match="mention 协议标记"):
        _run(plugin)
    plugin._call_text_llm.assert_awaited_once()


def test_explicit_picture_text_at_sign_is_not_deleted():
    expected = _plan(prompt="画面标牌逐字写着 Hello @world")
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected, ensure_ascii=False)))
    result = _run(plugin)
    assert result == expected
    assert "Hello @world" in result["prompt"]


def test_explicit_picture_text_with_numeric_at_sign_is_not_rejected():
    expected = _plan(prompt="画面标牌逐字写着 @1234")
    plugin = SimpleNamespace(_call_text_llm=AsyncMock(return_value=json.dumps(expected, ensure_ascii=False)))
    result = _run(plugin)
    assert result["prompt"] == "画面标牌逐字写着 @1234"


def test_retry_plan_and_identity_roles_survive_generation_record_compaction():
    from astrbot_plugin_selfie_image.core.utils import compact_generation_record, redact_generation_record

    plan = _plan(prompt="蓝色外套，自然比例")
    roles = plan["reference_roles"]
    identity = {
        "identity_targets": [{"user_id": "100", "image_index": 2,
                              "role": "主体身份", "instruction": "只保持身份"}],
        "reference_roles": roles,
    }
    record = compact_generation_record(redact_generation_record({
        "request_data": {
            "retry_plan": plan,
            "reference_roles": roles,
            "identity_context": identity,
            "effective_prompt": "蓝色外套，自然比例\n参考图2（主体身份）：只保持身份",
        },
    }))

    request = record["request_data"]
    assert request["retry_plan"] == plan
    assert request["reference_roles"] == roles
    assert request["identity_context"] == identity
    assert request["effective_prompt"].startswith("蓝色外套")
