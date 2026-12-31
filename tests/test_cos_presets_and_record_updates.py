import asyncio
import json
from threading import RLock
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from astrbot_plugin_selfie_image.cos.cos_looks import build_cos_look_action, get_cos_look_by_id
from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.cos.cos_looks import (
    cos_script_owns_staging,
    cos_script_requests_multi_person,
    cos_script_uses_duplicate_forms,
)
from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin
from astrbot_plugin_selfie_image.generation.selfie_batch_workflow import SelfieBatchWorkflow
from astrbot_plugin_selfie_image.generation.selfie_workflow import SelfieWorkflowService
from astrbot_plugin_selfie_image.studio.studio import BUILTIN_PROMPTS, action_prompt_presets, upper_prompt_presets
from astrbot_plugin_selfie_image.webui.controllers import RecordController
from astrbot_plugin_selfie_image.webui.services import WebContractError, filter_record_page


GRAVITY_SCRIPT = (
    "四人被无形重力吸附在倾斜的天花板与侧墙，长发、丝带与轻纱裙摆朝同一方向悬浮，"
    "形成向下俯压的阵列；珠光白蕾丝叠冰蓝透明水感纱的贴身连衣裙，缎面在逆光里泛起细碎高光。"
    "镜头贴地仰拍广角，人物从画面上方压迫性地垂视镜头，空间透视夸张但投影与光影完全真实，超真实梦幻氛围。"
)


class _TextEvent:
    def get_platform_name(self):
        return "aiocqhttp"

    def plain_result(self, text):
        return SimpleNamespace(text=text)
AFTERIMAGE_SCRIPT = (
    "中心人物在半秒内的三个动作瞬间以半透明残像依次展开，像慢门快门拖影，同一具身体在画面里连成扇形包围感；"
    "黑曜石色雾纱贴身连体装泛出湿润光泽。低机位广角，超真实慢门摄影质感。"
)


def test_cos_staging_script_helpers():
    assert cos_script_requests_multi_person(GRAVITY_SCRIPT)
    assert cos_script_owns_staging(GRAVITY_SCRIPT)
    assert not cos_script_requests_multi_person(AFTERIMAGE_SCRIPT)
    assert cos_script_owns_staging(AFTERIMAGE_SCRIPT)
    assert cos_script_uses_duplicate_forms(AFTERIMAGE_SCRIPT)
    # Ordinary short requests and recognized poses never hijack the random pool.
    assert not cos_script_owns_staging("性感一点 蕾丝")
    assert not cos_script_owns_staging("俯拍")
    assert not cos_script_requests_multi_person("一个人的自拍")


def test_cos_staging_script_suppresses_random_scene_and_pose():
    look = get_cos_look_by_id("roxy_cream")
    action = build_cos_look_action(
        AFTERIMAGE_SCRIPT, False, force_id="roxy_cream", camera="third",
        picker=lambda **_: look,
    )
    assert "本次随机场景优先" not in action
    assert "本次随机姿势优先" not in action
    assert "【cos_pose:user】" in action
    assert "【cos_scene:user】" in action
    assert "多重形态" in action
    assert AFTERIMAGE_SCRIPT in action


def test_cos_command_guides_multi_person_scripts_without_generating():
    async def handle(**kwargs):  # pragma: no cover - must never run
        raise AssertionError("multi-person script must not dispatch a COS task")
        yield None

    plugin = SimpleNamespace(
        config=AICatConfig.from_dict({}),
        _extract_command_count=lambda *a, **kw: (GRAVITY_SCRIPT, 3),
        _expand_cos_special_preset_variants=lambda *a: ([], "", "", ""),
        _expand_cos_user_text_with_preset=lambda *a: (GRAVITY_SCRIPT, "", "", ""),
        _build_cos_look_action=lambda *a, **kw: "",
        _natural_fail_fallback=lambda *a: "failed",
        _handle_selfie_command=handle,
    )
    service = SelfieWorkflowService(plugin, lambda *a, **kw: GRAVITY_SCRIPT, lambda *a, **kw: [])

    async def run():
        return [item async for item in service.look_cos(_TextEvent())]

    results = asyncio.run(run())
    assert len(results) == 1
    assert "多人" in results[0].text and "画" in results[0].text


def test_cos_command_keeps_single_subject_staging_script_generating():
    captured = {}

    async def handle(**kwargs):
        captured.update(kwargs)
        if False:
            yield None

    look = get_cos_look_by_id("roxy_cream")
    plugin = SimpleNamespace(
        config=AICatConfig.from_dict({}),
        _extract_command_count=lambda *a, **kw: ("fixture", 1),
        _expand_cos_special_preset_variants=lambda *a: ([], "", "", ""),
        _expand_cos_user_text_with_preset=lambda *a: (AFTERIMAGE_SCRIPT, "", "", ""),
        _build_cos_look_action=lambda *a, **kw: build_cos_look_action(*a, **kw, picker=lambda **_: look),
        _natural_fail_fallback=lambda *a: "failed",
        _handle_selfie_command=handle,
    )
    service = SelfieWorkflowService(plugin, lambda *a, **kw: "fixture", lambda *a, **kw: [])

    async def run():
        return [item async for item in service.look_cos(object())]

    asyncio.run(run())
    assert captured, "single-subject staging script must still dispatch"
    assert "本次随机场景优先" not in captured["fallback"]
    assert "本次随机姿势优先" not in captured["fallback"]


@pytest.mark.parametrize("preset_name,suppressed", [
    ("动作预设", True), (action_prompt_presets()[0]["title"], True),
    ("上身预设", False), (upper_prompt_presets()[0]["title"], False), ("", False),
])
def test_cos_command_only_action_presets_take_over_pose(preset_name, suppressed):
    captured = {}

    async def handle(**kwargs):
        captured.update(kwargs)
        if False:
            yield None

    look = get_cos_look_by_id("roxy_cream")
    plugin = SimpleNamespace(
        _extract_command_count=lambda *a, **kw: ("fixture", 5),
        _expand_cos_special_preset_variants=lambda *a: ([], "", "", ""),
        _expand_cos_user_text_with_preset=lambda *a: ("a wave followed by a turn", "", "", preset_name),
        _build_cos_look_action=lambda *a, **kw: build_cos_look_action(*a, **kw, picker=lambda **_: look),
        _natural_fail_fallback=lambda *a: "failed",
        _handle_selfie_command=handle,
    )
    service = SelfieWorkflowService(plugin, lambda *a, **kw: "fixture", lambda *a, **kw: [])

    async def run():
        return [item async for item in service.look_cos(object())]

    asyncio.run(run())
    assert captured["suppress_cos_pose"] is suppressed
    assert ("【cos_pose:" not in captured["fallback"]) is suppressed
    assert ("本次随机姿势优先" not in captured["fallback"]) is suppressed
    assert "a wave followed by a turn" in captured["fallback"]


@pytest.mark.parametrize("explicit", [False, True])
def test_cos_batch_does_not_inherit_a_random_collage(explicit):
    look = get_cos_look_by_id("roxy_cream")
    preset = next(item for item in BUILTIN_PROMPTS if item["id"] == "multi_view_collage")
    plugin = SimpleNamespace(
        _normalize_count=int,
        _looks_like_group_selfie_intent=lambda _: False,
        _build_cos_look_action=lambda *a, **kw: build_cos_look_action(
            *a, **kw, camera="third", picker=lambda **_: look,
        ),
    )
    workflow = SelfieBatchWorkflow(
        plugin, "task", object(), "【cos:roxy_cream】 【cos_view:multi_view_collage】", [],
        "command-look-cos", 5, "9:16", "1K", "failed",
        rebuild_extra_request=preset["prompt"] if explicit else "",
    )
    workflow._prepare_rebuild()

    def choose(values):
        return False if isinstance(values[0], bool) else values[0]

    with patch("astrbot_plugin_selfie_image.cos.cos_looks.random.choice", side_effect=choose):
        actions = workflow._build_actions()
    assert len(actions) == 5
    assert all("【cos_view:multi_view_collage】" not in action for action in actions)
    assert all((preset["prompt"] in action) is explicit for action in actions)
    assert all(("【cos_staging:preset】" in action) is explicit for action in actions)


def test_record_delta_sends_only_changed_rows_and_preserves_page_order():
    old = [{"id": str(i), "success": True, "source": "fixture"} for i in range(4)]
    _, initial = filter_record_page(old, {"limit": "3"})
    params = {"limit": "3", "known_records": json.dumps(initial["record_revisions"])}
    assert filter_record_page(old, params)[0] == []
    current = [{"id": "new", "success": True, "source": "fixture"}, dict(old[0], delivery_success=True), *old[1:]]
    delta, meta = filter_record_page(current, params)
    assert [row["id"] for row in delta] == ["new", "0"]
    assert meta["page_ids"] == ["new", "0", "1"]
    assert meta["total"] == 5
    assert "2" not in meta["record_revisions"]
    _, deleted = filter_record_page([old[1]], params)
    assert deleted["page_ids"] == ["1"]


def test_record_delta_obeys_filters_and_rejects_invalid_manifests():
    rows = [{"id": "a", "success": True}, {"id": "b", "success": False}]
    page, meta = filter_record_page(rows, {"success": "false", "known_records": "{}"})
    assert page == [rows[1]]
    assert meta["filtered"] == 1
    for manifest in ("[]", "bad", '"value"'):
        with pytest.raises(WebContractError):
            filter_record_page(rows, {"known_records": manifest})


def test_record_summary_defers_heavy_fields_and_keeps_field_redaction():
    store = GenerationStoreMixin()
    store._records_lock = RLock()
    heavy = "large payload " * 100_000
    store._records = [{
        "id": "r", "success": True, "original_prompt": heavy, "final_prompt": "final text",
        "media_sources_file": "fixture.json", "generated_image_paths": ["result.png"],
        "request_data": {"api_key": "private", "aspect_ratio": "9:16", "request_prompt_en": "translated",
                         "prompt_en": {"applied": True, "original_prompt": heavy}},
        "response_data": {"raw_body": heavy, "token": "private"},
    }]

    def sidecar(_):
        raise AssertionError("summary and field reads must not load the media sidecar")

    store._attach_media_sidecar = sidecar
    controller = RecordController(store)
    summary = controller.detail("r", {"view": "summary"}).data
    assert len(json.dumps(summary)) < 3000
    assert summary["generated_image_paths"] == ["result.png"]
    assert summary["request_data"]["aspect_ratio"] == "9:16"
    assert "original_prompt" not in summary
    assert controller.detail("r", {"field": "original_prompt"}).data == {"original_prompt": heavy}
    assert controller.detail("r", {"field": "final_prompt"}).data == {"final_prompt": "final text"}
    assert controller.detail("r", {"field": "request_prompt_en"}).data == {"request_prompt_en": "translated"}
    request = controller.detail("r", {"field": "request_data"}).data
    assert request["request_data"]["api_key"] == "[REDACTED]"
    with pytest.raises(WebContractError):
        controller.detail("r", {"field": "media_sources_file"})
