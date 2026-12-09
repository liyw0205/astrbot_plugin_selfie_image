"""NAI themes must not rewrite recipes or infer themes from negative tags."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from astrbot_plugin_selfie_image.nai.random_prompts import NaiCharacterPrompt, RandomNaiPrompt, format_random_nai_prompt
from astrbot_plugin_selfie_image.webui import nai_prompt_catalog as module
from astrbot_plugin_selfie_image.webui.prompt_controller import PromptCatalogController


def recipe(prompt="1girl", *, model="nai4.5", negative="", characters=(), id="one"):
    return RandomNaiPrompt(id, model, "Title", prompt, negative, characters, "Author", "Collection", "source")


@pytest.mark.parametrize("item,expected", [
    (recipe("1.2::maid, indoors::, {{full_body}}"), ("fullbody", "maid", "indoors")),
    (recipe("-3::maid, indoors::, 0::kimono::", negative="swimsuit, cyberpunk"), ("other",)),
    (recipe("school_uniform，portrait", characters=(NaiCharacterPrompt("one", "kimono", "maid"),)), ("portrait", "uniform", "japanese")),
    (recipe("plain", characters=(NaiCharacterPrompt("one", "maid", ""), NaiCharacterPrompt("two", "forest", ""))), ("multiple", "maid", "nature")),
    (recipe("maid headdressless, not indoors, wooden bedroom door"), ("other",)),
    (recipe("1.2::maid, -2::indoors, forest::, full body::"), ("fullbody", "maid")),
    (recipe("-2::maid, 1.5::kimono, forest::::, .5::portrait::"), ("portrait",)),
])
def test_theme_rules_respect_weights_characters_and_tag_boundaries(item, expected):
    assert module.classify_nai_prompt(item) == expected


@pytest.fixture
def sample_catalog(monkeypatch):
    module._load_catalog.cache_clear()
    module._matching_indexes.cache_clear()
    items = tuple(recipe("1.2::maid, indoors::, " + "fine detail " * 1000, id=str(i)) for i in range(65))
    items += (recipe("portrait", model="nai5", id="other", negative="unique negative",
                     characters=(NaiCharacterPrompt("side", "kimono,\nunique character", "bad hands"),)),)
    monkeypatch.setattr(module, "load_random_nai_prompts", lambda model: tuple(i for i in items if i.model == model))
    yield items
    module._load_catalog.cache_clear()
    module._matching_indexes.cache_clear()


def test_catalog_is_paged_versioned_and_preserves_full_recipe(sample_catalog):
    controller = PromptCatalogController(SimpleNamespace())
    metadata = controller.nai_prompt_index().data
    assert metadata["total"] == 66
    assert metadata["model_options"][0]["count"] == 65
    maid = next(row for row in metadata["category_options"] if row["id"] == "maid")
    assert maid["count"] == 65 and maid["model_counts"]["nai5"] == 0
    page = controller.list_nai_prompts({"offset": "30"}).data
    assert [row["id"] for row in page["items"]] == [str(i) for i in range(30, 60)]
    assert all("positive" not in row and "prompt" not in row and row["truncated"] for row in page["items"])
    assert len(json.dumps(page).encode()) < 30 * 1024
    for item in (sample_catalog[0], sample_catalog[-1]):
        detail = controller.nai_prompt_detail({"id": item.id}).data
        assert detail["positive"] == item.positive and detail["negative"] == item.negative
        assert detail["character_prompts"] == item.character_data()
        assert detail["prompt"] == format_random_nai_prompt(item)
        assert detail["revision"] == metadata["revision"]


def test_model_category_fulltext_filters_intersect_before_pagination(sample_catalog):
    controller = PromptCatalogController(SimpleNamespace())
    assert controller.list_nai_prompts({"model": "nai", "category": "maid"}).data["total"] == 65
    assert controller.list_nai_prompts({"model": "nai5", "category": "maid"}).data["total"] == 0
    assert controller.list_nai_prompts({"category": "japanese", "search": "UNIQUE CHARACTER"}).data["items"][0]["id"] == "other"
    assert controller.list_nai_prompts({"search": "unique negative"}).data["total"] == 1
    assert controller.list_nai_prompts({"offset": "1000000"}).data["items"] == []


def test_cache_is_bounded_and_first_reads_are_coalesced(sample_catalog, monkeypatch):
    calls = []
    monkeypatch.setattr(module, "load_random_nai_prompts", lambda model: calls.append(model) or tuple(i for i in sample_catalog if i.model == model))
    with ThreadPoolExecutor(max_workers=8) as executor:
        revisions = list(executor.map(lambda _: module.catalog_metadata()["revision"], range(16)))
    assert calls == ["nai4.5", "nai5"] and len(set(revisions)) == 1
    for i in range(90):
        module.catalog_page(model="", category="", query=str(i), offset=0, limit=30)
    assert module._matching_indexes.cache_info().currsize == 64


def test_revision_tracks_negative_and_character_changes(sample_catalog, monkeypatch):
    original = module.catalog_metadata()["revision"]
    changed = recipe("portrait", model="nai5", id="other", negative="changed",
                     characters=(NaiCharacterPrompt("side", "kimono", "changed negative"),))
    monkeypatch.setattr(module, "load_random_nai_prompts", lambda model: (changed,) if model == "nai5" else sample_catalog[:-1])
    module._load_catalog.cache_clear()
    assert module.catalog_metadata()["revision"] != original
