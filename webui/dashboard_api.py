"""AstrBot Dashboard embedded page APIs for Selfie Image.
Dashboard plugin-page APIs registered via ``context.register_web_api``.
"""

from __future__ import annotations

import asyncio
import json
import inspect
from typing import Any, Optional

from ..core.constants import PLUGIN_NAME
from ..core.utils import (
    redact_sensitive_text,
)
from .web import (
    MAX_TASK_PAGE_LIMIT,
    MAX_TASK_OFFSET,
    dashboard_page_source_status,
)
from .contracts import (
    ASSET_COLLECTION_ROUTE_CONTRACTS,
    ASSET_ROUTE_CONTRACTS,
    BACKUP_ROUTE_CONTRACTS,
    CACHE_ROUTE_CONTRACTS,
    CANVAS_ROUTE_CONTRACTS,
    CONFIG_ROUTE_CONTRACTS,
    DASHBOARD_ROUTE_PREFIXES,
    HEALTH_ROUTE_CONTRACTS,
    IMAGE_CHANNEL_ROUTE_CONTRACTS,
    MAX_WEB_TASK_ID_LENGTH,
    PROMPT_CATALOG_ROUTE_CONTRACTS,
    PROXY_ROUTE_CONTRACTS,
    QQ_GROUP_ROUTE_CONTRACTS,
    RECORD_ROUTE_CONTRACTS,
    SELFIE_PROFILE_ROUTE_CONTRACTS,
    TASK_ROUTE_CONTRACTS,
    WEB_TASK_ID_RE,
)
from .controllers import (
    AssetCollectionController,
    AssetController,
    AssetControllerResult,
    BackupController,
    CacheController,
    CacheControllerResult,
    CanvasController,
    CanvasControllerResult,
    ConfigController,
    ConfigControllerResult,
    HealthController,
    HealthControllerResult,
    ImageChannelController,
    ImageChannelControllerResult,
    ProxyController,
    ProxyControllerResult,
    QQGroupController,
    QQGroupControllerResult,
    SelfieProfileController,
    SelfieProfileControllerResult,
    RecordController,
    RecordControllerResult,
    TaskController,
    TaskControllerResult,
)
from .prompt_controller import PromptCatalogController, PromptCatalogControllerResult
from .services import (
    WebContractError,
    build_health_payload,
    gallery_pagination,
    normalize_task_ids,
    parse_bounded_int,
    parse_timestamp_query,
)

try:
    from astrbot.api.web import error_response, file_response, json_response, request
except Exception:  # pragma: no cover - unit tests / offline import
    error_response = None  # type: ignore
    file_response = None  # type: ignore
    json_response = None  # type: ignore
    request = None  # type: ignore


class SelfieImageDashboardAPI:
    """Register and handle Dashboard plugin-page APIs."""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin
        self._asset_collection_controller = AssetCollectionController(plugin)
        self._asset_controller = AssetController(plugin)
        self._canvas_controller = CanvasController(plugin)
        self._cache_controller = CacheController(plugin)
        self._config_controller = ConfigController(plugin)
        self._proxy_controller = ProxyController(plugin)
        self._task_controller = TaskController(plugin)
        self._record_controller = RecordController(plugin)
        self._health_controller = HealthController(plugin)
        self._qq_group_controller = QQGroupController(plugin)
        self._selfie_profile_controller = SelfieProfileController(plugin)
        self._image_channel_controller = ImageChannelController(plugin)
        self._prompt_catalog_controller = PromptCatalogController(plugin)
        self._backup_controller = BackupController(plugin)

    def _config_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in CONFIG_ROUTE_CONTRACTS
        ]

    def _task_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in TASK_ROUTE_CONTRACTS
        ]

    def _record_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in RECORD_ROUTE_CONTRACTS
        ]

    def _reverse_history_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        from .contracts import REVERSE_HISTORY_ROUTE_CONTRACTS
        return [
            (route.dashboard_path, getattr(self, route.dashboard_handler), list(route.methods), route.description)
            for route in REVERSE_HISTORY_ROUTE_CONTRACTS
        ]

    def _proxy_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in PROXY_ROUTE_CONTRACTS
        ]

    def _asset_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in ASSET_ROUTE_CONTRACTS
        ]

    def _asset_collection_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in ASSET_COLLECTION_ROUTE_CONTRACTS
        ]

    def _cache_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in CACHE_ROUTE_CONTRACTS
        ]

    def _health_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in HEALTH_ROUTE_CONTRACTS
        ]

    def _qq_group_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in QQ_GROUP_ROUTE_CONTRACTS
        ]

    def _selfie_profile_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in SELFIE_PROFILE_ROUTE_CONTRACTS
        ]

    def _backup_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (route.dashboard_path, getattr(self, route.dashboard_handler), list(route.methods), route.description)
            for route in BACKUP_ROUTE_CONTRACTS
        ]

    def _image_channel_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in IMAGE_CHANNEL_ROUTE_CONTRACTS
        ]

    def _canvas_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in CANVAS_ROUTE_CONTRACTS
        ]

    def _prompt_catalog_route_entries(self) -> list[tuple[str, Any, list[str], str]]:
        return [
            (
                route.dashboard_path,
                getattr(self, route.dashboard_handler),
                list(route.methods),
                route.description,
            )
            for route in PROMPT_CATALOG_ROUTE_CONTRACTS
        ]

    def register(self) -> None:
        context = getattr(self.plugin, "context", None)
        register_web_api = getattr(context, "register_web_api", None)
        if not callable(register_web_api):
            return

        routes = [
            ("health", self.page_health, ["GET"], "Selfie Image health"),
            *self._health_route_entries(),
            ("health/channels/clear", self.page_channel_health_clear, ["POST"], "Selfie Image clear channel health"),
            *self._config_route_entries(),
            *self._proxy_route_entries(),
            *self._qq_group_route_entries(),
            *self._selfie_profile_route_entries(),
            *self._backup_route_entries(),
            *self._image_channel_route_entries(),
            *self._task_route_entries(),
            *self._record_route_entries(),
            *self._reverse_history_route_entries(),
            *self._asset_route_entries(),
            *self._asset_collection_route_entries(),
            *self._cache_route_entries(),
            *self._canvas_route_entries(),
            ("auth/check", self.page_auth_check, ["POST", "GET"], "Selfie Image dashboard auth check"),
            *self._prompt_catalog_route_entries(),
        ]
        for route, handler, methods, desc in routes:
            # Register both bare and /page/ endpoints for Dashboard routing.
            for prefix in DASHBOARD_ROUTE_PREFIXES:
                register_web_api(f"/{PLUGIN_NAME}/{prefix}{route}", handler, methods, desc)

    @staticmethod
    def _ok(data: Any = None, **extra: Any) -> Any:
        payload = {"success": True, "data": data}
        payload.update(extra)
        # AstrBot Dashboard parent unwraps response.data once before postMessage.
        # Keep the Flask-compatible envelope inside that field so the iframe still
        # receives {success, data, ...} instead of only the bare data value.
        return json_response({"data": payload})

    @staticmethod
    def _fail(message: str, status: int = 400) -> Any:
        text = redact_sensitive_text(message)
        if error_response is not None:
            return error_response(text, status_code=status)
        return json_response({"status": "error", "message": text, "data": {}}, status_code=status)

    async def _json_object_payload(self) -> tuple[Optional[dict], Any]:
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            return None, self._fail("请求体必须是 JSON 对象")
        return payload, None

    def _query_value(self, name: str, default: str = "") -> str:
        query = getattr(request, "query", None)
        if query is None:
            return default
        value = query.get(name, default)
        return default if value is None else str(value)

    def _int_query(self, name: str, default: int, minimum: int, maximum: int) -> tuple[Optional[int], Any]:
        try:
            return parse_bounded_int(request.query, name, default, minimum, maximum), None
        except WebContractError as exc:
            return None, self._fail(str(exc), exc.status_code)

    def _timestamp_query(self, name: str, *, end_of_day: bool = False) -> tuple[Optional[float], Any]:
        try:
            return parse_timestamp_query(request.query, name, end_of_day=end_of_day), None
        except WebContractError as exc:
            return None, self._fail(str(exc), exc.status_code)

    def _record_result(self, call: Any) -> Any:
        try:
            result: RecordControllerResult = call()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    def _cache_result(self, call: Any) -> Any:
        try:
            result: CacheControllerResult = call()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    def _asset_result(self, call: Any) -> Any:
        try:
            result: AssetControllerResult = call()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    def _canvas_result(self, call: Any) -> Any:
        try:
            result: CanvasControllerResult = call()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    def _prompt_catalog_result(self, call: Any) -> Any:
        try:
            result: PromptCatalogControllerResult = call()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    def _config_result(self, call: Any) -> Any:
        try:
            result: ConfigControllerResult = call()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def _threaded_result(self, call: Any) -> Any:
        """Run synchronous controller work away from AstrBot's event loop.

        File/SQLite backed reads are cheap on a warm Linux cache but can block
        for seconds on Windows while another process has a file open.  The
        embedded Dashboard shares the host loop, so keep the adapter boundary
        non-blocking just like the standalone Flask worker thread.
        """
        try:
            result = await asyncio.to_thread(call)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        extra = getattr(result, "extra", {})
        return self._ok(result.data, **(extra if isinstance(extra, dict) else {}))

    async def _threaded_task_result(self, call: Any, *, include_message: bool = False) -> Any:
        try:
            result: TaskControllerResult = await asyncio.to_thread(call)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        extra = {"message": result.message} if include_message else {}
        return self._ok(result.data, **extra)

    async def _proxy_result(self, call: Any) -> Any:
        try:
            result = call()
            if inspect.isawaitable(result):
                result = await result
            result: ProxyControllerResult
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    def _task_result(self, call: Any, *, include_message: bool = False) -> Any:
        try:
            result: TaskControllerResult = call()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        extra = {"message": result.message} if include_message else {}
        return self._ok(result.data, **extra)

    async def _task_status(self, task_id: str) -> Any:
        # Status polling reads the task snapshot and may reconcile terminal
        # evidence, so keep it off AstrBot's event loop just like task lists.
        return await self._threaded_task_result(
            lambda: self._task_controller.status(task_id)
        )

    async def _gallery(self) -> Any:
        limit, offset = gallery_pagination(
            self._query_value("limit"), self._query_value("offset")
        )
        return await self._threaded_result(
            lambda: self._canvas_controller.gallery(limit, offset)
        )
    async def page_auth_check(self) -> Any:
        return self._ok({"authorized": True, "source": "dashboard"})

    async def page_health(self) -> Any:
        payload = await asyncio.to_thread(
            build_health_payload, self.plugin, dashboard_page_source_status()
        )
        return self._ok(payload)

    async def page_health_history(self) -> Any:
        try:
            params = dict(request.query)
            result: HealthControllerResult = await asyncio.to_thread(
                self._health_controller.history, params
            )
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data)
    async def page_storage_consistency(self) -> Any:
        return await self._threaded_result(lambda: self._record_controller.consistency())

    async def page_storage_consistency_repair(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._record_controller.repair_consistency(payload)
        )


    async def page_proxies_list(self) -> Any:
        return await self._proxy_result(lambda: self._proxy_controller.list())

    async def page_proxy_test(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._proxy_result(lambda: self._proxy_controller.test(payload))

    async def page_proxy_quality(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._proxy_result(lambda: self._proxy_controller.quality(payload))

    async def page_framework_models(self) -> Any:
        task = self._query_value('task', '')
        return await self._threaded_result(lambda: self._config_controller.framework_models(task))

    async def page_config_get(self) -> Any:
        return await self._threaded_result(lambda: self._config_controller.get())

    async def page_config_post(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(lambda: self._config_controller.update(payload))

    async def page_config_export(self) -> Any:
        mode = self._query_value("mode")
        return await self._threaded_result(
            lambda: self._config_controller.export(mode)
        )

    async def page_config_import_preview(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._config_controller.preview_import(payload)
        )

    async def page_config_import(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._config_controller.import_config(payload)
        )

    async def page_qq_groups(self) -> Any:
        try:
            result: QQGroupControllerResult = await self._qq_group_controller.list(request.query)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data)

    async def page_qq_groups_config(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(lambda: self._qq_group_controller.update(payload))

    async def page_selfie_reference_get(self) -> Any:
        return await self._threaded_result(lambda: self._selfie_profile_controller.get_reference(request.query))

    async def page_selfie_reference_post(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        return await self._threaded_result(
            lambda: self._selfie_profile_controller.save_reference(payload)
        )

    async def page_selfie_reference_clear(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(self._selfie_profile_controller.clear_reference)

    async def page_selfie_identity(self) -> Any:
        if getattr(request, "method", "POST").upper() == "GET":
            return await self._threaded_result(lambda: self._selfie_profile_controller.get_identity(request.query))
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        return await self._threaded_result(
            lambda: self._selfie_profile_controller.identity_mutation(payload)
        )

    async def page_selfie_identity_thumbnails(self) -> Any:
        return await self._threaded_result(self._selfie_profile_controller.identity_thumbnails)

    async def page_selfie_appearance_type(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        return await self._threaded_result(
            lambda: self._selfie_profile_controller.set_appearance_type(payload)
        )

    async def page_selfie_profile_ensure_today(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        try:
            result: SelfieProfileControllerResult = await self._selfie_profile_controller.ensure_daily_schedule()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def page_selfie_profile_refresh_local(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        try:
            result: SelfieProfileControllerResult = await self._selfie_profile_controller.refresh_local()
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def page_selfie_wardrobe_get(self) -> Any:
        return await self._threaded_result(self._selfie_profile_controller.wardrobe_get)

    async def page_selfie_wardrobe_thumbnails(self) -> Any:
        return await self._threaded_result(
            lambda: self._selfie_profile_controller.wardrobe_thumbnails(request.query)
        )

    async def _page_selfie_wardrobe_mutation(self, method: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        try:
            handler = getattr(self._selfie_profile_controller, method)
            if method in self._selfie_profile_controller.ASYNC_WARDROBE_MUTATIONS:
                result = await handler(payload)
            else:
                result = await asyncio.to_thread(handler, payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def page_selfie_wardrobe_add(self) -> Any:
        return await self._page_selfie_wardrobe_mutation("wardrobe_add")

    async def page_selfie_wardrobe_update(self) -> Any:
        return await self._page_selfie_wardrobe_mutation("wardrobe_update")

    async def page_selfie_wardrobe_delete(self) -> Any:
        return await self._page_selfie_wardrobe_mutation("wardrobe_delete")

    async def page_selfie_wardrobe_toggle(self) -> Any:
        return await self._page_selfie_wardrobe_mutation("wardrobe_toggle")

    async def page_selfie_wardrobe_settings(self) -> Any:
        return await self._page_selfie_wardrobe_mutation("wardrobe_settings")

    async def page_selfie_wardrobe_classify(self) -> Any:
        return await self._page_selfie_wardrobe_mutation("wardrobe_classify")

    async def page_selfie_wardrobe_select(self) -> Any:
        return await self._page_selfie_wardrobe_mutation("wardrobe_select")

    async def page_selfie_wardrobe_export(self) -> Any:
        try:
            result: SelfieProfileControllerResult = await asyncio.to_thread(
                self._selfie_profile_controller.wardrobe_export,
            )
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def page_selfie_wardrobe_import(self) -> Any:
        return await self._page_selfie_wardrobe_mutation("wardrobe_import")

    async def page_backups_options(self) -> Any:
        try:
            result = await asyncio.to_thread(self._backup_controller.options)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result)

    async def page_backups_list(self) -> Any:
        try:
            result = await asyncio.to_thread(self._backup_controller.list)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result)

    async def page_backups_create(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        try:
            result = await asyncio.to_thread(self._backup_controller.create, payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result)

    async def page_backups_task(self, task_id: str) -> Any:
        try:
            result = await asyncio.to_thread(self._backup_controller.task, task_id)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result)

    async def page_backups_download(self, backup_id: str) -> Any:
        query = dict(request.query)
        try:
            result = await asyncio.to_thread(self._backup_controller.download, backup_id, query)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        if str(query.get("format") or "") == "file":
            return file_response(result["path"], filename=result["filename"], content_type="application/zip")
        return self._ok(result)

    async def page_backups_restore(self, backup_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        try:
            result = await asyncio.to_thread(self._backup_controller.restore, backup_id, payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result)

    async def page_backups_delete(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        try:
            result = await asyncio.to_thread(self._backup_controller.delete, payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result)

    async def page_backups_upload(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        try:
            result = await asyncio.to_thread(self._backup_controller.upload, payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result)

    async def _page_archive_transfer(self, operation: str, transfer_id: str = "") -> Any:
        headers = getattr(request, "headers", {})
        try:
            if int(headers.get("content-length") or 0) > 2 * 1024 * 1024:
                return self._fail("归档请求不得超过 2MB", 413)
        except (ValueError, TypeError):
            return self._fail("无效的归档请求长度", 400)
        payload, error = await self._json_object_payload()
        if error:
            return error
        try:
            result = await asyncio.to_thread(self._backup_controller.transfer, operation, transfer_id, payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result)

    async def page_archive_upload_start(self) -> Any:
        return await self._page_archive_transfer("start")

    async def page_archive_upload_chunk(self, transfer_id: str) -> Any:
        return await self._page_archive_transfer("append", transfer_id)

    async def page_archive_upload_commit(self, transfer_id: str) -> Any:
        return await self._page_archive_transfer("commit", transfer_id)

    async def page_archive_transfer_discard(self, transfer_id: str) -> Any:
        return await self._page_archive_transfer("discard", transfer_id)

    async def page_archive_wardrobe_export(self) -> Any:
        return await self._page_archive_transfer("export")

    async def page_archive_export_download(self, transfer_id: str) -> Any:
        query = dict(request.query)
        try:
            result = await asyncio.to_thread(self._backup_controller.export_download, transfer_id, query)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        if str(query.get("format") or "") == "file":
            return file_response(result["path"], filename=result["filename"], content_type="application/zip")
        return self._ok(result)

    async def page_test_auxiliary_model(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        try:
            result = await self._image_channel_controller.test_auxiliary(payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        return self._ok(result.data, **result.extra)

    async def page_test_image_channel(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        try:
            result: ImageChannelControllerResult = await self._image_channel_controller.test(payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def page_test_image_task_start(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        try:
            result: ImageChannelControllerResult = await asyncio.to_thread(
                self._image_channel_controller.start_task, payload
            )
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def page_preview_image_prompt(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        hook = getattr(self.plugin, "web_preview_image_prompt", None)
        if not callable(hook):
            return self._fail("当前版本不支持提示词预览", 501)
        try:
            data = hook(payload)
            if inspect.isawaitable(data):
                data = await data
        except Exception as exc:
            return self._fail(str(exc), 400)
        return self._ok(data)

    async def page_test_image_task_status(self, task_id: str) -> Any:
        return await self._task_status(task_id)

    async def page_task_cancel(self, task_id: str) -> Any:
        return await self._threaded_task_result(
            lambda: self._task_controller.cancel(task_id), include_message=True
        )

    async def page_refresh_image_models(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        try:
            result: ImageChannelControllerResult = await self._image_channel_controller.refresh_models(payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def page_records(self) -> Any:
        params = dict(request.query)
        return await self._threaded_result(lambda: self._record_controller.list(params))

    async def page_channel_health_clear(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        channel = str(payload.get("channel") or "").strip()
        return self._ok(self.plugin.clear_channel_health(channel), message="渠道健康状态已清除")

    async def page_metrics(self) -> Any:
        window = self._query_value("window")
        return await self._threaded_result(
            lambda: self._record_controller.metrics(window)
        )

    async def page_reverse_history_list(self) -> Any:
        from .reverse_history_controller import ReverseHistoryController
        controller = ReverseHistoryController(self.plugin)
        query = {name: self._query_value(name, "") for name in ("page", "page_size", "keyword", "source_type", "format")}
        try:
            data = await asyncio.to_thread(controller.list_items, query)
        except Exception as exc:
            return self._fail(str(exc), 400)
        return self._ok(data)

    async def page_reverse_history_rederive(self, history_id: str) -> Any:
        from .reverse_history_controller import ReverseHistoryController
        from .services import WebContractError
        controller = ReverseHistoryController(self.plugin)
        try:
            data = await controller.rederive(str(history_id))
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        return self._ok(data, message=data.get("message", ""))

    async def page_tasks(self) -> Any:
        params = dict(request.query)
        return await self._threaded_task_result(
            lambda: self._task_controller.list_tasks(params)
        )

    async def page_task_detail(self, task_id: str) -> Any:
        """Return the redacted task detail used by the embedded dashboard."""
        return await self._threaded_task_result(
            lambda: self._task_controller.detail(task_id)
        )

    @staticmethod
    def _task_ids_from_payload(payload: Any) -> tuple[Optional[list[str]], Any]:
        return normalize_task_ids(payload, WEB_TASK_ID_RE, max_length=MAX_WEB_TASK_ID_LENGTH)

    async def page_tasks_export(self) -> Any:
        task_ids = self._query_value("ids")
        return await self._threaded_task_result(
            lambda: self._task_controller.export(task_ids)
        )

    async def page_tasks_delete(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_task_result(
            lambda: self._task_controller.delete(payload), include_message=True
        )

    async def page_tasks_retry(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_task_result(
            lambda: self._task_controller.retry(payload), include_message=True
        )

    async def page_record_detail(self, record_id: str) -> Any:
        params = dict(request.query)
        return await self._threaded_result(lambda: self._record_controller.detail(record_id, params))

    async def page_record_media_sources(self, record_id: str) -> Any:
        return await self._threaded_result(lambda: self._record_controller.media_sources(record_id))

    async def page_record_metadata(self, record_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._record_controller.update_metadata(record_id, payload)
        )

    async def page_record_reuse(self, record_id: str) -> Any:
        return await self._threaded_result(lambda: self._record_controller.reuse(record_id))

    async def page_record_retry(self, record_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._record_controller.retry(record_id, payload)
        )

    async def page_record_resend(self, record_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        try:
            result = await self._record_controller.resend(record_id, payload)
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        return self._ok(result.data, message=result.extra.get("message", ""))

    async def page_records_compare(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(lambda: self._record_controller.compare(payload))

    async def page_assets(self) -> Any:
        params = dict(request.query)
        return await self._threaded_result(lambda: self._asset_controller.list(params))

    async def page_asset_collections(self) -> Any:
        return await self._threaded_result(lambda: self._asset_collection_controller.list())

    async def page_asset_collection_create(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_collection_controller.create(payload)
        )

    async def page_asset_collections_export(self) -> Any:
        return await self._threaded_result(
            lambda: self._asset_collection_controller.export()
        )

    async def page_asset_collections_import(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_collection_controller.import_data(payload)
        )

    async def page_asset_collection_update(self, collection_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_collection_controller.update(collection_id, payload)
        )

    async def page_asset_collection_detail(self, collection_id: str) -> Any:
        return await self._threaded_result(
            lambda: self._asset_collection_controller.detail(collection_id)
        )

    async def page_asset_collection_delete(self, collection_id: str) -> Any:
        return await self._threaded_result(
            lambda: self._asset_collection_controller.delete(collection_id)
        )

    async def page_asset_collection_restore(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_collection_controller.restore(payload)
        )

    async def _asset_collection_records(self, collection_id: str, *, remove: bool) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_collection_controller.update_records(
                collection_id, payload, remove=remove
            )
        )

    async def page_asset_collection_add(self, collection_id: str) -> Any:
        return await self._asset_collection_records(collection_id, remove=False)

    async def page_asset_collection_remove(self, collection_id: str) -> Any:
        return await self._asset_collection_records(collection_id, remove=True)

    async def page_asset_collection_studio(self, collection_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_collection_controller.studio(collection_id, payload)
        )

    async def page_assets_metadata(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_controller.update_metadata(payload)
        )

    async def page_assets_tags(self) -> Any:
        return await self._threaded_result(lambda: self._asset_controller.tags())

    async def page_assets_export(self) -> Any:
        record_ids = self._query_value("ids")
        return await self._threaded_result(
            lambda: self._asset_controller.export(record_ids)
        )

    async def page_assets_import(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_controller.import_metadata(payload)
        )

    async def page_assets_delete(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(lambda: self._asset_controller.delete(payload))

    async def page_asset_studio(self, record_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_controller.studio_one(record_id, payload)
        )

    async def page_assets_studio(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._asset_controller.studio_many(payload)
        )

    async def page_records_clear(self) -> Any:
        _, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(lambda: self._record_controller.clear())

    async def page_cache_cleanup(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(lambda: self._cache_controller.cleanup(payload))

    async def page_cache_image_file(self) -> Any:
        try:
            cached = self._cache_controller.image_info(self._query_value("path"))
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        return file_response(
            cached.info["absolute_path"],
            filename=str(cached.info.get("name") or "media.bin"),
            content_type=cached.info.get("mime_type") or "application/octet-stream",
        )

    async def page_cache_image_preview(self) -> Any:
        path = self._query_value("path")
        return await self._threaded_result(lambda: self._cache_controller.preview(
            path, fallback_mime="image/png",
        ))

    async def page_cache_image_thumbnail(self) -> Any:
        try:
            result: CacheControllerResult = await asyncio.to_thread(
                self._cache_controller.thumbnail, self._query_value("path"), self._query_value('size', '')
            )
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 400)
        return self._ok(result.data, **result.extra)

    async def page_studio_list(self) -> Any:
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_list(include_metadata=False)
        )

    async def page_studio_create(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_create(payload)
        )

    async def page_studio_copy(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_copy(session_id, payload)
        )

    async def page_studio_get(self, session_id: str) -> Any:
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_get(session_id)
        )

    async def page_studio_update(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_update(session_id, payload)
        )

    async def page_studio_canvas_get(self, session_id: str) -> Any:
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_canvas(session_id)
        )

    async def page_studio_canvas_update(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_canvas_update(session_id, payload)
        )

    async def page_studio_canvas_node_create(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_canvas_node_create(session_id, payload)
        )

    async def page_studio_canvas_node_delete(self, session_id: str, node_id: str) -> Any:
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_canvas_node_delete(session_id, node_id)
        )

    async def page_studio_canvas_node_connect(self, session_id: str, node_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_canvas_node_connect(
                session_id, node_id, payload
            )
        )

    async def page_studio_delete(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_delete(session_id)
        )

    async def page_studio_set_slot(self, session_id: str, slot_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_set_slot(session_id, slot_id, payload)
        )

    async def page_studio_add_slot(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_add_slot(session_id, payload)
        )

    async def page_studio_reorder(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_reorder(session_id, payload)
        )

    async def page_studio_promote(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_promote(session_id, payload)
        )

    async def page_studio_run(self, session_id: str) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._canvas_controller.studio_run(session_id, payload)
        )

    async def page_studio_task(self, task_id: str) -> Any:
        return await self._task_status(task_id)

    async def page_studio_gallery(self) -> Any:
        return await self._gallery()


    async def page_nai_prompt_index(self) -> Any:
        query = dict(getattr(request, "query", {}) or {})
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.nai_prompt_index(query)
        )

    async def page_nai_nsfw_status(self) -> Any:
        return await self._threaded_result(self._prompt_catalog_controller.nai_nsfw_status)

    async def page_nai_nsfw_download(self) -> Any:
        return await self._threaded_result(self._prompt_catalog_controller.nai_nsfw_download)

    async def page_nai_nsfw_download_status(self) -> Any:
        return await self._threaded_result(self._prompt_catalog_controller.nai_nsfw_download_status)

    async def page_nai_nsfw_download_cancel(self) -> Any:
        return await self._threaded_result(self._prompt_catalog_controller.nai_nsfw_download_cancel)

    async def page_nai_nsfw_delete(self) -> Any:
        return await self._threaded_result(self._prompt_catalog_controller.nai_nsfw_delete)

    async def page_nai_prompts(self) -> Any:
        query = dict(getattr(request, "query", {}) or {})
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.list_nai_prompts(query)
        )

    async def page_nai_prompt_detail(self) -> Any:
        query = dict(getattr(request, "query", {}) or {})
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.nai_prompt_detail(query)
        )

    async def page_random_prompt_index(self) -> Any:
        return await self._threaded_result(self._prompt_catalog_controller.random_prompt_index)

    async def page_prompt_pack_status(self) -> Any:
        return await self._threaded_result(self._prompt_catalog_controller.prompt_pack_status)

    async def page_prompt_pack_download(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        try:
            result: PromptCatalogControllerResult = await asyncio.to_thread(
                self._prompt_catalog_controller.prompt_pack_download, payload
            )
        except WebContractError as exc:
            return self._fail(str(exc), exc.status_code)
        except Exception as exc:
            return self._fail(str(exc), 500)
        return self._ok(result.data, **result.extra)

    async def page_prompt_pack_cancel(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.prompt_pack_cancel(payload)
        )

    async def page_prompt_pack_delete(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        assert payload is not None
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.prompt_pack_delete(payload)
        )

    async def page_random_prompts(self) -> Any:
        query = dict(getattr(request, "query", {}) or {})
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.list_random_prompts(query)
        )

    async def page_random_prompt_detail(self) -> Any:
        query = dict(getattr(request, "query", {}) or {})
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.random_prompt_detail(query)
        )

    async def page_prompt_presets(self) -> Any:
        query = dict(getattr(request, "query", {}) or {})
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.list_presets(query)
        )

    async def page_prompt_presets_manage(self) -> Any:
        query = dict(getattr(request, "query", {}) or {})
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.list_presets(query, managed=True)
        )

    async def page_prompt_preset_save(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.save_preset(payload)
        )

    async def page_prompt_preset_delete(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.delete_preset(payload)
        )

    async def page_prompt_presets_import(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.import_presets(payload)
        )

    async def page_cos_look_sets(self) -> Any:
        return await self._threaded_result(
            self._prompt_catalog_controller.list_cos_look_sets
        )

    async def page_cos_pools(self) -> Any:
        query = dict(getattr(request, "query", {}) or {})
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.list_cos_pools(query)
        )

    async def page_cos_pool_favorite(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.favorite_cos(payload)
        )

    async def page_cos_custom_save(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.save_custom_cos(payload)
        )

    async def page_cos_custom_delete(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.delete_custom_cos(payload)
        )

    async def page_cos_pool_export(self) -> Any:
        return await self._threaded_result(self._prompt_catalog_controller.export_cos)

    async def page_cos_pool_import(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.import_cos(payload)
        )

    async def page_creative_template_render(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.render_template(payload)
        )

    async def page_creative_variations(self) -> Any:
        payload, error = await self._json_object_payload()
        if error:
            return error
        return await self._threaded_result(
            lambda: self._prompt_catalog_controller.variations(payload)
        )
