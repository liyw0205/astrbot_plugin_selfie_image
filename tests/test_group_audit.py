"""Per-group audit choices must survive saving and govern actual model calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from astrbot_plugin_selfie_image import main
from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.webui.web import FlaskWebServer


@pytest.mark.parametrize("kind", ["prompt", "output"])
@pytest.mark.parametrize("global_enabled", [False, True])
@pytest.mark.parametrize("override", [None, False, True])
@pytest.mark.parametrize("group_id", ["100", "200", ""])
def test_audit_calls_respect_group_overrides_and_global_fallback(tmp_path, kind, global_enabled, override, group_id):
    plugin = object.__new__(main.SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({
        "image": {f"enable_{kind}_audit": global_enabled},
        "group_chat_configs": {"100": {f"enable_{kind}_audit": override}},
    })
    plugin._call_auxiliary_model = AsyncMock(return_value='{"allow":false,"percentage":100,"reason":"blocked"}')
    event = SimpleNamespace(group_id=group_id, user_id="ordinary") if group_id else None
    if kind == "prompt":
        result = asyncio.run(plugin._audit_prompt("portrait", event=event))
    else:
        image = tmp_path / "output.png"
        image.write_bytes(b"image")
        result = asyncio.run(plugin._audit_output_images([str(image)], event=event))
    enabled = override if group_id == "100" and override is not None else global_enabled
    assert result[0] is not enabled
    assert plugin._call_auxiliary_model.await_count == int(enabled)


@pytest.mark.parametrize("exemption", ["admin", "user_whitelist", "group_whitelist", "legacy_group_whitelist"])
def test_group_audit_keeps_existing_exemptions(exemption):
    plugin = object.__new__(main.SelfieImagePlugin)
    group = {"enable_prompt_audit": True, "enable_output_audit": True}
    permission = {}
    event = SimpleNamespace(group_id="100", user_id="ordinary")
    if exemption == "admin":
        event.role = "admin"
    elif exemption == "user_whitelist":
        permission["whitelist_users"] = ["ordinary"]
    elif exemption == "group_whitelist":
        group["chat_type"] = "white"
    else:
        permission["whitelist_groups"] = ["100"]
    plugin.config = AICatConfig.from_dict({
        "image": {"enable_prompt_audit": True, "enable_output_audit": True},
        "permission": permission,
        "group_chat_configs": {} if exemption == "legacy_group_whitelist" else {"100": group},
    })
    plugin._call_auxiliary_model = AsyncMock()
    assert asyncio.run(plugin._audit_prompt("portrait", event=event)) == (True, "")
    assert asyncio.run(plugin._audit_output_images(["missing.png"], event=event)) == (True, "")
    plugin._call_auxiliary_model.assert_not_awaited()


def test_disabled_group_model_audit_keeps_blocked_word_policy():
    plugin = object.__new__(main.SelfieImagePlugin)
    plugin.config = AICatConfig.from_dict({
        "image": {"enable_prompt_audit": True, "blocked_words": ["forbidden"]},
        "group_chat_configs": {"100": {"enable_prompt_audit": False}},
    })
    plugin._call_auxiliary_model = AsyncMock()
    result = asyncio.run(plugin._audit_prompt("forbidden", event=SimpleNamespace(group_id="100", user_id="ordinary")))
    assert result[0] is False
    assert "forbidden" in result[1]
    plugin._call_auxiliary_model.assert_not_awaited()


def test_group_audit_round_trip_through_web_and_persisted_configuration(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "get_astrbot_data_path", lambda: str(tmp_path))
    native = {"web": {"enable": False, "token": ""}}
    plugin = main.SelfieImagePlugin(SimpleNamespace(), native)
    client = FlaskWebServer(plugin)._create_app().test_client()
    response = client.post("/api/qq-groups/config", json={"groups": [
        {"group_id": "100", "config": {"enable_prompt_audit": False, "enable_output_audit": "true"}},
        {"group_id": "200", "config": {}},
        {"group_id": "300", "config": {"enable_prompt_audit": None}},
    ]})
    assert response.status_code == 200
    saved = response.get_json()["data"]["group_chat_configs"]
    assert saved["100"]["enable_prompt_audit"] is False
    assert saved["100"]["enable_output_audit"] is True
    for group_id in ("200", "300"):
        assert "enable_prompt_audit" not in saved[group_id]
        assert "enable_output_audit" not in saved[group_id]
    assert plugin.config.group_chat_configs == saved
    reloaded = main.SelfieImagePlugin(SimpleNamespace(), native)
    reloaded.context = SimpleNamespace()
    assert reloaded.config.group_chat_configs == saved
    rows = asyncio.run(reloaded.list_qq_groups_for_web())["groups"]
    assert {row["group_id"]: row["config"] for row in rows} == saved
