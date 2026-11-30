"""Reproduce runtime defects found alongside the market's development-tool flags."""

import logging
from pathlib import Path
from unittest.mock import Mock

import pytest

from astrbot_plugin_selfie_image.core.utils import safe_delete_relative_files
from astrbot_plugin_selfie_image.features import config_manager
from astrbot_plugin_selfie_image.features.config_manager import ConfigurationMixin
from astrbot_plugin_selfie_image.generation.generation_store import GenerationStoreMixin
from astrbot_plugin_selfie_image.scripts import check_dashboard_fallback


@pytest.mark.parametrize("directory_link", [False, True])
def test_cache_read_rejects_symlinks_outside_cache(tmp_path, directory_link):
    cache = tmp_path / "cache"
    cache.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.png").write_bytes(b"private")
    if directory_link:
        (cache / "linked").symlink_to(outside, target_is_directory=True)
        relative = "linked/private.png"
    else:
        (cache / "linked.png").symlink_to(outside / "private.png")
        relative = "linked.png"
    store = GenerationStoreMixin()
    store.generated_dir = str(cache)
    with pytest.raises(ValueError, match="非法图片路径"):
        store.get_cached_image_info(relative)


def test_cache_delete_never_follows_directory_link_outside_cache(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    original = outside / "private.png"
    original.write_bytes(b"private")
    (cache / "linked").symlink_to(outside, target_is_directory=True)
    assert safe_delete_relative_files(str(cache), ["linked/private.png"]) == []
    assert original.read_bytes() == b"private"


def test_internal_cache_links_and_normal_files_still_work(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / "ordinary.png").write_bytes(b"ordinary")
    (cache / "internal.png").symlink_to(cache / "ordinary.png")
    store = GenerationStoreMixin()
    store.generated_dir = str(cache)
    assert store.get_cached_image_info("internal.png")["exists"] is True
    assert safe_delete_relative_files(str(cache), ["ordinary.png"]) == ["ordinary.png"]


@pytest.mark.parametrize("persisted", [False, True])
def test_generated_web_token_is_persisted_but_never_logged(monkeypatch, persisted):
    plugin = ConfigurationMixin()
    token = "private-generated-test-token"
    plugin._generate_web_token = lambda: token
    plugin._try_persist_native_web_token = Mock(return_value=persisted)
    warning = Mock()
    monkeypatch.setattr(config_manager.logger, "warning", warning)
    result = plugin._extract_native_key_config({"web": {"token": "changeme"}})
    assert result["web"]["token"] == token
    plugin._try_persist_native_web_token.assert_called_once_with(token)
    assert warning.called
    assert token not in str(warning.call_args_list)


@pytest.mark.parametrize("source", ["config_object", "config_file"])
def test_token_persistence_exceptions_do_not_log_secret_or_traceback(monkeypatch, caplog, source):
    token = "private-generated-token-in-exception"

    class NativeConfig(dict):
        def save_config(self):
            raise ValueError(f"cannot persist web.token={self['web']['token']}")

    plugin = ConfigurationMixin()
    plugin._native_config = NativeConfig() if source == "config_object" else None
    plugin._native_config_path = "fixture-config.json" if source == "config_file" else ""
    if source == "config_file":
        monkeypatch.setattr(config_manager, "load_json_file", lambda _: {})
        monkeypatch.setattr(config_manager, "save_json_file", Mock(side_effect=ValueError(f"cannot save token={token}")))
    log = logging.getLogger("test.selfie.token-persistence")
    monkeypatch.setattr(config_manager.logger, "warning", log.warning)
    with caplog.at_level(logging.WARNING, logger=log.name):
        assert plugin._try_persist_native_web_token(token) is False
    assert caplog.records
    assert token not in caplog.text
    assert "ValueError" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_fallback_checker_reads_literal_unicode_and_escapes_without_import(tmp_path, monkeypatch):
    path = tmp_path / "fallback.py"
    value = '<html>中文 "quoted"\n\\path</html>'
    path.write_text('"""Generated fixture."""\nINDEX_HTML = ' + repr(value) + "\n", encoding="utf-8")
    monkeypatch.setattr(check_dashboard_fallback, "FALLBACK", path)
    assert check_dashboard_fallback._load_fallback() == value


@pytest.mark.parametrize("content", [
    "OTHER_HTML = '<html/>'\n",
    "INDEX_HTML = 123\n",
    "INDEX_HTML = b'<html/>'\n",
    "INDEX_HTML = str('<html/>')\n",
    "INDEX_HTML = '<first/>'\nINDEX_HTML = '<second/>'\n",
    "INDEX_HTML = '<html/>'\nINDEX_HTML += 'more'\n",
    "INDEX_HTML = OTHER_HTML = '<html/>'\n",
    "INDEX_HTML = '<html/>'\nraise RuntimeError('executed')\n",
    "INDEX_HTML = '<html/>'\nimport os\n",
])
def test_fallback_checker_rejects_missing_dynamic_or_ambiguous_page(tmp_path, monkeypatch, content):
    path = tmp_path / "fallback.py"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(check_dashboard_fallback, "FALLBACK", path)
    with pytest.raises(RuntimeError, match="INDEX_HTML"):
        check_dashboard_fallback._load_fallback()


def test_fallback_checker_never_executes_module_side_effects(tmp_path, monkeypatch):
    path = tmp_path / "fallback.py"
    marker = tmp_path / "executed.txt"
    path.write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('executed')\n"
        "INDEX_HTML = '<html/>'\n", encoding="utf-8",
    )
    monkeypatch.setattr(check_dashboard_fallback, "FALLBACK", path)
    try:
        check_dashboard_fallback._load_fallback()
    except RuntimeError:
        pass
    assert not marker.exists()
