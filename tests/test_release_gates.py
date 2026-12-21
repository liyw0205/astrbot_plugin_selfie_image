"""Release gates reject incomplete inputs before emitting installable archives."""

from __future__ import annotations

import json
from io import BytesIO
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from astrbot_plugin_selfie_image.scripts import build_release, release_checks as checks
from astrbot_plugin_selfie_image.scripts import verify_release


def write(root: Path, name: str, content: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def version_fixture(root: Path) -> None:
    write(root, "core/constants.py", 'PLUGIN_VERSION = "1.2.3"\n')
    write(root, "metadata.yaml", "name: astrbot_plugin_selfie_image\nversion: 1.2.3\n")
    write(root, "README.md", "- 当前稳定版：`1.2.3`\nEarlier 1.0.0\n")
    write(root, "CHANGELOG.md", "# Changes\n\n## 1.2.3 - 2026-11-14\n\n## 1.2.2 - 2026-11-13\n")


def test_ci_workflow_runs_only_for_version_tags():
    workflow = (checks.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "on:\n  push:\n    tags:\n      - 'v*'" in workflow
    assert "release-tag:" in workflow
    assert "check_release.py --expected-tag \"${GITHUB_REF_NAME}\" --skip-artifact" in workflow
    assert workflow.count("needs: release-tag") == 3
    assert "needs: [release-tag, python-tests, frontend, frontend-no-node]" in workflow
    assert "pull_request" not in workflow
    assert "branches:" not in workflow
    assert "test-scope: full" in workflow
    assert workflow.count("test-scope: compatibility") == 3
    assert workflow.count("--skip-static") == 1
    assert "Run Node-backed Dashboard contracts" not in workflow
    assert "build_release.py --skip-tests" in workflow


def test_development_requirements_are_standalone_and_ci_installs_both_sets():
    from packaging.requirements import Requirement

    lines = (checks.ROOT / "requirements-dev.txt").read_text(encoding="utf-8").splitlines()
    requirements = [Requirement(line) for line in lines if line.strip() and not line.startswith("#")]
    assert any(item.name == "pytest" for item in requirements)
    workflow = (checks.ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    installs = [line for line in workflow.splitlines() if "-r requirements-dev.txt" in line]
    assert installs
    assert all("-r requirements.txt -r requirements-dev.txt" in line for line in installs)


def test_git_archive_omits_developer_tools_and_keeps_entire_runtime(tmp_path):
    runtime = checks.release_files()
    assert "data/CHANGELOG_1.9.md" in checks.CHANGELOG_ARCHIVES
    assert checks.CHANGELOG_ARCHIVES <= set(runtime)
    assert checks.CHANGELOG_ARCHIVES <= checks.REQUIRED_FILES
    assert "core/gif_animation.py" in runtime
    assert "core/gif_animation.py" in checks.APPROVED_RUNTIME_ADDITIONS
    assert checks.RANDOM_NAI_DATA_FILES <= set(runtime)
    assert checks.RANDOM_NAI_DATA_FILES <= checks.REQUIRED_FILES
    assert "nai/random_prompts.py" in runtime
    assert "nai/size.py" in runtime
    assert "nai/size.py" in checks.APPROVED_RUNTIME_ADDITIONS
    assert "webui/nai_prompt_catalog.py" in runtime
    development = [
        "scripts/verify_release.py", "tests/test_release_gates.py", "requirements-dev.txt",
        ".github/workflows/ci.yml", ".gitignore", "doc/DASHBOARD_DEVELOPMENT.md",
        "pages/dashboard/source/runtime.js", "doc/market-and-repository-review-20261130.md",
        "doc/RELEASE.md", "doc/COS_DATA.md",
    ]
    for name in [*runtime, *development, ".gitattributes"]:
        source = checks.ROOT / name
        destination = tmp_path / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_file():
            shutil.copyfile(source, destination)
        else:
            destination.write_text("developer fixture\n", encoding="utf-8")

    def git(*args):
        return subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True).stdout

    git("init", "-q")
    git("add", "-f", "--all")
    tree = git("write-tree").decode().strip()
    with tarfile.open(fileobj=BytesIO(git("archive", "--format=tar", tree))) as archive:
        files = {item.name for item in archive if item.isfile()}
    assert set(runtime) <= files
    assert not set(development).intersection(files)
    assert ".gitattributes" not in files
    checks.validate_runtime_imports(tmp_path, files)


def test_python_compatibility_test_manifest_is_valid():
    assert verify_release.validate_python_compatibility_tests() == verify_release.PYTHON_COMPATIBILITY_TESTS
    assert "tests/test_release_gates.py" not in verify_release.PYTHON_COMPATIBILITY_TESTS


@pytest.mark.parametrize("manifest,expected", [
    (("tests/missing.py",), "missing paths"),
    (("tests/test_model_request.py", "tests/test_model_request.py"), "duplicate paths"),
    (("tests/test_release_gates.py",), "static release-gate tests"),
])
def test_python_compatibility_test_manifest_rejects_invalid_entries(tmp_path, manifest, expected):
    with pytest.raises(RuntimeError, match=expected):
        verify_release.validate_python_compatibility_tests(manifest, root=tmp_path)


def test_python_gate_validates_current_compatibility_manifest_before_pytest(monkeypatch):
    monkeypatch.setattr(verify_release, "PYTHON_COMPATIBILITY_TESTS", ("tests/missing.py",))
    monkeypatch.setattr(
        verify_release.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("pytest must not start for an invalid manifest"),
    )
    with pytest.raises(RuntimeError, match="missing paths"):
        verify_release.run_python_gates(
            "python", include_tests=True, test_scope="compatibility", include_static=False,
        )


def test_versions_read_current_declarations_and_ignore_history(tmp_path):
    version_fixture(tmp_path)
    assert checks.validate_versions(tmp_path) == "1.2.3"


def test_release_tag_must_match_current_version(tmp_path):
    version_fixture(tmp_path)
    assert checks.validate_tag_version(tmp_path, "v1.2.3") == "1.2.3"


def test_release_tag_requires_clean_checkout_and_tagged_head(tmp_path, monkeypatch):
    version_fixture(tmp_path)
    state = {"dirty": "", "tag": "a" * 40, "head": "a" * 40}

    def git_output(_root, *args):
        if args[:2] == ("status", "--porcelain"):
            return state["dirty"]
        if args[:2] == ("rev-parse", "--verify"):
            return state["tag"]
        if args == ("rev-parse", "HEAD"):
            return state["head"]
        raise AssertionError(f"unexpected git query: {args}")

    monkeypatch.setattr(checks, "_git_output", git_output)
    assert checks.validate_tag_checkout(tmp_path, "v1.2.3") == "1.2.3"

    state["dirty"] = " M core/constants.py"
    with pytest.raises(checks.ReleaseCheckError, match="clean worktree"):
        checks.validate_tag_checkout(tmp_path, "v1.2.3")

    state["dirty"] = ""
    state["head"] = "b" * 40
    with pytest.raises(checks.ReleaseCheckError, match="points to a{12}, but HEAD is b{12}"):
        checks.validate_tag_checkout(tmp_path, "v1.2.3")


def test_release_tag_check_includes_metadata_version(tmp_path):
    version_fixture(tmp_path)
    write(tmp_path, "metadata.yaml", "name: astrbot_plugin_selfie_image\nversion: 1.2.4\n")
    with pytest.raises(checks.ReleaseCheckError, match="version mismatch"):
        checks.validate_tag_version(tmp_path, "v1.2.3")


@pytest.mark.parametrize("tag", ["1.2.3", "v1.2", "v1.2.4", "v1.2.3-rc1"])
def test_release_tag_rejects_invalid_or_mismatched_values(tmp_path, tag):
    version_fixture(tmp_path)
    with pytest.raises(checks.ReleaseCheckError, match="release tag"):
        checks.validate_tag_version(tmp_path, tag)


@pytest.mark.parametrize("name,content", [
    ("metadata.yaml", "version: 1.2.2\n"),
    ("metadata.yaml", "version: 1.2.3\nversion: 1.2.2\n"),
    ("README.md", "- 当前稳定版：`1.2.2`\nHistorical 1.2.3\n"),
    ("CHANGELOG.md", "## 1.2.2 - 2026-11-14\n\n## 1.2.3 - 2026-11-13\n"),
    ("core/constants.py", 'PLUGIN_VERSION = "1.2.3"\nPLUGIN_VERSION = "1.2.2"\n'),
])
def test_versions_reject_missing_mismatched_or_ambiguous_current_version(tmp_path, name, content):
    version_fixture(tmp_path)
    write(tmp_path, name, content)
    with pytest.raises(checks.ReleaseCheckError):
        checks.validate_versions(tmp_path)


@pytest.mark.parametrize("name,payload", [
    ("data/common/selfie_snapshots.json", {"version": 1, "items": []}),
    ("data/group/compositions.json", {"version": 1, "items": [{"id": "x", "title": "x"}]}),
    ("data/nai/reference.json", {"version": 1, "control_tags": ["safe"]}),
    ("data/studio/builtin_prompts.json", {"version": 1, "items": [{"id": "x", "title": "x", "prompt": "x", "templates": "all"}]}),
    ("data/legs/views.json", {"version": True, "views": []}),
    ("pages/dashboard/_page.json", {"title": {"zh-CN": "x"}, "description": {"zh-CN": "x", "en-US": "x"}}),
    ("_conf_schema.json", {"web": {"type": "object", "items": {"enable": {"description": "x", "type": "bool", "default": "true"}}}}),
])
def test_json_contracts_reject_valid_json_with_missing_or_wrong_fields(name, payload):
    with pytest.raises(checks.ReleaseCheckError):
        checks.validate_json_contract(name, payload)


@pytest.mark.parametrize("name,payload", [
    ("data/legs/poses.json", {"version": 1, "poses": [], "scenes": []}),
    ("data/legs/scenes.json", {"version": 1, "scenes": [], "poses": []}),
    ("data/legs/outfits.json", {"version": 1, "outfits": [], "hosiery_styles": []}),
    ("data/legs/prompt_rules.json", {"version": 1, "framing": "x", "scenes": []}),
])
def test_leg_json_contract_rejects_mixed_categories(name, payload):
    with pytest.raises(checks.ReleaseCheckError, match="category fields mismatch"):
        checks.validate_json_contract(name, payload)


def test_release_manifest_adopts_split_leg_files_and_omits_deleted_legacy_file(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "REQUIRED_FILES", frozenset({"main.py", "data/legs/prompt_rules.json"}))
    write(tmp_path, "main.py", "value = 1\n")
    write(tmp_path, "data/legs/prompt_rules.json", '{"version":1}\n')

    selected = checks.release_files(
        tmp_path, tracked={"main.py", "data/legs/compositions.json"},
    )
    assert "data/legs/prompt_rules.json" in selected
    assert "data/legs/compositions.json" not in selected


def test_builtin_persona_catalog_accepts_list_and_validates_persona_fields():
    checks.validate_json_contract(
        "data/persona/builtin_personas.json",
        [{"name": "Xiaoyu", "prompt": "Adult woman"}],
    )
    with pytest.raises(checks.ReleaseCheckError, match="duplicate persona name"):
        checks.validate_json_contract(
            "data/persona/builtin_personas.json",
            [
                {"name": "Xiaoyu", "prompt": "First"},
                {"name": "Xiaoyu", "prompt": "Second"},
            ],
        )


@pytest.mark.parametrize("content", [
    '{"version":1,"version":1,"items":["ok"]}',
    '{"version":1,"items":[NaN]}',
    '{"version":1,"items":[Infinity]}',
])
def test_json_reader_rejects_duplicate_keys_and_nonfinite_numbers(tmp_path, content):
    name = "data/common/selfie_snapshots.json"
    write(tmp_path, name, content)
    with pytest.raises(checks.ReleaseCheckError, match="invalid JSON contract"):
        checks.validate_json_files(tmp_path, tracked=[name])


def test_external_catalog_files_are_not_release_required(tmp_path):
    assert "data/cos/looks/index.json" not in checks.REQUIRED_FILES
    assert not checks.runtime_path("data/cos/looks/index.json")
    assert not checks.runtime_path("data/random_image/index.json")
    assert not checks.runtime_path("data/nai/random_nai5_1.json")
    assert not checks.runtime_path("data/nai/artist_presets.json")
    assert not checks.runtime_path("data/nai/reference.json")
    assert "data/nai/artist_presets.json" not in checks.REQUIRED_FILES
    assert "data/nai/reference.json" not in checks.REQUIRED_FILES


def test_release_selection_excludes_research_runtime_data_and_arbitrary_untracked_sources(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "REQUIRED_FILES", frozenset({"main.py"}))
    files = {
        "main.py": "print('runtime')\n",
        "features/unreviewed.py": "API_KEY = 'untracked'\n",
        "doc/local-notes.md": "local notes\n",
        "data/cos/research/capture.json": "{}\n",
        "image_cache/generated.png": "generated\n",
        "selfie_image_config.json": "{}\n",
        "pages/dashboard/index.source.html": "source\n",
        "pages/dashboard/source/runtime.js": "source\n",
        "tests/test_private.py": "test\n",
        "scripts/operator.py": "operator\n",
    }
    for name, content in files.items():
        write(tmp_path, name, content)
    tracked = set(files).difference({"features/unreviewed.py"})
    assert checks.release_files(tmp_path, tracked=tracked) == ["main.py"]


def test_release_includes_public_guides_but_excludes_local_development_documents(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "REQUIRED_FILES", frozenset({"main.py"}))
    files = {
        "main.py": "print('runtime')\n",
        "docs/COMMANDS.md": "# Chat commands\n",
        "doc/DEVELOPMENT.md": "# Local development\n",
        "doc/RELEASE.md": "# Local release checks\n",
    }
    for name, content in files.items():
        write(tmp_path, name, content)
    assert checks.release_files(tmp_path, tracked=files) == ["docs/COMMANDS.md", "main.py"]


def test_release_requires_new_local_import_to_be_explicitly_adopted(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "REQUIRED_FILES", frozenset({"main.py"}))
    write(tmp_path, "main.py", "from .features.unreviewed import value\n")
    write(tmp_path, "features/unreviewed.py", "value = 1\n")
    with pytest.raises(checks.ReleaseCheckError, match="omitted from release manifest"):
        checks.release_files(tmp_path, tracked={"main.py"})
    assert checks.release_files(tmp_path, tracked={"main.py", "features/unreviewed.py"}) == ["features/unreviewed.py", "main.py"]


def test_release_explicitly_adopts_only_named_new_runtime_sources(tmp_path, monkeypatch):
    name = "generation/counted_workflow.py"
    monkeypatch.setattr(checks, "REQUIRED_FILES", frozenset({"main.py"}))
    write(tmp_path, "main.py", "from .generation.counted_workflow import value\n")
    write(tmp_path, name, "value = 1\n")
    assert checks.release_files(tmp_path, tracked={"main.py"}) == [name, "main.py"]


def test_release_rejects_missing_required_files_and_symlinked_inputs(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "REQUIRED_FILES", frozenset({"main.py"}))
    with pytest.raises(checks.ReleaseCheckError, match="required release files"):
        checks.release_files(tmp_path, tracked=[])
    write(tmp_path, "real.py", "value = 1\n")
    (tmp_path / "main.py").symlink_to(tmp_path / "real.py")
    with pytest.raises(checks.ReleaseCheckError, match="symlinks"):
        checks.release_files(tmp_path, tracked={"main.py"})


def test_artifact_is_deterministic_exact_and_preserves_both_dashboard_entrypoints(tmp_path):
    root = tmp_path / "source"
    names = ["main.py", "pages/dashboard/index.html", "webui/index_fallback.py"]
    for name in names:
        write(root, name, f"source for {name}\n")
    first = checks.build_artifact(root, tmp_path / "one.zip", names)
    second = checks.build_artifact(root, tmp_path / "two.zip", names)
    assert first == second
    with zipfile.ZipFile(tmp_path / "one.zip") as archive:
        assert archive.namelist() == [f"{checks.PLUGIN_NAME}/{name}" for name in names]
        assert archive.read(f"{checks.PLUGIN_NAME}/pages/dashboard/index.html") == (root / names[1]).read_bytes()
    with pytest.raises(checks.ReleaseCheckError, match="overwrite"):
        checks.build_artifact(root, tmp_path / "one.zip", names)


@pytest.mark.parametrize("limit", ["MAX_FILE_BYTES", "MAX_UNCOMPRESSED_BYTES", "MAX_ARCHIVE_BYTES"])
def test_artifact_enforces_each_size_budget(tmp_path, monkeypatch, limit):
    write(tmp_path, "main.py", "payload = 'some contents'\n")
    monkeypatch.setattr(checks, limit, 1)
    with pytest.raises(checks.ReleaseCheckError, match="exceed"):
        checks.build_artifact(tmp_path, tmp_path / "release.zip", ["main.py"])


def test_build_command_emits_no_artifact_when_any_release_gate_fails(tmp_path, monkeypatch):
    output = tmp_path / "release.zip"
    seen = []

    def fail(command, **kwargs):
        seen.append((command, kwargs))
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(build_release.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        build_release.build_verified_release(output, root=tmp_path)
    assert not output.exists()
    assert seen[0][0][1:] == ["scripts/verify_release.py", "--require-node"]
    assert seen[0][1]["check"] is True


def test_build_command_refuses_overwrite_before_running_gates(tmp_path, monkeypatch):
    output = tmp_path / "release.zip"
    output.write_bytes(b"user artifact")
    monkeypatch.setattr(build_release.subprocess, "run", lambda *args, **kwargs: pytest.fail("gates should not run"))
    with pytest.raises(checks.ReleaseCheckError, match="overwrite"):
        build_release.build_verified_release(output, root=tmp_path)
    assert output.read_bytes() == b"user artifact"


def test_build_command_preserves_checked_archive_after_successful_gates(tmp_path, monkeypatch):
    root = tmp_path / "source"
    version_fixture(root)
    write(root, "main.py", "value = 1\n")
    names = {"main.py", "core/constants.py", "metadata.yaml", "README.md", "CHANGELOG.md"}
    monkeypatch.setattr(checks, "REQUIRED_FILES", frozenset(names))
    monkeypatch.setattr(checks, "git_files", lambda _root: names)
    calls = []
    monkeypatch.setattr(build_release.subprocess, "run", lambda command, **kwargs: calls.append(command))
    output = tmp_path / "artifacts/release.zip"
    report = build_release.build_verified_release(output, root=root, skip_tests=True)
    assert calls[0][1:] == ["scripts/verify_release.py", "--layer", "package"]
    assert report["version"] == "1.2.3"
    assert report["archive_bytes"] == output.stat().st_size
    with zipfile.ZipFile(output) as archive:
        assert archive.read(f"{checks.PLUGIN_NAME}/main.py") == b"value = 1\n"
