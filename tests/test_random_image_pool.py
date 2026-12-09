"""Bundled prompt integrity, flexible category parsing and unbiased sampling."""

import hashlib
import json
import random
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from astrbot_plugin_selfie_image.core.prompt_data import PromptDataError
from astrbot_plugin_selfie_image.prompts import random_image_pool as pool
from astrbot_plugin_selfie_image.scripts import import_image_prompt_hub as importer


ROOT = Path(__file__).resolve().parents[1]
PINNED_SOURCE = {
    "name": "ImagePromptHub",
    "repository": "https://github.com/Sxuan-Coder/ImagePromptHub",
    "revision": "8e8dc9ed19af552956cb9d139ee1e3721f6b7000",
    "path": "src/data/prompts.json",
    "sha256": "eb7ffcab97a91ed0bec17843eccb3a24d3d40f31f63755ec43b8606292964e28",
}
APPROVED_REMOVALS = frozenset("""
    p1260c99edbc1 p158066f4e403 p853cb10c2238 p628528d3400a p692069b07907
    p6527bc928d84 pd92f6d68dc7a p0933e72c7fc1 p799567e19a65 p8e893a5ba86e
    pb8c961b3368e pdf4e128056eb p13118cc80db2 p3bdc32d80163 pde261cd0b076
    pa959ca09ac08 pb133d2d28a4b pbc66484c4627 pa11404f40bad p9f4e720b3b1d
    p9600d2cbf780 pe8a88583f106 pc5f421c74862 pf105de34bc4a p32e660ebd4ac
    p77a1dd3ab4e3 p6422b1a0bd30 p76cd730247c0 p1fcb60321424 p149babceb8dc
    p1259f01dd064 p9c686e5f22be p4df379d0e347 pfb9e048a90e4
""".split())
PENDING_COMPLETION = frozenset("""
    p0aad4dc5951c p59c9ef8f9e11 p3cb47dd2e029 p219a3c382c23 p477216e39ee5
    p425fa205d7e8 p4914d3a3daa5 p8bdb312f9718 pabe8d36aa76b p1bfa2408dc4d
    p63c3ca6be677 pc6a06315a0aa p1cb3bb38343c p357813ac44cb p6298fb8411ff
""".split())
PROMOTIONAL_REMOVALS = frozenset("""
    p01ee5f1cf6f0 p0554eacecaf1 p0e8565bd9f89 p1290fd56e91e p15d06515e763
    p162b71ee4fff p1672ded2de1a p2ff6c2bb7dda p3232a5374872 p363420fa7d06
    p36ed3b6d2222 p37cc81694ddb p38f671ae56a3 p41dcc0acbe95 p4577912f7792
    p4a4f77bfede3 p4bec13bc7f81 p4facae2f0ae8 p54fc3aa3e7e2 p5f4dc7fe1b94
    p6002b3b4f9b8 p66e89d1974fe p68ba6b5e4079 p6eef3550243c p6f61370ac55f
    p7054a7a8bbd6 p766104f88902 p7af09c6577ef p80e7cb325f25 p8279365c40af
    p8b1d75063355 p9127e1386716 p93e547c07bef p94ae36c0825e p94ed6fed312e
    pa2f2a19431f4 pa35dc6446c70 pa4adee8c2c2f pa98cc764b993 pb019f6caeaa1
    pb371f76006d4 pb44fc7c6a3ee pb4b118a257b4 pc2418f1ec28b pc24a7a32a884
    pc4519ced281e pc5ec7cd2fb2a pc91fc0e767aa pcd128fc8a378 pd44670eb65ea
    pd5aacf2ea29e pd6e56248035b pd97a790dab1d pd9a0f83ce4cd pe03063cb7c58
    pe136ceec15f1 pe37338f1edf3 pe86484be4228 peaee22707fe9 ped5bd276abf7
    pededbacef823 pef22a13d0dbe pf0ffd1e70d40 pf152ebb2e227 pfa39fb96b4b9
    pfad003ace5e4 pff6f85ba64ee
""".split())
ADDITIONAL_REMOVALS = frozenset("""
    qqsrc_13510 qqsrc_13783 qqsrc_13790 qqsrc_13836 qqsrc_13893 qqsrc_13968
    qqsrc_14044 qqsrc_14576 qqsrc_15078 qqsrc_15086 qqsrc_15194 qqsrc_15243
    qqsrc_15505 qqsrc_15519 qqsrc_15774 qqsrc_15872 qqsrc_15978 qqsrc_16085
    qqsrc_16090 qqsrc_16264 qqsrc_16477 qqsrc_17008 qqsrc_18318 qqsrc_18852
    qqsrc_18953 qqsrc_19493 qqsrc_20127 qqsrc_20228 qqsrc_20325 qqsrc_20679
    qqsrc_20968 qqsrc_20981 qqsrc_20982 qqsrc_21422 qqsrc_21425 qqsrc_21426
    qqsrc_21433 qqsrc_22334 qqsrc_22375 qqsrc_22424 qqsrc_22449 qqsrc_22451
    qqsrc_22941 qqsrc_23078 qqsrc_23348 qqsrc_24170 qqsrc_24507 qqsrc_24508
    qqsrc_24987 qqsrc_24989 qqsrc_24990 qqsrc_25905 qqsrc_26580 qqsrc_27171
    qqsrc_27378 qqsrc_27985 qqsrc_28162 qqsrc_28164 qqsrc_28363 qqsrc_28365
    qqsrc_28919 qqsrc_28950 qqsrc_29016 qqsrc_29112 qqsrc_29113 qqsrc_29195
    qqsrc_32507 qqsrc_32522 qqsrc_32799 qqsrc_33106 qqsrc_33180 qqsrc_33195
    qqsrc_33252 qqsrc_33285 qqsrc_33358 qqsrc_34098 qqsrc_34174 qqsrc_34181
    qqsrc_34193 qqsrc_34208 qqsrc_34237 qqsrc_34260 qqsrc_34381 qqsrc_34385
    qqsrc_34416 qqsrc_35081 qqsrc_35091
""".split())
APPROVED_MOVES = {
    "p01d505aa6fae": "3d", "p945a058e0018": "3d", "p1b7b2aa324ca": "historical",
    "p38fc7ae76b2d": "poster", "p73730cb8d00a": "photography",
    "p863ed93b0019": "infographic", "pbc39515b138e": "infographic",
    "p0cf6aa31fe58": "brand", "p97bfe9716bfb": "product",
    "p20c34338fabf": "photography", "pbf90e350f1b5": "product",
}
CURATED_COUNTS = {
    "photography": 406, "character": 582, "scene": 104, "historical": 34,
    "illustration": 154, "anime": 149, "3d": 118, "poster": 194,
    "infographic": 78, "product": 94, "brand": 77, "architecture": 37,
    "ui": 159, "document": 95, "other": 88,
}
ADDITIONAL_COUNTS = {
    "photography": 280, "character": 194, "scene": 0, "historical": 50,
    "illustration": 268, "anime": 309, "3d": 15, "poster": 304,
    "infographic": 120, "product": 179, "brand": 14, "architecture": 43,
    "ui": 43, "document": 34, "other": 60,
}
COMBINED_COUNTS = {category: count + ADDITIONAL_COUNTS[category] for category, count in CURATED_COUNTS.items()}


def fingerprint(rows):
    return hashlib.sha256(json.dumps(
        rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def test_bundled_snapshot_is_complete_unique_and_normalized():
    categories = pool.random_image_categories()
    items = pool.load_random_image_prompts()
    index = json.loads((pool.DATA_PATH / "index.json").read_text(encoding="utf-8"))
    rules = json.loads((pool.DATA_PATH / "curation.json").read_text(encoding="utf-8"))
    assert len(categories) == 15
    assert index["source"] == PINNED_SOURCE
    assert len(APPROVED_REMOVALS) == 34 and len(PENDING_COMPLETION) == 15
    assert len(PROMOTIONAL_REMOVALS) == 67 and len(ADDITIONAL_REMOVALS) == 87
    assert set(rules["excluded_ids"]) == APPROVED_REMOVALS | PENDING_COMPLETION | PROMOTIONAL_REMOVALS
    assert len(rules["excluded_ids"]) == 116
    assert len(items) == len({item.id for item in items}) == index["total"] == 2485 - 116 + 1913
    assert not {item.id for item in items} & set(rules["excluded_ids"])
    assert not {item.id for item in items} & ADDITIONAL_REMOVALS
    assert Counter(item.category for item in items) == COMBINED_COUNTS
    assert {category.id: category.count for category in categories} == COMBINED_COUNTS
    for category in categories:
        data = json.loads((pool.DATA_PATH / category.file).read_text(encoding="utf-8"))
        assert data["version"] == 1
        assert data["category"] == category.id
        assert [item["id"] for item in data["items"]] == sorted(item["id"] for item in data["items"])
        for item in data["items"]:
            assert set(item) == {"author", "prompt", "title_en", "id", "title"}
            assert all(isinstance(value, str) for value in item.values())
            assert item["prompt"].strip()
            json.dumps(item, ensure_ascii=False).encode("utf-8")
    example = next(item for item in items if item.id == "p8fdda69b3425")
    assert "[real object]" in example.prompt
    assert example.author == "@azed_ai"
    assert example.title_en == "Real Object & Hand-Drawn Doodle Creative Ad"

    # Verified effective snapshots after curation, without rewriting retained rows.
    rows = [asdict(item) for item in sorted(items, key=lambda item: item.id) if not item.id.startswith("qqsrc_")]
    assert len(rows) == 2369
    assert Counter(row["category"] for row in rows) == CURATED_COUNTS
    bodies = [{key: row[key] for key in ("id", "author", "prompt")} for row in rows]
    assert fingerprint(bodies) == "35f963bb54307649f7eec546396535f731133bc24ccdd8fc2cdab4aeed9cd070"
    assert fingerprint(rows) == "d9a7773824ab979ca19b571376fdafc153f991d6d13ced9c7f2802b0eecb3ecf"

    additional = [asdict(item) for item in items if item.id.startswith("qqsrc_")]
    assert len(additional) == 1913
    assert Counter({category: count for category, count in ADDITIONAL_COUNTS.items() if count}) == Counter(
        row["category"] for row in additional)
    assert all(row["author"] == row["title_en"] == "" for row in additional)
    assert fingerprint(sorted(additional, key=lambda row: row["id"])) == "500cf898fc6f3234885ccec8009efb442499b2a7b4fb9a133b1796dcea1aca89"
    assert index["additional_sources"] == [{
        "name": "水仙提示词花园", "url": "https://prompt.qqsrc.com/", "collected_date": "2026-12-06",
        "asset_version": "73", "id_prefix": "qqsrc_", "count": 1913,
        "sha256": "500cf898fc6f3234885ccec8009efb442499b2a7b4fb9a133b1796dcea1aca89",
    }]
    assert len({importer.prompt_key(item.prompt) for item in items}) == 4282


@pytest.mark.parametrize("item_id", [
    "qqsrc_32950", "p36406b07de44", "pd9267b834d27", "qqsrc_35262", "qqsrc_34189",
    "qqsrc_24663", "qqsrc_33224", "qqsrc_26710", "qqsrc_28697", "qqsrc_15444",
    "qqsrc_33385", "qqsrc_33270", "p852504e7dbbc", "p4aeaa7a3030d", "pdff073da8ff1",
    "p44de5e04c530", "p5110b40296a0", "qqsrc_35132", "qqsrc_32976",
])
def test_cos_and_nonpromotion_boundary_items_are_not_removed_by_keywords(item_id):
    assert item_id in {item.id for item in pool.load_random_image_prompts()}
    assert item_id not in PROMOTIONAL_REMOVALS | ADDITIONAL_REMOVALS


def test_curation_moves_keep_ids_bodies_authors_and_apply_both_titles():
    rules = importer.load_curation(
        pool.DATA_PATH,
        {item.id for item in pool.load_random_image_prompts()}
        | APPROVED_REMOVALS | PENDING_COMPLETION | PROMOTIONAL_REMOVALS,
        {category.id for category in pool.random_image_categories()},
    )
    assert rules["category_overrides"] == APPROVED_MOVES
    assert set(rules["title_overrides"]) == set(APPROVED_MOVES)
    items = {item.id: item for item in pool.load_random_image_prompts()}
    for item_id, category in APPROVED_MOVES.items():
        item = items[item_id]
        assert item.category == category
        assert item.title == rules["title_overrides"][item_id]["title"]
        assert item.title_en == rules["title_overrides"][item_id]["title_en"]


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


@pytest.fixture
def import_fixture(tmp_path):
    upstream = [
        {"id": "keep_photo", "title": "街头摄影", "titleEn": "Street Photo", "author": "@test",
         "nativeCategory": "photography", "prompt": "  photograph\nhttps://example.com/original\n"},
        {"id": "keep_scene", "title": "月光废墟", "nativeCategory": "scene", "prompt": "moonlit ruins"},
        {"id": "moved", "title": "UI与界面", "nativeCategory": "scene", "author": "@original",
         "prompt": '{"prompt": "[subject]", "count": 8}\n{argument name="role" default="adult"}\n'},
        {"id": "remove_a", "title": "广告", "nativeCategory": "photography", "prompt": "advertisement"},
        {"id": "remove_b", "title": "未补全", "nativeCategory": "scene", "prompt": "{{topic}}"},
    ]
    raw = json.dumps(upstream, ensure_ascii=False).encode("utf-8")
    index = {"version": 1, "source": {"sha256": hashlib.sha256(raw).hexdigest()}, "total": 5,
             "categories": [{"id": category, "title": category, "file": category + ".json", "count": count}
                            for category, count in (("photography", 2), ("scene", 3))]}
    rules = {"version": 1, "excluded_ids": ["remove_a", "remove_b"],
             "category_overrides": {"moved": "photography"},
             "title_overrides": {"moved": {"title": "保留的摄影", "title_en": "Retained Photography"}}}
    for name, payload in {"index.json": index, "curation.json": rules,
                          "photography.json": {"old": "photo"}, "scene.json": {"old": "scene"}}.items():
        (tmp_path / name).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return tmp_path, raw, upstream, rules


def test_importer_applies_offline_curation_and_reimport_is_identical(import_fixture):
    directory, raw, upstream, rules = import_fixture
    original = {item["id"]: importer.normalize(item) for item in upstream}
    expected = {
        "keep_photo": ("photography", original["keep_photo"]),
        "keep_scene": ("scene", original["keep_scene"]),
        "moved": ("photography", {**original["moved"], **rules["title_overrides"]["moved"]}),
    }
    before_rules = (directory / "curation.json").read_bytes()
    result = importer.import_snapshot(raw, directory)
    assert result == {"total": 3, "categories": {"photography": 2, "scene": 1}}
    index = json.loads((directory / "index.json").read_text(encoding="utf-8"))
    assert index["total"] == 3
    assert index["source"]["sha256"] == hashlib.sha256(raw).hexdigest()
    actual = {}
    for category in index["categories"]:
        data = json.loads((directory / category["file"]).read_text(encoding="utf-8"))
        assert data["version"] == 1 and data["category"] == category["id"]
        assert len(data["items"]) == category["count"]
        assert [item["id"] for item in data["items"]] == sorted(item["id"] for item in data["items"])
        actual.update({item["id"]: (category["id"], item) for item in data["items"]})
    assert actual == expected
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert importer.import_snapshot(raw, directory) == result
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    assert (directory / "curation.json").read_bytes() == before_rules


@pytest.mark.parametrize("corruption,error", [
    ("version", "schema or version"), ("boolean_version", "schema or version"),
    ("missing_field", "schema or version"), ("extra_field", "schema or version"),
    ("root_list", "schema or version"), ("excluded_type", "rule types"),
    ("excluded_item", "rule types"), ("empty_id", "rule types"),
    ("category_type", "rule types"), ("title_type", "rule types"),
    ("duplicate_id", "duplicate excluded"), ("unknown_excluded", "unknown curation ids"),
    ("unknown_category_id", "unknown curation ids"), ("unknown_title_id", "unknown curation ids"),
    ("invalid_category", "invalid curation category"), ("category_value_type", "invalid curation category"),
    ("excluded_category_override", "cannot have overrides"), ("excluded_title_override", "cannot have overrides"),
    ("incomplete_titles", "incomplete curation title"), ("blank_title", "incomplete curation title"),
    ("title_value_type", "incomplete curation title"), ("extra_title_field", "incomplete curation title"),
    ("titles_not_object", "incomplete curation title"),
    ("duplicate_key", "duplicate curation key"), ("duplicate_title_key", "duplicate curation key"),
    ("empty_final_category", "empty category"),
])
def test_invalid_curation_never_writes_any_output(import_fixture, corruption, error):
    directory, raw, _, rules = import_fixture
    if corruption == "version":
        rules["version"] = 2
    elif corruption == "boolean_version":
        rules["version"] = True
    elif corruption == "missing_field":
        del rules["title_overrides"]
    elif corruption == "extra_field":
        rules["weight"] = 1
    elif corruption == "root_list":
        rules = []
    elif corruption == "excluded_type":
        rules["excluded_ids"] = "remove_a"
    elif corruption == "excluded_item":
        rules["excluded_ids"].append([])
    elif corruption == "empty_id":
        rules["excluded_ids"].append(" ")
    elif corruption == "category_type":
        rules["category_overrides"] = []
    elif corruption == "title_type":
        rules["title_overrides"] = []
    elif corruption == "duplicate_id":
        rules["excluded_ids"].append("remove_a")
    elif corruption == "unknown_excluded":
        rules["excluded_ids"].append("unknown")
    elif corruption == "unknown_category_id":
        rules["category_overrides"]["unknown"] = "photography"
    elif corruption == "unknown_title_id":
        rules["title_overrides"]["unknown"] = {"title": "标题", "title_en": "Title"}
    elif corruption == "invalid_category":
        rules["category_overrides"]["moved"] = "unknown"
    elif corruption == "category_value_type":
        rules["category_overrides"]["moved"] = []
    elif corruption == "excluded_category_override":
        rules["category_overrides"]["remove_a"] = "photography"
    elif corruption == "excluded_title_override":
        rules["title_overrides"]["remove_b"] = {"title": "标题", "title_en": "Title"}
    elif corruption == "incomplete_titles":
        del rules["title_overrides"]["moved"]["title_en"]
    elif corruption == "blank_title":
        rules["title_overrides"]["moved"]["title"] = " "
    elif corruption == "title_value_type":
        rules["title_overrides"]["moved"]["title_en"] = None
    elif corruption == "extra_title_field":
        rules["title_overrides"]["moved"]["prompt"] = "must not rewrite"
    elif corruption == "titles_not_object":
        rules["title_overrides"]["moved"] = "Title"
    elif corruption == "empty_final_category":
        rules["excluded_ids"].append("keep_scene")
    content = json.dumps(rules, ensure_ascii=False)
    if corruption == "duplicate_key":
        content = content.replace('"moved": "photography"', '"moved": "scene", "moved": "photography"')
    elif corruption == "duplicate_title_key":
        content = content.replace('"title_en":', '"title_en": "duplicate", "title_en":')
    (directory / "curation.json").write_text(content, encoding="utf-8")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises(ValueError, match=error):
        importer.import_snapshot(raw, directory)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


def test_missing_curation_does_not_silently_restore_excluded_items(import_fixture):
    directory, raw, _, _ = import_fixture
    (directory / "curation.json").unlink()
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises(FileNotFoundError, match="curation.json"):
        importer.import_snapshot(raw, directory)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


@pytest.mark.parametrize("corruption,error", [
    ("not_list", "nonempty array"), ("empty", "nonempty array"),
    ("non_object", "must be an object"), ("duplicate", "duplicate id"),
    ("empty_prompt", "missing prompt"),
])
def test_invalid_upstream_never_writes_any_output(import_fixture, corruption, error):
    directory, _, upstream, _ = import_fixture
    if corruption == "not_list":
        upstream = {}
    elif corruption == "empty":
        upstream = []
    elif corruption == "non_object":
        upstream.append("not an object")
    elif corruption == "duplicate":
        upstream.append(upstream[0])
    elif corruption == "empty_prompt":
        upstream[-1]["prompt"] = " "
    raw = json.dumps(upstream, ensure_ascii=False).encode("utf-8")
    path = directory / "index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    index["source"]["sha256"] = hashlib.sha256(raw).hexdigest()
    path.write_text(json.dumps(index), encoding="utf-8")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises(ValueError, match=error):
        importer.import_snapshot(raw, directory)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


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
    for path in (ROOT / "README.md", ROOT / "docs/COMMANDS.md", pool.DATA_PATH / "README.md"):
        text = path.read_text(encoding="utf-8")
        assert "4282" in text and "2369" in text and "1913" in text
        assert "水仙" in text
    assert "水仙" in quick and "水仙" in full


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
    assert "data/random_image/curation.json" in files
    assert "data/random_image/curation.json" in checks.APPROVED_RUNTIME_ADDITIONS
    assert "data/random_image/curation.json" in checks.REQUIRED_FILES
    assert all(f"data/random_image/{category.file}" in files for category in pool.random_image_categories())
