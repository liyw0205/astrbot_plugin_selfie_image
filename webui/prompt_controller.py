"""Shared prompt and COS catalog operations for both Web adapters."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..core.prompt_pack import PromptPackError
from . import nai_prompt_catalog
from .random_prompt_catalog import catalog_detail, catalog_metadata, catalog_page
from .services import (
    CATALOG_PAGE_SIZE,
    MAX_CATALOG_PAGE_SIZE,
    WebContractError,
    catalog_pagination_requested,
    flatten_cos_pool_rows,
    paginate_catalog_rows,
    parse_bounded_int,
    query_value,
)


@dataclass(frozen=True)
class PromptCatalogControllerResult:
    data: Any
    extra: dict[str, Any] = field(default_factory=dict)


class PromptCatalogController:
    """Shared prompt preset, COS catalog and creative prompt operations."""

    _MANAGED_IMAGE_FILTERS = frozenset(
        {"custom", "builtin", "ordinary", "special", "action", "upper", "lower"}
    )

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    @staticmethod
    def _body(payload: Any) -> dict[str, Any]:
        return payload if isinstance(payload, dict) else {}

    @staticmethod
    def _params(params: Any) -> Mapping[str, Any]:
        return params if isinstance(params, Mapping) else {}

    def list_presets(
        self, params: Any, *, managed: bool = False
    ) -> PromptCatalogControllerResult:
        query = self._params(params)
        kind = query_value(query, "kind") or query_value(query, "media_type") or "image"
        try:
            if managed:
                data = self.plugin.list_managed_prompt_presets_for_web(kind)
            else:
                data = self.plugin.list_prompt_presets_for_web(kind)
            status_getter = getattr(self.plugin, "get_prompt_preset_status_for_web", None)
            status = (
                status_getter(kind)
                if callable(status_getter)
                else {"ok": True, "source": "legacy", "error": ""}
            )
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc

        extra: dict[str, Any] = {"load_status": status}
        rows = data
        preset_filter = (
            query_value(query, "preset_filter").strip().casefold()
            if managed and kind != "nai"
            else ""
        )
        if preset_filter in self._MANAGED_IMAGE_FILTERS:
            rows = [
                row
                for row in (data if isinstance(data, (list, tuple)) else [])
                if self._managed_image_preset_matches(row, preset_filter)
            ]
        if catalog_pagination_requested(query):
            limit = parse_bounded_int(
                query, "limit", CATALOG_PAGE_SIZE, 1, MAX_CATALOG_PAGE_SIZE
            )
            offset = parse_bounded_int(query, "offset", 0, 0, 1_000_000)
            try:
                page = paginate_catalog_rows(
                    rows,
                    offset=offset,
                    limit=limit,
                    query=query_value(query, "search"),
                    fields=("name", "title", "prompt", "description"),
                )
            except Exception as exc:
                raise WebContractError(str(exc), 500) from exc
            page["load_status"] = status
            if isinstance(status, Mapping) and "revision" in status:
                page["revision"] = status["revision"]
            extra["count"] = page["total"]
            return PromptCatalogControllerResult(page, extra)

        if not managed:
            try:
                extra["count"] = len(rows)
            except Exception as exc:
                raise WebContractError(str(exc), 500) from exc
        return PromptCatalogControllerResult(rows, extra)

    @staticmethod
    def _managed_image_preset_matches(row: Any, preset_filter: str) -> bool:
        if not isinstance(row, Mapping):
            return False
        group = str(row.get("preset_group") or row.get("special_group") or "").strip().casefold()
        if preset_filter == "custom":
            return str(row.get("source") or "").strip().casefold() != "builtin"
        if preset_filter == "builtin":
            return str(row.get("source") or "").strip().casefold() == "builtin"
        if preset_filter == "ordinary":
            return not group
        if preset_filter == "special":
            return bool(group)
        return group == preset_filter

    def save_preset(self, payload: Any) -> PromptCatalogControllerResult:
        try:
            data = self.plugin.save_prompt_preset_from_web(self._body(payload))
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data)

    def delete_preset(self, payload: Any) -> PromptCatalogControllerResult:
        body = self._body(payload)
        name = str(body.get("name") or "").strip()
        if not name:
            raise WebContractError("缺少预设名", 400)
        kind = str(body.get("kind") or body.get("media_type") or "image")
        try:
            revision = body.get("revision")
            if revision in (None, ""):
                data = self.plugin.delete_prompt_preset_from_web(name, kind)
            else:
                data = self.plugin.delete_prompt_preset_from_web(
                    name, kind, expected_revision=int(revision)
                )
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data)

    def import_presets(self, payload: Any) -> PromptCatalogControllerResult:
        try:
            data = self.plugin.import_prompt_presets_from_web(self._body(payload))
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data)

    def list_cos_look_sets(self) -> PromptCatalogControllerResult:
        try:
            from ..core import prompt_pack
            data_dir = str(getattr(self.plugin, "data_dir", "") or "")
            try:
                prompt_pack.require_or_start(data_dir, "cos")
                from ..cos.cos_looks_loader import ensure_catalog
                ensure_catalog(data_dir)
            except prompt_pack.PromptPackError as exc:
                raise WebContractError(str(exc), 503) from exc
            getter = getattr(self.plugin, "list_cos_look_sets_for_web", None)
            data = getter() if callable(getter) else []
            count = len(data) if isinstance(data, (list, tuple, dict)) else 0
        except WebContractError:
            raise
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc
        return PromptCatalogControllerResult(data, {"count": count})

    def prompt_pack_status(self) -> PromptCatalogControllerResult:
        from ..core import prompt_pack
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        if not data_dir:
            raise WebContractError("插件数据目录不可用", 500)
        return PromptCatalogControllerResult(prompt_pack.statuses(data_dir))

    def prompt_pack_download(self, payload: Any) -> PromptCatalogControllerResult:
        from ..core import prompt_pack
        body = payload if isinstance(payload, dict) else {}
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        try:
            task = prompt_pack.start_download_task(data_dir, str(body.get("pack") or ""))
        except prompt_pack.PromptPackError as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(task, {"message": "下载任务已启动", "async": True})

    def prompt_pack_cancel(self, payload: Any) -> PromptCatalogControllerResult:
        from ..core import prompt_pack
        body = payload if isinstance(payload, dict) else {}
        try:
            task = prompt_pack.cancel_download_task(str(body.get("pack") or ""))
        except prompt_pack.PromptPackError as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(task or {})

    def prompt_pack_delete(self, payload: Any) -> PromptCatalogControllerResult:
        from ..core import prompt_pack
        body = payload if isinstance(payload, dict) else {}
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        try:
            pack = prompt_pack.normalize_pack(str(body.get("pack") or ""))
            prompt_pack.remove(data_dir, pack)
        except prompt_pack.PromptPackError as exc:
            status = 409 if "正在下载" in str(exc) else 400
            raise WebContractError(str(exc), status) from exc
        return PromptCatalogControllerResult(
            prompt_pack.status(data_dir, pack), {"message": f"{prompt_pack.pack_label(pack)}已删除"},
        )

    def random_prompt_index(self) -> PromptCatalogControllerResult:
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        try:
            from .random_prompt_catalog import ensure_available
            ensure_available(data_dir)
        except PromptPackError as exc:
            raise WebContractError(str(exc), 409) from exc
        try:
            return PromptCatalogControllerResult(catalog_metadata())
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc

    def list_random_prompts(self, params: Any) -> PromptCatalogControllerResult:
        query = self._params(params)
        limit = parse_bounded_int(query, "limit", CATALOG_PAGE_SIZE, 1, MAX_CATALOG_PAGE_SIZE)
        offset = parse_bounded_int(query, "offset", 0, 0, 1_000_000)
        search = query_value(query, "search").strip()
        if len(search) > 200:
            raise WebContractError("搜索词不能超过 200 字", 400)
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        try:
            from .random_prompt_catalog import ensure_available
            ensure_available(data_dir)
            data = catalog_page(
                series=query_value(query, "series"), query=search, offset=offset, limit=limit,
                revision=query_value(query, "revision"),
            )
        except PromptPackError as exc:
            raise WebContractError(str(exc), 409) from exc
        except WebContractError:
            raise
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc
        return PromptCatalogControllerResult(data, {"count": data["total"]})

    def random_prompt_detail(self, params: Any) -> PromptCatalogControllerResult:
        query = self._params(params)
        prompt_id = query_value(query, "id").strip()
        if not prompt_id or len(prompt_id) > 200:
            raise WebContractError("缺少有效的随机提示词编号", 400)
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        try:
            from .random_prompt_catalog import ensure_available
            ensure_available(data_dir)
            data = catalog_detail(prompt_id, revision=query_value(query, "revision"))
        except WebContractError:
            raise
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc
        return PromptCatalogControllerResult(data)

    def nai_prompt_index(self, params: Any = None) -> PromptCatalogControllerResult:
        query = self._params(params)
        pool = "nsfw" if query_value(query, "pool") == "nsfw" else "sfw"
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        try:
            return PromptCatalogControllerResult(nai_prompt_catalog.catalog_metadata(pool, data_dir))
        except PromptPackError as exc:
            raise WebContractError(str(exc), 409) from exc
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc

    def list_nai_prompts(self, params: Any) -> PromptCatalogControllerResult:
        query = self._params(params)
        limit = parse_bounded_int(query, "limit", CATALOG_PAGE_SIZE, 1, MAX_CATALOG_PAGE_SIZE)
        offset = parse_bounded_int(query, "offset", 0, 0, 1_000_000)
        search = query_value(query, "search").strip()
        if len(search) > 200:
            raise WebContractError("搜索词不能超过 200 字", 400)
        pool = "nsfw" if query_value(query, "pool") == "nsfw" else "sfw"
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        try:
            data = nai_prompt_catalog.catalog_page(
                model=query_value(query, "model"), category=query_value(query, "category"),
                query=search, offset=offset, limit=limit, revision=query_value(query, "revision"),
                pool=pool, data_dir=data_dir,
            )
        except WebContractError:
            raise
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc
        return PromptCatalogControllerResult(data, {"count": data["total"]})

    def nai_prompt_detail(self, params: Any) -> PromptCatalogControllerResult:
        query = self._params(params)
        prompt_id = query_value(query, "id").strip()
        if not prompt_id or len(prompt_id) > 200:
            raise WebContractError("缺少有效的 NAI 提示词编号", 400)
        pool = "nsfw" if query_value(query, "pool") == "nsfw" else "sfw"
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        try:
            data = nai_prompt_catalog.catalog_detail(prompt_id, revision=query_value(query, "revision"),
                                                     pool=pool, data_dir=data_dir)
        except WebContractError:
            raise
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc
        return PromptCatalogControllerResult(data)

    def nai_nsfw_status(self) -> PromptCatalogControllerResult:
        from ..nai import nsfw_pack
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        config = getattr(self.plugin, "config", None)
        active = str(getattr(config, "image_random_nai_pool", "sfw") or "sfw") == "nsfw"
        payload = nsfw_pack.status(data_dir, active=active).as_dict()
        task = nsfw_pack.task_snapshot()
        payload["download_task"] = task
        payload["mirrors"] = [
            {"mirror": label, "label": nsfw_pack._mirror_label(label)}
            for label, _base in nsfw_pack.MIRRORS
        ]
        return PromptCatalogControllerResult(payload)

    def nai_nsfw_download(self) -> PromptCatalogControllerResult:
        from ..nai import nsfw_pack
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        if not data_dir:
            raise WebContractError("插件数据目录不可用", 500)
        task = nsfw_pack.start_download_task(data_dir)
        return PromptCatalogControllerResult(task, {"message": "下载任务已启动", "async": True})

    def nai_nsfw_download_status(self) -> PromptCatalogControllerResult:
        from ..nai import nsfw_pack
        from .nai_prompt_catalog import clear_nai_prompt_catalog_cache
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        task = nsfw_pack.task_snapshot()
        if task and task.get("status") == "succeeded":
            clear_nai_prompt_catalog_cache()
            from ..nai.random_prompts import clear_random_nai_cache
            clear_random_nai_cache()
        return PromptCatalogControllerResult(task or {"status": "idle"})

    def nai_nsfw_download_cancel(self) -> PromptCatalogControllerResult:
        from ..nai import nsfw_pack
        return PromptCatalogControllerResult(nsfw_pack.cancel_download_task())

    def nai_nsfw_delete(self) -> PromptCatalogControllerResult:
        from ..nai import nsfw_pack
        from .nai_prompt_catalog import clear_nai_prompt_catalog_cache
        data_dir = str(getattr(self.plugin, "data_dir", "") or "")
        nsfw_pack.remove(data_dir)
        clear_nai_prompt_catalog_cache()
        from ..nai.random_prompts import clear_random_nai_cache
        clear_random_nai_cache()
        return PromptCatalogControllerResult(nsfw_pack.status(data_dir).as_dict(), {"message": "NSFW 提示词包已删除"})

    def list_cos_pools(self, params: Any) -> PromptCatalogControllerResult:
        query = self._params(params)
        paged = catalog_pagination_requested(query)
        if paged:
            limit = parse_bounded_int(query, "limit", CATALOG_PAGE_SIZE, 1, MAX_CATALOG_PAGE_SIZE)
            offset = parse_bounded_int(query, "offset", 0, 0, 1_000_000)
        try:
            from ..core import prompt_pack
            data_dir = str(getattr(self.plugin, "data_dir", "") or "")
            try:
                prompt_pack.require_or_start(data_dir, "cos")
                from ..cos.cos_looks_loader import ensure_catalog
                ensure_catalog(data_dir)
            except prompt_pack.PromptPackError as exc:
                raise WebContractError(str(exc), 503) from exc
            getter = getattr(self.plugin, "list_cos_catalog_for_web", None) if paged else None
            data = getter() if callable(getter) else self.plugin.list_cos_pools_for_web()
        except WebContractError:
            raise
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc
        if not paged:
            return PromptCatalogControllerResult(data)

        try:
            rows = flatten_cos_pool_rows(data)
            series_counts: dict[str, int] = {}
            for row in rows:
                series = str(row.get("cos_type") or row.get("series") or "").strip()
                if series:
                    series_counts[series] = series_counts.get(series, 0) + 1
            series_options = sorted(series_counts, key=str.casefold)
            selected_series = str(query_value(query, "series") or "").strip().casefold()
            if selected_series:
                rows = [
                    row
                    for row in rows
                    if str(row.get("cos_type") or row.get("series") or "").strip().casefold()
                    == selected_series
                ]
            page = paginate_catalog_rows(
                rows,
                offset=offset,
                limit=limit,
                query=query_value(query, "search"),
                fields=("title", "id", "prompt", "tags", "cos_type", "series"),
            )
            page["series_options"] = series_options
            page["series_counts"] = series_counts
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc
        if isinstance(data, Mapping):
            page["revision"] = data.get("revision", 1)
        return PromptCatalogControllerResult(page, {"count": page["total"]})

    def favorite_cos(self, payload: Any) -> PromptCatalogControllerResult:
        body = self._body(payload)
        look_id = str(body.get("id") or body.get("look_id") or "").strip()
        enabled = body.get("enabled", body.get("favorite", True))
        if not isinstance(enabled, bool):
            enabled = str(enabled).lower() in {"1", "true", "yes", "on", "是", "开启"}
        try:
            revision = body.get("revision")
            if revision in (None, ""):
                data = self.plugin.set_cos_favorite_for_web(look_id, enabled)
            else:
                data = self.plugin.set_cos_favorite_for_web(
                    look_id, enabled, expected_revision=int(revision)
                )
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data)

    def save_custom_cos(self, payload: Any) -> PromptCatalogControllerResult:
        try:
            data = self.plugin.save_custom_cos_for_web(self._body(payload))
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data, {"message": "自定义 COS 已保存"})

    def delete_custom_cos(self, payload: Any) -> PromptCatalogControllerResult:
        body = self._body(payload)
        look_id = str(body.get("id") or body.get("look_id") or "").strip()
        try:
            revision = body.get("revision")
            if revision in (None, ""):
                data = self.plugin.delete_custom_cos_for_web(look_id)
            else:
                data = self.plugin.delete_custom_cos_for_web(
                    look_id, expected_revision=int(revision)
                )
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data, {"message": "自定义 COS 已删除"})

    def export_cos(self) -> PromptCatalogControllerResult:
        try:
            data = self.plugin.export_cos_pool_for_web()
        except Exception as exc:
            raise WebContractError(str(exc), 500) from exc
        return PromptCatalogControllerResult(data)

    def import_cos(self, payload: Any) -> PromptCatalogControllerResult:
        try:
            data = self.plugin.import_cos_pool_for_web(self._body(payload))
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data, {"message": "COS 池已导入"})

    def render_template(self, payload: Any) -> PromptCatalogControllerResult:
        body = self._body(payload)
        prompt = str(body.get("prompt") or body.get("template") or "")
        try:
            data = self.plugin.render_creative_prompt(prompt, body)
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data)

    def variations(self, payload: Any) -> PromptCatalogControllerResult:
        body = self._body(payload)
        prompt = str(body.get("prompt") or "")
        try:
            count = int(body.get("count") or 1)
            data = {"variations": self.plugin.build_creative_variations(prompt, count, body)}
        except Exception as exc:
            raise WebContractError(str(exc), 400) from exc
        return PromptCatalogControllerResult(data)
