import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.core.models import AICatConfig
from astrbot_plugin_selfie_image.features.daily_schedule import DailySchedule, ScheduleEvent
from astrbot_plugin_selfie_image.features.daily_schedule_context import (
    START, build_schedule_context, replace_schedule_context,
)
from astrbot_plugin_selfie_image.features.persona import PersonaManager


def event(name, start, end, **kwargs):
    return ScheduleEvent(name, start, end, name, scene="visual-only", action="pose-only", **kwargs)


def timeline():
    return DailySchedule("2026-11-29", "local", "day", "calm", "seed", [
        event("reading", "08:00", "09:00", activity="看书", location="书桌旁"),
        event("dinner", "18:00", "19:00", outfit_ref="home"),
        event("bedtime", "23:00", "24:00", outfit_ref="sleep"),
        event("sleeping", "00:00", "05:00", day_offset=1, outfit_ref="sleep"),
    ], outfits={"main": "shirt", "home": "homewear", "sleep": "pyjamas"})


@pytest.mark.parametrize("clock,current,previous,next_id,outfit", [
    ("2026-11-29T08:00", "reading", None, "dinner", "shirt"),
    ("2026-11-29T09:00", None, "reading", "dinner", "shirt"),
    ("2026-11-29T19:30", None, "dinner", "bedtime", "homewear"),
    ("2026-11-30T00:00", "sleeping", "bedtime", None, "pyjamas"),
    ("2026-11-30T04:59", "sleeping", "bedtime", None, "pyjamas"),
    ("2026-11-30T05:00", None, "sleeping", None, "pyjamas"),
])
def test_strict_state_and_outfit_continuation(clock, current, previous, next_id, outfit):
    state = timeline().state_at(dt.datetime.fromisoformat(clock))
    for key, expected in (("current_event", current), ("previous_event", previous), ("next_event", next_id)):
        assert getattr(state[key], "id", None) == expected
    assert state["current_outfit"] == outfit
    assert state["phase"] == ("active" if current else "gap")


def test_midnight_roundtrip_and_invalid_offsets():
    restored = DailySchedule.from_dict(timeline().to_dict())
    assert restored.events[2].end == "24:00"
    assert restored.events[3].day_offset == 1
    for offset in (-1, 2, True, "1"):
        assert ScheduleEvent.from_dict({**restored.events[0].to_dict(), "day_offset": offset}) is None
    assert ScheduleEvent.from_dict({**restored.events[0].to_dict(), "start": "24:00"}) is None


@pytest.mark.parametrize("value,expected", [(None, True), (False, False), (True, True), ("false", False)])
def test_config_defaults_and_roundtrip(value, expected):
    config = AICatConfig.from_dict({} if value is None else {"schedule": {"inject_into_chat": value}})
    assert config.schedule_inject_into_chat is expected
    assert AICatConfig.from_dict(config.raw).schedule_inject_into_chat is expected


def test_timezone_payload_uses_civil_and_business_dates(tmp_path, monkeypatch):
    manager = PersonaManager(str(tmp_path))
    assert manager.configure_schedule_timezone("Asia/Shanghai")
    now = dt.datetime(2026, 11, 30, 2, 0, tzinfo=manager._schedule_timezone)
    monkeypatch.setattr(manager, "schedule_now", lambda: now)
    manager.daily_schedule_store.set_current(timeline())
    payload = manager.daily_schedule_payload()
    assert payload["business_date"] == "2026-11-29"
    assert payload["now"].startswith("2026-11-30T02:00")
    assert payload["current_event"]["id"] == "sleeping"
    assert payload["current_outfit"] == manager.get_current_daily_outfit() == "pyjamas"
    assert not manager.configure_schedule_timezone("invalid/not-a-zone")


def test_summary_is_bounded_and_excludes_visual_prompts():
    schedule = timeline()
    state = schedule.state_at(dt.datetime(2026, 11, 29, 8, 30))
    payload = {"schedule": schedule.to_dict(), "now": "2026-11-29T08:30+08:00", "current_outfit": "a" * 3000}
    payload.update({key: state[key].to_dict() if state[key] else None for key in ("current_event", "previous_event", "next_event")})
    text = build_schedule_context(payload)
    assert len(text) <= 1200
    assert "看书" in text and "书桌旁" in text
    assert "visual-only" not in text and "pose-only" not in text
    assert "计划不代表已经发生" in text
    payload["current_event"] = None
    assert "当前位置未确定" in build_schedule_context(payload)


def test_request_context_replacement_and_fallback():
    class TextPart:
        def __init__(self, text):
            self.text = text

        def mark_as_temp(self):
            self.temporary = True
            return self

    req = SimpleNamespace(system_prompt="persona and other plugin", extra_user_content_parts=[TextPart("other plugin")])
    summary = build_schedule_context({"schedule": timeline().to_dict()})
    for _ in range(3):
        replace_schedule_context(req, summary, text_part_type=TextPart)
    assert req.system_prompt == "persona and other plugin"
    assert len(req.extra_user_content_parts) == 2
    assert req.extra_user_content_parts[-1].temporary
    replace_schedule_context(req, summary)
    assert len(req.extra_user_content_parts) == 1
    assert req.system_prompt.count(START) == 1
    original = req.system_prompt
    replace_schedule_context(req, summary)
    assert req.system_prompt == original
    replace_schedule_context(req, "")
    assert req.system_prompt == "persona and other plugin"
    assert req.extra_user_content_parts[0].text == "other plugin"
    image_part = object()
    req.extra_user_content_parts = [image_part, TextPart("prefix\n" + summary + "\nsuffix")]
    replace_schedule_context(req, "")
    assert req.extra_user_content_parts[0] is image_part
    assert req.extra_user_content_parts[1].text == "prefix\nsuffix"


def test_hook_repeated_requests_disable_and_generation_failure(tmp_path):
    from astrbot_plugin_selfie_image.main import SelfieImagePlugin

    plugin = SimpleNamespace(config=AICatConfig.from_dict({}), persona=PersonaManager(str(tmp_path)))
    req = SimpleNamespace(system_prompt="base", extra_user_content_parts=[])

    async def run():
        for _ in range(2):
            await SelfieImagePlugin.inject_daily_schedule(plugin, None, req)
        assert req.system_prompt.count(START) == 1
        fresh = SimpleNamespace(system_prompt="new", extra_user_content_parts=[])
        await SelfieImagePlugin.inject_daily_schedule(plugin, None, fresh)
        assert START in fresh.system_prompt
        plugin.config = AICatConfig.from_dict({"schedule": {"inject_into_chat": False}})
        await SelfieImagePlugin.inject_daily_schedule(plugin, None, req)
        assert req.system_prompt == "base"

        async def broken(*args):
            raise OSError("fixture")
        plugin.config = AICatConfig.from_dict({})
        replace_schedule_context(req, build_schedule_context({"schedule": timeline().to_dict()}))
        plugin.persona.ensure_daily_selfie_profile = broken
        await SelfieImagePlugin.inject_daily_schedule(plugin, None, req)
        assert req.system_prompt == "base"

    asyncio.run(run())


def test_all_builtin_routes_produce_valid_life_timeline():
    from astrbot_plugin_selfie_image.features.daily_prompt_pools import DAILY_SCHEDULE_ROUTES
    from astrbot_plugin_selfie_image.features.daily_schedule import timeline_from_period_route

    periods = ("morning", "noon", "afternoon", "evening", "night", "late_night")
    outfits = {key: "shirt" if key not in {"night", "late_night"} else key for key in periods}
    for route in DAILY_SCHEDULE_ROUTES:
        for seed in range(80):
            schedule = timeline_from_period_route(route, date="2026-11-29", seed=str(seed), outfit_by_period=outfits, period_keys=periods)
            assert 8 <= len(schedule.events) <= 12
            assert DailySchedule.from_dict(schedule.to_dict()) is not None
            for item in schedule.events:
                assert item.activity and item.location and item.start_minute() < item.end_minute(), (route["id"], seed, item)
            assert schedule.events[-1].end_minute() == 1740


def test_date_filtering_respects_route_calendar(monkeypatch):
    from astrbot_plugin_selfie_image.features import persona

    monkeypatch.setattr(persona.random, "choice", lambda values: values[0])
    routes = (
        {"id": "summer_weekend", "months": [7], "weekdays": [5, 6], "events": {}},
        {"id": "everyday", "events": {}},
    )
    monkeypatch.setattr(persona, "DAILY_SCHEDULE_ROUTES", routes)
    assert persona._select_daily_schedule_route(date="2026-11-29")["id"] == "everyday"
    assert persona._select_daily_schedule_route(date="2026-07-04")["id"] == "summer_weekend"
    assert persona._select_daily_schedule_route(date="2026-07-06")["id"] == "everyday"


def test_chat_reads_without_wardrobe_do_not_rewrite_daily_files(tmp_path, monkeypatch):
    manager = PersonaManager(str(tmp_path))

    async def run():
        await manager.ensure_daily_selfie_profile()
        writes = []
        monkeypatch.setattr(manager, "_persist_daily_selfie_profile", lambda profile: writes.append(profile))
        for _ in range(3):
            await manager.ensure_daily_selfie_profile()
        assert not writes

    asyncio.run(run())


def test_legacy_schedule_before_first_event_keeps_main_outfit(tmp_path, monkeypatch):
    manager = PersonaManager(str(tmp_path))
    manager.configure_schedule_timezone("Asia/Shanghai")
    now = dt.datetime(2026, 11, 29, 5, 30, tzinfo=manager._schedule_timezone)
    monkeypatch.setattr(manager, "schedule_now", lambda: now)
    schedule = timeline()
    manager.daily_schedule_store.set_current(schedule)
    profile = manager._profile_from_timeline(schedule)
    assert profile.outfit == manager.daily_schedule_payload()["current_outfit"] == "shirt"
    assert manager.get_current_daily_event() is None
