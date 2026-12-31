"""Automatic generation must preserve the user's subject and image roles."""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.main import SelfieImagePlugin
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
from astrbot_plugin_selfie_image.prompts.command_parser import extract_output_format
from astrbot_plugin_selfie_image.generation.auto_image_router import (
    AutoImageRouter, IMAGE_TOOL_ROUTING_RULES, local_image_route, routing_request,
)
from astrbot_plugin_selfie_image.features.reference_collector import CollectedReferences


class Image:
    def __init__(self, url):
        self.url = url


def make_event(text, *, images=()):
    return SimpleNamespace(
        message_str=text,
        message_obj=SimpleNamespace(message=[], quote=SimpleNamespace(
            message=[Image(url) for url in images],
        )),
        get_sender_id=lambda: "12345678",
        unified_msg_origin="test:group:1",
        plain_result=lambda value: value,
    )


def make_plugin(tmp_path):
    plugin = object.__new__(SelfieImagePlugin)
    plugin.context = SimpleNamespace()
    plugin.config = AICatConfig.from_dict({})
    plugin._llm_generation_lock = threading.RLock()
    plugin.persona = PersonaManager(tmp_path)
    plugin.presets = ImagePresetManager(tmp_path)
    plugin._quota_error_message = lambda *_a: ""
    plugin._rate_limit_error_message = lambda *_a: ""
    plugin._call_text_llm = AsyncMock(return_value="")
    plugin._build_contextual_progress_text = AsyncMock(return_value="progress")
    plugin._send_progress_text = AsyncMock()
    plugin._event_reference_images = AsyncMock(return_value=[])
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))
    plugin._collect_event_references = AsyncMock(return_value=CollectedReferences())
    plugin._run_llm_selfie_flow = AsyncMock(return_value="selfie")
    plugin._background_draw_batches = AsyncMock(return_value={"success": True, "files": ["image.png"]})
    plugin._await_command_image_task = AsyncMock(return_value={"success": True, "files": ["image.png"]})
    plugin._remember_llm_generation_result = lambda *_a: None
    plugin._ensure_daily_selfie_schedule = AsyncMock()
    plugin._image_batch_queue_expected = lambda *_a: False
    plugin.captured = {}
    plugin.start_command_image_task = lambda *_a, **kw: plugin.captured.update(kw) or {"task_id": "task", "status": "running"}
    return plugin


def test_wrong_selfie_tool_uses_original_user_avatar_and_meme(tmp_path):
    plugin = make_plugin(tmp_path)
    template = "https://cdn.example/meme.png"
    avatar = "https://q4.qlogo.cn/headimg_dl?dst_uin=12345678&spec=640"
    refs = [ImageReference(b"meme", source_url=template), ImageReference(b"user", source_url=avatar)]
    plugin._collect_event_references.return_value = CollectedReferences(quote=[refs[0]], extra=[refs[1]], source_count=2)
    event = make_event("@心酱 画一个我的版本", images=[template])

    asyncio.run(plugin.tool_generate_selfie(
        event, "专属版本形象照，柔和自然的笑容，温暖舒适的光影",
    ))

    plugin._run_llm_selfie_flow.assert_not_called()
    assert plugin.captured["source"] == "llm-generate-image"
    assert plugin.captured["reference_images"][0].data == b"user"
    assert plugin.captured["reference_images"][1].data == b"meme"
    assert "画一个我的版本" in plugin.captured["summary"]["original_prompt"]
    assert "表情" in plugin.captured["summary"]["original_prompt"]
    assert plugin._last_llm_generation(event)["kind"] == "image"


def test_generate_selfie_alias_uses_plain_image_request(tmp_path):
    plugin = make_plugin(tmp_path)
    event = make_event("看看你的自拍")

    asyncio.run(plugin.tool_generate_selfie(
        event,
        prompt="卧室镜前，自然微笑",
    ))

    plugin._run_llm_selfie_flow.assert_not_called()
    assert plugin.captured["source"] == "llm-generate-image"
    assert "卧室镜前" in plugin.captured["summary"]["original_prompt"]


def test_generate_image_accepts_action_alias(tmp_path):
    plugin = make_plugin(tmp_path)
    event = make_event("帮我画一个白猫版本")

    asyncio.run(plugin.tool_generate_image(event, action="白猫坐在窗边"))

    plugin._run_llm_selfie_flow.assert_not_called()
    assert "白猫坐在窗边" in plugin.captured["summary"]["original_prompt"]


def test_explicit_nai_model_keeps_llm_nai_target_chain(tmp_path):
    plugin = make_plugin(tmp_path)
    nai = SimpleNamespace(
        channel_name="native", provider_type="novelai", model="nai-diffusion-5-full",
        label="native/nai-diffusion-5-full",
    )
    plugin._resolve_generation_targets = lambda _event=None: [nai]
    plugin._resolve_llm_generation_targets = lambda _event=None, targets=None, model_request="": (
        SelfieImagePlugin._resolve_llm_generation_targets.__get__(
            plugin, SelfieImagePlugin,
        )(_event, targets, model_request)
    )
    plugin._is_whitelisted = lambda _event: True

    assert plugin._resolve_llm_generation_targets(targets=[nai], model_request="nai5") == [nai]

def test_your_version_uses_plain_image_with_ai_persona_flag(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._persona_identity_reference = lambda **_kw: ImageReference(b"ai-persona")
    plugin._event_reference_images_with_stats.return_value = (
        [ImageReference(b"meme", source_url="https://cdn.example/meme.png")], 1, 0,
    )
    plugin._call_text_llm.return_value = json.dumps({
        "prompt": "画一个心酱的版本，Q版表情包构图和文字按引用参考图复刻",
        "identity_targets": [],
        "reference_roles": [
            {"image_index": 1, "role": "模板", "instruction": "按引用参考图复刻构图与文字"},
            {"image_index": 2, "role": "AI 形象参考", "instruction": "只用于 AI 主体的脸型和可见身份特征，不是模板"},
        ],
    })
    event = make_event("画一个你的版本", images=["https://cdn.example/meme.png"])
    action = "画一个心酱的版本，Q版表情包构图和文字按引用参考图复刻"

    asyncio.run(plugin.tool_generate_image(event, action, aspect_ratio="1:1"))

    plugin._run_llm_selfie_flow.assert_not_called()
    summary = plugin.captured["summary"]
    assert summary["generation_mode"] == "img2img"
    assert summary["use_ai_persona"] is True
    assert summary["ai_persona_image_index"] == 2
    assert [ref.data for ref in plugin.captured["reference_images"]] == [b"meme", b"ai-persona"]


def test_llm_can_route_ambiguous_your_version_with_reference_to_img2img(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = (
        '{"mode":"img2img","use_sender_avatar":false,"use_context_identity":false}'
    )
    event = make_event("画一个你的版本", images=["https://cdn.example/character.png"])

    route = asyncio.run(AutoImageRouter(plugin).resolve(event, "画一个你的版本"))

    assert route.mode == "img2img"
    assert route.source == "llm"


def test_generate_image_fallback_does_not_turn_ambiguous_your_version_into_selfie(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.side_effect = TimeoutError()
    plugin._event_reference_images_with_stats.return_value = (
        [ImageReference(b"character", source_url="character-url")], 1, 0,
    )
    event = make_event("画一个你的版本", images=["https://cdn.example/character.png"])

    asyncio.run(plugin.tool_generate_image(
        event, "A cute chibi version of the character from the reference.",
    ))

    plugin._run_llm_selfie_flow.assert_not_called()
    assert plugin.captured["source"] == "llm-generate-image"
    assert plugin.captured["summary"]["generation_mode"] == "img2img"


def test_draw_explicitly_collects_sender_avatar_without_persona(tmp_path):
    plugin = make_plugin(tmp_path)
    avatar = "https://q4.qlogo.cn/headimg_dl?dst_uin=12345678&spec=640"
    plugin._collect_event_references.return_value = CollectedReferences(extra=[ImageReference(b"user", source_url=avatar)], source_count=1)
    event = make_event("/画 用我的头像来图生图 --res 4k -c 10")

    asyncio.run(_consume(plugin.cmd_draw(event)))

    options = plugin._collect_event_references.call_args.kwargs
    assert avatar in options.get("extra_sources", [])
    assert options["include_persona"] is False
    assert options["allow_sender_avatar"] is True
    assert plugin.captured["summary"]["requested_count"] == 10
    assert plugin.captured["summary"]["resolution"] == "4K"


async def _consume(generator):
    return [value async for value in generator]


@pytest.mark.parametrize("option,expected", [("原比例", "原比例"), ("原比例 --ar 4:5", "4:5")])
def test_llm_paraphrase_keeps_users_canvas_option(tmp_path, option, expected):
    plugin = make_plugin(tmp_path)
    plugin._event_reference_images_with_stats.return_value = ([ImageReference(b"ref")], 1, 0)
    event = make_event(f"把图改成水彩 {option}", images=["https://cdn.example/image.png"])
    asyncio.run(plugin.tool_generate_image(event, "水彩画 1:1", aspect_ratio="1:1"))
    assert plugin.captured["summary"]["aspect_ratio"] == expected


@pytest.mark.parametrize("entry", ["tool_generate_image", "tool_generate_selfie"])
@pytest.mark.parametrize("selfie", [False, True])
@pytest.mark.parametrize("option,expected", [("256帧gif", "gif"), ("256帧gif --format png", "png"), ("GIF 动图", "gif")])
def test_llm_paraphrase_keeps_user_frame_hint_and_format(tmp_path, entry, selfie, option, expected):
    plugin = make_plugin(tmp_path)
    request = ("你的自拍，挥手，" if selfie else "生成从1到256的动画，") + option
    event = make_event(request)

    async def run():
        format = "gif" if option == "GIF 动图" else "webp"
        await getattr(plugin, entry)(event, f"a short animation --format {format}")
        await plugin.captured["runner"]("task")

    asyncio.run(run())
    call = plugin._background_draw_batches.call_args
    prompt, count = call.args[2], call.args[7]
    assert plugin.captured["summary"]["requested_count"] == 1
    assert count == 1
    assert call.kwargs["original_prompt"] == request
    if "256帧gif" in option:
        assert "256帧gif" in prompt
    assert extract_output_format(prompt)[1] == expected
    remembered = plugin._last_llm_generation(event)["params"]
    assert extract_output_format(remembered.get("prompt", remembered.get("action")))[1] == expected


@pytest.mark.parametrize("text,has_refs,mode,avatar", [
    ("用我的头像来图生图", False, "img2img", True),
    ("画一个我的版本", True, "img2img", True),
    ("我的同款表情包", True, "img2img", True),
    ("我的自拍", True, "img2img", False),
    ("我的形象照", False, "text2img", False),
    ("两个女孩合影", False, "text2img", False),
    ("帮我画一个女孩自拍", False, "text2img", False),
    ("你能帮我画一个女孩COS吗", True, "img2img", False),
    ("我和朋友合影", True, "img2img", False),
    ("画一张合影", False, "text2img", False),
    ("用我的头像和你合影", False, "group", True),
    ("形象照，柔和自然的笑容", False, "text2img", False),
    ("合影", True, "group", False),
    ("我和你一起拍张合照", True, "group", False),
    ("自拍 窗边", False, "selfie", False),
    ("画一个你的版本", True, "selfie", False),
    ("你的同款", True, "selfie", False),
    ("给我拍一张你的自拍", False, "selfie", False),
    ("看看COS 修女服", False, "cos", False),
    ("你COS一下这个角色", True, "cos", False),
    ("看看腿 黑丝", False, "legs", False),
    ("看看你 在咖啡馆", False, "look", False),
    ("你穿这套衣服拍张照片", True, "look", False),
    ("一只白猫", False, "text2img", False),
    ("改图 换背景", True, "img2img", False),
    ("纯文生图 不要参考图", True, "text2img", False),
])
def test_local_subject_and_mode_rules(text, has_refs, mode, avatar):
    route, _ = local_image_route(text, has_refs)
    assert (route.mode, route.use_sender_avatar) == (mode, avatar)


@pytest.mark.parametrize("reply", [
    "", "not json", "[]", '{"mode":"unknown","use_sender_avatar":false}',
    '{"mode":"text2img","use_sender_avatar":"false"}',
    '{"mode":"img2img","use_sender_avatar":false}',
])
def test_invalid_or_hallucinated_classifier_result_falls_back(tmp_path, reply):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = reply
    route = asyncio.run(AutoImageRouter(plugin).resolve(make_event("帮我画一只白猫"), "帮我画一只白猫"))
    assert route.mode == "text2img"
    assert route.source == "local"
    plugin._call_text_llm.assert_awaited_once()


def test_llm_semantics_can_route_indirect_request_without_local_keywords(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = '{"mode":"selfie","use_sender_avatar":false,"use_context_identity":false}'

    route = asyncio.run(AutoImageRouter(plugin).resolve(
        make_event("照这个感觉也来一版"), "照这个感觉也来一版",
    ))

    assert route.mode == "selfie"
    assert route.source == "llm"


def test_llm_can_choose_the_sender_avatar_even_for_indirect_first_person(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = '{"mode":"text2img","use_sender_avatar":true,"use_context_identity":false}'

    route = asyncio.run(AutoImageRouter(plugin).resolve(
        make_event("给我也来一版"), "给我也来一版",
    ))

    assert route.mode == "img2img"
    assert route.use_sender_avatar is True
    assert route.source == "llm"


def test_llm_context_identity_flag_is_preserved(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = '{"mode":"text2img","use_sender_avatar":false,"use_context_identity":true}'

    route = asyncio.run(AutoImageRouter(plugin).resolve(
        make_event("照着刚才那个人的感觉来一版"), "照着刚才那个人的感觉来一版",
    ))

    assert route.mode == "text2img"
    assert route.use_context_identity is True
    assert route.source == "llm"


def test_llm_classifier_runs_even_for_locally_protected_sender_wording(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = '{"mode":"img2img","use_sender_avatar":true,"use_context_identity":false}'

    route = asyncio.run(AutoImageRouter(plugin).resolve(
        make_event("画一个我的版本"), "画一个我的版本",
    ))

    plugin._call_text_llm.assert_awaited_once()
    assert route.mode == "img2img"
    assert route.use_sender_avatar is True
    assert route.source == "llm"


@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("unavailable")])
def test_classifier_error_falls_back(tmp_path, error):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.side_effect = error
    route = asyncio.run(AutoImageRouter(plugin).resolve(make_event("一只白猫"), "一只白猫"))
    assert route.mode == "text2img"


def test_classifier_recognizes_indirect_assistant_request(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = '```json\n{"mode":"selfie","use_sender_avatar":false}\n```'
    route = asyncio.run(AutoImageRouter(plugin).resolve(make_event("你也来张一样的"), "你也来张一样的"))
    assert route.mode == "selfie"
    assert route.source == "llm"
    assert plugin._call_text_llm.call_args.kwargs["use_persona"] is False


@pytest.mark.parametrize("mode,has_refs", [
    ("text2img", False),
    ("img2img", True),
])
def test_llm_router_accepts_plain_generation_modes(tmp_path, mode, has_refs):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = json.dumps({
        "mode": mode, "use_sender_avatar": False, "use_context_identity": False,
    })
    event = make_event("按这个意思处理", images=["https://cdn.example/ref.png"] if has_refs else [])

    route = asyncio.run(AutoImageRouter(plugin).resolve(event, "按这个意思处理"))

    assert route.mode == mode
    assert route.source == "llm"


@pytest.mark.parametrize("mode", ["selfie", "group", "look", "legs", "cos"])
def test_llm_router_rejects_command_only_modes(tmp_path, mode):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = json.dumps({
        "mode": mode, "use_sender_avatar": False, "use_context_identity": False,
    })

    route = asyncio.run(AutoImageRouter(plugin).resolve(
        make_event("照这个感觉也来一版"), "照这个感觉也来一版", allow_selfie_modes=False,
    ))

    assert route.mode in {"text2img", "img2img"}


@pytest.mark.parametrize("entry,action,source", [
    ("tool_generate_image", "普通人像", "llm-generate-image"),
    ("tool_generate_selfie", "合影形象照", "llm-generate-image"),
])
def test_plain_user_subject_is_not_overridden_by_tool_action(tmp_path, entry, action, source):
    plugin = make_plugin(tmp_path)
    event = make_event("画两个女孩合影")
    asyncio.run(getattr(plugin, entry)(event, action))
    plugin._run_llm_selfie_flow.assert_not_called()
    assert plugin.captured["source"] == source


@pytest.mark.parametrize("entry", ["tool_generate_image", "tool_generate_selfie"])
@pytest.mark.parametrize("text", [
    "你的自拍", "看看COS 修女服", "看看腿 黑丝", "我和你合影", "看看你",
])
def test_ai_self_requests_use_plain_image_and_persona_not_command_rules(tmp_path, entry, text):
    plugin = make_plugin(tmp_path)
    plugin._persona_identity_reference = lambda **_kw: ImageReference(b"ai-persona")
    asyncio.run(getattr(plugin, entry)(make_event(text), "窗边自然微笑", count=3, resolution="4K"))
    plugin._run_llm_selfie_flow.assert_not_called()
    summary = plugin.captured["summary"]
    assert summary["use_ai_persona"] is True
    assert summary["requested_count"] == 3
    assert summary["resolution"] == "4K"
    assert b"ai-persona" in [ref.data for ref in plugin.captured["reference_images"]]
    assert plugin._last_llm_generation(make_event(text))["kind"] == "image"


@pytest.mark.parametrize("text,source", [
    ("自拍 自然微笑", "command-selfie"),
    ("合影 在咖啡馆", "command-group-selfie"),
    ("看看COS 修女服", "command-look-cos"),
    ("看看腿 黑丝", "command-look-legs"),
    ("看看你 窗边", "command-look-you"),
])
def test_auto_draw_reuses_dedicated_workflow_and_parameters(tmp_path, text, source):
    plugin = make_plugin(tmp_path)
    event = make_event(f"/画 {text} -c 3 --ar 2:3 --res 4k")
    asyncio.run(_consume(plugin.cmd_draw(event)))
    assert plugin.captured["source"] == source
    summary = plugin.captured["summary"]
    assert summary["requested_count"] == 3
    assert summary["aspect_ratio"] == "2:3"
    assert summary["resolution"] == "4K"
    assert "4k" in summary["user_prompt"]


def test_missing_sender_avatar_does_not_generate_using_only_template(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._collect_event_references.return_value = CollectedReferences(quote=[ImageReference(b"meme")], source_count=2, failed_count=1)
    event = make_event("/画 我的版本", images=["https://cdn.example/meme.png"])
    results = asyncio.run(_consume(plugin.cmd_draw(event)))
    assert not plugin.captured
    assert results == ["你的头像读取失败，请附上头像原图后再试。"]


def test_text_only_draw_does_not_collect_any_references(tmp_path):
    plugin = make_plugin(tmp_path)
    event = make_event("/画 纯文生图 一只白猫", images=["https://cdn.example/template.png"])
    asyncio.run(_consume(plugin.cmd_draw(event)))
    plugin._event_reference_images_with_stats.assert_not_called()
    assert plugin.captured["reference_images"] == []


def test_generation_tool_rules_are_injected_once_without_schedule_dependency(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.config.schedule_inject_into_chat = False
    req = SimpleNamespace(system_prompt="base")

    async def run():
        await plugin.inject_image_tool_rules(None, req)
        await plugin.inject_image_tool_rules(None, req)

    asyncio.run(run())
    assert req.system_prompt.startswith("base")
    assert req.system_prompt.count(IMAGE_TOOL_ROUTING_RULES) == 1
    disabled = SimpleNamespace(system_prompt="base")
    plugin.config.image_enable_llm_tool = False
    asyncio.run(plugin.inject_image_tool_rules(None, disabled))
    assert disabled.system_prompt == "base"


@pytest.mark.parametrize("mention", ["@心酱", "[CQ:at,qq=bot-qq]", "<@bot-id>", '<qqbot-at-user id="bot-id" />'])
def test_natural_language_request_wins_over_meme_quote_caption(mention):
    event = make_event(f"{mention} 画一个我的版本", images=["https://cdn.example/meme.png"])
    event.message_obj.quote.message_str = "回应了你的消息：祝你开心"
    assert routing_request(event, "专属版本形象照") == "画一个我的版本"


def test_avatar_and_template_failure_never_silently_drops_template(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._collect_event_references.return_value = CollectedReferences(
        extra=[ImageReference(b"user")], source_count=2, failed_count=1,
    )
    event = make_event("/画 我的版本", images=["https://cdn.example/meme.png"])
    results = asyncio.run(_consume(plugin.cmd_draw(event)))
    assert not plugin.captured
    assert results == ["参考图片无法读取，请重新发送原图后再试。"]


def test_sender_identity_keeps_provenance_when_same_bytes_are_attached(tmp_path):
    plugin = make_plugin(tmp_path)
    identity = ImageReference(b"user", source_url="avatar-url")
    plugin._collect_event_references.return_value = CollectedReferences(
        message=[ImageReference(b"user", source_url="upload-url")], extra=[identity], source_count=2,
    )
    event = make_event("/画 用我的头像来图生图")
    asyncio.run(_consume(plugin.cmd_draw(event)))
    assert plugin.captured["reference_images"] == [identity]


def test_classifier_uses_recent_dialogue_without_overwriting_current_subject(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._format_context_for_llm_async = AsyncMock(return_value="AI：我穿上了你选的白色外套。")
    plugin._call_text_llm.return_value = '{"mode":"look","use_sender_avatar":false}'
    route = asyncio.run(AutoImageRouter(plugin).resolve(make_event("你也来张一样的"), "你也来张一样的"))
    assert route.mode == "look"
    assert "白色外套" in plugin._call_text_llm.call_args.args[1]


@pytest.mark.parametrize("entry", ["cmd_draw", "tool_generate_image", "tool_generate_selfie"])
def test_explicit_user_avatar_and_ai_group_photo_keeps_both_identities(tmp_path, entry):
    plugin = make_plugin(tmp_path)
    user_ref = ImageReference(b"user")
    plugin._collect_event_references.return_value = CollectedReferences(extra=[user_ref], source_count=1)
    event = make_event("/画 用我的头像和你合影")
    if entry == "cmd_draw":
        plugin._persona_identity_reference = lambda **_kw: ImageReference(b"ai")
        asyncio.run(_consume(plugin.cmd_draw(event)))
        assert plugin.captured["source"] == "command-group-selfie"
        assert {ref.data for ref in plugin.captured["reference_images"]} == {b"ai", b"user"}
    else:
        plugin._persona_identity_reference = lambda **_kw: ImageReference(b"ai")
        asyncio.run(getattr(plugin, entry)(event, "自然合影"))
        plugin._run_llm_selfie_flow.assert_not_called()
        assert plugin.captured["summary"]["use_ai_persona"] is True
        assert {ref.data for ref in plugin.captured["reference_images"]} == {b"ai", b"user"}


@pytest.mark.parametrize("entry", ["cmd_draw", "tool_generate_selfie"])
def test_avatar_meme_request_reaches_real_draw_runner_without_selfie_contract(tmp_path, entry):
    plugin = make_plugin(tmp_path)
    plugin._background_draw_batches = SelfieImagePlugin._background_draw_batches.__get__(plugin)
    plugin._prompt_en_needed = lambda *_a, **_kw: False
    plugin._resolve_generation_targets = lambda *_a: []
    plugin._resolve_llm_generation_targets = lambda *_a: []
    plugin._model_request_record_context = lambda *_a: {}
    plugin._run_image_generation = AsyncMock(return_value={"success": True, "files": ["image.png"]})
    refs = [ImageReference(b"user"), ImageReference(b"meme")]
    plugin._collect_event_references.return_value = CollectedReferences(extra=[refs[0]], quote=[refs[1]], source_count=2)
    event = make_event("/画 画一个我的版本 原比例 -c 2", images=["https://cdn.example/meme.png"])

    async def shots(**kwargs):
        results = [
            await kwargs["run_one"](index) for index in range(kwargs["total"])
        ]
        return results[-1]

    plugin._run_counted_generation_shots = shots

    async def run():
        if entry == "cmd_draw":
            await _consume(plugin.cmd_draw(event))
        else:
            await plugin.tool_generate_selfie(event, "专属形象照，镜前自拍，自然微笑", count=2)
        await plugin.captured["runner"]("")

    asyncio.run(run())
    assert plugin._run_image_generation.await_count == 2
    for call in plugin._run_image_generation.call_args_list:
        assert [ref.data for ref in call.args[3]] == [ref.data for ref in refs]
        assert [ref.is_action_template for ref in call.args[3]] == [False, True]
        assert call.args[1] == "原比例"
        assert "画一个我的版本" in call.args[0]
        assert "表情包模板" in call.args[0]
        assert "视线落点" in call.args[0] and "侧脸朝向" in call.args[0]
        assert "自拍" not in call.args[0]
        assert "【shot:" not in call.args[0]
    plugin._ensure_daily_selfie_schedule.assert_not_called()


def test_clear_image_turn_removes_shell_and_python_tools_and_adds_execution_rule(tmp_path):
    from astrbot_plugin_selfie_image.generation.auto_image_router import IMAGE_REQUEST_EXECUTION_RULE

    plugin = make_plugin(tmp_path)
    plugin.config.schedule_inject_into_chat = False
    tools = SimpleNamespace(tools=[
        SimpleNamespace(name="generate_image"),
        SimpleNamespace(name="generate_selfie"),
        SimpleNamespace(name="astrbot_execute_shell"),
        SimpleNamespace(name="astrbot_execute_python"),
        SimpleNamespace(name="web_search"),
        SimpleNamespace(name="send_message_to_user"),
    ])
    req = SimpleNamespace(system_prompt="base", func_tool=tools)

    event = make_event("画一个你的版本")
    event.self_id = "bot-id"
    event.message_obj = SimpleNamespace(
        message=[{"type": "at", "data": {"qq": "bot-id", "name": "心酱"}}],
        quote=SimpleNamespace(message=[]),
    )
    asyncio.run(plugin.inject_image_tool_rules(event, req))

    assert [tool.name for tool in req.func_tool.tools] == [
        "generate_image", "send_message_to_user",
    ]
    assert IMAGE_REQUEST_EXECUTION_RULE in req.system_prompt
    assert "禁止使用 shell、python" in req.system_prompt


def test_reply_without_bot_mention_keeps_all_tools_even_with_image_words(tmp_path):
    from astrbot_plugin_selfie_image.generation.auto_image_router import IMAGE_REQUEST_EXECUTION_RULE

    plugin = make_plugin(tmp_path)
    plugin.config.schedule_inject_into_chat = False
    tools = SimpleNamespace(tools=[
        SimpleNamespace(name="generate_image"),
        SimpleNamespace(name="astrbot_execute_shell"),
    ])
    req = SimpleNamespace(system_prompt="base", func_tool=tools)
    # Quote-replying to someone else's image while talking to another member:
    # no bot mention and no explicit command, so this is an ordinary message.
    event = make_event("你俩合个影")

    asyncio.run(plugin.inject_image_tool_rules(event, req))

    # Ordinary chat for another member hides both image and code tools.
    assert [tool.name for tool in req.func_tool.tools] == []
    assert IMAGE_REQUEST_EXECUTION_RULE not in req.system_prompt


def test_non_image_chat_keeps_existing_tools_and_no_image_execution_rule(tmp_path):
    from astrbot_plugin_selfie_image.generation.auto_image_router import IMAGE_REQUEST_EXECUTION_RULE

    plugin = make_plugin(tmp_path)
    plugin.config.schedule_inject_into_chat = False
    tools = SimpleNamespace(tools=[
        SimpleNamespace(name="generate_image"),
        SimpleNamespace(name="astrbot_execute_shell"),
        SimpleNamespace(name="web_search"),
    ])
    req = SimpleNamespace(system_prompt="base", func_tool=tools)

    asyncio.run(plugin.inject_image_tool_rules(make_event("今天天气怎么样"), req))

    assert [tool.name for tool in req.func_tool.tools] == ["web_search"]
    assert IMAGE_REQUEST_EXECUTION_RULE not in req.system_prompt


@pytest.mark.parametrize("text", [
    "画图功能怎么配置",
    "自拍是什么意思",
    "看看腿是什么梗",
])
def test_plain_questions_get_no_image_or_code_tools(tmp_path, text):
    from astrbot_plugin_selfie_image.generation.auto_image_router import IMAGE_REQUEST_EXECUTION_RULE

    plugin = make_plugin(tmp_path)
    plugin.config.schedule_inject_into_chat = False
    tools = SimpleNamespace(tools=[
        SimpleNamespace(name="generate_image"),
        SimpleNamespace(name="astrbot_execute_shell"),
    ])
    req = SimpleNamespace(system_prompt="base", func_tool=tools)

    asyncio.run(plugin.inject_image_tool_rules(make_event(text), req))

    assert [tool.name for tool in req.func_tool.tools] == []
    assert IMAGE_REQUEST_EXECUTION_RULE not in req.system_prompt


@pytest.mark.parametrize("text", [
    "可以画了",
    "可以画了呀",
    "照着这张画",
    "画一个1009029787他的版本",
    "按这张图改一下",
    "把字幕去掉",
    "开始画吧",
])
def test_natural_image_turns_keep_generate_image_tool(tmp_path, text):
    from astrbot_plugin_selfie_image.generation.auto_image_router import IMAGE_REQUEST_EXECUTION_RULE

    plugin = make_plugin(tmp_path)
    plugin.config.schedule_inject_into_chat = False
    tools = SimpleNamespace(tools=[
        SimpleNamespace(name="generate_image"),
        SimpleNamespace(name="retry_last_generation"),
        SimpleNamespace(name="astrbot_execute_shell"),
    ])
    req = SimpleNamespace(system_prompt="base", func_tool=tools)
    event = make_event(text)
    event.self_id = "bot-id"
    event.message_obj = SimpleNamespace(
        message=[{"type": "at", "data": {"qq": "bot-id", "name": "心酱"}}],
        quote=SimpleNamespace(message=[]),
    )
    asyncio.run(plugin.inject_image_tool_rules(event, req))

    assert "generate_image" in [tool.name for tool in req.func_tool.tools]
    assert IMAGE_REQUEST_EXECUTION_RULE in req.system_prompt


def test_explicit_code_request_keeps_code_tools(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin.config.schedule_inject_into_chat = False
    tools = SimpleNamespace(tools=[
        SimpleNamespace(name="generate_image"),
        SimpleNamespace(name="astrbot_execute_shell"),
    ])
    req = SimpleNamespace(system_prompt="base", func_tool=tools)

    asyncio.run(plugin.inject_image_tool_rules(
        make_event("帮我看看这个插件源码为什么报错"), req,
    ))

    assert [tool.name for tool in req.func_tool.tools] == ["astrbot_execute_shell"]


def test_message_addressed_to_other_member_gets_no_tool_rule(tmp_path):
    from astrbot_plugin_selfie_image.generation.auto_image_router import (
        IMAGE_REQUEST_EXECUTION_RULE, OTHER_MEMBER_MESSAGE_RULE,
    )

    plugin = make_plugin(tmp_path)
    plugin.config.schedule_inject_into_chat = False
    tools = SimpleNamespace(tools=[
        SimpleNamespace(name="generate_image"),
        SimpleNamespace(name="retry_last_generation"),
        SimpleNamespace(name="get_image_task_status"),
        SimpleNamespace(name="get_group_member_list"),
        SimpleNamespace(name="astrbot_execute_shell"),
    ])
    req = SimpleNamespace(system_prompt="base", func_tool=tools)
    event = make_event("你变成玩偶和她合影")
    event.self_id = "bot-id"
    event.message_obj = SimpleNamespace(
        message=[{"type": "at", "data": {"qq": "2824134689", "name": "肥肥"}}],
        quote=SimpleNamespace(message=[]),
    )

    asyncio.run(plugin.inject_image_tool_rules(event, req))

    names = [tool.name for tool in req.func_tool.tools]
    assert "generate_image" not in names and "retry_last_generation" not in names
    assert "get_image_task_status" not in names and "get_group_member_list" not in names
    assert "astrbot_execute_shell" not in names
    assert OTHER_MEMBER_MESSAGE_RULE in req.system_prompt
    assert IMAGE_REQUEST_EXECUTION_RULE not in req.system_prompt
    assert "不要调用群成员列表" in req.system_prompt


def test_router_loads_previous_generated_image_when_following_context(tmp_path):
    from astrbot_plugin_selfie_image.generation.auto_image_router import ImageRoute

    plugin = make_plugin(tmp_path)
    plugin._event_reference_images_with_stats.return_value = ([], 0, 0)
    plugin._load_cache_image_bytes = lambda rel_path: (b"previous-image", "image/png")
    route = ImageRoute(
        "img2img", source="gate", use_previous_image=True,
        previous_image_source="generated_c1307b49e4e0b2.png",
    )

    refs, error = asyncio.run(AutoImageRouter(plugin).references(
        make_event("画一个析哩的版本"), "画一个析哩的版本", route,
    ))

    assert error == ""
    assert [ref.data for ref in refs] == [b"previous-image"]
    assert refs[0].source_url == "generated_c1307b49e4e0b2.png"
    prompt = AutoImageRouter.reference_prompt("画一个析哩的版本", route, refs)
    assert "上述参考图是上下文中的上一次视觉参考" in prompt
    assert "不要机械照搬参考图中的人物身份" in prompt


def test_visual_materials_mark_previous_generation_as_visual_reference(tmp_path):
    from astrbot_plugin_selfie_image.generation.identity_roles import resolve_visual_materials

    plugin = make_plugin(tmp_path)
    refs = [ImageReference(b"previous-image", source_url="generated_c1307b49e4e0b2.png")]
    materials = asyncio.run(resolve_visual_materials(
        plugin, make_event("画一个析哩的版本"), refs,
        previous_source="generated_c1307b49e4e0b2.png",
    ))

    assert materials == [{"image_index": 1, "source": "previous_generation"}]


def test_llm_prepare_uses_previous_generation_as_template_reference(tmp_path):
    from astrbot_plugin_selfie_image.generation.auto_image_router import ImageRoute

    plugin = make_plugin(tmp_path)
    plugin._event_reference_images_with_stats.return_value = ([], 0, 0)
    plugin._load_cache_image_bytes = lambda rel_path: (b"previous-image", "image/png")
    event = make_event("画一个析哩的版本")
    route = ImageRoute(
        "img2img", source="gate", use_previous_image=True,
        previous_image_source="generated_c1307b49e4e0b2.png",
    )

    asyncio.run(plugin._run_llm_image_request(
        event,
        "参考附图1的构图、场景与风格，画一个析哩的版本，主体为析哩。",
        route_override=route,
    ))

    assert plugin.captured["source"] == "llm-generate-image"
    assert [ref.data for ref in plugin.captured["reference_images"]] == [b"previous-image"]
    summary = plugin.captured["summary"]
    assert summary["use_previous_image"] is True
    assert summary["generation_mode"] == "img2img"
    assert "上述参考图是上下文中的上一次视觉参考" in summary["original_prompt"]


def test_plain_route_marks_direct_style_selfie_as_ai_persona():
    from astrbot_plugin_selfie_image.generation.auto_image_router import AutoImageRouter, ImageRoute

    route = AutoImageRouter._plain_route(ImageRoute("img2img"), "按这个风格生成自拍", True)
    assert route.use_ai_persona is True
    assert route.mode == "img2img"

    generic = AutoImageRouter._plain_route(ImageRoute("text2img"), "帮我画一个女孩自拍", False)
    assert generic.use_ai_persona is False


def test_plain_llm_route_marks_style_selfie_with_reference_as_ai_persona(tmp_path):
    plugin = make_plugin(tmp_path)
    plugin._call_text_llm.return_value = json.dumps({
        "mode": "img2img", "use_sender_avatar": False, "use_context_identity": False,
    })
    event = make_event("按这个风格生成自拍", images=["https://cdn.example/style.png"])

    route = asyncio.run(AutoImageRouter(plugin).resolve(
        event, "按这个风格生成自拍", allow_selfie_modes=False,
    ))

    assert route.mode == "img2img"
    assert route.use_ai_persona is True


def test_router_resolves_quoted_forward_before_reference_collection(tmp_path):
    from astrbot_plugin_selfie_image.generation.forward_materials import cached_forward_materials
    from astrbot_plugin_selfie_image.generation.auto_image_router import ImageRoute
    from tests.test_auto_image_routing import make_event, make_plugin

    plugin = make_plugin(tmp_path)
    event = make_event("画这个")
    event.message_obj.quote = {
        "type": "reply",
        "chain": [{"type": "forward", "data": {"id": "fw-1"}}],
    }
    event.bot = SimpleNamespace(call_action=AsyncMock(return_value={
        "status": "ok", "retcode": 0,
        "data": {"messages": [{"type": "node", "data": {"content": [
            {"type": "image", "data": {"url": "https://cdn.example/forward.png"}},
        ]}}]},
    }))
    plugin._event_reference_images_with_stats = AsyncMock(return_value=([], 0, 0))

    refs, error = asyncio.run(AutoImageRouter(plugin).references(
        event, "画这个", ImageRoute("img2img", source="gate"),
    ))

    material = cached_forward_materials(event)
    assert material is not None
    assert material.image_sources == ["https://cdn.example/forward.png"]
    assert refs == []
    assert error == "请附上或引用需要修改的图片。"
    assert event.bot.call_action.await_count == 1


def test_reference_prompt_same_subject_repeat_keeps_identity_not_replaces():
    from astrbot_plugin_selfie_image.generation.auto_image_router import AutoImageRouter, ImageRoute
    from astrbot_plugin_selfie_image.core.providers import ImageReference

    refs = [ImageReference(data=b"img")]
    route = ImageRoute("img2img", use_previous_image=True)
    out = AutoImageRouter.reference_prompt("参考图1，保持同一人物，再来两张", route, refs)
    assert "保持参考图中同一人物的主体身份" in out
    assert "把主体换成当前请求点名的身份" not in out

    other = AutoImageRouter.reference_prompt("参考图1，换个人继续画", route, refs)
    assert "把画面主体换成另一个不同的人物形象" in other


def test_reference_prompt_version_request_still_replaces_subject():
    from astrbot_plugin_selfie_image.generation.auto_image_router import AutoImageRouter, ImageRoute
    from astrbot_plugin_selfie_image.core.providers import ImageReference

    refs = [ImageReference(data=b"img")]
    route = ImageRoute("img2img", use_previous_image=True)
    out = AutoImageRouter.reference_prompt("参考图1，画一个析哩的版本", route, refs)
    assert "把主体换成当前请求点名的身份/角色" in out
    assert "保持参考图中同一人物" not in out
