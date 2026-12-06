"""The Web catalog must remain bounded and preserve the original prompt text."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.prompts.random_image_pool import PromptCategory, RandomImagePrompt
from astrbot_plugin_selfie_image.webui import random_prompt_catalog as module
from astrbot_plugin_selfie_image.webui.prompt_controller import PromptCatalogController


@pytest.fixture
def sample_catalog(monkeypatch):
    module._load_catalog.cache_clear()
    module._matching_indexes.cache_clear()
    categories = (
        PromptCategory("one", "第一类", ("first",), "one.json", 65),
        PromptCategory("two", "第二类", (), "two.json", 1),
    )
    items = tuple(
        RandomImagePrompt(str(index), "one", f"Title {index}", f"English {index}",
                          "line one\n" + ("fine detail " * 1000) + "\nhttps://example.test/image.png", "Author")
        for index in range(65)
    ) + (RandomImagePrompt("other", "two", "Different", "", "rare body keyword", ""),)
    monkeypatch.setattr(module, "random_image_categories", lambda: categories)
    monkeypatch.setattr(module, "load_random_image_prompts", lambda: items)
    monkeypatch.setattr(module, "resolve_random_category", lambda value: {"first":"one", "第一类":"one"}.get(value, value))
    yield items
    module._load_catalog.cache_clear()
    module._matching_indexes.cache_clear()


def test_large_bodies_are_not_included_in_pages_and_detail_is_lossless(sample_catalog):
    controller = PromptCatalogController(SimpleNamespace())
    page = controller.list_random_prompts({"limit":"30", "offset":"30"}).data
    assert page["total"] == 66
    assert [row["id"] for row in page["items"]] == [str(i) for i in range(30, 60)]
    assert all("prompt" not in row and row["truncated"] for row in page["items"])
    assert len(json.dumps(page).encode()) < 30 * 1024
    detail = controller.random_prompt_detail({"id":"30"}).data
    assert detail["prompt"] == sample_catalog[30].prompt
    assert "\nhttps://example.test/image.png" in detail["prompt"]


def test_fulltext_category_and_pagination_are_applied_in_order(sample_catalog):
    controller = PromptCatalogController(SimpleNamespace())
    page = controller.list_random_prompts({"search":"RARE BODY KEYWORD"}).data
    assert [row["id"] for row in page["items"]] == ["other"]
    assert controller.list_random_prompts({"series":"first", "search":"rare"}).data["total"] == 0
    assert controller.list_random_prompts({"series":"第一类", "offset":"60"}).data["total"] == 65
    assert controller.list_random_prompts({"offset":"1000000"}).data["items"] == []
    assert controller.list_random_prompts({"search":"English 64"}).data["total"] == 1


def test_concurrent_first_reads_build_catalog_once(sample_catalog, monkeypatch):
    calls = []
    monkeypatch.setattr(module, "load_random_image_prompts", lambda: calls.append(True) or sample_catalog)
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: module.catalog_metadata(), range(16)))
    assert len(calls) == 1
    assert len({result["revision"] for result in results}) == 1
    assert module._load_catalog.cache_info().maxsize == 1


def test_search_cache_has_an_entry_limit(sample_catalog):
    for i in range(90):
        module.catalog_page(series="", query=f"query-{i}", offset=0, limit=30)
    info = module._matching_indexes.cache_info()
    assert info.maxsize == 64
    assert info.currsize == 64


def test_revision_changes_when_only_the_prompt_body_changes(sample_catalog, monkeypatch):
    original = module.catalog_metadata()["revision"]
    first = sample_catalog[0]
    changed = RandomImagePrompt(first.id, first.category, first.title, first.title_en, "Changed body", first.author)
    monkeypatch.setattr(module, "load_random_image_prompts", lambda: (changed, *sample_catalog[1:]))
    module._load_catalog.cache_clear()
    assert module.catalog_metadata()["revision"] != original
