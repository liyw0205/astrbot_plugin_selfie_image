import asyncio
import types
from unittest.mock import patch

import astrbot_plugin_selfie_image.webui.dashboard_api as dashboard_api
from astrbot_plugin_selfie_image.webui.dashboard_api import SelfieImageDashboardAPI
from astrbot_plugin_selfie_image.webui.prompt_controller import PromptCatalogController
from astrbot_plugin_selfie_image.webui.services import flatten_cos_pool_rows, paginate_catalog_rows
from astrbot_plugin_selfie_image.features.creative_features import CreativeFeaturesMixin
from astrbot_plugin_selfie_image.cos.cos_pool import CosPoolStore
import astrbot_plugin_selfie_image.cos.cos_looks as cos_looks


def test_cos_paged_catalog_skips_full_compatibility_and_keeps_legacy_contract():
    controller = PromptCatalogController(CreativeFeaturesMixin())
    with patch("astrbot_plugin_selfie_image.cos.cos_looks.cos_look_compatibility", side_effect=AssertionError("full matrix")):
        page = controller.list_cos_pools({"limit": "30", "offset": "0"}).data
        assert len(page["items"]) == 30
        assert page["total"] > 1000
        assert page["series_options"]
        assert sum(page["series_counts"].values()) == page["total"]
        assert all(set(row["compatibility"]) == {"variation_enabled", "mode"} for row in page["items"])
        assert all(row["prompt"] and row["source"] == "builtin" for row in page["items"])
    full = controller.list_cos_pools({}).data
    assert "scene_pose_compatibility" in full["builtin"][0]["compatibility"]
    assert full["revision"] == page["revision"]


def test_cos_fast_series_resolution_matches_legacy_aliases(monkeypatch):
    items = [
        {"id": f"alias-{index}", "title": "outfit", "prompt": "outfit", "cos_type": alias}
        for index, alias in enumerate([
            alias for series, aliases in cos_looks.COS_LOOK_SERIES_ALIASES.items()
            for alias in (series, *aliases)
        ] + ["未知分类"])
    ]
    monkeypatch.setattr(cos_looks, "COS_LOOK_SETS", items)
    result = cos_looks.list_cos_look_sets(include_compatibility=False)
    assert [row["series"] for row in result] == [cos_looks._cos_item_series(item) for item in items]
    assert [row["cos_type"] for row in result] == [item["cos_type"] for item in items]


def test_cos_fast_catalog_refreshes_favorites_custom_rows_and_revision(tmp_path):
    plugin = CreativeFeaturesMixin()
    plugin.cos_pool = CosPoolStore(str(tmp_path))
    builtin_id = cos_looks.COS_LOOK_SETS[0]["id"]
    plugin.cos_pool.set_favorite(builtin_id, True)
    plugin.cos_pool.save_custom({"id": "custom-paged", "title": "custom outfit", "prompt": "unique prompt", "cos_type": "Custom Series"})
    controller = PromptCatalogController(plugin)
    page = controller.list_cos_pools({"limit": "30"}).data
    assert page["items"][0]["id"] == builtin_id
    assert page["items"][0]["favorite"] is True
    assert page["items"][1]["id"] == "custom-paged"
    assert "Custom Series" in page["series_options"]
    assert page["series_counts"]["Custom Series"] == 1
    selected = controller.list_cos_pools({"limit": "1", "series": "Custom Series", "search": "unique"}).data
    assert selected["total"] == 1
    assert selected["items"][0]["prompt"] == "unique prompt"
    assert selected["series_counts"] == page["series_counts"]
    plugin.cos_pool.set_favorite(builtin_id, False)
    updated = controller.list_cos_pools({"limit": "30"}).data
    assert updated["items"][0]["id"] == "custom-paged"
    assert updated["revision"] > page["revision"]
    assert updated["series_counts"] == page["series_counts"]
    plugin.cos_pool.delete_custom("custom-paged")
    removed = controller.list_cos_pools({"limit": "1", "series": "Custom Series"}).data
    assert removed["total"] == 0
    assert "Custom Series" not in removed["series_counts"]


def test_cos_series_counts_trim_names_and_allow_empty_catalog():
    source = {"builtin": [], "custom": []}
    controller = PromptCatalogController(types.SimpleNamespace(list_cos_pools_for_web=lambda: source))
    empty = controller.list_cos_pools({"limit": "1"}).data
    assert empty["series_options"] == []
    assert empty["series_counts"] == {}
    source["builtin"] = [
        {"id": "one", "prompt": "match", "cos_type": " Series A "},
        {"id": "two", "prompt": "match", "series": "Series A"},
        {"id": "three", "prompt": "match", "series": " "},
    ]
    page = controller.list_cos_pools({"limit": "1", "series": "series a", "search": "no-match"}).data
    assert page["total"] == 0
    assert page["series_options"] == ["Series A"]
    assert page["series_counts"] == {"Series A": 2}


def test_catalog_page_filters_before_slicing_and_caps_payload_size():
    rows = [
        {"name": f"preset-{index}", "prompt": "portrait" if index % 2 else "landscape"}
        for index in range(75)
    ]

    page = paginate_catalog_rows(
        rows,
        offset=30,
        limit=30,
        query="portrait",
        fields=("name", "prompt"),
    )

    assert page["total"] == 37
    assert page["offset"] == 30
    assert len(page["items"]) == 7
    assert all("portrait" in row["prompt"] for row in page["items"])


def test_managed_image_preset_filters_apply_before_search_and_pagination():
    class Plugin:
        def list_managed_prompt_presets_for_web(self, _kind):
            return [
                {"name": "内置普通", "prompt": "plain", "source": "builtin"},
                {"name": "用户普通", "prompt": "plain", "source": "user"},
                {"name": "内置动作", "prompt": "action", "source": "builtin", "preset_group": "action"},
                {"name": "用户动作 A", "prompt": "action alpha", "source": "user", "special_group": "action"},
                {"name": "用户动作 B", "prompt": "action beta", "source": "user", "preset_group": "action"},
                {"name": "用户上身", "prompt": "upper", "source": "user", "preset_group": "upper"},
                {"name": "用户下身", "prompt": "lower", "source": "user", "preset_group": "lower"},
            ]

    controller = PromptCatalogController(Plugin())

    def filtered(preset_filter, *, search="", offset="0", limit="30"):
        result = controller.list_presets(
            {
                "kind": "image",
                "preset_filter": preset_filter,
                "search": search,
                "offset": offset,
                "limit": limit,
            },
            managed=True,
        )
        return result.data

    assert filtered("custom")["total"] == 5
    assert filtered("builtin")["total"] == 2
    assert filtered("ordinary")["total"] == 2
    assert filtered("special")["total"] == 5
    assert filtered("action")["total"] == 3
    assert filtered("upper")["items"][0]["name"] == "用户上身"
    assert filtered("lower")["items"][0]["name"] == "用户下身"
    action_page = filtered("action", search="alpha", limit="1")
    assert action_page["total"] == 1
    assert [row["name"] for row in action_page["items"]] == ["用户动作 A"]
    second_page = filtered("action", limit="1", offset="1")
    assert second_page["total"] == 3
    assert len(second_page["items"]) == 1


def test_cos_catalog_flattening_deduplicates_builtin_ids_and_sorts_favorites_first():
    rows = flatten_cos_pool_rows(
        {
            "builtin": [
                {"id": "builtin", "title": "内置", "prompt": "built-in", "source": "builtin"},
                {"id": "fav", "title": "收藏", "prompt": "favorite", "source": "builtin", "favorite": True},
            ],
            "custom": [
                {"id": "builtin", "title": "重复自定义", "prompt": "duplicate", "source": "custom"},
                {"id": "custom", "title": "自定义", "prompt": "custom", "source": "custom"},
            ],
        }
    )

    assert [row["id"] for row in rows] == ["fav", "custom", "builtin"]
    assert next(row for row in rows if row["id"] == "builtin")["prompt"] == "built-in"


def test_dashboard_catalog_apis_return_only_requested_page():
    class Plugin:
        def list_prompt_presets_for_web(self, _kind):
            return [{"name": f"preset-{index}", "prompt": "match"} for index in range(65)]

        def list_managed_prompt_presets_for_web(self, _kind):
            return [{"name": f"preset-{index}", "prompt": "match"} for index in range(65)]

        def list_cos_pools_for_web(self):
            return {
                "builtin": [{"id": f"cos-{index}", "title": str(index), "prompt": "match", "source": "builtin"} for index in range(65)],
                "custom": [],
            }

    original_request, original_response = dashboard_api.request, dashboard_api.json_response
    dashboard_api.json_response = lambda payload, **_: payload
    api = SelfieImageDashboardAPI(Plugin())
    try:
        results = []
        for handler in (api.page_prompt_presets, api.page_prompt_presets_manage, api.page_cos_pools):
            dashboard_api.request = types.SimpleNamespace(query={"kind": "image", "limit": "30", "offset": "30", "search": "match"})
            results.append(asyncio.run(handler()))
    finally:
        dashboard_api.request, dashboard_api.json_response = original_request, original_response

    for response in results:
        payload = response["data"]
        page = payload["data"]
        assert payload["success"] is True
        assert page["offset"] == 30
        assert page["total"] == 65
        assert len(page["items"]) == 30
