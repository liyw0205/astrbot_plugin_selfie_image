"""Additional browser sources survive pinned upstream regeneration."""

import hashlib
import json

import pytest

from astrbot_plugin_selfie_image.scripts import import_image_prompt_hub as importer


def source_fingerprint(rows):
    return hashlib.sha256(json.dumps(
        sorted(rows, key=lambda row: row["id"]), ensure_ascii=False,
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


@pytest.fixture
def additional_fixture(tmp_path):
    upstream = [
        {"id": "base_photo", "title": "Street", "prompt": "original photo", "nativeCategory": "photography"},
        {"id": "base_scene", "title": "Moon", "prompt": "original scene", "nativeCategory": "scene"},
        {"id": "excluded", "title": "Removed", "prompt": "removed advertising", "nativeCategory": "scene"},
    ]
    raw = json.dumps(upstream).encode("utf-8")
    rows = [{"category": category, "author": "", "prompt": prompt, "title_en": "", "id": item_id, "title": title}
            for category, item_id, title, prompt in (
                ("photography", "qqsrc_1", "New Photo", "new photographic idea"),
                ("scene", "qqsrc_2", "New Scene", "new scene idea"),
            )]
    source = {"name": "qqsrc", "url": "https://prompt.qqsrc.com/", "collected_date": "2026-12-06",
              "asset_version": "73", "id_prefix": "qqsrc_", "count": 2, "sha256": source_fingerprint(rows)}
    index = {"version": 1, "source": {"sha256": hashlib.sha256(raw).hexdigest()},
             "additional_sources": [source], "total": 4,
             "categories": [{"id": category, "title": category, "file": category + ".json", "count": 2}
                            for category in ("photography", "scene")]}
    rules = {"version": 1, "excluded_ids": ["excluded"], "category_overrides": {}, "title_overrides": {}}
    for category, base, row in zip(index["categories"], upstream, rows):
        items = [importer.normalize(base), {key: value for key, value in row.items() if key != "category"}]
        (tmp_path / category["file"]).write_text(json.dumps(
            {"version": 1, "category": category["id"], "items": items}), encoding="utf-8")
    (tmp_path / "index.json").write_text(json.dumps(index), encoding="utf-8")
    (tmp_path / "curation.json").write_text(json.dumps(rules), encoding="utf-8")
    return tmp_path, raw, rows


def test_reimport_preserves_additional_sources_and_is_identical(additional_fixture):
    directory, raw, rows = additional_fixture
    before_source = json.loads((directory / "index.json").read_text())["additional_sources"]
    result = importer.import_snapshot(raw, directory)
    assert result == {"total": 4, "categories": {"photography": 2, "scene": 2}}
    index = json.loads((directory / "index.json").read_text())
    assert index["additional_sources"] == before_source
    assert index["source"]["sha256"] == hashlib.sha256(raw).hexdigest()
    actual = [dict(category=category["id"], **item) for category in index["categories"]
              for item in json.loads((directory / category["file"]).read_text())["items"]
              if item["id"].startswith("qqsrc_")]
    assert sorted(actual, key=lambda row: row["id"]) == rows
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert importer.import_snapshot(raw, directory) == result
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


def test_curated_additional_snapshot_does_not_restore_removed_rows(additional_fixture):
    directory, raw, rows = additional_fixture
    index_path = directory / "index.json"
    index = json.loads(index_path.read_text())
    path = directory / "photography.json"
    payload = json.loads(path.read_text())
    payload["items"] = [item for item in payload["items"] if item["id"] != "qqsrc_1"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    index["categories"][0]["count"] -= 1
    index["total"] -= 1
    index_path.write_text(json.dumps(index), encoding="utf-8")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises(ValueError, match="count or SHA-256 mismatch"):
        importer.import_snapshot(raw, directory)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before

    index["additional_sources"][0]["count"] = 1
    index["additional_sources"][0]["sha256"] = source_fingerprint(rows[1:])
    index_path.write_text(json.dumps(index), encoding="utf-8")
    expected = {"total": 3, "categories": {"photography": 1, "scene": 2}}
    assert importer.import_snapshot(raw, directory) == expected
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    assert importer.import_snapshot(raw, directory) == expected
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    assert importer.load_additional_prompts(index, directory) == {
        "qqsrc_2": ("scene", {key: value for key, value in rows[1].items() if key != "category"}),
    }


@pytest.mark.parametrize("corruption", ["hash", "count", "missing_file", "body", "category", "extra_field"])
def test_damaged_additional_source_never_writes_output(additional_fixture, corruption):
    directory, raw, _ = additional_fixture
    index_path = directory / "index.json"
    index = json.loads(index_path.read_text())
    path = directory / "photography.json"
    payload = json.loads(path.read_text())
    if corruption == "hash":
        index["additional_sources"][0]["sha256"] = "0" * 64
    elif corruption == "count":
        index["additional_sources"][0]["count"] = 3
    elif corruption == "missing_file":
        path.unlink()
    elif corruption == "body":
        payload["items"][1]["prompt"] += " changed"
    elif corruption == "category":
        payload["category"] = "scene"
    elif corruption == "extra_field":
        payload["items"][1]["source"] = "removed field"
    if path.exists():
        path.write_text(json.dumps(payload), encoding="utf-8")
    index_path.write_text(json.dumps(index), encoding="utf-8")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises((ValueError, FileNotFoundError)):
        importer.import_snapshot(raw, directory)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


@pytest.mark.parametrize("prompt", ["original photo", "removed advertising", "new scene idea", "  original\nphoto  "])
def test_duplicate_body_including_excluded_upstream_never_reenters(additional_fixture, prompt):
    directory, raw, rows = additional_fixture
    rows[0]["prompt"] = prompt
    path = directory / "photography.json"
    payload = json.loads(path.read_text())
    payload["items"][1]["prompt"] = prompt
    path.write_text(json.dumps(payload), encoding="utf-8")
    index_path = directory / "index.json"
    index = json.loads(index_path.read_text())
    index["additional_sources"][0]["sha256"] = source_fingerprint(rows)
    index_path.write_text(json.dumps(index), encoding="utf-8")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises(ValueError, match="duplicate prompt"):
        importer.import_snapshot(raw, directory)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


@pytest.mark.parametrize("corruption", [
    "source_array", "source_object", "prefix", "duplicate_prefix", "boolean_count", "zero_count", "hash_format",
    "path", "boolean_version", "duplicate_id", "missing_title", "blank_title", "non_string_prompt",
])
def test_invalid_additional_schema_never_writes_output(additional_fixture, corruption):
    directory, raw, _ = additional_fixture
    index_path = directory / "index.json"
    index = json.loads(index_path.read_text())
    path = directory / "photography.json"
    payload = json.loads(path.read_text())
    source = index["additional_sources"][0]
    if corruption == "source_array":
        index["additional_sources"] = {}
    elif corruption == "source_object":
        index["additional_sources"] = [None]
    elif corruption == "prefix":
        source["id_prefix"] = "../"
    elif corruption == "duplicate_prefix":
        index["additional_sources"].append(dict(source))
    elif corruption == "boolean_count":
        source["count"] = True
    elif corruption == "zero_count":
        source["count"] = 0
    elif corruption == "hash_format":
        source["sha256"] = "invalid"
    elif corruption == "path":
        index["categories"][0]["file"] = "../index.json"
    elif corruption == "boolean_version":
        payload["version"] = True
    elif corruption == "duplicate_id":
        payload["items"].append(dict(payload["items"][1]))
        index["categories"][0]["count"] += 1
    elif corruption == "missing_title":
        del payload["items"][1]["title"]
    elif corruption == "blank_title":
        payload["items"][1]["title"] = " "
    elif corruption == "non_string_prompt":
        payload["items"][1]["prompt"] = 2
    path.write_text(json.dumps(payload), encoding="utf-8")
    index_path.write_text(json.dumps(index), encoding="utf-8")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises(ValueError):
        importer.import_snapshot(raw, directory)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


def test_duplicate_id_across_sources_never_writes_output(additional_fixture):
    directory, raw, _ = additional_fixture
    upstream = json.loads(raw)
    upstream[0]["id"] = "qqsrc_1"
    raw = json.dumps(upstream).encode("utf-8")
    index_path = directory / "index.json"
    index = json.loads(index_path.read_text())
    index["source"]["sha256"] = hashlib.sha256(raw).hexdigest()
    index_path.write_text(json.dumps(index), encoding="utf-8")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises(ValueError, match="duplicate id across sources"):
        importer.import_snapshot(raw, directory)
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
