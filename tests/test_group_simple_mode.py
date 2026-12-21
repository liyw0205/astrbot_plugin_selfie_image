"""Per-group concise replies preserve acknowledgements, failures and records."""

import asyncio
import shutil
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot_plugin_selfie_image import main
from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.core.providers import ImageReference
from astrbot_plugin_selfie_image.features.access_policy import simple_mode_enabled_for_event
from astrbot_plugin_selfie_image.features.persona import PersonaManager
from astrbot_plugin_selfie_image.features.reference_media import ImageDeliveryOutcome
from astrbot_plugin_selfie_image.nai.artist_presets import NaiArtistPresetManager
from astrbot_plugin_selfie_image.prompts.preset import ImagePresetManager
from astrbot_plugin_selfie_image.webui.web import FlaskWebServer


class ImageMessage:
    def __init__(self, images):
        self.images = images
        self.text = ""

    def message(self, text):
        self.text += text
        return self


class Event:
    def __init__(self, group_id="100", message="", send_error=None):
        self.group_id = group_id
        self.user_id = "ordinary"
        self.message_str = message
        self.unified_msg_origin = f"qq:GroupMessage:{group_id}" if group_id else "qq:FriendMessage:ordinary"
        self.sent = []
        self.send_error = send_error

    def plain_result(self, text):
        assert text, "Do not send empty progress messages"
        return text

    def chain_result(self, images):
        return ImageMessage(images)

    async def send(self, message):
        if isinstance(message, ImageMessage) and self.send_error:
            raise self.send_error
        self.sent.append(message)
        return {"message_id": str(len(self.sent))}


def configured_plugin(simple=True):
    plugin = object.__new__(main.SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({
        "image": {"show_generation_info": True, "show_model_info": True, "batch_on_failure": "skip"},
        "group_chat_configs": {"100": {"simple_mode": simple}},
    })
    return plugin


@pytest.mark.parametrize("choice,expected", [(True, True), (False, False), (None, False), ("true", True)])
@pytest.mark.parametrize("group_id", ["100", "200", ""])
def test_simple_mode_is_opt_in_and_isolated_by_group(choice, expected, group_id):
    config = AICatConfig.from_dict({"group_chat_configs": {"100": {"simple_mode": choice}}})
    assert simple_mode_enabled_for_event(config, Event(group_id)) is (expected and group_id == "100")
    assert simple_mode_enabled_for_event(config) is False
    assert simple_mode_enabled_for_event(None, Event(group_id)) is False


def test_simple_mode_uses_existing_group_session_id_resolution():
    event = SimpleNamespace(get_session_id=lambda: "qq:GroupMessage:100")
    assert simple_mode_enabled_for_event(configured_plugin().config, event)


def test_simple_mode_round_trip_through_web_and_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "get_astrbot_data_path", lambda: str(tmp_path))
    native = {"web": {"enable": False, "token": ""}}
    plugin = main.SelfieImagePlugin(SimpleNamespace(), native)
    client = FlaskWebServer(plugin)._create_app().test_client()
    response = client.post("/api/qq-groups/config", json={"groups": [
        {"group_id": "100", "config": {"simple_mode": "true", "enable_prompt_audit": False}},
        {"group_id": "200", "config": {"simple_mode": False}},
        {"group_id": "300", "config": {}},
        {"group_id": "400", "config": {"simple_mode": None}},
    ]})
    assert response.status_code == 200
    saved = response.get_json()["data"]["group_chat_configs"]
    assert saved["100"]["simple_mode"] is True
    assert saved["100"]["enable_prompt_audit"] is False
    assert saved["200"]["simple_mode"] is False
    assert "simple_mode" not in saved["300"]
    assert "simple_mode" not in saved["400"]
    reloaded = main.SelfieImagePlugin(SimpleNamespace(), native)
    reloaded.context = SimpleNamespace()
    assert reloaded.config.group_chat_configs == saved
    rows = asyncio.run(reloaded.list_qq_groups_for_web())["groups"]
    assert {row["group_id"]: row["config"] for row in rows} == saved


def prepare_delivery(plugin):
    record = {"id": "record-1", "task_id": "task", "image_code": "ABC123"}
    plugin._wait_for_image_record = AsyncMock()
    plugin._prompt_record_for_file = Mock(return_value=record)
    plugin._generated_image_component = AsyncMock(side_effect=lambda path, *_a, **_kw: path)
    plugin._persist_image_deliveries = AsyncMock()
    plugin._send_failures = {}
    plugin._send_failures_lock = threading.RLock()
    plugin._session_key = lambda event: event.unified_msg_origin
    plugin._cache_relative_path = lambda path: Path(path).name
    return record


@pytest.mark.parametrize("simple,group_id,show_code", [(True, "100", False), (False, "100", True), (True, "200", True), (True, "", True)])
def test_image_only_delivery_still_persists_receipts_and_image_codes(simple, group_id, show_code):
    plugin = configured_plugin(simple)
    record = prepare_delivery(plugin)
    event = Event(group_id)
    outcome = asyncio.run(plugin._send_generated_images(event, ["generated.png"]))
    assert int(outcome) == 1
    assert event.sent[0].images == ["generated.png"]
    assert event.sent[0].text == ("\n生图编号：ABC123" if show_code else "")
    assert record["image_code"] == "ABC123"
    rows = plugin._persist_image_deliveries.call_args.args[1]
    assert rows == [(record, "generated.png", {"message_id": "1"}, True, "")]


@pytest.mark.parametrize("simple", [True, False])
@pytest.mark.parametrize("failure", ["", "审核不通过", "cooldown", "send", "unknown"])
def test_full_batch_delivery_hides_metadata_and_keeps_failure_state(simple, failure):
    async def run():
        plugin = configured_plugin(simple)
        prepare_delivery(plugin)
        plugin._image_scheduler = object()
        plugin._web_task_lock = threading.RLock()
        plugin._web_tasks = {"task": {"requested_count": 3}}
        plugin._image_inflight_limit = lambda: 1
        plugin._task_cancel_requested = lambda _id: False
        plugin._set_web_image_task = Mock()
        plugin._set_task_notification_status = Mock()
        plugin._wait_for_record_commits = AsyncMock()
        plugin._record_generated_images_async = AsyncMock()
        plugin._update_generation_records_delivery = Mock()
        plugin._update_generation_records_delivery_timing = Mock()
        plugin._friendly_user_error_message = lambda error, fallback: error or fallback
        error = RuntimeError("permission denied") if failure == "send" else TimeoutError("timed out") if failure == "unknown" else None
        event = Event(send_error=error)

        async def run_one(index):
            if index == 1 and failure in {"审核不通过", "cooldown"}:
                return {"success": False, "error": failure, "all_targets_cooling_down": failure == "cooldown"}
            return {
                "success": True, "files": [f"generated-{index}.png"],
                "used_model": "relay/gpt-image-2", "elapsed_seconds": 1.2,
                "attempts": [{"model": "gpt-image-2", "success": True}],
            }

        result = await plugin._run_counted_generation_shots(
            task_id="task", event=event, total=3, fail_label="生图失败", run_one=run_one, log_prefix="test",
        )
        images = [message for message in event.sent if isinstance(message, ImageMessage)]
        texts = [message for message in event.sent if isinstance(message, str)]
        assert result["used_model"] == "relay/gpt-image-2"
        assert result["attempts"]
        assert len(result["files"]) == (1 if failure == "cooldown" else 2 if failure == "审核不通过" else 3)
        assert plugin._record_generated_images_async.await_count == len(result["files"])
        if simple:
            assert all(message.text == "" for message in images)
            expected = {
                "": [], "审核不通过": ["审核不通过"],
                "cooldown": ["所有可用出图渠道均已进入冷却。"],
                "send": ["图片发送失败。"] * 3, "unknown": ["图片投递结果未知。"] * 3,
            }
            assert texts == expected[failure]
        else:
            assert texts
            assert all("生图编号：ABC123" in message.text for message in images)
        if failure in {"send", "unknown"}:
            assert not images
            assert result["delivery_failed_count" if failure == "send" else "delivery_unknown_count"] == 3
            assert len(plugin._send_failures.get(event.unified_msg_origin, [])) == (3 if failure == "send" else 0)
        elif failure == "审核不通过":
            assert result["succeeded_count"] == 2
            assert result["failed_count"] == 1
        elif failure == "cooldown":
            assert result["batch_unstarted"] == 1
        else:
            assert result["success"] is True

    asyncio.run(run())


def test_simple_mode_keeps_contextual_progress_and_hides_success_metadata():
    plugin = configured_plugin()
    plugin._format_context_for_llm_async = AsyncMock(return_value="最近上下文")
    plugin._call_text_llm = AsyncMock(return_value="等我一下，我整理一下画面。")
    plugin._progress_text_allowed = Mock(return_value=True)
    event = Event()
    progress = asyncio.run(plugin._build_contextual_progress_text(event, "image", "portrait", 3))
    assert progress == "等我一下，我整理一下画面。"
    asyncio.run(plugin._send_progress_text(event, progress))
    assert plugin._build_success_text(2.5, 3, "relay/gpt-image-2", event) == ""
    assert event.sent == [progress]
    plugin._progress_text_allowed.assert_called_once_with(event)
    plugin._call_text_llm.assert_awaited_once()
    assert plugin._call_text_llm.await_args.kwargs["use_persona"] is True
    assert "不要再输出任何文字" in plugin._tool_success("image", 3, event)
    assert "自然收尾" in plugin._tool_success("image", 3, Event("200"))


@pytest.mark.parametrize("simple", [True, False])
def test_progress_still_respects_throttling_and_skips_empty_messages(simple):
    plugin = configured_plugin(simple)
    plugin._progress_text_allowed = Mock(return_value=False)
    event = Event()
    asyncio.run(plugin._send_progress_text(event, ""))
    plugin._progress_text_allowed.assert_not_called()
    asyncio.run(plugin._send_progress_text(event, "等我一下。"))
    plugin._progress_text_allowed.assert_called_once_with(event)
    assert event.sent == []


@pytest.mark.parametrize("simple", [True, False])
@pytest.mark.parametrize("command,label", [
    ("cmd_draw", "画"), ("cmd_raw_text_to_image", "文生图"), ("cmd_raw_image_to_image", "图生图"),
    ("cmd_selfie", "自拍"), ("cmd_look_you", "看看你"), ("cmd_look_cos", "看看COS"),
    ("cmd_look_legs", "看看腿"), ("cmd_group_selfie", "合影"), ("cmd_nai", "nai"), ("cmd_nai5", "nai5"),
])
def test_generation_commands_keep_progress_and_simplify_extra_hints(tmp_path, simple, command, label):
    plugin = configured_plugin(simple)
    plugin.config = AICatConfig.from_dict({
        "group_chat_configs": plugin.config.group_chat_configs,
        "image_channels": [{"name": "relay", "provider_type": "openai", "api_key": "test", "base_url": "https://relay.test/v1", "enabled_models": ["nai5"]}],
    })
    plugin.data_dir = str(tmp_path)
    plugin.persona = PersonaManager(tmp_path)
    plugin.presets = ImagePresetManager(tmp_path)
    plugin.nai_artist_presets = NaiArtistPresetManager(str(tmp_path))
    plugin._session_model_lock = threading.RLock()
    plugin._is_whitelisted = lambda _event: True
    plugin._quota_error_message = lambda *_a: ""
    plugin._rate_limit_error_message = lambda *_a: ""
    refs = [ImageReference(data=b"ref", mime_type="image/png")] if command == "cmd_raw_image_to_image" else []
    plugin._event_reference_images = AsyncMock(return_value=refs)
    plugin._event_reference_images_with_stats = AsyncMock(return_value=(refs, len(refs), 0))
    plugin._persona_identity_reference = lambda **_kw: ImageReference(data=b"identity", mime_type="image/png")
    plugin._build_contextual_progress_text = AsyncMock(return_value="正在生成")
    plugin._record_bot_text_context = Mock()
    plugin._image_batch_queue_expected = lambda *_a: True
    plugin.start_command_image_task = Mock(return_value={"task_id": "task"})
    event = Event(message=f"/{label} 微笑 --ar 3:4 --res 2K")

    async def run():
        return [message async for message in getattr(plugin, command)(event)]

    messages = asyncio.run(run())
    plugin.start_command_image_task.assert_called_once()
    assert event.call_llm is True
    assert messages
    if simple:
        assert messages == ["正在生成"]
    summary = plugin.start_command_image_task.call_args.kwargs["summary"]
    expected_resolution = plugin.config.image_nai_size if command in {"cmd_nai", "cmd_nai5"} else "2K"
    assert summary["resolution"] == expected_resolution


@pytest.mark.parametrize("retry,expected", [
    ({"sent": 2, "remaining": 0}, []),
    ({"sent": 1, "remaining": 1}, ["图片重发失败。"]),
    ({"sent": 0, "remaining": 0, "unknown": 1}, ["图片投递结果未知。"]),
    ({"sent": 0, "remaining": 0}, ["没有可重发的图片。"]),
])
def test_redelivery_suppresses_success_counts_and_keeps_partial_failure(retry, expected):
    plugin = configured_plugin()
    plugin._permission_denied_message = lambda _event: ""
    plugin.retry_failed_images = AsyncMock(return_value=retry)

    async def run():
        return [message async for message in plugin.cmd_image_retry_failed(Event())]

    assert asyncio.run(run()) == expected


@pytest.mark.parametrize("outcome,expected", [
    (ImageDeliveryOutcome(1), []), (ImageDeliveryOutcome(0, failed=1), ["图片发送失败。"]),
    (ImageDeliveryOutcome(0, unknown=1), ["图片投递结果未知。"]),
])
def test_record_reuse_hides_task_submission_but_preserves_delivery_failure(outcome, expected):
    plugin = configured_plugin()
    plugin._permission_denied_message = lambda _event: ""
    plugin._session_key = lambda _event: "qq:GroupMessage:100"
    plugin.start_record_reuse_task = Mock(return_value={"task_id": "reuse-task"})
    plugin.get_record_for_web = Mock(return_value={"id": "record-id"})
    plugin._prompt_record_allowed = Mock(return_value=True)
    plugin._await_command_image_task = AsyncMock(return_value={"success": True, "files": ["generated.png"]})
    plugin._send_generated_images = AsyncMock(return_value=outcome)

    async def run():
        return [message async for message in plugin.cmd_record_reuse(Event(message="/记录复用 record-id"))]

    assert asyncio.run(run()) == expected
    plugin._send_generated_images.assert_awaited_once()


def test_frontend_simple_mode_position_persistence_and_independent_group_choices():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is unavailable")
    source = (Path(__file__).resolve().parents[1] / "pages/dashboard/source/configuration.js").read_text(encoding="utf-8")
    source = source[:source.index("    async function loadConfig(")]
    script = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const body = {innerHTML: ''};
const context = vm.createContext({
  QQ_GROUP_MODAL: {index: 0, field: 'chat_type'},
  QQ_GROUP_ROWS: [{group_id: '100', config: {}}, {group_id: '200', config: {simple_mode: true}}],
  QQ_GROUP_CHAT_TYPES: [['none', '无', '']],
  CONFIG: {image: {enable_prompt_audit: true}},
  $: id => id === 'groupConfigModalBody' ? body : {checked: false},
  escapeHtml: String, textList: () => [],
  CONFIG_MUTATION_SEQ: 0, CONFIG_REVISION: 0, CONFIG_SERVER_SNAPSHOT: {},
  rememberConfigServerSnapshot: () => {}, showToast: () => {},
});
vm.runInContext(process.argv[2], context);
vm.runInContext(`
  renderGroupConfigModalOptions();
  globalThis.defaultMarkup = $('groupConfigModalBody').innerHTML;
  setGroupSimpleModeEnabled(0, true);
  renderGroupConfigModalOptions();
  globalThis.checkedMarkup = $('groupConfigModalBody').innerHTML;
  setGroupSimpleModeEnabled(1, false);
  updateGlobalUsableGateUi = () => {};
  enqueueConfigWrite = task => task();
  api = async (_path, options) => { globalThis.saved = JSON.parse(options.body); return {data: {}}; };
`, context);
assert.ok(context.defaultMarkup.indexOf('data-group-simple-mode') > context.defaultMarkup.indexOf('data-group-audit="enable_output_audit"'));
assert.doesNotMatch(context.defaultMarkup, /data-group-simple-mode[^>]*checked /);
assert.match(context.checkedMarkup, /data-group-simple-mode[^>]*checked /);
context.saveQQGroups().then(ok => {
  assert.equal(ok, true);
  assert.equal(context.saved.groups[0].config.simple_mode, true);
  assert.equal(context.saved.groups[1].config.simple_mode, false);
  context.QQ_GROUP_ROWS = context.saved.groups;
  context.renderGroupConfigModalOptions();
  assert.match(body.innerHTML, /data-group-simple-mode[^>]*checked /);
}).catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run([node, "-", source], input=script, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
