"""Bundled prompt integrity, flexible category parsing and unbiased sampling."""

import json
import random
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from astrbot_plugin_selfie_image.core.prompt_data import PromptDataError
from astrbot_plugin_selfie_image.prompts import random_image_pool as pool
from astrbot_plugin_selfie_image.scripts import import_image_prompt_hub as importer


ROOT = Path(__file__).resolve().parents[1]


def test_bundled_snapshot_is_complete_unique_and_normalized():
    categories = pool.random_image_categories()
    items = pool.load_random_image_prompts()
    assert len(categories) == 15
    assert len(items) == len({item.id for item in items}) == 2485
    assert Counter(item.category for item in items) == {category.id: category.count for category in categories}
    for category in categories:
        data = json.loads((pool.DATA_PATH / category.file).read_text(encoding="utf-8"))
        assert data["category"] == category.id
        for item in data["items"]:
            assert set(item) == {"author", "prompt", "title_en", "id", "title"}
            assert all(isinstance(value, str) for value in item.values())
            assert item["prompt"].strip()
            json.dumps(item, ensure_ascii=False).encode("utf-8")
    example = next(item for item in items if item.id == "p8fdda69b3425")
    assert "[real object]" in example.prompt
    assert example.author == "@azed_ai"
    assert example.title_en == "Real Object & Hand-Drawn Doodle Creative Ad"


@pytest.mark.parametrize("text,category,count", [
    ("", "", 1), ("3", "", 3), ("全部 2", "", 2), ("all -c 3", "", 3),
    ("摄影", "photography", 1), ("摄影与写实 3", "photography", 3),
    ("摄影 3张", "photography", 3), ("3 摄影", "photography", 3),
    ("摄影3", "photography", 3), ("３摄影", "photography", 3),
    ("摄影 -c=3", "photography", 3), ("-c3 摄影", "photography", 3),
    ("：海报 2", "poster", 2), ("UI 2", "ui", 2), ("uI与界面 2", "ui", 2),
    ("3D", "3d", 1), ("3D 2", "3d", 2), ("3D 与玩具 2", "3d", 2),
    ("3d toy -c 2", "3d", 2), ("摄影 -c 10", "photography", 5),
])
def test_request_parser_reuses_flexible_counts(text, category, count):
    assert pool.parse_random_request(text, 5) == (category, count)


@pytest.mark.parametrize("text", ["不存在 2", "摄影 海报", "查看 123", "摄影 -c bad"])
def test_unknown_category_or_malformed_arguments_do_not_fall_back(text):
    with pytest.raises(ValueError, match="未知类别"):
        pool.parse_random_request(text, 5)


def test_sampling_is_uniform_without_replacement_not_category_weighted(monkeypatch):
    items = pool.load_random_image_prompts()
    calls = []

    def sample(candidates, count):
        calls.append((candidates, count))
        return candidates[:count]

    monkeypatch.setattr(random, "sample", sample)
    assert len(pool.sample_random_image_prompts("", 5)) == 5
    assert calls[0] == (items, 5)
    drawn = pool.sample_random_image_prompts("古风", 5)
    assert {item.category for item in drawn} == {"historical"}
    assert len({item.id for item in drawn}) == 5
    assert calls[-1][0] == tuple(item for item in items if item.category == "historical")
    with pytest.raises(ValueError, match="减少数量"):
        pool.sample_random_image_prompts("古风", 100)


def test_importer_preserves_original_prompts_and_only_normalizes_metadata():
    prompt = '  {"prompt": "[subject] --ar 16:9", "count": 8}\n{argument name="role" default="adult"}\n'
    original = {
        "id": "example", "title": "测试", "prompt": prompt, "collection": "test", "sourceId": "7",
        "author": "@test", "titleEn": "Example Title",
        "source": "https://x.com/test/status/123", "nativeCategory": "\udcf7 摄影与照片级写实",
        "image": "https://example.com/1.png", "images": ["https://example.com/1.png", "https://example.com/2.png"],
        "needsRef": True,
    }
    normalized = importer.normalize(original)
    assert normalized == {
        "author": "@test", "prompt": prompt, "title_en": "Example Title", "id": "example", "title": "测试",
    }
    assert importer.classify(original) == "photography"


def test_importer_fills_missing_author_and_english_title():
    normalized = importer.normalize({"id": "example", "title": "测试", "prompt": "original"})
    assert normalized == {
        "author": "", "prompt": "original", "title_en": "", "id": "example", "title": "测试",
    }


def test_importer_rejects_wrong_snapshot_before_writing(tmp_path):
    index = {"source": {"sha256": "wrong"}}
    path = tmp_path / "index.json"
    path.write_text(json.dumps(index), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="SHA-256"):
        importer.import_snapshot(b"[]", tmp_path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("title,prompt,category", [
    ("个人资料 / 头像 - 动漫少女", "photorealistic", "anime"),
    ("电商主图 - 欧洲街头抓拍摄影", "", "photography"),
    ("信息图 / 教育视觉图 - 奇幻卧室镜面自拍", "", "photography"),
    ("图表", "Build an infographic", "infographic"),
    ("Untitled", "Build a mysterious scene, no anime, no logo", "scene"),
    ("Untitled", "Starting something", "other"),
])
def test_import_category_rules_prefer_specific_title_and_english_word_boundaries(title, prompt, category):
    assert importer.classify({"title": title, "prompt": prompt, "nativeCategory": "youmind"}) == category


@pytest.mark.parametrize("corruption", ["path", "count", "duplicate", "prompt", "extra", "author", "title_en", "version", "alias"])
def test_loader_rejects_corrupt_data(monkeypatch, tmp_path, corruption):
    category = replace(pool.random_image_categories()[0], count=1)
    original = json.loads((pool.DATA_PATH / category.file).read_text(encoding="utf-8"))
    original["items"] = original["items"][:1]
    index = {"version": 1, "total": 1, "categories": [{
        "id": category.id, "title": category.title, "aliases": list(category.aliases),
        "file": category.file, "count": 1,
    }]}
    if corruption == "path":
        index["categories"][0]["file"] = "../photography.json"
    elif corruption == "count":
        index["total"] = 2
    elif corruption == "duplicate":
        original["items"] *= 2
        index["total"] = index["categories"][0]["count"] = 2
    elif corruption == "prompt":
        original["items"][0]["prompt"] = ""
    elif corruption == "extra":
        original["items"][0]["source"] = {"id": "removed"}
    elif corruption == "author":
        original["items"][0]["author"] = None
    elif corruption == "title_en":
        del original["items"][0]["title_en"]
    elif corruption == "version":
        original["version"] = 2
    elif corruption == "alias":
        index["categories"].append({"id": "test", "title": "Test", "aliases": ["摄影"], "file": "test.json", "count": 1})
        index["total"] = 2
    (tmp_path / "index.json").write_text(json.dumps(index), encoding="utf-8")
    (tmp_path / category.file).write_text(json.dumps(original), encoding="utf-8")
    pool.load_random_image_prompts.cache_clear()
    pool.random_image_categories.cache_clear()
    monkeypatch.setattr(pool, "DATA_PATH", tmp_path)
    try:
        with pytest.raises(PromptDataError):
            pool.load_random_image_prompts()
    finally:
        pool.load_random_image_prompts.cache_clear()
        pool.random_image_categories.cache_clear()


def test_help_and_documentation_cover_all_categories():
    from astrbot_plugin_selfie_image.generation.help_poster import FULL_SECTIONS, QUICK_SECTIONS

    full = "\n".join(title + " " + body for _, items in FULL_SECTIONS for title, body in items)
    quick = "\n".join(title + " " + body for _, items in QUICK_SECTIONS for title, body in items)
    docs = (ROOT / "docs/COMMANDS.md").read_text(encoding="utf-8")
    assert all(category.title in full and category.title in docs for category in pool.random_image_categories())
    assert "/随机生图" in quick and "/随机提示词" in quick


def test_prompt_metadata_shows_retained_fields_but_not_internal_id():
    item = pool.load_random_image_prompts()[0]
    text = pool.random_prompt_metadata(item, 1, 2)
    assert item.title in text
    assert item.title_en in text
    assert item.author in text
    assert item.id not in text
    assert all(label not in text for label in ("编号：", "来源：", "备注：", "示例图："))


def test_release_manifest_includes_entire_bundled_library():
    from astrbot_plugin_selfie_image.scripts import release_checks as checks

    files = set(checks.release_files())
    assert "prompts/random_image_pool.py" in files
    assert "data/random_image/index.json" in files
    assert all(f"data/random_image/{category.file}" in files for category in pool.random_image_categories())
