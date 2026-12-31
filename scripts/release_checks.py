"""Standard-library-only contracts and packaging helpers for release gates."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Iterable


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_NAME = "astrbot_plugin_selfie_image"
MAX_FILE_BYTES = 2 * 1024 * 1024
# Generic and NAI prompt libraries make the validated runtime tree about 18 MiB.
MAX_UNCOMPRESSED_BYTES = 20 * 1024 * 1024
MAX_ARCHIVE_BYTES = 6 * 1024 * 1024
MODULE_DIRS = frozenset({"core", "cos", "features", "generation", "nai", "prompts", "studio", "tasks", "webui"})
DATA_DIRS = frozenset({"common", "group", "legs", "nai", "persona", "schedule", "studio"})
RANDOM_IMAGE_DATA_FILES = frozenset({
    "data/random_image/README.md", "data/random_image/index.json", "data/random_image/curation.json",
    *(f"data/random_image/{category}.json" for category in (
        "photography", "character", "scene", "historical", "illustration", "anime",
        "3d", "poster", "infographic", "product", "brand", "architecture", "ui", "document", "other",
    )),
})
RANDOM_NAI_DATA_FILES = frozenset()
ROOT_FILES = frozenset({
    "__init__.py", "main.py", "metadata.yaml", "_conf_schema.json", "requirements.txt",
    "README.md", "CHANGELOG.md", "LICENSE", "LICENSE.md", "LICENSE.txt", "logo.png",
})
PAGE_FILES = frozenset({"pages/dashboard/index.html", "pages/dashboard/_page.json"})
CHANGELOG_ARCHIVES = frozenset({
    "data/CHANGELOG_1.9.md", "data/CHANGELOG_1.8.md",
    "data/CHANGELOG_1.7.md", "data/CHANGELOG_HISTORY.md",
})
DOCUMENTATION_FILES = frozenset({
    "docs/README.md", "docs/COMMANDS.md", "docs/APPEARANCE.md",
    "docs/DASHBOARD.md", "docs/MODELS.md",
})
# Deliberately adopted runtime sources may be checked before their first commit.
# No other untracked file is eligible for a release archive.
APPROVED_RUNTIME_ADDITIONS = frozenset({
    "core/media_memory.py",
    "core/nai_seed.py",
    "core/prompt_pack.py",
    "generation/record_cache.py",
    *CHANGELOG_ARCHIVES,
    *DOCUMENTATION_FILES,
    "nai/random_prompts.py",
    "nai/nsfw_pack.py",
    "nai/size.py",
    "prompts/random_image_pool.py",
    "generation/recent_image_records.py",
    "generation/record_metrics.py",
    "generation/web_test_workflow.py",
    "generation/counted_workflow.py",
    "generation/image_command_service.py",
    "generation/image_prompt_service.py",
    "generation/runtime_service.py",
    "generation/task_service.py",
    "generation/request_identity.py",
    "generation/retry_plan.py",
    "generation/forward_materials.py",
    "generation/reverse_material_service.py",
    "generation/anima_prompt.py",
    "generation/anima_character_db.py",
    "generation/identity_roles.py",
    "generation/image_intent_gate.py",
    "generation/image_recall.py",
    "generation/selfie_batch_workflow.py",
    "generation/selfie_workflow.py",
    "generation/help_poster.py",
    "generation/preview_hidden.py",
    "core/async_compat.py",
    "core/gif_animation.py",
    "core/persistent_store.py",
    "webui/controllers.py",
    "webui/prompt_controller.py",
    "webui/random_prompt_catalog.py",
    "webui/nai_prompt_catalog.py",
    "features/backup_manager.py",
    "features/backup_web_service.py",
    "features/selfie_profile_web_service.py",
    "features/archive_transfer.py",
    "features/identity_pool.py",
    "data/persona/builtin_personas.json",
    "data/legs/combo_presets.json",
    "data/legs/capture_profiles.json",
    "data/legs/capture_styles.json",
    "data/legs/hosiery_styles.json",
    "data/legs/leg_accessories.json",
    "data/legs/poses.json",
    "data/legs/prompt_rules.json",
    "data/legs/random_leg_details.json",
    "data/legs/scene_states.json",
    "data/legs/scenes.json",
    "data/legs/preserve_prompts.json",
    "data/legs/pool_reference_prompts.json",
    "data/legs/wear_prompts.json",
    "data/legs/wear_labels.json",
})
REQUIRED_FILES = frozenset({
    "__init__.py", "main.py", "metadata.yaml", "_conf_schema.json", "requirements.txt",
    "README.md", "CHANGELOG.md", "logo.png",
    *CHANGELOG_ARCHIVES,
    "webui/index_fallback.py", "core/constants.py",
    "webui/random_prompt_catalog.py",
    "webui/nai_prompt_catalog.py",
    "data/common/selfie_snapshots.json", "data/group/compositions.json",
    "data/legs/prompt_rules.json", "data/legs/poses.json", "data/legs/scenes.json",
    "data/legs/scene_states.json", "data/legs/capture_styles.json", "data/legs/views.json",
    "data/legs/outfits.json", "data/legs/capture_profiles.json",
    "data/legs/preserve_prompts.json", "data/legs/pool_reference_prompts.json",
    "data/legs/wear_prompts.json", "data/legs/wear_labels.json",
    "data/legs/hosiery_styles.json", "data/legs/leg_accessories.json",
    "data/legs/random_leg_details.json", "data/legs/combo_presets.json",
    "data/schedule/prompt_pools.json",
    "nai/random_prompts.py", "nai/size.py",
    "data/studio/builtin_prompts.json",
    "features/identity_pool.py", "data/persona/builtin_personas.json",
    "prompts/random_image_pool.py",
    *(f"{name}/__init__.py" for name in MODULE_DIRS),
    *PAGE_FILES,
})
PERIODS = frozenset({"morning", "noon", "afternoon", "evening", "night", "late_night"})


class ReleaseCheckError(RuntimeError):
    """A release input or generated artifact violates a repository contract."""


def git_files(root: Path = ROOT) -> set[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, stdout=subprocess.PIPE,
    )
    return {item for item in result.stdout.decode("utf-8").split("\0") if item}


def _git_output(root: Path, *args: str) -> str:
    """Return one trimmed git query result or a release-facing error."""

    try:
        result = subprocess.run(
            ["git", *args], cwd=root, check=True, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.decode("utf-8", errors="replace").strip()
        raise ReleaseCheckError(f"git {' '.join(args)} failed: {detail or exc.returncode}") from exc
    return result.stdout.decode("utf-8", errors="replace").strip()


def validate_tag_checkout(root: Path = ROOT, tag: str = "") -> str:
    """Require a clean checkout whose HEAD is exactly the tagged commit."""

    version = validate_tag_version(root, tag)
    dirty = _git_output(root, "status", "--porcelain", "--untracked-files=normal")
    if dirty:
        first_line = dirty.splitlines()[0]
        raise ReleaseCheckError(
            f"release tag {tag!r} requires a clean worktree: {first_line}"
        )
    tag_commit = _git_output(root, "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
    head_commit = _git_output(root, "rev-parse", "HEAD")
    if tag_commit != head_commit:
        raise ReleaseCheckError(
            f"release tag {tag!r} points to {tag_commit[:12]}, but HEAD is {head_commit[:12]}"
        )
    return version


EXTERNAL_DATA_PREFIXES = ("data/cos/", "data/random_image/", "data/nai/")


def runtime_path(name: str) -> bool:
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in name:
        return False
    if any(part.startswith(".") or part in {"__pycache__", "research", "status-preview"} for part in path.parts):
        return False
    if any(name.startswith(prefix) for prefix in EXTERNAL_DATA_PREFIXES):
        return False
    if name in ROOT_FILES or name in PAGE_FILES or name in CHANGELOG_ARCHIVES or name in DOCUMENTATION_FILES:
        return True
    if path.parts[0] in MODULE_DIRS:
        return path.suffix == ".py"
    if path.parts[0] == "data" and len(path.parts) >= 3 and path.parts[1] in DATA_DIRS:
        return path.suffix in {".json", ".md"}
    return path.parts[0] == "assets" and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".ttf", ".ttc", ".otf"}


def source_file(root: Path, name: str) -> Path:
    path = root / name
    if not runtime_path(name):
        raise ReleaseCheckError(f"file is outside the runtime release allowlist: {name}")
    if any((root / relative).is_symlink() for relative in (PurePosixPath(name), *PurePosixPath(name).parents)):
        raise ReleaseCheckError(f"release inputs must not be symlinks: {name}")
    if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        raise ReleaseCheckError(f"release input is missing or escapes the project: {name}")
    return path


def release_files(root: Path = ROOT, *, tracked: Iterable[str] | None = None) -> list[str]:
    candidates = set(git_files(root) if tracked is None else tracked)
    candidates.update(name for name in APPROVED_RUNTIME_ADDITIONS if (root / name).is_file())
    selected = sorted(name for name in candidates if runtime_path(name) and (root / name).is_file())
    missing = REQUIRED_FILES.difference(selected)
    if missing:
        raise ReleaseCheckError(f"required release files are missing: {', '.join(sorted(missing))}")
    for name in selected:
        source_file(root, name)
    validate_runtime_imports(root, selected)
    return selected


def validate_runtime_imports(root: Path, names: Iterable[str]) -> None:
    """Reject archives that silently omit a newly introduced local module."""

    included = set(names)

    def require_module(parts: tuple[str, ...], importer: str) -> None:
        module = PurePosixPath(*parts)
        choices = {f"{module}.py", str(module / "__init__.py")} if parts else {"__init__.py"}
        if not choices.intersection(included):
            raise ReleaseCheckError(f"{importer}: local import omitted from release manifest: {'.'.join(parts)}")

    for name in sorted(included):
        if not name.endswith(".py"):
            continue
        tree = ast.parse((root / name).read_text(encoding="utf-8"), filename=name)
        parent = PurePosixPath(name).parent.parts
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            if node.level > len(parent) + 1:
                raise ReleaseCheckError(f"{name}: relative import escapes the plugin package")
            base = parent[:len(parent) - node.level + 1]
            parts = base + tuple((node.module or "").split(".")) if node.module else base
            require_module(parts, name)
            if node.module is None:
                for alias in node.names:
                    candidate = PurePosixPath(*base, alias.name)
                    if (root / f"{candidate}.py").is_file() or (root / candidate / "__init__.py").is_file():
                        require_module(base + (alias.name,), name)


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not value:
        raise ReleaseCheckError(f"{label}: expected a nonempty object")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReleaseCheckError(f"{label}: expected a nonempty string")
    return value


def _list(value: Any, label: str, *, nonempty: bool = True) -> list[Any]:
    if not isinstance(value, list) or (nonempty and not value):
        raise ReleaseCheckError(f"{label}: expected {'a nonempty' if nonempty else 'an'} array")
    return value


def _rows(value: Any, label: str, fields: tuple[str, ...] = ("id", "title", "prompt")) -> list[dict[str, Any]]:
    seen: set[str] = set()
    rows = _list(value, label)
    for index, row in enumerate(rows):
        row_label = f"{label}[{index}]"
        _object(row, row_label)
        for field in fields:
            _text(row.get(field), f"{row_label}.{field}")
        identity = row[fields[0]]
        if identity in seen:
            raise ReleaseCheckError(f"{row_label}: duplicate {fields[0]} {identity}")
        seen.add(identity)
    return rows


def _fields(data: dict[str, Any], name: str, fields: set[str]) -> None:
    expected = fields | {"version"}
    if set(data) != expected:
        missing = sorted(expected.difference(data))
        extra = sorted(set(data).difference(expected))
        raise ReleaseCheckError(f"{name}: category fields mismatch (missing={missing}, extra={extra})")


def _version(data: dict[str, Any], key: str, name: str) -> None:
    if type(data.get(key)) is not int or data[key] != 1:
        raise ReleaseCheckError(f"{name}.{key}: expected supported version 1")


def validate_json_contract(name: str, data: Any) -> None:
    """Check required fields used by the current bundled-data readers."""

    if name not in {"_conf_schema.json", "pages/dashboard/_page.json"} and not name.startswith("data/"):
        return
    if name == "data/persona/builtin_personas.json":
        seen: set[str] = set()
        for index, row in enumerate(_list(data, name)):
            row = _object(row, f"{name}[{index}]")
            persona_name = _text(row.get("name"), f"{name}[{index}].name")
            _text(row.get("prompt"), f"{name}[{index}].prompt")
            if persona_name in seen:
                raise ReleaseCheckError(f"{name}[{index}]: duplicate persona name {persona_name}")
            seen.add(persona_name)
        return
    _object(data, name)
    if name == "_conf_schema.json":
        web = _object(data.get("web"), f"{name}.web")
        if web.get("type") != "object":
            raise ReleaseCheckError(f"{name}.web.type: expected object")
        items = _object(web.get("items"), f"{name}.web.items")
        for field, kind, value_type in (("enable", "bool", bool), ("host", "string", str), ("port", "int", int), ("token", "string", str)):
            item = _object(items.get(field), f"{name}.web.items.{field}")
            _text(item.get("description"), f"{name}.web.items.{field}.description")
            if item.get("type") != kind or type(item.get("default")) is not value_type:
                raise ReleaseCheckError(f"{name}.web.items.{field}: type/default mismatch")
        return
    if name == "pages/dashboard/_page.json":
        for field in ("title", "description"):
            localized = _object(data.get(field), f"{name}.{field}")
            for locale in ("zh-CN", "en-US"):
                _text(localized.get(locale), f"{name}.{field}.{locale}")
        return
    if not name.startswith("data/"):
        return
    _version(data, "schema_version" if name.startswith("data/cos/") else "version", name)
    if name == "data/cos/looks/index.json":
        for index, row in enumerate(_list(data.get("files"), f"{name}.files")):
            row = _object(row, f"{name}.files[{index}]")
            _text(row.get("cos_type"), f"{name}.files[{index}].cos_type")
            filename = _text(row.get("file"), f"{name}.files[{index}].file")
            if PurePosixPath(filename).name != filename or not filename.endswith(".json"):
                raise ReleaseCheckError(f"{name}: unsafe catalog filename {filename}")
            if type(row.get("count")) is not int or row["count"] < 1:
                raise ReleaseCheckError(f"{name}: invalid count for {filename}")
        for value in _list(data.get("order"), f"{name}.order"):
            _text(value, f"{name}.order")
    elif name.startswith("data/cos/looks/"):
        _text(data.get("cos_type"), f"{name}.cos_type")
        _rows(data.get("items"), f"{name}.items", ("id", "title", "prompt", "cos_type"))
    elif name == "data/cos/_legacy_groups.json":
        for key, values in _object(data.get("groups"), f"{name}.groups").items():
            for value in _list(values, f"{name}.groups.{key}"):
                _text(value, f"{name}.groups.{key}")
    elif name.startswith("data/cos/"):
        for key, row in _object(data.get("items"), f"{name}.items").items():
            row = _object(row, f"{name}.items.{key}")
            _text(row.get("title") or row.get("label"), f"{name}.items.{key}.title")
            for field in (("scene_id", "pose_id") if name.endswith("_combinations.json") else ("prompt",)):
                _text(row.get(field), f"{name}.items.{key}.{field}")
    elif name == "data/common/selfie_snapshots.json":
        for item in _list(data.get("items"), f"{name}.items"):
            _text(item, f"{name}.items")
    elif name in {"data/group/compositions.json", "data/studio/builtin_prompts.json"}:
        rows = _rows(data.get("items"), f"{name}.items")
        if name.startswith("data/studio/"):
            for row in rows:
                for item in _list(row.get("templates"), f"{name}.{row['id']}.templates", nonempty=False):
                    _text(item, f"{name}.{row['id']}.templates")
                if "global" in row and not isinstance(row["global"], bool):
                    raise ReleaseCheckError(f"{name}.{row['id']}.global: expected bool")
    elif name == "data/legs/views.json":
        _fields(data, name, {"views"})
        _rows(data.get("views"), f"{name}.views", ("id", "title", "prompt", "camera", "direction", "elevation"))
    elif name == "data/legs/prompt_rules.json":
        _fields(data, name, {
            "proportion_guard", "framing", "anatomy_rule", "hosiery_rule", "camera_framings",
            "full_framing", "crop_modes", "reference_rules", "scene_rule", "appearance_prompts",
        })
        for field in ("framing", "anatomy_rule", "hosiery_rule", "full_framing", "scene_rule"):
            _text(data.get(field), f"{name}.{field}")
        for field in ("camera_framings", "crop_modes", "reference_rules", "appearance_prompts"):
            _object(data.get(field), f"{name}.{field}")
        if type(data.get("proportion_guard")) is not bool:
            raise ReleaseCheckError(f"{name}.proportion_guard: expected bool")
    elif name == "data/legs/poses.json":
        _fields(data, name, {"poses"})
        _rows(data.get("poses"), f"{name}.poses")
    elif name == "data/legs/scenes.json":
        _fields(data, name, {"scenes"})
        _rows(data.get("scenes"), f"{name}.scenes")
    elif name == "data/legs/scene_states.json":
        _fields(data, name, {"scene_state_probability", "scene_states"})
        if type(data.get("scene_state_probability")) not in (int, float) or not 0 <= data["scene_state_probability"] <= 1:
            raise ReleaseCheckError(f"{name}.scene_state_probability: expected number from 0 to 1")
        _rows(data.get("scene_states"), f"{name}.scene_states")
    elif name == "data/legs/capture_styles.json":
        _fields(data, name, {"capture_styles"})
        _rows(data.get("capture_styles"), f"{name}.capture_styles")
    elif name == "data/legs/outfits.json":
        _fields(data, name, {"outfits"})
        _rows(data.get("outfits"), f"{name}.outfits")
    elif name == "data/legs/capture_profiles.json":
        _fields(data, name, {"capture_profiles"})
        profiles = _object(data.get("capture_profiles"), f"{name}.capture_profiles")
        for profile_id, profile in profiles.items():
            _object(profile, f"{name}.capture_profiles.{profile_id}")
            _text(profile.get("coverage_prompt"), f"{name}.capture_profiles.{profile_id}.coverage_prompt")
    elif name == "data/legs/preserve_prompts.json":
        _fields(data, name, {"preserve_prompts"})
        for key, value in _object(data.get("preserve_prompts"), f"{name}.preserve_prompts").items():
            _text(value, f"{name}.preserve_prompts.{key}")
    elif name == "data/legs/pool_reference_prompts.json":
        _fields(data, name, {"pool_reference_prompts"})
        values = _object(data.get("pool_reference_prompts"), f"{name}.pool_reference_prompts")
        for locale in ("zh", "en"):
            _text(values.get(locale), f"{name}.pool_reference_prompts.{locale}")
    elif name == "data/legs/wear_prompts.json":
        _fields(data, name, {"wear_prompts"})
        for key, value in _object(data.get("wear_prompts"), f"{name}.wear_prompts").items():
            _text(value, f"{name}.wear_prompts.{key}")
    elif name == "data/legs/wear_labels.json":
        _fields(data, name, {"wear_labels"})
        for key, value in _object(data.get("wear_labels"), f"{name}.wear_labels").items():
            _text(value, f"{name}.wear_labels.{key}")
    elif name == "data/legs/hosiery_styles.json":
        _fields(data, name, {"hosiery_styles"})
        _rows(data.get("hosiery_styles"), f"{name}.hosiery_styles")
    elif name == "data/legs/leg_accessories.json":
        _fields(data, name, {"leg_accessories"})
        _rows(data.get("leg_accessories"), f"{name}.leg_accessories")
    elif name == "data/legs/random_leg_details.json":
        _fields(data, name, {"random_leg_details"})
        _rows(data.get("random_leg_details"), f"{name}.random_leg_details")
    elif name == "data/legs/combo_presets.json":
        _fields(data, name, {"combos"})
        _rows(data.get("combos"), f"{name}.combos", ("id", "title"))
    elif name in RANDOM_NAI_DATA_FILES:
        expected_model = "nai4.5" if "random_nai45_" in name else "nai5"
        rows = _rows(data.get("items"), f"{name}.items", ("id", "title", "positive"))
        if data.get("model") != expected_model or type(data.get("count")) is not int or data["count"] != len(rows):
            raise ReleaseCheckError(f"{name}: model/count mismatch")
        for row in rows:
            if not isinstance(row.get("negative"), str):
                raise ReleaseCheckError(f"{name}: negative must be a string")
            for character in _list(row.get("character_prompts"), name, nonempty=False):
                if not isinstance(character, dict) or any(not isinstance(character.get(key), str) for key in ("label", "prompt", "negative")):
                    raise ReleaseCheckError(f"{name}: invalid character prompt")
            source = _object(row.get("source"), f"{name}.source")
            if any(not isinstance(source.get(key), str) for key in ("author", "collection", "entry_id")):
                raise ReleaseCheckError(f"{name}: invalid prompt source")
    elif name == "data/nai/artist_presets.json":
        if not isinstance(data.get("default_artist", ""), str):
            raise ReleaseCheckError(f"{name}.default_artist: must be a string")
        for field in ("quality_prompt", "translation_template"):
            _text(data.get(field), f"{name}.{field}")
        _rows(data.get("presets"), f"{name}.presets", ("name", "prompt"))
    elif name == "data/nai/reference.json":
        _text(data.get("resolve_template"), f"{name}.resolve_template")
        for item in _list(data.get("control_tags"), f"{name}.control_tags"):
            _text(item, f"{name}.control_tags")
    elif name == "data/schedule/prompt_pools.json":
        daily = _object(data.get("daily"), f"{name}.daily")
        for field in ("scene_variants", "action_variants"):
            values = _object(daily.get(field), f"{name}.daily.{field}")
            if set(values) != PERIODS:
                raise ReleaseCheckError(f"{name}.daily.{field}: must cover all six periods")
            for period, items in values.items():
                for item in _list(items, f"{name}.daily.{field}.{period}"):
                    _text(item, f"{name}.daily.{field}.{period}")
        routes = _rows(daily.get("schedule_routes"), f"{name}.daily.schedule_routes", ("id", "theme"))
        for route in routes:
            events = _object(route.get("events"), f"{name}.{route['id']}.events")
            if set(events) != PERIODS:
                raise ReleaseCheckError(f"{name}.{route['id']}.events: must cover all six periods")
            for period, event in events.items():
                _object(event, f"{name}.{route['id']}.{period}")
                for field in ("status", "scene", "action"):
                    _text(event.get(field), f"{name}.{route['id']}.{period}.{field}")
        for field in ("extra_outfits", "mix_tops", "mix_bottoms", "one_piece_looks"):
            _list(daily.get(field), f"{name}.daily.{field}")
        for field in ("seed_choices", "fallback_outfits"):
            _object(daily.get(field), f"{name}.daily.{field}")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def validate_json_files(root: Path = ROOT, *, tracked: Iterable[str] | None = None) -> int:
    names = set(git_files(root) if tracked is None else tracked)
    names.update(name for name in APPROVED_RUNTIME_ADDITIONS if (root / name).is_file())
    payloads: dict[str, Any] = {}
    for name in sorted(item for item in names if item.endswith(".json") and (root / item).is_file()):
        try:
            data = json.loads((root / name).read_text(encoding="utf-8"), object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
            validate_json_contract(name, data)
        except (OSError, UnicodeError, ValueError, ReleaseCheckError) as exc:
            raise ReleaseCheckError(f"invalid JSON contract: {name}: {exc}") from exc
        payloads[name] = data
    return len(payloads)


def validate_versions(root: Path = ROOT) -> str:
    constants = ast.parse((root / "core/constants.py").read_text(encoding="utf-8"))
    values = [ast.literal_eval(node.value) for node in constants.body if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "PLUGIN_VERSION" for target in node.targets)]
    if len(values) != 1 or not isinstance(values[0], str) or not re.fullmatch(r"\d+\.\d+\.\d+", values[0]):
        raise ReleaseCheckError("core/constants.py: missing or ambiguous PLUGIN_VERSION")
    version = values[0]
    # These are deliberately anchored to current-version declarations, not
    # historical release mentions or examples elsewhere in the documents.
    patterns = {
        "metadata.yaml": r"^version:\s*['\"]?(\d+\.\d+\.\d+)['\"]?\s*$",
        "README.md": r"^- 当前稳定版：`(\d+\.\d+\.\d+)`\s*$",
        "CHANGELOG.md": r"^## (\d+\.\d+\.\d+) - \d{4}-\d{2}-\d{2}\s*$",
    }
    for name, pattern in patterns.items():
        matches = re.findall(pattern, (root / name).read_text(encoding="utf-8"), re.MULTILINE)
        if not matches or matches[0] != version or (name != "CHANGELOG.md" and len(matches) != 1):
            raise ReleaseCheckError(f"version mismatch: core/constants.py={version}, {name}={matches[:2]}")
    return version


def validate_tag_version(root: Path, tag: str) -> str:
    """Require a bare ``vMAJOR.MINOR.PATCH`` tag matching the release version."""

    match = re.fullmatch(r"v(\d+\.\d+\.\d+)", tag)
    if not match:
        raise ReleaseCheckError(
            f"release tag must match vMAJOR.MINOR.PATCH: {tag!r}"
        )
    version = validate_versions(root)
    tag_version = match.group(1)
    if tag_version != version:
        raise ReleaseCheckError(
            f"release tag/version mismatch: tag={tag!r}, plugin={version!r}"
        )
    return version


def build_artifact(root: Path, output: Path, names: Iterable[str]) -> dict[str, Any]:
    """Create and read back a deterministic ZIP from an already-approved list."""

    selected = list(names)
    if not selected or selected != sorted(set(selected)):
        raise ReleaseCheckError("artifact source list must be nonempty, sorted and unique")
    source: dict[str, bytes] = {}
    total_bytes = 0
    for name in selected:
        path = source_file(root, name)
        size = path.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ReleaseCheckError(f"release file exceeds {MAX_FILE_BYTES} bytes: {name} ({size})")
        total_bytes += size
        if total_bytes > MAX_UNCOMPRESSED_BYTES:
            raise ReleaseCheckError(f"release contents exceed {MAX_UNCOMPRESSED_BYTES} bytes")
        source[name] = path.read_bytes()
        if len(source[name]) != size:
            raise ReleaseCheckError(f"release source changed while reading: {name}")
    if output.exists():
        raise ReleaseCheckError(f"refusing to overwrite an existing release artifact: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, content in source.items():
            info = zipfile.ZipInfo(f"{PLUGIN_NAME}/{name}", date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    archive_bytes = output.stat().st_size
    if archive_bytes > MAX_ARCHIVE_BYTES:
        raise ReleaseCheckError(f"release ZIP exceeds {MAX_ARCHIVE_BYTES} bytes ({archive_bytes})")
    with zipfile.ZipFile(output) as archive:
        expected = [f"{PLUGIN_NAME}/{name}" for name in selected]
        if archive.namelist() != expected or archive.testzip() is not None:
            raise ReleaseCheckError("release ZIP content list or CRC differs from its source manifest")
        for name, content in source.items():
            if archive.read(f"{PLUGIN_NAME}/{name}") != content:
                raise ReleaseCheckError(f"release ZIP content differs from source: {name}")
    largest_name = max(selected, key=lambda name: len(source[name]))
    return {
        "files": len(selected), "uncompressed_bytes": total_bytes, "archive_bytes": archive_bytes,
        "largest_file": largest_name, "largest_file_bytes": len(source[largest_name]),
        "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
    }
